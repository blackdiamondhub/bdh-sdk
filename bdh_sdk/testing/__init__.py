"""Test helpers for hub apps.

Nothing here imports Django at module import time.
"""
import base64
import json
import os
import subprocess
import sys
import time

__all__ = ["ExecuteHarness", "FakeAppliances", "FakeBroker", "PluginImportError", "StatusDropped", "VendorDouble",
           "assert_plugin_importable", "install_fake_appliances", "load_seam_vectors", "probe_plugin_import",
           "status_wire"]

_APPLIANCE_FAKES = frozenset({"ExecuteHarness", "FakeAppliances", "FakeHubError", "VendorDouble",
                              "install_fake_appliances", "load_seam_vectors", "run_seam_vector"})


def __getattr__(name):
    # The appliance fakes load on first use, so importing bdh_sdk.testing stays light.
    if name in _APPLIANCE_FAKES:
        from . import appliances

        return getattr(appliances, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

DEFAULT_FORBIDDEN = ("requests",)

_PROBE = r"""
import json, sys, threading

opts = json.loads(sys.argv[1])
module, app, attr = opts["module"], opts["app"], opts["attr"]
before_threads = {t.ident for t in threading.enumerate()}
before_modules = set(sys.modules)

import importlib
spec = getattr(importlib.import_module(module), attr, None)

new_modules = set(sys.modules) - before_modules
names = opts["forbidden"]
forbidden = sorted(
    m for m in new_modules
    if any(m == n or m.startswith(n + ".") for n in names)
    or m in {app + ".models", app + ".views", app + ".homepage"}
    or m.endswith(".models")
)
apps_ready = False
if "django.apps" in sys.modules:
    apps_ready = sys.modules["django.apps"].apps.ready
settings_configured = False
if "django.conf" in sys.modules:
    settings_configured = sys.modules["django.conf"].settings.configured
print(json.dumps({
    "spec_type": type(spec).__name__,
    "forbidden": forbidden,
    "new_threads": [t.name for t in threading.enumerate() if t.ident not in before_threads],
    "apps_ready": apps_ready,
    "settings_configured": settings_configured,
}))
"""


class PluginImportError(AssertionError):
    """Importing a plugin module had side effects or produced no spec."""


def probe_plugin_import(module_path, *, app=None, attr="spec", forbidden=(),
                        path=(), cwd=None, timeout=60):
    """Import ``module_path`` in a fresh interpreter and report what happened.

    Returns a dict with ``spec_type``, ``forbidden`` (newly imported modules
    that a plugin module must not pull in), ``new_threads``, ``apps_ready``
    and ``settings_configured``. The child sees the caller's ``sys.path``
    plus ``path``; ``DJANGO_SETTINGS_MODULE`` is removed from its environment.
    """
    if app is None:
        app = module_path.split(".")[0]
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    search = [os.fspath(p) for p in path] + [p for p in sys.path if p]
    if env.get("PYTHONPATH"):
        search.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(search)
    opts = {
        "module": module_path,
        "app": app,
        "attr": attr,
        "forbidden": [*DEFAULT_FORBIDDEN, *forbidden],
    }
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, json.dumps(opts)],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        raise PluginImportError(
            f"importing {module_path} failed:\n{proc.stderr.strip()}"
        )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def assert_plugin_importable(module_path, **kwargs):
    """Assert ``module_path`` exposes a PluginSpec and imports cleanly.

    Importing a plugin module must not set up Django or configure settings,
    start threads, or import ``requests`` or the app's ``models``, ``views``
    or ``homepage`` modules (any ``*.models`` module counts). Pass
    ``forbidden=("name", ...)`` to ban more modules (a name also bans its
    submodules). Other keyword arguments go to :func:`probe_plugin_import`.
    Raises :class:`PluginImportError` (an ``AssertionError``) on failure and
    returns the probe result otherwise.
    """
    result = probe_plugin_import(module_path, **kwargs)
    problems = []
    attr = kwargs.get("attr", "spec")
    if result["spec_type"] != "PluginSpec":
        problems.append(f"{attr} is {result['spec_type']}, expected PluginSpec")
    if result["forbidden"]:
        problems.append(f"imported forbidden modules: {result['forbidden']}")
    if result["new_threads"]:
        problems.append(f"started threads: {result['new_threads']}")
    if result["apps_ready"]:
        problems.append("set up Django (apps registry is ready)")
    if result["settings_configured"]:
        problems.append("configured Django settings")
    if problems:
        raise PluginImportError(
            f"{module_path} is not a clean plugin module: " + "; ".join(problems)
        )
    return result

def _wire_render(r):
    if not r:
        return None
    return {"observed_at": r["observed_at"].isoformat(), "received_at": r["received_at"].isoformat(),
            "eligible": r.get("eligible", True), "data": dict(r["data"])}


class StatusDropped(AssertionError):
    """``status_wire`` found a row, action or stepper the hub would never see."""


def status_wire(status):
    """The wire dict the hub gets for ``status``; raises if anything was dropped.

    The runtime quietly leaves out rows, actions and steppers that break the
    status rules (a bad id, a non-bool flag, a stepper over budget) and only
    logs a warning, so a tile can lose its buttons with no test failing. Use
    this in app tests instead of building the status and hoping. Raises
    :class:`StatusDropped` (an ``AssertionError``) naming what was dropped.
    """
    from ..hooks import status_value

    dropped = []
    value = status_value(status, dropped)
    if dropped:
        raise StatusDropped("status would drop: " + ", ".join(f"{k} {v!r}" for k, v in dropped))
    return value


def _utcnow():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _require(grant):
    def rule(grants, app_id, p):
        return None if grant in grants else f"needs the {grant!r} permission"
    return rule


def _own_app(grants, app_id, p):
    return None if p.get("app") == app_id else f"{app_id} may not touch {p.get('app')!r}'s data"


def _settings_rule(grants, app_id, p):
    if p.get("app") == "hub" and p.get("key") in ("location", "units"):
        return None
    return _own_app(grants, app_id, p)


def _alerts_rule(grants, app_id, p):
    from .. import grants as g
    return _require(g.ALERTS)(grants, app_id, p) or _own_app(grants, app_id, p)


def _publish_rule(grants, app_id, p):
    from .. import grants as g
    topic = p.get("topic")
    if not isinstance(topic, str) or topic.startswith("_"):
        return f"may not publish {topic!r}"
    return None if g.can_publish(grants, app_id, topic) else f"may not publish {topic!r}"


def _subscribe_rule(grants, app_id, p):
    from .. import grants as g
    patterns = [x for x in p.get("patterns") or () if isinstance(x, str) and not x.startswith("_")]
    refused = [x for x in patterns if not g.can_subscribe(grants, app_id, x)]
    return f"may not subscribe to {', '.join(refused)}" if refused else None


def _read_one(grants, app_id, p):
    from .. import grants as g
    eid = p.get("entity_id")
    return None if g.can_read(grants, eid) else f"may not read {eid}"


def _read_many(grants, app_id, p):
    from .. import grants as g
    refused = [i for i in p.get("entity_ids") or () if not g.can_read(grants, i)]
    return f"may not read {', '.join(map(str, refused[:5]))}" if refused else None


def _read_any(grants, app_id, p):
    from .. import grants as g
    return None if g.can_read_any(grants) else "needs an ha.read permission"


def _call_rule(grants, app_id, p, picks=None, legacy_ok=True, default="ha"):
    """``ha.call_service`` under the hub's rules (bdh_sdk.ha_scope).

    A call covered only by a legacy ``ha.call:<d>.<s>`` grant passes as it
    does on a hub still recording (log mode) unless ``legacy_ok`` is False.
    Scoped grants are always enforced: payload, targets and picks.
    """
    from .. import grants as g
    from ..ha_scope import ScopeError, authorize, check_call, governing
    domain, service = p.get("domain"), p.get("service")
    if not g.can_call(grants, domain, service):
        return f"may not call {domain}.{service}"
    try:
        # Scoped grants take precedence over a legacy one for the same
        # service; an overlap that can't be resolved is refused.
        mode = governing(grants, domain, service, instance=p.get("instance"), default=default)
        if mode == "legacy":
            if legacy_ok:
                return None
            return {"message": f"{domain}.{service} is granted for any entity, which this hub no longer allows",
                    "reason": "legacy_grant", "entity_name": None}
        checked = check_call(domain, service, p.get("entity_id"), p.get("extra_data"))
        authorize(grants, checked, instance=p.get("instance"), default=default, picks=picks)
    except ScopeError as exc:
        return {"message": str(exc), "reason": exc.reason, "entity_name": exc.entity}
    return None


def _targets_rule(grants, app_id, p):
    from .. import grants as g
    domain, service = p.get("domain"), p.get("service")
    return None if g.can_call(grants, domain, service) else f"may not call {domain}.{service}"


def _anyone(grants, app_id, p):
    return None


def _route_rule(grants, app_id, p):
    route = p.get("route") if isinstance(p.get("route"), str) else ""
    return None if f"unifi.route:{route}" in grants else f"needs the 'unifi.route:{route}' permission"


# What the hub broker checks before running each op (BlackDiamondHub
# broker/rpc.py). ``rule(grants, app_id, payload)`` returns why the call is
# refused, or None. The hub's tests check this covers every op it serves.
PERMISSION_RULES = {
    "settings.get": _settings_rule,
    "state.get": _own_app,
    "state.set": _own_app,
    "state.delete": _own_app,
    "state.keys": _own_app,
    "secrets.get": _anyone,  # always the caller's own secrets
    "secrets.get_record": _anyone,
    "secrets.set": _anyone,
    "secrets.delete": _anyone,
    "alerts.push": _alerts_rule,
    "alerts.dismiss": _alerts_rule,
    "events.publish": _publish_rule,
    "events.subscribe": _subscribe_rule,
    "ha.get_entity_state": _read_one,
    "ha.get_entity_states": _read_many,
    "ha.get_history": _read_many,
    "ha.call_service": _call_rule,
    "ha.targets": _targets_rule,
    "ha.upload_media": _require("media"),
    "ha.get_tts": _require("media"),
    "ha.get_all_states": _read_any,
    "ha.get_static": _require("media"),
    "ha.instances": _read_any,
    "ha.registry": _read_any,
    "speakers.list": _require("speakers"),
    "speakers.devices": _require("speakers"),
    "speakers.announce": _require("speakers"),
    "speakers.play": _require("speakers"),
    "speakers.tts": _require("speakers"),
    "hub.brand": _anyone,
    "hub.quiet_hours": _anyone,
    "displays.status": _require("displays.read"),
    "stays.current": _require("stays.read"),
    "assistant.status": _anyone,
    "assistant.set": _require("assistant.control"),
    "lifecycle.hold": _anyone,  # always the caller's own holds and wakes
    "lifecycle.release": _anyone,
    "lifecycle.wake_at": _anyone,
    "lifecycle.cancel_wake": _anyone,
    "notify.phone": _require("notify.phone"),
    # The hub checks the admin's action ticket for network_routes.set itself.
    "network_routes.status": _route_rule,
    "network_routes.set": _route_rule,
    "appliances.report": _require("appliances.report"),
    "appliances.event": _require("appliances.report"),
    "appliances.signal": _require("appliances.report"),
    "appliances.register": _require("appliances.register"),
    # The hub checks these itself (binding, grants, the own-binding rule, tickets), per appliance.
    "appliances.mine": _anyone,
    "appliances.describe": _anyone,
    "appliances.preflight": _anyone,
    "appliances.state": _anyone,
    "appliances.history": _anyone,
    "appliances.command": _anyone,
    "appliances.command_status": _anyone,
    "appliances.next_allowed": _anyone,
    "appliances.open_commands": _anyone,
    "tools.open": _require("tools"),
    "tools.list": _require("tools"),
    "tools.call": _require("tools"),
    "tools.close": _require("tools"),
    "shares.missing": _anyone,  # shares.* enforce their own rules
    "shares.put_blob": _anyone,
    "shares.publish": _anyone,
    "shares.list": _anyone,
    "shares.open": _anyone,
}

DEFAULT_INSTANCE = {"id": "ha", "name": "Home Assistant", "site": "", "default": True}


class FakeBroker:
    """A broker on ``127.0.0.1`` for app tests, in a background thread.

    **Prefer** :meth:`for_plugin` (``FakeBroker.for_plugin(spec, install=True)``):
    it grants the app exactly its manifest ``permissions`` and refuses calls
    the way the hub does (:data:`PERMISSION_RULES`, 403 ``forbidden``), and
    answers HA reads only for entities those permissions cover. A test that
    passes against it won't hit a permission error on a real hub.

    Home Assistant: :attr:`instances` lists the hub's instances (one default
    ``ha`` unless set). :attr:`registries` and :attr:`ha_states` map an
    instance id to its registry (``{"entities", "devices", "areas",
    "unit_system"}``) and its state list; :attr:`registry` is the default
    instance's registry. A payload's ``instance`` picks one (absent means the
    default); an unknown id is ``invalid``.

    It records every call in :attr:`calls` (``(op, payload)``) and answers
    ``settings.*`` and ``state.*`` from :attr:`settings` / :attr:`state`
    (``{(app, key): value}``), and ``secrets.*`` from :attr:`secrets`
    (``{(app, name): value}``) for the broker's own :attr:`app_id` only, the
    way the hub ties secrets to the app's token, and ``ha.registry`` from
    :attr:`registry` (narrowed by the payload's ``platform``). It runs the
    ``shares.*`` ops in memory under the hub's rules, with the broker's
    :attr:`app_id` as the caller (set it to act as another app): declare
    shares with :meth:`set_manifest_shares`, grant them with
    :meth:`grant_share` / :meth:`revoke_share`; notifications land in
    :attr:`share_events` as ``(recipient, topic, payload)``. Contract shares
    (:mod:`bdh_sdk.contracts`) follow the hub too: only the contract's
    allowed providers (or :attr:`contract_providers`) may publish, data is
    validated, a second publish within :attr:`contract_publish_interval`
    seconds is ``rate_limited``, and consumers read them by their
    ``reads:<contract>`` permission (seeded from ``permissions``; change with
    :meth:`grant_read` / :meth:`revoke_read`), never by :meth:`grant_share`. It answers
    ``speakers.list`` / ``devices`` / ``announce`` / ``play`` from
    :attr:`speakers` (``speakers.devices`` dicts: ``id``, ``legacy_id``,
    ``name``, ``kind``, ``caps``, ``online``) with the hub's per-speaker
    results (unknown ids fail, offline ones are ``offline``, a clip on a
    speaker without ``caps["audio"]`` is ``unsupported``). It runs the
    ``tools.*`` ops (assistant sessions) over tools added with
    :meth:`add_tool`, in the mode the hub would pick (:meth:`session_mode`),
    and records each call in :attr:`tool_calls`. Like the hub, it takes a
    :class:`bdh_sdk.tools.ToolResult` apart: a ``show``/``open`` from a live
    session opened with a ``screen`` lands in :attr:`screen_pages` and the
    answer says ``shown``/``opened``; sessions on a screen in
    :attr:`staff_screens` are admin mode; and while :attr:`touch_needs_tap`
    is true (the hub's default) ``touch`` tools answer ``needs_touch``. It answers ``assistant.status``
    / ``assistant.set`` from :attr:`assistant` (the voice assistant switch;
    ``set`` records ``app:<app_id>`` as the source), and records ``notify.phone`` in
    :attr:`phone_notifications` (answering ``delivered``) and ``appliances.report`` /
    ``event`` / ``signal`` in :attr:`appliance_reports` (answering ``accepted``; keys outside
    :attr:`appliance_keys`, when set, are ``not_found``). Anything else answers ``None`` unless a
    handler is registered with :meth:`on` (``fn(payload) -> result``; raise
    :class:`FakeBroker.Error` to fail the call). With ``permissions`` (a
    list of manifest permission strings) every op is checked first under the
    hub's rules; ops the hub doesn't serve get 404. Without it, ops outside
    :attr:`grants` (fnmatch patterns over op names; default everything) get
    403. Use as a context manager;
    ``install=True`` also points the SDK at it via :func:`bdh_sdk.rpc.install`.
    """

    class Error(Exception):
        def __init__(self, code, message="", status=400):
            super().__init__(message or code)
            self.code, self.message, self.status = code, message or code, status

    def __init__(self, token="test-token", *, grants=("*",), permissions=None, install=False,
                 app_id="test"):
        self.token = token
        self.app_id = app_id
        self.grants = list(grants)
        self.permissions = None if permissions is None else list(permissions)
        self.calls = []
        self.settings = {}
        self.state = {}
        self.secrets = {}
        self.secret_revs = {}  # (app, name) -> rev, for fenced secrets.set (SDK 0.68)
        self.cred_rev = ""  # what secrets.get_record reports as the app's credential revision
        # hub.quiet_hours's answer; "quiet" also makes announce(respect_quiet_hours=True) skip speakers.
        self.quiet_hours = {"quiet": False, "from": "22:00", "until": "07:00", "source": "default",
                            "announce_respects_quiet_hours": True}
        self.instances = [dict(DEFAULT_INSTANCE)]
        # Scoped ha.call: what the admin picked or approved, keyed
        # (instance id, cap) -> set of entity ids, cap being "pick:<glob>" or
        # "approve:scene" (see bdh_sdk.ha_scope.CallGrant.cap). Use pick().
        self.ha_picks = {}
        # A legacy (unscoped) ha.call grant passes as on a hub still recording.
        # Set False to act like a hub that refuses them.
        self.ha_legacy_ok = True
        self.registries = {}
        self.ha_states = {}
        self.speakers = []  # speakers.devices entries (dicts); speakers.list/announce/play use them
        self.registry = {"entities": [], "devices": [], "areas": [], "unit_system": {}}
        self.share_manifests = {}  # app_id -> [{"name", "type", "title"}]
        self.share_blobs = {}  # (owner, sha256) -> {"mime", "size", "data"}
        self.share_revisions = {}  # (provider, name) -> [{"revision", "main", "attachments", "updated"}]
        self.share_grants = set()  # (consumer, provider, name)
        # app_id -> contract ids it holds reads:<contract> for
        self.contract_reads = {app_id: {perm[len("reads:"):] for perm in self.permissions or ()
                                        if perm.startswith("reads:")}}
        self.contract_providers = {}  # contract id -> allowed provider app ids (default: bdh_sdk.contracts)
        self.contract_publish_interval = 60.0
        self.app_titles = {}  # app_id -> title shown as a share's provider_title
        self._share_rev_seq = 0
        self.share_events = []  # (recipient app_id, topic, payload)
        self.heartbeats = {}  # ip -> aware datetime of its last heartbeat (displays.status)
        # Wall screens for displays.status: [{"id", "name", "render": None | {"observed_at",
        # "received_at" (aware datetimes), "data": {...v1 sample}}}]
        self.screens = []
        self.ready_since = None  # aware datetime; None means "when the FakeBroker was made"
        self._created = _utcnow()
        self.stay = None  # bdh_sdk.Stay in progress (stays.current); None between stays
        # The voice assistant switch (assistant.status / assistant.set).
        self.assistant = {"enabled": True, "changed_at": None, "source": "", "reason": ""}
        # lifecycle.*: key -> {"until" (holds) or "at" (wakes): aware datetime, "reason": str}
        self.holds = {}
        self.wakes = {}
        self.assistant_tools = {}  # name -> (Tool, fn(args) -> result)
        # The hub's "control things when no stay is active" setting: off, guest
        # sessions between stays only get read-only tools.
        self.assistant_between_stays_control = True
        self.sessions = {}  # token -> {"sid", "kind", "display", "screen", "app", "closed"}
        # The hub's "Voice purchases/actions need a tap" setting (default on).
        self.touch_needs_tap = True
        # Screen ids signed in as an admin: their voice sessions are admin mode.
        self.staff_screens = set()
        # {"sid", "app", "screen", "tool", "action": "show"|"open", "path"} per page put on a screen.
        self.screen_pages = []
        self.tool_calls = []  # {"sid", "mode", "name", "args", "ok", ...} like the hub's audit events
        self.phone_notifications = []  # notify.phone payloads with the caller's "app"
        self.appliance_keys = None  # keys this install registered; None = any key
        self.appliance_reports = []  # appliances.* payloads with "op" and the caller's "app"
        # A bdh_sdk.testing.FakeAppliances answering every appliances.* op (register, preflight,
        # the consumer ops...) with this broker's app_id as the caller; None = reports only.
        self.appliance_hub = None
        # network_routes.*: a bdh_sdk.network_routes.MemoryRoutesBackend; its RouteError codes come back
        # as broker errors (409). Set ``routes.tvs`` to {route: [tv dicts]}.
        from ..network_routes import MemoryRoutesBackend
        self.routes = MemoryRoutesBackend()
        self.handlers = {}
        self._install = install
        self._server = None
        self._thread = None
        self.url = ""

    @classmethod
    def for_plugin(cls, spec, **kwargs):
        """A broker that treats callers as ``spec``'s app with its manifest grants."""
        kwargs.setdefault("app_id", spec.id)
        kwargs.setdefault("permissions", tuple(spec.permissions))
        return cls(**kwargs)

    @property
    def registry(self):
        return self.registries.setdefault(self._default_instance(), {})

    @registry.setter
    def registry(self, value):
        self.registries[self._default_instance()] = value

    def _default_instance(self):
        for inst in self.instances:
            if inst.get("default"):
                return inst["id"]
        return self.instances[0]["id"] if self.instances else DEFAULT_INSTANCE["id"]

    def _instance(self, p):
        value = p.get("instance")
        if value is None:
            return self._default_instance()
        if value not in {i["id"] for i in self.instances}:
            if self.permissions is None:  # lenient legacy mode: anything else is the default
                return self._default_instance()
            raise FakeBroker.Error("invalid", f"unknown Home Assistant instance {value!r}")
        return value

    def on(self, op, fn):
        """Answer ``op`` with ``fn(payload)``."""
        self.handlers[op] = fn
        return fn

    def pick(self, cap, *entity_ids, instance=None):
        """Act as the admin choosing ``entity_ids`` for ``cap`` (``"pick:switch.*"``
        or ``"approve:scene"``) on ``instance`` (default: the default instance)."""
        inst = instance or self._default_instance()
        self.ha_picks.setdefault((inst, cap), set()).update(entity_ids)

    def _targets(self, p):
        """``ha.targets``: the exact grants, picks and approvals for one service
        (None when only a legacy grant names it, as on the hub)."""
        from ..ha_scope import ScopeError, allowed, governing, parse_call_grant
        domain, svc = p.get("domain"), p.get("service")
        inst = self._instance(p)
        try:
            how = governing(self.permissions or (), domain, svc, instance=inst,
                            default=self._default_instance())
        except ScopeError:
            return []
        if how == "legacy":
            return None
        names = {s.get("entity_id"): (s.get("attributes") or {}).get("friendly_name")
                 for s in self.ha_states.get(inst) or ()}
        found = set()
        for perm in self.permissions or ():
            gr = parse_call_grant(perm)
            if gr is None or gr.domain != domain:
                continue
            if gr.kind == "exact":
                found.add(gr.target)
            elif gr.kind == "none" and domain == "notify":
                found.add(f"notify.{gr.service}")
            elif gr.kind in ("pick", "approve"):
                found.update(self.ha_picks.get((inst, gr.cap), ()))
        ok = sorted(e for e in found if allowed(self.permissions or (), domain, svc, e,
                                                instance=inst, default=self._default_instance(),
                                                picks=self.ha_picks) == "scoped")
        return [{"entity_id": e, "name": names.get(e) or e} for e in ok]

    def ops(self, op):
        """Payloads of every call to ``op``, in order."""
        return [p for o, p in self.calls if o == op]

    def set_manifest_shares(self, app_id, shares):
        """Declare ``app_id``'s shares, as its ``PluginSpec.shares`` would."""
        self.share_manifests[app_id] = [
            {"name": s["name"], "type": s["type"], "title": s.get("title", s["name"]),
             "contract": s.get("contract")}
            for s in shares
        ]

    def grant_share(self, consumer, provider, name):
        """Let ``consumer`` open ``provider``'s share ``name``."""
        self.share_grants.add((consumer, provider, name))

    def revoke_share(self, consumer, provider, name):
        self.share_grants.discard((consumer, provider, name))

    def grant_read(self, consumer, contract):
        """Give ``consumer`` the ``reads:<contract>`` permission."""
        self.contract_reads.setdefault(consumer, set()).add(contract)

    def revoke_read(self, consumer, contract):
        self.contract_reads.get(consumer, set()).discard(contract)

    def _contract_allowed(self, contract, provider):
        from .. import contracts
        if contract in self.contract_providers:
            return provider in self.contract_providers[contract]
        known = contracts.CONTRACTS.get(contract)
        return known is not None and provider in known.providers

    def _may_open(self, consumer, provider, decl):
        if provider == consumer:
            return True
        if decl is not None and decl.get("contract"):
            return (decl["contract"] in self.contract_reads.get(consumer, ())
                    and self._contract_allowed(decl["contract"], provider))
        return (consumer, provider, decl["name"] if decl else None) in self.share_grants

    def add_tool(self, tool, fn, *, name=None):
        """Offer ``tool`` (a :class:`bdh_sdk.tools.Tool`) to assistant sessions.

        ``fn(args)`` runs it with validated arguments; raise
        :class:`bdh_sdk.tools.ToolError` to fail with a message. ``name`` is
        what :func:`bdh_sdk.tools.list_tools` shows (default ``tool.id``).
        """
        self.assistant_tools[name or tool.id] = (tool, fn)

    def session_mode(self, session=None):
        """The mode the hub gives a voice session now: admin on a screen in
        :attr:`staff_screens`, else guest."""
        from ..plugins import ADMIN, GUEST
        if session and session.get("screen") and session["screen"] in self.staff_screens:
            return ADMIN
        return GUEST

    def _offered_tools(self, mode):
        from ..plugins import GUEST
        return {name: (tool, fn) for name, (tool, fn) in self.assistant_tools.items()
                if mode in tool.modes
                and (tool.readonly or mode != GUEST or self.stay is not None
                     or self.assistant_between_stays_control)}

    def _tools(self, op, p):
        from .. import hooks, tools
        if op == "tools.open":
            if p.get("kind", tools.VOICE) not in tools.KINDS:
                raise FakeBroker.Error("invalid", f"unknown session kind {p.get('kind')!r}")
            sid = f"s{len(self.sessions) + 1}"
            token = f"fake-session-{sid}"
            session = self.sessions[token] = {
                "sid": sid, "kind": p.get("kind", tools.VOICE), "display": p.get("display"),
                "screen": p.get("screen") or None, "app": self.app_id, "closed": False}
            return {"token": token, "sid": sid, "mode": self.session_mode(session), "expires_in": 900,
                    "screen": bool(session["screen"])}
        session = self.sessions.get(p.get("token"))
        if session is None or session["app"] != self.app_id:
            raise FakeBroker.Error(tools.BAD_SESSION, "session token is invalid or expired")
        if op == "tools.close":
            session["closed"] = True
            return None
        if session["closed"]:
            raise FakeBroker.Error(tools.BAD_SESSION, "session is closed")
        mode = self.session_mode(session)
        offered = self._offered_tools(mode)
        if op == "tools.list":
            return {"tools": [{"name": name, "title": tool.title, "description": tool.description,
                               "parameters": tool.params, "readonly": tool.readonly,
                               "confirm": tool.confirm, "touch": tool.touch}
                              for name, (tool, _fn) in sorted(offered.items())]}
        name = p.get("name")
        record = {"sid": session["sid"], "mode": mode, "name": name, "args": p.get("args")}
        if name not in offered:
            answer = {"ok": False, "error": f"no tool {name!r} here"}
        elif offered[name][0].touch and self.touch_needs_tap and session["kind"] == tools.VOICE:
            answer = {"ok": False, tools.NEEDS_TOUCH: True, "error": tools.TOUCH_ERROR}
        else:
            tool, fn = offered[name]
            try:
                answer = {"ok": True, "result": fn(tools.validate_args(tool, p.get("args")))}
            except tools.InvalidArgs as exc:
                answer = {"ok": False, "error": f"invalid arguments: {exc}"}
            except tools.ToolError as exc:
                answer = {"ok": False, "error": str(exc)}
            except Exception:
                answer = {"ok": False, "error": "the tool failed"}
            if answer["ok"]:
                try:
                    result, page = tools.split_result(hooks.tool_result(answer["result"]))
                except (TypeError, ValueError):
                    answer = {"ok": False, "error": "the tool failed"}
                else:
                    answer = {"ok": True, "result": result}
                    if page:
                        done = bool(session["screen"]) and session["kind"] == tools.VOICE
                        if done:
                            self.screen_pages.append({"sid": session["sid"], "app": self.app_id,
                                                      "screen": session["screen"], "tool": name,
                                                      "action": page[0], "path": page[1]})
                        answer[{"show": "shown", "open": "opened"}[page[0]]] = done
        self.tool_calls.append({**record, **answer})
        return answer

    def start(self):
        import http.server
        import threading

        broker = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                status, body = broker._handle(self.path, self.headers, self.rfile.read(
                    int(self.headers.get("Content-Length") or 0)))
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-broker",
                                        daemon=True)
        self._thread.start()
        if self._install:
            from .. import rpc
            rpc.install(rpc.Client(self.url, self.token, retries=0))
        return self

    def stop(self):
        if self._install:
            from .. import rpc
            rpc.flush()
            rpc.uninstall()
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    def _routes(self, op, p):
        from ..network_routes import RouteError
        try:
            return getattr(self.routes, op.split(".")[1])(p)
        except RouteError as exc:
            raise FakeBroker.Error(exc.code, str(exc), 409) from None

    def _handle(self, path, headers, raw):
        import fnmatch

        if headers.get("Authorization") != f"Bearer {self.token}":
            return 401, {"ok": False, "error": {"code": "unauthorized", "message": "bad token"}}
        if not path.startswith("/rpc/"):
            return 404, {"ok": False, "error": {"code": "not_found", "message": path}}
        op = path[len("/rpc/"):]
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            return 400, {"ok": False, "error": {"code": "invalid", "message": "bad JSON"}}
        self.calls.append((op, payload))
        if self.permissions is not None:
            rule = PERMISSION_RULES.get(op)
            if rule is None:
                return 404, {"ok": False, "error": {"code": "not_found", "message": f"no op {op}"}}
            body = payload if isinstance(payload, dict) else {}
            if op == "ha.call_service":
                reason = rule(self.permissions, self.app_id, body, picks=self.ha_picks,
                              legacy_ok=self.ha_legacy_ok, default=self._default_instance())
            else:
                reason = rule(self.permissions, self.app_id, body)
            if isinstance(reason, dict):
                return 403, {"ok": False, "error": {"code": "forbidden", **reason}}
            if reason:
                return 403, {"ok": False, "error": {"code": "forbidden", "message": reason}}
        elif not any(fnmatch.fnmatchcase(op, g) for g in self.grants):
            return 403, {"ok": False, "error": {"code": "forbidden", "message": f"{op} not granted"}}
        try:
            if op in self.handlers:
                result = self.handlers[op](payload)
            else:
                result = self._default(op, payload)
        except FakeBroker.Error as exc:
            return exc.status, {"ok": False, "error": {"code": exc.code, "message": exc.message}}
        return 200, {"ok": True, "result": result}

    def _default(self, op, p):
        if op.startswith("secrets."):
            return self._secret(op, p)
        if op.startswith("shares."):
            return self._share(op, p)
        if op.startswith("tools."):
            return self._tools(op, p)
        key = (p.get("app"), p.get("key"))
        if op == "settings.get":
            return {"found": key in self.settings, "value": self.settings.get(key)}
        if op == "state.get":
            return {"found": key in self.state, "value": self.state.get(key)}
        if op == "state.set":
            self.state[key] = p.get("value")
        elif op == "state.delete":
            self.state.pop(key, None)
        elif op == "state.keys":
            return sorted(k for a, k in self.state if a == p.get("app"))
        elif op == "ha.instances":
            return [dict(i) for i in self.instances]
        elif op in ("speakers.list", "speakers.devices", "speakers.announce", "speakers.play"):
            return self._speakers(op, p)
        elif op == "displays.status":
            return self._displays()
        elif op == "hub.quiet_hours":
            return dict(self.quiet_hours)
        elif op == "stays.current":
            return self._stay()
        elif op in ("assistant.status", "assistant.set"):
            return self._assistant(op, p)
        elif op.startswith("lifecycle."):
            return self._lifecycle(op, p)
        elif op == "notify.phone":
            return self._notify(p)
        elif op in ("network_routes.status", "network_routes.set"):
            return self._routes(op, p)
        elif op.startswith("appliances.") and self.appliance_hub is not None:
            return self._appliance_hub(op, p)
        elif op in ("appliances.report", "appliances.event", "appliances.signal"):
            return self._appliances(op, p)
        elif op == "ha.registry":
            return self._registry(p.get("platform"), self._instance(p))
        elif op == "ha.targets":
            return self._targets(p)
        elif op == "ha.get_all_states":
            states = self._states(p)
            if states is not None:
                return [s for s in states if self._readable(s.get("entity_id"))]
        elif op == "ha.get_entity_state":
            states = self._states(p)
            if states is not None:
                return next((s for s in states if s.get("entity_id") == p.get("entity_id")), None)
        return None

    def _readable(self, entity_id):
        from .. import grants
        return self.permissions is None or grants.can_read(self.permissions, entity_id)

    def _notify(self, p):
        """``notify.phone``: checked like the hub does, then kept in :attr:`phone_notifications`."""
        from .. import notify

        try:
            note = notify.check(p.get("title"), p.get("message"), p.get("key"),
                                p.get("priority", "default"), p.get("click"))
        except ValueError as exc:
            raise FakeBroker.Error("invalid", str(exc)) from None
        self.phone_notifications.append({"app": self.app_id, **note})
        return {"delivered": True}

    def _appliance_hub(self, op, p):
        """``appliances.*`` through :attr:`appliance_hub`, errors as the hub's broker sends them."""
        from .appliances import FakeHubError

        hub, name = self.appliance_hub, op.split(".", 1)[1]
        try:
            if name in ("report", "event", "signal", "register", "mine", "describe", "preflight"):
                args = (self.app_id, p, None) if name == "preflight" else (self.app_id, p)
                out = getattr(hub, name)(*args)
                if name in ("report", "event", "signal", "describe"):
                    self.appliance_reports.append({"op": name, "app": self.app_id, **p})
                    return {"accepted": bool(out)}
                return out
            return hub.consumer(name, p)
        except FakeHubError as exc:
            status = {"not_found": 404, "unavailable": 503, "bad_response": 502}.get(exc.code, 400)
            raise FakeBroker.Error(exc.code, str(exc), status) from None
        except ValueError as exc:
            raise FakeBroker.Error("invalid", str(exc)) from None

    def _appliances(self, op, p):
        """``appliances.*``: checked like the hub does, then kept in :attr:`appliance_reports`."""
        from .. import appliances as ap

        try:
            key = ap._name("appliance key", p.get("key"), ap._KEY_RE)
            if op == "appliances.report":
                ap.check_values(p.get("values"))
                ap._time("observed_at", p.get("observed_at"))
                if p.get("source") is not None:
                    ap.check_source(p["source"])
            elif op == "appliances.event":
                ap.Event.from_dict(p)
            else:
                ap.Signal.from_dict(p.get("signal"))
        except ValueError as exc:
            raise FakeBroker.Error("invalid", str(exc)) from None
        if self.appliance_keys is not None and key not in self.appliance_keys:
            raise FakeBroker.Error("not_found", f"no appliance {key!r} for this install", 404)
        self.appliance_reports.append({"op": op.split(".", 1)[1], "app": self.app_id, **p})
        return {"accepted": True}

    def _states(self, p):
        """The instance's :attr:`ha_states`, or None when the test set none."""
        return self.ha_states.get(self._instance(p))

    def _speakers(self, op, p):
        """``speakers.*`` from :attr:`speakers`, the way the hub answers them."""
        from .. import speakers as sdk

        if op == "speakers.devices":
            return [dict(d) for d in self.speakers]
        if op == "speakers.list":
            titles = {"sonos": "Sonos", "alexa": "Alexa", "ha": "Home Assistant"}
            out = []
            for d in self.speakers:
                label = f"{d['name']} ({titles.get(d.get('kind'), d.get('kind'))})"
                if not d.get("online", True):
                    label += " - offline"
                out.append([d.get("legacy_id") or d["id"], label])
            return sorted(out, key=lambda pair: pair[1].lower())
        ids = p.get("speakers")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise FakeBroker.Error("invalid", "speakers must be a list of strings")
        if op == "speakers.play":
            try:
                audio = base64.b64decode(p.get("audio") or "", validate=True)
            except (ValueError, TypeError):
                raise FakeBroker.Error("invalid", "audio must be base64") from None
            if not audio:
                raise FakeBroker.Error("invalid", "audio is required")
            if len(audio) > sdk.MAX_PLAY_BYTES:
                raise FakeBroker.Error("too_large", "audio is over 2 MB", 413)
        elif not str(p.get("message") or "").strip():
            raise FakeBroker.Error("invalid", "message is required")
        respect = p.get("respect_quiet_hours", False) if op == "speakers.announce" else False
        if not isinstance(respect, bool):
            raise FakeBroker.Error("invalid", "respect_quiet_hours must be true or false")
        quiet = respect and bool(self.quiet_hours.get("quiet"))
        known = {}
        for d in self.speakers:
            known[d["id"]] = d
            if d.get("legacy_id"):
                known.setdefault(d["legacy_id"], d)
        result = {}
        for i in dict.fromkeys(ids):
            d = known.get(i)
            caps = (d or {}).get("caps") or {}
            if d is None:
                result[i] = sdk.FAILED
            elif not d.get("online", True):
                result[i] = sdk.OFFLINE
            elif not (caps.get("audio") or (op == "speakers.announce" and caps.get("text"))):
                result[i] = sdk.UNSUPPORTED
            elif quiet:
                result[i] = sdk.QUIET
            else:
                result[i] = sdk.PLAYED
        if p.get("detail"):
            return result
        if quiet and result and all(s == sdk.QUIET for s in result.values()):
            return sdk.QUIET
        failed = [i for i, status in result.items() if status not in (sdk.PLAYED, sdk.QUIET)]
        if result and len(failed) == len(result):
            raise FakeBroker.Error("announce_error", "failed on every speaker", 500)
        return failed

    def _displays(self):
        now = _utcnow()
        return {
            "ready_since": (self.ready_since or self._created).isoformat(),
            "now": now.isoformat(),
            "clients": [{"ip": ip, "last_seen": seen.isoformat(),
                         "age_seconds": max(0, int((now - seen).total_seconds()))}
                        for ip, seen in sorted(self.heartbeats.items())],
            "screens": [{"id": s["id"], "name": s.get("name", ""), "render": _wire_render(s.get("render"))}
                        for s in self.screens],
        }

    def _stay(self):
        from .. import stays
        s = self.stay
        if s is None or (s.checkout is not None and s.checkout <= _utcnow()):
            return {"stay": None}
        def iso(t):
            return t.isoformat() if t else None
        return {"stay": {"guest": s.guest, "arrival": iso(s.arrival), "checkout": iso(s.checkout),
                         "admin": bool(s.admin),
                         "key": stays.key_of(s)}}

    def _assistant(self, op, p):
        if op == "assistant.set":
            if not isinstance(p.get("enabled"), bool):
                raise FakeBroker.Error("invalid", "enabled must be true or false")
            self.assistant = {"enabled": p["enabled"], "changed_at": _utcnow().isoformat(),
                              "source": f"app:{self.app_id}", "reason": str(p.get("reason") or "")[:120]}
        return dict(self.assistant)

    def _lifecycle(self, op, p):
        import re
        from datetime import datetime

        key = p.get("key")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}", key):
            raise FakeBroker.Error("invalid", "bad key")
        holds = op in ("lifecycle.hold", "lifecycle.release")
        table, field = (self.holds, "until") if holds else (self.wakes, "at")
        if op in ("lifecycle.release", "lifecycle.cancel_wake"):
            table.pop(key, None)
        else:
            try:
                when = datetime.fromisoformat(p.get(field))
            except (TypeError, ValueError):
                when = None
            if when is None or when.tzinfo is None:
                raise FakeBroker.Error("invalid", f"{field} must be an ISO time with a timezone")
            if when <= _utcnow():
                table.pop(key, None)
            else:
                table[key] = {field: when, "reason": str(p.get("reason") or "")[:120]}

        def wire(t):
            return {k: {f: (v.timestamp() if isinstance(v, datetime) else v) for f, v in e.items()}
                    for k, e in t.items()}
        return {"supervised": True, "holds": wire(self.holds), "wakes": wire(self.wakes)}

    def _registry(self, platform, instance=None):
        from .. import grants
        reg = self.registries.get(instance or self._default_instance()) or {}
        if self.permissions is not None:
            return grants.filter_registry(self.permissions, reg, platform)
        return grants.filter_registry(["ha.read:*"], reg, platform)

    def _secret(self, op, p):
        name = p.get("name")
        if not isinstance(name, str) or not name:
            raise FakeBroker.Error("invalid", "name is required")
        key = (self.app_id, name)
        if op == "secrets.get":
            return {"found": key in self.secrets, "value": self.secrets.get(key)}
        if op == "secrets.get_record":
            found = key in self.secrets
            return {"found": found, "value": self.secrets.get(key), "rev": self.secret_revs.get(key),
                    "fenced": True, "cred_rev": self.cred_rev}
        if op == "secrets.set":
            value = p.get("value")
            if not isinstance(value, str) or not value:
                raise FakeBroker.Error("invalid", "value must be a non-empty string")
            rev, cred_rev = p.get("rev"), p.get("cred_rev")
            if rev is None and cred_rev is None:
                self.secrets[key] = value
                self.secret_revs.pop(key, None)
                return None
            if rev is not None and (isinstance(rev, bool) or not isinstance(rev, int) or rev < 1):
                raise FakeBroker.Error("invalid", "rev must be a positive integer")
            if cred_rev is not None and not isinstance(cred_rev, str):
                raise FakeBroker.Error("invalid", "cred_rev must be a string")
            from ..secrets import _fence
            res = _fence(self.secrets, self.secret_revs, key, value, rev, cred_rev, self.cred_rev)
            return {"result": res.result, "rev": res.rev} if res.result != "cred_changed" else {"result": res.result}
        elif op == "secrets.delete":
            if key in self.secret_revs:
                raise FakeBroker.Error("versioned", "a versioned secret can't be deleted", 409)
            self.secrets.pop(key, None)
            self.secret_revs.pop(key, None)
        return None

    # Shares: the hub's rules (bdh_sdk.shares), kept in memory. The caller is
    # always this broker's app_id; change it to act as another app.
    SHARE_TYPES = {"text/calendar": 2 * 1024 * 1024, "application/json": 1024 * 1024,
                   "image/jpeg": None, "image/png": None, "image/webp": None}
    SHARE_MAX_BLOB = 6 * 1024 * 1024
    SHARE_QUOTA = 50 * 1024 * 1024
    SHARE_MAX_ATTACHMENTS = 200
    SHARE_KEEP = 2

    def _share(self, op, p):
        import base64
        import binascii
        import hashlib
        import re
        from datetime import datetime, timezone

        me = self.app_id
        hex_re = re.compile(r"[0-9a-f]{64}")
        if op == "shares.missing":
            hashes = p.get("sha256")
            if (not isinstance(hashes, list) or len(hashes) > 500
                    or not all(isinstance(h, str) and hex_re.fullmatch(h) for h in hashes)):
                raise FakeBroker.Error("invalid", "sha256 must be a list of at most 500 hex digests")
            return {"missing": [h for h in hashes if (me, h) not in self.share_blobs]}
        if op == "shares.put_blob":
            mime, text = p.get("mime"), p.get("data_b64")
            if mime not in self.SHARE_TYPES or not isinstance(text, str):
                raise FakeBroker.Error("invalid", f"unsupported mime {mime!r}")
            try:
                data = base64.b64decode(text, validate=True)
            except (binascii.Error, ValueError):
                raise FakeBroker.Error("invalid", "bad data_b64") from None
            limit = self.SHARE_TYPES[mime] or self.SHARE_MAX_BLOB
            if len(data) > min(limit, self.SHARE_MAX_BLOB):
                raise FakeBroker.Error("too_large", "blob too large")
            if mime in ("text/calendar", "application/json"):
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    raise FakeBroker.Error("invalid", f"{mime} must be UTF-8") from None
            sha = hashlib.sha256(data).hexdigest()
            if (me, sha) not in self.share_blobs:
                used = sum(b["size"] for (o, _), b in self.share_blobs.items() if o == me)
                if used + len(data) > self.SHARE_QUOTA:
                    raise FakeBroker.Error("too_large", "share quota exceeded")
                self.share_blobs[(me, sha)] = {"mime": mime, "size": len(data), "data": data}
            return {"sha256": sha}
        if op == "shares.publish":
            name = p.get("name")
            decl = self._share_decl(me, name)
            if decl is None:
                raise FakeBroker.Error("invalid", f"share {name!r} is not declared")
            main = self.share_blobs.get((me, p.get("main")))
            if main is None or main["mime"] != decl["type"]:
                raise FakeBroker.Error("invalid", f"main must be your own {decl['type']} blob")
            atts = p.get("attachments") or {}
            if not isinstance(atts, dict) or len(atts) > self.SHARE_MAX_ATTACHMENTS:
                raise FakeBroker.Error("invalid", "too many attachments")
            key_re = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
            for key, sha in atts.items():
                if not isinstance(key, str) or not key_re.fullmatch(key):
                    raise FakeBroker.Error("invalid", f"bad attachment key {key!r}")
                blob = self.share_blobs.get((me, sha))
                if blob is None or not blob["mime"].startswith("image/"):
                    raise FakeBroker.Error("invalid", f"attachment {key!r} must be your own image blob")
            revs = self.share_revisions.setdefault((me, name), [])
            contract = decl.get("contract")
            if contract:
                self._check_contract_publish(me, contract, main["data"], atts, revs)
            current = revs[-1]["revision"] if revs else 0
            expected = p.get("expected_revision")
            if expected is not None and expected != current:
                raise FakeBroker.Error("invalid", f"conflict: revision is {current}, not {expected}")
            self._share_rev_seq += 1
            revs.append({"revision": current + 1, "rev": self._share_rev_seq, "main": p["main"],
                         "attachments": dict(atts), "updated": datetime.now(timezone.utc).isoformat(),
                         "at": time.monotonic()})
            del revs[:-self.SHARE_KEEP]
            payload = {"provider": me, "name": name, "revision": current + 1}
            if contract:
                payload.update(contract=contract, rev=self._share_rev_seq)
                consumers = (c for c, read in self.contract_reads.items() if contract in read)
            else:
                consumers = (c for c, pr, n in self.share_grants if pr == me and n == name)
            recipients = [me] + sorted(c for c in set(consumers) if c != me)
            for app in recipients:
                self.share_events.append((app, f"_shares/{me}/{name}", payload))
            return {"revision": current + 1}
        if op == "shares.list":
            out = []
            for provider, decls in sorted(self.share_manifests.items()):
                for decl in decls:
                    if not self._may_open(me, provider, decl):
                        continue
                    revs = self.share_revisions.get((provider, decl["name"])) or []
                    out.append({"provider": provider, "provider_title": self.app_titles.get(provider, provider),
                                "name": decl["name"], "title": decl["title"], "type": decl["type"],
                                "contract": decl.get("contract"),
                                "revision": revs[-1]["revision"] if revs else 0,
                                "rev": revs[-1]["rev"] if revs else 0,
                                "updated": revs[-1]["updated"] if revs else None})
            return {"shares": out, "reads": sorted(self.contract_reads.get(me, ()))}
        if op == "shares.open":
            provider, name = p.get("provider"), p.get("name")
            decl = self._share_decl(provider, name)
            if not self._may_open(me, provider, decl or {"name": name}):
                raise FakeBroker.Error("forbidden", "share not granted", status=403)
            revs = self.share_revisions.get((provider, name)) or []
            if decl is None or not revs:
                raise FakeBroker.Error("not_found", "no such share", status=404)
            rev = revs[-1]
            if p.get("if_revision") == rev["revision"] or (p.get("if_rev") is not None
                                                           and p.get("if_rev") == rev["rev"]):
                return {"revision": rev["revision"], "rev": rev["rev"], "not_modified": True}
            main = self.share_blobs[(provider, rev["main"])]["data"]
            return {"revision": rev["revision"], "rev": rev["rev"], "type": decl["type"], "title": decl["title"],
                    "data_b64": base64.b64encode(main).decode("ascii"),
                    "attachments": {k: f"/apps/_share/{sha}" for k, sha in rev["attachments"].items()}}
        raise FakeBroker.Error("unknown_op", op, status=404)

    def _check_contract_publish(self, provider, contract, data, attachments, revs):
        from .. import contracts
        if not self._contract_allowed(contract, provider):
            raise FakeBroker.Error("invalid", f"{provider} may not publish {contract}")
        if attachments:
            raise FakeBroker.Error("invalid", "contract shares have no attachments")
        try:
            c = contracts.get(contract)
            if len(data) > c.max_bytes:
                raise FakeBroker.Error("invalid", f"{contract} is over {c.max_bytes} bytes")
            contracts.validate(c, json.loads(data.decode("utf-8")))
        except (ValueError, UnicodeDecodeError) as exc:
            raise FakeBroker.Error("invalid", f"{contract}: {exc}") from None
        if revs and time.monotonic() - revs[-1]["at"] < self.contract_publish_interval:
            raise FakeBroker.Error("rate_limited", f"{contract} was published less than "
                                   f"{self.contract_publish_interval:g} s ago", status=429)

    def _share_decl(self, app_id, name):
        for decl in self.share_manifests.get(app_id, ()):
            if decl["name"] == name:
                return decl
        return None
