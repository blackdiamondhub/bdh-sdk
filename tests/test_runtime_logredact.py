"""The real runtime keeps secret-looking query values out of its log (bdh-app-voice#47).

uvicorn logs every websocket handshake with the full query string, accepted or refused,
even with ``access_log=False``. The display's listen URL carries its signed screen id in
the query, so the voice container's log held it. This runs ``runtime.main()`` in a
subprocess, once per websocket implementation uvicorn has here, makes the requests that
log a URL (accepted websockets, one refused by the runtime with 403 and one a signed
route answers with its own 409, an app's own ``log.info`` and ``log.exception``, a
replayed signature) with fake secrets under several names, and checks the whole
stdout+stderr: no secret value, and one exact redacted line per kind with the path,
status and harmless parameters intact.
"""
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.util import find_spec
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HAS_RUNTIME = all(find_spec(m) for m in ("django", "uvicorn", "whitenoise", "channels"))
TOKEN = "test-app-token"

SERVER = '''
import os
import uvicorn
run = uvicorn.run


def run_on_fd(app, host=None, port=None, **kw):
    kw["ws"] = os.environ["TEST_WS"]
    return run(app, fd=int(os.environ["TEST_FD"]), **kw)


uvicorn.run = run_on_fd
from bdh_sdk import plugins, runtime
spec = plugins.PluginSpec(id="demo", app="demoapp", urls="demoapp.urls",
                          websocket_routes="demoapp.routing.websocket_urlpatterns")
runtime.app_spec = lambda: spec
runtime.main()
'''
DEMO_URLS = '''
import logging

from django.http import HttpResponse
from django.urls import path

log = logging.getLogger("demoapp")


def echo(request):
    # what an app might carelessly do
    log.info("request %s", request.get_full_path())
    log.warning("literal " + request.build_absolute_uri())
    try:
        raise ValueError("could not open " + request.get_full_path())
    except ValueError:
        log.exception("failed")
    return HttpResponse("ok")


urlpatterns = [path("echo", echo)]
'''
DEMO_ROUTING = '''
from django.urls import path


async def listen(scope, receive, send):
    await receive()
    await send({"type": "websocket.accept"})
    await send({"type": "websocket.close", "code": 1000})


async def deny(scope, receive, send):
    # a signed handshake the route itself answers with its own status (ASGI denial response)
    await receive()
    await send({"type": "websocket.http.response.start", "status": 409, "headers": []})
    await send({"type": "websocket.http.response.body", "body": b"no"})


websocket_urlpatterns = [path("demo/listen", listen), path("demo/deny", deny)]
'''


def _impls():
    """The ``ws`` values uvicorn can use in this environment."""
    out = []
    if find_spec("websockets"):
        out.append("websockets")
        try:
            from uvicorn.protocols.websockets import websockets_sansio_impl  # noqa: F401

            out.append("websockets-sansio")
        except Exception:  # noqa: BLE001 - older uvicorn or websockets
            pass
    if find_spec("wsproto"):
        out.append("wsproto")
    return out


def _raw(port, request):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(request.encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        return data.split(b"\r\n", 1)[0].decode()


def _headers(path, signed):
    from bdh_sdk import identity

    return identity.signed_headers(TOKEN, "GET", path) if signed else {}


def _ws(port, path, signed=True, headers=None):
    h = dict(headers or _headers(path, signed))
    lines = [f"GET {path} HTTP/1.1", "Host: 127.0.0.1", "Upgrade: websocket", "Connection: Upgrade",
             "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version: 13"]
    lines += [f"{k}: {v}" for k, v in h.items()]
    return _raw(port, "\r\n".join(lines) + "\r\n\r\n")


def _get(port, path, headers):
    lines = [f"GET {path} HTTP/1.1", "Host: 127.0.0.1", "Connection: close"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    return _raw(port, "\r\n".join(lines) + "\r\n\r\n")


@unittest.skipUnless(HAS_RUNTIME, "runtime extra not installed")
@unittest.skipUnless(sys.platform.startswith("linux"), "passes a listening socket to a subprocess")
class RuntimeLogRedactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        pkg = Path(self.tmp.name, "demoapp")
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "urls.py").write_text(DEMO_URLS)
        (pkg / "routing.py").write_text(DEMO_ROUTING)
        Path(self.tmp.name, "data").mkdir()

    def _serve(self, ws):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        self.addCleanup(sock.close)
        env = {k: v for k, v in os.environ.items() if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
        env.update(PYTHONPATH=os.pathsep.join([self.tmp.name, str(ROOT)]), PYTHONUNBUFFERED="1",
                   BDH_APP_ID="demo", BDH_APP_TOKEN=TOKEN, BDH_DATA_DIR=str(Path(self.tmp.name, "data")),
                   BDH_STATIC_ROOT=str(Path(self.tmp.name, "static")), BDH_LOG_LEVEL="INFO",
                   TEST_FD=str(sock.fileno()), TEST_WS=ws)
        log = open(Path(self.tmp.name, f"server-{ws}.log"), "w+b")
        self.addCleanup(log.close)
        proc = subprocess.Popen([sys.executable, "-c", SERVER], env=env, stdout=log, stderr=subprocess.STDOUT,
                                pass_fds=[sock.fileno()], cwd=self.tmp.name)

        def stop():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

        self.addCleanup(stop)
        port = sock.getsockname()[1]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            self.assertIsNone(proc.poll(), self._read(log))
            try:
                if _get(port, "/demo/nothing", {}):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            self.fail("runtime did not start:\n" + self._read(log))
        return port, proc, log, stop

    @staticmethod
    def _read(log):
        log.flush()
        log.seek(0)
        return log.read().decode("utf-8", "replace")

    def test_no_secret_in_runtime_log(self):
        impls = _impls()
        self.assertIn("websockets", impls)
        for ws in impls:
            with self.subTest(ws=ws):
                self._check(ws)

    def _check(self, ws):
        port, proc, log, stop = self._serve(ws)
        fake = {n: secrets.token_urlsafe(24) for n in ("screen", "token", "sig", "api_key", "X-Amz-Signature",
                                                        "nested")}
        query = (f"display=192.168.1.99&v=1.21&screen={fake['screen']}&token={fake['token']}"
                 f"&sig={fake['sig']}&api_key={fake['api_key']}&X-Amz-Signature={fake['X-Amz-Signature']}"
                 f"&next=%2Fcb%3Ftoken%3D{fake['nested']}%26x%3D1")
        red = ("display=192.168.1.99&v=1.21&screen=[redacted]&token=[redacted]&sig=[redacted]"
               "&api_key=[redacted]&X-Amz-Signature=[redacted]&next=%2Fcb%3Ftoken%3D[redacted]%26x%3D1")
        listen, deny, echo = (f"/demo/{p}?{query}" for p in ("listen", "deny", "echo"))

        self.assertIn(" 101 ", _ws(port, listen, signed=True))       # accepted
        self.assertIn(" 403 ", _ws(port, listen, signed=False))      # refused by the runtime (unsigned)
        self.assertIn(" 409 ", _ws(port, deny, signed=True))         # signed, refused by the route itself
        headers = _headers(echo, True)
        self.assertIn(" 200 ", _get(port, echo, headers))           # the app's own log lines
        _get(port, echo, headers)                                   # replayed signature
        time.sleep(0.5)
        stop()
        out = self._read(log)

        for name, value in fake.items():
            self.assertFalse(value in out, f"{ws}: the {name} value is in the runtime log")
        # one specific line per kind, so the absence above means something
        self.assertIn(f'"WebSocket /demo/listen?{red}" [accepted]', out, ws)
        self.assertIn(f'"WebSocket /demo/listen?{red}" 403', out, ws)
        self.assertIn(f'"WebSocket /demo/deny?{red}" 409', out, ws)
        self.assertIn(f"request /demo/echo?{red}\n", out, ws)
        self.assertIn(f"literal http://127.0.0.1/demo/echo?{red}\n", out, ws)
        self.assertIn(f"ValueError: could not open /demo/echo?{red}\n", out, ws)
        # the replay warning names the path only
        self.assertIn("refused a replayed hub signature for GET /demo/echo\n", out, ws)
        self.assertNotIn("refused a replayed hub signature for GET /demo/echo?", out, ws)


if __name__ == "__main__":
    unittest.main()
