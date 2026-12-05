"""The runtime's request cap (bdh_sdk.runtime.limits).

Each HTTP request runs in its own thread, and threads count against the
container's pids limit (128). The stress test serves a real app with
``runtime.main()`` in a subprocess whose ``Thread.start`` fails past a thread
budget, as a full pids cgroup does, and sends far more slow requests than the
cap: none may fail with a 500 or a thread-start error, extra ones get 503 +
Retry-After, and the health probe keeps answering.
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
    """An ASGI app whose requests block until released."""

    def __init__(self):
        self.started = 0
        self.gate = asyncio.Event()
        self.fail = False

    async def __call__(self, scope, receive, send):
        self.started += 1
        await self.gate.wait()
        if self.fail:
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _call(app, path="/demo/", type="http"):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    try:
        await app({"type": type, "path": path}, receive, send)
    except RuntimeError:
        sent.append({"type": "error"})
    return sent


def _status(sent):
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], dict(start["headers"])


async def _settle():
    for _ in range(5):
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
            waiter.cancel()  # the client went away while queued
            await asyncio.gather(waiter, return_exceptions=True)
            self.assertEqual(app.waiting, 0)
            inner.gate.set()
            await first
            self.assertEqual(_status(await _call(app))[0], 200)
        asyncio.run(main())

    def test_health_websockets_and_lifespan_are_never_held(self):
        async def main():
            limits, inner = _limits(), _App()
            app = limits.ConcurrencyLimit(inner, limit=1, queue=0, wait=5)
            first = asyncio.ensure_future(_call(app))
            await _settle()
            self.assertEqual(_status(await _call(app))[0], 503)
            passed = [asyncio.ensure_future(_call(app, "/_bdh/health")),
                      asyncio.ensure_future(_call(app, "/demo/ws", type="websocket")),
                      asyncio.ensure_future(_call(app, type="lifespan"))]
            await _settle()
            self.assertEqual(inner.started, 4)  # all three reached the app while full
            inner.gate.set()
            await asyncio.gather(first, *passed)
        asyncio.run(main())

    def test_limit_from_env(self):
        limits = _limits()
        self.assertEqual(limits.limit_from_env({}), limits.DEFAULT_LIMIT)
        self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "12"}), 12)
        with self.assertLogs(limits.log, "WARNING"):
            self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "lots"}), limits.DEFAULT_LIMIT)
        with self.assertLogs(limits.log, "WARNING"):
            self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "500"}), limits.MAX_LIMIT)
        with self.assertLogs(limits.log, "WARNING"):
            self.assertEqual(limits.limit_from_env({"BDH_MAX_REQUESTS": "0"}), 1)

    def test_default_fits_the_supervisor_pids_limit(self):
        """Running + the asyncio executor's ceiling stays well under 128 pids."""
        limits = _limits()
        self.assertLessEqual(limits.MAX_LIMIT + 32, 128 - 16)
        self.assertLessEqual(limits.DEFAULT_LIMIT + 32, 128 // 2 + 8)


DEMO_INIT = '''
'''
DEMO_URLS = '''
import threading, time
from django.http import JsonResponse
from django.urls import path


def slow(request):
    time.sleep(1.0)
    return JsonResponse({"ok": True})


def peak(request):
    import builtins
    return JsonResponse({"peak": builtins.PEAK[0], "now": threading.active_count()})


urlpatterns = [path("slow", slow), path("peak", peak)]
'''
SERVER = '''
import builtins, sys, threading
from bdh_sdk import plugins, runtime

# A full pids cgroup: past the budget, a new thread can't start.
BUDGET = int(sys.argv[1])
builtins.PEAK = [threading.active_count()]
_start = threading.Thread.start


def start(self, *args, **kwargs):
    if threading.active_count() >= BUDGET:
        print("THREADFAIL", flush=True)
        raise RuntimeError("can't start new thread")
    _start(self, *args, **kwargs)
    builtins.PEAK[0] = max(builtins.PEAK[0], threading.active_count())


threading.Thread.start = start
spec = plugins.PluginSpec(id="demo", app="demoapp", urls="demoapp.urls")
runtime.app_spec = lambda: spec
runtime.main()
'''


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(port, path, timeout=30, sign=True):
    from bdh_sdk import identity

    headers = identity.signed_headers("tok", "GET", path) if sign else {}
    headers["Connection"] = "close"
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    t = time.monotonic()
    try:
        c.request("GET", path, headers=headers)
        r = c.getresponse()
        return r.status, r.getheader("Retry-After"), r.read(), time.monotonic() - t
    except OSError as exc:
        return None, None, repr(exc).encode(), time.monotonic() - t
    finally:
        c.close()


@unittest.skipUnless(HAS_RUNTIME, "runtime extra not installed")
class RuntimeStressTests(unittest.TestCase):
    BUDGET = 100   # Python threads the fake cgroup allows (the real limit is 128 pids)
    REQUESTS = 160

    def test_a_burst_over_the_cap_never_500s_and_health_keeps_answering(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp, "demoapp")
            pkg.mkdir()
            (pkg / "__init__.py").write_text(DEMO_INIT)
            (pkg / "urls.py").write_text(DEMO_URLS)
            port = _free_port()
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
            env.update(BDH_APP_ID="demo", BDH_APP_TOKEN="tok", BDH_DATA_DIR=tmp, BDH_PORT=str(port),
                       BDH_HOST="127.0.0.1", PYTHONUNBUFFERED="1",
                       PYTHONPATH=os.pathsep.join([tmp, str(ROOT)]))
            out = tempfile.TemporaryFile()
            proc = subprocess.Popen([sys.executable, "-c", textwrap.dedent(SERVER), str(self.BUDGET)],
                                    env=env, stdout=out, stderr=subprocess.STDOUT)
            try:
                self._burst(port, proc)
            finally:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                out.seek(0)
                log = out.read().decode(errors="replace")
                out.close()
            self.assertNotIn("THREADFAIL", log)
            self.assertNotIn("can't start new thread", log)
            self.assertNotIn("Traceback", log)

    def _burst(self, port, proc):
        deadline = time.monotonic() + 60
        while _get(port, "/_bdh/health", timeout=2, sign=False)[0] != 200:
            self.assertIsNone(proc.poll(), "the runtime exited")
            self.assertLess(time.monotonic(), deadline, "the runtime never answered")
            time.sleep(0.2)

        health = []

        def probe():
            time.sleep(0.5)  # once the burst is in flight
            for _ in range(3):
                health.append(_get(port, "/_bdh/health", timeout=5, sign=False))
                time.sleep(0.3)

        prober = threading.Thread(target=probe)
        prober.start()
        with ThreadPoolExecutor(self.REQUESTS) as pool:
            results = list(pool.map(lambda _: _get(port, "/demo/slow"), range(self.REQUESTS)))
        prober.join()

        statuses = sorted({r[0] for r in results}, key=str)
        self.assertEqual(set(statuses) - {200, 503}, set(),
                         [r[2][:200] for r in results if r[0] not in (200, 503)][:3])
        ok = sum(r[0] == 200 for r in results)
        busy = [r for r in results if r[0] == 503]
        self.assertGreaterEqual(ok, 32)
        self.assertGreater(len(busy), 0)  # the burst really went over the cap
        self.assertTrue(all(r[1] == "2" for r in busy))
        self.assertEqual([h[0] for h in health], [200, 200, 200])
        self.assertTrue(all(h[3] < 2 for h in health), [round(h[3], 2) for h in health])

        # Still healthy and serving afterwards, and threads stayed bounded.
        self.assertEqual(_get(port, "/demo/slow")[0], 200)
        status, _, body, _ = _get(port, "/demo/peak")
        self.assertEqual(status, 200)
        peak = json.loads(body)["peak"]
        self.assertLess(peak, self.BUDGET)
        self.assertLessEqual(peak, 32 + 16, peak)


if __name__ == "__main__":
    unittest.main()
