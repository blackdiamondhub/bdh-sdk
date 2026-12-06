"""Checks app CI runs over an app's own files.

``python -m bdh_sdk.lint <app checkout>`` exits 1 and lists each problem.

Native dialogs: the hub shows apps in a sandboxed iframe without
``allow-modals``, so the browser silently ignores ``confirm()``, ``alert()`` and
``prompt()``. ``onclick="return confirm(...)"`` then returns false and the
button does nothing at all. Use ``data-bdh-confirm="..."`` on the button,
``bdh.confirm(message)`` (a Promise) or ``bdh.toast(message, 'error')`` from
Connector split: in an app with a ``<app>/connector/`` package, the connector is
the only code that talks to the vendor, and it runs without Django.
``connector/`` imports no ``django`` and nothing of the app outside
``connector/``; the rest of the app imports only ``<app>.connector.reads``
from it (a read-only facade), never the client or ``execute``. The one
exception is ``<app>/apps.py``, which may import ``<app>.connector.worker``
to start the connector's background work. Tests are not checked.
"""

import ast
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
                and not p.name.endswith(".min.js"):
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


def _imports(tree, module, is_package):
    """(line, absolute name, from_base) for each import in ``tree``.

    ``from m import a`` yields ``m`` with ``from_base`` True (only the names are taken) and then
    ``m.a``, which may be a submodule or an attribute.
    """
    package = module.split(".") if is_package else module.split(".")[:-1]
    for node in ast.walk(tree):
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


def _within(name, prefix):
    return name == prefix or name.startswith(prefix + ".")


def _connector_problem(module, name, from_base, pkg):
    conn = pkg + ".connector"
    if _within(module, conn):
        if _within(name, "django"):
            return f"connector/ imports {name}; the connector runs without Django"
        if _within(name, pkg) and not _within(name, conn) and not (from_base and name == pkg):
            return f"connector/ imports {name}; it may use only connector/ and libraries"
        return None
    if module == pkg + ".apps" and _within(name, conn + ".worker"):
        return None  # the AppConfig starts the connector's background work, and nothing else
    if _within(name, conn) and not _within(name, conn + ".reads") and not (from_base and name == conn):
        return f"imports {name}; outside connector/ use only {conn}.reads"
    return None


def connector_imports(root):
    """[(relative path, line number, problem)] for imports that break the connector split."""
    py = list(_files(root, {".py"}))
    apps = sorted({rel.parts[:-2] for _, rel in py
                   if len(rel.parts) > 2 and rel.parts[-2:] == ("connector", "__init__.py")})
    found = {}
    for path, rel in py:
        parts = rel.with_suffix("").parts
        app = next((a for a in apps if parts[:len(a)] == a), None)
        if app is None:
            continue
        is_package = parts[-1] == "__init__"
        module = ".".join(parts[:-1] if is_package else parts)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), str(rel))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for line, name, from_base in _imports(tree, module, is_package):
            problem = _connector_problem(module, name, from_base, ".".join(app))
            if problem:
                # One problem per line: `from .connector.client import x` is one bad import.
                found.setdefault((str(rel).replace("\\", "/"), line), problem)
    return sorted((rel, line, problem) for (rel, line), problem in found.items())


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    root = argv[0] if argv else "."
    failed = False
    found = native_dialogs(root)
    for rel, n, name, line in found:
        print(f"{rel}:{n}: {name}() is ignored in the hub's sandboxed iframe: {line[:120]}")
    if found:
        print("\nUse data-bdh-confirm=\"...\" on the button, bdh.confirm(message) or bdh.toast(message, 'error') "
              "(bdh/embed.js). See bdh_sdk/lint.py.")
        failed = True
    else:
        print("No native dialogs.")
    split = connector_imports(root)
    for rel, n, problem in split:
        print(f"{rel}:{n}: {problem}")
    if split:
        print("\nOnly connector/ talks to the vendor, without Django; the rest reads through "
              "connector/reads.py and writes through hub commands. See bdh_sdk/lint.py.")
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
