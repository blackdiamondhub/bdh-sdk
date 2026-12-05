"""Scoped Home Assistant writes: the grant grammar, the reviewed service table
and the payload check, shared by the hub broker and :mod:`bdh_sdk.testing`.

A scoped grant names the service and what it may reach::

    ha.call:<domain>.<service>@<target>

    <target> := [<instance>:]<entity_id>            one exact entity
              | [<instance>:]pick:<domain>.<glob>   entities the admin picks on the hub
              | [<instance>:]approve:scene          scenes the admin approves one at a time
              | none                                a reviewed service that takes no entity

Only services in :data:`SERVICES` (plus ``notify.mobile_app_<name>``) can be
scoped. Each has a typed payload schema; :func:`check_call` rejects unknown,
malformed or conflicting fields and returns the only body the hub sends to HA.
``<service>`` may be ``*`` only with a ``pick:`` target and then means the
table's services of that domain, never another one.

Unscoped ``ha.call:<domain>.<service>`` is the *legacy* form, still parsed so
older manifests load during the transition; new grants should be scoped.
"""
import math
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase

# Policy version, recorded with each usage/shadow row on the hub. Bump it when
# the table or a schema changes what is allowed.
POLICY_VERSION = 1

MAX_TARGETS = 20
_ID = r"[a-z0-9_]+"
_ENTITY_RE = re.compile(rf"{_ID}\.{_ID}")
_GLOB_RE = re.compile(r"[a-z0-9_*]+")
_NOTIFY_RE = re.compile(r"mobile_app_[a-z0-9_]+")
_TEMPLATE_RE = re.compile(r"\{\{|\{%|\{#")

# The grammar (the table check is separate, see valid_call_grant).
GRANT_RE = re.compile(
    rf"ha\.call:(?P<domain>{_ID})\.(?P<service>{_ID}|\*)"
    rf"(?:@(?P<target>none|(?:(?P<instance>{_ID}):)?"
    rf"(?:pick:(?P<pick>{_ID}\.[a-z0-9_*]+)|(?P<approve>approve:scene)|(?P<entity>{_ID}\.{_ID}))))?"
)

# Keys that aim a call somewhere other than the checked entity list.
_TARGET_KEYS = ("entity_id", "target")
_INDIRECT_KEYS = ("area_id", "device_id", "floor_id", "label_id")

REASONS = frozenset({
    "out_of_scope", "indirect_target", "conflicting_target", "unknown_field",
    "malformed", "template", "not_reviewed", "changed", "legacy_grant", "not_ready",
    "ambiguous_grant",
})

PICK_FORBIDDEN_DOMAINS = frozenset({"scene", "script", "automation"})


class ScopeError(Exception):
    """A call the policy refuses. ``reason`` is one of :data:`REASONS`;
    ``entity`` the entity (or service) it is about, if any."""

    def __init__(self, reason, message, entity=None):
        assert reason in REASONS, reason
        super().__init__(message)
        self.reason = reason
        self.entity = entity


# --- payload field types ----------------------------------------------------

class _Field:
    required = False

    def check(self, name, value):  # pragma: no cover - interface
        raise NotImplementedError


@dataclass(frozen=True)
class Int(_Field):
    lo: int
    hi: int
    required: bool = False

    def check(self, name, value):
        # Every wrong JSON type (null, bool, float, text, array, object) is
        # "malformed", never a Python error.
        if isinstance(value, bool) or not isinstance(value, int) or not self.lo <= value <= self.hi:
            raise ScopeError("malformed", f"{name} must be a whole number {self.lo}..{self.hi}")
        return value


@dataclass(frozen=True)
class Num(_Field):
    lo: float
    hi: float
    required: bool = False
    numeric_string: bool = False  # number.set_value takes "27" as well as 27

    def check(self, name, value):
        raw = value
        if self.numeric_string and isinstance(value, str):
            if not re.fullmatch(r"-?[0-9]{1,6}(\.[0-9]{1,4})?", value):
                raise ScopeError("malformed", f"{name} must be a number")
            value = float(value)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ScopeError("malformed", f"{name} must be a number")
        # A huge JSON integer doesn't fit a float: isfinite() would overflow.
        if isinstance(value, int) and not -(10 ** 15) <= value <= 10 ** 15:
            raise ScopeError("malformed", f"{name} must be {self.lo:g}..{self.hi:g}")
        if not math.isfinite(value):
            raise ScopeError("malformed", f"{name} must be a number")
        if not self.lo <= value <= self.hi:
            raise ScopeError("malformed", f"{name} must be {self.lo:g}..{self.hi:g}")
        return raw


@dataclass(frozen=True)
class Bool(_Field):
    required: bool = False

    def check(self, name, value):
        if not isinstance(value, bool):
            raise ScopeError("malformed", f"{name} must be true or false")
        return value


@dataclass(frozen=True)
class Enum(_Field):
    values: frozenset
    required: bool = False

    def check(self, name, value):
        # Type first: an array or object isn't hashable, so "in" would raise.
        if not isinstance(value, str) or value not in self.values:
            raise ScopeError("malformed", f"{name} must be one of {sorted(self.values)}")
        return value


@dataclass(frozen=True)
class Text(_Field):
    max_len: int
    required: bool = False
    pattern: str | None = None
    not_a_command: bool = False  # notify messages: see is_command_message

    def check(self, name, value):
        if not isinstance(value, str) or not value or len(value) > self.max_len:
            raise ScopeError("malformed", f"{name} must be text of 1..{self.max_len} characters")
        if _TEMPLATE_RE.search(value):
            raise ScopeError("template", f"{name} may not contain a template")
        if self.pattern and not re.fullmatch(self.pattern, value):
            raise ScopeError("malformed", f"{name} has characters that aren't allowed")
        if self.not_a_command and is_command_message(value):
            raise ScopeError("malformed", f"{name} {value.strip()!r} is a companion-app command, "
                             "not a message")
        return value


# Message values the HA companion apps treat as commands, not text to show
# (companion.home-assistant.io/docs/notifications/notification-commands).
# Several work with no ``data`` at all, so refusing ``data`` isn't enough.
COMMAND_MESSAGES = frozenset({
    "clear_notification", "remove_channel", "request_location_update", "update_complications",
    "update_widgets", "tts",
    "command_activity", "command_app_lock", "command_auto_screen_brightness", "command_bluetooth",
    "command_ble_transmitter", "command_beacon_monitor", "command_broadcast_intent", "command_dnd",
    "command_flashlight", "command_high_accuracy_mode", "command_launch_app", "command_media",
    "command_persistent_connection", "command_ringer_mode", "command_screen_brightness_level",
    "command_screen_off_timeout", "command_screen_on", "command_stop_tts", "command_update_sensors",
    "command_volume_level", "command_webview",
})
# Any single snake_case token (word_word) looks like a command, including
# ones the apps add later; ordinary messages have spaces or no underscore.
_COMMAND_TOKEN_RE = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)+")


def is_command_message(value):
    """Whether notify ``message`` ``value`` would be taken as a companion-app command."""
    token = value.strip().casefold()
    return token in COMMAND_MESSAGES or token.startswith("command_") \
        or bool(_COMMAND_TOKEN_RE.fullmatch(token))


@dataclass(frozen=True)
class Entities(_Field):
    """A second target field (e.g. ``media_player.join``'s ``group_members``):
    every entity in it must be granted too."""
    domain: str
    required: bool = False

    def check(self, name, value):
        ids = _entity_list(value, name)
        for eid in ids:
            if eid.split(".", 1)[0] != self.domain:
                raise ScopeError("malformed", f"{name} may only list {self.domain} entities", eid)
        return list(ids)


HVAC_MODES = frozenset({"off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"})


@dataclass(frozen=True)
class Service:
    fields: dict
    min_targets: int = 1
    max_targets: int = MAX_TARGETS
    targetless: bool = False
    exclusive: tuple = ()  # groups of fields of which at most one may be given
    # Entities this service reaches indirectly need an exact approval
    # (no pick:) and, for scenes, a member hash (hub side).
    exact_only: bool = False


_NONE = {}
SERVICES = {
    ("switch", "turn_on"): Service(_NONE),
    ("switch", "turn_off"): Service(_NONE),
    ("switch", "toggle"): Service(_NONE),
    ("light", "turn_on"): Service({"brightness": Int(0, 255), "brightness_pct": Int(0, 100)},
                                  exclusive=(("brightness", "brightness_pct"),)),
    ("light", "turn_off"): Service(_NONE),
    ("light", "toggle"): Service(_NONE),
    ("cover", "open_cover"): Service(_NONE),
    ("cover", "close_cover"): Service(_NONE),
    ("cover", "stop_cover"): Service(_NONE),
    ("cover", "set_cover_position"): Service({"position": Int(0, 100, required=True)}),
    ("scene", "turn_on"): Service(_NONE, max_targets=1, exact_only=True),
    # Water heaters and the hot tub are climate entities too, hence the range.
    ("climate", "set_temperature"): Service({"temperature": Num(0, 60, required=True),
                                             "hvac_mode": Enum(HVAC_MODES)}),
    ("climate", "set_preset_mode"): Service({"preset_mode": Text(40, required=True,
                                                                 pattern=r"[A-Za-z0-9 _-]+")}),
    ("climate", "set_hvac_mode"): Service({"hvac_mode": Enum(HVAC_MODES, required=True)}),
    ("input_boolean", "turn_on"): Service(_NONE, max_targets=1, exact_only=True),
    ("input_boolean", "turn_off"): Service(_NONE, max_targets=1, exact_only=True),
    ("number", "set_value"): Service({"value": Num(-1000, 1000, required=True, numeric_string=True)}),
    ("media_player", "media_play"): Service(_NONE),
    ("media_player", "media_pause"): Service(_NONE),
    ("media_player", "media_next_track"): Service(_NONE),
    ("media_player", "media_previous_track"): Service(_NONE),
    ("media_player", "volume_set"): Service({"volume_level": Num(0, 1, required=True)}),
    ("media_player", "volume_mute"): Service({"is_volume_muted": Bool(required=True)}),
    ("media_player", "join"): Service({"group_members": Entities("media_player", required=True)},
                                      max_targets=1),
    ("media_player", "unjoin"): Service(_NONE),
}

# notify.mobile_app_<name>: HA companion-app push, an ordinary message. No
# ``data`` (it carries actions, commands and URLs on some platforms).
NOTIFY = Service({"title": Text(120), "message": Text(1000, required=True, not_a_command=True)},
                 targetless=True)


def service(domain, svc):
    """The reviewed :class:`Service` for ``domain.svc``, or None."""
    if domain == "notify":
        return NOTIFY if isinstance(svc, str) and _NOTIFY_RE.fullmatch(svc) else None
    return SERVICES.get((domain, svc))


def domain_services(domain):
    """The table's services of ``domain`` (what ``<domain>.*`` means)."""
    return sorted(s for d, s in SERVICES if d == domain)


# --- grants -----------------------------------------------------------------

@dataclass(frozen=True)
class CallGrant:
    domain: str
    service: str            # a service name or "*"
    kind: str               # "legacy" | "exact" | "pick" | "approve" | "none"
    target: str | None      # exact entity id, pick glob ("switch.*"), "approve:scene" or None
    instance: str | None    # None: the hub's default instance

    @property
    def cap(self):
        """The key the hub stores picks or scene approvals under."""
        if self.kind == "pick":
            return f"pick:{self.target}"
        if self.kind == "approve":
            return "approve:scene"
        return None


def parse_call_grant(perm):
    """The :class:`CallGrant` for an ``ha.call:`` permission, or None if it isn't one."""
    if not isinstance(perm, str):
        return None
    m = GRANT_RE.fullmatch(perm)
    if not m:
        return None
    d, s = m["domain"], m["service"]
    if m["target"] is None:
        return CallGrant(d, s, "legacy", None, None)
    if m["target"] == "none":
        return CallGrant(d, s, "none", None, None)
    inst = m["instance"]
    if m["pick"]:
        return CallGrant(d, s, "pick", m["pick"], inst)
    if m["approve"]:
        return CallGrant(d, s, "approve", "approve:scene", inst)
    return CallGrant(d, s, "exact", m["entity"], inst)


def is_legacy_call(perm):
    g = parse_call_grant(perm)
    return g is not None and g.kind == "legacy"


def call_grant_problem(perm):
    """Why ``perm`` isn't an acceptable scoped ``ha.call`` grant, or None.

    Legacy (unscoped) grants are reported as ``"legacy"``; callers decide
    whether the transition still accepts them.
    """
    g = parse_call_grant(perm)
    if g is None:
        return "not an ha.call permission"
    if g.kind == "legacy":
        return "legacy"
    if g.domain == "notify":
        if g.kind == "none":
            return None if service("notify", g.service) else f"notify.{g.service} isn't a reviewed service"
        if g.kind == "pick" and g.service == "*" and g.target.startswith("notify."):
            return None
        return "notify takes @none for one service or *@pick:notify.<glob>"
    if g.service == "*":
        if g.kind != "pick":
            return "a * service needs a pick: target"
        if not domain_services(g.domain):
            return f"no reviewed services in {g.domain}"
    else:
        spec = service(g.domain, g.service)
        if spec is None:
            return f"{g.domain}.{g.service} isn't a reviewed service"
        if spec.targetless != (g.kind == "none"):
            return "@none is only for services that take no entity" if g.kind == "none" else \
                f"{g.domain}.{g.service} takes no entity; use @none"
        if spec.exact_only and g.kind == "pick":
            return f"{g.domain} can't be picked; name each entity"
    if g.kind == "approve" and (g.domain, g.service) != ("scene", "turn_on"):
        return "approve:scene is only for scene.turn_on"
    if g.kind == "pick":
        if g.domain in PICK_FORBIDDEN_DOMAINS or g.domain.startswith("input_"):
            return f"{g.domain} can't be picked; name each entity"
        if g.target.split(".", 1)[0] != g.domain:
            return "a pick must be in the service's domain"
    if g.kind == "exact" and g.target.split(".", 1)[0] != g.domain:
        return "the entity must be in the service's domain"
    return None


def call_grants(grants):
    return [g for g in (parse_call_grant(p) for p in grants or ()) if g is not None]


# --- the call ---------------------------------------------------------------

@dataclass(frozen=True)
class CheckedCall:
    domain: str
    service: str
    targets: tuple          # entity ids the call is aimed at (notify: ("notify.<svc>",))
    extra_targets: tuple    # second target fields (group_members), also checked
    body: dict              # the only JSON body the hub sends HA


def _entity_list(value, name="entity_id"):
    if isinstance(value, str):
        ids = [value]
    elif isinstance(value, (list, tuple)):
        ids = list(value)
    else:
        raise ScopeError("malformed", f"{name} must be an entity id or a list of them")
    if not ids or len(ids) > MAX_TARGETS:
        raise ScopeError("malformed", f"{name} must list 1..{MAX_TARGETS} entities")
    for eid in ids:
        if not isinstance(eid, str):
            raise ScopeError("malformed", f"{name} must list entity ids")
        if _TEMPLATE_RE.search(eid):
            raise ScopeError("template", f"{name} may not contain a template", eid)
        if eid in ("all", "none") or "*" in eid:
            raise ScopeError("indirect_target", f"{name} {eid!r} reaches more than one entity", eid)
        if not _ENTITY_RE.fullmatch(eid):
            # "a.b, c.d" (comma lists) and anything else odd
            raise ScopeError("malformed", f"{name} {eid!r} isn't an entity id", eid)
    if len(set(ids)) != len(ids):
        raise ScopeError("malformed", f"{name} lists an entity twice")
    return tuple(ids)


def check_call(domain, svc, entity_id=None, extra_data=None):
    """Check a ``call_service`` request against the reviewed table.

    ``entity_id`` is the call's target (a string or a list); ``extra_data``
    the service data. Returns a :class:`CheckedCall` or raises
    :class:`ScopeError`. Nothing in ``extra_data`` may name a target.
    """
    if not isinstance(domain, str) or not isinstance(svc, str):
        raise ScopeError("malformed", "domain and service must be strings")
    spec = service(domain, svc)
    if spec is None:
        raise ScopeError("not_reviewed", f"{domain}.{svc} isn't a service apps may call",
                         f"{domain}.{svc}")
    if extra_data is None:
        extra_data = {}
    if not isinstance(extra_data, dict):
        raise ScopeError("malformed", "service data must be an object")
    for key in _TARGET_KEYS:
        if key in extra_data:
            raise ScopeError("conflicting_target", f"service data may not contain {key!r}; "
                             "pass the entity as the call's target")
    for key in _INDIRECT_KEYS:
        if key in extra_data:
            raise ScopeError("indirect_target", f"{key} reaches entities that can't be checked")
    unknown = sorted(str(k) for k in extra_data if k not in spec.fields)
    if unknown:
        raise ScopeError("unknown_field", f"{domain}.{svc} doesn't take {', '.join(map(str, unknown))}")
    for group in spec.exclusive:
        if sum(k in extra_data for k in group) > 1:
            raise ScopeError("malformed", f"give only one of {', '.join(group)}")
    body, extra_targets = {}, []
    for name, field in spec.fields.items():
        if name not in extra_data:
            if field.required:
                raise ScopeError("malformed", f"{domain}.{svc} needs {name}")
            continue
        value = field.check(name, extra_data[name])
        body[name] = value
        if isinstance(field, Entities):
            extra_targets.extend(value)
    if spec.targetless:
        if entity_id not in (None, [], ()):
            raise ScopeError("conflicting_target", f"{domain}.{svc} takes no entity")
        return CheckedCall(domain, svc, (f"notify.{svc}",) if domain == "notify" else (),
                           (), body)
    if entity_id is None:
        raise ScopeError("malformed", f"{domain}.{svc} needs an entity")
    ids = _entity_list(entity_id)
    if not spec.min_targets <= len(ids) <= spec.max_targets:
        raise ScopeError("malformed", f"{domain}.{svc} takes {spec.min_targets}..{spec.max_targets} entities")
    for eid in ids:
        if eid.split(".", 1)[0] != domain:
            raise ScopeError("malformed", f"{domain}.{svc} can't act on {eid}", eid)
    return CheckedCall(domain, svc, ids, tuple(extra_targets),
                       {"entity_id": ids[0] if len(ids) == 1 else list(ids), **body})


# --- matching ---------------------------------------------------------------

def _same_instance(grant_instance, instance, default):
    return (grant_instance or default) == (instance or default)


def names_service(g, domain, svc):
    """Whether :class:`CallGrant` ``g`` names ``domain.svc`` (a scoped ``*``
    names only the table's services of the domain)."""
    if g.domain != domain:
        return False
    if g.service == svc:
        return True
    if g.service != "*":
        return False
    if g.kind == "legacy":
        return True
    return g.kind == "pick" and (svc in domain_services(domain)
                                 or (domain == "notify" and service(domain, svc) is not None))


def governing(grants, domain, svc, *, instance=None, default="ha"):
    """Which grants decide ``domain.svc`` on ``instance``.

    ``"scoped"``: a valid scoped grant names the service there, and then the
    scoped grants alone decide (a legacy grant for the same service adds
    nothing). ``"legacy"``: only legacy grants name it. None: nothing does.

    Raises :class:`ScopeError` (``ambiguous_grant``) when a legacy grant
    overlaps scoped ones that can't take precedence here (scoped for another
    instance, or not valid): the hub can't tell which was meant, so it refuses.
    """
    legacy = scoped = other = False
    for perm in grants or ():
        g = parse_call_grant(perm)
        if g is None or not names_service(g, domain, svc):
            continue
        if g.kind == "legacy":
            legacy = True
        elif call_grant_problem(perm) is not None:
            other = True
        elif _same_instance(g.instance, instance, default):
            scoped = True
        else:
            other = True
    if scoped:
        return "scoped"
    if legacy and other:
        raise ScopeError("ambiguous_grant", f"{domain}.{svc} has both an unlimited grant and a "
                         "limited one that doesn't apply here; refusing rather than guessing",
                         f"{domain}.{svc}")
    return "legacy" if legacy else None


def allowed(grants, domain, svc, entity, *, instance=None, default="ha", picks=None):
    """How ``entity`` is allowed for ``domain.svc`` on ``instance``.

    Returns ``"scoped"`` (an exact grant, a pick or an approval covers it),
    ``"legacy"`` (only unscoped ``ha.call:`` grants name the service) or None.
    Scoped grants take precedence over legacy ones for the same service (see
    :func:`governing`); an ambiguous overlap is None.

    ``picks`` maps ``(instance_id, cap)`` to the set of entities the admin
    chose (``cap`` is :attr:`CallGrant.cap`). For notify, ``entity`` is
    ``"notify.<service>"``.
    """
    try:
        mode = governing(grants, domain, svc, instance=instance, default=default)
    except ScopeError:
        return None
    if mode != "scoped":
        return mode
    picks = picks or {}
    inst = instance or default
    for perm in grants or ():
        g = parse_call_grant(perm)
        if g is None or g.kind == "legacy" or not names_service(g, domain, svc):
            continue
        if call_grant_problem(perm) is not None or not _same_instance(g.instance, instance, default):
            continue
        if g.kind == "none" and domain == "notify" and entity == f"notify.{svc}":
            return "scoped"
        if g.kind == "exact" and g.target == entity:
            return "scoped"
        if g.kind in ("pick", "approve") and entity in picks.get((inst, g.cap), ()):
            if g.kind == "approve" or fnmatchcase(entity, g.target):
                return "scoped"
    return None


def authorize(grants, checked, *, instance=None, default="ha", picks=None):
    """Check every target of ``checked`` (a :class:`CheckedCall`).

    Returns ``"scoped"`` if scoped grants decide the service and cover every
    target, ``"legacy"`` if only legacy grants name the service, or raises
    :class:`ScopeError`: ``out_of_scope`` naming the first target nothing
    covers, or ``ambiguous_grant``. Indirect reach (groups, scene members) is
    the hub's job.
    """
    d, svc = checked.domain, checked.service
    mode = governing(grants, d, svc, instance=instance, default=default)
    if mode is None:
        raise ScopeError("out_of_scope", f"not allowed to call {d}.{svc}", f"{d}.{svc}")
    if mode == "legacy":
        return "legacy"
    for eid in (*checked.targets, *checked.extra_targets):
        if allowed(grants, d, svc, eid, instance=instance, default=default, picks=picks) != "scoped":
            raise ScopeError("out_of_scope", f"not allowed to {d}.{svc} {eid}", eid)
    return "scoped"


def can_call_service(grants, domain, svc):
    """Whether any grant (scoped or legacy) names ``domain.svc`` at all: the
    coarse check before targets are known."""
    for g in call_grants(grants):
        if g.domain != domain:
            continue
        if g.service == svc:
            return True
        if g.service == "*" and (g.kind == "legacy" or svc in domain_services(domain)
                                 or (domain == "notify" and service(domain, svc))):
            return True
    return False
