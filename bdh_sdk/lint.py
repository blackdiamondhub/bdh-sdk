"""Checks app CI runs over an app's own files.

``python -m bdh_sdk.lint <app checkout>`` exits 1 and lists each problem.

Native dialogs: the hub shows apps in a sandboxed iframe without
``allow-modals``, so the browser silently ignores ``confirm()``, ``alert()`` and
``prompt()``. ``onclick="return confirm(...)"`` then returns false and the
button does nothing at all. Use ``data-bdh-confirm="..."`` on the button,
``bdh.confirm(message)`` (a Promise) or ``bdh.toast(message, 'error')`` from
bdh/embed.js instead. Add ``bdh-lint: allow-dialog`` to a line to skip it.

Settings widths (UI rule 45): a Settings page is 900 px (forms) or, with
``{% block hst_main_class %} hst-wide{% endblock %}``, the wide layout for
table-heavy pages (up to 1864 px). hub_settings/_layout.html owns both; a page
that sets its own ``max-width`` on ``.hst-main`` (a ``<style>`` rule, a .css
file or an inline style) drifts from every other page. Widths on things inside
the column (``.hst-main table``) are fine.

Connector split: in an app with a ``<app>/connector/`` package, the connector is
the only code that talks to the vendor, and it runs without Django.
``connector/`` imports no ``django`` and nothing of the app outside
``connector/``; the rest of the app imports only ``<app>.connector.reads``
from it (a read-only facade), never the client or ``execute``. The one
exceptions: ``<app>/apps.py`` may import ``<app>.connector.worker`` to start
the connector's background work, and ``<app>/plugin.py`` may import
``<app>.connector.contract`` (and nothing else of the connector, not even
``reads``) to declare the app's contract extensions. The hub imports
``plugin.py``, which runs ``connector/contract.py`` and, when plugin.py
imports anything of the connector, ``connector/__init__.py``. Every import in
those two files, anywhere (top level, in a function, lazy or eager), is the
standard library or ``bdh_sdk``, so nothing the hub runs can reach vendor
code. A connector whose ``execute`` lives in a submodule names that module in
``PluginSpec.connector`` (``connector="<app>.connector.write"``) and keeps
``connector/__init__.py`` free of imports. The contract is one module
(``contract.py``), not a package.
In plugin.py, connector/contract.py and connector/__init__.py any use of
``importlib`` (an import, an alias or an attribute) or ``__import__`` is an
error, whatever it loads. Tests are not checked.

Off-host assets: a page loads its stylesheets, scripts and fonts from the app.
An off-host ``<link href>``, ``<script src>`` or CSS ``@import``/``url()`` (``http://``,
``https://`` or ``//``) in a template or .css file is reported, since the page renders
without it while that host or its DNS is down; a warning for now (exit status unchanged)
until the apps that still load from CDNs serve their own copies. The runtime serves Bootstrap and
Font Awesome itself. Add ``bdh-lint: allow-offhost`` to a line to skip it.

This is a lint over the source, not a sandbox: it catches mistakes and keeps
the split visible in review, and code that sets out to hide an import (exec,
getattr chains, sys.modules) can get past it.
"""

import ast
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

SUFFIXES = {".js", ".mjs", ".html", ".htm"}
SKIP_PARTS = {"tests", "test", "node_modules", "vendor", ".git", "tools"}
ALLOW = "bdh-lint: allow-dialog"
# A bare or window./self./top./parent. call; obj.confirm( (e.g. bdh.confirm) is fine.
DIALOG = re.compile(r"(?:\b(?:window|self|top|parent)\s*\.\s*|(?<![\w.$]))(confirm|alert|prompt)\s*\(")
COMMENT = re.compile(r"/\*.*?\*/|<!--.*?-->|(?<![:'\"\\])//[^\n]*", re.S)


def _files(root, suffixes=SUFFIXES):
    root = Path(root)
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True).stdout
        paths = [root / p for p in out.decode().split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        paths = [p for p in root.rglob("*") if p.is_file()]
    for p in sorted(paths):
        rel = p.relative_to(root)
        if p.suffix.lower() in suffixes and not (set(rel.parts[:-1]) & SKIP_PARTS) \
                and not p.name.endswith((".min.js", ".min.css")):
            yield p, rel


def _blank_comments(text):
    """Comments replaced by spaces (newlines kept), so line numbers still match."""
    return COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def native_dialogs(root):
    """[(relative path, line number, dialog name, line text)] for each native dialog call."""
    found = []
    for path, rel in _files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        raw = text.splitlines()
        for n, line in enumerate(_blank_comments(text).splitlines(), 1):
            if ALLOW in raw[n - 1]:
                continue
            for m in DIALOG.finditer(line):
                found.append((str(rel).replace("\\", "/"), n, m.group(1), raw[n - 1].strip()))
    return found


def _imports(tree, module, is_package, nodes=None):
    """(line, absolute name, from_base) for each import in ``tree``.

    ``from m import a`` yields ``m`` with ``from_base`` True (only the names are taken) and then
    ``m.a``, which may be a submodule or an attribute.
    """
    package = module.split(".") if is_package else module.split(".")[:-1]
    for node in ast.walk(tree) if nodes is None else nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, False
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level - 1 > len(package):
                    continue
                base = package[:len(package) - (node.level - 1)]
                target = ".".join(base + ([node.module] if node.module else []))
            else:
                target = node.module or ""
            yield node.lineno, target, True
            for alias in node.names:
                yield node.lineno, f"{target}.{alias.name}" if alias.name != "*" else target, False


DYNAMIC = ("importlib", "__import__")


def _dynamic_uses(tree):
    """Line numbers of every use of importlib or __import__: an import (aliased or not), any later use
    of a name it bound, an attribute (``il.import_module``, ``builtins.__import__``) or the plain
    string (``getattr(builtins, "__import__")``)."""
    lines, bound = set(), set(DYNAMIC)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] == "importlib":
                    lines.add(node.lineno)
                    bound.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] == "importlib" or any(a.name in DYNAMIC for a in node.names):
                lines.add(node.lineno)
                bound.update(a.asname or a.name for a in node.names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in bound:
            lines.add(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr in (*DYNAMIC, "import_module"):
            lines.add(node.lineno)
        elif isinstance(node, ast.Constant) and node.value in (*DYNAMIC, "import_module"):
            lines.add(node.lineno)
    return sorted(lines)


def _within(name, prefix):
    return name == prefix or name.startswith(prefix + ".")


def _hub_loaded(module, pkg, plugin_loads_connector=True):
    """The connector modules the hub runs when it imports plugin.py.

    The contract always (it exists for plugin.py); ``connector/__init__.py`` when
    plugin.py imports anything of the connector (Python runs the package first).
    """
    conn = pkg + ".connector"
    return module == conn + ".contract" or (module == conn and plugin_loads_connector)


def _connector_problem(module, name, from_base, pkg, hub_loaded=None):
    conn = pkg + ".connector"
    if _hub_loaded(module, pkg) if hub_loaded is None else hub_loaded:
        top = name.split(".")[0]
        if top != "bdh_sdk" and top not in sys.stdlib_module_names:
            where = "connector/__init__.py" if module == conn else "connector/contract.py"
            return (f"{where} imports {name}; plugin.py imports it on the hub, "
                    "so it may use only the standard library and bdh_sdk")
        return None
    if _within(module, conn):
        if _within(name, "django"):
            return f"connector/ imports {name}; the connector runs without Django"
        if _within(name, pkg) and not _within(name, conn) and not (from_base and name == pkg):
            return f"connector/ imports {name}; it may use only connector/ and libraries"
        return None
    if module == pkg + ".apps" and _within(name, conn + ".worker"):
        return None  # the AppConfig starts the connector's background work, and nothing else
    if module == pkg + ".plugin":
        # The PluginSpec declares the connector's contract extensions; nothing else of the connector.
        # contract.py is a module, so contract.X is one of its names.
        if not _within(name, conn) or (from_base and name == conn) or _within(name, conn + ".contract"):
            return None
        return f"plugin.py imports {name}; of the connector it may use only {conn}.contract"
    if _within(name, conn) and not _within(name, conn + ".reads") and not (from_base and name == conn):
        return f"imports {name}; outside connector/ use only {conn}.reads"
    return None


def connector_imports(root):
    """[(relative path, line number, problem)] for imports that break the connector split."""
    py = list(_files(root, {".py"}))
    apps = sorted({rel.parts[:-2] for _, rel in py
                   if len(rel.parts) > 2 and rel.parts[-2:] == ("connector", "__init__.py")})
    found = {}
    loads = {}  # app -> whether its plugin.py imports the connector (so the hub runs connector/__init__.py)
    for path, rel in py:
        parts = rel.with_suffix("").parts
        app = next((a for a in apps if parts[:len(a)] == a), None)
        if app is not None and parts == (*app, "plugin"):
            conn = ".".join(app) + ".connector"
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), str(rel))
            except (OSError, UnicodeDecodeError, SyntaxError):
                continue
            module = ".".join(parts)
            names = [n for _, n, _ in _imports(tree, module, False)]
            # a dynamic import might load the connector: assume it does (it is an error anyway)
            loads[app] = bool(_dynamic_uses(tree)) or any(_within(n, conn) for n in names)
    for path, rel in py:
        parts = rel.with_suffix("").parts
        app = next((a for a in apps if parts[:len(a)] == a), None)
        if app is None:
            continue
        is_package = parts[-1] == "__init__"
        module = ".".join(parts[:-1] if is_package else parts)
        pkg = ".".join(app)
        key = str(rel).replace("\\", "/")
        if _within(module, pkg + ".connector.contract") and (is_package or module != pkg + ".connector.contract"):
            found.setdefault((key, 1), "the contract must be the single module connector/contract.py, "
                                       "not a package (plugin.py imports it on the hub)")
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), str(rel))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        # connector/__init__.py and contract.py: every import in the file, lazy or not.
        hub = _hub_loaded(module, pkg, loads.get(app, False))
        imports = list(_imports(tree, module, is_package))
        if module == pkg + ".plugin" or hub:
            for line in _dynamic_uses(tree):
                found.setdefault((key, line), "uses importlib or __import__; plugin.py, connector/contract.py "
                                              "and connector/__init__.py use plain imports only")
        for line, name, from_base in imports:
            problem = _connector_problem(module, name, from_base, pkg, hub)
            if problem:
                # One problem per line: `from .connector.client import x` is one bad import.
                found.setdefault((key, line), problem)
    return sorted((rel, line, problem) for (rel, line), problem in found.items())


CSS_SUFFIXES = {".css", ".html", ".htm"}
# Django template tags hold braces that would break the CSS rule scan below.
TEMPLATE_TAG = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", re.S)
MARKUP_COMMENT = re.compile(r"/\*.*?\*/|<!--.*?-->", re.S)
STYLE_BLOCK = re.compile(r"(<style\b[^>]*>)(.*?)</style>", re.S | re.I)
# A quoted CSS string: its contents are blanked before parsing, so a brace,
# comma, semicolon or space inside one never splits anything.
CSS_STRING = re.compile(r""""(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'""", re.S)
# A CSS comment is nothing at all (`.a/**/.b` is the one compound `.a.b`), so
# it's filled with NULs, which are dropped before a selector or property name
# is read; a markup comment becomes spaces. Either way offsets don't move.
GONE = "\0"
# The four pseudo-elements CSS 2 wrote with one colon.
LEGACY_PSEUDO = re.compile(r"(?<!:):(?:before|after|first-line|first-letter)(?![\w-])", re.I)
HTML_TAG = re.compile(r"""<[a-zA-Z](?:"[^"]*"|'[^']*'|[^'">])*>""")
HTML_ATTR = re.compile(r"""([^\s=/>"']+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+))?""")
CLASS_NAME = re.compile(r"\.(-?[_a-zA-Z][\w-]*)")
PSEUDO_NAME = re.compile(r":([-\w]+)$")
WIDTH_CLASSES = {"hst-main", "hst-wide"}
WIDTH_PROPERTIES = {"max-width", "max-inline-size"}
# Functional pseudo-classes that match the element itself when an argument
# does: `:is(.hst-main)` is the column, `:has(.hst-main)` and `:not(.hst-main)`
# are some other element.
SAME_ELEMENT = {"is", "where", "matches", "-webkit-any", "-moz-any"}


def _blank(pattern, text):
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def _hide_comments(text):
    return MARKUP_COMMENT.sub(
        lambda m: re.sub(r".", GONE, m.group(), flags=re.S) if m.group().startswith("/*")
        else re.sub(r"[^\n]", " ", m.group()), text)


def _blank_strings(css):
    """Strings keep their quotes and lose their contents (newlines kept)."""
    return CSS_STRING.sub(lambda m: m.group()[0] + re.sub(r"[^\n]", " ", m.group()[1:-1]) + m.group()[-1], css)


def _split_top(text, seps):
    """(offset, part) for each piece of ``text`` split at ``seps`` outside () and []."""
    depth, start = 0, 0
    for i, ch in enumerate(text):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(depth - 1, 0)
        elif not depth and ch in seps:
            yield start, text[start:i]
            start = i + 1
    yield start, text[start:]


def _close(text, i):
    """Index of the bracket closing the one at ``i``."""
    depth = 0
    for j in range(i, len(text)):
        if text[j] in "([":
            depth += 1
        elif text[j] in ")]":
            depth -= 1
            if not depth:
                return j
    return len(text)


def _styles_column(selector):
    """True when ``selector`` styles the Settings column itself: its last
    compound names .hst-main or .hst-wide (directly or in :is()/:where()),
    not an element inside it, an ancestor (:has) or another element (:not)."""
    sel, depth, cut = selector.strip(), 0, 0
    for i, ch in enumerate(sel):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(depth - 1, 0)
        elif not depth and (ch.isspace() or ch in ">+~"):
            cut = i + 1
    compound, own, args, i = sel[cut:], [], [], 0
    while i < len(compound):
        ch = compound[i]
        if ch in "([":
            j = _close(compound, i)
            if ch == "(":
                args.append(("".join(own), compound[i + 1:j]))
            i = j + 1
            continue
        own.append(ch)
        i += 1
    own = "".join(own)
    if "::" in own or LEGACY_PSEUDO.search(own):
        return False  # a pseudo-element, not the column
    if WIDTH_CLASSES.intersection(CLASS_NAME.findall(own)):
        return True
    for before, inner in args:
        name = PSEUDO_NAME.search(before)
        if name and name.group(1).lower() in SAME_ELEMENT and any(
                _styles_column(s) for _, s in _split_top(inner, ",")):
            return True
    return False


def _width_declarations(block):
    """Offsets in a declaration block of each max-width (custom properties such
    as --max-width aren't one)."""
    for start, decl in _split_top(block, ";"):
        name, colon, _ = decl.partition(":")
        if colon and name.replace(GONE, "").strip().lower() in WIDTH_PROPERTIES:
            yield start + len(name) - len(name.lstrip(" \t\r\n\f" + GONE))


def _resolve(prelude, parents):
    """The selectors a rule's prelude names. A nested rule is relative to its
    parent: `&` is the parent (as :is() would be), and with no `&` the rule is
    a descendant of it."""
    parts = [p.strip() for _, p in _split_top(prelude, ",")]
    if parents is None:
        return parts
    return [p.replace("&", f":is({parent})") if "&" in p else f"{parent} {p}" for p in parts for parent in parents]


def _declarations(css):
    """(selectors, offset, text) for each declaration in a style sheet, nested
    rules (CSS nesting, at-rules inside a rule) included. A rule's own
    declarations are the ones outside its nested blocks, before or after them.
    selectors is None outside any style rule."""
    stack, start = [None], 0
    for i, ch in enumerate(css):
        if ch == "{":
            prelude, parents = css[start:i].replace(GONE, "").strip(), stack[-1]
            stack.append(parents if prelude.startswith("@") else _resolve(prelude, parents))
            start = i + 1
        elif ch in ";}":
            if stack[-1] is not None:
                yield stack[-1], start, css[start:i]
            if ch == "}" and len(stack) > 1:
                stack.pop()
            start = i + 1


def css_width_overrides(css):
    """Offsets in a style sheet (comments hidden and template tags blanked) of
    each max-width that applies to the Settings column."""
    css = _blank_strings(css)
    for selectors, start, decl in _declarations(css):
        if any(_styles_column(s) for s in selectors):
            for at in _width_declarations(decl):
                yield start + at


def inline_width_overrides(html):
    """Offsets in markup (comments and template tags already blanked) of each
    tag whose class list has hst-main or hst-wide and whose style attribute
    sets a max-width."""
    for tag in HTML_TAG.finditer(html):
        attrs = {}
        for a in HTML_ATTR.finditer(tag.group(), re.match(r"<[a-zA-Z][\w-]*", tag.group()).end()):
            attrs.setdefault(a.group(1).lower(), (a.group(2) or "").strip("\"'"))
        if WIDTH_CLASSES.intersection(attrs.get("class", "").split()) and \
                any(True for _ in _width_declarations(_blank_strings(attrs.get("style", "")))):
            yield tag.start()


def width_overrides(root):
    """[(relative path, line number, line text)] for each page-level width on .hst-main (UI rule 45)."""
    found = []
    for path, rel in _files(root, CSS_SUFFIXES):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        raw = text.splitlines()
        clean = _blank(TEMPLATE_TAG, _hide_comments(text))
        if path.suffix.lower() == ".css":
            sheets = [(0, clean)]
        else:
            sheets = [(m.start(2), m.group(2)) for m in STYLE_BLOCK.finditer(clean)]
        hits = {text.count("\n", 0, offset + at) + 1 for offset, css in sheets for at in css_width_overrides(css)}
        if path.suffix.lower() != ".css":
            hits |= {text.count("\n", 0, at) + 1 for at in inline_width_overrides(clean)}
        found += [(str(rel).replace("\\", "/"), n, raw[n - 1].strip()) for n in sorted(hits)]
    return found


# Off-host assets: an app page loads every stylesheet, script and font from the app itself. Bootstrap
# and Font Awesome came from jsdelivr and cdnjs until a resolver answered NXDOMAIN for
# cdn.jsdelivr.net and pages rendered without Bootstrap; the runtime serves both now (static/vendor).
OFFHOST_SUFFIXES = {".html", ".htm", ".css"}
ALLOW_OFFHOST = "bdh-lint: allow-offhost"
ASSET_TAG = re.compile(r"<(link|script)\b[^>]*>", re.I | re.S)
ASSET_ATTR = re.compile(r"""\b(href|src)\s*=\s*["']?([^"'\s>]+)""", re.I)
DJANGO_COMMENT = re.compile(r"\{#.*?#\}", re.S)
CSS_REF = re.compile(r"""@import\s+(?:url\()?\s*["']?([^"')\s;]+)|url\(\s*["']?([^"')\s]+)""", re.I)


def off_host(url):
    """True for a URL that names another host (``http://x``, ``https://x``, ``//x``)."""
    url = url.strip()
    if url.startswith(("data:", "#", "{")):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return bool(parts.netloc) or parts.scheme in ("http", "https")


def offhost_urls(text, css=False):
    """[(offset, url)] for each off-host ``<link href>``/``<script src>`` (or CSS ``@import``/``url()``)."""
    clean = _hide_comments(_blank(DJANGO_COMMENT, text))
    found = []
    if css:
        found += [(m.start(), m.group(1) or m.group(2)) for m in CSS_REF.finditer(clean)]
    else:
        for tag in ASSET_TAG.finditer(clean):
            a = ASSET_ATTR.search(tag.group())
            if a:
                found.append((tag.start(), a.group(2)))
        for block in STYLE_BLOCK.finditer(clean):
            found += [(block.start(2) + m.start(), m.group(1) or m.group(2)) for m in CSS_REF.finditer(block.group(2))]
    return [(at, url) for at, url in found if off_host(url)]


def offhost_assets(root):
    """[(relative path, line number, url)] for each stylesheet, script or font a page loads from another host."""
    found = []
    for path, rel in _files(root, OFFHOST_SUFFIXES):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        raw = text.splitlines()
        for at, url in offhost_urls(text, css=path.suffix.lower() == ".css"):
            n = text.count("\n", 0, at) + 1
            if ALLOW_OFFHOST not in raw[n - 1]:
                found.append((str(rel).replace("\\", "/"), n, url))
    return found


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    root = argv[0] if argv else "."
    status = 0
    found = native_dialogs(root)
    for rel, n, name, line in found:
        print(f"{rel}:{n}: {name}() is ignored in the hub's sandboxed iframe: {line[:120]}")
    if found:
        print("\nUse data-bdh-confirm=\"...\" on the button, bdh.confirm(message) or bdh.toast(message, 'error') "
              "(bdh/embed.js). See bdh_sdk/lint.py.\n")
        status = 1
    else:
        print("No native dialogs.")
    widths = width_overrides(root)
    for rel, n, line in widths:
        print(f"{rel}:{n}: sets the Settings column's width itself: {line[:120]}")
    if widths:
        print("\nSettings pages have two widths (UI rule 45). Drop the max-width and, for a table-heavy page, "
              "add {% block hst_main_class %} hst-wide{% endblock %}. See bdh_sdk/lint.py.")
        status = 1
    else:
        print("No settings width overrides.")
    remote = offhost_assets(root)
    for rel, n, url in remote:
        print(f"{rel}:{n}: loads from another host: {url[:120]}")
    if remote:
        # A warning for now: several apps' popups and maps still load from CDNs, and app CI runs this lint
        # at v0. It becomes an error once they serve their own copies.
        print("\nWarning: a page loads its stylesheets, scripts and fonts from the app, never a CDN: the runtime "
              "serves Bootstrap and Font Awesome itself ({% static 'vendor/...' %}, see base.html), and anything "
              f"else goes in the app's static/. Add '{ALLOW_OFFHOST}' to a line to skip it. See bdh_sdk/lint.py.")
    else:
        print("No off-host assets.")
    split = connector_imports(root)
    for rel, n, problem in split:
        print(f"{rel}:{n}: {problem}")
    if split:
        print("\nOnly connector/ talks to the vendor, without Django; the rest reads through "
              "connector/reads.py and writes through hub commands. See bdh_sdk/lint.py.")
        status = 1
    return status

if __name__ == "__main__":
    sys.exit(main())
