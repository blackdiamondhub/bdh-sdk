"""The runtime's SQLite database across restarts, and when it can't be opened.

Each app container is stopped with SIGTERM, which leaves ``app.sqlite3-wal``
and ``-shm`` behind (uvicorn re-raises the signal, so nothing closes the
database), and the next container recovers the WAL on its first open. That
recovery truncates ``-shm`` and grows it again, so on a full volume it fails
with ``disk I/O error`` (``SQLITE_IOERR_SHMSIZE``) in ``migrate``. These tests:

- run 20 handovers on one data directory, each starting a new runtime while
  the previous one is still running with the database open (half of them
  signal the old one to stop just as the new one starts; the other half
  check the old one is still alive and still writing after the new one has
  opened, recovered and written). Every runtime listens on a socket the test
  bound and handed to it and answers with its own pid and a write, so each
  answer is from the expected process and no write is lost;
- start one on a WAL left by a stopped runtime with writes capped (an
  ``RLIMIT_FSIZE`` below the ``-shm`` size makes the same write fail that a
  full volume does) and require a log line naming the extended SQLite code
  and the free space, not just ``disk I/O error``;
- check the report itself (wording; best effort: a failing report never
  replaces the original error).
"""
import http.client
import json
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HAS_RUNTIME = all(find_spec(m) for m in ("django", "uvicorn", "whitenoise"))
RESTARTS = int(os.environ.get("BDH_TEST_RESTARTS", "20"))

SERVER = '''
import os, resource, signal
cap = int(os.environ.get("TEST_FSIZE", "0"))
if cap:
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))
import uvicorn
run = uvicorn.run


def run_on_fd(app, host=None, port=None, **kw):
    # Serve on the listening socket the test bound and passed down.
    return run(app, fd=int(os.environ["TEST_FD"]), **kw)


uvicorn.run = run_on_fd
from bdh_sdk import plugins, runtime
spec = plugins.PluginSpec(id="demo", app="demoapp", urls="demoapp.urls")
runtime.app_spec = lambda: spec
runtime.main()
'''
DEMO_URLS = '''
import os

from django.db import connection
from django.http import JsonResponse
from django.urls import path


def hit(request):
    with connection.cursor() as c:
        c.execute("CREATE TABLE IF NOT EXISTS hits (pid INTEGER)")
        c.execute("INSERT INTO hits VALUES (%s)", [os.getpid()])
        c.execute("SELECT COUNT(*) FROM hits")
        n = c.fetchone()[0]
    return JsonResponse({"pid": os.getpid(), "hits": n})


urlpatterns = [path("hit", hit, name="demo_home")]
'''


def _listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(64)
    return s


def _get(port, path, signed=False):
    from bdh_sdk import identity

    headers = identity.signed_headers("tok", "GET", path) if signed else {}
    headers["Connection"] = "close"
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        c.request("GET", path, headers=headers)
        r = c.getresponse()
        return r.status, r.read()
    except OSError:
        return None, b""
    finally:
        c.close()


@unittest.skipUnless(HAS_RUNTIME, "runtime extra not installed")
@unittest.skipUnless(sys.platform.startswith("linux"), "needs Linux (RLIMIT_FSIZE, signals)")
class RuntimeSqliteRestartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        pkg = Path(self.tmp.name, "demoapp")
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "urls.py").write_text(DEMO_URLS)
        self.data = Path(self.tmp.name, "data")
        self.data.mkdir()
        self.procs = {}
        self.addCleanup(self._reap)

    def _reap(self):
        for p, out in self.procs.values():
            if p.poll() is None:
                p.kill()
                p.wait(10)
            out.close()

    def start(self, **extra):
        """A runtime serving on a socket bound here (no port to race for): ``(proc, port)``."""
        sock = _listener()
        port = sock.getsockname()[1]
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
        env.update(BDH_APP_ID="demo", BDH_APP_TOKEN="tok", BDH_DATA_DIR=str(self.data),
                   PYTHONUNBUFFERED="1", TEST_FD=str(sock.fileno()),
                   PYTHONPATH=os.pathsep.join([self.tmp.name, str(ROOT)]), **extra)
        out = tempfile.TemporaryFile()  # noqa: SIM115 - outlives this call; _reap closes it
        try:
            p = subprocess.Popen([sys.executable, "-c", textwrap.dedent(SERVER)], env=env,
                                 stdout=out, stderr=subprocess.STDOUT, pass_fds=[sock.fileno()])
        finally:
            sock.close()  # the child holds the listener now
        self.procs[p.pid] = (p, out)
        return p, port

    def log(self, p):
        out = self.procs[p.pid][1]
        out.seek(0)
        return out.read().decode(errors="replace")

    def hit(self, p, port, timeout=60):
        """Wait for ``p`` to serve, then write once through it; returns the reply."""
        deadline = time.monotonic() + timeout
        while _get(port, "/_bdh/health")[0] != 200:
            if p.poll() is not None or time.monotonic() > deadline:
                self.fail(f"the runtime never answered (exit {p.poll()}):\n{self.log(p)[-3000:]}")
            time.sleep(0.05)
        status, body = _get(port, "/demo/hit", signed=True)
        self.assertEqual(status, 200, f"{body[:500]!r}\n{self.log(p)[-3000:]}")
        reply = json.loads(body)
        self.assertEqual(reply["pid"], p.pid, "answered by another process")
        return reply

    def stop(self, p):
        p.send_signal(signal.SIGTERM)
        p.wait(20)
        log = self.log(p)
        self.assertNotIn("disk I/O error", log)
        self.assertNotIn("Traceback", log)

    def stopped_with_wal(self):
        """Serve and write once, then SIGTERM it as ``docker stop`` does: WAL and -shm stay."""
        p, port = self.start()
        self.hit(p, port)
        self.stop(p)
        names = sorted(f.name for f in self.data.iterdir())
        self.assertIn("app.sqlite3-wal", names)
        self.assertIn("app.sqlite3-shm", names)

    def test_handovers_while_the_old_runtime_still_has_the_database_open(self):
        self.stopped_with_wal()
        old, port = self.start()
        hits = self.hit(old, port)["hits"]
        for i in range(RESTARTS):
            new, new_port = self.start()
            stopping = i % 2 == 1
            if stopping:
                # The old one shuts down while the new one opens and migrates.
                old.send_signal(signal.SIGTERM)
            reply = self.hit(new, new_port)
            self.assertEqual(reply["hits"], hits + 1, f"handover {i}: a write was lost")
            hits = reply["hits"]
            if not stopping:
                # The old runtime was alive, with its connection open, the whole
                # time the new one opened, recovered and wrote, and still works.
                self.assertIsNone(old.poll(), f"handover {i}: the old runtime exited early")
                self.assertEqual(self.hit(old, port)["hits"], hits + 1, f"handover {i}")
                hits += 1
            self.stop(old)
            old, port = new, new_port
        self.stop(old)
        db = sqlite3.connect(self.data / "app.sqlite3")
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM hits").fetchone()[0], hits)
        finally:
            db.close()

    def test_failed_wal_recovery_names_the_sqlite_code_and_free_space(self):
        self.stopped_with_wal()
        shm = (self.data / "app.sqlite3-shm").stat().st_size
        self.assertGreater(shm, 8192)
        p, _ = self.start(TEST_FSIZE=str(shm // 2))
        self.assertNotEqual(p.wait(60), 0)
        log = self.log(p)
        self.assertIn("django.db.utils.OperationalError: disk I/O error", log)  # the original error
        self.assertIn(f"SQLite error at startup: SQLITE_IOERR_SHMSIZE; {self.data}: ", log)
        self.assertIn(" inodes free", log)
        # The database is fine: the next start without the cap recovers it.
        q, port = self.start()
        self.assertEqual(self.hit(q, port)["hits"], 2)
        self.stop(q)


def _wrapped(name="SQLITE_IOERR_SHMSIZE"):
    """A sqlite3 error wrapped the way django.db.utils wraps it."""
    cause = sqlite3.OperationalError("disk I/O error near /secret/path")
    cause.sqlite_errorname = name
    try:
        try:
            raise cause
        except sqlite3.Error as e:
            raise RuntimeError("wrapped") from e
    except RuntimeError as wrapped:
        return wrapped


@unittest.skipUnless(hasattr(os, "statvfs"), "needs os.statvfs")
class DbErrorReportTests(unittest.TestCase):
    def _report(self, exc, bavail, favail=1000):
        from bdh_sdk.runtime import db_error_report

        st = os.statvfs_result((4096, 4096, 0, 0, bavail, 0, 0, favail, 0, 255))
        with mock.patch("os.statvfs", return_value=st):
            return db_error_report(exc, "/data")

    def test_no_space(self):
        r = self._report(_wrapped(), bavail=0)
        self.assertEqual(r, "SQLite error at startup: SQLITE_IOERR_SHMSIZE; /data: 0 bytes and 1000 inodes "
                            "free; the data volume (or the disk under it) is full")

    def test_no_inodes(self):
        self.assertIn("is full", self._report(_wrapped(), bavail=10_000, favail=0))

    def test_low_space_is_only_a_possible_cause(self):
        r = self._report(_wrapped(), bavail=10)
        self.assertIn("; possible cause: low space (40960 bytes free)", r)
        self.assertNotIn("full", r)

    def test_space_left(self):
        r = self._report(_wrapped("SQLITE_IOERR_WRITE"), bavail=10_000)
        self.assertEqual(r, f"SQLite error at startup: SQLITE_IOERR_WRITE; /data: {10_000 * 4096} bytes and "
                            "1000 inodes free")

    def test_no_exception_text_or_odd_codes(self):
        r = self._report(_wrapped(name="<b>x</b>"), bavail=10_000)
        self.assertIn("SQLite error at startup: code unavailable;", r)
        self.assertNotIn("secret", r)
        self.assertNotIn("<b>", r)

    def test_free_space_unavailable(self):
        from bdh_sdk.runtime import db_error_report

        with mock.patch("os.statvfs", side_effect=PermissionError("secret")):
            r = db_error_report(_wrapped(), "/data")
        self.assertEqual(r, "SQLite error at startup: SQLITE_IOERR_SHMSIZE; /data: free space unavailable")

    def test_not_sqlite(self):
        self.assertIsNone(self._report(RuntimeError("nope"), bavail=0))


@unittest.skipUnless(HAS_RUNTIME, "runtime extra not installed")
class ExplainIsBestEffortTests(unittest.TestCase):
    def _main_raising(self, exc, where):
        """Run runtime.main() with ``where`` ("setup" or "migrate") raising ``exc``."""
        from bdh_sdk import plugins, runtime

        spec = plugins.PluginSpec(id="demo", app="demoapp", urls="demoapp.urls")
        setup = mock.Mock(side_effect=exc if where == "setup" else None)
        migrate = mock.Mock(side_effect=exc if where == "migrate" else None)
        with mock.patch.object(runtime, "app_spec", return_value=spec), \
                mock.patch.object(runtime, "setup", setup), \
                mock.patch("django.core.management.call_command", migrate), \
                mock.patch("uvicorn.run") as run:
            try:
                runtime.main()
            finally:
                run.assert_not_called()

    def test_setup_and_migrate_errors_are_reported(self):
        for where in ("setup", "migrate"):
            exc = _wrapped()
            with self.subTest(where=where):
                with self.assertLogs("bdh_sdk.runtime", "ERROR") as logs, \
                        self.assertRaises(RuntimeError) as raised:
                    self._main_raising(exc, where)
                self.assertIs(raised.exception, exc)
                self.assertEqual(len(logs.output), 1)
                self.assertIn("SQLITE_IOERR_SHMSIZE", logs.output[0])

    def test_a_failing_report_never_replaces_the_original_error(self):
        from bdh_sdk import runtime

        for name, broken in (
                ("report", mock.patch.object(runtime, "db_error_report", side_effect=ValueError("report"))),
                ("log", mock.patch.object(runtime.log, "error", side_effect=OSError("handler")))):
            exc = _wrapped()
            with self.subTest(broken=name), broken, self.assertRaises(RuntimeError) as raised:
                self._main_raising(exc, "migrate")
            self.assertIs(raised.exception, exc)

    def test_a_raising_handler_is_swallowed(self):
        from bdh_sdk import runtime

        class Boom(logging.Handler):
            def emit(self, record):
                raise OSError("disk full")

        h = Boom()
        runtime.log.addHandler(h)
        try:
            runtime.explain_db_error(_wrapped())  # must not raise
        finally:
            runtime.log.removeHandler(h)


if __name__ == "__main__":
    unittest.main()
