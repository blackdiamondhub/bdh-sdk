"""Talks to the hub broker when an app runs in its own container.

The hub starts each app container with ``BDH_BROKER_URL``, ``BDH_APP_ID`` and
``BDH_APP_TOKEN``. :func:`install` then points the SDK's settings, state, secrets,
alerts, phone notifications, appliances, events, Home Assistant and speaker modules at the broker, so app code
calls the same functions it always has.

Every call is ``POST {BDH_BROKER_URL}/rpc/<op>`` with a JSON body and the
app's bearer token. The broker answers ``{"ok": true, "result": ...}`` or
``{"ok": false, "error": {"code": ..., "message": ...}}``. Binary data travels
base64-encoded. The broker checks each op against the app's grants.

Alerts and events are fire-and-forget: they go out on one background thread
so the caller never blocks.
"""
import base64
import http.client
import json
import logging
import os
import queue
import socket
import threading
import time
import urllib.parse
from datetime import datetime

__all__ = [
    "APP_ENV",
    "BROKER_ENV",
    "TOKEN_ENV",
    "BrokerError",
    "Client",
    "PermissionDenied",
    "client",
    "configured",
    "flush",
    "install",
    "installed",
    "uninstall",
]

log = logging.getLogger(__name__)

BROKER_ENV = "BDH_BROKER_URL"
TOKEN_ENV = "BDH_APP_TOKEN"
APP_ENV = "BDH_APP_ID"

# Ops that change nothing and are safe to send twice.
_READ_OPS = frozenset({
    "settings.get", "state.get", "state.keys", "hub.brand",
    "ha.get_entity_state", "ha.get_entity_states", "ha.get_history",
    "ha.get_all_states", "ha.get_static", "ha.instances", "ha.registry", "speakers.list", "speakers.devices",
    "secrets.get", "secrets.get_record", "hub.quiet_hours",
    "displays.status", "stays.current", "tools.list", "assistant.status",
    "appliances.mine", "appliances.state", "appliances.history", "appliances.command_status",
    "appliances.next_allowed", "appliances.open_commands", "network_routes.status",
})
# Never in _READ_OPS: appliances.preflight (one answer or fail closed) and appliances.command.
_RETRY_STATUS = frozenset({502, 503, 504})
# The op :func:`announce` sends: a read of the app's own state keys, served by
# every hub to every app with no grant. (Not ``hub.brand``: hubs up to the one
# that fixed it answer that with a 500.)
ANNOUNCE_OP = "state.keys"


class BrokerError(Exception):
    """The broker refused or failed a call.

    ``maybe_sent`` is True when the hub may have acted on it anyway: a 5xx,
    a timeout or reset once connected, or an answer that can't be read (a
    truncated or non-JSON body, a 200 without ``ok``). It is False only when
    nothing reached the hub (the connection was never made) or the hub
    answered a readable no (a 4xx error object).
    """

    def __init__(self, message, code="error", status=None, reason=None, entity_name=None, *, maybe_sent=False):
        super().__init__(message)
        self.code = code
        self.status = status
        # For a refused Home Assistant call: why (bdh_sdk.ha_scope.REASONS)
        # and the friendly name of what it was about.
        self.reason = reason
        self.entity_name = entity_name
        self.maybe_sent = maybe_sent


class PermissionDenied(BrokerError):
    """The app wasn't granted what the call needs. For an ``ha.call_service``
    outside the app's scope, ``reason`` says why (e.g. ``"out_of_scope"``)
    and ``entity_name`` names the thing, so the app can tell its user."""


class Client:
    """A minimal JSON-over-HTTP client for the broker."""

    def __init__(self, url, token, *, timeout=10.0, retries=2, backoff=0.25):
        if not url:
            raise ValueError("broker url is required")
        self.url = url.rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff

    def call(self, op, payload=None, *, timeout=None, deadline=None):
        """Run ``op`` and return its result; raises :class:`BrokerError`.

        ``deadline`` (a ``time.monotonic()`` value) bounds the whole call,
        retries included: each attempt gets ``min(remaining, timeout)``, a
        retry is made only if it still fits, and a reply that hasn't fully
        arrived by the deadline is cut off (the socket is shut down, so a
        broker that drips bytes can't hold the caller). Past the deadline the
        call raises ``BrokerError`` with code ``"timeout"``. Writes are never
        retried. Note a write cut off this way may still be applied by the
        hub after the caller gave up (``maybe_sent`` says so).
        """
        body = json.dumps(payload or {}).encode()
        attempts = 1 + (self.retries if op in _READ_OPS else 0)
        per_try = timeout or self.timeout
        for attempt in range(attempts):
            try:
                if deadline is None:
                    return self._send(op, body, per_try)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BrokerError(f"{op}: deadline passed", "timeout")
                return self._send_by(op, body, min(per_try, remaining), deadline)
            except _Retry as exc:
                if attempt + 1 >= attempts:
                    raise BrokerError(str(exc), "unavailable", exc.status, maybe_sent=exc.maybe_sent) from None
                pause = self.backoff * (2 ** attempt)
                if deadline is not None and time.monotonic() + pause >= deadline:
                    raise BrokerError(str(exc), "unavailable", exc.status, maybe_sent=exc.maybe_sent) from None
                time.sleep(pause)

    def _connection(self, op, timeout):
        parts = urllib.parse.urlsplit(f"{self.url}/rpc/{op}")
        cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        return cls(parts.hostname, parts.port, timeout=timeout), path

    def _headers(self):
        return {"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"}

    def _send(self, op, body, timeout):
        conn, path = self._connection(op, timeout)
        try:
            try:
                conn.connect()
            except OSError as exc:
                # No connection, so not one byte of the call left: the hub can't have seen it.
                raise _Retry(f"broker unreachable: {exc}", None, maybe_sent=False) from None
            try:
                conn.request("POST", path, body=body, headers=self._headers())
                resp = conn.getresponse()
                status, raw = resp.status, resp.read()
            except (OSError, http.client.HTTPException) as exc:
                # Connected: some or all of the call may have reached the hub (a timeout, a reset,
                # a truncated answer). Never "not sent".
                raise _Retry(f"broker connection failed after connecting: {type(exc).__name__}", None) from None
        finally:
            conn.close()
        return _parse(status, raw)

    def _send_by(self, op, body, timeout, deadline):
        """``_send`` with a hard ``deadline`` on the whole exchange."""
        conn, path = self._connection(op, timeout)
        expired = threading.Event()
        # Our own reference: http.client detaches conn.sock from a
        # "Connection: close" response, which would leave cut() nothing to
        # shut while the body drips in.
        held = [None]

        def cut():
            expired.set()
            sock = held[0]
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        timer = threading.Timer(max(0.0, deadline - time.monotonic()), cut)
        timer.daemon = True
        try:
            try:
                conn.connect()
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise BrokerError(f"{op}: deadline passed", "timeout") from None
                raise _Retry(f"broker unreachable: {exc}", None, maybe_sent=False) from None
            held[0] = conn.sock
            timer.start()
            if time.monotonic() >= deadline:
                # The deadline passed while connecting: send nothing.
                raise BrokerError(f"{op}: deadline passed", "timeout")
            try:
                conn.request("POST", path, body=body, headers=self._headers())
                resp = conn.getresponse()
                status, raw = resp.status, resp.read()
            except (http.client.HTTPException, OSError) as exc:
                if expired.is_set() or time.monotonic() >= deadline:
                    raise BrokerError(f"{op}: deadline passed", "timeout", maybe_sent=True) from None
                if isinstance(exc, (socket.timeout, TimeoutError)):
                    raise BrokerError(f"{op}: timed out", "timeout", maybe_sent=True) from None
                raise _Retry(f"broker connection failed after connecting: {type(exc).__name__}", None) from None
        finally:
            timer.cancel()
            conn.close()
        if expired.is_set():
            raise BrokerError(f"{op}: deadline passed", "timeout", maybe_sent=True)
        return _parse(status, raw)


def _parse(status, raw):
    """The result of a broker answer, or the :class:`BrokerError` it means.

    Only a readable no (a 4xx with an error object) is ``maybe_sent=False``:
    anything unreadable may hide a call the hub carried out.
    """
    if status in _RETRY_STATUS:
        raise _Retry(f"broker returned {status}", status)
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if status == 200 and isinstance(data, dict) and data.get("ok") is True:
        return data.get("result")
    error = data.get("error") if isinstance(data, dict) else None
    if not 400 <= status < 600 or not isinstance(error, dict):
        raise BrokerError(f"broker returned {status} with an answer that can't be read", "bad_response",
                          status, maybe_sent=True)
    code = error.get("code") if isinstance(error.get("code"), str) and error.get("code") else "error"
    message = error.get("message") or f"broker returned {status}"
    reason = error.get("reason") if isinstance(error.get("reason"), str) else None
    name = error.get("entity_name") if isinstance(error.get("entity_name"), str) else None
    if status == 403 or code == "forbidden":
        raise PermissionDenied(message, code, status, reason, name, maybe_sent=status >= 500)
    raise BrokerError(message, code, status, reason, name, maybe_sent=status >= 500)


class _Retry(Exception):
    def __init__(self, message, status, maybe_sent=True):
        super().__init__(message)
        self.status = status
        self.maybe_sent = maybe_sent


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def _unb64(text):
    return base64.b64decode(text.encode("ascii"))


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


class _Background:
    """Sends fire-and-forget calls in order on one daemon thread."""

    def __init__(self, client):
        self.client = client
        self.queue = queue.Queue(maxsize=1000)
        self.thread = None
        self.lock = threading.Lock()

    def send(self, op, payload):
        with self.lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name="bdh-rpc", daemon=True)
                self.thread.start()
        try:
            self.queue.put_nowait((op, payload))
        except queue.Full:
            log.warning("broker queue full; dropping %s", op)

    def join(self, timeout=5.0):
        """Wait until everything queued has been sent. Meant for tests."""
        deadline = time.monotonic() + timeout
        while self.queue.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.01)
        return True

    def _run(self):
        while True:
            op, payload = self.queue.get()
            try:
                self.client.call(op, payload)
            except Exception as exc:
                log.warning("broker %s failed: %s", op, exc)
            finally:
                self.queue.task_done()


class _Desired:
    """Keeps the hub holding what the app wants it to (its event subscriptions).

    Only the latest value per key is sent, after ``delay`` so start-up bursts
    go out as one call. A failure is retried with backoff until the hub takes
    the value, unless the hub refused it (forbidden or invalid), which retrying
    can't fix. Runs on its own thread so alerts and events never queue behind
    a retry.
    """

    def __init__(self, client, *, delay=0.5, backoff=1.0, max_backoff=30.0):
        self.client = client
        self.delay = delay
        self.backoff = backoff
        self.max_backoff = max_backoff
        self.pending = {}  # key -> (op, payload, version)
        self.version = 0
        self.busy = False
        self.stopped = False
        self.cond = threading.Condition()
        self.thread = None

    def set(self, key, op, payload):
        with self.cond:
            if self.stopped:
                return
            self.version += 1
            self.pending[key] = (op, payload, self.version)
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name="bdh-rpc-desired", daemon=True)
                self.thread.start()
            self.cond.notify_all()

    def stop(self):
        with self.cond:
            self.stopped = True
            self.pending.clear()
            self.cond.notify_all()

    def join(self, timeout=5.0):
        """Wait until the hub has taken every pending value. Meant for tests."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while self.pending or self.busy:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self.cond.wait(left)
        return True

    def _run(self):
        wait = self.backoff
        while True:
            with self.cond:
                while not self.pending and not self.stopped:
                    self.cond.wait()
                if self.stopped:
                    return
                self.busy = True
            time.sleep(self.delay)
            with self.cond:
                if self.stopped:
                    self.busy = False
                    self.cond.notify_all()
                    return
                batch = list(self.pending.items())
            failed = False
            for key, (op, payload, version) in batch:
                if not self._send(op, payload):
                    failed = True
                    continue
                with self.cond:
                    if key in self.pending and self.pending[key][2] == version:
                        del self.pending[key]
            with self.cond:
                self.busy = False
                self.cond.notify_all()
                if not failed:
                    wait = self.backoff
                    continue
                # Wake early if a newer value comes in; it's retried with the rest.
                self.cond.wait(wait)
            wait = min(wait * 2, self.max_backoff)

    def _send(self, op, payload):
        """True once the hub has taken (or for good refused) ``payload``."""
        try:
            self.client.call(op, payload)
            return True
        except PermissionDenied as exc:
            log.error("broker refused %s: %s", op, exc)
            return True
        except BrokerError as exc:
            if exc.code == "invalid":
                log.error("broker refused %s: %s", op, exc)
                return True
            log.warning("broker %s failed (will retry): %s", op, exc)
        except Exception as exc:
            log.warning("broker %s failed (will retry): %s", op, exc)
        return False


class SettingsLookup:
    """``settings.set_store`` lookup; caches answers for ``ttl`` seconds."""

    def __init__(self, client, ttl=5.0):
        self.client = client
        self.ttl = ttl
        self._cache = {}
        self._lock = threading.Lock()

    def __call__(self, app_id, key):
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get((app_id, key))
        if hit and now - hit[0] < self.ttl:
            found, value = hit[1]
        else:
            try:
                res = self.client.call("settings.get", {"app": app_id, "key": key})
            except PermissionDenied:
                raise
            except BrokerError:
                if hit is None:
                    raise
                log.warning("broker unavailable; using cached setting %s.%s", app_id, key)
                return self._stale(hit, key)
            found, value = bool(res.get("found")), res.get("value")
            with self._lock:
                self._cache[(app_id, key)] = (now, (found, value))
        if not found:
            raise KeyError(key)
        return value

    def fresh(self, app_id, key, deadline=None):
        """The saved value read from the broker now, never from the cache.

        Raises ``settings.SettingsUnavailable`` when the broker can't answer
        (by ``deadline`` if given) and ``KeyError`` when nothing is saved.
        Used under ``settings.strict()``.
        """
        from .settings import SettingsUnavailable

        try:
            res = self.client.call("settings.get", {"app": app_id, "key": key}, deadline=deadline)
        except BrokerError as exc:
            raise SettingsUnavailable(f"setting {app_id}.{key}: {exc}") from None
        if not isinstance(res, dict):
            raise SettingsUnavailable(f"setting {app_id}.{key}: bad reply")
        found, value = bool(res.get("found")), res.get("value")
        with self._lock:
            self._cache[(app_id, key)] = (time.monotonic(), (found, value))
        if not found:
            raise KeyError(key)
        return value

    @staticmethod
    def _stale(hit, key):
        found, value = hit[1]
        if not found:
            raise KeyError(key)
        return value

    def clear(self):
        with self._lock:
            self._cache.clear()


class StateBackend:
    """``storage.set_state_backend`` backend backed by the broker."""

    takes_deadline = True  # AppState.get(..., deadline=) reaches get()

    def __init__(self, client):
        self.client = client

    def get(self, app_id, key, deadline=None):
        kw = {} if deadline is None else {"deadline": deadline}
        res = self.client.call("state.get", {"app": app_id, "key": key}, **kw)
        if not res.get("found"):
            raise KeyError(key)
        return res.get("value")

    def set(self, app_id, key, value):
        self.client.call("state.set", {"app": app_id, "key": key, "value": value})

    def delete(self, app_id, key):
        self.client.call("state.delete", {"app": app_id, "key": key})

    def keys(self, app_id):
        return list(self.client.call("state.keys", {"app": app_id}) or [])


class SecretsBackend:
    """``secrets.set_backend`` backend backed by the broker.

    The broker takes the app from the token, so ``app_id`` is never sent.
    Answers are cached in memory for ``ttl`` seconds; nothing touches disk.
    """

    app_from_token = True

    def __init__(self, client, ttl=30.0):
        self.client = client
        self.ttl = ttl
        self._cache = {}
        self._lock = threading.Lock()

    def get(self, app_id, name):
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(name)
        if hit and now - hit[0] < self.ttl:
            value = hit[1]
        else:
            res = self.client.call("secrets.get", {"name": name}) or {}
            value = res.get("value") if res.get("found") else None
            with self._lock:
                self._cache[name] = (now, value)
        if value is None:
            raise KeyError(name)
        return value

    def set(self, app_id, name, value):
        with self._lock:
            self._cache.pop(name, None)
        self.client.call("secrets.set", {"name": name, "value": value})
        with self._lock:
            self._cache[name] = (time.monotonic(), value)

    def delete(self, app_id, name):
        with self._lock:
            self._cache.pop(name, None)
        try:
            self.client.call("secrets.delete", {"name": name})
        except BrokerError as exc:
            if exc.code == "versioned":
                raise ValueError("a versioned secret can't be deleted") from None
            raise

    def get_record(self, app_id, name):
        """Uncached: the fence needs the hub's current answer."""
        from . import secrets
        try:
            res = self.client.call("secrets.get_record", {"name": name})
        except BrokerError as exc:
            if exc.code in ("unknown_op", "not_found"):
                raise secrets.Unsupported("this hub can't fence secret writes") from None
            raise
        if not isinstance(res, dict) or res.get("fenced") is not True:
            raise secrets.Unsupported("this hub can't fence secret writes")
        found = res.get("found") is True
        return secrets.Record(res.get("value") if found else None, res.get("rev") if found else None,
                              res.get("cred_rev") or "")

    def set_fenced(self, app_id, name, value, rev=None, cred_rev=None):
        from . import secrets
        # Probe with the read-only op first: an older hub would take a fenced
        # set as a plain overwrite, so nothing is written unless it can fence.
        self.get_record(app_id, name)
        payload = {"name": name, "value": value}
        if rev is not None:
            payload["rev"] = rev
        if cred_rev is not None:
            payload["cred_rev"] = cred_rev
        with self._lock:
            self._cache.pop(name, None)
        res = self.client.call("secrets.set", payload)
        # An older hub ignores rev and answers nothing: never treat that as fenced.
        if not isinstance(res, dict) or res.get("result") not in secrets.SET_RESULTS:
            raise secrets.Unsupported("this hub didn't fence the write")
        return secrets.SetResult(res["result"], res.get("rev"))

    def clear(self):
        with self._lock:
            self._cache.clear()


class NotifyBackend:
    """``notify.set_backend`` backend: ``notify.phone`` via the broker, which
    takes the app from the token and checks the ``notify.phone`` grant."""

    app_from_token = True

    def __init__(self, client):
        self.client = client

    def phone(self, app_id, note):
        res = self.client.call("notify.phone", note) or {}
        return bool(res.get("delivered"))


class NetworkRoutesBackend:
    """``network_routes.set_backend`` backend: ``network_routes.status`` / ``set`` via the broker, which
    takes the app from the token and checks the ``unifi.route:<route>`` grant (and, for ``set``, the
    admin's action ticket). ``set`` is never retried: a lost answer is ``unconfirmed``."""

    def __init__(self, client):
        self.client = client

    def _call(self, op, payload, timeout=None):
        from .network_routes import RouteError
        try:
            return self.client.call(op, payload, timeout=timeout) or {}
        except BrokerError as exc:
            if op == "network_routes.set" and exc.maybe_sent:
                return {"route": payload.get("route"), "result": "unconfirmed", "seq": None}
            raise RouteError(exc.code, str(exc)) from None

    def status(self, payload):
        return self._call("network_routes.status", payload)

    def set(self, payload):
        return self._call("network_routes.set", payload, timeout=20.0)


class AppliancesBackend:
    """``appliances.set_backend`` backend: ``appliances.report`` / ``event`` /
    ``signal`` via the broker, which takes the app from the token, checks the
    ``appliances.report`` grant and that the appliance belongs to this install."""

    app_from_token = True

    def __init__(self, client):
        self.client = client

    def _call(self, op, payload):
        res = self.client.call(f"appliances.{op}", payload) or {}
        return bool(res.get("accepted"))

    def report(self, app_id, payload):
        return self._call("report", payload)

    def event(self, app_id, payload):
        return self._call("event", payload)

    def signal(self, app_id, payload):
        return self._call("signal", payload)

    def register(self, app_id, payload):
        return self.client.call("appliances.register", payload) or {}

    def mine(self, app_id, payload):
        return self.client.call("appliances.mine", payload) or {}

    def describe(self, app_id, payload):
        return self._call("describe", payload)

    def preflight(self, app_id, payload, timeout):
        # Never retried (not a read op): a lost answer fails closed in ap.preflight.
        return self.client.call("appliances.preflight", payload, timeout=timeout) or {}

    def consumer(self, op, payload):
        return self.client.call(f"appliances.{op}", payload)


class HABackend:
    """``ha.set_backend`` backend: Home Assistant calls go via the broker,
    which holds the token and checks the app's ``ha.*`` grants."""

    def __init__(self, client):
        self.client = client

    def _call(self, op, payload=None, *, timeout=None, deadline=None):
        from . import ha
        kw = {"timeout": timeout}
        if deadline is not None:
            kw["deadline"] = deadline
        try:
            return self.client.call(f"ha.{op}", payload, **kw)
        except PermissionDenied:
            raise
        except BrokerError as exc:
            if exc.code == "ha_error":
                raise ha.HAError(str(exc)) from None
            raise

    def _with(self, payload, instance):
        if instance is not None:
            payload["instance"] = instance
        return payload

    def instances(self):
        from . import ha
        try:
            return self._call("instances")
        except BrokerError as exc:
            if exc.code != "unknown_op":
                raise
        # A hub from before multi-instance support has just the default.
        return [{"id": ha.DEFAULT_INSTANCE, "name": "Home Assistant", "site": "", "default": True}]

    def get_entity_state(self, entity_id, instance=None, deadline=None):
        return self._call("get_entity_state", self._with({"entity_id": entity_id}, instance),
                          deadline=deadline)

    def get_entity_states(self, entity_ids, instance=None):
        return self._call("get_entity_states",
                          self._with({"entity_ids": list(entity_ids)}, instance)) or {}

    def get_history(self, entity_ids, start, end=None, instance=None):
        res = self._call("get_history", self._with({"entity_ids": list(entity_ids),
                                                    "start": _iso(start), "end": _iso(end)},
                                                   instance)) or {}
        return {eid: [tuple(p) for p in points] for eid, points in res.items()}

    def call_service(self, domain, service, entity_id, extra_data=None, instance=None, path=None,
                     deadline=None):
        payload = {"domain": domain, "service": service, "entity_id": entity_id,
                   "extra_data": extra_data}
        if path is not None:
            payload["path"] = path
        ok, err = self._call("call_service", self._with(payload, instance), deadline=deadline)
        return ok, err

    def allowed_targets(self, domain, service, instance=None):
        try:
            # None (a legacy grant: the hub can't list what it reaches) stays
            # None, so the app falls back to its own list until the admin saves.
            return self._call("targets", self._with({"domain": domain, "service": service},
                                                    instance))
        except BrokerError as exc:
            if exc.code != "unknown_op":
                raise
        return None  # a hub from before scoped grants: no list

    def upload_media(self, folder, filename, data, content_type, instance=None):
        return self._call("upload_media", self._with({"folder": folder, "filename": filename,
                                                      "data": _b64(data),
                                                      "content_type": content_type}, instance),
                          timeout=60)

    def get_tts(self, engine_id, message, options=None, instance=None):
        res = self._call("get_tts", self._with({"engine_id": engine_id, "message": message,
                                                "options": options}, instance), timeout=60)
        return _unb64(res["audio"]), res["content_type"]

    def get_all_states(self, instance=None, deadline=None):
        return self._call("get_all_states", self._with({}, instance) or None,
                          deadline=deadline) or []

    def get_static(self, path, instance=None):
        return _unb64(self._call("get_static", self._with({"path": path}, instance)))

    def ws_commands(self, *messages, instance=None):
        from . import ha
        # Raw WebSocket commands aren't available to apps: they reach every
        # part of Home Assistant. Use registry() and the scoped calls.
        raise ha.HAError("ws_commands is not available to apps")

    def get_registry(self, platform=None, instance=None):
        payload = {} if platform is None else {"platform": platform}
        return self._call("registry", self._with(payload, instance), timeout=30)


class SpeakersBackend:
    """``speakers.set_backend`` backend; the broker checks the ``speakers``
    grant and does the HA work itself."""

    def __init__(self, client):
        self.client = client

    def _call(self, op, payload=None, *, timeout=None):
        from . import speakers
        try:
            return self.client.call(f"speakers.{op}", payload, timeout=timeout)
        except PermissionDenied:
            raise
        except BrokerError as exc:
            if exc.code == "announce_error":
                raise speakers.AnnounceError(str(exc)) from None
            if exc.code == "invalid":
                raise ValueError(str(exc)) from None
            raise

    def list_speakers(self):
        return [tuple(pair) for pair in self._call("list") or []]

    def devices(self):
        from . import speakers
        try:
            return self._call("devices") or []
        except BrokerError as exc:
            if exc.code not in ("unknown_op", "not_found"):
                raise
        # A hub from before SDK 0.50 only has the (id, label) list.
        return [speakers._from_pair(i, label) for i, label in self.list_speakers()]

    def announce(self, message, speakers, volume=None, chime=None, tts_engine=None, voice=None, detail=False,
                 respect_quiet_hours=False):
        from . import speakers as sdk_speakers
        payload = {"message": message, "speakers": list(speakers), "volume": volume,
                   "chime": chime, "voice": voice}
        if tts_engine is not None:
            payload["tts_engine"] = tts_engine
        if detail:
            payload["detail"] = True
        if respect_quiet_hours:
            payload["respect_quiet_hours"] = True
        try:
            result = self._call("announce", payload, timeout=120)
        except BrokerError as exc:
            if exc.code == "unavailable" and not exc.maybe_sent:
                raise sdk_speakers.NotSent(str(exc), exc.code, exc.status, maybe_sent=False) from None
            raise
        if detail:
            return result if isinstance(result, (dict, list)) else {}
        if respect_quiet_hours and result == sdk_speakers.QUIET:
            return result
        return result or []

    def play(self, audio, speakers, volume=None, night=False, detail=False):
        payload = {"audio": _b64(audio), "speakers": list(speakers), "volume": volume,
                   "night": bool(night), "detail": bool(detail)}
        try:
            result = self._call("play", payload, timeout=120)
        except BrokerError as exc:
            if exc.code in ("unknown_op", "not_found"):
                from . import speakers as sdk_speakers
                raise sdk_speakers.AnnounceError("this hub can't play clips (needs bdh-sdk 0.50)") from None
            raise
        if detail:
            return result if isinstance(result, dict) else {}
        return result or []

    def tts_audio(self, message, tts_engine=None, voice=None):
        payload = {"message": message, "voice": voice}
        if tts_engine is not None:
            payload["tts_engine"] = tts_engine
        res = self._call("tts", payload, timeout=60)
        return _unb64(res["audio"]), res["content_type"]


_client = None
_background = None
_desired = None
_unsubscribe = None
_lock = threading.Lock()


def configured():
    """True when the environment says this app runs behind a broker."""
    return bool(os.environ.get(BROKER_ENV))


def installed():
    return _client is not None


def client():
    """The installed :class:`Client`; raises if :func:`install` hasn't run."""
    if _client is None:
        raise BrokerError("bdh_sdk.rpc is not installed", "not_installed")
    return _client


def install(rpc_client=None):
    """Point the SDK at the broker. Uses the environment unless a client is given."""
    global _client, _background, _desired, _unsubscribe
    from . import (
        alerts,
        appliances,
        events,
        ha,
        network_routes,
        notify,
        secrets,
        settings,
        speakers,
        storage,
    )

    if rpc_client is None:
        rpc_client = Client(os.environ[BROKER_ENV], os.environ.get(TOKEN_ENV, ""))
    uninstall()
    with _lock:
        _client = rpc_client
        _background = _Background(rpc_client)
        _desired = _Desired(rpc_client)
        bg, desired = _background, _desired

    settings.set_store(SettingsLookup(rpc_client))
    storage.set_state_backend(StateBackend(rpc_client))
    secrets.set_backend(SecretsBackend(rpc_client))
    notify.set_backend(NotifyBackend(rpc_client))
    network_routes.set_backend(NetworkRoutesBackend(rpc_client))
    appliances.set_backend(AppliancesBackend(rpc_client))
    alerts.set_sender(lambda alert: bg.send("alerts.push", alert.as_dict()),
                      lambda app, key: bg.send("alerts.dismiss", {"app": app, "key": key}))
    ha.set_backend(HABackend(rpc_client))
    speakers.set_backend(SpeakersBackend(rpc_client))
    events.set_forwarder(lambda ev: bg.send("events.publish", {
        "topic": ev.topic, "data": ev.data, "time": ev.time}))
    _unsubscribe = events.add_listener(
        lambda patterns: desired.set("events", "events.subscribe", {"patterns": patterns}))
    return rpc_client


def announce():
    """Tell the hub this container is up: one cheap read of the app's own
    state keys (:data:`ANNOUNCE_OP` for ``BDH_APP_ID``, which every hub serves
    to every app for its own data, with no grant) on the background thread.
    The hub sees this container's own token on it, which is what lets an
    update's new Home Assistant access start without waiting for the app's
    first real call. Never raises; does nothing when the broker isn't
    installed."""
    with _lock:
        bg = _background
    if bg is not None:
        bg.send(ANNOUNCE_OP, {"app": os.environ.get(APP_ENV, "")})


def uninstall():
    """Undo :func:`install`; the SDK goes back to its in-process defaults."""
    global _client, _background, _desired, _unsubscribe
    from . import (
        alerts,
        appliances,
        events,
        ha,
        network_routes,
        notify,
        secrets,
        settings,
        speakers,
        storage,
    )

    with _lock:
        was = _client is not None
        unsub, _unsubscribe = _unsubscribe, None
        _client = None
        _background = None
        desired, _desired = _desired, None
    if unsub:
        unsub()
    if desired:
        desired.stop()
    if not was:
        return
    settings.set_store(None)
    storage.set_state_backend(None)
    secrets.set_backend(None)
    notify.set_backend(None)
    network_routes.set_backend(None)
    appliances.set_backend(None)
    alerts.set_sender(None)
    ha.set_backend(None)
    speakers.set_backend(None)
    events.set_forwarder(None)


def flush(timeout=5.0):
    """Wait until queued alerts, events and subscriptions have been sent. Meant for tests."""
    bg, desired = _background, _desired
    deadline = time.monotonic() + timeout
    ok = bg is None or bg.join(timeout)
    return ok and (desired is None or desired.join(max(0.0, deadline - time.monotonic())))
