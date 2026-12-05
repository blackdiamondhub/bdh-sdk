"""The runtime's request cap (bdh_sdk.runtime.limits).

Each HTTP request runs in its own thread, and threads count against the
container's pids limit (128). The stress tests serve a real app with
``runtime.main()`` in a subprocess whose ``Thread.start`` fails past a thread
budget, as a full pids cgroup does, then send far more slow requests than the
cap and close real sockets while queued, at admission and while their
request runs. No
request may fail with a 500 or a thread-start error, extra ones get 503 +
Retry-After, departed clients give up their places, no slot leaks and the
health probe keeps answering.
"""
import asyncio
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HAS_RUNTIME = all(find_spec(m) for m in ("django", "uvicorn", "whitenoise"))


def _limits():
    from bdh_sdk.runtime import limits
    return limits


class _App:
    """An ASGI app whose requests block until released; records the body it reads."""

    def __init__(self):
        self.started = 0
        self.gate = asyncio.Event()
        self.fail = False
        self.bodies = []

    async def __call__(self, scope, receive, send):
        self.started += 1
        if scope.get("client_obj") is not None:
            scope["client_obj"].reached = True
        if scope["type"] == "http":
            body, more = b"", True
            while more:
                m = await receive()
                body += m.get("body", b"")
                more = m.get("more_body", False)
            self.bodies.append(body)
        await self.gate.wait()
        if self.fail:
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


class _Held:
    """Body bytes pulled from clients whose request hasn't reached the app yet:
    what the limiter is holding, measured from outside it."""

    def __init__(self):
        self.clients = []
        self.peak = 0

    def sample(self):
        now = sum(c.pulled for c in self.clients if not c.reached)
        self.peak = max(self.peak, now)


class _Client:
    """One request's receive/send, like uvicorn: the body, then nothing until
    the client disconnects. ``body`` chunks are announced with Content-Length
    (or ``Transfer-Encoding: chunked``)."""

    def __init__(self, path="/demo/", type="http", method="GET", body=(b"",), chunked=False,
                 held=None, fail=None):
        size = sum(map(len, body))
        headers = [(b"transfer-encoding", b"chunked")] if chunked else (
            [(b"content-length", str(size).encode())] if size else [])
        self.scope = {"type": type, "path": path, "method": method, "headers": headers,
                      "client_obj": self}
        self.messages = [{"type": "http.request", "body": b, "more_body": i < len(body) - 1}
                         for i, b in enumerate(body)]
        self.left = asyncio.Event()
        self.sent = []
        self.pulled = 0
        self.reached = False
        self.held = held
        self.fail = fail  # an exception receive() raises once the body is read
        if held is not None:
            held.clients.append(self)

    def disconnect(self):
        self.left.set()

    async def receive(self):
        if self.messages:
            m = self.messages.pop(0)
            self.pulled += len(m["body"])
            if self.held is not None:
                self.held.sample()
            return m
        await self.left.wait()
        if self.fail is not None:
            raise self.fail
        return {"type": "http.disconnect"}

    async def send(self, msg):
        self.sent.append(msg)

    async def run(self, app):
        try:
            await app(self.scope, self.receive, self.send)
        except (RuntimeError, OSError):
            self.sent.append({"type": "error"})
        return self.sent


async def _call(app, *args, **kwargs):
    return await _Client(*args, **kwargs).run(app)


def _status(sent):
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], dict(start["headers"])


async def _settle():
    for _ in range(10):
        await asyncio.sleep(0)


@unittest.skipUnless(HAS_RUNTIME, "runtime extra not installed")
class ConcurrencyLimitTests(unittest.TestCase):
    def test_runs_at_most_limit_queues_then_refuses_with_retry_after(self):
        async def main():
            limits, inner = _limits(), _App()
            app = limits.ConcurrencyLimit(inner, limit=2, queue=1, wait=5)
            tasks = [asyncio.ensure_future(_call(app)) for _ in range(3)]
            await _settle()
            self.assertEqual((inner.started, app.running, app.waiting), (2, 2, 1))
            refused = await _call(app)  # running and queue both full: refused at once
            status, headers = _status(refused)
            self.assertEqual(status, 503)
            self.assertEqual(headers[b"retry-after"], b"2")
            inner.gate.set()
            done = await asyncio.gather(*tasks)
            self.assertEqual([_status(s)[0] for s in done], [200, 200, 200])
            self.assertEqual((app.running, app.waiting, app.refused), (0, 0, 1))
        asyncio.run(main())

    def test_a_request_that_waits_too_long_gets_503(self):
        async def main():
            limits, inner = _limits(), _App()
            app = limits.ConcurrencyLimit(inner, limit=1, queue=5, wait=0.05)
            first = asyncio.ensure_future(_call(app))
            await _settle()
            t = time.monotonic()
            self.assertEqual(_status(await _call(app))[0], 503)
            self.assertLess(time.monotonic() - t, 1)
            self.assertEqual(app.waiting, 0)
            inner.gate.set()
            self.assertEqual(_status(await first)[0], 200)
            self.assertEqual(app.free, 1)
        asyncio.run(main())

    def test_a_failing_request_frees_its_slot(self):
        async def main():
            limits, inner = _limits(), _App()
            app = limits.ConcurrencyLimit(inner, limit=1, queue=1, wait=1)
            inner.fail = True
            inner.gate.set()
            self.assertEqual(await _call(app), [{"type": "error"}])
            inner.fail = False
            self.assertEqual(_status(await _call(app))[0], 200)
            self.assertEqual(app.running, 0)
        asyncio.run(main())

    def test_a_cancelled_waiter_frees_its_place(self):
        async def main():
            limits, inner = _limits(), _App()
            app = limits.ConcurrencyLimit(inner, limit=1, queue=1, wait=5)
            first = asyncio.ensure_future(_call(app))
            await _settle()
            waiter = asyncio.ensure_future(_call(app))
            await _settle()
            waiter.cancel()  # e.g. the server shutting down
            await asyncio.gather(waiter, return_exceptions=True)
            self.assertEqual(app.waiting, 0)
            inner.gate.set()
            await first
            self.assertEqual(_status(await _call(app))[0], 200)
            self.assertEqual(app.free, 1)
        asyncio.run(main())

    def test_a_client_that_leaves_the_queue_frees_its_place(self):
        async def main():
            limits, inner = _limits(), _App()
            app = limits.ConcurrencyLimit(inner, limit=1, queue=2, wait=5)
            first = asyncio.ensure_future(_call(app))
            await _settle()
            queued = [_Client() for _ in range(2)]
            tasks = [asyncio.ensure_future(c.run(app)) for c in queued]
            await _settle()
            self.assertEqual(app.waiting, 2)
            for c in queued:
                c.disconnect()
            await asyncio.gather(*tasks)
            self.assertEqual((app.waiting, app.gone), (0, 2))
            self.assertEqual([c.sent for c in queued], [[], []])  # nobody left to answer
            fresh = asyncio.ensure_future(_call(app))  # a place again, not a 503
            await _settle()
            self.assertEqual(app.waiting, 1)
            inner.gate.set()
            self.assertEqual(_status(await first)[0], 200)
            self.assertEqual(_status(await fresh)[0], 200)
            self.assertEqual(inner.started, 2)  # the departed requests never ran
            self.assertEqual(app.free, 1)
        asyncio.run(main())

    def test_a_client_that_leaves_as_a_slot_frees_does_not_run_or_leak(self):
        async def main():
            limits = _limits()
            for leave_first in (False, True):
                with self.subTest(leave_first=leave_first):
                    inner = _App()
                    app = limits.ConcurrencyLimit(inner, limit=1, queue=1, wait=5)
                    first_task = asyncio.ensure_future(_call(app))
                    await _settle()
                    waiter = _Client()
                    waiter_task = asyncio.ensure_future(waiter.run(app))
                    await _settle()
                    self.assertEqual(app.waiting, 1)
                    # The slot comes free and the client leaves in one loop pass.
                    if leave_first:
                        waiter.disconnect()
                        inner.gate.set()
                    else:
                        inner.gate.set()
                        waiter.disconnect()
                    await asyncio.gather(first_task, waiter_task)
                    self.assertEqual(inner.started, 1)
                    self.assertEqual(waiter.sent, [])
                    self.assertEqual((app.free, app.gone), (1, 1))
        asyncio.run(main())

    def test_the_body_read_while_waiting_reaches_the_app(self):
        async def main():
            limits, inner = _limits(), _App()
            app = limits.ConcurrencyLimit(inner, limit=1, queue=1, wait=5)
            first = asyncio.ensure_future(_call(app))
            await _settle()
            queued = asyncio.ensure_future(_call(app, method="POST", body=(b"ab", b"cd", b"ef")))
            await _settle()
            inner.gate.set()
            await first
            self.assertEqual(_status(await queued)[0], 200)
            self.assertEqual(inner.bodies, [b"", b"abcdef"])
        asyncio.run(main())

    def test_only_get_and_head_on_the_health_path_skip_the_queue(self):
        async def main():
            limits, inner = _limits(), _App()
            app = limits.ConcurrencyLimit(inner, limit=1, queue=0, wait=5)
            first = asyncio.ensure_future(_call(app))
            await _settle()
            self.assertEqual(_status(await _call(app))[0], 503)
            for path, method in (("/_bdh/healthz", "GET"), ("/_bdh/health/", "GET"),
                                 ("/_bdh/health/x", "GET"), ("/_bdh/health", "POST")):
                with self.subTest(path=path, method=method):
                    call = asyncio.ensure_future(_call(app, path, method=method))
                    done, _ = await asyncio.wait({call}, timeout=1)
                    if not done:
                        call.cancel()
                        self.fail("skipped the queue and reached the app while full")
                    self.assertEqual(_status(call.result())[0], 503)
            passed = [asyncio.ensure_future(_call(app, "/_bdh/health")),
                      asyncio.ensure_future(_call(app, "/_bdh/health", method="HEAD")),
                      asyncio.ensure_future(_call(app, "/demo/ws", type="websocket")),
                      asyncio.ensure_future(_call(app, type="lifespan"))]
            await _settle()
            self.assertEqual(inner.started, 5)  # all four reached the app while full
            inner.gate.set()
            await asyncio.gather(first, *passed)
        asyncio.run(main())

    def test_a_same_turn_burst_respects_the_limit_and_the_queue(self):
        """Every arrival is placed (run, queue or 503) before its first await,
        so callers started in one loop pass can't all see a free place."""
        async def main():
            limits = _limits()
            for limit, queue, n in ((1, 2, 20), (3, 6, 30), (16, 32, 160)):
                with self.subTest(limit=limit, queue=queue, n=n):
                    inner = _App()
                    app = limits.ConcurrencyLimit(inner, limit=limit, queue=queue, wait=5)
                    calls = [_Client() for _ in range(n)]
                    tasks = [asyncio.ensure_future(c.run(app)) for c in calls]  # one loop pass
                    await _settle()
                    self.assertEqual((app.running, app.waiting, app.refused, inner.started),
                                     (limit, queue, n - limit - queue, limit))
                    inner.gate.set()
                    statuses = [_status(sent)[0] for sent in await asyncio.gather(*tasks)]
                    self.assertEqual(statuses.count(200), limit + queue)
                    self.assertEqual(statuses.count(503), n - limit - queue)
                    self.assertEqual((app.running, app.waiting, app.free), (0, 0, limit))
        asyncio.run(main())

    def test_queued_bodies_stay_within_the_budget_and_reach_the_app_intact(self):
        """Large bodies queue behind a busy slot: the bytes held while queued
        never pass the shared budget or the per-request cap, the ones that
        don't fit are left unread, and every body reaches the app whole."""
        async def main():
            limits = _limits()
            inner, held = _App(), _Held()
            app = limits.ConcurrencyLimit(inner, limit=1, queue=12, wait=5)
            first = asyncio.ensure_future(_Client(held=held).run(app))
            await _settle()
            chunk = 64 * 1024
            bodies = [bytes([i]) * (900 * 1024) for i in range(8)]           # 8 x 900 KiB: 4 fit
            bodies.append(bytes([8]) * (limits.BODY_PER_REQUEST + 1))       # over the per-request cap
            bodies.append(bytes([9]) * (200 * 1024))                         # fits what is left
            clients = [_Client(method="POST", held=held,
                               body=[b[k:k + chunk] for k in range(0, len(b), chunk)])
                       for b in bodies]
            clients.append(_Client(method="POST", held=held, chunked=True,
                                   body=[b"x" * chunk] * 20))                 # length unknown
            tasks = [asyncio.ensure_future(c.run(app)) for c in clients]
            for _ in range(20):
                await _settle()
            self.assertGreater(held.peak, 0)  # queued bodies were read
            self.assertLessEqual(held.peak, limits.BODY_BUDGET)
            self.assertEqual(clients[8].pulled, 0)   # over the per-request cap: left unread
            self.assertEqual(clients[-1].pulled, 0)  # unknown length: left unread
            self.assertTrue(all(c.pulled <= limits.BODY_PER_REQUEST for c in clients))
            inner.gate.set()
            await first
            for c, t in zip(clients, tasks):
                self.assertEqual(_status(await t)[0], 200)
            expected = [b""] + bodies + [b"x" * chunk * 20]
            self.assertEqual(len(inner.bodies), len(expected))
            self.assertEqual(sorted(inner.bodies), sorted(expected))  # all of them, whole
            self.assertLessEqual(held.peak, limits.BODY_BUDGET)
            self.assertEqual((app.body_held, app.body_reserved), (0, 0))
            self.assertLessEqual(app.body_peak, limits.BODY_BUDGET)
        asyncio.run(main())

    def test_a_receive_error_while_queued_does_not_lose_the_slot(self):
        async def main():
            limits = _limits()
            for race in (False, True):
                with self.subTest(race=race):
                    inner = _App()
                    app = limits.ConcurrencyLimit(inner, limit=1, queue=2, wait=5)
                    first = asyncio.ensure_future(_call(app))
                    await _settle()
                    broken = _Client(fail=OSError("connection reset"))
                    broken_task = asyncio.ensure_future(broken.run(app))
                    await _settle()
                    self.assertEqual(app.waiting, 1)
                    if race:
                        inner.gate.set()  # the slot frees in the same pass as the error
                    broken.disconnect()   # its next receive() raises
                    self.assertEqual(await broken_task, [{"type": "error"}])
                    self.assertEqual(app.waiting, 0)
                    inner.gate.set()
                    self.assertEqual(_status(await first)[0], 200)
                    # The slot came back: the next request runs at once.
                    inner.gate.clear()
                    nxt = asyncio.ensure_future(_call(app))
                    await _settle()
                    self.assertEqual(app.running, 1)
                    inner.gate.set()
                    self.assertEqual(_status(await nxt)[0], 200)
                    self.assertEqual((app.free, app.held, app.running, app.waiting), (1, 0, 0, 0))
        asyncio.run(main())

    def test_limit_from_env(self):
        limits = _limits()
        self.assertEqual(limits.limit_from_env({}), 16)
        self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "12"}), 12)
        self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "32"}), 32)
        with self.assertLogs(limits.log, "WARNING"):
            self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "lots"}), 16)
        with self.assertLogs(limits.log, "WARNING"):
            self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "33"}), 32)
        with self.assertLogs(limits.log, "WARNING"):
            self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "0"}), 1)

    def test_the_cap_leaves_room_under_the_pids_limit(self):
        """Pid budget (128): request threads + asyncio's default executor (at
        most 32) + ~8 for the interpreter and runtime workers. The default
        leaves over half the budget for an app's own pools; the maximum
        still leaves a quarter. Queued requests wait less than the hub
        proxy's 30 s upstream timeout."""
        limits = _limits()
        self.assertEqual(limits.PIDS_LIMIT, 128)
        runtime = 32 + 8
        self.assertGreaterEqual(limits.PIDS_LIMIT - runtime - limits.DEFAULT_LIMIT, limits.PIDS_LIMIT // 2)
        self.assertGreaterEqual(limits.PIDS_LIMIT - runtime - limits.MAX_LIMIT, limits.PIDS_LIMIT // 4)
        self.assertLessEqual(limits.WAIT_SECONDS, 5)


DEMO_URLS = '''
import time
from django.http import JsonResponse
from django.urls import path


def slow(request, ms):
    time.sleep(ms / 1000)
    return JsonResponse({"ok": True})


urlpatterns = [path("slow/<int:ms>", slow)]
'''
SERVER = '''
import json, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from bdh_sdk import plugins, runtime

# A full pids cgroup: past the budget, a new thread can't start.
BUDGET, STATS_PORT = int(sys.argv[1]), int(sys.argv[2])
PEAK = [threading.active_count()]
_start = threading.Thread.start


def start(self, *args, **kwargs):
    if threading.active_count() >= BUDGET:
        print("THREADFAIL", flush=True)
        raise RuntimeError("can't start new thread")
    _start(self, *args, **kwargs)
    PEAK[0] = max(PEAK[0], threading.active_count())


class Stats(BaseHTTPRequestHandler):
    # The limiter's counters, out of band (a request to the app would need a slot).
    def do_GET(self):
        lim = sys.modules["bdh_sdk.runtime.asgi"].http
        body = json.dumps({"peak": PEAK[0], "threads": threading.active_count(), "limit": lim.limit,
                           "running": lim.running, "waiting": lim.waiting, "free": lim.free,
                           "gone": lim.gone, "refused": lim.refused, "body_held": lim.body_held}).encode()
        PEAK[0] = threading.active_count()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


threading.Thread.start = start
stats = HTTPServer(("127.0.0.1", STATS_PORT), Stats)
threading.Thread(target=stats.serve_forever, daemon=True).start()
spec = plugins.PluginSpec(id="demo", app="demoapp", urls="demoapp.urls")
runtime.app_spec = lambda: spec
runtime.main()
'''


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _headers(path, sign=True):
    from bdh_sdk import identity

    headers = identity.signed_headers("tok", "GET", path) if sign else {}
    headers["Connection"] = "close"
    return headers


def _get(port, path, timeout=30, sign=True):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    t = time.monotonic()
    try:
        c.request("GET", path, headers=_headers(path, sign))
        r = c.getresponse()
        return r.status, r.getheader("Retry-After"), r.read(), time.monotonic() - t
    except OSError as exc:
        return None, None, repr(exc).encode(), time.monotonic() - t
    finally:
        c.close()


def _send_raw(port, path):
    """A request on a raw socket the test closes itself (a client walking away)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    head = "".join(f"{k}: {v}\r\n" for k, v in _headers(path).items())
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}\r\n".encode())
    return s


@unittest.skipUnless(HAS_RUNTIME, "runtime extra not installed")
class RuntimeStressTests(unittest.TestCase):
    BUDGET = 100   # Python threads the fake cgroup allows (the real limit is 128 pids)
    REQUESTS = 160

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = cls.tmp.name
        pkg = Path(tmp, "demoapp")
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "urls.py").write_text(DEMO_URLS)
        cls.port, cls.stats_port = _free_port(), _free_port()
        while cls.stats_port == cls.port:
            cls.stats_port = _free_port()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
        env.update(BDH_APP_ID="demo", BDH_APP_TOKEN="tok", BDH_DATA_DIR=tmp, BDH_PORT=str(cls.port),
                   BDH_HOST="127.0.0.1", PYTHONUNBUFFERED="1",
                   PYTHONPATH=os.pathsep.join([tmp, str(ROOT)]))
        cls.out = tempfile.TemporaryFile()
        cls.proc = subprocess.Popen([sys.executable, "-c", textwrap.dedent(SERVER), str(cls.BUDGET),
                                     str(cls.stats_port)],
                                    env=env, stdout=cls.out, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 60
        while _get(cls.port, "/_bdh/health", timeout=2, sign=False)[0] != 200:
            if cls.proc.poll() is not None or time.monotonic() > deadline:
                cls.tearDownClass()
                raise RuntimeError("the runtime never answered")
            time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        cls.out.seek(0)
        log = cls.out.read().decode(errors="replace")
        cls.out.close()
        cls.tmp.cleanup()
        for bad in ("THREADFAIL", "can't start new thread", "Traceback", "without starting response",
                    "Exception in ASGI"):
            assert bad not in log, f"{bad} in the runtime log:\n{log[-3000:]}"

    def stats(self):
        status, _, body, _ = _get(self.stats_port, "/", sign=False)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def assert_idle(self, s):
        """Nothing running or waiting and every slot free: nothing leaked or stuck."""
        self.assertEqual((s["running"], s["waiting"], s["free"]), (0, 0, s["limit"]), s)
        self.assertLess(s["peak"], self.BUDGET, s)
        self.assertLessEqual(s["peak"], s["limit"] + 16, s)

    def wait_idle(self, timeout=10):
        deadline = time.monotonic() + timeout
        while True:
            s = self.stats()
            if (s["running"], s["waiting"]) == (0, 0) or time.monotonic() > deadline:
                return s
            time.sleep(0.1)

    def fill(self, ms, n=None):
        """``n`` (default: the cap) slow requests in flight; returns their futures."""
        n = n or self.stats()["limit"]
        pool = ThreadPoolExecutor(n)
        futures = [pool.submit(_get, self.port, f"/demo/slow/{ms}") for _ in range(n)]
        pool.shutdown(wait=False)
        deadline = time.monotonic() + 5
        while self.stats()["running"] < n and time.monotonic() < deadline:
            time.sleep(0.05)
        return futures

    def test_a_burst_over_the_cap_never_500s_and_health_keeps_answering(self):
        health = []

        def probe():
            time.sleep(0.5)  # once the burst is in flight
            for _ in range(3):
                health.append(_get(self.port, "/_bdh/health", timeout=5, sign=False))
                time.sleep(0.3)

        prober = threading.Thread(target=probe)
        prober.start()
        with ThreadPoolExecutor(self.REQUESTS) as pool:
            results = list(pool.map(lambda _: _get(self.port, "/demo/slow/1000"), range(self.REQUESTS)))
        prober.join()

        bad = [r for r in results if r[0] not in (200, 503)]
        self.assertEqual(bad, [])
        ok = sum(r[0] == 200 for r in results)
        busy = [r for r in results if r[0] == 503]
        self.assertGreaterEqual(ok, 16)
        self.assertGreater(len(busy), 0)  # the burst really went over the cap
        self.assertTrue(all(r[1] == "2" for r in busy))
        self.assertEqual([h[0] for h in health], [200, 200, 200])
        self.assertTrue(all(h[3] < 2 for h in health), [round(h[3], 2) for h in health])
        self.assertEqual(_get(self.port, "/demo/slow/10")[0], 200)
        self.assert_idle(self.wait_idle())

    def test_clients_that_leave_the_queue_free_their_places(self):
        """Fill the slots and the queue, close every queued socket: a fresh
        request must queue and be served, not refused. All of this happens
        while the slots are still busy, so places can only come back through
        the disconnects."""
        active = self.fill(3000)
        t0 = time.monotonic()
        before = self.stats()
        limit = before["limit"]
        queued = [_send_raw(self.port, "/demo/slow/10") for _ in range(2 * limit)]
        deadline = time.monotonic() + 1
        while self.stats()["waiting"] < 2 * limit and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.stats()["waiting"], 2 * limit)  # the queue is full
        for s in queued:
            s.close()
        deadline = time.monotonic() + 1
        while self.stats()["waiting"] > 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        after = self.stats()
        self.assertLess(time.monotonic() - t0, 2.5)  # the slots are still busy
        self.assertEqual((after["running"], after["waiting"]), (limit, 0), after)
        self.assertEqual(after["gone"] - before["gone"], 2 * limit, after)
        fresh = _get(self.port, "/demo/slow/10")  # queues behind the busy slots
        self.assertEqual(fresh[0], 200, fresh[2])
        self.assertEqual([f.result()[0] for f in active], [200] * limit)
        self.assert_idle(self.wait_idle())

    def test_clients_leaving_as_slots_free_neither_run_nor_leak(self):
        """Queued clients close in a spread around the moment the running
        requests finish, so some leave while being admitted."""
        active = self.fill(1000)
        before = self.stats()
        limit = before["limit"]
        queued = [_send_raw(self.port, "/demo/slow/300") for _ in range(2 * limit)]
        time.sleep(0.8)
        for s in queued:  # ~0.8-1.2 s: straddles the slots coming free at ~1 s
            s.close()
            time.sleep(0.4 / len(queued))
        self.assertEqual([f.result()[0] for f in active], [200] * limit)
        s = self.wait_idle()
        self.assert_idle(s)
        # About half close before any slot frees; those must never run.
        self.assertGreaterEqual(s["gone"] - before["gone"], limit // 2, s)
        # Every slot is free again: a full set runs at once, none queue.
        t = time.monotonic()
        with ThreadPoolExecutor(limit) as pool:
            again = list(pool.map(lambda _: _get(self.port, "/demo/slow/500"), range(limit)))
        self.assertEqual([r[0] for r in again], [200] * limit)
        self.assertLess(time.monotonic() - t, 0.95)

    def test_clients_leaving_before_the_response_starts_free_their_slots(self):
        """Clients close while their view runs, before any response headers."""
        limit = self.stats()["limit"]
        socks = [_send_raw(self.port, "/demo/slow/700") for _ in range(limit)]
        deadline = time.monotonic() + 5
        while self.stats()["running"] < limit and time.monotonic() < deadline:
            time.sleep(0.05)
        for s in socks:
            s.close()
        # Fresh requests at once: whatever Django does with the abandoned
        # threads, request threads stay within the cap and nothing fails.
        with ThreadPoolExecutor(limit) as pool:
            again = list(pool.map(lambda _: _get(self.port, "/demo/slow/300"), range(limit)))
        self.assertEqual([r[0] for r in again], [200] * limit)
        self.assert_idle(self.wait_idle())


if __name__ == "__main__":
    unittest.main()
