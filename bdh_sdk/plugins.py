"""Plugin contract for Black Diamond Hub apps.

Every app (built-in or installed from its own repo) describes itself with a
single ``PluginSpec``. The hub reads these specs to add the app to
INSTALLED_APPS, mount its URLs and put its tiles on the homepage.

This module is the public surface that plugin repos import, so it must stay
free of Django model/settings imports: specs are loaded while settings are
still being built.
"""
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from importlib import import_module

log = logging.getLogger(__name__)

# 2: apps run in their own container and reach the hub through the broker.
API_VERSION = 2

# Container manifest. "none" has no network except the hub broker,
# "outbound" adds internet access through the egress proxy, "lan" runs on
# the host network (admin must approve; needed for multicast discovery).
NETWORK_NONE = "none"
NETWORK_OUTBOUND = "outbound"
NETWORK_LAN = "lan"
NETWORKS = frozenset({NETWORK_NONE, NETWORK_OUTBOUND, NETWORK_LAN})

# "always" apps keep running (background work, live events); "on_demand"
# apps are started by the first request and stopped when idle.
LIFECYCLE_ALWAYS = "always"
LIFECYCLE_ON_DEMAND = "on_demand"
LIFECYCLES = frozenset({LIFECYCLE_ALWAYS, LIFECYCLE_ON_DEMAND})

# How stale (seconds) an on_demand app's tile status, stats etc. may get
# before the hub wakes it to refresh them. 0 = the hub's default.
MIN_WAKE_EVERY = 5 * 60
MAX_WAKE_EVERY = 7 * 24 * 3600

DEFAULT_MEMORY_MB = 96
MIN_MEMORY_MB = 48
MAX_MEMORY_MB = 256

# Helper containers the platform knows how to run next to an app.
COMPANIONS = frozenset({"go2rtc", "aec"})

# What an app is. A connector reads (and may command) vendor appliances for the hub
# (bdh_sdk.appliances). The kind is derived: "connector" for a connector with no pages, else "app";
# what an app can do is its manifest's ``capabilities``.
KIND_APP = "app"
KIND_CONNECTOR = "connector"
KINDS = frozenset({KIND_APP, KIND_CONNECTOR})
# Capabilities (manifest only, derived from the spec).
CAP_UI = "ui"
CAP_TOOLS = "tools"
CAP_CONNECTOR = "connector"
# Where a connector's appliance data comes from: the hub's device link ("bridge": mapping + decode),
# the connector itself ("self": it reports and executes), or both ("hybrid").
SOURCE_KINDS = ("bridge", "self", "hybrid")

# Permissions an app can request; the admin approves a subset.
#   ha.read:<entity glob>        read states/history, e.g. ha.read:sensor.*
#   ha.call:<domain>.<service>@<target>
#                                call a reviewed service on named entities, e.g.
#                                ha.call:switch.turn_on@switch.office_tv_socket_1,
#                                ha.call:light.*@pick:light.* (the admin picks),
#                                ha.call:scene.turn_on@approve:scene,
#                                ha.call:notify.mobile_app_x@none (bdh_sdk.ha_scope)
#   ha.call:<domain>.<service>   legacy: any entity; refused once hubs stop accepting it
#   events.publish:<topic glob>  publish hub events
#   events.subscribe:<topic glob>
#   alerts, speakers, media      raise popups, announce, upload media to HA
#   displays.read                see which screens are checking in (bdh_sdk.displays)
#   stays.read                   see who is staying (bdh_sdk.stays)
#   tools                        run assistant sessions over the apps' tools (bdh_sdk.tools)
#   assistant.control            turn the voice assistant on or off (bdh_sdk.assistant)
#   notify.phone                 push notifications to the admin's phone (bdh_sdk.notify)
#   prefs.read                   household preferences in admin conversations' run_tool calls (bdh_sdk.prefs)
#   appliances.report            a connector pushes its appliances' values, events and signals (bdh_sdk.appliances)
#   appliances.register          a connector proposes devices it found (bdh_sdk.appliances.register)
#   appliances.read:<contract|*>     read appliances of a contract (bdh_sdk.appliances.client.state)
#   appliances.history:<contract|*>  read their history (client.history)
#   appliances.control:<contract>[.<control|*>]
#                                command them, with a principal's ticket (client.command); a bare
#                                contract means every control. "*" never covers a sensitive contract.
#   unifi.route:<route>          see and (with an admin's action ticket) switch the TVs on a network route the
#                                hub manages, e.g. unifi.route:tvs_via_usa (bdh_sdk.network_routes)
#   reads:<contract id>          read other apps' datasets of a contract, e.g. reads:calendar.upcoming/1
#                                (bdh_sdk.contracts; added for each reads={"contract", "why"} entry)
_ENTITY_GLOB = r"[a-z0-9_*]+(\.[a-z0-9_*]+)?"
_HA_PATH_RE = re.compile(r"(scheduled|on_demand):[a-z0-9_]{1,40}")
_TOPIC_GLOB = r"[A-Za-z0-9_./*#+-]+"
# A data contract id: dotted lowercase name, "/", major version (calendar.upcoming/1).
CONTRACT_ID = r"[a-z][a-z0-9_]*(\.[a-z0-9_]+)+/[0-9]+"
_CONTRACT_ID_RE = re.compile(CONTRACT_ID)
READS_PREFIX = "reads:"
# An appliance contract id: a base type (water_heater/1) or an extension (gemstone.lights/1).
APPLIANCE_CONTRACT_ID = r"[a-z][a-z0-9_]{0,39}(\.[a-z][a-z0-9_]{0,39})?/[1-9][0-9]{0,3}"
_APPLIANCE_PERMISSION = (rf"appliances\.(read|history):({APPLIANCE_CONTRACT_ID}|\*)"
                         rf"|appliances\.control:{APPLIANCE_CONTRACT_ID}(\.([a-z][a-z0-9_]{{0,39}}|\*))?")
_PERMISSION_RE = re.compile(
    rf"(ha\.read:{_ENTITY_GLOB}"
    r"|ha\.call:[a-z0-9_]+\.([a-z0-9_]+|\*)"
    r"(@(none|([a-z0-9_]+:)?(pick:[a-z0-9_]+\.[a-z0-9_*]+|approve:scene|[a-z0-9_]+\.[a-z0-9_]+)))?"
    rf"|events\.(publish|subscribe):{_TOPIC_GLOB}"
    r"|alerts|speakers|media|displays\.read|stays\.read|tools|assistant\.control|notify\.phone|prefs\.read"
    rf"|appliances\.report|appliances\.register|{_APPLIANCE_PERMISSION}|reads:{CONTRACT_ID}"
    r"|unifi\.route:[a-z][a-z0-9_]{0,39})"
)


def valid_contract_id(contract: str) -> bool:
    return isinstance(contract, str) and bool(_CONTRACT_ID_RE.fullmatch(contract))


def valid_permission(perm: str) -> bool:
    """Whether ``perm`` is a permission an app may request.

    A scoped ``ha.call:<d>.<s>@<target>`` must also fit the reviewed service
    table (:func:`bdh_sdk.ha_scope.call_grant_problem`). The unscoped
    ``ha.call:<d>.<s>`` still parses during the transition (see
    :func:`legacy_permissions`).
    """
    if not isinstance(perm, str) or not _PERMISSION_RE.fullmatch(perm):
        return False
    if perm.startswith("ha.call:") and "@" in perm:
        from .ha_scope import call_grant_problem
        return call_grant_problem(perm) is None
    return True


def legacy_permissions(perms) -> list:
    """The unscoped ``ha.call:`` permissions in ``perms`` (they reach any entity)."""
    from .ha_scope import is_legacy_call
    return [p for p in perms or () if is_legacy_call(p)]


def permission_problem(perm) -> str | None:
    """Why ``perm`` isn't valid, in words, or None."""
    if valid_permission(perm):
        return None
    if isinstance(perm, str) and perm.startswith("ha.call:") and "@" in perm:
        from .ha_scope import call_grant_problem
        return call_grant_problem(perm)
    return "not a permission"


_APPLIANCE_PERM_RE = re.compile(
    rf"appliances\.(?P<op>read|history|control):(?P<contract>{APPLIANCE_CONTRACT_ID}|\*)"
    r"(\.(?P<control>[a-z][a-z0-9_]{0,39}|\*))?")


def parse_appliance_permission(perm):
    """``(op, contract, control)`` of an ``appliances.read|history|control:`` grant, else None.

    ``contract`` is an id or ``"*"`` (read and history only); ``control`` is a
    name, ``"*"`` or None (every control) and only ever set for ``control``.
    """
    m = _APPLIANCE_PERM_RE.fullmatch(perm) if isinstance(perm, str) else None
    if m is None or not valid_permission(perm):
        return None
    return m.group("op"), m.group("contract"), m.group("control")


def appliance_permission_covers(perm, op, contract_id, control=None, sensitivity="normal"):
    """Whether grant ``perm`` lets an app ``op`` (``read``, ``history``, ``control``) ``contract_id``.

    For ``control`` it must name the contract, and either no control, ``*`` or
    ``control``. A ``*`` contract covers normal-sensitivity contracts only.
    """
    parsed = parse_appliance_permission(perm)
    if parsed is None or parsed[0] != op:
        return False
    _, contract, ctl = parsed
    if contract == "*":
        if sensitivity != "normal":
            return False
    elif contract != contract_id:
        return False
    if op != "control":
        return True
    return ctl is None or ctl == "*" or ctl == control

# Shares an app publishes for other apps (see bdh_sdk.shares).
_SHARE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_DOTTED_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")
_MIME_RE = re.compile(r"[a-z]+/[a-z0-9.+-]+")
SHARE_KEYS = frozenset({"name", "type", "title"})
SHARE_OPTIONAL_KEYS = frozenset({"contract"})
MAX_SHARE_TITLE = 80
CONTRACT_TYPE = "application/json"
READ_KEYS = frozenset({"contract", "why"})
MAX_READ_WHY = 120


def valid_mime(mime: str) -> bool:
    return isinstance(mime, str) and bool(_MIME_RE.fullmatch(mime))

# Entry point group that separately installed apps register their spec under.
ENTRY_POINT_GROUP = "blackdiamondhub.plugins"

# Modes are the viewer's role: who is looking at a page, a tile or an
# assistant session. Today a hub has two, "guest" (nobody signed in) and
# "admin" (a signed-in staff user). A ``modes`` set (Tile, Shortcut, Tool)
# lists the roles allowed to see or use something; a later hub may add roles
# (say "family") without changing that shape. Whether a stay is in progress
# isn't a role: read it from ``stays.current`` (or the ``stay`` hook).
GUEST = "guest"
ADMIN = "admin"
ROLES = frozenset({GUEST, ADMIN})
ALL_MODES = ROLES
ADMIN_ONLY = frozenset({ADMIN})


def roles(modes, what="modes"):
    """``modes`` as a frozenset of roles; ValueError for a string or a name that isn't a role."""
    if isinstance(modes, str):
        raise ValueError(f"{what} must be a set of roles, not a string")
    out = frozenset(modes)
    unknown = out - ROLES
    if unknown:
        raise ValueError(f"{what}: unknown roles {sorted(unknown)} (roles: {sorted(ROLES)})")
    return out


def allows(modes, mode):
    """Whether a ``modes`` set lets a viewer in role ``mode`` see or use the thing."""
    return mode in modes

# Homepage sections, in display order.
SECTIONS = {
    "mountain": "On the mountain",
    "lodge": "In the lodge",
    "more": "More",
}


@dataclass(frozen=True)
class Tile:
    """A homepage tile that links to one of the app's pages.

    ``modes`` only controls where the tile is shown. Views behind an
    admin-only tile must still enforce sign-in themselves.
    """

    title: str
    url_name: str
    icon: str  # static path, e.g. "wifi/hub/icon.svg"
    section: str
    subtitle: str = ""
    order: int = 100
    modes: frozenset = ALL_MODES
    # Shown instead of ``icon`` while the app's status level is ON, e.g. a
    # fireplace with animated flames. Same kind of static path as ``icon``.
    icon_on: str = ""

    def __post_init__(self):
        object.__setattr__(self, "modes", roles(self.modes, f"tile {self.title!r} modes"))


# Status levels. "on" highlights something that is running (lights on, lifts
# open), "warn" flags a problem the user may want to look at.
INFO = "info"
ON = "on"
WARN = "warn"
STATUS_LEVELS = frozenset({INFO, ON, WARN})


@dataclass(frozen=True)
class Action:
    """A button on a status row or tile, handled by the ``run_action`` hook."""

    id: str
    icon: str  # Font Awesome classes, e.g. "fa-solid fa-pause"
    label: str = ""  # accessible name; the button shows only the icon
    primary: bool = False  # drawn in the accent colour
    # Drawn but not pressable (e.g. volume up at a limit); the hub refuses it.
    # Presentation only: the app's handler must still enforce its own limits.
    disabled: bool = False


# A row's stepper readout is at most this many characters ("Max 27%").
STEPPER_TEXT_MAX = 8
# A row with a stepper has at most this many regular actions beside it.
STEPPER_MAX_ACTIONS = 2


@dataclass(frozen=True)
class Stepper:
    """A ``[down] text [up]`` control on a status row's second line.

    For a small relative change, e.g. volume in 5% steps. ``text`` is the
    value as the app last read it ("35%", "Max 27%"; at most
    :data:`STEPPER_TEXT_MAX` characters). ``down`` and ``up`` reach
    ``run_action`` like row actions, but only from the homepage: the
    assistant and MCP never get them as tools. A row with a stepper may have
    at most :data:`STEPPER_MAX_ACTIONS` regular actions. A stepper that
    breaks a rule is dropped and its row is kept.
    """

    down: Action
    up: Action
    text: str
    icon: str = ""  # optional Font Awesome glyph before the text


@dataclass(frozen=True)
class StatusRow:
    """One live item on a tile, e.g. a speaker group that is playing.

    ``image`` is a URL the screen's browser can load. ``dimmed`` greys the
    row out (paused, idle). With ``ends_at`` (epoch seconds) a ``{left}`` in
    ``detail`` becomes the time left (``4:05``) and the screen counts it down
    every second by itself.
    """

    id: str
    title: str
    detail: str = ""
    image: str = ""
    dimmed: bool = False
    actions: tuple[Action, ...] = ()
    ends_at: float | None = None
    # Drawn on a second line under the row; homepage only (see Stepper).
    stepper: Stepper | None = None


@dataclass(frozen=True)
class Status:
    """A one-line summary shown on the app's homepage tile.

    With ``rows`` the tile shows them, sized to fit the tile, each with its
    own buttons; ``actions`` are tile-wide buttons, shown when the tile is
    too small for rows. ``refresh`` (seconds) asks the homepage to check
    again that often while this status is showing, for things that change
    quickly; leave it None for the normal once a minute. ``ends_at`` counts
    down a ``{left}`` in ``text``, as for :class:`StatusRow`.

    With ``readings`` (and no ``rows``) the tile shows the first one big and
    the rest as small stats, e.g. the temperature up the mountain.
    """

    text: str
    level: str = INFO
    rows: tuple[StatusRow, ...] = ()
    actions: tuple[Action, ...] = ()
    refresh: int | None = None
    ends_at: float | None = None
    readings: tuple["Reading", ...] = ()
    # False when the app couldn't read its source just now and built this
    # status from older or partial data. The homepage then doesn't take it
    # as confirming a button press.
    fresh: bool = True


@dataclass(frozen=True)
class Shortcut:
    """A one-tap action shown in the homepage quick actions row.

    Shortcuts are admin-only unless the app lists other modes explicitly,
    because guests don't sign in.
    """

    id: str
    title: str
    icon: str  # Font Awesome classes, e.g. "fa-solid fa-film"
    order: int = 100
    modes: frozenset = ADMIN_ONLY

    def __post_init__(self):
        object.__setattr__(self, "modes", roles(self.modes, f"shortcut {self.id!r} modes"))


@dataclass(frozen=True)
class Stay:
    """The guests currently staying at the lodge.

    Use timezone-aware datetimes. Don't put door codes or other secrets here:
    the homepage shows these fields on a kiosk anyone can walk up to.
    """

    guest: str
    arrival: datetime | None = None
    checkout: datetime | None = None
    # An admin stay: the homepage acts as signed in as admin while it lasts.
    # Which stays those are is up to the app that reports them.
    admin: bool = False
    # A permanent id from the app that reports stays (e.g. a UUID), so the
    # stay keeps its key when its guest name or arrival is edited. Opaque: no
    # names in it. Without one the key comes from the guest and arrival.
    id: str = ""

    def __post_init__(self):
        object.__setattr__(self, "admin", bool(self.admin))


def stay_is_admin(value):
    """Whether a stay dict (hub or hook JSON) is an admin stay."""
    return isinstance(value, dict) and bool(value.get("admin"))


@dataclass(frozen=True)
class Reading:
    """A labelled value on the lodge card or a tile, e.g. ``Reading("Hot tub", 39, "C")``.

    Temperatures use unit ``"C"`` so the hub can show them in the visitor's
    chosen units.
    """

    label: str
    value: float | str
    unit: str = ""


@dataclass(frozen=True)
class Card:
    """The lodge card at the top of the homepage.

    ``alerts`` are problems worth acting on; tapping the card opens
    ``url_name``. The hub hides both from guests.
    """

    title: str
    detail: str = ""
    readings: tuple[Reading, ...] = ()
    alerts: tuple[str, ...] = ()
    url_name: str | None = None
    level: str = INFO


# Setting types an app can declare. The hub draws the matching control.
BOOL = "bool"
INT = "int"
STR = "str"
CHOICE = "choice"
TIME = "time"  # "HH:MM", 24-hour
MULTI = "multi"  # a list of values picked from the choices (checkboxes)
SECRET = "secret"  # write-only; stored encrypted, read with bdh_sdk.secrets.get
TEXT = "text"  # one paragraph of plain text with a required max_length (bdh_sdk.settings.normalize_text)
SETTING_TYPES = frozenset({BOOL, INT, STR, CHOICE, TIME, MULTI, SECRET, TEXT})
TEXT_MAX_LENGTH = 2000  # the largest max_length a text setting may declare
PLACEHOLDER_MAX = 120  # the longest placeholder a text setting may declare


def _call(path):
    module, _, name = path.rpartition(".")
    return getattr(import_module(module), name)()


def as_list(raw):
    """Parse a ``multi`` value: a list, a JSON list or comma-separated text.

    ``None`` (an unset setting) is an empty list.
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        text = str(raw).strip()
        if text.startswith("["):
            try:
                items = json.loads(text)
            except ValueError:
                raise ValueError("Must be a list.") from None
            if not isinstance(items, list):
                raise ValueError("Must be a list.")
        else:
            items = text.split(",")
    return list(dict.fromkeys(str(i).strip() for i in items if str(i).strip()))


@dataclass(frozen=True)
class Setting:
    """A setting the hub lets admins change on its Settings page.

    The saved value wins over the environment, so the environment (or
    ``default``) becomes the fallback. Read it with
    ``bdh_sdk.settings.app_setting(app_id, key, default)`` as usual.

    Passwords, API keys and tokens use ``type=SECRET``: the hub keeps them
    encrypted in its secret store, shows only whether one is set (never the
    value) and leaves them out of exports. Read one with
    ``bdh_sdk.secrets.get(key)``, not ``app_setting``. A secret has no
    ``default``.

    ``choices`` (for ``choice`` and ``multi``) is a tuple of values or
    ``(value, label)`` pairs. ``choices_from`` is instead the dotted path of a
    zero-argument callable returning them, for options only known at run
    time (e.g. the speakers on the network); it is called each time the
    Settings page is drawn. A ``multi`` setting is a list of picked values;
    with ``choices_from`` it may keep values the callable no longer returns,
    so a device that is offline right now stays picked.
    ``minimum``/``maximum`` bound ``int`` settings; ``unit`` is shown after
    the input (e.g. "min").

    ``type=TEXT`` is one paragraph of plain text, drawn as a field that grows
    to fit with a character counter. It needs ``max_length`` (an ``int`` from
    1 to ``TEXT_MAX_LENGTH``) and may have a ``placeholder`` (one clean line
    of at most ``PLACEHOLDER_MAX`` characters). The value is stored as
    :func:`bdh_sdk.settings.normalize_text` returns it; read it back through
    ``normalize_text`` too. ``max_length`` and ``placeholder`` belong only to
    ``text`` settings.

    ``site_facts_note=True`` asks the hub to show, under the field, what the
    hub already tells apps about the place (its name and General -> City),
    so the admin doesn't repeat them.
    """

    key: str
    label: str
    type: str = STR
    default: object = None
    help: str = ""
    choices: tuple = ()
    choices_from: str = ""
    minimum: int | None = None
    maximum: int | None = None
    unit: str = ""
    max_length: int | None = None
    placeholder: str = ""
    site_facts_note: bool = False

    def __post_init__(self):
        if self.type not in SETTING_TYPES:
            raise ValueError(f"setting {self.key!r} has unknown type {self.type!r}")
        if self.type in (CHOICE, MULTI) and not (self.choices or self.choices_from):
            raise ValueError(f"{self.type} setting {self.key!r} needs choices or choices_from")
        if self.type == SECRET and self.default is not None:
            raise ValueError(f"secret setting {self.key!r} can't have a default")
        if type(self.site_facts_note) is not bool:
            raise ValueError(f"setting {self.key!r}: site_facts_note must be True or False")
        if self.type == TEXT:
            self._check_text()
        elif self.max_length is not None or self.placeholder != "":
            raise ValueError(f"setting {self.key!r}: max_length and placeholder are only for text settings")

    def _check_text(self):
        from .settings import normalize_text

        n = self.max_length
        if type(n) is not int or not 1 <= n <= TEXT_MAX_LENGTH:
            raise ValueError(f"text setting {self.key!r} needs max_length, a whole number "
                             f"from 1 to {TEXT_MAX_LENGTH}")
        if type(self.placeholder) is not str or normalize_text(self.placeholder, PLACEHOLDER_MAX) != self.placeholder:
            raise ValueError(f"text setting {self.key!r}: placeholder must be one clean line of at most "
                             f"{PLACEHOLDER_MAX} characters")
        if self.default is not None and normalize_text(self.default, n) != self.default:
            raise ValueError(f"text setting {self.key!r}: default must be text that is already normalised "
                             f"and at most {n} characters")

    @property
    def options(self) -> tuple:
        """The choices as ``(value, label)`` pairs; ``()`` if ``choices_from`` fails."""
        choices = self.choices
        if self.choices_from:
            try:
                choices = tuple(_call(self.choices_from))
            except Exception:
                log.warning("choices for setting %r failed", self.key, exc_info=True)
                return ()
        return tuple(c if isinstance(c, tuple) else (c, str(c)) for c in choices)

    def parse(self, raw):
        """Turn form or environment input into a value of this setting's type.

        Raises ``ValueError`` with a message fit to show next to the field.
        """
        if self.type == BOOL:
            if isinstance(raw, bool):
                return raw
            text = str(raw).strip().lower()
            if text in {"1", "true", "yes", "on"}:
                return True
            if text in {"0", "false", "no", "off", ""}:
                return False
            raise ValueError("Must be on or off.")
        if self.type == INT:
            try:
                value = int(str(raw).strip())
            except ValueError:
                raise ValueError("Must be a whole number.") from None
            if self.minimum is not None and value < self.minimum:
                raise ValueError(f"Must be at least {self.minimum}.")
            if self.maximum is not None and value > self.maximum:
                raise ValueError(f"Must be at most {self.maximum}.")
            return value
        if self.type == MULTI:
            values = as_list(raw)
            if not self.choices_from:
                known = {str(v) for v, _label in self.options}
                if any(v not in known for v in values):
                    raise ValueError("Pick from the options.")
            return values
        if self.type == SECRET:
            value = str(raw)
            if len(value) > 8192:
                raise ValueError("Too long.")
            return value
        if self.type == TEXT:
            from .settings import clean_text

            text = clean_text(raw)
            if text is None:
                raise ValueError("Must be text.")
            if len(text) > self.max_length:
                raise ValueError(f"Too long: {len(text)} characters, {self.max_length} at most.")
            return text
        text = str(raw).strip()
        if self.type == CHOICE:
            for value, _label in self.options:
                if text == str(value):
                    return value
            raise ValueError("Pick one of the options.")
        if self.type == TIME:
            hours, sep, minutes = text.partition(":")
            if (sep and hours.isdigit() and minutes.isdigit() and len(minutes) == 2
                    and int(hours) < 24 and int(minutes) < 60):
                return f"{int(hours):02d}:{minutes}"
            raise ValueError("Must be a time like 23:00.")
        return text


@dataclass(frozen=True)
class SettingsPage:
    """A settings page the app draws itself, linked from its section on the
    hub's Settings page (for things a flat list of settings can't hold, like
    a list of calendar feeds).

    ``url_name`` is a Django URL name reversed by the hub (e.g.
    ``"calendar:feeds"``). The view must check ``bdh_sdk.auth.is_admin``
    itself. To share the hub's look, its template can extend
    ``hub_settings/_layout.html`` and fill ``{% block section %}``; the hub
    supplies the navigation context.
    """

    title: str
    url_name: str
    subtitle: str = ""
    icon: str = "fas fa-sliders"

    def __post_init__(self):
        if not self.title or not self.url_name:
            raise ValueError("SettingsPage needs a title and a url_name")


@dataclass(frozen=True)
class PluginSpec:
    """Describes one hub app.

    ``id`` is permanent: it names the URL prefix by default and will
    namespace the app's settings and data in future.

    The hooks are dotted paths so this module stays importable before
    Django is set up. They are resolved on first use:

    - ``status``: ``() -> Status | None``. Called in a worker thread with a
      timeout; return None when there is nothing worth showing.
    - ``shortcuts``: ``() -> iterable of Shortcut``.
    - ``run_shortcut``: ``(shortcut_id) -> str | None``. Runs a shortcut the
      hub has already checked is offered in the caller's mode. Raise to
      report failure; the optional return value is shown to the user.
    - ``run_action``: ``(row_id, action_id) -> str | None``. Runs a button
      from the app's current ``Status``; ``row_id`` is ``""`` for a
      tile-wide action. The hub has already checked the status offers it.
      Accepts an optional ``mode`` argument like ``status``. Stepper ids
      arrive only from the homepage; disabled actions never arrive. Both
      are presentation: check limits again in the handler.
    - ``websocket_routes``: a list of Channels URL patterns (e.g.
      ``"myapp.routing.websocket_urlpatterns"``). Imported by the ASGI
      application after Django is set up and mounted under the shared
      websocket router.
    - ``stay``: ``() -> Stay | None``. Reports the stay in progress, if any;
      the homepage welcomes the guest while one is reported. Called like
      ``status`` (worker thread, timeout, cached briefly).
    - ``card``: ``() -> Card | None``. The lodge card shown at the top of
      the homepage in every mode; the first app that provides one is used.
      Called like ``status``.
    - ``tools``: ``() -> iterable of Tool`` (:class:`bdh_sdk.tools.Tool`),
      what the hub's assistant may look up or do through the app. Called
      like ``status`` and accepts an optional ``mode`` argument too.
    - ``run_tool``: ``(tool_id, args) -> str | dict | list | ToolResult | None``. Runs a
      tool the hub has already checked is offered in the session's mode,
      with ``args`` validated against its ``params``. Return a short
      JSON-serialisable result for the model, or a
      :class:`bdh_sdk.tools.ToolResult` to also show or open one of the
      app's pages on the screen being talked to; raise
      :class:`bdh_sdk.tools.ToolError` with a message it may pass on, or
      anything else for a bare failure. Accepts an optional ``mode``
      argument. ``tools`` and ``run_tool`` come together.
    - ``occupancy`` / ``occupancy_status``: the app knows what "away",
      "preparing" and "home" mean for its devices; see
      :mod:`bdh_sdk.occupancy`. They come together, the app must be
      ``lifecycle="always"`` (the work runs in the background), and
      ``occupancy_label`` (e.g. ``"TV photos"``) names what it looks after.
    - ``account`` / ``account_accept``: a connector's sign-in to its vendor's
      cloud, on its hub Settings page. ``account`` is
      ``(identity, cred_rev) -> AccountState`` and ``account_accept`` is
      ``(challenge, identity, cred_rev, deadline, action=, code=) ->
      AccountResult`` (:mod:`bdh_sdk.appliances`). The hub calls them only
      for a signed-in admin, and the runtime refuses them without a signed
      staff admin identity carrying ``uid``. ``account_accept`` needs
      ``account``; ``account`` needs ``account_settings``, the settings keys
      (e.g. the email and password) the hub's credential revision covers.

    ``assistant=False`` keeps the app out of the hub's assistant entirely:
    the tool gateway then offers none of its tools, shortcuts or status
    buttons to any session (voice, admin list, MCP), nor its status in
    ``hub__status``. It can't be combined with ``tools``/``run_tool``.

    ``settings`` lists the :class:`Setting` objects admins can change on the
    hub's Settings page; the app gets its own section there when non-empty.
    ``settings_pages`` lists :class:`SettingsPage` links shown in that
    section too (the app gets a section if either is non-empty).

    ``provides`` maps capability names from :mod:`bdh_sdk.provides` (e.g.
    ``"stats"``) to dotted paths of zero-argument callables, for data other
    parts of the hub can use. ``stat_keys`` lists the ``(key, label)`` of
    every stat the app may provide. ``saver_sources`` lists the
    :class:`~bdh_sdk.provides.SaverSource` choices the app offers the screen
    saver (at most 8, unique keys), with pictures from its ``saver``
    provider. An app needs no tiles or URLs: it can just provide data and
    settings.

    The container manifest: ``permissions`` lists what the app asks the hub
    broker for (see :func:`valid_permission`); the admin grants a subset.
    ``network`` is one of :data:`NETWORKS`, ``lifecycle`` one of
    :data:`LIFECYCLES`, ``memory_mb`` the container memory limit and
    ``companions`` names platform helper containers: ``"go2rtc"`` (its API
    URL arrives as ``BDH_GO2RTC_URL``) and ``"aec"`` (doorbell echo
    cancellation, ``BDH_AEC_URL``; needs ``network="lan"`` and ``"go2rtc"``).
    ``wake_every`` (seconds, 0 = hub default) is how old an ``on_demand``
    app's cached status/stats may get before the hub wakes it to refresh
    them; while it sleeps the hub shows the last answer.

    ``shares`` declares the files the app publishes for other apps with
    :mod:`bdh_sdk.shares`: dicts with ``name`` (``[a-z0-9][a-z0-9_-]*``, at
    most 40 chars, unique), ``type`` (the main file's MIME type) and
    ``title`` (1-80 chars), plus an optional ``contract`` (a data contract id
    such as ``"calendar.upcoming/1"``, see :mod:`bdh_sdk.contracts`; its
    ``type`` must be ``"application/json"``). ``reads`` lists MIME type
    strings the app can consume (the hub only uses them to suggest consumers
    when the admin grants a file share; not a permission) and contract reads
    ``{"contract": "<id>", "why": "<1-120 chars>"}``: each adds the
    permission ``reads:<id>`` to ``permissions``, and ``why`` is shown to the
    admin who approves it.

    ``connector`` names the module that serves appliances for the hub
    (:mod:`bdh_sdk.appliances`); the app then lists the ``appliance_types``
    it serves (base ids such as ``"water_heater/1"``, plus ids of its own
    ``extensions``) and needs ``lifecycle="always"``. A bridge-sourced
    connector's module provides ``mapping() -> MappingSpec`` and
    ``decode(appliance, snapshot) -> Decoded``; a self-sourced one
    (``sources=("self",)``) talks to its vendor itself and provides
    ``execute(appliance, command) -> Accepted | Refused``. A connector may
    also have pages, tiles and tools (a connector + UI app). ``kind`` is
    derived (``"connector"`` for a connector without pages, else ``"app"``)
    and may be left out; the manifest's ``capabilities`` say what the app
    does. ``extensions`` are :class:`~bdh_sdk.appliance_contracts.Extension`
    contracts in the app's own namespace (``"<id>.<name>/<major>"``);
    ``requires`` lists contract ids the app needs some installed connector
    to serve (recorded by the hub).

    ``headless=True`` runs the app in its container without Django: no pages,
    models, templates or websockets, just the hub's ``/_bdh/`` endpoints
    (hooks, events, manifest and, for a connector, decode and mapping) on a
    small ASGI server (:mod:`bdh_sdk.runtime.headless`). It needs no
    ``urls``, ``tiles``, ``settings_pages`` or ``websocket_routes``, and
    ``app`` must be a plain module path (an AppConfig path would import
    Django). ``startup`` is a dotted path to a zero-argument callable the
    headless runtime calls once before serving, where a Django app would use
    ``AppConfig.ready()`` (e.g. to start a background thread); it is only for
    headless apps.
    """

    id: str
    app: str  # Django app module or AppConfig path for INSTALLED_APPS
    urls: str | None = None  # URLconf module, mounted at url_prefix
    url_prefix: str | None = None  # defaults to "<id>/"
    tiles: tuple[Tile, ...] = field(default_factory=tuple)
    status: str | None = None
    shortcuts: str | None = None
    run_shortcut: str | None = None
    run_action: str | None = None
    websocket_routes: str | None = None
    stay: str | None = None
    card: str | None = None
    tools: str | None = None
    run_tool: str | None = None
    occupancy: str | None = None
    occupancy_status: str | None = None
    occupancy_label: str = ""
    assistant: bool = True
    settings: tuple[Setting, ...] = field(default_factory=tuple)
    settings_pages: tuple[SettingsPage, ...] = field(default_factory=tuple)
    provides: dict[str, str] = field(default_factory=dict, hash=False)
    stat_keys: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    saver_sources: tuple = field(default_factory=tuple)
    api_version: int = API_VERSION
    permissions: tuple[str, ...] = field(default_factory=tuple)
    network: str = NETWORK_OUTBOUND
    lifecycle: str = LIFECYCLE_ON_DEMAND
    memory_mb: int = DEFAULT_MEMORY_MB
    companions: tuple[str, ...] = field(default_factory=tuple)
    wake_every: int = 0
    shares: tuple[dict, ...] = field(default_factory=tuple, hash=False)
    reads: tuple = field(default_factory=tuple, hash=False)  # MIME strings and {"contract", "why"} dicts
    kind: str | None = None
    appliance_types: tuple[str, ...] = field(default_factory=tuple)
    connector: str | None = None
    headless: bool = False
    startup: str | None = None
    extensions: tuple = field(default_factory=tuple, hash=False)
    sources: tuple[str, ...] | None = None
    requires: tuple[str, ...] = field(default_factory=tuple)
    # The lowest hub level (an integer the hub declares) this version needs.
    # Required (>= 1) when the app asks for scoped ha.call grants.
    min_hub: int = 0
    # The features that call Home Assistant services ("scheduled:away",
    # "on_demand:lights"), passed as ha.call_service(path=...). The hub
    # shows which ran before it starts blocking.
    ha_paths: tuple[str, ...] = field(default_factory=tuple)
    # A connector's sign-in to its vendor's cloud, shown on its hub Settings page:
    # ``account`` -> AccountState, ``account_accept`` -> AccountResult, and the
    # settings keys (``("email", "password")``) the hub's credential revision covers.
    account: str | None = None
    account_accept: str | None = None
    account_settings: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self):
        self._check_ha()
        self._check_connector()
        self._check_headless()
        self._check_account()
        if bool(self.tools) != bool(self.run_tool):
            raise ValueError(f"plugin {self.id!r} needs both tools and run_tool, or neither")
        if not isinstance(self.assistant, bool):
            raise ValueError(f"plugin {self.id!r} assistant must be True or False")
        if not self.assistant and self.tools:
            raise ValueError(f"plugin {self.id!r} has tools but opts out of the assistant")
        self._check_occupancy()
        self._check_shares()
        keys = [key for key, _label in self.stat_keys]
        if len(keys) != len(set(keys)):
            raise ValueError(f"plugin {self.id!r} has duplicate stat_keys")
        if any(not key or not label for key, label in self.stat_keys):
            raise ValueError(f"plugin {self.id!r} stat_keys need a key and a label")
        self._check_saver_sources()
        for perm in self.permissions:
            if not valid_permission(perm):
                raise ValueError(f"plugin {self.id!r} has invalid permission {perm!r}")
        if self.network not in NETWORKS:
            raise ValueError(f"plugin {self.id!r} network must be one of {sorted(NETWORKS)}")
        if self.lifecycle not in LIFECYCLES:
            raise ValueError(f"plugin {self.id!r} lifecycle must be one of {sorted(LIFECYCLES)}")
        if not isinstance(self.memory_mb, int) or not MIN_MEMORY_MB <= self.memory_mb <= MAX_MEMORY_MB:
            raise ValueError(
                f"plugin {self.id!r} memory_mb must be {MIN_MEMORY_MB}..{MAX_MEMORY_MB}"
            )
        for name in self.companions:
            if name not in COMPANIONS:
                raise ValueError(f"plugin {self.id!r} has unknown companion {name!r}")
        if "aec" in self.companions and (self.network != NETWORK_LAN or "go2rtc" not in self.companions):
            raise ValueError(f"plugin {self.id!r} companion 'aec' needs network 'lan' and 'go2rtc'")
        if (not isinstance(self.wake_every, int) or isinstance(self.wake_every, bool)
                or not (self.wake_every == 0 or MIN_WAKE_EVERY <= self.wake_every <= MAX_WAKE_EVERY)):
            raise ValueError(
                f"plugin {self.id!r} wake_every must be 0 or {MIN_WAKE_EVERY}..{MAX_WAKE_EVERY} seconds"
            )

    def _check_account(self):
        if isinstance(self.account_settings, (str, bytes)):
            raise ValueError(f"plugin {self.id!r} account_settings must be a list")
        keys = tuple(self.account_settings)
        if self.account_accept and not self.account:
            raise ValueError(f"plugin {self.id!r} has account_accept but no account hook")
        if self.account and not keys:
            raise ValueError(f"plugin {self.id!r} has an account hook but no account_settings")
        if keys and not self.account:
            raise ValueError(f"plugin {self.id!r} has account_settings but no account hook")
        if not keys:
            # No account: leave ``settings`` to the hub's own validation, which names a bad entry
            # ("is not a Setting") instead of failing here on an attribute it doesn't have.
            object.__setattr__(self, "account_settings", ())
            return
        declared = {getattr(s, "key", None) for s in self.settings}
        for key in keys:
            if not isinstance(key, str) or key not in declared:
                raise ValueError(f"plugin {self.id!r} account_settings {key!r} is not one of its settings")
        if len(set(keys)) != len(keys):
            raise ValueError(f"plugin {self.id!r} has duplicate account_settings")
        object.__setattr__(self, "account_settings", keys)

    def _check_ha(self):
        if (not isinstance(self.min_hub, int) or isinstance(self.min_hub, bool)
                or not 0 <= self.min_hub <= 10_000):
            raise ValueError(f"plugin {self.id!r} min_hub must be a whole number >= 0")
        if isinstance(self.ha_paths, (str, bytes)):
            raise ValueError(f"plugin {self.id!r} ha_paths must be a list")
        paths = tuple(self.ha_paths)
        for p in paths:
            if not isinstance(p, str) or not _HA_PATH_RE.fullmatch(p):
                raise ValueError(f"plugin {self.id!r} has invalid ha_path {p!r} "
                                 "(scheduled:<name> or on_demand:<name>)")
        if len(set(paths)) != len(paths) or len(paths) > 20:
            raise ValueError(f"plugin {self.id!r} ha_paths must be unique, at most 20")
        object.__setattr__(self, "ha_paths", paths)
        perms = () if isinstance(self.permissions, (str, bytes)) else self.permissions
        scoped = [p for p in perms if isinstance(p, str) and p.startswith("ha.call:") and "@" in p]
        if scoped and self.min_hub < 1:
            raise ValueError(f"plugin {self.id!r} asks for scoped ha.call grants, so it needs min_hub >= 1")
        if scoped and legacy_permissions(perms):
            raise ValueError(f"plugin {self.id!r} mixes scoped and unscoped ha.call grants")

    def _check_saver_sources(self):
        from .provides import MAX_SAVER_SOURCES, SAVER, SaverSource

        if isinstance(self.saver_sources, (str, bytes, dict)):
            raise ValueError(f"plugin {self.id!r} saver_sources must be a list")
        sources = tuple(self.saver_sources)
        if not all(isinstance(src, SaverSource) for src in sources):
            raise ValueError(f"plugin {self.id!r} saver_sources must be SaverSource objects")
        if len(sources) > MAX_SAVER_SOURCES:
            raise ValueError(f"plugin {self.id!r} has more than {MAX_SAVER_SOURCES} saver_sources")
        if len({src.key for src in sources}) != len(sources):
            raise ValueError(f"plugin {self.id!r} has duplicate saver_sources keys")
        if SAVER in self.provides and not sources:
            raise ValueError(f"plugin {self.id!r} provides saver images but declares no saver_sources")
        object.__setattr__(self, "saver_sources", sources)

    def _check_occupancy(self):
        from .occupancy import MAX_LABEL

        if bool(self.occupancy) != bool(self.occupancy_status):
            raise ValueError(f"plugin {self.id!r} needs both occupancy and occupancy_status, or neither")
        if not self.occupancy:
            if self.occupancy_label:
                raise ValueError(f"plugin {self.id!r} has occupancy_label but no occupancy hooks")
            return
        if self.lifecycle != LIFECYCLE_ALWAYS:
            raise ValueError(f"plugin {self.id!r} occupancy hooks need lifecycle 'always'")
        if not isinstance(self.occupancy_label, str) or not 1 <= len(self.occupancy_label) <= MAX_LABEL:
            raise ValueError(f"plugin {self.id!r} occupancy_label must be 1-{MAX_LABEL} chars")

    @property
    def capabilities(self) -> tuple[str, ...]:
        """What the app does, for the hub and supervisor: ``ui``, ``tools``, ``connector``."""
        caps = []
        if self.urls or self.tiles or self.settings_pages:
            caps.append(CAP_UI)
        if self.tools:
            caps.append(CAP_TOOLS)
        if self.connector:
            caps.append(CAP_CONNECTOR)
        return tuple(caps)

    def _check_connector(self):
        from .appliance_contracts import BASE, Extension, base_id, is_extension_id, validate_extension
        from .appliances import register_extension

        if isinstance(self.appliance_types, (str, bytes, dict)):
            raise ValueError(f"plugin {self.id!r} appliance_types must be a list")
        types = tuple(self.appliance_types)
        object.__setattr__(self, "appliance_types", types)
        for name in ("extensions", "requires"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes, dict)):
                raise ValueError(f"plugin {self.id!r} {name} must be a list")
            object.__setattr__(self, name, tuple(value))
        is_connector = bool(self.connector)
        derived = KIND_CONNECTOR if is_connector and CAP_UI not in self.capabilities else KIND_APP
        if self.kind is not None and self.kind not in KINDS:
            raise ValueError(f"plugin {self.id!r} kind must be one of {sorted(KINDS)}")
        if self.kind is not None and self.kind != derived:
            raise ValueError(f"plugin {self.id!r} kind {self.kind!r} doesn't match what it declares "
                             f"({derived!r}); kind can be left out")
        object.__setattr__(self, "kind", derived)
        for contract_id in self.requires:
            if base_id(contract_id) is None and not is_extension_id(contract_id):
                raise ValueError(f"plugin {self.id!r} requires {contract_id!r}, which isn't a contract id")
        if not is_connector:
            if types or self.extensions or self.sources:
                raise ValueError(f"plugin {self.id!r} sets appliance_types, extensions or sources "
                                 "but names no connector module")
            object.__setattr__(self, "sources", ())
            return
        if not types:
            raise ValueError(f"connector {self.id!r} needs appliance_types")
        if not isinstance(self.connector, str) or not _DOTTED_RE.fullmatch(self.connector):
            raise ValueError(f"connector {self.id!r} connector must be a dotted module path")
        if self.lifecycle != LIFECYCLE_ALWAYS:
            raise ValueError(f"connector {self.id!r} needs lifecycle 'always'")
        sources = ("bridge",) if self.sources is None else self.sources
        if isinstance(sources, (str, bytes, dict)) or not sources:
            raise ValueError(f"connector {self.id!r} sources must be a non-empty list")
        sources = tuple(sources)
        if any(s not in SOURCE_KINDS for s in sources) or len(set(sources)) != len(sources):
            raise ValueError(f"connector {self.id!r} sources must be distinct values of {', '.join(SOURCE_KINDS)}")
        object.__setattr__(self, "sources", sources)
        ext_ids = set()
        for ext in self.extensions:
            if not isinstance(ext, Extension):
                raise ValueError(f"connector {self.id!r} extensions must be Extension objects")
            try:
                validate_extension(ext, self.id)
            except ValueError as exc:
                raise ValueError(f"connector {self.id!r}: {exc}") from None
            if ext.id in ext_ids:
                raise ValueError(f"connector {self.id!r} declares {ext.id} twice")
            ext_ids.add(ext.id)
        for type_id in types:
            if type_id in ext_ids:
                ext = next(e for e in self.extensions if e.id == type_id)
                if ext.extends not in types:
                    raise ValueError(f"connector {self.id!r} lists {type_id} but not its base {ext.extends}")
            elif type_id not in BASE:
                raise ValueError(f"connector {self.id!r} has unknown appliance type {type_id!r}")
        if len(set(types)) != len(types):
            raise ValueError(f"connector {self.id!r} has duplicate appliance_types")
        unused = ext_ids - set(types)
        if unused:
            raise ValueError(f"connector {self.id!r} declares extensions it doesn't list in appliance_types: "
                             f"{', '.join(sorted(unused))}")
        for ext in self.extensions:
            register_extension(ext)

    def _check_headless(self):
        if not isinstance(self.headless, bool):
            raise ValueError(f"plugin {self.id!r} headless must be True or False")
        if self.startup is not None and (not isinstance(self.startup, str)
                                         or not _DOTTED_RE.fullmatch(self.startup)):
            raise ValueError(f"plugin {self.id!r} startup must be a dotted path")
        if not self.headless:
            if self.startup:
                raise ValueError(f"plugin {self.id!r} sets startup but isn't headless "
                                 "(use AppConfig.ready())")
            return
        pages = [name for name in ("urls", "tiles", "settings_pages", "websocket_routes")
                 if getattr(self, name)]
        if pages:
            raise ValueError(f"headless plugin {self.id!r} can't have {', '.join(pages)} (no Django)")
        if not isinstance(self.app, str) or not _DOTTED_RE.fullmatch(self.app) \
                or self.app.rpartition(".")[2][:1].isupper():
            raise ValueError(f"headless plugin {self.id!r} app must be a module path, not an AppConfig")

    def _check_shares(self):
        if isinstance(self.shares, (str, bytes, dict)) or isinstance(self.reads, (str, bytes)):
            raise ValueError(f"plugin {self.id!r} shares and reads must be lists")
        shares = []
        for share in self.shares:
            if (not isinstance(share, dict) or not SHARE_KEYS <= set(share)
                    or set(share) - SHARE_KEYS - SHARE_OPTIONAL_KEYS):
                raise ValueError(
                    f"plugin {self.id!r} shares must be dicts with exactly {sorted(SHARE_KEYS)}"
                    f" and optionally {sorted(SHARE_OPTIONAL_KEYS)}"
                )
            name, mime, title = share["name"], share["type"], share["title"]
            if not isinstance(name, str) or not _SHARE_NAME_RE.fullmatch(name):
                raise ValueError(f"plugin {self.id!r} has invalid share name {name!r}")
            if not valid_mime(mime):
                raise ValueError(f"plugin {self.id!r} share {name!r} has invalid type {mime!r}")
            if not isinstance(title, str) or not 1 <= len(title) <= MAX_SHARE_TITLE:
                raise ValueError(
                    f"plugin {self.id!r} share {name!r} title must be 1-{MAX_SHARE_TITLE} chars"
                )
            out = {"name": name, "type": mime, "title": title}
            if "contract" in share:
                contract = share["contract"]
                if not valid_contract_id(contract):
                    raise ValueError(f"plugin {self.id!r} share {name!r} has invalid contract {contract!r}")
                if mime != CONTRACT_TYPE:
                    raise ValueError(
                        f"plugin {self.id!r} share {name!r} has a contract, so its type must be {CONTRACT_TYPE!r}"
                    )
                out["contract"] = contract
            shares.append(out)
        names = [s["name"] for s in shares]
        if len(names) != len(set(names)):
            raise ValueError(f"plugin {self.id!r} has duplicate share names")
        reads, contracts = [], []
        for item in self.reads:
            if isinstance(item, dict):
                if set(item) != READ_KEYS:
                    raise ValueError(
                        f"plugin {self.id!r} contract reads must be dicts with exactly {sorted(READ_KEYS)}"
                    )
                contract, why = item["contract"], item["why"]
                if not valid_contract_id(contract):
                    raise ValueError(f"plugin {self.id!r} reads has invalid contract {contract!r}")
                if not isinstance(why, str) or not 1 <= len(why.strip()) <= MAX_READ_WHY \
                        or len(why) > MAX_READ_WHY:
                    raise ValueError(
                        f"plugin {self.id!r} reads {contract!r} why must be 1-{MAX_READ_WHY} chars"
                    )
                if contract in contracts:
                    raise ValueError(f"plugin {self.id!r} reads contract {contract!r} twice")
                contracts.append(contract)
                reads.append({"contract": contract, "why": why})
            elif valid_mime(item):
                reads.append(item)
            else:
                raise ValueError(f"plugin {self.id!r} has invalid reads type {item!r}")
        object.__setattr__(self, "shares", tuple(shares))
        object.__setattr__(self, "reads", tuple(reads))
        if contracts:
            if isinstance(self.permissions, (str, bytes)):
                raise ValueError(f"plugin {self.id!r} permissions must be a list")
            perms = list(self.permissions)
            perms += [READS_PREFIX + c for c in contracts if READS_PREFIX + c not in perms]
            object.__setattr__(self, "permissions", tuple(perms))

    @property
    def contract_reads(self) -> tuple[str, ...]:
        """The contract ids this app reads (from ``reads``)."""
        return tuple(r["contract"] for r in self.reads if isinstance(r, dict))

    def manifest(self) -> dict:
        """The container/runtime facts the store and supervisor need."""
        out = {
            "id": self.id,
            "api_version": self.api_version,
            "permissions": sorted(set(self.permissions)),
            "network": self.network,
            "lifecycle": self.lifecycle,
            "memory_mb": self.memory_mb,
            "companions": list(self.companions),
            "wake_every": self.wake_every,
            "provides": sorted(self.provides),
            "shares": [dict(s) for s in self.shares],
            "reads": sorted({r for r in self.reads if isinstance(r, str)})
                     + sorted((dict(r) for r in self.reads if isinstance(r, dict)), key=lambda r: r["contract"]),
            "assistant": self.assistant,
            "occupancy_label": self.occupancy_label if self.occupancy else "",
            "kind": self.kind,
            "appliance_types": list(self.appliance_types),
            "capabilities": list(self.capabilities),
            # Only when set, so older manifests (and the hub's comparisons of
            # them) are unchanged.
            **({"min_hub": self.min_hub} if self.min_hub else {}),
            **({"ha_paths": list(self.ha_paths)} if self.ha_paths else {}),
        }
        if self.connector:
            out["sources"] = list(self.sources)
        if self.extensions:
            from .appliance_contracts import schema_digest

            out["extensions"] = [{"contract": e.to_dict(), "schema_digest": schema_digest(e)}
                                 for e in self.extensions]
        if self.requires:
            out["requires"] = sorted(set(self.requires))
        return out

    @property
    def prefix(self) -> str:
        return self.url_prefix if self.url_prefix is not None else f"{self.id}/"
