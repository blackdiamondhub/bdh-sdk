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
"""

import re
import subprocess
import sys
from pathlib import Path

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


CSS_SUFFIXES = {".css", ".html", ".htm"}
# Django template tags hold braces that would break the CSS rule scan below.
TEMPLATE_TAG = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", re.S)
STYLE_BLOCK = re.compile(r"(<style\b[^>]*>)(.*?)</style>", re.S | re.I)
CSS_RULE = re.compile(r"([^{}]*)\{([^{}]*)\}")
WIDTH_SELECTOR = re.compile(r"\.hst-(?:main|wide)(?![\w-])")
COMBINATOR = re.compile(r"\s*[>+~]\s*|\s+")
MAX_WIDTH = re.compile(r"(?<![\w-])max-width\s*:", re.I)
INLINE = re.compile(r"<[a-z][^>]*>", re.S | re.I)
INLINE_MAIN = re.compile(r"""class\s*=\s*["'][^"']*\bhst-main\b""", re.I)
INLINE_WIDTH = re.compile(r"""style\s*=\s*["'][^"']*max-width\s*:""", re.I)


def _blank(pattern, text):
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def _targets_main(selectors):
    """True when a selector in the list styles the main column itself (its last
    compound names .hst-main or .hst-wide), not something inside it."""
    for sel in selectors.split(","):
        parts = [p for p in COMBINATOR.split(sel.strip()) if p]
        if parts and WIDTH_SELECTOR.search(parts[-1]):
            return True
    return False


def width_overrides(root):
    """[(relative path, line number, line text)] for each page-level width on .hst-main (UI rule 45)."""
    found = []
    for path, rel in _files(root, CSS_SUFFIXES):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        raw = text.splitlines()
        clean = _blank(TEMPLATE_TAG, _blank(re.compile(r"/\*.*?\*/|<!--.*?-->", re.S), text))
        if path.suffix.lower() == ".css":
            sheets = [(0, clean)]
        else:
            sheets = [(m.start(2), m.group(2)) for m in STYLE_BLOCK.finditer(clean)]
        hits = set()
        for offset, css in sheets:
            for rule in CSS_RULE.finditer(css):
                if _targets_main(rule.group(1)) and MAX_WIDTH.search(rule.group(2)):
                    at = offset + rule.start(2) + MAX_WIDTH.search(rule.group(2)).start()
                    hits.add(clean.count("\n", 0, at) + 1)
        if path.suffix.lower() != ".css":
            for tag in INLINE.finditer(clean):
                if INLINE_MAIN.search(tag.group()) and INLINE_WIDTH.search(tag.group()):
                    hits.add(clean.count("\n", 0, tag.start()) + 1)
        found += [(str(rel).replace("\\", "/"), n, raw[n - 1].strip()) for n in sorted(hits)]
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
    return status

if __name__ == "__main__":
    sys.exit(main())
