import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from bdh_sdk import lint


class NativeDialogTests(unittest.TestCase):
    def check(self, files):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                p = Path(d, name)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
            return [(rel, n, name) for rel, n, name, _ in lint.native_dialogs(d)]

    def test_finds_the_ways_apps_have_called_them(self):
        found = self.check({
            "app/templates/app/settings.html":
                '<button onclick="return confirm(\'Remove this feed?\')">Remove</button>\n',
            "app/static/app/app.js":
                'if (window.confirm("Delete?")) go();\n'
                "x.catch(function (e) { alert(e.message); });\n"
                "var n = prompt ('Name');\n",
        })
        self.assertEqual(found, [
            ("app/static/app/app.js", 1, "confirm"),
            ("app/static/app/app.js", 2, "alert"),
            ("app/static/app/app.js", 3, "prompt"),
            ("app/templates/app/settings.html", 1, "confirm"),
        ])

    def test_allows_the_replacements_comments_and_lookalikes(self):
        self.assertEqual(self.check({
            "app/static/app/app.js":
                "bdh.confirm('Delete?').then(go);\n"
                "F.confirm(x); confirmRemove(id); showAlert(1); myprompt(2);\n"
                "// a native confirm() would be ignored here\n"
                "/* alert(1)\n   prompt(2) */\n"
                "var u = 'https://x.y/'; go(); // confirm(\n"
                "legacy(confirm('ok')); // bdh-lint: allow-dialog\n",
            "app/templates/app/a.html":
                '<button data-bdh-confirm="Remove?">x</button><!-- confirm("old") -->\n',
        }), [])

    def test_skips_tests_vendored_and_minified_files(self):
        self.assertEqual(self.check({
            "app/tests/test_ui.js": "alert(1);\n",
            "app/static/vendor/lib.js": "alert(1);\n",
            "app/static/app/chart.min.js": "alert(1);\n",
            "app/notes.txt": "alert(1);\n",
        }), [])

    def test_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "a.js").write_text("alert(1);\n")
            self.assertEqual(lint.main([d]), 1)
            Path(d, "a.js").write_text("bdh.alert(1);\n")
            self.assertEqual(lint.main([d]), 0)


def _tree(d, files):
    for name, text in files.items():
        p = Path(d, name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


BASE = {
    "lamp/__init__.py": "",
    "lamp/plugin.py": 'SPEC = dict(connector="lamp.connector", execute="lamp.connector.execute.run")\n',
    "lamp/connector/__init__.py": "",
    "lamp/connector/client.py": "import json\nimport urllib.request\n",
    "lamp/connector/reads.py": "from . import client\nfrom .client import json\n",
    "lamp/connector/execute.py": "from bdh_sdk import appliances as ap\nfrom .client import json\n",
}


class ConnectorSplitTests(unittest.TestCase):
    def check(self, extra):
        with tempfile.TemporaryDirectory() as d:
            _tree(d, {**BASE, **extra})
            return [(rel, n) for rel, n, _ in lint.connector_imports(d)]

    def test_the_template_shape_passes(self):
        self.assertEqual(self.check({
            "lamp/ui/__init__.py": "",
            "lamp/ui/views.py": "from django.http import HttpResponse\nfrom ..connector import reads\n"
                                "from lamp.connector.reads import client\nimport lamp.connector.reads\n"
                                "from ..connector.reads import *\n",
            "lamp/assistant.py": "from .connector import reads\n",
            "lamp/tests/test_x.py": "from lamp.connector import client\nimport django\n",
        }), [])

    def test_ui_importing_the_client_or_execute_fails(self):
        self.assertEqual(self.check({
            "lamp/ui/__init__.py": "",
            "lamp/ui/views.py": "from ..connector import client\n"         # 1
                                "from lamp.connector.execute import run\n"  # 2
                                "import lamp.connector.client\n"            # 3
                                "import lamp.connector\n"                   # 4
                                "from lamp import connector\n"              # 5
                                "from .. import connector\n"                # 6
                                "from lamp.connector import *\n",           # 7
            "lamp/assistant.py": "def f():\n    from .connector.client import json\n",
            "lamp/apps.py": "from .connector import worker\nfrom .connector import client\n",
        }), [("lamp/apps.py", 2), ("lamp/assistant.py", 2)] + [("lamp/ui/views.py", n) for n in range(1, 8)])

    def test_only_the_app_config_may_start_the_worker(self):
        self.assertEqual(self.check({
            "lamp/connector/worker.py": "",
            "lamp/apps.py": "from .connector.worker import start\n",
            "lamp/views.py": "from .connector import worker\n",
        }), [("lamp/views.py", 1)])

    def test_connector_importing_django_or_the_ui_half_fails(self):
        self.assertEqual(self.check({
            "lamp/views.py": "",
            "lamp/connector/cloud.py": "import django\n"                       # 1
                                       "from django.db import models\n"        # 2
                                       "from ..views import x\n"               # 3
                                       "from .. import views\n"                # 4
                                       "import lamp.views\n"                   # 5
                                       "from .reads import client\n",
        }), [("lamp/connector/cloud.py", n) for n in range(1, 6)])

    def test_apps_without_a_connector_are_not_checked(self):
        with tempfile.TemporaryDirectory() as d:
            _tree(d, {"app/__init__.py": "", "app/views.py": "import django\nfrom .connector import x\n"})
            self.assertEqual(lint.connector_imports(d), [])

    def test_exit_code_and_message(self):
        with tempfile.TemporaryDirectory() as d:
            _tree(d, {**BASE, "lamp/views.py": "from .connector import client\n"})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(lint.main([d]), 1)
            self.assertIn("lamp/views.py:1: imports lamp.connector.client; outside connector/ use only "
                          "lamp.connector.reads", out.getvalue())
            Path(d, "lamp/views.py").write_text("from .connector import reads\n")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(lint.main([d]), 0)


if __name__ == "__main__":
    unittest.main()
