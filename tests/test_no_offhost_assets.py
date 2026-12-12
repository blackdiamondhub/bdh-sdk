"""0.67.1: app pages load every stylesheet, script and font from the app itself.

The runtime's base.html loaded Bootstrap from cdn.jsdelivr.net and Font Awesome from cdnjs. When
cdn.jsdelivr.net answered NXDOMAIN on Mercer Island's resolvers (2026-12-12), pages rendered without
Bootstrap. The runtime now serves the same files (the hub's static/vendor, byte for byte), and
``bdh_sdk.lint`` fails an app template or stylesheet that loads from another host.
"""
import hashlib
import re
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from bdh_sdk import lint

SDK = Path(lint.__file__).resolve().parent
RUNTIME = SDK / "runtime"
VENDOR = RUNTIME / "static" / "vendor"
STATIC_TAG = re.compile(r"""\{%\s*static\s+['"]([^'"]+)['"]\s*%\}""")

# git blob ids of BlackDiamondHub fd1fbd2 static/vendor/ (``git ls-tree -r fd1fbd2 -- static/vendor``).
HUB_VENDOR = {
    "bootstrap-5.3.3/LICENSE": "2a703f5192fe16aeaa55d716ae75fc4978570b5d",
    "bootstrap-5.3.3/bootstrap.bundle.min.js": "04e9185bd638bb11ef576be7b8439f2a7bdcb05e",
    "bootstrap-5.3.3/bootstrap.min.css": "39934146ffdc3af1e17b83657576b2d21f3cbecd",
    "fontawesome-6.0.0-beta3/LICENSE.txt": "684ac30f8968a081348f2d2d9193a2feabda4dca",
    "fontawesome-6.0.0-beta3/css/all.min.css": "26e319df6937d08d9e26cc4dfe5038f2ae473863",
    "fontawesome-6.0.0-beta3/webfonts/fa-brands-400.ttf": "50210eb2a1620ef4c4104c16ee7fac16a2c83987",
    "fontawesome-6.0.0-beta3/webfonts/fa-brands-400.woff2": "0619fc1c747e6278bbd51a30de28b3fcccbd848a",
    "fontawesome-6.0.0-beta3/webfonts/fa-regular-400.ttf": "544d28df79fe7e6757328f7ecddf37a9aac17322",
    "fontawesome-6.0.0-beta3/webfonts/fa-regular-400.woff2": "1f8ddab827030fbc81b7cb4441ec4c9809a48bc1",
    "fontawesome-6.0.0-beta3/webfonts/fa-solid-900.ttf": "476364752c5fa7ad9aa10f471dc955aac3d3cf34",
    "fontawesome-6.0.0-beta3/webfonts/fa-solid-900.woff2": "b421518638bfb4725d72cc0980d8dcaf6074abe7",
    "fontawesome-6.0.0-beta3/webfonts/fa-v4compatibility.ttf": "49cd436cf92cc28645e5a8be4b1973683c95c537",
    "fontawesome-6.0.0-beta3/webfonts/fa-v4compatibility.woff2": "1f2ef7cfabc9cf1d117d7a88f3a63cadbb40cca3",
}


def git_blob(path):
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def sdk_pages():
    """Every template the runtime serves or the scaffolds write: runtime templates and *.html(.tmpl)."""
    for path in sorted(SDK.rglob("*")):
        name = path.name.removesuffix(".tmpl")
        if path.is_file() and Path(name).suffix.lower() in lint.OFFHOST_SUFFIXES and "vendor" not in path.parts:
            yield path, name


class RuntimeServesItsOwnAssets(unittest.TestCase):
    def test_no_sdk_template_or_stylesheet_loads_from_another_host(self):
        pages = list(sdk_pages())
        self.assertIn(RUNTIME / "templates" / "base.html", [p for p, _ in pages])
        for path, name in pages:
            with self.subTest(path=str(path.relative_to(SDK))):
                text = path.read_text(encoding="utf-8")
                self.assertEqual(lint.offhost_urls(text, css=name.lower().endswith(".css")), [])

    def test_base_loads_bootstrap_and_font_awesome_from_the_app(self):
        used = STATIC_TAG.findall((RUNTIME / "templates" / "base.html").read_text(encoding="utf-8"))
        for asset in ("vendor/bootstrap-5.3.3/bootstrap.min.css", "vendor/bootstrap-5.3.3/bootstrap.bundle.min.js",
                      "vendor/fontawesome-6.0.0-beta3/css/all.min.css"):
            self.assertIn(asset, used)

    def test_every_static_file_a_runtime_template_names_exists(self):
        for path in (RUNTIME / "templates").rglob("*.html"):
            for asset in STATIC_TAG.findall(path.read_text(encoding="utf-8")):
                with self.subTest(template=path.name, asset=asset):
                    self.assertTrue((RUNTIME / "static" / asset).is_file())

    def test_vendored_files_are_the_hubs_byte_for_byte(self):
        here = {p.relative_to(VENDOR).as_posix(): git_blob(p) for p in VENDOR.rglob("*") if p.is_file()}
        self.assertEqual(here, HUB_VENDOR)

    def test_font_awesome_fonts_resolve_next_to_its_stylesheet(self):
        css = VENDOR / "fontawesome-6.0.0-beta3" / "css" / "all.min.css"
        refs = {m.group(1) or m.group(2) for m in lint.CSS_REF.finditer(css.read_text(encoding="utf-8"))}
        self.assertTrue(refs)
        for ref in refs:
            with self.subTest(ref=ref):
                self.assertFalse(lint.off_host(ref))
                self.assertTrue((css.parent / ref.split("?")[0].split("#")[0]).resolve().is_file())

    def test_the_wheel_ships_every_vendored_file(self):
        """setuptools package-data globs (``*`` within one path part) match each file under static/vendor."""
        data = tomllib.loads((SDK.parent / "pyproject.toml").read_text(encoding="utf-8"))
        globs = data["tool"]["setuptools"]["package-data"]["bdh_sdk.runtime"]
        pats = [re.compile("".join("[^/]*" if c == "*" else re.escape(c) for c in g.replace("**/", "\0"))
                           .replace("\0", "(?:.*/)?") + r"\Z") for g in globs]
        for p in VENDOR.rglob("*"):
            if p.is_file():
                rel = p.relative_to(RUNTIME).as_posix()
                with self.subTest(file=rel):
                    self.assertTrue(any(pat.match(rel) for pat in pats), globs)


class OffhostLint(unittest.TestCase):
    def lint(self, files):
        with tempfile.TemporaryDirectory() as root:
            for rel, text in files.items():
                path = Path(root, rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            out = StringIO()
            with redirect_stdout(out):
                status = lint.main([root])
            return lint.offhost_assets(root), status, out.getvalue()

    def test_off_host_links_scripts_and_css_are_reported(self):
        found, status, out = self.lint({
            "app/templates/app/page.html":
                '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/x.css">\n'
                "<script defer\n src='//cdnjs.cloudflare.com/x.js'></script>\n"
                "<style>@import url(http://fonts.example/a.css);</style>\n",
            "app/static/app/site.css": 'body { background: url("https://example.com/bg.png"); }\n',
        })
        self.assertEqual(found, [
            ("app/static/app/site.css", 1, "https://example.com/bg.png"),
            ("app/templates/app/page.html", 1, "https://cdn.jsdelivr.net/npm/x.css"),
            ("app/templates/app/page.html", 2, "//cdnjs.cloudflare.com/x.js"),
            ("app/templates/app/page.html", 4, "http://fonts.example/a.css"),
        ])
        # A warning in 0.67.1 (several apps' popups and maps still load from CDNs): listed, exit status 0.
        self.assertEqual(status, 0)
        self.assertIn("loads from another host", out)
        self.assertIn("Warning:", out)
        self.assertNotIn("No off-host assets.", out)

    def test_own_assets_comments_and_the_allow_marker_pass(self):
        found, status, out = self.lint({
            "app/templates/app/page.html":
                "{% load static %}<link rel=\"stylesheet\" href=\"{% static 'app/x.css' %}\">\n"
                '<script src="/static/app/x.js"></script><script>var u = "https://api.example/";</script>\n'
                '<a href="https://example.com/">a link is not an asset</a>\n'
                '<!-- <script src="https://cdn.example/old.js"></script> -->\n'
                '{# <link href="https://cdn.example/old.css"> #}\n'
                '<link href="https://maps.example/tiles.css" rel="stylesheet">  <!-- bdh-lint: allow-offhost -->\n'
                '<img src="https://example.com/photo.jpg">\n',
            "app/static/app/x.css": ".a { background: url(data:image/png;base64,AAAA); } .b { background: url(../i.png); }\n",
        })
        self.assertEqual(found, [])
        self.assertEqual(status, 0)
        self.assertIn("No off-host assets.", out)

    def test_off_host(self):
        for url in ("https://x", "http://x/a.css", "//x/a.js", " HTTPS://X "):
            self.assertTrue(lint.off_host(url), url)
        for url in ("/static/a.css", "a.css", "../webfonts/x.woff2", "data:font/woff2;base64,AA", "#x",
                    "{% static 'a' %}", "{{ hub_origin }}/x.js"):
            self.assertFalse(lint.off_host(url), url)


if __name__ == "__main__":
    unittest.main()
