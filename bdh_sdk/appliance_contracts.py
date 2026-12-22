"""Appliance contracts: what an appliance type reports and which commands it takes (seam S1, S12).

A *contract* is JSON, the same in the SDK, an app's manifest, its catalog
entry and the hub's ``ApplianceContract`` row (``docs/appliance-seam.md``)::

    {"id": "petkit.feeder/1", "minor": 0, "title": "PetKit feeder",
     "extends": "pet_feeder/1", "owner": "petkit", "sensitivity": "normal",
     "rate": {"appliance_cap": "20/h"},
     "sensors": {"petkit_desiccant_days": {"kind": "num", "unit": "d"}},
     "controls": {"petkit_schedule_edit": {"type": "object", "fields": {}, "kind": "action",
                                           "confirm": "screen", "observe": None, "guest": False}}}

Base types (``lights/1``, ``pet_feeder/1``, ``water_heater/1``,
``heat_pump/1``, ``generator/1``, ``laundry/1``) live in :data:`BASE` and are owned by the hub. An app adds
an :class:`Extension` of one base type, namespaced by its own app id
(``gemstone.lights/1``); its sensors and controls start with ``<owner>_``.

The hub validates every command with :func:`check_command`, the same
function :class:`bdh_sdk.testing.FakeAppliances` uses, so a test that passes
against the fake is refused or accepted the same way on a hub.

This module does not import Django.
"""
import hashlib
import json
import math
import re
from dataclasses import dataclass, field

__all__ = [
    "BASE",
    "CONTROL_TYPES",
    "CONTROL_KINDS",
    "EXERCISE_RESULTS",
    "GENERATOR_STATES",
    "LAUNDRY_KINDS",
    "LAUNDRY_PHASES",
    "LAUNDRY_STATES",
    "PRINCIPAL_CLASSES",
    "SENSITIVE_BASES",
    "SENSITIVITIES",
    "SENSOR_KINDS",
    "SETTLE_ATTEMPT_BOUND",
    "SETTLE_NO_SENSOR",
    "SETTLE_VALUE_MATCH",
    "CommandError",
    "Contract",
    "ControlDef",
    "Extension",
    "SensorDef",
    "authority_changes",
    "base_id",
    "check_command",
    "check_descriptor",
    "effective",
    "is_additive",
    "is_extension_id",
    "parse_rate",
    "schema_digest",
    "validate_extension",
    "value_digest",
]

# Sensor value kinds. Any sensor may also be None (unavailable).
BOOL = "bool"
NUM = "num"
STR = "str"
LIST = "list"  # a list of strings
SENSOR_KINDS = (BOOL, NUM, STR, LIST)

CONTROL_TYPES = ("bool", "int", "num", "enum", "object")
CONTROL_KINDS = ("state", "action")
PRINCIPAL_CLASSES = ("guest", "admin", "hub")
SENSITIVITIES = ("normal", "sensitive")
#: Base names nobody may extend (they need their own review path first).
SENSITIVE_BASES = ("lock", "camera", "presence", "alarm_panel")

MAX_TITLE = 80
MAX_LABEL = 80
MAX_DYNAMIC = 200
MAX_DESCRIPTOR = 4096
MAX_OBSERVE_WITHIN = 3600
MAX_FIELDS = 32
MAX_STR_FIELD = 200
MAX_LIST_FIELD = 64

_NAME = r"[a-z][a-z0-9_]{0,39}"
_NAME_RE = re.compile(_NAME)
_BASE_ID_RE = re.compile(rf"({_NAME})/([1-9][0-9]{{0,3}})")
_EXT_ID_RE = re.compile(rf"({_NAME})\.({_NAME})/([1-9][0-9]{{0,3}})")
_RATE_RE = re.compile(r"([1-9][0-9]{0,5})/(s|min|h|d)")
_ENUM_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
_UNITS = {"s": 1, "min": 60, "h": 3600, "d": 86400}
_CONTROL_KEYS = frozenset({"type", "kind", "label", "unit", "min", "max", "step", "values", "fields",
                           "observe", "rate", "guest", "confirm", "alert_external"})
_CONTRACT_KEYS = frozenset({"id", "minor", "title", "extends", "owner", "sensitivity", "rate",
                            "sensors", "controls"})
_DISPLAY_KEYS = ("title", "label", "unit")

#: §13.1 settlement classes (the same letters the hub stores on a command).
SETTLE_VALUE_MATCH, SETTLE_ATTEMPT_BOUND, SETTLE_NO_SENSOR = "A", "B", "C"


class _NoObserve:
    """The ``ControlDef.observe`` default: absent, which validation refuses (§13.1: no fall-through to C)."""

    def __repr__(self):
        return "<observe not given>"

    def __reduce__(self):
        return (_no_observe, ())


def _no_observe():
    return _NO_OBSERVE


_NO_OBSERVE = _NoObserve()


class CommandError(ValueError):
    """A command the contract refuses; ``reason`` is the seam S2 code (``invalid_value``, ``unknown_control``)."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


# -- small checks ---------------------------------------------------------------------------------

def _name(what, value):
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ValueError(f"{what} {value!r} is not valid")
    return value


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _text(what, value, limit=MAX_LABEL, *, required=True):
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    if required and not value.strip():
        raise ValueError(f"{what} is required")
    if len(value) > limit:
        raise ValueError(f"{what} is at most {limit} characters")
    return value


def parse_rate(rate):
    """``"6/h"`` -> ``(6, 3600)`` (count, window seconds); ``ValueError`` for anything else."""
    m = _RATE_RE.fullmatch(rate) if isinstance(rate, str) else None
    if not m:
        raise ValueError(f"rate {rate!r} must look like 6/h (units s, min, h, d)")
    return int(m.group(1)), _UNITS[m.group(2)]


def _per_second(rate):
    count, window = parse_rate(rate)
    return count / window


def is_extension_id(contract_id):
    return isinstance(contract_id, str) and bool(_EXT_ID_RE.fullmatch(contract_id))


def base_id(contract_id):
    """The base type id of ``contract_id`` when it is a base id; None for an extension or junk."""
    return contract_id if isinstance(contract_id, str) and _BASE_ID_RE.fullmatch(contract_id) else None


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def value_digest(key, control, value):
    """Seam S1 canonical value digest (hex SHA-256) of an already-normalised command value."""
    return hashlib.sha256(_canonical({"control": control, "key": key, "value": value}).encode()).hexdigest()


# -- sensors ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SensorDef:
    """One sensor of a contract."""

    kind: str
    unit: str = ""
    required: bool = False

    def __post_init__(self):
        if self.kind not in SENSOR_KINDS:
            raise ValueError(f"sensor kind must be one of {', '.join(SENSOR_KINDS)}, got {self.kind!r}")
        if not isinstance(self.unit, str) or len(self.unit) > 16:
            raise ValueError("sensor unit must be a string of at most 16 characters")
        if not isinstance(self.required, bool):
            raise ValueError("sensor required must be True or False")

    def to_dict(self):
        return {"kind": self.kind, "unit": self.unit, "required": self.required}

    @classmethod
    def from_dict(cls, d):
        if not isinstance(d, dict) or set(d) - {"kind", "unit", "required"}:
            raise ValueError("a sensor is {kind, unit?, required?}")
        return cls(d.get("kind"), d.get("unit") or "", bool(d.get("required", False)))


# -- object fields -----------------------------------------------------------------------------------

_FIELD_TYPES = ("bool", "int", "num", "enum", "str", "list", "object")


def _check_field_def(what, f, depth=0):
    if not isinstance(f, dict) or f.get("type") not in _FIELD_TYPES:
        raise ValueError(f"{what} needs a type in {', '.join(_FIELD_TYPES)}")
    allowed = {"type", "required", "min", "max", "step", "values", "max_length", "items", "max_items",
               "fields"}
    extra = set(f) - allowed
    if extra:
        raise ValueError(f"{what} has unknown keys {sorted(extra)}")
    if "required" in f and not isinstance(f["required"], bool):
        raise ValueError(f"{what} required must be True or False")
    t = f["type"]
    if t in ("int", "num"):
        _check_range(what, f, integer=t == "int")
    elif t == "enum":
        _check_enum_values(what, f.get("values"), dynamic_ok=False)
    elif t == "str":
        n = f.get("max_length", MAX_STR_FIELD)
        if not _integer(n) or not 1 <= n <= MAX_STR_FIELD:
            raise ValueError(f"{what} max_length must be 1..{MAX_STR_FIELD}")
    elif t == "list":
        n = f.get("max_items", MAX_LIST_FIELD)
        if not _integer(n) or not 1 <= n <= MAX_LIST_FIELD:
            raise ValueError(f"{what} max_items must be 1..{MAX_LIST_FIELD}")
        if depth >= 3:
            raise ValueError(f"{what} nests too deep")
        _check_field_def(f"{what} items", f.get("items"), depth + 1)
    elif t == "object":
        if depth >= 3:
            raise ValueError(f"{what} nests too deep")
        _check_fields(what, f.get("fields", {}), depth + 1)


def _check_fields(what, fields, depth=0):
    if not isinstance(fields, dict) or len(fields) > MAX_FIELDS:
        raise ValueError(f"{what} fields must be a dict of at most {MAX_FIELDS}")
    for name, f in fields.items():
        _name(f"{what} field", name)
        _check_field_def(f"{what} field {name!r}", f, depth)


def _check_range(what, d, *, integer):
    lo, hi, step = d.get("min"), d.get("max"), d.get("step")
    ok = _integer if integer else _number
    if not ok(lo) or not ok(hi) or lo > hi:
        raise ValueError(f"{what} needs min <= max ({'integers' if integer else 'numbers'})")
    if step is not None and (not ok(step) or step <= 0):
        raise ValueError(f"{what} step must be positive")


def _check_enum_values(what, values, *, dynamic_ok=True):
    if values == "dynamic" and dynamic_ok:
        return
    if not isinstance(values, list) or not values or len(values) > MAX_DYNAMIC:
        raise ValueError(f"{what} values must be a list of 1..{MAX_DYNAMIC} strings"
                         + (' or "dynamic"' if dynamic_ok else ""))
    for v in values:
        if not isinstance(v, str) or not _ENUM_VALUE_RE.fullmatch(v):
            raise ValueError(f"{what} enum value {v!r} is not valid")
    if len(set(values)) != len(values):
        raise ValueError(f"{what} enum values must be unique")


def _field_value(what, f, value):
    t = f["type"]
    if t == "bool":
        if not isinstance(value, bool):
            raise CommandError("invalid_value", f"{what} must be true or false")
        return value
    if t in ("int", "num"):
        return _range_value(what, f, value, integer=t == "int")
    if t == "enum":
        if value not in f["values"]:
            raise CommandError("invalid_value", f"{what} must be one of {', '.join(f['values'])}")
        return value
    if t == "str":
        if not isinstance(value, str) or len(value) > f.get("max_length", MAX_STR_FIELD):
            raise CommandError("invalid_value", f"{what} must be a string of at most "
                                                f"{f.get('max_length', MAX_STR_FIELD)} characters")
        return value
    if t == "list":
        if not isinstance(value, list) or len(value) > f.get("max_items", MAX_LIST_FIELD):
            raise CommandError("invalid_value", f"{what} must be a list of at most "
                                                f"{f.get('max_items', MAX_LIST_FIELD)} items")
        return [_field_value(f"{what}[{i}]", f["items"], v) for i, v in enumerate(value)]
    return _object_value(what, f.get("fields", {}), value)


def _object_value(what, fields, value):
    if not isinstance(value, dict):
        raise CommandError("invalid_value", f"{what} must be an object")
    extra = sorted(str(k) for k in value if k not in fields)
    if extra:
        raise CommandError("invalid_value", f"{what} has unknown fields {extra}")
    out = {}
    for name, f in fields.items():
        if name not in value:
            if f.get("required"):
                raise CommandError("invalid_value", f"{what} is missing {name!r}")
            continue
        out[name] = _field_value(f"{what}.{name}", f, value[name])
    return out


def _range_value(what, d, value, *, integer, lo=None, hi=None):
    if integer and isinstance(value, float) and value.is_integer():
        value = int(value)
    if not (_integer(value) if integer else _number(value)):
        raise CommandError("invalid_value", f"{what} must be {'a whole number' if integer else 'a number'}")
    lo = d["min"] if lo is None else lo
    hi = d["max"] if hi is None else hi
    if not lo <= value <= hi:
        raise CommandError("invalid_value", f"{what} must be {lo}..{hi}")
    step = d.get("step")
    if step:
        n = (value - d["min"]) / step
        if abs(n - round(n)) > 1e-9:
            raise CommandError("invalid_value", f"{what} must be in steps of {step} from {d['min']}")
    return value


# -- controls --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ControlDef:
    """One command a contract takes (seam S1 ControlDef). Build with :meth:`from_dict`."""

    type: str
    kind: str
    label: str = ""
    unit: str = ""
    min: float | None = None
    max: float | None = None
    step: float | None = None
    values: object = None  # list of str, or "dynamic"
    fields: dict = field(default=None, hash=False)
    observe: dict | None = field(default=_NO_OBSERVE, hash=False)  # required: None means no sensor
    rate: dict = field(default_factory=dict, hash=False)
    guest: bool = False
    confirm: str | None = None
    alert_external: bool = False

    def __post_init__(self):
        if self.type not in CONTROL_TYPES:
            raise ValueError(f"control type must be one of {', '.join(CONTROL_TYPES)}, got {self.type!r}")
        if self.kind not in CONTROL_KINDS:
            raise ValueError(f"control kind must be one of {', '.join(CONTROL_KINDS)}, got {self.kind!r}")
        _text("control label", self.label, required=False)
        _text("control unit", self.unit, 16, required=False)
        d = self._raw()
        if self.type in ("int", "num"):
            _check_range("control", d, integer=self.type == "int")
        elif any(v is not None for v in (self.min, self.max, self.step)):
            raise ValueError(f"a {self.type} control has no min, max or step")
        if self.type == "enum":
            _check_enum_values("control", self.values)
        elif self.values is not None:
            raise ValueError(f"a {self.type} control has no values")
        if self.type == "object":
            _check_fields("control", self.fields if self.fields is not None else {})
            object.__setattr__(self, "fields", dict(self.fields or {}))
        elif self.fields is not None:
            raise ValueError(f"a {self.type} control has no fields")
        self._check_observe()
        self._check_rate()
        for flag in ("guest", "alert_external"):
            if not isinstance(getattr(self, flag), bool):
                raise ValueError(f"control {flag} must be True or False")
        if self.confirm not in (None, "screen"):
            raise ValueError('control confirm must be absent or "screen"')

    def _raw(self):
        return {"min": self.min, "max": self.max, "step": self.step}

    def _check_observe(self):
        o = self.observe
        if o is _NO_OBSERVE:
            # §13.1: only an explicit observe=None is "no sensor" (class C); nothing falls through to it.
            raise ValueError("control observe must be given: a dict, or None for a control with no sensor")
        if o is None:
            return
        if not isinstance(o, dict):
            raise ValueError("control observe must be null or a dict")
        extra = set(o) - {"sensor", "equals", "changes", "within", "tolerance"}
        if extra:
            raise ValueError(f"control observe has unknown keys {sorted(extra)}")
        _name("observe sensor", o.get("sensor"))
        equals, changes = o.get("equals"), o.get("changes")
        if (equals == "value") == (changes is True) or (equals not in (None, "value")) \
                or changes not in (None, True):
            raise ValueError('control observe needs exactly one of equals: "value" or changes: true')
        if changes is True and self.kind == "state":
            # A state's result is a value: "changes" can't say whether it is the one asked for.
            raise ValueError('a state control observes equals: "value", not changes')
        within = o.get("within")
        if not _integer(within) or not 1 <= within <= MAX_OBSERVE_WITHIN:
            raise ValueError(f"control observe within must be 1..{MAX_OBSERVE_WITHIN} seconds")
        if "tolerance" in o:
            tol = o["tolerance"]
            if equals != "value":
                raise ValueError("control observe tolerance needs equals")
            if tol == "half_step":
                if not self.step:
                    raise ValueError('observe tolerance "half_step" needs a control step')
            elif not _number(tol) or tol < 0:
                raise ValueError('control observe tolerance must be >= 0 or "half_step"')
        object.__setattr__(self, "observe", dict(o))

    def _check_rate(self):
        r = self.rate
        if not isinstance(r, dict):
            raise ValueError("control rate must be a dict")
        extra = set(r) - set(PRINCIPAL_CLASSES) - {"min_interval_s", "cap"}
        if extra:
            raise ValueError(f"control rate has unknown keys {sorted(extra)}")
        for k in (*PRINCIPAL_CLASSES, "cap"):
            if k in r:
                parse_rate(r[k])
        if "min_interval_s" in r and (not _integer(r["min_interval_s"]) or r["min_interval_s"] < 0):
            raise ValueError("control rate min_interval_s must be a whole number >= 0")
        object.__setattr__(self, "rate", dict(r))

    @property
    def settle_class(self):
        """§13.1: ``"A"`` (value match: ``equals``), ``"B"`` (attempt-bound: an action's ``changes``) or
        ``"C"`` (no sensor: an explicit ``observe=None``). Validation has already refused anything else."""
        if self.observe is None:
            return SETTLE_NO_SENSOR
        return SETTLE_VALUE_MATCH if self.observe.get("equals") == "value" else SETTLE_ATTEMPT_BOUND

    @property
    def tolerance(self):
        """The readback tolerance as a number (0 when exact)."""
        tol = (self.observe or {}).get("tolerance", 0)
        return (self.step or 0) / 2 if tol == "half_step" else tol

    def to_dict(self):
        d = {"type": self.type, "kind": self.kind}
        if self.label:
            d["label"] = self.label
        if self.unit:
            d["unit"] = self.unit
        for k in ("min", "max", "step", "values", "fields"):
            if getattr(self, k) is not None:
                d[k] = getattr(self, k)
        d["observe"] = dict(self.observe) if self.observe is not None else None
        if self.rate:
            d["rate"] = dict(self.rate)
        d["guest"] = self.guest
        if self.confirm:
            d["confirm"] = self.confirm
        d["alert_external"] = self.alert_external
        return d

    @classmethod
    def from_dict(cls, d):
        if not isinstance(d, dict):
            raise ValueError("a control must be a dict")
        extra = set(d) - _CONTROL_KEYS
        if extra:
            raise ValueError(f"control has unknown keys {sorted(extra)}")
        values = d.get("values")
        return cls(type=d.get("type"), kind=d.get("kind"), label=d.get("label") or "",
                   unit=d.get("unit") or "", min=d.get("min"), max=d.get("max"), step=d.get("step"),
                   values=list(values) if isinstance(values, (list, tuple)) else values,
                   fields=d.get("fields"), observe=d.get("observe", _NO_OBSERVE), rate=d.get("rate") or {},
                   guest=d.get("guest", False), confirm=d.get("confirm"),
                   alert_external=d.get("alert_external", False))


# -- contracts -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Contract:
    """A base type or an extension (seam S1). ``sensors``/``controls`` map names to defs."""

    id: str
    title: str
    sensors: dict = field(default_factory=dict, hash=False)
    controls: dict = field(default_factory=dict, hash=False)
    minor: int = 0
    extends: str | None = None
    owner: str = "hub"
    sensitivity: str = "normal"
    rate: dict = field(default_factory=dict, hash=False)

    def __post_init__(self):
        if self.extends is None:
            if not _BASE_ID_RE.fullmatch(self.id or ""):
                raise ValueError(f"base type id {self.id!r} must look like lights/1")
            if self.owner != "hub":
                raise ValueError(f"base type {self.id} must be owned by the hub")
        else:
            m = _EXT_ID_RE.fullmatch(self.id or "")
            if not m:
                raise ValueError(f"extension id {self.id!r} must look like <owner>.<name>/<major>")
            if base_id(self.extends) is None:
                raise ValueError(f"extension {self.id} must extend a base type id, got {self.extends!r}")
            if self.owner != m.group(1):
                raise ValueError(f"extension {self.id} must be owned by {m.group(1)!r}, not {self.owner!r}")
            if self.extends.partition("/")[0] in SENSITIVE_BASES:
                raise ValueError(f"{self.extends} can't be extended (sensitive)")
        if not _integer(self.minor) or self.minor < 0:
            raise ValueError(f"{self.id} minor must be a whole number >= 0")
        _text(f"{self.id} title", self.title, MAX_TITLE)
        if self.sensitivity not in SENSITIVITIES:
            raise ValueError(f"{self.id} sensitivity must be one of {', '.join(SENSITIVITIES)}")
        if not isinstance(self.rate, dict) or set(self.rate) - {"appliance_cap"}:
            raise ValueError(f"{self.id} rate may only have appliance_cap")
        if "appliance_cap" in self.rate:
            parse_rate(self.rate["appliance_cap"])
        prefix = f"{self.owner}_" if self.extends else ""
        if not isinstance(self.sensors, dict) or not isinstance(self.controls, dict):
            raise ValueError(f"{self.id} sensors and controls must be dicts")
        for what, items, cls in (("sensor", self.sensors, SensorDef), ("control", self.controls, ControlDef)):
            for name, d in items.items():
                _name(f"{self.id} {what}", name)
                if prefix and not name.startswith(prefix):
                    raise ValueError(f"{self.id} {what} {name!r} must start with {prefix!r}")
                if not isinstance(d, cls):
                    raise ValueError(f"{self.id} {what} {name!r} must be a {cls.__name__}")
        object.__setattr__(self, "sensors", dict(self.sensors))
        object.__setattr__(self, "controls", dict(self.controls))
        object.__setattr__(self, "rate", dict(self.rate))
        if self.extends is None:
            self._check_observe_sensors(self.sensors)

    def _check_observe_sensors(self, sensors):
        for name, c in self.controls.items():
            if c.observe and c.observe["sensor"] not in sensors:
                raise ValueError(f"{self.id} control {name!r} observes unknown sensor {c.observe['sensor']!r}")

    @property
    def required(self):
        return tuple(s for s, d in self.sensors.items() if d.required)

    def to_dict(self):
        return {"id": self.id, "minor": self.minor, "title": self.title, "extends": self.extends,
                "owner": self.owner, "sensitivity": self.sensitivity, "rate": dict(self.rate),
                "sensors": {s: d.to_dict() for s, d in self.sensors.items()},
                "controls": {c: d.to_dict() for c, d in self.controls.items()}}

    @classmethod
    def from_dict(cls, d):
        if not isinstance(d, dict):
            raise ValueError("a contract must be a dict")
        extra = set(d) - _CONTRACT_KEYS
        if extra:
            raise ValueError(f"contract has unknown keys {sorted(extra)}")
        sensors, controls = d.get("sensors") or {}, d.get("controls") or {}
        if not isinstance(sensors, dict) or not isinstance(controls, dict):
            raise ValueError("contract sensors and controls must be dicts")
        kind = Extension if d.get("extends") is not None else Contract
        return kind(id=d.get("id"), title=d.get("title"), minor=d.get("minor", 0),
                    extends=d.get("extends"), owner=d.get("owner", "hub"),
                    sensitivity=d.get("sensitivity", "normal"), rate=d.get("rate") or {},
                    sensors={k: SensorDef.from_dict(v) for k, v in sensors.items()},
                    controls={k: ControlDef.from_dict(v) for k, v in controls.items()})


class Extension(Contract):
    """An app's extension of a base type: ``Extension("gemstone.lights/1", "Gemstone lights",
    extends="lights/1", owner="gemstone", sensors=..., controls=...)``."""

    def __post_init__(self):
        if self.extends is None:
            raise ValueError(f"extension {self.id!r} needs extends")
        super().__post_init__()


def schema_digest(contract):
    """Seam S1 canonical schema digest (hex SHA-256) of a :class:`Contract` or its dict.

    Display keys (``title``, ``label``, ``unit``) are left out, so renaming a
    label needs no new approval.
    """
    d = contract.to_dict() if isinstance(contract, Contract) else Contract.from_dict(contract).to_dict()

    def strip(x):
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k not in _DISPLAY_KEYS}
        if isinstance(x, list):
            return [strip(v) for v in x]
        return x

    return hashlib.sha256(_canonical(strip(d)).encode()).hexdigest()


# -- base types ------------------------------------------------------------------------------------

_C = "°C"


def _ctl(**kw):
    return ControlDef.from_dict(kw)


BASE = {c.id: c for c in (
    Contract("lights/1", "Lights", sensors={
        "online": SensorDef(BOOL, required=True),
        "on": SensorDef(BOOL, required=True),
        "brightness_pct": SensorDef(NUM, "%"),
    }, controls={
        "power": _ctl(type="bool", kind="state", label="Power",
                      observe={"sensor": "on", "equals": "value", "within": 10},
                      rate={"guest": "30/min", "cap": "60/min"}, guest=True),
        "brightness_pct": _ctl(type="int", kind="state", label="Brightness", unit="%", min=1, max=100,
                               observe={"sensor": "brightness_pct", "equals": "value", "within": 10},
                               rate={"guest": "30/min", "cap": "60/min"}, guest=True),
    }),
    Contract("pet_feeder/1", "Pet feeder", sensors={
        "online": SensorDef(BOOL, required=True),
        "feeding": SensorDef(BOOL),
        "food_low": SensorDef(BOOL),
        "last_fed_at": SensorDef(NUM),
        "last_fed_portions": SensorDef(NUM),
    }, controls={
        # The feeder narrows max with its descriptor ({"feed": {"max": n}}).
        "feed": _ctl(type="int", kind="action", label="Feed", unit="portions", min=1, max=10,
                     confirm="screen", observe={"sensor": "last_fed_at", "changes": True, "within": 180},
                     rate={"min_interval_s": 120, "cap": "6/h"}, guest=False),
    }),
    Contract("water_heater/1", "Water heater", rate={"appliance_cap": "20/h"}, sensors={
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
        "mode_setting": SensorDef(STR),
        "vacation_on": SensorDef(BOOL),
    }, controls={
        # M3's data (plan §2B). The device's own grid (the Rheem board: 110-140 °F in whole °F) is
        # the connector's to enforce in translate, so the contract has no step; the readback
        # tolerance is half the board's 1 °C step. An unexplained change raises the local override.
        "mode": _ctl(type="enum", kind="state", label="Mode",
                     values=["off", "eco", "heat_pump", "high_demand", "electric"],
                     observe={"sensor": "mode_setting", "equals": "value", "within": 60},
                     rate={"admin": "6/h", "hub": "6/h"}, alert_external=True),
        "setpoint": _ctl(type="num", kind="state", label="Temperature", unit=_C, min=40, max=70,
                         observe={"sensor": "setpoint", "equals": "value", "tolerance": 0.5,
                                  "within": 60},
                         rate={"admin": "12/h", "hub": "6/h"}, alert_external=True),
        "vacation": _ctl(type="bool", kind="state", label="Vacation",
                         observe={"sensor": "vacation_on", "equals": "value", "within": 60},
                         rate={"admin": "6/h", "hub": "6/h"}, alert_external=True),
    }),
    Contract("heat_pump/1", "Heat pump", sensors={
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
    # A standby generator, monitor-only (no controls). ``state`` is one of GENERATOR_STATES;
    # ``utility_lost`` is set only from vendor evidence, otherwise None; the exercise fields
    # describe the latest judged occurrence, ``exercise_result`` one of EXERCISE_RESULTS.
    Contract("generator/1", "Generator", sensors={
        "online": SensorDef(BOOL, required=True),
        "state": SensorDef(STR, required=True),
        "running": SensorDef(BOOL),
        "utility_lost": SensorDef(BOOL),
        "battery_v": SensorDef(NUM, "V"),
        "run_hours": SensorDef(NUM, "h"),
        "last_seen_at": SensorDef(NUM),
        "exercise_due_at": SensorDef(NUM),
        "exercise_result": SensorDef(STR),
        "exercise_started_at": SensorDef(NUM),
        "exercise_minutes": SensorDef(NUM, "min"),
        "next_exercise_at": SensorDef(NUM),
        "maintenance_due": SensorDef(BOOL),
        "fault_codes": SensorDef(LIST),
    }),
    # A washer, dryer or combo, monitor-only (no controls). ``state`` is one of LAUNDRY_STATES,
    # ``kind`` one of LAUNDRY_KINDS and ``phase`` one of LAUNDRY_PHASES; times are whole seconds
    # and epoch seconds (None when not observed).
    Contract("laundry/1", "Laundry machine", sensors={
        "online": SensorDef(BOOL, required=True),
        "state": SensorDef(STR, required=True),
        "kind": SensorDef(STR),
        "cycle": SensorDef(STR),
        "phase": SensorDef(STR),
        "remaining_s": SensorDef(NUM, "s"),
        "delay_remaining_s": SensorDef(NUM, "s"),
        "door_open": SensorDef(BOOL),
        "door_locked": SensorDef(BOOL),
        "cycle_started_at": SensorDef(NUM),
        "last_finished_at": SensorDef(NUM),
        "fault_codes": SensorDef(LIST),
    }),
)}

#: ``generator/1`` ``state`` values: the engine/readiness state, never the hub's verdict.
GENERATOR_STATES = ("ready", "running", "exercising", "warning", "fault", "off", "offline", "unknown")
#: ``generator/1`` ``exercise_result`` values for the latest judged exercise occurrence.
EXERCISE_RESULTS = ("ok", "failed", "missed", "skipped", "unconfirmed", "pending")
#: ``laundry/1`` ``state``, ``kind`` and ``phase`` values.
LAUNDRY_STATES = ("off", "standby", "running", "paused", "delayed", "finished", "fault", "unknown")
LAUNDRY_KINDS = ("washer", "dryer", "combo")
LAUNDRY_PHASES = ("fill", "wash", "rinse", "spin", "drain", "dry", "cool_down", "steam", "tumble",
                  "other", "none")


# -- extensions ------------------------------------------------------------------------------------

def _as_contract(c):
    return c if isinstance(c, Contract) else Contract.from_dict(c)


def declared_app(ext):
    """The app id an :class:`Extension` (or its dict) names as its owner, or None."""
    return ext.get("owner") if isinstance(ext, dict) else getattr(ext, "owner", None)


def validate_extension(ext, owner_app_id, base_lookup=None):
    """``ext`` (an :class:`Extension` or its dict) checked for app ``owner_app_id``; returns the Extension.

    Seam S1/S12 rules: the namespace is the app id, the base exists and isn't
    reserved-sensitive, names carry the owner prefix, sensitivity isn't
    lowered and every ``observe`` names a sensor of the base or the extension.
    ``base_lookup(id) -> Contract | None`` defaults to :data:`BASE`.
    """
    ext = _as_contract(ext)
    if ext.extends is None:
        raise ValueError(f"{ext.id} is a base type, not an extension")
    if ext.owner != owner_app_id:
        raise ValueError(f"extension {ext.id} must be in the namespace of app {owner_app_id!r}")
    base = (base_lookup or BASE.get)(ext.extends)
    if base is None:
        raise ValueError(f"extension {ext.id} extends unknown base {ext.extends!r}")
    if SENSITIVITIES.index(ext.sensitivity) < SENSITIVITIES.index(base.sensitivity):
        raise ValueError(f"extension {ext.id} can't lower the sensitivity of {base.id}")
    effective(ext, base)
    return ext


def effective(ext, base=None):
    """The contract an appliance of extension ``ext`` follows: the base merged with the extension.

    The id stays the extension's. Sensitivity is the higher of the two, and
    the appliance cap the stricter one.
    """
    ext = _as_contract(ext)
    if ext.extends is None:
        return ext
    base = base or BASE.get(ext.extends)
    if base is None or base.id != ext.extends:
        raise ValueError(f"extension {ext.id} extends unknown base {ext.extends!r}")
    caps = [r["appliance_cap"] for r in (base.rate, ext.rate) if "appliance_cap" in r]
    rate = {"appliance_cap": min(caps, key=_per_second)} if caps else {}
    # Built by hand: the merged names don't all carry the owner prefix, which an Extension checks.
    sensors = {**base.sensors, **ext.sensors}
    controls = {**base.controls, **ext.controls}
    for name, c in controls.items():
        if c.observe and c.observe["sensor"] not in sensors:
            raise ValueError(f"{ext.id} control {name!r} observes unknown sensor {c.observe['sensor']!r}")
    merged = object.__new__(Extension)
    for k, v in (("id", ext.id), ("title", ext.title), ("sensors", sensors), ("controls", controls),
                 ("minor", ext.minor), ("extends", ext.extends), ("owner", ext.owner),
                 ("sensitivity", max(base.sensitivity, ext.sensitivity, key=SENSITIVITIES.index)),
                 ("rate", rate)):
        object.__setattr__(merged, k, v)
    return merged


def _range_widens(old, new):
    return new.min <= old.min and new.max >= old.max and new.step == old.step


def is_additive(old, new):
    """Whether ``new`` is an additive (minor) change of ``old``: same id, nothing removed or narrowed.

    Allowed: new optional sensors and controls, widened ranges, more enum
    values, display changes. Anything else needs a new major id.
    """
    old, new = _as_contract(old), _as_contract(new)
    if (old.id, old.extends, old.owner) != (new.id, new.extends, new.owner) or new.minor < old.minor:
        return False
    for name, s in old.sensors.items():
        n = new.sensors.get(name)
        if n is None or n.kind != s.kind or (n.required and not s.required):
            return False
    if any(s.required for name, s in new.sensors.items() if name not in old.sensors):
        return False
    for name, c in old.controls.items():
        n = new.controls.get(name)
        if n is None or (n.type, n.kind) != (c.type, c.kind) or n.observe != c.observe:
            return False
        if c.type in ("int", "num") and not _range_widens(c, n):
            return False
        if c.type == "enum":
            if (c.values == "dynamic") != (n.values == "dynamic"):
                return False
            if c.values != "dynamic" and not set(c.values) <= set(n.values):
                return False
        if c.type == "object" and not _fields_additive(c.fields, n.fields):
            return False
    return True


def _fields_additive(old, new):
    for name, f in old.items():
        n = new.get(name)
        if n is None or n.get("type") != f.get("type") or (n.get("required") and not f.get("required")):
            return False
        if f.get("type") in ("int", "num") and not (n["min"] <= f["min"] and n["max"] >= f["max"]
                                                     and n.get("step") == f.get("step")):
            return False
        if f.get("type") == "enum" and not set(f["values"]) <= set(n["values"]):
            return False
        if f.get("type") == "object" and not _fields_additive(f.get("fields", {}), n.get("fields", {})):
            return False
        if f.get("type") == "list" and f.get("items") != n.get("items"):
            return False
    return not any(n.get("required") for name, n in new.items() if name not in old)


def _looser_rate(old, new):
    """Whether rate ``new`` allows more than ``old`` (None = no limit)."""
    if old is None:
        return False
    return new is None or _per_second(new) > _per_second(old)


def authority_changes(old, new):
    """What in ``new`` gives anyone more power than ``old`` (seam S1/S12: needs admin review).

    A list of short strings, empty when nothing loosened. ``old`` may be None
    (a first install: every control is new).
    """
    new = _as_contract(new)
    if old is None:
        return [f"new control {c}" for c in new.controls] or []
    old = _as_contract(old)
    out = []
    if SENSITIVITIES.index(new.sensitivity) < SENSITIVITIES.index(old.sensitivity):
        out.append("sensitivity lowered")
    if _looser_rate(old.rate.get("appliance_cap"), new.rate.get("appliance_cap")):
        out.append("appliance cap loosened")
    for name, n in new.controls.items():
        c = old.controls.get(name)
        if c is None:
            out.append(f"new control {name}")
            continue
        if c.type in ("int", "num") and (n.min < c.min or n.max > c.max):
            out.append(f"{name}: range widened")
        if c.type == "enum" and c.values != "dynamic" and set(n.values) - set(c.values):
            out.append(f"{name}: more values")
        if n.guest and not c.guest:
            out.append(f"{name}: guests allowed")
        if c.confirm and not n.confirm:
            out.append(f"{name}: screen confirmation removed")
        for k in (*PRINCIPAL_CLASSES, "cap"):
            if _looser_rate(c.rate.get(k), n.rate.get(k)):
                out.append(f"{name}: rate {k} loosened")
        if n.rate.get("min_interval_s", 0) < c.rate.get("min_interval_s", 0):
            out.append(f"{name}: cooldown shortened")
        if c.alert_external and not n.alert_external:
            out.append(f"{name}: external-change alert removed")
        if c.type == "object" and n.fields != c.fields:
            out.append(f"{name}: fields changed")
    return out


# -- commands and descriptors ----------------------------------------------------------------------

def check_descriptor(contract, descriptor):
    """``descriptor`` (``ap.describe``'s dynamic allowed sets) checked against ``contract``; a clean copy.

    ``{"<control>": [{"id", "label"}, ...]}`` for a dynamic enum (at most
    200), or ``{"<control>": {"min"?, "max"?}}`` narrowing a static range,
    never widening it. ``ValueError`` on anything else.
    """
    contract = _as_contract(contract)
    if not isinstance(descriptor, dict):
        raise ValueError("descriptor must be a dict")
    try:
        raw = _canonical(descriptor)
    except (TypeError, ValueError):
        raise ValueError("descriptor must be JSON") from None
    if len(raw.encode()) > MAX_DESCRIPTOR:
        raise ValueError(f"descriptor is at most {MAX_DESCRIPTOR} bytes of JSON")
    out = {}
    for name, d in descriptor.items():
        c = contract.controls.get(name)
        if c is None:
            raise ValueError(f"{contract.id} has no control {name!r}")
        if c.type == "enum" and c.values == "dynamic":
            if not isinstance(d, list) or len(d) > MAX_DYNAMIC:
                raise ValueError(f"descriptor {name!r} must be a list of at most {MAX_DYNAMIC} entries")
            ids, items = set(), []
            for e in d:
                if not isinstance(e, dict) or set(e) != {"id", "label"}:
                    raise ValueError(f"descriptor {name!r} entries are {{id, label}}")
                if not isinstance(e["id"], str) or not _ENUM_VALUE_RE.fullmatch(e["id"]) or e["id"] in ids:
                    raise ValueError(f"descriptor {name!r} id {e['id']!r} is not valid or repeated")
                _text(f"descriptor {name!r} label", e["label"])
                ids.add(e["id"])
                items.append({"id": e["id"], "label": e["label"]})
            out[name] = items
        elif c.type in ("int", "num"):
            if not isinstance(d, dict) or not d or set(d) - {"min", "max"}:
                raise ValueError(f"descriptor {name!r} must be {{min?, max?}}")
            ok = _integer if c.type == "int" else _number
            lo, hi = d.get("min", c.min), d.get("max", c.max)
            if not ok(lo) or not ok(hi) or lo < c.min or hi > c.max or lo > hi:
                raise ValueError(f"descriptor {name!r} may only narrow {c.min}..{c.max}")
            out[name] = {k: d[k] for k in ("min", "max") if k in d}
        else:
            raise ValueError(f"control {name!r} takes no descriptor")
    return out


def check_command(contract, control, value, descriptor=None):
    """``value`` for ``control`` of ``contract`` checked and normalised; :class:`CommandError` if refused.

    ``descriptor`` is the appliance's latest :func:`check_descriptor` result
    (dynamic enum entries, narrowed ranges). A dynamic enum without one
    refuses every value. The reasons are ``unknown_control`` and
    ``invalid_value`` (seam S2).
    """
    contract = _as_contract(contract)
    c = contract.controls.get(control) if isinstance(control, str) else None
    if c is None:
        raise CommandError("unknown_control", f"{contract.id} has no control {control!r}")
    d = (descriptor or {}).get(control)
    what = f"{control}"
    if c.type == "bool":
        if not isinstance(value, bool):
            raise CommandError("invalid_value", f"{what} must be true or false")
        return value
    if c.type in ("int", "num"):
        d = d if isinstance(d, dict) else {}
        return _range_value(what, c._raw(), value, integer=c.type == "int",
                            lo=d.get("min", c.min), hi=d.get("max", c.max))
    if c.type == "enum":
        if not isinstance(value, str):
            raise CommandError("invalid_value", f"{what} must be a string")
        allowed = [e["id"] for e in d] if c.values == "dynamic" and isinstance(d, list) else \
            ([] if c.values == "dynamic" else c.values)
        if value not in allowed:
            raise CommandError("invalid_value", f"{what} {value!r} isn't one of the allowed values")
        return value
    return _object_value(what, c.fields or {}, value)
