"""The runtime's SQLite database across quick restarts and a full data volume.

Each app container is stopped with SIGTERM, which leaves ``app.sqlite3-wal``
and ``-shm`` behind (uvicorn re-raises the signal, so nothing closes the
database), and the next container recovers the WAL on its first open. That
recovery truncates ``-shm`` and grows it again, so on a full volume it fails
with ``disk I/O error`` (``SQLITE_IOERR_SHMSIZE``) in ``migrate``. These tests:

- restart the runtime 20 times, each start overlapping the previous one's
  shutdown on the same data directory, and require every start to answer;
- start it on a WAL left by a stopped runtime with writes capped (an
  ``RLIMIT_FSIZE`` below the ``-shm`` size gives the same failed write a full
  volume does) and require it to exit with a log line that names the
  extended SQLite code and the free space, not just ``disk I/O error``.
"""
import http.client
import os
import signal
import socket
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
import os, resource, signal, sys
cap = int(os.environ.get("TEST_FSIZE", "0"))
if cap:
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))
from bdh_sdk import plugins, runtime
spec = plugins.PluginSpec(id="demo", app="demoapp", urls="demoapp.urls")
runtime.app_spec = lambda: spec
runtime.main()
'''
DEMO_URLS = '''
from django.http import HttpResponse
from django.urls import path

urlpatterns = [path("", lambda request: HttpResponse("ok"), name="demo_home")]
'''


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _health(port):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        c.request("GET", "/_bdh/health")
        return c.getresponse().status
    except OSError:
        return None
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
        self.procs = []
        self.addCleanup(self._reap)

    def _reap(self):
        for p, out in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait(10)
            out.close()

    def start(self, port, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
        env.update(BDH_APP_ID="demo", BDH_APP_TOKEN="tok", BDH_DATA_DIR=str(self.data),
                   BDH_PORT=str(port), BDH_HOST="127.0.0.1", PYTHONUNBUFFERED="1",
                   PYTHONPATH=os.pathsep.join([self.tmp.name, str(ROOT)]), **extra)
        out = tempfile.TemporaryFile()
        p = subprocess.Popen([sys.executable, "-c", textwrap.dedent(SERVER)], env=env,
                             stdout=out, stderr=subprocess.STDOUT)
        self.procs.append((p, out))
        return p

    def log(self, p):
        out = next(o for q, o in self.procs if q is p)
        out.seek(0)
        return out.read().decode(errors="replace")

    def wait_up(self, p, port, timeout=60):
        deadline = time.monotonic() + timeout
        while _health(port) != 200:
            if p.poll() is not None or time.monotonic() > deadline:
                self.fail(f"the runtime never answered (exit {p.poll()}):\n{self.log(p)[-3000:]}")
            time.sleep(0.1)

    def stopped_with_wal(self):
        """Serve once and SIGTERM it, as ``docker stop`` does: WAL and -shm stay."""
        port = _free_port()
        p = self.start(port)
        self.wait_up(p, port)
        p.send_signal(signal.SIGTERM)
        p.wait(20)
        names = sorted(f.name for f in self.data.iterdir())
        self.assertIn("app.sqlite3-wal", names)
        self.assertIn("app.sqlite3-shm", names)

    def test_quick_overlapping_restarts_all_come_up(self):
        self.stopped_with_wal()
        port = _free_port()
        prev = self.start(port)
        self.wait_up(prev, port)
        for i in range(RESTARTS):
            # The next start opens the database while the previous runtime is
            # still shutting down on it (the shared volume).
            prev.send_signal(signal.SIGTERM)
            port = _free_port()
            cur = self.start(port)
            self.wait_up(cur, port)
            prev.wait(20)
            log = self.log(prev)
            self.assertNotIn("disk I/O error", log, f"restart {i}")
            self.assertNotIn("Traceback", log, f"restart {i}")
            prev = cur
        prev.send_signal(signal.SIGTERM)
        prev.wait(20)
        self.assertNotIn("Traceback", self.log(prev))

    def test_failed_wal_recovery_names_the_sqlite_code_and_free_space(self):
        self.stopped_with_wal()
        shm = (self.data / "app.sqlite3-shm").stat().st_size
        self.assertGreater(shm, 8192)
        p = self.start(_free_port(), TEST_FSIZE=str(shm // 2))
        self.assertNotEqual(p.wait(60), 0)
        log = self.log(p)
        self.assertIn("disk I/O error", log)
        self.assertIn("SQLite error at startup: disk I/O error (SQLITE_IOERR_SHMSIZE)", log)
        self.assertIn(f"{self.data} has ", log)
        self.assertIn(" inodes free", log)
        # The database is fine: the next start without the cap recovers it.
        port = _free_port()
        q = self.start(port)
        self.wait_up(q, port)
        q.send_signal(signal.SIGTERM)
        q.wait(20)


@unittest.skipUnless(hasattr(os, "statvfs"), "needs os.statvfs")
class DbErrorReportTests(unittest.TestCase):
    def _err(self, name="SQLITE_IOERR_SHMSIZE"):
        import sqlite3

        cause = sqlite3.OperationalError("disk I/O error")
        cause.sqlite_errorname = name
        try:
            try:
                raise cause
            except sqlite3.Error as e:
                raise RuntimeError("wrapped") from e  # as django.db.utils does
        except RuntimeError as wrapped:
            return wrapped

    def _report(self, exc, bavail, favail=1000):
        from bdh_sdk.runtime import db_error_report

        st = os.statvfs_result((4096, 4096, 0, 0, bavail, 0, 0, favail, 0, 255))
        with mock.patch("os.statvfs", return_value=st):
            return db_error_report(exc, "/data/app.sqlite3")

    def test_full_volume(self):
        r = self._report(self._err(), bavail=0)
        self.assertIn("disk I/O error (SQLITE_IOERR_SHMSIZE)", r)
        self.assertIn("/data has 0 bytes and 1000 inodes free", r)
        self.assertIn("is full", r)

    def test_out_of_inodes(self):
        self.assertIn("is full", self._report(self._err(), bavail=10_000, favail=0))

    def test_space_left(self):
        r = self._report(self._err("SQLITE_IOERR_WRITE"), bavail=10_000)
        self.assertIn("(SQLITE_IOERR_WRITE)", r)
        self.assertIn(f"{10_000 * 4096} bytes", r)
        self.assertNotIn("is full", r)

    def test_not_sqlite(self):
        self.assertIsNone(self._report(RuntimeError("nope"), bavail=0))


if __name__ == "__main__":
    unittest.main()
