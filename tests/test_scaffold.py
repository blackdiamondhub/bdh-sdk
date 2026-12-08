import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from importlib.util import find_spec

from bdh_sdk.scaffold import create_app

ROOT = Path(__file__).resolve().parents[1]


class ScaffoldTests(unittest.TestCase):
    def test_generates_repo_and_opt_in_occupancy(self):
        for occupancy in (False, True):
            with self.subTest(occupancy=occupancy), tempfile.TemporaryDirectory() as temp:
                root = create_app("sample_app", Path(temp) / "app", title='Sample "App"', occupancy=occupancy)
                project = tomllib.loads((root / "pyproject.toml").read_text())
                self.assertEqual(project["project"]["version"], "0.1.0b1")
                self.assertEqual(project["project"]["entry-points"]["blackdiamondhub.plugins"],
                                 {"sample_app": "sample_app.plugin:spec"})
                plugin = (root / "sample_app" / "plugin.py").read_text()
                compile(plugin, "plugin.py", "exec")
                self.assertEqual('occupancy="sample_app.occupancy.apply"' in plugin, occupancy)
                self.assertEqual((root / "sample_app" / "occupancy.py").exists(), occupancy)
                self.assertEqual((root / "sample_app" / "tests" / "test_occupancy.py").exists(), occupancy)
                self.assertIn('lifecycle="always"' if occupancy else 'lifecycle="on_demand"', plugin)
                for name in (".gitignore", ".github/workflows/ci.yml", ".github/workflows/release.yml"):
                    self.assertTrue((root / name).is_file(), name)
                for file in root.rglob("*"):
                    if file.is_file():
                        self.assertNotIn("@@", file.read_text(), str(file))

    def test_invalid_ids_titles_and_existing_destination_do_not_write(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "app"
            for app_id in ("../escape", "Capital", "has-dash", "class", "json", "django",
                           "bdh_sdk", "tests_settings", "", "a" * 41, None):
                with self.subTest(app_id=app_id), self.assertRaises(ValueError):
                    create_app(app_id, target)
                self.assertFalse(target.exists())
            for title in ("", " ", "line\nbreak", "a" * 61):
                with self.subTest(title=title), self.assertRaises(ValueError):
                    create_app("sample", target, title=title)
                self.assertFalse(target.exists())
            target.mkdir()
            sentinel = target / "keep.txt"
            sentinel.write_text("unchanged")
            with self.assertRaises(FileExistsError):
                create_app("sample", target)
            self.assertEqual(sentinel.read_text(), "unchanged")

    def test_title_is_escaped_for_python_toml_and_django(self):
        with tempfile.TemporaryDirectory() as temp:
            root = create_app("sample", Path(temp) / "app", title='{{ unsafe }} < & "')
            compile((root / "sample" / "plugin.py").read_text(), "plugin.py", "exec")
            template = (root / "sample" / "templates" / "sample" / "index.html").read_text()
            self.assertNotIn("{{ unsafe }}", template)
            self.assertIn("&lt; &amp; &quot;", template)
            tomllib.loads((root / "pyproject.toml").read_text())

    @unittest.skipUnless(find_spec("django"), "Django not installed")
    def test_generated_apps_run_their_permission_voice_and_occupancy_tests(self):
        for occupancy in (False, True):
            with self.subTest(occupancy=occupancy), tempfile.TemporaryDirectory() as temp:
                root = create_app("sample_app", Path(temp) / "app", occupancy=occupancy)
                env = {**os.environ, "PYTHONPATH": str(ROOT), "DJANGO_SETTINGS_MODULE": "tests_settings"}
                result = subprocess.run(
                    [sys.executable, "-m", "django", "test", "sample_app",
                     "--settings=tests_settings", "-v", "2"],
                    cwd=root, env=env, text=True, capture_output=True, timeout=90,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                result = subprocess.run(
                    [sys.executable, "-m", "bdh_sdk.lint", str(root)],
                    cwd=root, env=env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class ConnectorScaffoldTests(unittest.TestCase):
    def test_generates_both_connector_variants(self):
        for ui in (True, False):
            with self.subTest(ui=ui), tempfile.TemporaryDirectory() as temp:
                root = create_app("lamp_conn", Path(temp) / "app", title="Lamps", connector=True, ui=ui)
                pkg = root / "lamp_conn"
                project = tomllib.loads((root / "pyproject.toml").read_text())
                self.assertEqual(project["project"]["entry-points"]["blackdiamondhub.plugins"],
                                 {"lamp_conn": "lamp_conn.plugin:spec"})
                plugin = (pkg / "plugin.py").read_text()
                compile(plugin, "plugin.py", "exec")
                self.assertIn('connector="lamp_conn.connector.execute"', plugin)
                self.assertEqual("headless=True" in plugin, not ui)
                for name in ("connector/__init__.py", "connector/client.py", "connector/execute.py",
                             "connector/reads.py", "connector/worker.py", "connector/knowledge/README.md",
                             "tests/test_connector.py"):
                    self.assertTrue((pkg / name).is_file(), name)
                for name in ("ui/views.py", "templates/lamp_conn/index.html", "static/lamp_conn/app.js",
                             "apps.py", "tests/test_ui.py"):
                    self.assertEqual((pkg / name).is_file(), ui, name)
                self.assertEqual((root / "tests_settings.py").is_file(), ui)
                leftovers = [f.name for f in root.rglob("*") if f.name.endswith((".tmpl", ".ui", ".noui"))]
                self.assertEqual(leftovers, [])
                for file in root.rglob("*"):
                    if file.is_file():
                        self.assertNotIn("@@", file.read_text(), str(file))

    def test_pre_release_sdk_pins_its_ref_in_ci(self):
        from unittest import mock

        from bdh_sdk import scaffold

        for version, pinned in (("0.66.0b1", True), ("0.66.0", False)):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as temp, \
                    mock.patch.object(scaffold, "_sdk_version", return_value=version):
                root = create_app("lamp_conn", Path(temp) / "app", connector=True)
                ci = (root / ".github/workflows/ci.yml").read_text()
                self.assertEqual(f"sdk_ref: v{version}" in ci, pinned)
                self.assertIn(f'"bdh-sdk>={version},<1"', (root / "pyproject.toml").read_text())

    def test_bad_combinations_write_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "app"
            with self.assertRaises(ValueError):
                create_app("lamp_conn", target, ui=False)
            with self.assertRaises(ValueError):
                create_app("lamp_conn", target, connector=True, occupancy=True)
            self.assertFalse(target.exists())

    def test_cli_flags(self):
        from bdh_sdk import scaffold

        with tempfile.TemporaryDirectory() as temp:
            scaffold.main(["lamp_conn", str(Path(temp) / "a"), "--connector", "--no-ui"])
            self.assertIn("headless=True", (Path(temp) / "a/lamp_conn/plugin.py").read_text())
            with self.assertRaises(SystemExit):
                scaffold.main(["lamp_conn", str(Path(temp) / "b"), "--no-ui"])
            self.assertFalse((Path(temp) / "b").exists())

    @unittest.skipUnless(find_spec("django"), "Django not installed")
    def test_generated_connectors_pass_their_tests_and_lint(self):
        for ui in (True, False):
            with self.subTest(ui=ui), tempfile.TemporaryDirectory() as temp:
                root = create_app("lamp_conn", Path(temp) / "app", connector=True, ui=ui)
                env = {**os.environ, "PYTHONPATH": str(ROOT)}
                env.pop("BDH_APP_ID", None)
                cmd = ([sys.executable, "-m", "django", "test", "lamp_conn", "--settings=tests_settings", "-v", "2"]
                       if ui else [sys.executable, "-m", "unittest", "discover", "-s", "lamp_conn/tests", "-t", ".",
                                   "-v"])
                result = subprocess.run(cmd, cwd=root, env=env, text=True, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertRegex(result.stderr, r"Ran ([5-9]|[1-9][0-9]) tests")
                result = subprocess.run([sys.executable, "-m", "bdh_sdk.lint", str(root)], cwd=root, env=env,
                                        text=True, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(find_spec("django"), "Django not installed")
    def test_generated_connector_lint_catches_a_ui_reaching_the_client(self):
        # Negative control for the split: the generated app's lint must fail when the page imports the client.
        with tempfile.TemporaryDirectory() as temp:
            root = create_app("lamp_conn", Path(temp) / "app", connector=True)
            views = root / "lamp_conn/ui/views.py"
            views.write_text("from ..connector import client\n" + views.read_text())
            result = subprocess.run([sys.executable, "-m", "bdh_sdk.lint", str(root)], cwd=root,
                                    env={**os.environ, "PYTHONPATH": str(ROOT)}, text=True, capture_output=True,
                                    timeout=30)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("lamp_conn/ui/views.py:1", result.stdout)
