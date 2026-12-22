"""Appliances: connectors that read vendor devices and say what their data means.

A *connector* is an app with a ``connector`` module that knows one vendor or
model family. It gets its data one of two ways (``PluginSpec.sources``):

- ``bridge``: the hub owns the device link and the admin-approved mapping;
  the connector only decodes (below).
- ``self``: the connector talks to its vendor itself. It proposes the
  devices it finds with :func:`register`, pushes values with :func:`report`
  once an admin has connected them, and carries out hub commands in
  ``execute(appliance, command)``, calling :func:`preflight` right before
  its one vendor write (``docs/appliance-seam.md`` S4). Other apps read and
  command appliances through :data:`client`, a command with a principal
  ticket (:func:`ticket`). ``python -m bdh_sdk.scaffold <id> <dir>
  --connector`` writes a working example.

A bridge connector::

    from bdh_sdk import appliances as ap

    # plugin.py
    spec = PluginSpec(id="rheem_hpwh", app="rheem_hpwh",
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
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .appliance_contracts import (
    BASE,
    BOOL,
    LIST,
    NUM,
    PRINCIPAL_CLASSES,
    SENSOR_KINDS,
    STR,
    CommandError,
    SensorDef,
    check_command,
    check_descriptor,
    effective,
    is_extension_id,
    declared_app,
    validate_extension,
    value_digest,
)

__all__ = [
    "ACCOUNT_ACTIONS",
    "ACCOUNT_ERRORS",
    "ACCOUNT_OUTCOMES",
    "ACCOUNT_PURPOSES",
    "ACCOUNT_RETRY_OUTCOMES",
    "ACCOUNT_STATES",
    "BOOL",
    "CAUSES",
    "CHECK",
    "CLIMATE_MODES",
    "COMMAND_DOMAINS",
    "CONNECTOR_REASONS",
    "CONTROL_FAILED",
    "CRITICAL",
    "ESPHOME",
    "FAILED_REASONS",
    "FAMILIES",
    "FINAL_STATES",
    "EXECUTE_RESULTS_LEVEL",
    "GOOD",
    "HA",
    "IDENTITY_FIELDS",
    "LAUNDRY_FAULT",
    "LAUNDRY_FAULT_CODES",
    "LINK_REASONS",
    "LIST",
    "MAINTENANCE",
    "MAX_ACCOUNT_MACHINES",
    "MAX_COMMANDS",
    "MFA_REASONS",
    "MFA_STAGES",
    "NOT_HEATING",
    "NUM",
    "OFFLINE",
    "POLICY_REASONS",
    "PREFLIGHT_TIMEOUT",
    "PROBLEM",
    "READINESS",
    "REASONS",
    "REASONS_LEVEL",
    "REASON_WORDS",
    "RESERVED_SOURCES",
    "SENSOR_KINDS",
    "SEVERITIES",
    "SOURCES",
    "STALE",
    "STATES",
    "STR",
    "TRANSLATE_REASONS",
    "TYPES",
    "UNKNOWN",
    "VENDOR_ALARM",
    "VERDICTS",
    "VIAS",
    "Accepted",
    "AccountResult",
    "AccountState",
    "Confirmed",
    "ApplianceRef",
    "ApplianceType",
    "ClimateCmd",
    "Command",
    "CommandError",
    "CommandResult",
    "Decoded",
    "Event",
    "HowTo",
    "HubError",
    "MappingSpec",
    "MemoryAppliancesBackend",
    "Refused",
    "Registration",
    "ResultText",
    "Role",
    "RoleState",
    "SelectCmd",
    "SensorDef",
    "Signal",
    "Snapshot",
    "Ticket",
    "check_identity",
    "check_source",
    "check_values",
    "client",
    "contract",
    "describe",
    "device_command_from_dict",
    "event",
    "execute_scope",
    "get_type",
    "mine",
    "normalize_code",
    "preflight",
    "register",
    "register_extension",
    "report",
    "result_text",
    "sent",
    "set_backend",
    "severity_rank",
    "signal",
    "ticket",
    "translation_from_dict",
    "translation_to_dict",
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
CONTROL_FAILED = "control_failed"  # the hub's: repeated commands on one control didn't take
FAMILIES = (OFFLINE, VENDOR_ALARM, MAINTENANCE, NOT_HEATING, READINESS, STALE, CONTROL_FAILED)
#: The reserved ``laundry/1`` fault family and the only codes a Signal of it may carry.
LAUNDRY_FAULT = "laundry_fault"
LAUNDRY_FAULT_CODES = ("drain_timeout", "laundry_fault")

# Sensor value kinds (BOOL, NUM, STR, LIST; any sensor may also be None) and SensorDef live in
# appliance_contracts with the rest of the contract format; they are re-exported here.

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
MAX_LOCAL_ID = 128
MAX_ID = 64
MAX_TICKET = 4096

_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_CODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
_TYPE_RE = re.compile(r"[a-z][a-z0-9_]{0,39}/[1-9][0-9]{0,3}")
# A vendor source a connector reports from (``arctic``). The hub's own sources
# and its default label for connector reports are reserved.
_SOURCE_RE = re.compile(r"[a-z][a-z0-9_]{0,11}")
RESERVED_SOURCES = (ESPHOME, HA, "connector")
_KEY_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_DOMAIN_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
#: Entity domains a connector's ``translate`` may write to (typed commands only).
COMMAND_DOMAINS = ("climate", "select")
#: ESPHome climate modes a :class:`ClimateCmd` may set.
CLIMATE_MODES = ("off", "heat_cool", "cool", "heat", "fan_only", "dry", "auto")
MAX_COMMANDS = 4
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
    sensors = _sensors_for(type_id) if type_id is not None else None
    out = {}
    for sensor, value in values.items():
        _name("sensor id", sensor)
        if sensors is not None and sensor not in sensors:
            raise ValueError(f"{type_id} has no sensor {sensor!r}")
        out[sensor] = _value(sensor, value, sensors[sensor].kind if sensors is not None else None)
    return out


# -- appliance types ----------------------------------------------------------------------------

@dataclass(frozen=True)
class ApplianceType:
    """A versioned schema of standard sensors (``water_heater/1``): the sensor view of a base contract."""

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


#: Known base appliance types by id (the sensors of :data:`bdh_sdk.appliance_contracts.BASE`).
TYPES = {c.id: ApplianceType(c.id, c.title, dict(c.sensors)) for c in BASE.values()}


def get_type(type_id):
    """The base :class:`ApplianceType` called ``type_id``; ``ValueError`` if unknown."""
    try:
        return TYPES[type_id]
    except (KeyError, TypeError):
        raise ValueError(f"unknown appliance type {type_id!r}") from None


# Extensions this process knows (its own spec's, registered by PluginSpec).
_EXTENSIONS = {}


def register_extension(ext):
    """Make extension ``ext`` known to :func:`contract` and :func:`check_values`; returns it.

    ``PluginSpec`` does this for the extensions it declares, so app code rarely needs to.
    """
    ext = validate_extension(ext, declared_app(ext))
    _EXTENSIONS[ext.id] = ext
    return ext


def contract(contract_id):
    """The effective :class:`~bdh_sdk.appliance_contracts.Contract` for a base or known extension id."""
    if contract_id in BASE:
        return BASE[contract_id]
    if contract_id in _EXTENSIONS:
        return effective(_EXTENSIONS[contract_id])
    raise ValueError(f"unknown appliance type {contract_id!r}")


def _sensors_for(type_id):
    return contract(type_id).sensors if is_extension_id(type_id) else get_type(type_id).sensors

# -- mapping --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Role:
    """An entity the admin's mapping must bind: ``domain`` plus an object id suffix.

    The hub suggests ``<domain>.<match>`` or ``<domain>.<anything>_<match>``
    (HA entity ids and ESPHome object ids alike) and the admin approves.

    ``command=True`` marks a role the connector's ``translate`` may write to
    (a ``climate`` or ``select`` entity, :data:`COMMAND_DOMAINS`); the hub
    sends a :class:`ClimateCmd` or :class:`SelectCmd` only to such a role of
    the approved mapping. Adding it is a mapping change the admin approves.
    """

    domain: str
    match: str
    required: bool = True
    help: str = ""
    command: bool = False

    def __post_init__(self):
        _name("role domain", self.domain, _DOMAIN_RE)
        _name("role match", self.match, _MATCH_RE)
        if not isinstance(self.required, bool):
            raise ValueError("role required must be True or False")
        _text("role help", self.help, MAX_TEXT, required=False)
        if not isinstance(self.command, bool):
            raise ValueError("role command must be True or False")
        if self.command and self.domain not in COMMAND_DOMAINS:
            raise ValueError(f"a command role's domain must be one of {', '.join(COMMAND_DOMAINS)}, "
                             f"got {self.domain!r}")

    def matches(self, entity_id):
        """Whether ``entity_id`` (``domain.object_id``) fits this role."""
        if not isinstance(entity_id, str):
            return False
        domain, _, object_id = entity_id.partition(".")
        return domain == self.domain and (object_id == self.match or object_id.endswith("_" + self.match))

    def to_dict(self):
        d = {"domain": self.domain, "match": self.match, "required": self.required, "help": self.help}
        if self.command:
            # Only when set, so a read-only mapping's approved digest doesn't change.
            d["command"] = True
        return d

    @classmethod
    def from_dict(cls, d):
        _dict("role", d)
        return cls(d.get("domain"), d.get("match"), d.get("required", True), d.get("help", ""),
                   d.get("command", False))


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
    """One appliance the hub registered for the connector's install.

    ``type`` is the base type; ``extends`` is the extension id the binding uses
    (or None), and ``local_id`` the connector's own id for the device, when it
    proposed the appliance with :func:`register`. ``binding_gen`` is the hub's
    generation of the current binding (a new one each time the appliance is
    bound again), or None from a hub that doesn't send it.
    """

    key: str
    type: str
    name: str
    extends: str | None = None
    local_id: str = ""
    binding_gen: int | None = None

    def __post_init__(self):
        _name("appliance key", self.key, _KEY_RE)
        get_type(self.type)
        _text("appliance name", self.name, MAX_TITLE)
        if self.extends is not None:
            if not is_extension_id(self.extends):
                raise ValueError(f"appliance extends {self.extends!r} is not an extension id")
            known = _EXTENSIONS.get(self.extends)
            if known is not None and known.extends != self.type:
                raise ValueError(f"{self.extends} extends {known.extends}, not {self.type}")
        if not isinstance(self.local_id, str) or len(self.local_id) > MAX_LOCAL_ID:
            raise ValueError(f"appliance local_id must be a string of at most {MAX_LOCAL_ID} characters")
        if self.binding_gen is not None:
            _gen("appliance binding_gen", self.binding_gen)

    @property
    def contract(self):
        """The contract id commands for this appliance use: the extension when there is one."""
        return self.extends or self.type

    def to_dict(self):
        d = {"key": self.key, "type": self.type, "name": self.name}
        if self.extends is not None:
            d["extends"] = self.extends
        if self.local_id:
            d["local_id"] = self.local_id
        if self.binding_gen is not None:
            d["binding_gen"] = self.binding_gen
        return d

    @classmethod
    def from_dict(cls, d):
        _dict("appliance", d)
        return cls(d.get("key"), d.get("type"), d.get("name"), d.get("extends"), _opt(d, "local_id", ""),
                   d.get("binding_gen"))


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
        if self.family == LAUNDRY_FAULT and self.code not in LAUNDRY_FAULT_CODES:
            raise ValueError(f"a {LAUNDRY_FAULT} signal's code must be one of {LAUNDRY_FAULT_CODES!r}")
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


# -- typed device commands: what a bridge connector's ``translate`` returns ------------------------
#
# A bridge connector never writes. The hub owns the device link; it asks the connector's
# ``translate(appliance, control, value, snapshot)`` (signed ``POST /_bdh/appliances/translate``) what
# to send and sends it itself, to a ``command=True`` role of the approved mapping only. There is no
# generic "call a service" command: each type says exactly which entity fields it sets.

def _opt_text(what, value, limit):
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > limit or not value.isprintable():
        raise ValueError(f"{what} must be a string of 1-{limit} printable characters")
    return value


@dataclass(frozen=True)
class ClimateCmd:
    """Set a ``climate`` role: its ``mode``, a ``preset`` (the board's custom preset name), and/or
    ``target_c`` (°C). At least one; the hub sends them in one device command."""

    role: str
    mode: str | None = None
    preset: str | None = None
    target_c: float | None = None

    kind = "climate"
    domain = "climate"

    def __post_init__(self):
        _name("command role", self.role)
        if self.mode is not None and self.mode not in CLIMATE_MODES:
            raise ValueError(f"climate mode must be one of {', '.join(CLIMATE_MODES)}, got {self.mode!r}")
        _opt_text("climate preset", self.preset, MAX_TITLE)
        if self.target_c is not None:
            t = self.target_c
            if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) \
                    or not -50 <= t <= 150:
                raise ValueError("climate target_c must be a number of °C between -50 and 150")
            object.__setattr__(self, "target_c", float(t))
        if self.mode is None and self.preset is None and self.target_c is None:
            raise ValueError("a ClimateCmd sets at least one of mode, preset or target_c")

    def to_dict(self):
        d = {"kind": self.kind, "role": self.role}
        for k in ("mode", "preset", "target_c"):
            if getattr(self, k) is not None:
                d[k] = getattr(self, k)
        return d


@dataclass(frozen=True)
class SelectCmd:
    """Choose ``option`` on a ``select`` role (one of the entity's own options)."""

    role: str
    option: str

    kind = "select"
    domain = "select"

    def __post_init__(self):
        _name("command role", self.role)
        if _opt_text("select option", self.option, MAX_STR_VALUE) is None:
            raise ValueError("a SelectCmd needs an option")

    def to_dict(self):
        return {"kind": self.kind, "role": self.role, "option": self.option}


_COMMAND_TYPES = {ClimateCmd.kind: ClimateCmd, SelectCmd.kind: SelectCmd}
_COMMAND_FIELDS = {ClimateCmd.kind: ("role", "mode", "preset", "target_c"), SelectCmd.kind: ("role", "option")}
#: Why a connector's ``translate`` may refuse (raise ``CommandError(reason, message)``): the value
#: isn't one the device takes, or the device hasn't told what it takes yet.
TRANSLATE_REASONS = ("invalid_value", "not_ready")


def device_command_from_dict(d):
    """A :class:`ClimateCmd` or :class:`SelectCmd` from its ``to_dict()``; ``ValueError`` otherwise."""
    _dict("device command", d)
    cls = _COMMAND_TYPES.get(d.get("kind"))
    if cls is None:
        raise ValueError(f"device command kind must be one of {', '.join(_COMMAND_TYPES)}, got {d.get('kind')!r}")
    extra = set(d) - {"kind", *_COMMAND_FIELDS[cls.kind]}
    if extra:
        raise ValueError(f"{cls.kind} command has unknown keys {sorted(extra)}")
    return cls(**{k: d[k] for k in _COMMAND_FIELDS[cls.kind] if k in d})


def translation_to_dict(commands):
    """``translate``'s answer as the endpoint sends it: ``{"commands": [...]}``."""
    if isinstance(commands, (ClimateCmd, SelectCmd)):
        commands = [commands]
    if not isinstance(commands, (list, tuple)) or len(commands) > MAX_COMMANDS:
        raise TypeError(f"translate() must return a list of at most {MAX_COMMANDS} ClimateCmd/SelectCmd")
    for c in commands:
        if not isinstance(c, (ClimateCmd, SelectCmd)):
            raise TypeError(f"translate() returned a {type(c).__name__}, not a ClimateCmd or SelectCmd")
    return {"commands": [c.to_dict() for c in commands]}


def translation_from_dict(body, mapping=None):
    """The hub's side of ``translate``'s answer: the device commands, checked.

    Raises :class:`CommandError` with the connector's reason for
    ``{"refused": reason}`` (one of :data:`TRANSLATE_REASONS`), and
    ``ValueError`` for anything malformed. With ``mapping`` (the approved
    :class:`MappingSpec`), each command must name a ``command=True`` role of
    the matching domain. How many commands one control may send is the
    hub's rule, not checked here.
    """
    _dict("translation", body)
    if "refused" in body:
        reason = body.get("refused")
        if reason not in TRANSLATE_REASONS:
            raise ValueError(f"translate refused with {reason!r}, not one of {', '.join(TRANSLATE_REASONS)}")
        raise CommandError(reason, str(body.get("message") or "")[:MAX_TEXT])
    commands = body.get("commands")
    if not isinstance(commands, list) or len(commands) > MAX_COMMANDS:
        raise ValueError(f"translation commands must be a list of at most {MAX_COMMANDS}")
    out = [device_command_from_dict(c) for c in commands]
    if mapping is not None:
        for c in out:
            role = mapping.roles.get(c.role)
            if role is None or not role.command:
                raise ValueError(f"role {c.role!r} isn't a command role of the approved mapping")
            if role.domain != c.domain:
                raise ValueError(f"a {c.kind} command can't go to {role.domain} role {c.role!r}")
    return out

# -- commands (seam S2, S4) -----------------------------------------------------------------------

#: ``confirmed`` (0.67): a control with no sensor whose connector confirmed the vendor applied it. A
#: ``dispatched`` result may be final too (``CommandResult.final``): "Sent", nothing more will be known.
STATES = ("accepted", "dispatched", "observed", "confirmed", "timed_out", "refused", "failed")
FINAL_STATES = ("observed", "confirmed", "timed_out", "refused", "failed")
VIAS = ("screen", "voice", "tool", "page", "hub")
CAUSES = ("connector_schedule", "vendor_schedule")

#: ``refused`` reasons a policy gave (nothing was sent; neutral words).
POLICY_REASONS = (
    "invalid_value", "unknown_control", "not_granted", "needs_ticket", "bad_ticket",
    "guest_not_allowed", "not_shared", "needs_screen", "rate_limited", "cap_reached",
    "control_not_approved", "writes_disabled", "local_override", "request_id_reused", "authority_changed",
)
#: ``refused`` reasons the link gave (nothing was sent; red "Not sent").
LINK_REASONS = (
    "no_connector", "connector_changed", "stale_attempt", "not_bound", "hub_unreachable",
    "not_admitted", "source_unavailable", "not_ready", "deadline", "handoff_timeout",
    "send_error", "invalid_translation", "fence_mismatch", "already_permitted",
    "offline", "busy", "device_refused", "paused",
)
FAILED_REASONS = ("not_applied", "superseded")
#: The closed S2 reason enum.
REASONS = POLICY_REASONS + LINK_REASONS + FAILED_REASONS
#: The reason set this SDK reads (sent as ``reasons`` on consumer ops): 2 adds ``paused``. A hub sends
#: ``paused`` only to a caller that said 2; anyone else hears ``writes_disabled``.
REASONS_LEVEL = 2
#: The execute results this SDK's connectors may answer (sent on :func:`preflight`): 2 adds
#: :class:`Confirmed`. A hub counts ``confirmed`` only from an attempt whose preflight said 2.
EXECUTE_RESULTS_LEVEL = 2
#: The reasons a connector's ``execute`` (and :func:`preflight`) may answer with (S4, S15.4).
CONNECTOR_REASONS = (
    "offline", "busy", "device_refused", "invalid_value", "deadline", "connector_changed",
    "fence_mismatch", "stale_attempt", "authority_changed", "not_bound", "hub_unreachable",
    "already_permitted",
)
# The policy reasons that read "Not allowed" (who may do it) rather than "Not changed".
_NOT_ALLOWED = frozenset({"not_granted", "needs_ticket", "bad_ticket", "guest_not_allowed", "not_shared",
                          "needs_screen", "control_not_approved", "writes_disabled"})

# Plain words for each reason: the second line under the result (rule 43; never a code).
REASON_WORDS = {
    "invalid_value": "That value isn't allowed.",
    "unknown_control": "This control isn't available.",
    "not_granted": "This app can't control it.",
    "needs_ticket": "Nobody is signed in to approve it.",
    "bad_ticket": "The approval ran out. Try again.",
    "guest_not_allowed": "Guests can't change this.",
    "not_shared": "It isn't shared with guests.",
    "needs_screen": "Hold the button on the hub screen to do this.",
    "rate_limited": "Too many changes. Try again shortly.",
    "cap_reached": "Limit reached for now.",
    "control_not_approved": "An admin hasn't allowed this control yet.",
    "writes_disabled": "Control is off for this hub.",
    "paused": "Control is paused for now. Try again later.",
    "local_override": "Someone changed it on the device.",
    "request_id_reused": "A different change was already sent.",
    "authority_changed": "Who can change it was updated just now.",
    "no_connector": "No connector is set up for it.",
    "connector_changed": "Its connector changed. Try again.",
    "stale_attempt": "A newer try replaced this one.",
    "not_bound": "Its connector isn't connected.",
    "hub_unreachable": "The connector couldn't reach the hub. Try again.",
    "not_admitted": "Its connector isn't approved.",
    "source_unavailable": "The link to the device is down.",
    "not_ready": "The connector is starting. Try again shortly.",
    "deadline": "Took too long. Try again.",
    "handoff_timeout": "The hub was busy. Try again.",
    "send_error": "Couldn't send it. Try again.",
    "invalid_translation": "The connector couldn't send that value.",
    "fence_mismatch": "The connector was just updated. Try again.",
    "already_permitted": "It was already sent once.",
    "offline": "The device is offline.",
    "busy": "The device is busy. Try again shortly.",
    "device_refused": "The device refused it.",
    "not_applied": "The device shows another value.",
    "superseded": "Replaced by a newer change.",
}


def _id(what, value, *, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_ID or not value.isprintable():
        raise ValueError(f"{what} must be a string of 1-{MAX_ID} printable characters")
    return value


def _gen(what, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{what} must be a whole number >= 0")
    return value


def _canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


#: The hub's admitted-authority digest (S15.4 seam 2): the effective contract the command was accepted
#: under, echoed by preflight's ok answer.
_AUTHORITY_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Command:
    """One attempt of a hub command as the connector's ``execute`` gets it (seam S2/S4 envelope)."""

    command_id: str
    attempt_id: str
    key: str
    contract: str
    control: str
    value: object
    principal_class: str
    via: str
    issued_at: float
    send_by: float
    binding_gen: int
    auth_epoch: int
    correlation_id: str | None = None
    request_id: str | None = None
    confirmation: str | None = None
    observe_by: float | None = None
    authority: str | None = None
    seam: int = 1

    def __post_init__(self):
        if self.seam != 1:
            raise ValueError(f"command seam must be 1, got {self.seam!r}")
        _id("command_id", self.command_id)
        _id("attempt_id", self.attempt_id)
        _id("correlation_id", self.correlation_id, optional=True)
        _id("request_id", self.request_id, optional=True)
        _id("confirmation", self.confirmation, optional=True)
        _name("appliance key", self.key, _KEY_RE)
        if not isinstance(self.contract, str) or not (self.contract in BASE or is_extension_id(self.contract)
                                                      or _TYPE_RE.fullmatch(self.contract)):
            raise ValueError(f"command contract {self.contract!r} is not a contract id")
        _name("control", self.control)
        try:
            _canon(self.value)
        except (TypeError, ValueError):
            raise ValueError("command value must be JSON") from None
        if self.principal_class not in PRINCIPAL_CLASSES:
            raise ValueError(f"principal_class must be one of {', '.join(PRINCIPAL_CLASSES)}")
        if self.via not in VIAS:
            raise ValueError(f"via must be one of {', '.join(VIAS)}")
        object.__setattr__(self, "issued_at", _time("issued_at", self.issued_at))
        object.__setattr__(self, "send_by", _time("send_by", self.send_by))
        object.__setattr__(self, "observe_by", _time("observe_by", self.observe_by, optional=True))
        _gen("binding_gen", self.binding_gen)
        _gen("auth_epoch", self.auth_epoch)
        if self.authority is not None and not (isinstance(self.authority, str)
                                               and _AUTHORITY_RE.fullmatch(self.authority)):
            raise ValueError("command authority must be a hex SHA-256")

    @property
    def payload_digest(self):
        """SHA-256 over key, contract, control and value: what the connector's claim is bound to (S4)."""
        return hashlib.sha256(_canon({"contract": self.contract, "control": self.control,
                                      "key": self.key, "value": self.value}).encode()).hexdigest()

    @property
    def value_digest(self):
        """The S1 canonical value digest of this command's value."""
        return value_digest(self.key, self.control, self.value)

    _FIELDS = ("command_id", "attempt_id", "request_id", "correlation_id", "key", "contract", "control",
               "value", "principal_class", "via", "confirmation", "issued_at", "send_by", "observe_by",
               "binding_gen", "auth_epoch", "authority")

    def to_dict(self):
        return {"seam": self.seam, **{k: getattr(self, k) for k in self._FIELDS}}

    @classmethod
    def from_dict(cls, d):
        _dict("command", d)
        if "value" not in d:
            raise ValueError("command needs a value")
        return cls(**{k: d.get(k) for k in cls._FIELDS}, seam=d.get("seam"))


@dataclass(frozen=True)
class Accepted:
    """``execute``'s answer when the vendor write was made, or may have been (S16.2)."""

    note: str = ""

    def __post_init__(self):
        _text("accepted note", self.note, MAX_TEXT, required=False)

    def to_dict(self):
        return {"result": "accepted", "note": self.note}


@dataclass(frozen=True)
class Confirmed:
    """``execute``'s answer when the vendor said, in so many words, that it applied the write (0.67).

    Only for a control with no sensor (``observe=None``): the hub has nothing to check it against, so this
    is the result ("Confirmed by <app>"). Return it only on a definite vendor success for this write; an
    ambiguous or empty vendor answer is :class:`Accepted` ("Sent"). On a control with a sensor the hub
    treats it as :class:`Accepted` and waits for the reading.
    """

    note: str = ""

    def __post_init__(self):
        _text("confirmed note", self.note, MAX_TEXT, required=False)

    def to_dict(self):
        return {"result": "confirmed", "note": self.note}


@dataclass(frozen=True)
class Refused:
    """``execute``'s answer when **no** vendor write byte left (S16.2); ``reason`` from :data:`CONNECTOR_REASONS`."""

    reason: str
    message: str = ""

    def __post_init__(self):
        if self.reason not in CONNECTOR_REASONS:
            raise ValueError(f"a connector refuses with one of {', '.join(CONNECTOR_REASONS)}, "
                             f"got {self.reason!r}")
        _text("refused message", self.message, MAX_TEXT, required=False)

    def to_dict(self):
        return {"result": "refused", "reason": self.reason, "message": self.message}


@dataclass(frozen=True)
class Registration:
    """The hub's answer to :func:`register`: ``proposed`` (an admin must Connect it), ``connected`` or ``refused``."""

    status: str
    key: str | None = None
    reason: str = ""

    @property
    def connected(self):
        return self.status == "connected"


@dataclass(frozen=True)
class CommandResult:
    """A command's state as consumers see it (seam S9)."""

    command_id: str | None
    state: str
    reason: str | None = None
    at: float | None = None
    value_observed: object = None
    #: A ``dispatched`` result that is final (the hub's ``final: true``): "Sent", and nothing more will be
    #: known (a control with no sensor whose connector didn't confirm it).
    ended: bool = False

    def __post_init__(self):
        if self.state not in STATES:
            raise ValueError(f"command state must be one of {', '.join(STATES)}, got {self.state!r}")
        if self.reason is not None and self.reason not in REASONS:
            raise ValueError(f"unknown command reason {self.reason!r}")

    @property
    def final(self):
        return self.state in FINAL_STATES or (self.state == "dispatched" and self.ended)

    def to_dict(self):
        out = {"command_id": self.command_id, "state": self.state, "reason": self.reason, "at": self.at,
               "value_observed": self.value_observed}
        if self.state == "dispatched" and self.ended:
            out["final"] = True
        return out

    @classmethod
    def from_dict(cls, d):
        """Parse the hub's result; ``ValueError`` when it isn't one.

        Every state but ``refused`` is a command the hub holds, so it needs a
        valid ``command_id``: an answer that claims ``accepted`` or ``observed``
        without one is malformed (and, in :meth:`_Client.command`, maybe sent).
        A ``refused`` result may have none (it was turned away before it became
        a command), but an id it does carry must be valid.
        """
        _dict("command result", d)
        cid = d["command_id"] if "command_id" in d else d.get("id")
        state = d.get("state")
        if state == "refused":
            cid = _id("command id", cid, optional=True)
        else:
            cid = _id("command id", cid)
        return cls(cid, state, d.get("reason"), d.get("at"), d.get("value_observed"),
                   ended=state == "dispatched" and d.get("final") is True)


@dataclass(frozen=True)
class ResultText:
    """What a UI shows for a command result: ``icon``, ``words`` (the first line), ``tone`` and ``detail``.

    ``tone`` is ``pending`` (outlined, not a result colour), ``good`` (green),
    ``warn`` (amber), ``bad`` (red) or ``neutral`` (an ⓘ note).
    """

    icon: str
    words: str
    tone: str
    detail: str = ""

    def to_dict(self):
        return {"icon": self.icon, "words": self.words, "tone": self.tone, "detail": self.detail}


def _split_words(text):
    """``"Too many changes. Try again shortly."`` -> ``("too many changes", "Try again shortly.")``."""
    first, _, rest = text.partition(". ")
    first = first.rstrip(".")
    return first[0].lower() + first[1:], rest.strip()


def result_text(state, reason=None, *, done="Set", waiting="", observed="", device="", unconfirmed="", app="",
                final=False):
    """The words for a command ``state`` and ``reason`` (seam S2 groups, UX rule 43).

    ``done`` is the green word for ``observed`` ("Set"; PetKit says "Fed").
    ``waiting`` and ``observed`` are optional second lines the app formats
    ("Waiting for the water heater", "55 °C · 2:05 PM"); for
    ``failed(not_applied)`` ``observed`` says what the device shows instead
    ("The heater is on Energy Saver"). ``device`` names the device in the
    ``timed_out`` line ("heater": "This shows the heater's next reading."),
    and ``unconfirmed`` replaces that line outright ("Check the bowl.").
    ``confirmed`` reads ``done`` with "Confirmed by <app>" (``app``: the app's
    name). A ``dispatched`` result that is ``final`` reads "Sent" with no
    waiting line, so it never looks like it's still going.
    Every state and every reason in :data:`REASONS` has words; anything else
    raises ``ValueError``, so a new code can't reach a screen as a code.

    A policy refusal reads "Not changed: <reason>" (or "Not allowed: ..."
    when it's about who may do it), with what to do next as the second line.
    """
    if state not in STATES:
        raise ValueError(f"unknown command state {state!r}")
    if reason is not None and reason not in REASON_WORDS:
        raise ValueError(f"no words for reason {reason!r}")
    if state == "accepted":
        return ResultText("spinner", "Sending", "pending")
    if state == "dispatched":
        return ResultText("check", "Sent", "good", "" if final else waiting)
    if state == "observed":
        return ResultText("check", done, "good", observed)
    if state == "confirmed":
        return ResultText("check", done, "good", f"Confirmed by {app}" if app else "Confirmed by the app")
    if state == "timed_out":
        if unconfirmed:
            return ResultText("clock", "Not confirmed", "warn", unconfirmed)
        whose = f"the {device}'s" if device else "the"
        return ResultText("clock", "Not confirmed", "warn", f"It may still change. This shows {whose} next reading.")
    if state == "failed":
        if reason == "superseded":
            return ResultText("info", REASON_WORDS["superseded"].rstrip("."), "neutral")
        if reason != "not_applied":
            raise ValueError(f"failed needs reason not_applied or superseded, got {reason!r}")
        return ResultText("x", "Not set", "bad", observed or REASON_WORDS["not_applied"])
    # refused
    if reason is None:
        raise ValueError("refused needs a reason")
    if reason in FAILED_REASONS:
        raise ValueError(f"{reason!r} is not a refusal reason")
    if reason in LINK_REASONS:
        return ResultText("x", "Not sent", "bad", REASON_WORDS[reason])
    lead = "Not allowed" if reason in _NOT_ALLOWED else "Not changed"
    first, rest = _split_words(REASON_WORDS[reason])
    return ResultText("info", f"{lead}: {first}", "neutral", rest)

# -- pushing from the connector --------------------------------------------------------------------

class MemoryAppliancesBackend:
    """Records what would be sent: the default, and what tests get.

    Connector ops answer as a hub with nothing connected would: ``register``
    proposes, ``mine`` is empty, ``preflight`` passes. Consumer ops
    (:data:`client`) need a hub and raise; tests install
    :class:`bdh_sdk.testing.FakeAppliances` for those.
    """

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

    def register(self, app_id, payload):
        self._keep("register", app_id, payload)
        return {"status": "proposed"}

    def mine(self, app_id, payload):
        return {"appliances": []}

    def describe(self, app_id, payload):
        return self._keep("describe", app_id, payload)

    def preflight(self, app_id, payload, timeout):
        self._keep("preflight", app_id, payload)
        return {"ok": True, "authority": MEMORY_AUTHORITY}

    def consumer(self, op, payload):
        raise RuntimeError(f"appliances.{op} needs a hub; in tests use bdh_sdk.testing.install_fake_appliances()")


#: The authority the memory backend's preflight answers with (it knows no contracts).
MEMORY_AUTHORITY = "0" * 64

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


def report(key, values, observed_at=None, source=None, *, cause=None, command=None, sampled_at=None):
    """Current sensor values for appliance ``key``; True when the hub took them.

    ``observed_at`` defaults to now. The hub checks the values against the
    appliance's contract (base type plus extension sensors). ``source`` names
    the connector's own vendor connection (``"arctic"``) when it read the
    values directly; the hub records it.

    ``command`` (the :class:`Command` being executed) binds the report to that
    attempt as evidence (seam S16.3): pass it only for a reading your own
    write caused, such as the feed record the write created. ``cause``
    (``connector_schedule`` or ``vendor_schedule``) explains a change the
    connector made on its own (S10).

    ``sampled_at`` (0.67) is when the vendor actually read these values: the
    device's or the cloud's own timestamp, never when your code packaged a
    cached copy. A hub settles a command only from a reading sampled after
    its write permit, so a report without ``sampled_at`` still updates the
    values but never confirms a command. There is no default on purpose.
    """
    _name("appliance key", key, _KEY_RE)
    payload = {"key": key, "values": check_values(values),
               "observed_at": _time("observed_at", time.time() if observed_at is None else observed_at),
               "report_sample_time": True}
    if sampled_at is not None:
        payload["sampled_at"] = _time("sampled_at", sampled_at)
    if source is not None:
        payload["source"] = check_source(source)
    if cause is not None:
        if cause not in CAUSES:
            raise ValueError(f"cause must be one of {', '.join(CAUSES)}, got {cause!r}")
        payload["cause"] = cause
    if command is not None:
        if not isinstance(command, Command):
            raise ValueError("command must be the Command being executed")
        if command.key != key:
            raise ValueError(f"command {command.command_id} is for {command.key!r}, not {key!r}")
        payload["command_id"] = command.command_id
        payload["attempt_id"] = command.attempt_id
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


# -- connector ops (seam S4) ----------------------------------------------------------------------

def _ask(op, payload):
    """``op`` through the backend; its answer, or None when the hub couldn't be asked (logged)."""
    app_id = "" if getattr(_backend, "app_from_token", False) else os.environ.get(_APP_ENV, "")
    try:
        return getattr(_backend, op)(app_id, payload)
    except Exception as exc:
        log.warning("appliances.%s not done: %s", op, getattr(exc, "code", None) or type(exc).__name__)
        return None


def register(local_id, type, name, identity=None, extends=None):
    """Propose a device the connector found to the hub; a :class:`Registration`.

    ``local_id`` is the connector's own stable id for the device (a serial
    number, say). The hub assigns the key and lists the device under Settings
    -> Connectors; it is ``proposed`` until an admin connects it, and only then
    ``connected`` (with ``key``). Calling it again for the same ``local_id`` is
    safe. ``refused`` carries a ``reason`` (``too_many``, ``unknown_type``,
    ``hub_unreachable``...). Needs the ``appliances.register`` permission.
    """
    if not isinstance(local_id, str) or not local_id.strip() or len(local_id) > MAX_LOCAL_ID:
        raise ValueError(f"local_id must be a string of 1-{MAX_LOCAL_ID} characters")
    get_type(type)
    _text("appliance name", name, MAX_TITLE)
    payload = {"local_id": local_id, "type": type, "name": name}
    if extends is not None:
        if not is_extension_id(extends):
            raise ValueError(f"extends {extends!r} is not an extension id")
        payload["extends"] = extends
    if identity is not None:
        payload["identity"] = check_identity(identity)
    res = _ask("register", payload)
    if not isinstance(res, dict) or res.get("status") not in ("proposed", "connected", "refused"):
        return Registration("refused", None, "hub_unreachable")
    return Registration(res["status"], res.get("key"), res.get("reason") or "")


def mine():
    """This install's connected appliances as :class:`ApplianceRef` objects; None if the hub couldn't say."""
    res = _ask("mine", {})
    if not isinstance(res, dict) or not isinstance(res.get("appliances"), list):
        return None
    return [ApplianceRef.from_dict(a) for a in res["appliances"]]


def describe(key, descriptor, contract_id=None):
    """Tell the hub what appliance ``key`` allows right now (seam S1 dynamic descriptor); True when taken.

    ``{"<control>": [{"id", "label"}, ...]}`` for a dynamic enum, or
    ``{"<control>": {"min"?, "max"?}}`` narrowing a static range. With
    ``contract_id`` (``"petkit.feeder/1"``) the descriptor is checked here
    too; the hub always checks it.
    """
    _name("appliance key", key, _KEY_RE)
    if contract_id is not None:
        descriptor = check_descriptor(contract(contract_id), descriptor)
    elif not isinstance(descriptor, dict):
        raise ValueError("descriptor must be a dict")
    return bool(_ask("describe", {"key": key, "descriptor": descriptor}))


#: How long :func:`preflight` waits for the hub before it fails closed.
PREFLIGHT_TIMEOUT = 1.0

#: The wall clock the send-by checks read (tests swap it to step time at each wait).
_clock = time.time


class _ExecuteScope:
    """One ``execute`` call: the command, how many preflights ran, and the runtime's permit hook."""

    def __init__(self, command, on_permit=None):
        self.command = command
        self.on_permit = on_permit
        self.preflights = 0
        self.passed = False
        self.refused = None


_SCOPE = contextvars.ContextVar("bdh_appliances_execute", default=None)


@contextlib.contextmanager
def execute_scope(command, on_permit=None):
    """Run a connector's ``execute`` for ``command`` (used by the runtime and the test harness).

    ``on_permit()`` runs after the hub granted the write permit and before
    :func:`preflight` returns; it returns a :class:`Refused` to stop the write
    (the runtime's local write guard) or None.
    """
    scope = _ExecuteScope(command, on_permit)
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def preflight(command):
    """The pre-write check (seam S15.4 plus the S4 write permit). Call it right before the vendor write.

    Returns None when the write may go ahead, or a :class:`Refused` to return
    from ``execute`` as it is, with **no** vendor write::

        def execute(appliance, cmd):
            feeder = client.read_feeder(appliance.local_id)      # reads first
            if not feeder.online:
                return ap.Refused("offline")
            refused = ap.preflight(cmd)
            if refused:
                return refused
            client.feed(feeder.id, cmd.value)                  # the single write
            return ap.Accepted()

    It fails closed: a hub error, no answer within 1 s, or an ok without the
    hub's ``authority`` (a hub without the permit-time authority check) is
    ``Refused("hub_unreachable")``; an ``authority`` other than the command's is
    ``Refused("authority_changed")``, and a send-by time that passes while it
    waits (for the hub, or to record the permit) is ``Refused("deadline")``. It may be called once per ``execute``;
    a second call raises (one write per dispatch).
    """
    scope = _SCOPE.get()
    if scope is None:
        raise RuntimeError("ap.preflight runs only inside execute (tests: bdh_sdk.testing.ExecuteHarness)")
    if not isinstance(command, Command) or command.attempt_id != scope.command.attempt_id:
        raise ValueError("ap.preflight needs the Command this execute was given")
    if scope.preflights:
        raise RuntimeError("ap.preflight already ran in this execute: one vendor write per dispatch")
    scope.preflights += 1

    def refuse(reason, message=""):
        scope.refused = Refused(reason, message)
        return scope.refused

    if _clock() >= command.send_by:
        return refuse("deadline", "The command's send-by time passed.")
    started = time.monotonic()
    res = _ask_preflight({"attempt_id": command.attempt_id, "binding_gen": command.binding_gen,
                          "auth_epoch": command.auth_epoch, "execute_results": EXECUTE_RESULTS_LEVEL})
    if res is None or time.monotonic() - started > PREFLIGHT_TIMEOUT:
        return refuse("hub_unreachable", "The hub didn't answer the pre-write check.")
    if res.get("ok") is not True:
        reason = res.get("reason")
        if reason not in CONNECTOR_REASONS:
            log.warning("appliances.preflight answered an unknown reason %r; refusing", reason)
            reason = "hub_unreachable"
        return refuse(reason)
    authority = res.get("authority")
    if not isinstance(authority, str) or not _AUTHORITY_RE.fullmatch(authority):
        # A hub without the authority check at the permit (one rolled back past it): fail closed.
        log.warning("appliances.preflight: the hub's ok carried no authority; refusing the write")
        return refuse("hub_unreachable", "The hub didn't confirm the command's authority.")
    if command.authority is not None and authority != command.authority:
        return refuse("authority_changed", "What the connector may do changed since the command was sent.")
    if scope.on_permit is not None:
        try:
            refused = scope.on_permit()
        except Exception:
            log.exception("recording the write permit failed; refusing the write")
            refused = Refused("busy", "The connector couldn't record the command.")
        if refused is not None:
            scope.refused = refused
            return refused
    if _clock() >= command.send_by:
        # The hub's answer or the permit's commit took us past send-by: no write. The permit stays
        # used (hub side and in the claim store), so no later attempt can write under it either.
        return refuse("deadline", "The command's send-by time passed before the write.")
    scope.passed = True
    return None


def _ask_preflight(payload):
    app_id = "" if getattr(_backend, "app_from_token", False) else os.environ.get(_APP_ENV, "")
    try:
        res = _backend.preflight(app_id, payload, PREFLIGHT_TIMEOUT)
    except Exception as exc:
        log.warning("appliances.preflight failed closed: %s", getattr(exc, "code", None) or type(exc).__name__)
        return None
    return res if isinstance(res, dict) else None


# -- consumer side (seam S5, S6, S9) ---------------------------------------------------------------

_TICKET_RE = re.compile(r"bdhpt1\.[A-Za-z0-9_=.-]{1,4000}")
_VID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class Ticket(str):
    """A principal ticket (the string the hub minted) plus ``vid``: the hub's visitor id of the request it
    came with (M8 §2.1). :meth:`client.command` sends the vid, and the hub refuses a page ticket whose
    session vid isn't it (``bad_ticket``), so a ticket lifted from one visitor's page can't be redeemed
    by another's request. Compares and serialises as the plain ticket string."""

    vid = ""

    def __new__(cls, value, vid=""):
        self = super().__new__(cls, value)
        self.vid = vid if isinstance(vid, str) and _VID_RE.fullmatch(vid) else ""
        return self

    def __repr__(self):
        return f"Ticket(<{len(self)} chars>, vid={self.vid!r})"  # never the ticket itself in a log

    def __reduce__(self):
        return (Ticket, (str(self), self.vid))


def _request_vid(request, value):
    """The visitor id of ``request`` (set by :class:`~bdh_sdk.identity.IdentityMiddleware` from the hub's
    signed identity); in tests that post without one, the backend's ``ticket_vid`` (the fake hub's)."""
    vid = getattr(request, "bdh_visitor_id", "") or ""
    if not vid:
        hook = getattr(_backend, "ticket_vid", None)
        if hook is not None:
            vid = hook(value) or ""
    return vid


def ticket(request):
    """The principal ticket a page sent its backend in the body field ``bdh_ticket``, or None.

    The page gets it from ``bdh.ticket({key, control, value, request_id})`` in
    ``embed.js`` and posts it with the action, in JSON or a form. Pass it to
    :meth:`client.command` with the same ``request_id``; never log or store it.
    It's a :class:`Ticket`: it carries the request's visitor id, which
    ``client.command`` sends with it (0.67; the hub requires it).
    """
    value = None
    post = getattr(request, "POST", None)
    if post is not None and hasattr(post, "get"):
        value = post.get("bdh_ticket")
    if value is None:
        content_type = getattr(request, "content_type", "") or ""
        if "json" in content_type:
            try:
                body = json.loads(request.body or b"{}")
            except (ValueError, TypeError):
                body = None
            if isinstance(body, dict):
                value = body.get("bdh_ticket")
    if isinstance(value, str) and len(value) <= MAX_TICKET and _TICKET_RE.fullmatch(value):
        return Ticket(value, _request_vid(request, value))
    return None


def _add_ticket(payload, ticket, vid=None):
    """Put ``ticket`` in ``payload`` with its visitor id (``vid`` when given, else the :class:`Ticket`'s)."""
    payload["ticket"] = str(ticket) if isinstance(ticket, str) else ticket
    if vid is None:
        vid = getattr(ticket, "vid", "") or ""
    elif not isinstance(vid, str) or not _VID_RE.fullmatch(vid):
        raise ValueError("vid must be the hub's visitor id (1-64 of A-Z a-z 0-9 _ -)")
    if vid:
        payload["vid"] = vid
    return payload


class HubError(Exception):
    """A consumer call the hub couldn't answer (``code`` is the broker's error code).

    ``maybe_sent`` is True when the hub may have acted on it anyway.
    """

    def __init__(self, message, code="error", maybe_sent=False):
        super().__init__(message)
        self.code = code
        self.maybe_sent = maybe_sent


#: Error codes of the transport, not of the hub: never a "no" from the hub.
_TRANSPORT_CODES = frozenset({"unavailable", "bad_response", "timeout"})

#: How long ``client.command`` waits before its one retry.
COMMAND_RETRY_DELAY = 0.5


def _command_answer(answer, request_id):
    """The hub's answer to the ``appliances.command`` for ``request_id``, checked; ``ValueError`` if malformed.

    The one check for every reply, first or retry: a valid :class:`CommandResult`
    (a command state needs a valid id) and, when the hub echoes a ``request_id``,
    ours. Anything else could belong to another request, so it proves nothing.
    """
    result = CommandResult.from_dict(answer)
    if "request_id" in answer and answer["request_id"] != request_id:
        raise ValueError("the answer is for another request")
    return result


def _replay_of(answer, request_id):
    """True when the hub's answer is its recorded outcome of ``request_id``, not a fresh decision."""
    return isinstance(answer, dict) and answer.get("replayed") is True and answer.get("request_id") == request_id


class _Client:
    """``ap.client``: read and command appliances through the hub (seam S6).

    Needs the matching grants (``appliances.read|history|control:<contract>``)
    or the app's own binding (S13). Commands need a principal ``ticket``.
    """

    def _call(self, op, payload):
        try:
            return _backend.consumer(op, payload)
        except (HubError, RuntimeError, AssertionError):
            # AssertionError: a test fake or harness failing the test, never "the hub didn't answer".
            raise
        except Exception as exc:
            raise HubError(f"appliances.{op} failed", getattr(exc, "code", None) or "error",
                           bool(getattr(exc, "maybe_sent", False))) from None

    def state(self, key=None, ticket=None):
        """Current state of ``key`` (or of every appliance the caller may see) as the hub returns it."""
        payload = {}
        if key is not None:
            payload["key"] = _name("appliance key", key, _KEY_RE)
        if ticket is not None:
            _add_ticket(payload, ticket)
        return self._call("state", payload)

    def history(self, key, sensor, since, until, step=None, ticket=None):
        """Readings of one sensor between ``since`` and ``until`` (31 days, 5000 points at most)."""
        payload = {"key": _name("appliance key", key, _KEY_RE), "sensor": _name("sensor id", sensor),
                   "since": _time("since", since), "until": _time("until", until)}
        if step is not None:
            payload["step"] = step
        if ticket is not None:
            _add_ticket(payload, ticket)
        return self._call("history", payload)

    def command(self, key, control, value, ticket, request_id=None, correlation_id=None, deadline_s=None, *,
                vid=None):
        """Ask the hub to set ``control`` of ``key`` to ``value``; a :class:`CommandResult` (usually ``accepted``).

        ``ticket`` is the page's principal ticket, as :func:`ticket` returns
        it: a :class:`Ticket`, whose visitor id is sent with it. ``vid``
        overrides that (a plain-string ticket has none). From 0.67 the hub
        answers a page ticket without its session's vid ``bad_ticket``.

        It never waits for the device: follow it with :meth:`wait` or
        :meth:`status`. When the hub can't be reached it tries once more with
        the same ``request_id`` (made up here when not given; the hub answers a
        replay with the original command). Then:

        - the hub answered a readable no before any attempt may have been
          sent: ``refused`` with its reason (``hub_unreachable`` when the
          reason isn't a command reason);
        - nothing reached the hub either time (no connection was made):
          ``refused(hub_unreachable)``, "Not sent";
        - once an attempt may have been sent (an answer that can't be read,
          a timeout, a 5xx), the retry settles it only with a command that
          has a valid ``command_id`` (and this ``request_id`` when the hub
          echoes one) or with a refusal the hub marks as the replay of this
          ``request_id`` (``replayed: true`` and the same ``request_id``).
          Any other answer, a readable 4xx, a fresh refusal or a result
          without a valid ``command_id`` included, says nothing about the first attempt, so it's
          ``timed_out`` with no ``command_id``, shown as "Not confirmed";
          the appliance's next reading settles it.
        """
        payload = {"key": _name("appliance key", key, _KEY_RE), "control": _name("control", control),
                   "value": value, "reasons": REASONS_LEVEL,
                   "request_id": _id("request_id", request_id) if request_id is not None
                   else "sdk-" + uuid.uuid4().hex}
        _add_ticket(payload, ticket, vid)
        if correlation_id is not None:
            payload["correlation_id"] = _id("correlation_id", correlation_id)
        if deadline_s is not None:
            if isinstance(deadline_s, bool) or not isinstance(deadline_s, (int, float)) or not 1 <= deadline_s <= 300:
                raise ValueError("deadline_s must be 1-300 seconds")
            payload["deadline_s"] = deadline_s
        maybe = False
        for attempt in range(2):
            try:
                answer = self._call("command", payload)
            except HubError as exc:
                if not exc.maybe_sent and exc.code not in _TRANSPORT_CODES:
                    if not maybe:
                        # The hub's readable no, and nothing earlier may have been sent.
                        reason = exc.code if exc.code in REASONS else "hub_unreachable"
                        return CommandResult(None, "refused", reason, time.time())
                    # A no to the retry (a disabled token, say) can come before the hub looks up
                    # the replay: it says nothing about the attempt that may have been sent.
                why = exc.code
                maybe = maybe or exc.maybe_sent or exc.code == "bad_response"
            else:
                try:
                    result = _command_answer(answer, payload["request_id"])
                except (ValueError, TypeError, KeyError, AttributeError):
                    # Not a valid answer to this request: the hub may have taken the command.
                    maybe, why = True, "bad_response"
                else:
                    if not maybe or result.state != "refused" or _replay_of(answer, payload["request_id"]):
                        return result  # a command (with its id) or the recorded refusal of this request
                    why = "refusal_not_a_replay"
            if attempt == 0:
                log.warning("appliances.command %s: no readable answer from the hub (%s); retrying once",
                            payload["request_id"], why)
                time.sleep(COMMAND_RETRY_DELAY)
        if maybe:
            return CommandResult(None, "timed_out", None, time.time())
        return CommandResult(None, "refused", "hub_unreachable", time.time())

    def status(self, command_id):
        """The :class:`CommandResult` of a command this install submitted."""
        return CommandResult.from_dict(self._call("command_status", {"id": _id("command id", command_id),
                                                                    "reasons": REASONS_LEVEL}))

    def wait(self, command_id, timeout=30.0):
        """Wait up to ``timeout`` seconds for a final state; the latest :class:`CommandResult`."""
        native = getattr(_backend, "wait", None)
        if native is not None:
            return native(command_id, timeout)
        end = time.monotonic() + timeout
        while True:
            res = self.status(command_id)
            if res.final or time.monotonic() >= end:
                return res
            time.sleep(min(2.0, max(0.0, end - time.monotonic())))

    def next_allowed(self, key, control, ticket=None):
        """When the caller may next send ``control`` (epoch seconds), or None when it may now."""
        payload = {"key": _name("appliance key", key, _KEY_RE), "control": _name("control", control)}
        if ticket is not None:
            _add_ticket(payload, ticket)
        res = self._call("next_allowed", payload) or {}
        return res.get("next_allowed_at")

    def open_commands(self, key, ticket=None):
        """This install's open (or just-finished) commands on ``key`` as :class:`CommandResult` objects.

        Tolerant: a row this SDK can't read (a reason from a newer hub, say) is
        left out and logged, so one row never hides the rest.
        """
        payload = {"key": _name("appliance key", key, _KEY_RE), "reasons": REASONS_LEVEL}
        if ticket is not None:
            _add_ticket(payload, ticket)
        res = self._call("open_commands", payload) or {}
        rows = res.get("commands", []) if isinstance(res, dict) else []
        out = []
        for row in rows if isinstance(rows, list) else []:
            try:
                out.append(CommandResult.from_dict(row))
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                log.warning("appliances.open_commands: left out a row this SDK can't read (%s)", exc)
        return out


#: The consumer client (seam S6).
client = _Client()
# -- account hooks (a connector's sign-in to its vendor's cloud) ---------------------------------

#: :attr:`AccountState.state` values.
ACCOUNT_STATES = ("ok", "needs_terms", "needs_consent", "needs_mfa", "mfa_unsupported", "mfa_locked",
                  "bad_credentials", "refused", "starting", "finishing")
#: :attr:`AccountState.purpose` values (the challenge's purpose; ``""`` with no challenge).
ACCOUNT_PURPOSES = ("", "terms", "consent", "mfa")
#: :attr:`AccountState.mfa_stage` values: ``send`` shows Send code, ``code`` the code box.
MFA_STAGES = ("", "send", "code")
#: :attr:`AccountState.mfa_reason` values.
MFA_REASONS = ("", "first", "signed_out")
#: :attr:`AccountState.last_error` values.
ACCOUNT_ERRORS = ("", "wrong_code", "expired", "send_failed", "no_answer", "too_many", "too_soon", "busy",
                  "daily_limit", "finish_failed", "save_pending", "save_failed")
#: :attr:`AccountResult.outcome` values.
ACCOUNT_OUTCOMES = ("accepted", "rejected", "stale", "no_answer", "sent", "send_failed", "finishing",
                    "wrong_code", "expired", "bad_format", "too_many", "too_soon", "locked", "busy",
                    "daily_limit", "not_lan", "error")
#: The ``action`` values of the ``account_accept`` hook.
ACCOUNT_ACTIONS = ("accept", "mfa_send", "mfa_verify")
#: Outcomes that must carry :attr:`AccountResult.retry_at` (when the admin may try again).
ACCOUNT_RETRY_OUTCOMES = ("busy", "daily_limit", "too_soon", "too_many")
#: At most this many machines in :attr:`AccountState.machines`.
MAX_ACCOUNT_MACHINES = 16
MAX_EMAIL = 254
MAX_CHALLENGE = 64
MAX_TERMS_URL = 1024
_MACHINE_RE = re.compile(r"[A-Z0-9]{6,16}")
_MFA_CODE_RE = re.compile(r"[0-9]{6}")
_MFA_CODE_STRIP = re.compile(r"[\s\-\u2013]")


def _choice(what, value, choices):
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"{what} {value!r} is not one of {choices!r}")
    return value


def _limited(what, value, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{what} must be a string of at most {limit} characters")
    return value


@dataclass(frozen=True)
class AccountState:
    """What a connector's ``account`` hook tells the hub about its cloud sign-in.

    ``machines`` lists the serials (``[A-Z0-9]{6,16}``, at most
    :data:`MAX_ACCOUNT_MACHINES`) on the account under the credential revision
    ``machines_cred_rev``; empty means unknown. The hub only lets an admin
    listen to a serial in that list, and only while ``machines_cred_rev`` is
    the current revision.
    """

    state: str
    email: str = ""
    retry_at: float | None = None
    terms_url: str = ""
    challenge: str = ""
    purpose: str = ""
    mfa_stage: str = ""
    save_until: float | None = None
    resend_at: float | None = None
    tries_left: int | None = None
    hold_until: float | None = None
    mfa_reason: str = ""
    last_error: str = ""
    machines: tuple = ()
    machines_cred_rev: str = ""

    def __post_init__(self):
        _choice("account state", self.state, ACCOUNT_STATES)
        _limited("account email", self.email, MAX_EMAIL)
        _time("account retry_at", self.retry_at, optional=True)
        _limited("account terms_url", self.terms_url, MAX_TERMS_URL)
        _limited("account challenge", self.challenge, MAX_CHALLENGE)
        _choice("account purpose", self.purpose, ACCOUNT_PURPOSES)
        if bool(self.challenge) != bool(self.purpose):
            raise ValueError("account challenge and purpose go together")
        _choice("account mfa_stage", self.mfa_stage, MFA_STAGES)
        _time("account save_until", self.save_until, optional=True)
        _time("account resend_at", self.resend_at, optional=True)
        if self.tries_left is not None:
            _gen("account tries_left", self.tries_left)
        _time("account hold_until", self.hold_until, optional=True)
        _choice("account mfa_reason", self.mfa_reason, MFA_REASONS)
        _choice("account last_error", self.last_error, ACCOUNT_ERRORS)
        machines = _tuple("account machines", self.machines)
        if len(machines) > MAX_ACCOUNT_MACHINES:
            raise ValueError(f"account machines is at most {MAX_ACCOUNT_MACHINES} entries")
        for serial in machines:
            if not isinstance(serial, str) or not _MACHINE_RE.fullmatch(serial):
                raise ValueError(f"account machine {serial!r} is not a serial")
        if len(set(machines)) != len(machines):
            raise ValueError("account machines repeats a serial")
        object.__setattr__(self, "machines", machines)
        _limited("account machines_cred_rev", self.machines_cred_rev, MAX_ID)
        if machines and not self.machines_cred_rev:
            raise ValueError("account machines needs machines_cred_rev")

    def to_dict(self):
        d = {"state": self.state}
        for name in ("email", "retry_at", "terms_url", "challenge", "purpose", "mfa_stage", "save_until",
                     "resend_at", "tries_left", "hold_until", "mfa_reason", "last_error",
                     "machines_cred_rev"):
            value = getattr(self, name)
            if value not in ("", None):
                d[name] = value
        if self.machines:
            d["machines"] = list(self.machines)
        return d

    @classmethod
    def from_dict(cls, d):
        _dict("account state", d)
        return cls(d.get("state"), _opt(d, "email", ""), d.get("retry_at"), _opt(d, "terms_url", ""),
                   _opt(d, "challenge", ""), _opt(d, "purpose", ""), _opt(d, "mfa_stage", ""),
                   d.get("save_until"), d.get("resend_at"), d.get("tries_left"), d.get("hold_until"),
                   _opt(d, "mfa_reason", ""), _opt(d, "last_error", ""), _opt(d, "machines", ()),
                   _opt(d, "machines_cred_rev", ""))


@dataclass(frozen=True)
class AccountResult:
    """What a connector's ``account_accept`` hook answers for one tap.

    ``retry_at`` (epoch seconds) says when the admin may try again, for
    ``busy``, ``daily_limit``, ``too_soon`` and ``too_many``.
    """

    outcome: str
    next_state: str = ""
    retry_at: float | None = None

    def __post_init__(self):
        _choice("account outcome", self.outcome, ACCOUNT_OUTCOMES)
        if self.next_state:
            _choice("account next_state", self.next_state, ACCOUNT_STATES)
        elif not isinstance(self.next_state, str):
            raise ValueError("account next_state must be a string")
        _time("account retry_at", self.retry_at, optional=True)
        if self.outcome in ACCOUNT_RETRY_OUTCOMES and not self.retry_at:
            raise ValueError(f"account outcome {self.outcome!r} needs retry_at")

    def to_dict(self):
        d = {"outcome": self.outcome}
        if self.next_state:
            d["next_state"] = self.next_state
        if self.retry_at is not None:
            d["retry_at"] = self.retry_at
        return d

    @classmethod
    def from_dict(cls, d):
        _dict("account result", d)
        return cls(d.get("outcome"), _opt(d, "next_state", ""), d.get("retry_at"))


def normalize_code(code):
    """A typed sign-in code as its 6 digits: spaces and dashes removed.

    Raises ``ValueError`` (the ``bad_format`` outcome) for anything else.
    """
    if not isinstance(code, str):
        raise ValueError("code must be a string")
    digits = _MFA_CODE_STRIP.sub("", code)
    if not _MFA_CODE_RE.fullmatch(digits):
        raise ValueError("code must be 6 digits")
    return digits