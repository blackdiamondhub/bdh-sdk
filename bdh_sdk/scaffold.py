"""Generate a runnable hub app from the SDK's tested, packaged starter."""

import argparse
import html
from importlib import resources
import json
import keyword
from pathlib import Path
import re
import sys
import tempfile


def create_app(app_id, destination, *, title=None, occupancy=False):
    """Create a new repo directory; never merge into or overwrite an existing one."""
    if (not isinstance(app_id, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", app_id)
            or keyword.iskeyword(app_id)
            or app_id in sys.stdlib_module_names
            or app_id in {"bdh_sdk", "django", "hub", "hub_settings", "tests", "tests_settings"}):
        raise ValueError("App id must be a non-reserved Python name: 1-40 lowercase letters, digits or underscores.")
    title = title if title is not None else app_id.replace("_", " ").title()
    if (not isinstance(title, str) or not title.strip() or len(title) > 60
            or not title.isprintable()):
        raise ValueError("Title must be 1-60 printable characters.")
    title = title.strip()
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Destination already exists: {destination}")
    replacements = {
        "@@APP_ID@@": app_id,
        "@@APP_TITLE_PY@@": json.dumps(title),
        "@@APP_TITLE_HTML@@": html.escape(title).replace("{", "&#123;").replace("}", "&#125;"),
        "@@APP_TITLE_MD@@": title.replace("\\", "\\\\").replace("`", "\\`").replace("<", "&lt;"),
        "@@OCCUPANCY_SPEC@@": (
            f'    occupancy="{app_id}.occupancy.apply",\n'
            f'    occupancy_status="{app_id}.occupancy.status",\n'
            f'    occupancy_label={json.dumps(title[:40])},\n'
        ) if occupancy else "",
        "@@LIFECYCLE@@": '"always"' if occupancy else '"on_demand"',
        "@@OCCUPANCY_NOTE@@": (
            "Enabled: the example switch is off while away, on while home or preparing. "
            "Replace this policy before connecting real equipment."
        ) if occupancy else (
            "Intentionally not registered. Home/away must be a deliberate product decision, "
            "not a default side effect. Do not stop a pet's feeding schedule when people leave."
        ),
    }
    template = resources.files("bdh_sdk").joinpath("_app_template")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".bdh-starter-", dir=destination.parent) as temp:
        stage = Path(temp) / "app"
        stage.mkdir()

        def copy_tree(source, target):
            for entry in source.iterdir():
                if not occupancy and entry.name in {"occupancy.py.tmpl", "test_occupancy.py.tmpl"}:
                    continue
                name = entry.name.replace("__app__", app_id).removesuffix(".tmpl")
                output = target / name
                if entry.is_dir():
                    output.mkdir()
                    copy_tree(entry, output)
                else:
                    text = entry.read_text(encoding="utf-8")
                    for token, value in replacements.items():
                        text = text.replace(token, value)
                    output.write_text(text, encoding="utf-8", newline="\n")

        copy_tree(template, stage)
        # A concurrent creator is not a reason to merge or overwrite its work.
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"Destination already exists: {destination}")
        stage.rename(destination)
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app_id", help="Permanent plugin id and Python package name.")
    parser.add_argument("destination", type=Path, help="New directory for the app repository.")
    parser.add_argument("--title", help="Human-readable tile title.")
    parser.add_argument("--occupancy", action="store_true", help="Include opt-in home/away/preparing hooks and tests.")
    args = parser.parse_args(argv)
    try:
        destination = create_app(args.app_id, args.destination, title=args.title, occupancy=args.occupancy)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    print(f"Created {destination}\nRead README.md, then run its tests. Publish this app in its own repository.")


if __name__ == "__main__":
    main()
