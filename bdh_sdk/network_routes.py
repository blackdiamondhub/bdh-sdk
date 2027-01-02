"""Network routes the hub manages for an app: turn a route on or off for one of its named targets.

The first (and so far only) route is Sun Peaks' "TVs via USA": a UniFi traffic route that sends the
internet traffic of the TVs it lists out through the WireGuard tunnel to Mercer Island. The hub owns
everything about it: the UniFi console, its API key, which route, and which UniFi clients (MACs) each
TV is. An app only ever sees the TV keys and labels the hub's site config names, and asks to turn one
on or off::

    from bdh_sdk import network_routes as nr

    nr.status("tvs_via_usa")
    # {"route": "tvs_via_usa", "configured": True, "seq": 7, "route_state": "ok",
    #  "tunnel": "connected",
    #  "tvs": [{"key": "office", "label": "Office", "mode": "toggle", "state": "off"}, ...]}

    nr.set("tvs_via_usa", "office", True, ticket=ticket, request_id=rid)
    # {"route": "tvs_via_usa", "result": "confirmed", "seq": 8}

Both need the ``unifi.route:<route>`` permission, and only the app the hub's site config names for the
route may call them (any other install is ``forbidden``, even with the same grant). :func:`set` also
needs an admin's **action ticket**
for exactly this change: the page asks the hub for one with
``bdh.actionTicket({op: "network_routes.set", args: {route, tv, on}, request_id})`` and posts it to
its backend, which passes it on with the same ``request_id`` (:func:`bdh_sdk.appliances.ticket` reads
it from the request, with the visitor id the hub signed). A guest never gets one, and the backend must
also check the signed identity is an admin (:func:`bdh_sdk.identity.signed_admin`) before asking.

``mode`` is ``toggle`` (the admin can turn it on or off), ``network`` (the TV is on a network the
hub's site config says is always routed; read-only, ``state`` is ``on`` only while that network's route
is enabled and matches, else ``unknown``) or ``unmapped`` (no UniFi client picked for it in Settings).
``state`` is ``on``, ``off``, ``mixed`` (some of its clients listed) or ``unknown``.

``state`` is what is **configured** in UniFi (read back), not where the TV's traffic was seen to go:
nothing here checks egress. Say "On", never "in the USA".

``route_state``: ``ok``, ``invalid`` (the route changed in UniFi: fix it in Settings; ``problem`` says
how), ``unreachable``, ``not_configured`` or ``stopped`` (an admin stopped changes; ``stop_state`` is
``disabled`` (read back off), ``unconfirmed`` or ``stopping`` (not finished: treat as unconfirmed)).
``tunnel``: ``connected``, ``down`` or ``unknown``. If the tunnel is down, traffic may fall back to the
local internet.

:func:`set` answers only ``{route, result, seq}``; read :func:`status` afterwards for the states.
``result``: ``confirmed`` (read back from UniFi), ``unchanged`` (already so; no
write), ``unconfirmed`` (the write may or may not have landed: read the status again, never retry on
your own; a lost or failed reply from :func:`set` means the same) or raises :class:`RouteError` with
``code`` (``not_admitted``, ``bad_ticket`` (also a replayed ticket), ``authority_changed``,
``config_changed``, ``busy``, ``route_invalid``, ``stopped``, ``not_configured``, ``unifi_error``
(UniFi refused or couldn't be reached; nothing was written), ``invalid``, ``forbidden``...). ``seq``
orders answers: the hub takes it *before* it reads UniFi, so a status with a lower ``seq`` than one
already shown is older and must be dropped.

In a container (after :func:`bdh_sdk.rpc.install`) the calls go to the broker as
``network_routes.status`` / ``network_routes.set``. Without a backend, :class:`MemoryRoutesBackend`
answers (unit tests). This module does not import Django.
"""
import re

__all__ = [
    "MODES", "OP_SET", "RESULTS", "ROUTE_STATES", "STATES", "TUNNEL_STATES", "MemoryRoutesBackend",
    "RouteError", "action_args", "permission", "set", "set_backend", "status",
]

#: The action-ticket op for :func:`set` (``bdh.actionTicket({op: OP_SET, ...})``).
OP_SET = "network_routes.set"
PERMISSION_PREFIX = "unifi.route:"
NAME = r"[a-z][a-z0-9_]{0,39}"
_NAME_RE = re.compile(NAME)
MODES = ("toggle", "network", "unmapped")
STATES = ("on", "off", "mixed", "unknown")
ROUTE_STATES = ("ok", "invalid", "unreachable", "not_configured", "stopped")
TUNNEL_STATES = ("connected", "down", "unknown")
RESULTS = ("confirmed", "unchanged", "unconfirmed")


class RouteError(Exception):
    """A refused or failed call; ``code`` says why (module docstring)."""

    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code


def _name(what, value):
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ValueError(f"{what} must match {NAME}, got {value!r}")
    return value


def permission(route):
    """The permission an app declares for ``route``: ``unifi.route:<route>``."""
    return PERMISSION_PREFIX + _name("route", route)


def action_args(route, tv, on):
    """The action ticket's args for turning ``tv`` on or off: exactly ``{route, tv, on}``, ``on`` a real
    bool. ``ValueError`` when an argument is bad."""
    if type(on) is not bool:
        raise ValueError("on must be true or false")
    return {"route": _name("route", route), "tv": _name("tv", tv), "on": on}


class MemoryRoutesBackend:
    """In-memory routes for tests: ``tvs`` is ``{route: [{"key", "label", "mode", "state"}]}``;
    :meth:`set` flips a toggle TV and records the call in ``calls`` (the ticket as given), answering
    ``{route, result, seq}`` like the hub. Set ``forbidden = True`` to act as another app's install
    (every call is refused ``forbidden``), ``tunnel`` / ``route_state`` / ``stop_state`` to shape status."""

    def __init__(self, tvs=None):
        self.tvs = tvs if tvs is not None else {}
        self.calls = []
        self.seq = 0
        self.tunnel = "connected"
        self.route_state = "ok"
        self.stop_state = None
        self.forbidden = False

    def _check(self):
        if self.forbidden:
            raise RouteError("forbidden", "this route belongs to another app")

    def _answer(self, route):
        if route not in self.tvs:
            return {"route": route, "configured": False, "seq": self.seq, "route_state": "not_configured",
                    "tunnel": "unknown", "tvs": []}
        out = {"route": route, "configured": True, "seq": self.seq, "route_state": self.route_state,
               "tunnel": self.tunnel, "tvs": [dict(tv) for tv in self.tvs[route]]}
        if self.route_state == "stopped":
            out["stop_state"] = self.stop_state or "stopping"
        return out

    def status(self, payload):
        self._check()
        return self._answer(payload["route"])

    def set(self, payload):
        self.calls.append(dict(payload))
        self._check()
        route = payload["route"]
        if not payload.get("ticket"):
            raise RouteError("bad_ticket")
        if self.route_state == "stopped":
            raise RouteError("stopped")
        for tv in self.tvs.get(route, ()):
            if tv["key"] == payload["tv"]:
                if tv["mode"] != "toggle":
                    raise RouteError("invalid", "that TV can't be changed here")
                want = "on" if payload["on"] else "off"
                if tv["state"] == want:
                    return {"route": route, "result": "unchanged", "seq": self.seq}
                tv["state"] = want
                self.seq += 1
                return {"route": route, "result": "confirmed", "seq": self.seq}
        raise RouteError("invalid", "no such TV")


_backend = MemoryRoutesBackend()


def set_backend(backend):
    """Install the backend (``status(payload)``, ``set(payload)``); ``None`` restores a fresh memory one."""
    global _backend
    _backend = backend if backend is not None else MemoryRoutesBackend()


def backend():
    return _backend


def status(route):
    """The route's TVs and states (module docstring). Raises :class:`RouteError`."""
    return _backend.status({"route": _name("route", route)})


def set(route, tv, on, *, ticket, request_id, vid=None):  # noqa: A001 - the module's verb
    """Turn ``tv`` on or off on ``route`` with an admin's action ticket for exactly this (module
    docstring). ``ticket`` is the string the page got (a :class:`bdh_sdk.appliances.Ticket` carries the
    visitor id too). Raises :class:`RouteError`; ``ValueError`` for bad arguments."""
    args = action_args(route, tv, on)
    if not isinstance(request_id, str) or not request_id or len(request_id) > 64:
        raise ValueError("request_id is required")
    if not isinstance(ticket, str) or not ticket:
        raise RouteError("bad_ticket")
    if vid is None:
        vid = getattr(ticket, "vid", "") or ""
    return _backend.set({**args, "ticket": str(ticket), "vid": vid, "request_id": request_id})
