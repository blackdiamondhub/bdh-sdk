"""An in-memory appliance hub for app and connector tests (seam S4, S6, S14, S15, S16).

:class:`FakeAppliances` answers what a connector and a consumer ask the hub:

- connector ops: ``register`` / ``mine`` / ``describe`` / ``report`` /
  ``event`` / ``signal`` and ``preflight`` (the S15.4 checks plus the S4
  write permit, granted once per command and never reopened);
- consumer ops (``ap.client``): ``state``, ``history``, ``command``,
  ``command_status``, ``next_allowed``, ``open_commands`` and ``wait``.

Commands are checked like the hub checks them: the ticket, the grant or own
binding (S13), guest sharing (S11), ``confirm: "screen"`` (S14), the shared
``check_command`` (S1/S12), rate limits and caps (S7), and idempotent accept
per ``(install, request_id)``. An accepted command is dispatched to the
connector's ``execute`` (in-process with :meth:`FakeAppliances.serve`, or
through the real signed endpoint with :class:`ExecuteHarness`) and reconciled
the way S16 says: evidence bound to the attempt counts even when it arrives
before the ack, a lost ack ends ``observed`` or ``timed_out``, and a final
state is never rewritten.

Use it with :func:`install_fake_appliances`::

    with install_fake_appliances(app_id="petkit") as hub:
        hub.add("feeder", "pet_feeder/1", local_id="d1")
        hub.serve(petkit.connector.write.execute)
        res = ap.client.command("feeder", "feed", 1, hub.ticket("feeder", "feed", 1))
"""
import asyncio
import contextlib
import dataclasses
import hashlib
import itertools
import json
import logging
import os
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path

from .. import appliances as ap
from ..appliance_contracts import (SETTLE_NO_SENSOR, SETTLE_VALUE_MATCH, CommandError, check_command,
                                   check_descriptor, parse_rate, value_digest)

__all__ = ["ExecuteHarness", "FakeAppliances", "FakeHubError", "VendorDouble", "install_fake_appliances",
           "load_seam_vectors", "run_seam_vector"]

#: How long the hub waits past ``observe_by`` for reports in flight (S16.5).
CLOSE_GRACE = 5.0
#: How long past ``send_by`` the hub waits for a ``confirmed`` on a control with no sensor (S16, §13).
CONFIRM_WINDOW = 15.0
OPEN, FINAL = ("accepted", "dispatched"), ap.FINAL_STATES
_LOGGERS = ("bdh_sdk.runtime.commands", "bdh_sdk.appliances")


def load_seam_vectors():
    """The shared seam vectors (``seam_vectors.json``) as a dict."""
    return json.loads((Path(__file__).parent / "seam_vectors.json").read_text(encoding="utf-8"))


class FakeHubError(Exception):
    """What the fake raises where the hub answers with an error (``code``) instead of a result."""

    def __init__(self, code, message="", maybe_sent=False):
        super().__init__(message or code)
        self.code = code
        self.maybe_sent = maybe_sent


class FakeAppliances:
    """An in-memory hub for appliances: install it with :func:`install_fake_appliances`.

    ``app_id`` is the app under test: it is both the connector bound to the
    appliances :meth:`add` makes (unless told otherwise) and the consumer
    submitting commands. ``grants`` (manifest permission strings) are the
    consumer's ``appliances.*`` grants; None means it uses its own binding
    (S13). The clock is real time plus :meth:`advance`.

    Knobs: :attr:`auto_dispatch` (dispatch each accepted command at once;
    off to drive :meth:`begin` / :meth:`ack` by hand), :attr:`drop_ack` (lose
    the next execute answers), :attr:`unreachable` (every op fails as a
    refused connection), :attr:`faults` (``"before"``/``"after"`` entries: the
    next ``command`` fails before or after the hub took it) and
    :attr:`on_preflight` (runs before the preflight checks; a barrier),
    :attr:`paused` (control is paused: new commands are refused ``paused`` to a
    caller that sent ``reasons`` 2 or more, ``writes_disabled`` to older ones)
    and :attr:`legacy_preflight` (answer ``ok`` without ``authority``, as a hub
    without the permit-time authority check does). :meth:`change_authority`
    moves an appliance's admitted authority without a new epoch.
    """

    app_from_token = True

    def __init__(self, app_id="test", *, grants=None, first_party=True, auto_dispatch=True, deadline_s=10.0):
        self.app_id = app_id
        self.grants = None if grants is None else list(grants)
        self.first_party = first_party
        self.auto_dispatch = auto_dispatch
        self.deadline_s = deadline_s
        self.drop_ack = False
        self.unreachable = False
        self.faults = []
        self.on_preflight = None
        self.paused = False
        # M8 §2.1: a page ticket stands only with its session's vid. False emulates a hub before the gate.
        self.require_vid = True
        self.legacy_preflight = False
        self.caller = None  # act as another install for connector ops (wrong-caller tests)
        # The pre-S16 rule, for the harness's negative control only: drop evidence before the ack.
        self.evidence_after_ack_only = False
        self.appliances = {}  # key -> dict (see add)
        self.proposals = {}  # (app, local_id) -> register payload
        self.commands = {}  # command_id -> record
        self.requests = {}  # (scope, request_id) -> (digest, command_id, caller)
        self.tickets = {}  # ticket -> dict
        self.reports = []  # connector report/event/signal/describe payloads with "op" and "app"
        self.preflights = []  # (attempt_id, answer)
        self.violations = []  # connector contract violations the hub would log
        self.route = None  # fn(ApplianceRef, Command) -> execute answer dict
        self._offset = 0.0
        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._claims_dir = None

    # -- time --------------------------------------------------------------------------------------

    def now(self):
        return time.time() + self._offset

    def advance(self, seconds):
        """Move the hub's clock on (rate windows, ``observe_by``) and close what ran out."""
        self._offset += seconds
        self.sweep()

    # -- setup -------------------------------------------------------------------------------------

    def add(self, key, contract="lights/1", name=None, *, values=None, descriptor=None, local_id="",
            connector=None, guest_shared=False, guests_can=(), sensitivity="normal"):
        """Register a connected appliance; its :class:`~bdh_sdk.appliances.ApplianceRef`.

        ``connector`` is the app bound to it (default :attr:`app_id`);
        ``guest_shared`` shares it with guests, and ``guests_can`` lists the
        controls an admin's per-appliance switch opens to guests ("Guests can
        feed").
        """
        c = ap.contract(contract)
        ref = ap.ApplianceRef(key, c.extends or c.id, name or c.title, contract if c.extends else None, local_id)
        with self._lock:
            self.appliances[key] = {
                "ref": ref, "contract": contract, "values": dict(values or {}),
                "observed_at": self.now() if values else None,
                "descriptor": check_descriptor(c, descriptor) if descriptor else {},
                "connector": connector or self.app_id, "binding_gen": 1, "auth_epoch": 0,
                "guest_shared": guest_shared, "guests_can": set(guests_can), "sensitivity": sensitivity,
                "history": [], "authority": _authority(contract, 0),
            }
        return ref

    def connect(self, local_id, key=None, *, app=None):
        """An admin connects a proposed device (``register`` answered ``proposed``); its key."""
        app = app or self.app_id
        with self._lock:
            p = self.proposals[(app, local_id)]
            key = key or f"{app}-{local_id}".lower().replace(".", "-")[:64]
            self.add(key, p.get("extends") or p["type"], p["name"], local_id=local_id, connector=app)
            p["key"] = key
        return key

    def bump_epoch(self, key):
        """A change that could narrow who may command ``key`` (S15.1)."""
        with self._lock:
            self.appliances[key]["auth_epoch"] += 1

    def change_authority(self, key):
        """The admitted authority of ``key`` changes under the same contract id and epoch (a widened
        extension approved, say): commands accepted before it no longer get a permit."""
        with self._lock:
            a = self.appliances[key]
            a["authority"] = _authority(a["contract"], a["authority"])

    def rebind(self, key, connector=None):
        """Rebind ``key`` (a new binding generation; optionally to another app)."""
        with self._lock:
            a = self.appliances[key]
            a["binding_gen"] += 1
            a["auth_epoch"] += 1
            if connector:
                a["connector"] = connector

    def share(self, key, shared=True):
        with self._lock:
            self.appliances[key]["guest_shared"] = shared
            self.appliances[key]["auth_epoch"] += 1

    def ticket(self, key=None, control=None, value=None, *, principal="admin", request_id=None, kind="page",
               uses=None, ttl=None, session="s1"):
        """A principal ticket as the hub would mint it (S5).

        A ``page`` ticket is bound to ``key``/``control``/``value`` (and
        ``request_id`` when given), single use, 30 s, and to its session's visitor
        id: the :class:`~bdh_sdk.appliances.Ticket` returned carries it
        (:meth:`vid`), and a command must send it. A ``tool`` ticket binds
        only the person: 10 uses, 60 s.
        """
        t = f"bdhpt1.fake{next(self._ids)}"
        page = kind == "page"
        with self._lock:
            self.tickets[t] = {
                "kind": kind, "principal": principal, "session": session, "request_id": request_id,
                "key": key, "control": control, "vid": self.vid(session),
                "digest": value_digest(key, control, value) if page else None,
                "uses": uses if uses is not None else (1 if page else 10),
                "expires": self.now() + (ttl if ttl is not None else (30 if page else 60)),
            }
        return ap.Ticket(t, self.vid(session))

    @staticmethod
    def vid(session="s1"):
        """The visitor id the fake hub gives ``session`` (what ``request.bdh_visitor_id`` would be)."""
        return f"fakevid-{session}"[:64]

    def ticket_vid(self, value):
        """The vid of the session ``value`` was minted for: what :func:`ap.ticket` attaches when a test posts
        to a view without the hub's signed identity."""
        with self._lock:
            return (self.tickets.get(value) or {}).get("vid", "")

    def sign_out(self, session="s1"):
        """End ``session``: its tickets stop working and every appliance's epoch moves on (S5)."""
        with self._lock:
            for t in self.tickets.values():
                if t["session"] == session:
                    t["uses"] = 0
            for a in self.appliances.values():
                a["auth_epoch"] += 1

    def serve(self, execute, *, claims_dir=None):
        """Dispatch commands to ``execute(appliance, cmd)`` in-process, through the SDK's claim store."""
        from ..runtime import commands

        if claims_dir is None:
            if self._claims_dir is None:
                self._claims_dir = tempfile.mkdtemp(prefix="bdh-fake-claims-")
            claims_dir = self._claims_dir
        claims = commands.ClaimStore(Path(claims_dir) / "commands.sqlite")
        module = types.SimpleNamespace(execute=execute)

        def route(ref, cmd):
            with self._ensure_installed():
                return commands.execute(module, ref, cmd, self.appliances[ref.key]["binding_gen"], claims)

        self.route = route
        return route

    @contextlib.contextmanager
    def installed(self):
        """Make this fake the appliances backend for the block (nests; restores the previous one)."""
        prev = ap._backend
        ap.set_backend(self)
        try:
            yield self
        finally:
            ap.set_backend(prev)

    def _ensure_installed(self):
        # Concurrent dispatches (barrier tests) must not swap the global backend under each
        # other: install it once around the test, and only fall back to a swap when it isn't.
        return contextlib.nullcontext() if ap._backend is self else self.installed()

    # -- connector ops (the appliances backend protocol) -------------------------------------------

    def _caller(self, app_id):
        return self.caller or app_id or self.app_id

    def _up(self):
        if self.unreachable:
            raise FakeHubError("unavailable", "connection refused")

    def report(self, app_id, payload):
        self._up()
        caller = self._caller(app_id)
        with self._lock:
            a = self.appliances.get(payload.get("key"))
            if a is None or a["connector"] != caller:
                raise FakeHubError("not_found", f"no appliance {payload.get('key')!r} for this install")
            ap.check_values(payload.get("values"), a["contract"])
            self.reports.append({"op": "report", "app": caller, **payload})
            at = payload.get("observed_at", self.now())
            a["values"].update(payload["values"])
            a["observed_at"] = at
            for name, v in payload["values"].items():
                a["history"].append((at, name, v))
            if payload.get("command_id"):
                self._evidence(caller, a, payload)
            self._readings(a, payload)
        return True

    def event(self, app_id, payload):
        self._up()
        self.reports.append({"op": "event", "app": self._caller(app_id), **payload})
        return True

    def signal(self, app_id, payload):
        self._up()
        self.reports.append({"op": "signal", "app": self._caller(app_id), **payload})
        return True

    def register(self, app_id, payload):
        self._up()
        app = self._caller(app_id)
        ap.get_type(payload.get("type"))
        with self._lock:
            p = self.proposals.setdefault((app, payload["local_id"]), dict(payload))
            if p.get("key"):
                return {"status": "connected", "key": p["key"]}
        return {"status": "proposed"}

    def mine(self, app_id, payload):
        self._up()
        app = self._caller(app_id)
        with self._lock:
            return {"appliances": [dataclasses.replace(a["ref"], binding_gen=a["binding_gen"]).to_dict()
                                   for a in self.appliances.values() if a["connector"] == app]}

    def describe(self, app_id, payload):
        self._up()
        app = self._caller(app_id)
        with self._lock:
            a = self.appliances.get(payload.get("key"))
            if a is None or a["connector"] != app:
                raise FakeHubError("not_found", "no such appliance")
            a["descriptor"] = check_descriptor(ap.contract(a["contract"]), payload.get("descriptor"))
            self.reports.append({"op": "describe", "app": app, **payload})
        return True

    def preflight(self, app_id, payload, timeout=None):
        """S15.4 plus the S4 write permit: ``{"ok": True, "authority"}`` or ``{"ok": False, "reason"}``."""
        self._up()
        if self.on_preflight is not None:
            self.on_preflight(payload)
        caller = self._caller(app_id)
        with self._lock:
            answer = self._preflight(caller, payload)
            self.preflights.append((payload.get("attempt_id"), answer))
            return answer

    def _preflight(self, caller, p):
        rec, att = self._attempt(p.get("attempt_id"))
        if rec is None:
            return {"ok": False, "reason": "stale_attempt"}
        a = self.appliances[rec["key"]]
        if a["connector"] != caller:
            return {"ok": False, "reason": "not_bound"}
        if (p.get("binding_gen"), p.get("auth_epoch")) != (rec["binding_gen"], rec["auth_epoch"]) \
                or (a["binding_gen"], a["auth_epoch"]) != (rec["binding_gen"], rec["auth_epoch"]):
            return {"ok": False, "reason": "authority_changed"}
        if rec["current"] != att["id"] or att["state"] != "sending":
            return {"ok": False, "reason": "stale_attempt"}
        if self.now() >= rec["send_by"]:
            return {"ok": False, "reason": "deadline"}
        if a["authority"] != rec["authority"]:
            return {"ok": False, "reason": "authority_changed"}
        if rec["permit"] is not None:
            return {"ok": False, "reason": "already_permitted"}
        rec["permit"] = att["id"]
        att["permitted_at"] = self.now()
        att["results"] = p.get("execute_results", 1) if isinstance(p.get("execute_results"), int) else 1
        return {"ok": True} if self.legacy_preflight else {"ok": True, "authority": rec["authority"]}

    # -- consumer ops ------------------------------------------------------------------------------

    def consumer(self, op, payload):
        self._up()
        fn = getattr(self, "_op_" + op, None)
        if fn is None:
            raise FakeHubError("not_found", f"no op appliances.{op}")
        if op == "command" and self.faults:
            fault = self.faults.pop(0)
            if fault == "before":
                raise FakeHubError("unavailable", "connection refused")
            if fault != "after":
                raise AssertionError(f"unknown fault {fault!r}")
            fn(payload)  # the hub took it; the answer is lost
            raise FakeHubError("bad_response", "502 from the hub after it took the command", maybe_sent=True)
        return fn(payload)

    def _principal(self, ticket, use=False):
        """``(principal_class, ticket dict)``, or raises ``bad_ticket``."""
        t = self.tickets.get(ticket)
        if t is None or t["uses"] <= 0 or t["expires"] <= self.now():
            raise CommandError("bad_ticket", "")
        if use:
            t["uses"] -= 1
        return t["principal"], t

    def _visible(self, a, op, principal="admin"):
        if self.grants is None:
            ok = a["connector"] == self.app_id
        else:
            from ..plugins import parse_appliance_permission
            ops = ("read", "control") if op == "read" else (op,)  # a control grant reads too
            ok = False
            for g in self.grants:
                parsed = parse_appliance_permission(g)
                if parsed and parsed[0] in ops and (parsed[1] == a["contract"]
                                                    or (parsed[1] == "*" and a["sensitivity"] == "normal")):
                    ok = True
        if principal == "guest":
            ok = ok and a["guest_shared"] and a["sensitivity"] == "normal"
        return ok

    def _view(self, a):
        ref = a["ref"]
        return {**ref.to_dict(), "values": dict(a["values"]), "observed_at": a["observed_at"],
                "descriptor": a["descriptor"]}

    def _get(self, key, op, ticket=None):
        principal = "admin"
        if ticket is not None:
            try:
                principal, _ = self._principal(ticket)
            except CommandError:
                raise FakeHubError("bad_ticket", "") from None
        a = self.appliances.get(key)
        if a is None or not self._visible(a, op, principal):
            raise FakeHubError("not_found", "no such appliance")
        return a

    def _op_state(self, p):
        with self._lock:
            if p.get("key") is not None:
                return {"appliances": [self._view(self._get(p["key"], "read", p.get("ticket")))]}
            principal = self._principal(p["ticket"])[0] if p.get("ticket") else "admin"
            return {"appliances": [self._view(a) for a in self.appliances.values()
                                   if self._visible(a, "read", principal)]}

    def _op_history(self, p):
        with self._lock:
            a = self._get(p["key"], "history", p.get("ticket"))
            if p["until"] - p["since"] > 31 * 86400:
                raise FakeHubError("invalid", "31 days at most")
            points = [[t, v] for t, name, v in a["history"] if name == p["sensor"] and p["since"] <= t <= p["until"]]
            return {"key": p["key"], "sensor": p["sensor"], "points": points[-5000:]}

    def _op_command_status(self, p):
        self.sweep()
        with self._lock:
            rec = self.commands.get(p.get("id"))
            if rec is None or rec["app"] != self.app_id:
                raise FakeHubError("not_found", "no such command")
            return self._result(rec, _reasons(p))

    def _op_next_allowed(self, p):
        with self._lock:
            a = self._get(p["key"], "read", p.get("ticket"))
            principal = self._principal(p["ticket"])[0] if p.get("ticket") else "admin"
            return {"next_allowed_at": self._next_allowed(a, p["control"], principal)}

    def _op_open_commands(self, p):
        self.sweep()
        with self._lock:
            self._get(p["key"], "read", p.get("ticket"))
            return {"commands": [self._result(r, _reasons(p)) for r in self.commands.values()
                                 if r["key"] == p["key"] and r["app"] == self.app_id
                                 and (_open(r) or self.now() - r["at"] < 60)]}

    def _op_command(self, p, *, via="page", confirmation=None):
        """S6 ``appliances.command``: refusals come back as ``refused`` results, never errors."""
        key, control, value = p.get("key"), p.get("control"), p.get("value")
        scope = f"app:{self.app_id}"
        request_id = p.get("request_id")
        with self._lock:
            if request_id is not None:
                digest = value_digest(key, control, value)
                # M8 §2.3.1: the credential and its session's vid before the request id is looked up, and a
                # receipt only for the caller (principal and vid) that made it, as the hub does.
                try:
                    caller = self._credential(p)
                except CommandError as exc:
                    return self._refused(exc.reason)
                seen = self.requests.get((scope, request_id))
                if seen is not None:
                    if seen[0] != digest or seen[2] != caller:
                        return self._refused("request_id_reused")
                    # The recorded outcome, marked as a replay of this request_id (client.command
                    # trusts a refusal after a maybe-sent attempt only with this marker).
                    return {**self._result(self.commands[seen[1]]), "replayed": True, "request_id": request_id}
            if self.paused:
                return self._refused("paused" if _reasons(p) >= 2 else "writes_disabled")
            try:
                rec = self._accept(p, via, confirmation)
            except CommandError as exc:
                return self._refused(exc.reason)
            if request_id is not None:
                self.requests[(scope, request_id)] = (value_digest(key, control, value), rec["id"], caller)
            accepted = self._result(rec)
        if self.auto_dispatch:
            self.dispatch(rec["id"])
        return accepted

    def confirm(self, key, control, value, *, principal="admin", request_id=None):
        """The S14 screen path: prepare, hold, redeem and submit (``via=screen``); a result dict."""
        t = self.ticket(key, control, value, principal=principal, request_id=request_id)
        return self._op_command({"key": key, "control": control, "value": value, "ticket": t, "vid": t.vid,
                                 "request_id": request_id}, via="screen", confirmation=f"conf-{uuid.uuid4().hex[:8]}")

    def _credential(self, p):
        """Who sends a command with a request id, checked before its receipt is looked up (M8 §2.3.1):
        ``(principal, vid)``. No ticket is ``needs_ticket``; an unknown or expired one, or a page ticket
        without its session's vid, ``bad_ticket``. A spent ticket still names its caller: its own retry
        gets the replay."""
        if not p.get("ticket"):
            raise CommandError("needs_ticket", "")
        t = self.tickets.get(p["ticket"])
        if t is None or t["expires"] <= self.now():
            raise CommandError("bad_ticket", "")
        if t["kind"] == "page" and self.require_vid and p.get("vid") != t["vid"]:
            raise CommandError("bad_ticket", "")
        return t["principal"], t["vid"]

    def _accept(self, p, via, confirmation):
        key, control, value = p.get("key"), p.get("control"), p.get("value")
        if not p.get("ticket"):
            raise CommandError("needs_ticket", "")
        principal, t = self._principal(p["ticket"])
        if t["kind"] == "page" and self.require_vid and p.get("vid") != t["vid"]:
            raise CommandError("bad_ticket", "")  # M8: no vid, or another session's
        a = self.appliances.get(key)
        if a is None:
            raise CommandError("bad_ticket" if t["key"] not in (None, key) else "not_granted", "")
        if t["kind"] == "page" and (t["key"], t["control"]) != (key, control):
            raise CommandError("bad_ticket", "")
        if t["kind"] == "page" and t["request_id"] is not None and t["request_id"] != p.get("request_id"):
            raise CommandError("bad_ticket", "")
        if not self.first_party:
            raise CommandError("not_granted", "")
        if self.grants is None:
            granted = a["connector"] == self.app_id
        else:
            from ..plugins import appliance_permission_covers
            granted = any(appliance_permission_covers(g, "control", a["contract"], control, a["sensitivity"])
                          for g in self.grants)
        if not granted:
            raise CommandError("not_granted", "")
        c = ap.contract(a["contract"])
        ctl = c.controls.get(control)
        if principal == "guest":
            if not a["guest_shared"]:
                raise CommandError("not_shared", "")
            if ctl is not None and not (ctl.guest or control in a["guests_can"]):
                raise CommandError("guest_not_allowed", "")
        if ctl is None:
            raise CommandError("unknown_control", "")
        if ctl.confirm == "screen" and confirmation is None:
            raise CommandError("needs_screen", "")
        normalised = check_command(c, control, value, a["descriptor"])
        if t["kind"] == "page" and t["digest"] != value_digest(key, control, normalised):
            raise CommandError("bad_ticket", "")
        now = self.now()
        reason = self._limited(a, key, control, ctl, c, principal, now)
        if reason:
            raise CommandError(reason, "")
        self._principal(p["ticket"], use=True)
        deadline = p.get("deadline_s") or self.deadline_s
        send_by = now + deadline
        rec = {
            "id": str(uuid.uuid4()), "key": key, "contract": a["contract"], "control": control,
            "value": normalised, "principal": principal, "via": via, "confirmation": confirmation,
            "request_id": p.get("request_id"),
            # No id: a fresh one, as the hub's pipeline does after _correlation.
            "correlation_id": _correlation(self.app_id, p.get("correlation_id")) or str(uuid.uuid4()),
            "issued_at": now, "send_by": send_by,
            "observe_by": send_by + (ctl.observe["within"] if ctl.observe else CONFIRM_WINDOW), "ended": False,
            # §13.5: settled by the rule frozen here, never by the live contract (a rebuild mid-command).
            "settle_class": ctl.settle_class, "observe": dict(ctl.observe) if ctl.observe else None,
            "tolerance": ctl.tolerance,
            "binding_gen": a["binding_gen"], "auth_epoch": a["auth_epoch"], "authority": a["authority"],
            "state": "accepted", "reason": None, "at": now, "value_observed": None,
            "history": ["accepted"], "attempts": [], "current": None, "permit": None, "app": self.app_id,
        }
        self.commands[rec["id"]] = rec
        return rec

    def _limited(self, a, key, control, ctl, c, principal, now):
        mine = [r for r in self.commands.values() if r["key"] == key and r["state"] != "refused"]
        same = [r for r in mine if r["control"] == control]
        gap = ctl.rate.get("min_interval_s")
        if gap and any(now - r["issued_at"] < gap for r in same):
            return "rate_limited"
        quota = ctl.rate.get(principal)
        if quota:
            n, window = parse_rate(quota)
            if sum(1 for r in same if r["principal"] == principal and now - r["issued_at"] < window) >= n:
                return "rate_limited"
        for rate, rows in ((ctl.rate.get("cap"), same), (c.rate.get("appliance_cap"), mine)):
            if rate:
                n, window = parse_rate(rate)
                if sum(1 for r in rows if r["attempts"] and now - r["issued_at"] < window) >= n:
                    return "cap_reached"
        return None

    def _next_allowed(self, a, control, principal):
        ctl = ap.contract(a["contract"]).controls.get(control)
        if ctl is None:
            raise FakeHubError("not_found", "no such control")
        same = [r for r in self.commands.values()
                if r["key"] == a["ref"].key and r["control"] == control and r["state"] != "refused"]
        gap = ctl.rate.get("min_interval_s")
        times = [r["issued_at"] + gap for r in same if gap]
        quota = ctl.rate.get(principal)
        if quota:
            n, window = parse_rate(quota)
            recent = sorted(r["issued_at"] for r in same if r["principal"] == principal
                            and self.now() - r["issued_at"] < window)
            if len(recent) >= n:
                times.append(recent[-n] + window)
        later = [t for t in times if t > self.now()]
        return max(later) if later else None

    # -- dispatch, ack, evidence (S4, S15.3, S16) --------------------------------------------------

    def dispatch(self, command_id, *, drop_ack=None):
        """Send the command's next attempt to the connector and take its answer as the ack."""
        cmd = self.begin(command_id)
        if cmd is None:
            return self.status(command_id)
        drop = self.drop_ack if drop_ack is None else drop_ack
        try:
            answer = self.route(self.appliances[cmd.key]["ref"], cmd)
        except AssertionError:
            raise  # a test harness failing the connector must fail the test, not look like a lost ack
        except Exception:
            logging.getLogger(__name__).warning("fake hub: execute %s failed in transport", cmd.attempt_id,
                                                exc_info=True)
            answer = None
        return self.ack(cmd.attempt_id, None if drop else answer)

    def begin(self, command_id, *, force=False):
        """Steps 3–4 of S3 for a new attempt: the :class:`~bdh_sdk.appliances.Command` to send, or None.

        None once any attempt holds the write permit (S4: a new attempt only when no permit was
        granted). ``force`` starts one anyway, to test that its preflight gets ``already_permitted``.
        """
        with self._lock:
            rec = self.commands[command_id]
            if _final(rec):
                return None
            if self.route is None:
                self._finish(rec, "refused", "no_connector")
                return None
            a = self.appliances[rec["key"]]
            if (a["binding_gen"], a["auth_epoch"]) != (rec["binding_gen"], rec["auth_epoch"]):
                self._finish(rec, "refused", "authority_changed")
                return None
            if rec["permit"] is not None and not force:
                return None  # only the permit holder may write; S16 settles the command
            sensor = (rec["observe"] or {}).get("sensor")
            att = {"id": f"att-{uuid.uuid4().hex[:12]}", "claimed_at": self.now(), "state": "sending",
                   "evidence": [], "before": a["values"].get(sensor), "permitted_at": None}
            rec["attempts"].append(att)
            rec["current"] = att["id"]
            return ap.Command(
                command_id=rec["id"], attempt_id=att["id"], key=rec["key"], contract=rec["contract"],
                control=rec["control"], value=rec["value"], principal_class=rec["principal"], via=rec["via"],
                issued_at=rec["issued_at"], send_by=rec["send_by"], binding_gen=rec["binding_gen"],
                auth_epoch=rec["auth_epoch"], correlation_id=rec["correlation_id"],
                request_id=rec["request_id"], confirmation=rec["confirmation"], observe_by=rec["observe_by"],
                authority=rec["authority"])

    def ack(self, attempt_id, answer):
        """The connector's execute answer for ``attempt_id`` (None: the ack was lost); the result."""
        with self._lock:
            rec, att = self._attempt(attempt_id)
            result = (answer or {}).get("result")
            if result == "confirmed" and self._confirmable(rec, att):
                att["state"] = "sent"
                self._finish(rec, "confirmed", None)
            elif result in ("accepted", "confirmed"):  # an unconfirmable confirmed is only an accepted
                att["state"] = "sent"
                if rec["state"] == "accepted":
                    self._move(rec, "dispatched")
            elif result == "refused":
                if att["evidence"]:
                    self.violations.append(f"{attempt_id} refused after reporting evidence")
                    att["state"] = "uncertain"
                else:
                    att["state"] = "not_sent"
                    if rec["permit"] in (None, att["id"]) and answer.get("reason") != "already_permitted" \
                            and _open(rec):
                        reason = answer.get("reason")
                        self._finish(rec, "refused", reason if reason in ap.REASONS else "hub_unreachable")
            else:  # lost, uncertain or junk: the attempt may have written
                att["state"] = "uncertain"
            self._reconcile(rec)
            return self._result(rec)

    def _confirmable(self, rec, att):
        """``confirmed`` counts only for a control with no sensor, from the permit holder whose preflight
        said ``execute_results`` 2, before the command closed (§13 class C)."""
        return (rec["settle_class"] == SETTLE_NO_SENSOR and rec["permit"] == att["id"]
                and att.get("results", 1) >= 2 and _open(rec) and self.now() <= rec["observe_by"])

    def _attempt(self, attempt_id):
        for rec in self.commands.values():
            for att in rec["attempts"]:
                if att["id"] == attempt_id:
                    return rec, att
        return None, None

    def _evidence(self, caller, a, payload):
        rec, att = self._attempt(payload.get("attempt_id"))
        if rec is None or rec["id"] != payload.get("command_id") or rec["key"] != payload.get("key") \
                or a["connector"] != caller or a["binding_gen"] != rec["binding_gen"]:
            self.violations.append(f"evidence for {payload.get('command_id')} not counted")
            return
        if self.evidence_after_ack_only and att["state"] == "sending":
            return  # the old rule (S16.6 test 8's negative control): early evidence is dropped
        att["evidence"].append({"observed_at": _sample_time(payload, self.now()), "values": dict(payload["values"]),
                                "source": "attempt"})
        self._reconcile(rec)

    def _readings(self, a, payload):
        """§13.3, as the hub's ``store_evidence``: any report from the bound connector (naming a command or
        not) is a reading for every open class-A command on this appliance that holds a write permit and
        whose frozen sensor it carries, when it was sampled within ``permitted_at`` .. ``observe_by``
        through the command's binding. Stored on the permit holder; an attempt still sending waits for its
        ack (S16.5). Class B (attempt-bound) and C (no sensor) never settle from a reading."""
        at = _sample_time(payload, self.now())
        if at is None:
            return
        for rec in list(self.commands.values()):
            if rec["key"] != payload.get("key") or not _open(rec) or rec["settle_class"] != SETTLE_VALUE_MATCH \
                    or rec["binding_gen"] != a["binding_gen"]:
                continue
            sensor = (rec["observe"] or {}).get("sensor")
            if not sensor or sensor not in payload["values"]:
                continue
            _, att = self._attempt(rec["permit"])  # (None, None) while no attempt holds the permit
            if att is None or not att["permitted_at"] <= at or not at <= rec["observe_by"]:
                continue
            if self.evidence_after_ack_only and att["state"] == "sending":
                continue  # the old rule (S16.6 test 8's negative control), for readings too
            att["evidence"].append({"observed_at": at, "values": {sensor: payload["values"][sensor]},
                                    "source": "reading"})
            self._reconcile(rec)

    def _matches(self, rec, att, ev):
        obs = rec["observe"]
        # Only a sample taken after the write permit counts: an earlier (cached) value can't be the write's.
        if obs is None or ev["observed_at"] is None or att["permitted_at"] is None \
                or not att["permitted_at"] <= ev["observed_at"] <= rec["observe_by"]:
            return False
        if obs["sensor"] not in ev["values"]:
            return False
        got = ev["values"][obs["sensor"]]
        if obs.get("changes"):
            return got != att["before"]
        if isinstance(rec["value"], bool) or isinstance(got, bool):
            return got == rec["value"]
        if isinstance(got, (int, float)) and isinstance(rec["value"], (int, float)):
            return abs(got - rec["value"]) <= rec["tolerance"]
        return got == rec["value"]

    def _reconcile(self, rec):
        if not _open(rec):
            return
        if self.appliances[rec["key"]]["binding_gen"] != rec["binding_gen"]:
            return  # rebound since: the old binding's evidence settles nothing (as the hub's reconcile)
        for att in rec["attempts"]:
            if att["state"] not in ("sent", "uncertain"):
                continue  # evidence on a sending attempt waits for its ack (S16.5)
            for ev in att["evidence"]:
                if self._matches(rec, att, ev):
                    sensor = rec["observe"]["sensor"]
                    rec["value_observed"] = ev["values"][sensor]
                    self._finish(rec, "observed", None)
                    return

    def sweep(self):
        """Close commands still open at ``observe_by`` plus the grace (S16.5): ``timed_out``, or for a
        dispatched control with no sensor a final ``dispatched`` ("Sent"; §13 class C)."""
        with self._lock:
            for rec in self.commands.values():
                if _open(rec) and rec["attempts"] and self.now() > rec["observe_by"] + CLOSE_GRACE:
                    if rec["settle_class"] == SETTLE_NO_SENSOR and rec["state"] == "dispatched" \
                            and rec["permit"] is not None:
                        rec["ended"] = True
                        rec["at"] = self.now()
                    else:
                        self._finish(rec, "timed_out", None)

    def _move(self, rec, state):
        rec["state"] = state
        rec["at"] = self.now()
        rec["history"].append(state)

    def _finish(self, rec, state, reason):
        if _final(rec):
            return  # a final result is never rewritten
        rec["reason"] = reason
        self._move(rec, state)

    def _result(self, rec, reasons=ap.REASONS_LEVEL):
        out = {"command_id": rec["id"], "state": rec["state"], "reason": rec["reason"], "at": rec["at"],
               "value_observed": rec["value_observed"]}
        if rec["state"] == "confirmed" and reasons < 2:
            out["state"] = "dispatched"  # an older reader doesn't know confirmed: final "Sent"
        if out["state"] == "dispatched" and (rec.get("ended") or rec["state"] == "confirmed"):
            out["final"] = True
        return out

    def _refused(self, reason):
        return {"command_id": None, "state": "refused", "reason": reason, "at": self.now(), "value_observed": None}

    # -- for tests ---------------------------------------------------------------------------------

    def status(self, command_id):
        """The command's :class:`~bdh_sdk.appliances.CommandResult` (closing what ran out first)."""
        self.sweep()
        with self._lock:
            return ap.CommandResult.from_dict(self._result(self.commands[command_id]))

    def wait(self, command_id, timeout=30.0):
        """``ap.client.wait``: polls the fake until the command is final or ``timeout`` passes."""
        end = time.monotonic() + timeout
        while True:
            res = self.status(command_id)
            if res.final or time.monotonic() >= end:
                return res
            time.sleep(0.02)

    def history_of(self, command_id):
        """The states a command went through, in order (S16.6 test 4)."""
        return list(self.commands[command_id]["history"])

    def writes_permitted(self, command_id):
        """How many attempts of the command were granted the write permit (0 or 1)."""
        rec = self.commands[command_id]
        return sum(1 for att in rec["attempts"] if att["permitted_at"] is not None)


@contextlib.contextmanager
def install_fake_appliances(fake=None, **kwargs):
    """Point ``bdh_sdk.appliances`` (connector ops and ``ap.client``) at a :class:`FakeAppliances`."""
    fake = fake or FakeAppliances(**kwargs)
    with fake.installed():
        yield fake


def _no_transport(ref, cmd):
    raise AssertionError("seam vectors drive attempts by hand; nothing is dispatched")


def run_seam_vector(section, case):
    """Run one case of ``seam_vectors.json`` against a fresh :class:`FakeAppliances`; the outcome dict.

    The outcome has the same keys as the case's ``expect``, so a test asserts
    ``run_seam_vector(s, case) == case["expect"]``.
    """
    from .. import appliance_contracts as ac

    if section == "check_command":
        try:
            return {"ok": ac.check_command(ap.contract(case["contract"]), case["control"], case["value"],
                                           case.get("descriptor"))}
        except CommandError as exc:
            return {"reason": exc.reason}
    if section == "descriptor":
        try:
            return {"ok": ac.check_descriptor(ap.contract(case["contract"]), case["descriptor"])}
        except ValueError:
            return {"error": True}
    hub = FakeAppliances("conn", auto_dispatch=False)
    hub.route = _no_transport  # a connector is bound; the vector drives each attempt by hand
    contract = case.get("contract", "lights/1")
    control = case.get("control", "power")
    hub.add("dev", contract, values=case.get("values_before") or {"online": True})
    hub.add("dev2", contract, values=case.get("values_before") or {"online": True})
    if section == "accept":
        out = []
        for step in case["steps"]:
            t = hub.ticket("dev", control, step["command"], request_id=step["request_id"])
            out.append(hub._op_command({"key": "dev", "control": control, "value": step["command"],
                                        "ticket": t, "vid": t.vid, "request_id": step["request_id"]}))
        got = {}
        if "same_command" in case["expect"]:
            got["same_command"] = len({r["command_id"] for r in out}) == 1 and out[0]["command_id"] is not None
        if "tickets_used" in case["expect"]:
            got["tickets_used"] = sum(1 for t in hub.tickets.values() if t["uses"] == 0)
        if "last" in case["expect"]:
            got["last"] = {"state": out[-1]["state"], "reason": out[-1]["reason"]}
        return got
    value = case.get("value", True)
    if ap.contract(contract).controls[control].confirm == "screen":
        res = hub.confirm("dev", control, value)
    else:
        t = hub.ticket("dev", control, value)
        res = hub._op_command({"key": "dev", "control": control, "value": value, "ticket": t, "vid": t.vid})
    cid = res["command_id"]
    attempts, seen = {}, {}
    for step in case["steps"]:
        if "begin" in step:
            cmd = hub.begin(cid, force=step.get("force", False))
            if cmd is not None:
                attempts[step["begin"]] = cmd
        elif "preflight" in step:
            cmd = attempts[step["preflight"]]
            seen[step["preflight"]] = hub.preflight("conn", {"attempt_id": cmd.attempt_id,
                                                             "binding_gen": cmd.binding_gen,
                                                             "auth_epoch": cmd.auth_epoch})
        elif "ack" in step:
            answer = {"accepted": {"result": "accepted"}, "lost": None, "uncertain": {"result": "uncertain"},
                      "refused": {"result": "refused", "reason": step.get("reason")}}[step["answer"]]
            hub.ack(attempts[step["ack"]].attempt_id, answer)
        elif "report" in step:
            cmd = attempts.get(step["report"]) if step["report"] else None
            # ``after``: a plain report (no command named) timed from that attempt's permit (§13.3 readings).
            ref = cmd or attempts.get(step.get("after"))
            _, att = hub._attempt(ref.attempt_id) if ref else (None, None)
            # Sampled ``at`` seconds after the permit (or the claim, for an attempt that never got one).
            base = (att.get("permitted_at") or att["claimed_at"]) if att else hub.now()
            at = base + step.get("at", 0.1)
            # A 0.67 envelope: the vector's time is when the vendor sampled the values (§13.3).
            payload = {"key": step.get("key", "dev"), "values": step["values"], "observed_at": at,
                       "report_sample_time": True, "sampled_at": at}
            if step.get("sample") == "none":  # a 0.67 report that carries no sample time
                del payload["sampled_at"]
            if cmd is not None:
                payload.update(command_id=cmd.command_id, attempt_id=cmd.attempt_id)
            hub.caller = step.get("caller")
            try:
                hub.report("conn", payload)
            except FakeHubError:
                pass
            finally:
                hub.caller = None
        elif "rebind" in step:
            hub.rebind("dev")
        elif "bump_epoch" in step:
            hub.bump_epoch("dev")
        elif "advance" in step:
            hub._offset += step["advance"]
        elif "close" in step:
            rec = hub.commands[cid]
            hub.advance(max(0.0, (rec["observe_by"] or rec["send_by"]) - hub.now()) + CLOSE_GRACE + 1)
        elif "expect_state" in step:
            got = hub.commands[cid]["state"]
            if got != step["expect_state"]:
                return {"step_state": got}
    if section == "preflight":
        cmd = attempts.get(case["attempt"])
        if cmd is None:
            if case["attempt"] in ("nope",):
                hub.caller = case.get("caller")
                return _preflight_outcome(hub.preflight("conn", {"attempt_id": "nope", "binding_gen": 1,
                                                                 "auth_epoch": 0}))
            return {"no_attempt": True}
        hub.caller = case.get("caller")
        try:
            return _preflight_outcome(hub.preflight("conn", {"attempt_id": cmd.attempt_id,
                                                             "binding_gen": cmd.binding_gen,
                                                             "auth_epoch": cmd.auth_epoch}))
        finally:
            hub.caller = None
    rec = hub.commands[cid]
    got = {"state": rec["state"]}
    expect = case["expect"]
    if "reason" in expect:
        got["reason"] = rec["reason"]
    if "value_observed" in expect:
        got["value_observed"] = rec["value_observed"]
    if "violation" in expect:
        got["violation"] = bool(hub.violations)
    if "never_after_final" in expect:
        h = rec["history"]
        first = next((i for i, s in enumerate(h) if s in FINAL), None)
        got["never_after_final"] = first is None or first == len(h) - 1
    return got


def _authority(contract, salt):
    """A fake admitted-authority digest (the hub's is over the effective contract it admitted)."""
    return hashlib.sha256(f"{contract}|{salt}".encode()).hexdigest()


def _correlation(app_id, raw):
    """The correlation id as the hub keeps it (``appliances.control.consumer._correlation``): a UUID as given,
    any other id namespaced to the sending app (``uuid5(NAMESPACE_URL, "bdh:<app>:<raw>")``), none as none.
    An app that matches its own id against the command it gets back sees what it would see on a real hub."""
    if raw is None:
        return None
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"bdh:{app_id}:{raw}"))


def _open(rec):
    return rec["state"] in OPEN and not rec.get("ended")


def _final(rec):
    return rec["state"] in FINAL or bool(rec.get("ended"))


def _sample_time(payload, received):
    """When a report's values were sampled, as the hub counts it: a 0.67 report (``report_sample_time``)
    says so in ``sampled_at`` or not at all (None: never evidence); an older one counts from the receipt
    time, or its own ``observed_at`` when that is earlier (never later than it arrived)."""
    if payload.get("report_sample_time"):
        return payload.get("sampled_at")
    claimed = payload.get("observed_at")
    return received if claimed is None else min(received, claimed)


def _reasons(payload):
    level = payload.get("reasons", 1)
    return level if isinstance(level, int) and not isinstance(level, bool) and level > 0 else 1


def _preflight_outcome(answer):
    return {"ok": True} if answer.get("ok") else {"reason": answer.get("reason")}


class VendorDouble:
    """A vendor API for connector tests: it counts reads and writes and checks each write had a permit.

    Call :meth:`read` for the connector's preflight reads and :meth:`write`
    for the one vendor write. A write outside a passed ``ap.preflight`` is a
    violation (:attr:`violations`; :class:`ExecuteHarness` fails on it).
    ``read_hook`` runs inside each read (a barrier: revoke authority there),
    ``fail_write`` is raised after the write is recorded (the bytes left), and
    ``online`` False makes :meth:`read` raise ``ConnectionError``.
    """

    def __init__(self):
        self.reads = 0
        self.writes = []
        self.violations = []
        self.read_hook = None
        self.fail_write = None
        self.online = True

    def read(self, what="status"):
        self.reads += 1
        if self.read_hook is not None:
            self.read_hook(what)
        if not self.online:
            raise ConnectionError("vendor offline")
        return {"what": what, "online": True}

    def write(self, what, value=None):
        scope = ap._SCOPE.get()
        attempt = scope.command.attempt_id if scope is not None else None
        if scope is None or not scope.passed:
            self.violations.append(f"write {what!r} without a passed ap.preflight (attempt {attempt})")
        self.writes.append({"what": what, "value": value, "attempt": attempt,
                            "command": scope.command.command_id if scope is not None else None})
        if self.fail_write is not None:
            raise self.fail_write
        return True


class ExecuteHarness:
    """Drives the app's real signed ``POST /_bdh/appliances/execute`` (seam S4) for a :class:`FakeAppliances`.

    Each dispatch is signed with the app token (identity v2, body included),
    sent through the runtime's ASGI handler (the same verification, endpoint
    and claim store a hub request meets), and carries the fence the
    container's ``BDH_IMAGE_DIGEST`` / ``BDH_APP_VERSION`` must match. The
    claim store lives in a temporary directory.

    With ``strict`` (the default) a dispatch fails the test when the runtime
    logs an error (an ``Accepted`` without ``ap.preflight``, a second
    preflight, an exception after the permit) or ``vendor`` saw a write
    without a permit.
    """

    def __init__(self, spec, fake, *, vendor=None, token="harness-token", image="sha256:" + "ab" * 32,
                 version="0.0.0", strict=True):
        from ..runtime import commands, headless

        self.spec, self.fake, self.vendor = spec, fake, vendor
        self.token, self.image, self.version, self.strict = token, image, version, strict
        self.fence_override = None  # a dict to send instead of the real fence (tests)
        self.sent = []  # (attempt_id, status, answer)
        self._app = headless.application(spec, token=token)
        self._dir = tempfile.mkdtemp(prefix="bdh-harness-")
        self._prev_store = commands._store
        commands.set_store(commands.ClaimStore(Path(self._dir) / "commands.sqlite"))
        # The container's fence variables, set once (concurrent sends must not race on os.environ).
        self._env = {"BDH_IMAGE_DIGEST": image, "BDH_APP_VERSION": version}
        self._saved_env = {k: os.environ.get(k) for k in self._env}
        os.environ.update(self._env)
        self._prev_backend = ap._backend
        ap.set_backend(fake)
        fake.route = self.send

    def close(self):
        from ..runtime import commands

        commands.set_store(self._prev_store)
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        ap.set_backend(self._prev_backend)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def body(self, ref, cmd):
        return {"seam": 1, "appliance": ref.to_dict(), "command": cmd.to_dict(),
                "fence": self.fence_override or {"image": self.image, "version": self.version,
                                                 "binding": self.fake.appliances[ref.key]["binding_gen"]}}

    def send(self, ref, cmd, *, raw=None, headers=None):
        """One signed execute; the answer dict (raises ``AssertionError`` on a non-200 in strict mode)."""
        from .. import identity

        raw = raw if raw is not None else json.dumps(self.body(ref, cmd)).encode()
        path = "/_bdh/appliances/execute"
        headers = headers if headers is not None else identity.signed_headers(self.token, "POST", path, body=raw)
        errors = []
        handler = _Collect(errors)
        loggers = [logging.getLogger(n) for n in _LOGGERS]
        for lg in loggers:
            lg.addHandler(handler)
        before = len(self.vendor.violations) if self.vendor else 0
        try:
            status, answer = self._call(path, raw, headers)
        finally:
            for lg in loggers:
                lg.removeHandler(handler)
        self.sent.append((cmd.attempt_id, status, answer))
        if self.strict:
            problems = errors + (self.vendor.violations[before:] if self.vendor else [])
            if problems:
                raise AssertionError("execute broke the S4 rules: " + "; ".join(problems))
            if status != 200:
                raise AssertionError(f"execute answered {status}: {answer}")
        return answer if status == 200 else None

    def _call(self, path, raw, headers):
        sent = []
        chunks = [raw]

        async def receive():
            return {"type": "http.request", "body": chunks.pop(0) if chunks else b"", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": path, "raw_path": path.encode(), "query_string": b"",
                 "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
        asyncio.run(self._app(scope, receive, send))
        status = sent[0]["status"]
        body = b"".join(m.get("body", b"") for m in sent[1:])
        try:
            return status, json.loads(body)
        except ValueError:
            return status, body.decode("utf-8", "replace")


class _Collect(logging.Handler):
    def __init__(self, into):
        super().__init__(logging.ERROR)
        self.into = into

    def emit(self, record):
        self.into.append(record.getMessage())
