"""Check the BlackDiamondHub commit our workflows pin for stack-e2e (bdh-sdk#144).

app-ci.yml and ci.yml call the hub's reusable stack-e2e.yml at a fixed commit.
That commit also fixes the hub's tests/e2e (catalog.py, stack.lock.json), so a
pin left behind a hub fix keeps the old bug in every app's CI: 0.68.0 pinned a
hub commit from before hub#609 and beta-only apps failed stack-e2e.

Offline (always): every pin is a full 40-hex SHA and all pins agree.
Online (GitHub API): the pin is on hub main, and no hub main commit that
touched stack-e2e.yml or tests/e2e/ is missing from it. No token, rate limits
or network trouble skip the online part with a warning, never a false failure.

    python .github/scripts/hub_pin.py [--offline]

Uses GH_TOKEN or GITHUB_TOKEN when set; works without one on a public hub.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
HUB_REPO = "blackdiamondhub/BlackDiamondHub"
WORKFLOWS = (
    ROOT / ".github" / "workflows" / "app-ci.yml",
    ROOT / ".github" / "workflows" / "ci.yml",
)
# Hub paths whose changes reach callers of stack-e2e.yml.
WATCHED_PATHS = (".github/workflows/stack-e2e.yml", "tests/e2e")
API = "https://api.github.com"

USES_RE = re.compile(
    r"^\s*(?:-\s*)?uses:\s*['\"]?" + re.escape(HUB_REPO) + r"/(\.github/workflows/[^@\s'\"]+)@([^\s'\"#]+)",
    re.IGNORECASE | re.MULTILINE,
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class Skip(Exception):
    """The API can't answer (no access, rate limit, network): skip, don't fail."""


def parse_pins(text):
    """[(workflow path, ref)] for every `uses: <hub>/.github/workflows/x.yml@ref`."""
    return [(m.group(1), m.group(2)) for m in USES_RE.finditer(text)]


def offline_problems(pins_by_file):
    """Problems visible without the API. pins_by_file: {name: [(workflow, ref)]}."""
    problems = []
    refs = set()
    for name, pins in pins_by_file.items():
        for workflow, ref in pins:
            refs.add(ref)
            if not SHA_RE.match(ref):
                problems.append(f"{name}: {workflow}@{ref} is not a full 40-character commit SHA")
    if len(refs) > 1:
        problems.append("hub pins disagree: " + ", ".join(sorted(refs)) + " (move them together)")
    if not refs:
        problems.append(f"no {HUB_REPO} workflow pin found in " + ", ".join(pins_by_file))
    return problems


def online_problems(pin, get):
    """Problems from the hub's history. get(path) returns parsed JSON or raises Skip.

    The pin must be an ancestor of (or equal to) hub main, and must contain the
    newest main commit touching each WATCHED_PATHS entry.
    """
    problems = []
    # History first: a repo we can't read raises Skip here, before a compare
    # 404 could be mistaken for "the pinned commit doesn't exist".
    latest_by_path = {}
    for path in WATCHED_PATHS:
        q = urllib.parse.urlencode({"sha": "main", "path": path, "per_page": 1})
        latest_by_path[path] = get(f"/repos/{HUB_REPO}/commits?{q}")
    status = get(f"/repos/{HUB_REPO}/compare/main...{pin}")["status"]
    if status not in ("identical", "behind"):
        problems.append(f"hub pin {pin} is not on hub main (compare main...pin: {status})")
        return problems
    for path, commits in latest_by_path.items():
        if not commits:
            continue
        latest = commits[0]["sha"]
        if latest == pin:
            continue
        status = get(f"/repos/{HUB_REPO}/compare/{latest}...{pin}")["status"]
        if status not in ("identical", "ahead"):
            title = commits[0].get("commit", {}).get("message", "").splitlines()[:1]
            problems.append(
                f"hub pin {pin} is behind {latest[:12]} on hub main, which changed {path}"
                + (f" ({title[0]})" if title else "")
                + f". Move the pin to {latest} or later."
            )
    return problems


def api_get(token):
    def get(path):
        req = urllib.request.Request(API + path, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bdh-sdk-hub-pin",
        })
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                left = e.headers.get("x-ratelimit-remaining")
                why = "rate limited" if left == "0" or e.code == 429 else f"HTTP {e.code}"
                raise Skip(f"{why} on {path}" + ("" if token else " (no token)")) from None
            if e.code == 404 and "/compare/" not in path:
                raise Skip(f"HTTP 404 on {path}: no access to {HUB_REPO}?") from None
            if e.code == 404:
                # The repo answered but the commit isn't in it.
                return {"status": "missing"}
            if e.code >= 500:
                raise Skip(f"HTTP {e.code} on {path}") from None
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise Skip(f"network error on {path}: {e}") from None
    return get


def main(argv):
    pins_by_file = {}
    for wf in WORKFLOWS:
        pins_by_file[wf.relative_to(ROOT).as_posix()] = parse_pins(wf.read_text())
    problems = offline_problems(pins_by_file)
    for name, pins in pins_by_file.items():
        for workflow, ref in pins:
            print(f"{name}: {HUB_REPO}/{workflow}@{ref}")
    if not problems and "--offline" not in argv:
        pin = next(ref for pins in pins_by_file.values() for _, ref in pins)
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        try:
            problems = online_problems(pin, api_get(token))
        except Skip as e:
            print(f"::warning title=hub pin check skipped::{e}. Offline checks passed; "
                  "ancestry against hub main not verified.")
            return 0
        if not problems:
            print(f"hub pin {pin} is on hub main and has the latest stack-e2e changes.")
    for p in problems:
        print(f"::error title=hub pin::{p}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
