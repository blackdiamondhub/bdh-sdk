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

    def test_only_the_plugin_may_import_the_contract(self):
        """plugin.py declares the extensions (PluginSpec(extensions=...)); nothing else outside connector/."""
        self.assertEqual(self.check({
            "lamp/connector/contract.py": "import re\nfrom bdh_sdk.appliances import Extension\n",
            "lamp/plugin.py": "from .connector.contract import LAMP\nfrom lamp.connector import contract\n"
                              "from .connector import worker\n",                               # 3
            "lamp/views.py": "from .connector.contract import LAMP\n",                        # 1
            "lamp/apps.py": "from .connector.contract import LAMP\n",                         # 1
        }), [("lamp/apps.py", 1), ("lamp/plugin.py", 3), ("lamp/views.py", 1)])

    def test_the_contract_imports_only_the_standard_library_and_the_sdk(self):
        """The hub imports plugin.py, so the contract must not drag in the vendor client or its libraries."""
        self.assertEqual(self.check({
            "lamp/connector/contract.py": "import re\nimport json, typing\nfrom bdh_sdk import appliances\n"
                                          "import aiohttp\n"              # 4
                                          "from . import client\n"        # 5
                                          "from .client import json\n"    # 6
                                          "import lamp.views\n",          # 7
            "lamp/views.py": "",
        }), [("lamp/connector/contract.py", n) for n in range(4, 8)])

    def test_the_plugin_may_not_import_reads(self):
        """reads is the UI's facade; on the hub only the contract is loaded."""
        self.assertEqual(self.check({
            "lamp/connector/contract.py": "",
            "lamp/plugin.py": "from .connector import contract\n"
                              "from .connector.contract import LAMP\n"
                              "from .connector import reads\n"              # 3
                              "import lamp.connector.reads\n"               # 4
                              "from lamp.connector.reads import state\n",   # 5
        }), [("lamp/plugin.py", n) for n in (3, 4, 5)])

    def test_any_importlib_or_dunder_import_is_an_error_where_the_hub_loads_code(self):
        """Whatever the target, even the standard library: plain imports only in those three files."""
        self.assertEqual(self.check({
            "lamp/connector/contract.py": "import importlib\n"                                # 1
                                          "importlib.import_module('json')\n"                 # 2
                                          "__import__('json')\n"                              # 3
                                          "import importlib.util as u\n"                      # 4
                                          "x = getattr(__builtins__, '__import__')\n"         # 5
                                          "import builtins\nbuiltins.__import__('re')\n",    # 7
            "lamp/plugin.py": "from importlib import import_module\n"                         # 1
                              "import_module('lamp.connector.contract')\n",                   # 2
            "lamp/connector/__init__.py": "def f():\n    import importlib\n",                  # 2 lazy too
            # elsewhere in the connector dynamic imports aren't this check's business
            "lamp/connector/cloud.py": "import importlib\nimportlib.import_module(name)\n",
        }), [("lamp/connector/__init__.py", 2)]
            + [("lamp/connector/contract.py", n) for n in (1, 2, 3, 4, 5, 7)]
            + [("lamp/plugin.py", n) for n in (1, 2)])

    def test_an_aliased_import_module_is_caught(self):
        self.assertEqual(self.check({
            "lamp/plugin.py": "from importlib import import_module as load\n"   # 1
                              "load('lamp.connector.reads')\n"                 # 2
                              "import importlib as il\n"                       # 3
                              "il.import_module('json')\n",                    # 4
        }), [("lamp/plugin.py", n) for n in (1, 2, 3, 4)])

    def test_dunder_import_with_a_fromlist_is_caught(self):
        self.assertEqual(self.check({
            "lamp/connector/contract.py": "m = __import__('lamp.connector', globals(), None, ['client'])\n",
            "lamp/plugin.py": "c = __import__('lamp.connector', fromlist=('client',)).client\n",
        }), [("lamp/connector/contract.py", 1), ("lamp/plugin.py", 1)])

    def test_a_decorator_in_connector_init_cant_reach_vendor_code(self):
        self.assertEqual(self.check({
            "lamp/plugin.py": "from .connector.contract import X\n",
            "lamp/connector/contract.py": "X = 1\n",
            "lamp/connector/__init__.py": "def deco(f):\n"
                                          "    import aiohttp\n"     # 2
                                          "    return f\n"
                                          "@deco\n"
                                          "def g():\n    pass\n",
        }), [("lamp/connector/__init__.py", 2)])

    def test_a_lazy_django_import_in_connector_init_is_caught(self):
        self.assertEqual(self.check({
            "lamp/plugin.py": "from .connector.contract import X\n",
            "lamp/connector/contract.py": "def later():\n    import django\n",       # 2
            "lamp/connector/__init__.py": "def execute(a, c):\n"
                                          "    import django\n"                    # 2
                                          "    from .execute import run\n"         # 3
                                          "    return run(a, c)\n",
        }), [("lamp/connector/__init__.py", 2), ("lamp/connector/__init__.py", 3),
             ("lamp/connector/contract.py", 2)])

    def test_connector_init_is_free_while_plugin_imports_none_of_the_connector(self):
        """The template's connector/__init__.py imports execute; the hub never runs it."""
        self.assertEqual(self.check({
            "lamp/connector/__init__.py": "from .execute import execute\n",
            "lamp/plugin.py": "from bdh_sdk import PluginSpec\nspec = PluginSpec(connector='lamp.connector')\n",
        }), [])
        # a computed dynamic import in plugin.py might load the connector: __init__ is held to the rule
        self.assertLessEqual({("lamp/connector/__init__.py", 1), ("lamp/plugin.py", 1)}, set(self.check({
            "lamp/connector/__init__.py": "from .execute import execute\n",
            "lamp/plugin.py": "import importlib\nmod = importlib.import_module(NAME)\n",
        })))

    def test_connector_init_follows_the_contract_rule(self):
        """plugin.py importing the contract runs connector/__init__.py on the hub too."""
        self.assertEqual(self.check({
            "lamp/plugin.py": "from .connector.contract import X\n",
            "lamp/connector/contract.py": "X = 1\n",
            "lamp/connector/__init__.py": "import logging\nfrom bdh_sdk import appliances\n"
                                          "from .client import Client\n"   # 3
                                          "import aiohttp\n"               # 4
                                          "from django.conf import settings\n",  # 5
            "lamp/connector/client.py": "import aiohttp\n",
        }), [("lamp/connector/__init__.py", n) for n in (3, 4, 5)])

    def test_every_import_counts_in_hub_loaded_files(self):
        """Lazy or eager, every import in connector/__init__.py is the standard library or bdh_sdk."""
        self.assertEqual(self.check({
            "lamp/connector/contract.py": "",
            "lamp/plugin.py": "from .connector import contract\n",
            "lamp/connector/__init__.py":
                "import logging\n"
                "def execute(appliance, cmd):\n"
                "    from .execute import run\n"                 # 3 lazy: still an error
                "    import json\n"
                "    return run(appliance, cmd)\n"
                "class C:\n"
                "    import requests\n"                          # 7
                "lazy = lambda: __import__('json')\n",          # 8
        }), [("lamp/connector/__init__.py", n) for n in (3, 7, 8)])
        # the supported shape: __init__ free of imports, PluginSpec.connector names the execute module
        self.assertEqual(self.check({
            "lamp/connector/contract.py": "from bdh_sdk import appliances\n",
            "lamp/plugin.py": "from .connector.contract import X\n"
                              "SPEC = dict(connector='lamp.connector.execute')\n",
            "lamp/connector/__init__.py": '"""Docs only."""\n',
        }), [])

    def test_the_contract_is_a_module_not_a_package(self):
        found = self.check({
            "lamp/connector/contract/__init__.py": "from .vendor import X\n",
            "lamp/connector/contract/vendor.py": "import aiohttp\n",
            "lamp/plugin.py": "from .connector.contract import X\n",
        })
        self.assertIn(("lamp/connector/contract/__init__.py", 1), found)
        self.assertIn(("lamp/connector/contract/vendor.py", 1), found)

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


# Rule-45 scanner cases at the selector and declaration boundaries. The hub's
# scanner (BlackDiamondHub hub/tests/test_settings_width.py) runs the same list.
# (markup, sets the column's width)
WIDTH_CASES = [
    ("<style>.hst-main { max-width: 1200px }</style>", True),
    ("<style>main.hst-main{max-width:none}</style>", True),
    ("<style>.hst .hst-main,\n.other { max-width: 1560px; }</style>", True),
    ("<style>.hst-main.hst-wide { max-width: 100% }</style>", True),
    ("<style>@media (min-width: 761px) { .x { color: red } .hst-main { max-width: 1400px } }</style>", True),
    ('<style>.hst-main[data-x="a b"] { max-width: 1200px }</style>', True),
    ("<style>.hst-main[data-x='{a, b}'] { max-width: 1200px }</style>", True),
    ("<style>.x > :is(.y, .hst-main) { max-width: 1px }</style>", True),
    ("<style>:where(.hst-wide) { max-width: 1px }</style>", True),
    ("<style>.hst-main:not(.x) { max-width: 1px }</style>", True),
    ("<style>.hst-main { color: red; MAX-WIDTH : 1px !important }</style>", True),
    ("<style>.hst-main { max-inline-size: 1px }</style>", True),
    ('<main class="hst-main" style="max-width: 1400px">', True),
    ("<main style='color: red; max-width:1px' class='x hst-main'>", True),
    ("<main class=hst-main style=max-width:1px>", True),
    ('<main data-x="a > b" class="hst-main hst-wide" style="max-width:1px">', True),
    ("<style>.settings:has(.hst-main) { max-width: 1px }</style>", False),
    ("<style>.other:not(.hst-main) { max-width: 1px }</style>", False),
    ("<style>.hst-main .vd-tbl td { max-width: 280px }</style>", False),
    ("<style>.hst-main > p, .hst-wide .note { max-width: 900px }</style>", False),
    ("<style>.hst-main-x { max-width: 10px }</style>", False),
    ("<style>.hst-main { --max-width: 10px; min-width: 0 }</style>", False),
    ('<style>.hst-main { content: "max-width: 1px; x" }</style>', False),
    ("<style>.hst-main::before { max-width: 1px }</style>", False),
    ('<style>[data-x=".hst-main"] { max-width: 1px }</style>', False),
    ("<style>/* .hst-main { max-width: 1px } */</style>", False),
    ('<main class="hst-main" data-style="max-width:1px">', False),
    ('<div data-class="hst-main" style="max-width:1px">', False),
    ('<main class="hst-main" style="--max-width:1px">', False),
    ('<main class="hst-mainx" style="max-width:1px">', False),
    ('<main class="hst-main" title="style=max-width:1px">', False),
    # A comment is nothing: inside a selector it doesn't make a descendant.
    ("<style>.hst-main/* c */.page { max-width: 1200px; }</style>", True),
    ("<style>.hst-main/* a\nb */.page { max-width: 1px }</style>", True),
    ("<style>.hst-main { max-width/* x */: 1px }</style>", True),
    ("<style>.hst-main /* c */ .page { max-width: 1px }</style>", False),
    # CSS nesting: the parent's own declarations, before or after a nested
    # rule, and nested rules that resolve to the column through &.
    ("<style>.hst-main { max-width: 1200px; & > p { color: red; } }</style>", True),
    ("<style>.hst-main { & > p { color: red } max-width: 1px }</style>", True),
    ("<style>.hst-main { @media (min-width: 761px) { max-width: 1px } }</style>", True),
    ("<style>.page { & .hst-main { max-width: 1px } }</style>", True),
    ("<style>.hst-main { &.hst-wide { max-width: 1px } }</style>", True),
    ("<style>.a, .b { .hst-main { max-width: 1px } }</style>", True),
    ("<style>.hst-main { & > p { max-width: 900px } }</style>", False),
    ("<style>.hst-main { p { max-width: 900px } }</style>", False),
    ("<style>.hst-main { &::before { max-width: 1px } }</style>", False),
    # CSS 2's one-colon pseudo-elements are pseudo-elements; a pseudo-class
    # is still the column.
    ("<style>.hst-main:before { max-width: 1px }</style>", False),
    ("<style>.hst-main:AFTER { max-width: 1px }</style>", False),
    ("<style>.hst-main:first-line, .hst-main:first-letter { max-width: 1px }</style>", False),
    ("<style>.hst-main { &:before { max-width: 1px } }</style>", False),
    ("<style>.hst-main:hover { max-width: 1px }</style>", True),
    ("<style>.hst-main:first-child { max-width: 1px }</style>", True),
]


class WidthOverrideTests(unittest.TestCase):
    """UI rule 45: settings pages take the layout's two widths and never set their own."""

    def check(self, files):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                p = Path(d, name)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
            return [(rel, n) for rel, n, _ in lint.width_overrides(d)]

    def test_finds_the_overrides_apps_have_shipped(self):
        # As cameras (popups 1200), gemstone (none) and the hub's Display page (1560) did.
        found = self.check({
            "cameras/templates/cameras/settings_popups.html":
                "{% extends 'hub_settings/_layout.html' %}\n{% block section %}\n<style>\n"
                "  .pp-grid { display: grid; }\n  .hst-main { max-width: 1200px; }\n</style>\n{% endblock %}\n",
            "gemstone/templates/gemstone/settings.html":
                "{% block extra_head %}<style>main.hst-main{max-width:none}</style>{% endblock %}\n",
            "display/templates/display/settings.html":
                "<style>\n  .x { color: red; }\n  .hst .hst-main,\n  .other {\n    max-width: 1560px;\n  }\n</style>\n",
            "app/static/app/settings.css": "@media (min-width: 761px) {\n  .hst-main.hst-wide { max-width: 100%; }\n}\n",
            "app/templates/app/inline.html": '<main class="hst-main" style="max-width: 1400px">\n',
        })
        self.assertEqual(found, [
            ("app/static/app/settings.css", 2),
            ("app/templates/app/inline.html", 1),
            ("cameras/templates/cameras/settings_popups.html", 5),
            ("display/templates/display/settings.html", 5),
            ("gemstone/templates/gemstone/settings.html", 1),
        ])

    def test_allows_the_wide_block_and_widths_inside_the_column(self):
        self.assertEqual(self.check({
            "app/templates/app/clips.html":
                "{% extends 'hub_settings/_layout.html' %}\n{% block hst_main_class %} hst-wide{% endblock %}\n"
                "{% block section %}<style>\n  .hst-main .vd-tbl td { max-width: 280px; }\n"
                "  .hst-wide .note, .hst-main > p { max-width: 900px; }\n  .hst-main-x { max-width: 10px; }\n"
                "  /* .hst-main { max-width: 1200px; } */\n  .hst-main { padding: 0; }\n</style>\n"
                "<!-- <style>.hst-main{max-width:1px}</style> -->{% endblock %}\n",
            "app/static/app/app.js": "document.querySelector('.hst-main').style.color = 'red'; // max-width:\n",
            "app/tests/fixture.html": "<style>.hst-main { max-width: 1px; }</style>\n",
            "app/static/vendor/lib.css": ".hst-main { max-width: 1px; }\n",
        }), [])

    def test_selector_and_declaration_boundaries(self):
        for text, flagged in WIDTH_CASES:
            with self.subTest(text=text):
                self.assertEqual(bool(self.check({"app/templates/app/page.html": text + "\n"})), flagged)
                if text.startswith("<style>"):
                    css = text[len("<style>"):-len("</style>")]
                    self.assertEqual(bool(self.check({"app/static/app/page.css": css + "\n"})), flagged)

    def test_line_numbers_count_lines_inside_comments(self):
        self.assertEqual(self.check({"app/static/app/page.css":
                                     "/* one\n   two\n*/\n.hst-main {\n  & p { color: red; }\n  max-width: 1px;\n}\n"}),
                         [("app/static/app/page.css", 6)])

    def test_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "s.html").write_text("<style>.hst-main { max-width: 1200px }</style>\n")
            self.assertEqual(lint.main([d]), 1)
            Path(d, "s.html").write_text("{% block hst_main_class %} hst-wide{% endblock %}\n")
            self.assertEqual(lint.main([d]), 0)

    def test_the_sdk_layout_is_the_only_place_that_sets_it(self):
        # The SDK's own pages and fixtures, minus the layout that owns the widths.
        root = Path(__file__).resolve().parents[1] / "bdh_sdk"
        found = [f for f in lint.width_overrides(root) if not f[0].endswith("hub_settings/_layout.html")]
        self.assertEqual(found, [])
        layout = [n for rel, n, _ in lint.width_overrides(root) if rel.endswith("hub_settings/_layout.html")]
        self.assertEqual(len(layout), 2, "the layout's default and wide widths")


if __name__ == "__main__":
    unittest.main()
