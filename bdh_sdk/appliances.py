"""Appliances: connectors that read vendor devices and say what their data means.

A *connector* is an app with ``kind="connector"`` that knows one vendor or
model family (say a Rheem heat pump water heater). The hub owns the device
connection and the admin-approved mapping; the connector only decodes::

    from bdh_sdk import appliances as ap

    # plugin.py
    spec = PluginSpec(id="rheem_hpwh", app="rheem_hpwh", kind="connector",
                      appliance_types=("water_heater/1",), connector="rheem_hpwh.connector",
                      permissions=("appliances.report",), lifecycle="always")

    # rheem_hpwh/connector.py
    def mapping():
        return ap.MappingSpec("esphome", "econet", roles={
            "upper_tank_temp": ap.Role("sensor", "upper_tank_temperature"), ...})

    def decode(appliance, snapshot):
        upper = snapshot.states["upper_tank_temp"]
        return ap.Decoded(values={"upper_tank_temp": float(upper.state), ...},
                          signals=(ap.Signal("S131", ap.MAINTENANCE, ap.MAINTENANCE, True,
                                             "The air filter is due for a rinse.",
                                             howto=ap.HowTo(...)),))

The hub reads the mapped entities, posts a :class:`Snapshot` of them to the
connector's ``/_bdh/appliances/decode`` and turns the :class:`Decoded` answer
into current values, events and incidents. A connector can also push on its
own (from a periodic job) with :func:`report`, :func:`event` and
:func:`signal`, for appliances its own install registered; they need the
``appliances.report`` permission.

Like :mod:`bdh_sdk.notify`, the functions return True when the hub took the
data and False when it didn't, and never raise for that; only bad arguments
raise ``ValueError``. In a container (after :func:`bdh_sdk.rpc.install`) they
go to the broker as ``appliances.report`` / ``appliances.event`` /
``appliances.signal``. Without a backend they are recorded in memory
(:func:`sent`), which is what unit tests get.

Every type here is a frozen dataclass that validates itself and round-trips
through JSON with ``to_dict()`` / ``from_dict()``. Times are epoch seconds
(floats) taken at the source, not on arrival.

This module does not import Django.
"""
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

__all__ = [
    "BOOL",
    "CHECK",
    "CRITICAL",
    "ESPHOME",
    "FAMILIES",
    "GOOD",
    "HA",
    "IDENTITY_FIELDS",
    "LIST",
    "MAINTENANCE",
    "NOT_HEATING",
    "NUM",
    "OFFLINE",
    "PROBLEM",
    "READINESS",
    "RESERVED_SOURCES",
    "SENSOR_KINDS",
    "SEVERITIES",
    "SOURCES",
    "STALE",
    "STR",
    "TYPES",
    "UNKNOWN",
    "VENDOR_ALARM",
    "VERDICTS",
    "ApplianceRef",
    "ApplianceType",
    "Decoded",
    "Event",
    "HowTo",
    "MappingSpec",
    "MemoryAppliancesBackend",
    "Role",
    "RoleState",
    "SensorDef",
    "Signal",
    "Snapshot",
    "check_identity",
    "check_source",
    "check_values",
    "event",
    "get_type",
    "report",
    "sent",
    "set_backend",
    "severity_rank",
    "signal",
    "valid_family",
    "verdict_for",
]

log = logging.getLogger(__name__)

# Severities, least serious first.
MAINTENANCE = "maintenance"
CHECK = "check"
PROBLEM = "problem"
CRITICAL = "critical"
SEVERITIES = (MAINTENANCE, CHECK, PROBLEM, CRITICAL)

# Verdicts. ``CHECK`` and ``PROBLEM`` are the same strings as the severities.
GOOD = "good"
UNKNOWN = "unknown"
VERDICTS = (GOOD, CHECK, PROBLEM, UNKNOWN)

# Condition families the hub groups incidents by. Others are allowed if they
# match ``_NAME_RE``.
OFFLINE = "offline"
VENDOR_ALARM = "vendor_alarm"
NOT_HEATING = "not_heating"
READINESS = "readiness"
STALE = "stale"
FAMILIES = (OFFLINE, VENDOR_ALARM, MAINTENANCE, NOT_HEATING, READINESS, STALE)

# Sensor value kinds. Any sensor may also be None (unavailable).
BOOL = "bool"
NUM = "num"
STR = "str"
LIST = "list"  # a list of strings
SENSOR_KINDS = (BOOL, NUM, STR, LIST)

ESPHOME = "esphome"
HA = "ha"
SOURCES = (ESPHOME, HA)

# What an appliance says about itself (the hub shows them to staff, never to guests).
IDENTITY_FIELDS = ("brand", "model", "serial", "size", "firmware")

MAX_TEXT = 300
MAX_TITLE = 80
MAX_STEPS = 12
MAX_STEP = 200
MAX_JSON = 4096
MAX_STR_VALUE = 200
MAX_LIST_VALUE = 32

_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_CODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
_TYPE_RE = re.compile(r"[a-z][a-z0-9_]{0,39}/[1-9][0-9]{0,3}")
# A vendor source a connector reports from (``arctic``). The hub's own sources
# and its default label for connector reports are reserved.
_SOURCE_RE = re.compile(r"[a-z][a-z0-9_]{0,11}")
RESERVED_SOURCES = (ESPHOME, HA, "connector")
_KEY_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_DOMAIN_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_MATCH_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,99}")

_APP_ENV = "BDH_APP_ID"


def severity_rank(severity):
    """0 for maintenance up to 3 for critical; ``ValueError`` for anything else."""
    try:
        return SEVERITIES.index(severity)
    except ValueError:
        raise ValueError(f"severity must be one of {', '.join(SEVERITIES)}, got {severity!r}") from None


def verdict_for(severity):
    """The verdict floor a severity sets: maintenance never raises it above good."""
    rank = severity_rank(severity)
    return (GOOD, CHECK, PROBLEM, PROBLEM)[rank]


def valid_family(family):
    return isinstance(family, str) and bool(_NAME_RE.fullmatch(family))


# -- validation helpers --------------------------------------------------------------------------

def _name(what, value, regex=_NAME_RE):
    if not isinstance(value, str) or not regex.fullmatch(value):
        raise ValueError(f"{what} {value!r} is not valid")
    return value


def _text(what, value, limit, *, required=True):
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    if required and not value.strip():
        raise ValueError(f"{what} is required")
    if len(value) > limit:
        raise ValueError(f"{what} is at most {limit} characters")
    return value


def _time(what, value, *, optional=False):
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or value < 0:
        raise ValueError(f"{what} must be epoch seconds, got {value!r}")
    return float(value)


def _json(what, value):
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be a dict")
    try:
        raw = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be JSON-serialisable") from None
    if len(raw) > MAX_JSON:
        raise ValueError(f"{what} is at most {MAX_JSON} bytes of JSON")
    return json.loads(raw)


def _tuple(what, value):
    if isinstance(value, (str, bytes, dict)) or value is None:
        raise ValueError(f"{what} must be a list")
    try:
        return tuple(value)
    except TypeError:
        raise ValueError(f"{what} must be a list") from None


def _dict(what, value):
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be a dict")
    return value


def _opt(d, key, default):
    """``d[key]``, or ``default`` when missing or null (but not when merely empty or wrong)."""
    value = d.get(key)
    return default if value is None else value


def _value(sensor, value, kind=None):
    """``value`` checked as a sensor reading (of ``kind`` when given); lists become lists of str."""
    if value is None:
        return None
    if isinstance(value, bool):
        actual = BOOL
    elif isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError(f"sensor {sensor!r} must be a finite number")
        actual = NUM
    elif isinstance(value, str):
        if len(value) > MAX_STR_VALUE:
            raise ValueError(f"sensor {sensor!r} is at most {MAX_STR_VALUE} characters")
        actual = STR
    elif isinstance(value, (list, tuple)):
        if len(value) > MAX_LIST_VALUE or not all(isinstance(v, str) and len(v) <= MAX_STR_VALUE
                                                  for v in value):
            raise ValueError(f"sensor {sensor!r} must be a list of at most {MAX_LIST_VALUE} strings")
        actual, value = LIST, list(value)
    else:
        raise ValueError(f"sensor {sensor!r} has an unsupported value {type(value).__name__}")
    if kind is not None and actual != kind:
        raise ValueError(f"sensor {sensor!r} must be {kind}, got {actual}")
    return value


def check_identity(identity):
    """``identity`` (``{field: str | None}``, fields from :data:`IDENTITY_FIELDS`) checked; a stripped copy.

    Blank strings become None (unknown): say nothing rather than guess.
    """
    _dict("identity", identity)
    out = {}
    for name, value in identity.items():
        if name not in IDENTITY_FIELDS:
            raise ValueError(f"identity field must be one of {', '.join(IDENTITY_FIELDS)}, got {name!r}")
        if value is not None and not isinstance(value, str):
            raise ValueError(f"identity {name!r} must be a string or None")
        value = (value or "").strip()
        if len(value) > MAX_STR_VALUE:
            raise ValueError(f"identity {name!r} is at most {MAX_STR_VALUE} characters")
        out[name] = value or None
    return out


def check_values(values, type_id=None):
    """``values`` (``{sensor_id: value}``) checked, against ``type_id``'s sensors when given.

    Returns a plain copy. ``ValueError`` names the first bad sensor.
    """
    _dict("values", values)
    sensors = get_type(type_id).sensors if type_id is not None else None
    out = {}
    for sensor, value in values.items():
        _name("sensor id", sensor)
        if sensors is not None and sensor not in sensors:
            raise ValueError(f"{type_id} has no sensor {sensor!r}")
        out[sensor] = _value(sensor, value, sensors[sensor].kind if sensors is not None else None)
    return out


# -- appliance types ----------------------------------------------------------------------------

@dataclass(frozen=True)
class SensorDef:
    """One standard sensor of an :class:`ApplianceType`."""

    kind: str
    unit: str = ""
    required: bool = False

    def __post_init__(self):
        if self.kind not in SENSOR_KINDS:
            raise ValueError(f"sensor kind must be one of {', '.join(SENSOR_KINDS)}, got {self.kind!r}")

    def to_dict(self):
        return {"kind": self.kind, "unit": self.unit, "required": self.required}


@dataclass(frozen=True)
class ApplianceType:
    """A versioned schema of standard sensors (``water_heater/1``)."""

    id: str
    title: str
    sensors: dict = field(default_factory=dict, hash=False)

    def __post_init__(self):
        _name("appliance type", self.id, _TYPE_RE)
        for sensor, d in self.sensors.items():
            _name("sensor id", sensor)
            if not isinstance(d, SensorDef):
                raise ValueError(f"{self.id} sensor {sensor!r} must be a SensorDef")

    @property
    def required(self):
        return tuple(s for s, d in self.sensors.items() if d.required)

    def to_dict(self):
        return {"id": self.id, "title": self.title,
                "sensors": {s: d.to_dict() for s, d in self.sensors.items()}}


def _types(*types):
    return {t.id: t for t in types}


_C = "°C"

#: Known appliance types by id.
TYPES = _types(
    ApplianceType("water_heater/1", "Water heater", {
        "online": SensorDef(BOOL, required=True),
        "mode": SensorDef(STR, required=True),
        "hot_water_pct": SensorDef(NUM, "%", required=True),
        "upper_tank_temp": SensorDef(NUM, _C, required=True),
        "lower_tank_temp": SensorDef(NUM, _C),
        "ambient_temp": SensorDef(NUM, _C),
        "evaporator_temp": SensorDef(NUM, _C),
        "suction_temp": SensorDef(NUM, _C),
        "discharge_temp": SensorDef(NUM, _C),
        "power_w": SensorDef(NUM, "W"),
        "compressor_on": SensorDef(BOOL),
        "element_on": SensorDef(BOOL),
        "setpoint": SensorDef(NUM, _C),
        "alarm_codes": SensorDef(LIST),
    }),
    ApplianceType("heat_pump/1", "Heat pump", {
        "online": SensorDef(BOOL, required=True),
        "working_mode": SensorDef(STR, required=True),
        "operation": SensorDef(STR, required=True),
        "compressor_on": SensorDef(BOOL),
        "compressor_hz": SensorDef(NUM, "Hz"),
        "supply_temp": SensorDef(NUM, _C),
        "return_temp": SensorDef(NUM, _C),
        "delta_t": SensorDef(NUM, "K"),
        "inlet_temp": SensorDef(NUM, _C),
        "outlet_temp": SensorDef(NUM, _C),
        "tank_temp": SensorDef(NUM, _C),
        "outdoor_temp": SensorDef(NUM, _C),
        "setpoint": SensorDef(NUM, _C),
        "power_w": SensorDef(NUM, "W"),
        "heat_out_w": SensorDef(NUM, "W"),
        "cop": SensorDef(NUM),
        "cop_source": SensorDef(STR),
        "flow_lpm": SensorDef(NUM, "L/min"),
        "fan_rpm": SensorDef(NUM, "rpm"),
        "eev_steps": SensorDef(NUM),
        "defrost_on": SensorDef(BOOL),
        "fault_codes": SensorDef(LIST),
    }),
)


def get_type(type_id):
    """The :class:`ApplianceType` called ``type_id``; ``ValueError`` if unknown."""
    try:
        return TYPES[type_id]
    except (KeyError, TypeError):
        raise ValueError(f"unknown appliance type {type_id!r}") from None


# -- mapping --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Role:
    """An entity the admin's mapping must bind: ``domain`` plus an object id suffix.

    The hub suggests ``<domain>.<match>`` or ``<domain>.<anything>_<match>``
    (HA entity ids and ESPHome object ids alike) and the admin approves.
    """

    domain: str
    match: str
    required: bool = True
    help: str = ""

    def __post_init__(self):
        _name("role domain", self.domain, _DOMAIN_RE)
        _name("role match", self.match, _MATCH_RE)
        if not isinstance(self.required, bool):
            raise ValueError("role required must be True or False")
        _text("role help", self.help, MAX_TEXT, required=False)

    def matches(self, entity_id):
        """Whether ``entity_id`` (``domain.object_id``) fits this role."""
        if not isinstance(entity_id, str):
            return False
        domain, _, object_id = entity_id.partition(".")
        return domain == self.domain and (object_id == self.match or object_id.endswith("_" + self.match))

    def to_dict(self):
        return {"domain": self.domain, "match": self.match, "required": self.required, "help": self.help}

    @classmethod
    def from_dict(cls, d):
        _dict("role", d)
        return cls(d.get("domain"), d.get("match"), d.get("required", True), d.get("help", ""))


@dataclass(frozen=True)
class MappingSpec:
    """What a connector needs bound for each appliance, and how fresh each role must stay."""

    integration: str
    device_model: str
    roles: dict = field(default_factory=dict, hash=False)
    freshness: dict = field(default_factory=dict, hash=False)  # role -> seconds
    default_freshness: int = 600
    # What the connector itself knows of every device it serves (e.g. the brand); the device's own
    # reports (Decoded.identity) win over it.
    identity: dict = field(default_factory=dict, hash=False)

    def __post_init__(self):
        object.__setattr__(self, "identity", check_identity(self.identity))
        _name("integration", self.integration)
        _text("device_model", self.device_model, MAX_TITLE)
        _dict("roles", self.roles)
        if not self.roles:
            raise ValueError("a mapping needs at least one role")
        for role, spec in self.roles.items():
            _name("role id", role)
            if not isinstance(spec, Role):
                raise ValueError(f"role {role!r} must be a Role")
        _dict("freshness", self.freshness)
        for role, secs in self.freshness.items():
            if role not in self.roles:
                raise ValueError(f"freshness names unknown role {role!r}")
            self._seconds(f"freshness for {role!r}", secs)
        self._seconds("default_freshness", self.default_freshness)

    @staticmethod
    def _seconds(what, secs):
        if isinstance(secs, bool) or not isinstance(secs, int) or secs <= 0:
            raise ValueError(f"{what} must be a positive whole number of seconds")

    def freshness_for(self, role):
        return self.freshness.get(role, self.default_freshness)

    def to_dict(self):
        return {"integration": self.integration, "device_model": self.device_model,
                "roles": {r: s.to_dict() for r, s in self.roles.items()},
                "freshness": dict(self.freshness), "default_freshness": self.default_freshness,
                "identity": dict(self.identity)}

    @classmethod
    def from_dict(cls, d):
        _dict("mapping", d)
        roles = {r: Role.from_dict(s) for r, s in _dict("roles", _opt(d, "roles", {})).items()}
        return cls(d.get("integration"), d.get("device_model"), roles, _opt(d, "freshness", {}),
                   d.get("default_freshness", 600), _opt(d, "identity", {}))


# -- what the hub sends ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ApplianceRef:
    """One appliance the hub registered for the connector's install."""

    key: str
    type: str
    name: str

    def __post_init__(self):
        _name("appliance key", self.key, _KEY_RE)
        get_type(self.type)
        _text("appliance name", self.name, MAX_TITLE)

    def to_dict(self):
        return {"key": self.key, "type": self.type, "name": self.name}

    @classmethod
    def from_dict(cls, d):
        _dict("appliance", d)
        return cls(d.get("key"), d.get("type"), d.get("name"))


@dataclass(frozen=True)
class RoleState:
    """A mapped entity's state as the source reported it."""

    state: object
    attributes: dict = field(default_factory=dict, hash=False)
    observed_at: float = 0.0

    def __post_init__(self):
        if self.state is not None and (isinstance(self.state, float) and not math.isfinite(self.state)
                                       or not isinstance(self.state, (str, int, float, bool))):
            raise ValueError(f"role state must be a string, number, bool or None, got {self.state!r}")
        object.__setattr__(self, "attributes", _json("attributes", self.attributes))
        object.__setattr__(self, "observed_at", _time("observed_at", self.observed_at))

    def to_dict(self):
        return {"state": self.state, "attributes": dict(self.attributes), "observed_at": self.observed_at}

    @classmethod
    def from_dict(cls, d):
        _dict("role state", d)
        return cls(d.get("state"), _opt(d, "attributes", {}), d.get("observed_at"))


@dataclass(frozen=True)
class Snapshot:
    """Every mapped role's current state; ``changed`` lists the roles that just changed."""

    source: str
    states: dict = field(default_factory=dict, hash=False)  # role -> RoleState
    changed: tuple = ()

    def __post_init__(self):
        if self.source not in SOURCES:
            raise ValueError(f"source must be one of {', '.join(SOURCES)}, got {self.source!r}")
        _dict("states", self.states)
        for role, st in self.states.items():
            _name("role id", role)
            if not isinstance(st, RoleState):
                raise ValueError(f"state of {role!r} must be a RoleState")
        changed = _tuple("changed", self.changed)
        for role in changed:
            if role not in self.states:
                raise ValueError(f"changed role {role!r} has no state")
        object.__setattr__(self, "changed", changed)

    def to_dict(self):
        return {"source": self.source, "states": {r: s.to_dict() for r, s in self.states.items()},
                "changed": list(self.changed)}

    @classmethod
    def from_dict(cls, d):
        _dict("snapshot", d)
        states = {r: RoleState.from_dict(s) for r, s in _dict("states", _opt(d, "states", {})).items()}
        return cls(d.get("source"), states, _opt(d, "changed", ()))


# -- what the connector answers --------------------------------------------------------------------

@dataclass(frozen=True)
class HowTo:
    """Steps for the admin, and an optional https link (shown as a QR code)."""

    title: str
    steps: tuple = ()
    url: str = ""

    def __post_init__(self):
        _text("howto title", self.title, MAX_TITLE)
        steps = _tuple("howto steps", self.steps)
        if not 1 <= len(steps) <= MAX_STEPS:
            raise ValueError(f"howto needs 1-{MAX_STEPS} steps")
        for step in steps:
            _text("howto step", step, MAX_STEP)
        object.__setattr__(self, "steps", steps)
        if not isinstance(self.url, str):
            raise ValueError("howto url must be a string")
        if self.url:
            parts = urlsplit(self.url)
            if parts.scheme != "https" or not parts.netloc or len(self.url) > 500:
                raise ValueError(f"howto url must be an https:// link, got {self.url!r}")

    def to_dict(self):
        return {"title": self.title, "steps": list(self.steps), "url": self.url}

    @classmethod
    def from_dict(cls, d):
        _dict("howto", d)
        return cls(d.get("title"), _opt(d, "steps", ()), _opt(d, "url", ""))


@dataclass(frozen=True)
class Event:
    """Something that happened at ``observed_at`` (``alarm``, ``element_on``, ``draw``...)."""

    kind: str
    observed_at: float
    data: dict = field(default_factory=dict, hash=False)

    def __post_init__(self):
        _name("event kind", self.kind)
        object.__setattr__(self, "observed_at", _time("observed_at", self.observed_at))
        object.__setattr__(self, "data", _json("event data", self.data))

    def to_dict(self):
        return {"kind": self.kind, "observed_at": self.observed_at, "data": dict(self.data)}

    @classmethod
    def from_dict(cls, d):
        _dict("event", d)
        return cls(d.get("kind"), d.get("observed_at"), _opt(d, "data", {}))


@dataclass(frozen=True)
class Signal:
    """A finding the connector raises; ``active=False`` clears it.

    ``code`` is unique per appliance (``"S131"``, ``"element_no_power"``).
    ``explains`` lists the families it is the root cause of, which the hub
    then hides behind it (e.g. T132 explains ``("not_heating",)``).
    """

    code: str
    family: str
    severity: str
    active: bool
    text: str
    guest_text: str = ""
    howto: HowTo | None = None
    facts: dict = field(default_factory=dict, hash=False)
    explains: tuple = ()

    def __post_init__(self):
        _name("signal code", self.code, _CODE_RE)
        _name("signal family", self.family)
        severity_rank(self.severity)
        if not isinstance(self.active, bool):
            raise ValueError("signal active must be True or False")
        _text("signal text", self.text, MAX_TEXT, required=self.active)
        _text("signal guest_text", self.guest_text, MAX_TEXT, required=False)
        if self.howto is not None and not isinstance(self.howto, HowTo):
            raise ValueError("signal howto must be a HowTo")
        object.__setattr__(self, "facts", _json("signal facts", self.facts))
        explains = _tuple("signal explains", self.explains)
        for family in explains:
            _name("explained family", family)
        if self.family in explains:
            raise ValueError(f"signal {self.code!r} can't explain its own family")
        object.__setattr__(self, "explains", explains)

    def to_dict(self):
        return {"code": self.code, "family": self.family, "severity": self.severity,
                "active": self.active, "text": self.text, "guest_text": self.guest_text,
                "howto": self.howto.to_dict() if self.howto else None, "facts": dict(self.facts),
                "explains": list(self.explains)}

    @classmethod
    def from_dict(cls, d):
        _dict("signal", d)
        howto = d.get("howto")
        return cls(d.get("code"), d.get("family"), d.get("severity"), d.get("active"),
                   d.get("text", ""), _opt(d, "guest_text", ""),
                   HowTo.from_dict(howto) if howto is not None else None,
                   _opt(d, "facts", {}), _opt(d, "explains", ()))


@dataclass(frozen=True)
class Decoded:
    """What ``decode`` makes of a snapshot.

    ``values`` uses the appliance type's sensor ids (only the ones it knows;
    None = unavailable). ``observed_at`` is when the values were true (None:
    the newest state in the snapshot). ``identity`` is what the device reports
    about itself (:data:`IDENTITY_FIELDS`; leave out what it doesn't say).
    Check against a type with :meth:`check`.
    """

    values: dict = field(default_factory=dict, hash=False)
    events: tuple = ()
    signals: tuple = ()
    observed_at: float | None = None
    identity: dict = field(default_factory=dict, hash=False)

    def __post_init__(self):
        object.__setattr__(self, "values", check_values(self.values))
        object.__setattr__(self, "identity", check_identity(self.identity))
        events = _tuple("events", self.events)
        if not all(isinstance(e, Event) for e in events):
            raise ValueError("events must be Event objects")
        signals = _tuple("signals", self.signals)
        if not all(isinstance(s, Signal) for s in signals):
            raise ValueError("signals must be Signal objects")
        codes = [s.code for s in signals]
        if len(codes) != len(set(codes)):
            raise ValueError("signal codes must be unique")
        object.__setattr__(self, "events", events)
        object.__setattr__(self, "signals", signals)
        object.__setattr__(self, "observed_at", _time("observed_at", self.observed_at, optional=True))

    def check(self, type_id):
        """``self`` when its values fit ``type_id``; ``ValueError`` otherwise."""
        check_values(self.values, type_id)
        return self

    def to_dict(self):
        return {"values": dict(self.values), "events": [e.to_dict() for e in self.events],
                "signals": [s.to_dict() for s in self.signals], "observed_at": self.observed_at,
                "identity": dict(self.identity)}

    @classmethod
    def from_dict(cls, d, type_id=None):
        _dict("decoded", d)
        decoded = cls(_opt(d, "values", {}),
                      tuple(Event.from_dict(e) for e in _tuple("events", _opt(d, "events", ()))),
                      tuple(Signal.from_dict(s) for s in _tuple("signals", _opt(d, "signals", ()))),
                      d.get("observed_at"), _opt(d, "identity", {}))
        return decoded.check(type_id) if type_id is not None else decoded


# -- pushing from the connector --------------------------------------------------------------------

class MemoryAppliancesBackend:
    """Records what would be sent: the default, and what tests get."""

    def __init__(self):
        self.sent = []

    def _keep(self, op, app_id, payload):
        self.sent.append({"op": op, "app": app_id, **payload})
        return True

    def report(self, app_id, payload):
        return self._keep("report", app_id, payload)

    def event(self, app_id, payload):
        return self._keep("event", app_id, payload)

    def signal(self, app_id, payload):
        return self._keep("signal", app_id, payload)


_backend = MemoryAppliancesBackend()


def set_backend(backend):
    """Install the backend behind :func:`report`/:func:`event`/:func:`signal`; ``None`` restores memory.

    A backend has ``report(app_id, payload)``, ``event(app_id, payload)`` and
    ``signal(app_id, payload) -> bool`` (payloads as the broker ops take
    them). One with ``app_from_token = True`` (the broker's) doesn't need the
    app id.
    """
    global _backend
    _backend = backend if backend is not None else MemoryAppliancesBackend()


def sent():
    """What the memory backend recorded, each with ``op`` and ``app`` (``[]`` under any other backend)."""
    return list(_backend.sent) if isinstance(_backend, MemoryAppliancesBackend) else []


def _send(op, payload):
    app_id = "" if getattr(_backend, "app_from_token", False) else os.environ.get(_APP_ENV, "")
    try:
        return bool(getattr(_backend, op)(app_id, payload))
    except Exception as exc:
        log.warning("appliances.%s for %r not sent: %s", op, payload.get("key"),
                    getattr(exc, "code", None) or type(exc).__name__)
        return False


def report(key, values, observed_at=None, source=None):
    """Current sensor values for appliance ``key``; True when the hub took them.

    ``observed_at`` defaults to now. The hub checks the values against the
    appliance's type. ``source`` names the connector's own vendor connection
    (``"arctic"``) when it read the values directly; the hub records it.
    """
    _name("appliance key", key, _KEY_RE)
    payload = {"key": key, "values": check_values(values),
               "observed_at": _time("observed_at", time.time() if observed_at is None else observed_at)}
    if source is not None:
        payload["source"] = check_source(source)
    return _send("report", payload)


def check_source(source):
    """``source`` if it names a vendor connection; ``ValueError`` otherwise.

    ``[a-z][a-z0-9_]{0,11}``, and not one of the hub's own sources
    (``RESERVED_SOURCES``).
    """
    _name("source", source, _SOURCE_RE)
    if source in RESERVED_SOURCES:
        raise ValueError(f"source {source!r} is reserved")
    return source


def event(key, kind, observed_at=None, **data):
    """Record that ``kind`` happened to appliance ``key`` (``data`` is its JSON detail)."""
    _name("appliance key", key, _KEY_RE)
    ev = Event(kind, time.time() if observed_at is None else observed_at, data)
    return _send("event", {"key": key, **ev.to_dict()})


def signal(key, signal):
    """Raise (or, with ``active=False``, clear) ``signal`` on appliance ``key``."""
    _name("appliance key", key, _KEY_RE)
    if not isinstance(signal, Signal):
        raise ValueError("signal must be a Signal")
    return _send("signal", {"key": key, "signal": signal.to_dict()})
