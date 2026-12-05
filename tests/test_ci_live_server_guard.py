"""The live-server guard that app-ci.yml's selenium job runs (bdh-sdk#102).

The guard's source lives in the workflow (so it matches the workflow ref an
app calls, whatever sdk_ref it pins); these tests run that same source.
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "app-ci.yml"
HAS_DJANGO = find_spec("django") is not None


def guard_source():
    lines = WORKFLOW.read_text().splitlines()
    begin = next(i for i, line in enumerate(lines) if line.strip() == "# BEGIN bdh_live_server_guard")
    end = next(i for i, line in enumerate(lines) if line.strip() == "# END bdh_live_server_guard")
    return textwrap.dedent("\n".join(lines[begin:end + 1])) + "\n"


def load_guard():
    module = types.ModuleType("bdh_live_server_guard")
    exec(compile(guard_source(), "bdh_live_server_guard.py", "exec"), module.__dict__)
    return module


class GuardSourceTests(unittest.TestCase):
    """No Django needed: the workflow block is there and is valid Python."""

    def test_block_compiles(self):
        compile(guard_source(), "bdh_live_server_guard.py", "exec")

    def test_selenium_step_uses_it(self):
        text = WORKFLOW.read_text()
        self.assertIn("--testrunner=bdh_live_server_guard.Runner --tag=selenium", text)
        self.assertIn("BDH_REQUIRE_DB_VENDOR: postgresql", text)


@unittest.skipUnless(HAS_DJANGO, "needs Django")
class GuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from django.test import LiveServerTestCase, SimpleTestCase, tag

        cls.guard = load_guard()

        class Live(LiveServerTestCase):
            def test_a(self):
                pass

        @tag("selenium")
        class TaggedClass(SimpleTestCase):
            def test_a(self):
                pass

        class TaggedMethod(SimpleTestCase):
            @tag("selenium")
            def test_a(self):
                pass

        @unittest.skip("not here")
        class SkippedLive(LiveServerTestCase):
            def test_a(self):
                pass

        class SkippedMethod(LiveServerTestCase):
            @unittest.skip("not here")
            def test_a(self):
                pass

        class Plain(SimpleTestCase):
            def test_a(self):
                pass

        cls.cases = {c.__name__: c for c in (Live, TaggedClass, TaggedMethod, SkippedLive, SkippedMethod, Plain)}

    def suite(self, *names):
        return unittest.TestSuite(self.cases[n]("test_a") for n in names)

    def conns(self, **databases):
        from django.db.utils import ConnectionHandler

        return ConnectionHandler({alias: {"ENGINE": "django.db.backends.sqlite3", **cfg}
                                  for alias, cfg in databases.items()})

    def problems(self, suite, required_vendor=None, **databases):
        return self.guard.problems(suite, self.conns(**databases), required_vendor)

    # What counts as a live test.

    def test_live_server_subclass_on_memory_fails(self):
        found = self.problems(self.suite("Live"), default={"NAME": ":memory:"})
        self.assertTrue(any("in-memory SQLite" in p for p in found), found)
        self.assertTrue(any(".Live" in p for p in found), found)

    def test_selenium_tag_on_class_counts(self):
        self.assertTrue(self.problems(self.suite("TaggedClass"), default={"NAME": ":memory:"}))

    def test_selenium_tag_on_method_counts(self):
        self.assertTrue(self.problems(self.suite("TaggedMethod"), default={"NAME": ":memory:"}))

    def test_skipped_live_tests_are_ignored(self):
        self.assertEqual(self.problems(self.suite("SkippedLive", "SkippedMethod", "Plain"),
                                       default={"NAME": ":memory:"}), [])

    def test_no_live_tests_pass_on_memory(self):
        self.assertEqual(self.problems(self.suite("Plain"), default={"NAME": ":memory:"}), [])
        self.assertEqual(self.problems(unittest.TestSuite(), default={"NAME": ":memory:"}), [])

    def test_nested_suites(self):
        suite = unittest.TestSuite([unittest.TestSuite([self.suite("Plain", "Live")])])
        self.assertTrue(self.problems(suite, default={"NAME": ":memory:"}))

    # Which database the run will really use.

    def test_file_name_without_test_name_is_in_memory(self):
        # Django tests on an in-memory database unless TEST.NAME is set.
        found = self.problems(self.suite("Live"), default={"NAME": "/tmp/app.sqlite3"})
        self.assertTrue(any("memorydb_default" in p for p in found), found)

    def test_file_test_name_passes(self):
        self.assertEqual(self.problems(self.suite("Live"),
                                       default={"NAME": ":memory:", "TEST": {"NAME": "/tmp/test.sqlite3"}}), [])

    def test_shared_memory_uri_test_name_fails(self):
        for name in ("file:memorydb_default?mode=memory&cache=shared",
                     "file:x.db?cache=shared&mode=memory",
                     "file::memory:?cache=shared",
                     "file::memory:",
                     ":memory:"):
            with self.subTest(name=name):
                found = self.problems(self.suite("Live"), default={"NAME": "/tmp/a.db", "TEST": {"NAME": name}})
                self.assertTrue(any("in-memory SQLite" in p for p in found), found)

    def test_file_uri_on_disk_passes(self):
        self.assertEqual(self.problems(self.suite("Live"),
                                       default={"NAME": ":memory:", "TEST": {"NAME": "file:/tmp/t.db?cache=shared"}}), [])

    def test_any_alias_in_memory_fails(self):
        found = self.problems(self.suite("Live"),
                              default={"NAME": "x", "TEST": {"NAME": "/tmp/t.db"}},
                              history={"NAME": ":memory:"})
        self.assertTrue(any("'history'" in p for p in found), found)

    # BDH_REQUIRE_DB_VENDOR.

    def test_vendor_mismatch_fails_even_without_live_tests(self):
        for suite in (unittest.TestSuite(), self.suite("Plain"), self.suite("SkippedLive")):
            with self.subTest(suite=suite):
                found = self.problems(suite, "postgresql", default={"NAME": "x", "TEST": {"NAME": "/tmp/t.db"}})
                self.assertTrue(any("is sqlite" in p and "postgresql" in p for p in found), found)

    def test_vendor_match_passes(self):
        self.assertEqual(self.problems(self.suite("Live"), "sqlite",
                                       default={"NAME": "x", "TEST": {"NAME": "/tmp/t.db"}}), [])


@unittest.skipUnless(HAS_DJANGO, "needs Django")
class GuardRunnerTests(unittest.TestCase):
    """manage.py test --testrunner=bdh_live_server_guard.Runner, end to end."""

    TESTS = textwrap.dedent("""
        from django.test import LiveServerTestCase, SimpleTestCase, tag


        @tag("selenium")
        class LivePage(LiveServerTestCase):
            def test_page(self):
                self.assertTrue(self.live_server_url.startswith("http://"))


        class Unit(SimpleTestCase):
            def test_unit(self):
                pass
    """)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="_scratch_guard_", dir=Path(__file__).parent))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        (self.dir / "bdh_live_server_guard.py").write_text(guard_source())
        (self.dir / "guardcase").mkdir()
        (self.dir / "guardcase" / "__init__.py").write_text("")
        (self.dir / "guardcase" / "tests.py").write_text(self.TESTS)

    def run_tests(self, databases, *args, vendor=None):
        (self.dir / "guard_settings.py").write_text(
            "SECRET_KEY = 'x'\n"
            "INSTALLED_APPS = ['django.contrib.contenttypes', 'django.contrib.auth', 'guardcase']\n"
            "ROOT_URLCONF = 'guard_urls'\n"
            f"DATABASES = {databases!r}\n"
        )
        (self.dir / "guard_urls.py").write_text("urlpatterns = []\n")
        env = {k: v for k, v in os.environ.items() if k not in ("DJANGO_SETTINGS_MODULE", "BDH_REQUIRE_DB_VENDOR")}
        env.update(PYTHONPATH=str(self.dir), DJANGO_SETTINGS_MODULE="guard_settings")
        if vendor:
            env["BDH_REQUIRE_DB_VENDOR"] = vendor
        return subprocess.run(
            [sys.executable, "-m", "django", "test", "guardcase", "--testrunner=bdh_live_server_guard.Runner", *args],
            cwd=self.dir, env=env, capture_output=True, text=True, timeout=120)

    def test_refuses_in_memory(self):
        out = self.run_tests({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
                             "--tag=selenium")
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("Live-server/Selenium tests need a real database", out.stderr)
        self.assertIn("guardcase.tests.LivePage", out.stderr)
        self.assertNotIn("Creating test database", out.stderr)

    def test_runs_on_a_file_database(self):
        db = str(self.dir / "test.sqlite3")
        out = self.run_tests({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:",
                                          "TEST": {"NAME": db}}}, "--tag=selenium", vendor="sqlite")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Ran 1 test", out.stderr)

    def test_unit_tests_still_run_in_memory(self):
        out = self.run_tests({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
                             "--exclude-tag=selenium")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Ran 1 test", out.stderr)

    def test_vendor_required_with_nothing_to_run(self):
        out = self.run_tests({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
                             "--tag=nothing-has-this", vendor="postgresql")
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("this job runs tests on postgresql", out.stderr)


class NewestStableTests(unittest.TestCase):
    """release.yml moves v0 only for the newest stable version."""

    @classmethod
    def setUpClass(cls):
        spec = spec_from_file_location("newest_stable", ROOT / ".github" / "scripts" / "newest_stable.py")
        cls.mod = module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_newer_or_equal_moves(self):
        self.assertTrue(self.mod.is_newest("0.63.1", ["v0.62.0", "v0.63.0", "v0.63.1", "v0.64.0b1"]))
        self.assertTrue(self.mod.is_newest("0.64.0", ["v0.63.0", "v0.63.1", "v0.64.0"]))

    def test_older_maintenance_release_does_not(self):
        self.assertFalse(self.mod.is_newest("0.63.2", ["v0.63.1", "v0.64.0"]))

    def test_ignores_prereleases_and_junk(self):
        self.assertTrue(self.mod.is_newest("0.63.1", ["v0.64.0b1", "v0.64.0rc1", "v0.x", "v0"]))

    def test_cli_exit_codes(self):
        script = str(ROOT / ".github" / "scripts" / "newest_stable.py")
        self.assertEqual(subprocess.run([sys.executable, script, "0.63.1", "v0.63.0"]).returncode, 0)
        self.assertEqual(subprocess.run([sys.executable, script, "0.63.1", "v0.64.0"]).returncode, 1)


if __name__ == "__main__":
    unittest.main()
