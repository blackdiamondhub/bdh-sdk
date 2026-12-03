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
