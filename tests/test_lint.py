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
