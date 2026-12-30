"""Check the BlackDiamondHub commit our workflows pin for stack-e2e (bdh-sdk#144).

app-ci.yml and ci.yml call the hub's reusable stack-e2e.yml at a fixed commit.
That commit also fixes the hub's tests/e2e (catalog.py, stack.lock.json), so a
pin left behind a hub fix keeps the old bug in every app's CI: 0.68.0 pinned a
hub commit from before hub#609 and beta-only apps failed stack-e2e.

Offline (always): each workflow in WORKFLOWS calls the hub's stack-e2e.yml, every
hub pin is a full 40-hex SHA, and all pins agree.
Online (GitHub API): the pin is on hub main, and no hub main commit that
touched stack-e2e.yml or tests/e2e/ is missing from it.

Only an outage skips the online part (rate limit, 5xx, network): a warning and
exit 0. A proven finding still fails even if a later lookup is skipped. An
auth/access error with a token is retried anonymously (the hub is public); one
that persists fails, so a broken setup can't stay green.

    python .github/scripts/hub_pin.py [--offline]

Uses GH_TOKEN or GITHUB_TOKEN when set. The log says "online check performed"
or "online check skipped: <reason>".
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
STACK_E2E = ".github/workflows/stack-e2e.yml"
WORKFLOWS = (
    ROOT / ".github" / "workflows" / "app-ci.yml",
    ROOT / ".github" / "workflows" / "ci.yml",
)
# Hub paths whose changes reach callers of stack-e2e.yml.
WATCHED_PATHS = (STACK_E2E, "tests/e2e")
API = "https://api.github.com"

USES_RE = re.compile(
    r"^\s*(?:-\s*)?uses:\s*['\"]?" + re.escape(HUB_REPO) + r"/(\.github/workflows/[^@\s'\"]+)@([^\s'\"#]+)",
    re.IGNORECASE | re.MULTILINE,
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class Skip(Exception):
    """GitHub can't answer right now (rate limit, 5xx, network): skip, don't fail."""


class ApiError(Exception):
    """GitHub answered with an error that isn't an outage: fail."""


def parse_pins(text):
    """[(workflow path, ref)] for every `uses: <hub>/.github/workflows/x.yml@ref`."""
    return [(m.group(1), m.group(2)) for m in USES_RE.finditer(text)]


def offline_problems(pins_by_file):
    """Problems visible without the API. pins_by_file: {name: [(workflow, ref)]}.

    Every file given must call the hub's stack-e2e.yml.
    """
    problems = []
    refs = set()
    for name, pins in pins_by_file.items():
        if not any(workflow == STACK_E2E for workflow, _ in pins):
            problems.append(f"{name}: no `uses: {HUB_REPO}/{STACK_E2E}@<sha>` call")
        for workflow, ref in pins:
            refs.add(ref)
            if not SHA_RE.match(ref):
                problems.append(f"{name}: {workflow}@{ref} is not a full 40-character commit SHA")
    if len(refs) > 1:
        problems.append("hub pins disagree: " + ", ".join(sorted(refs)) + " (move them together)")
    return problems


def online_problems(pin, get):
    """(problems, skips) from the hub's history. get(path) returns parsed JSON,
    or raises Skip (outage) or ApiError (a problem).

    The pin must be an ancestor of (or equal to) hub main, and must contain the
    newest main commit touching each WATCHED_PATHS entry. Each lookup is
    independent: a Skip in one is recorded and never hides another's finding.
    """
    problems, skips = [], []

    try:
        status = get(f"/repos/{HUB_REPO}/compare/main...{pin}")["status"]
        if status not in ("identical", "behind"):
            problems.append(f"hub pin {pin} is not on hub main (compare main...pin: {status})")
            return problems, skips
    except Skip as e:
        skips.append(str(e))
    except ApiError as e:
        problems.append(f"GitHub API error: {e}")

    for path in WATCHED_PATHS:
        try:
            q = urllib.parse.urlencode({"sha": "main", "path": path, "per_page": 1})
            commits = get(f"/repos/{HUB_REPO}/commits?{q}")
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
        except Skip as e:
            skips.append(str(e))
        except ApiError as e:
            problems.append(f"GitHub API error: {e}")
    return problems, skips


def _is_rate_limited(err, body):
    if err.code == 429:
        return True
    if err.code == 403:
        return (err.headers.get("x-ratelimit-remaining") == "0"
                or err.headers.get("retry-after") is not None
                or "rate limit" in body.lower())
    return False


def api_get(token, urlopen=None):
    """get(path) for the GitHub API. See Skip / ApiError for how errors map."""
    opener = urlopen or (lambda req, timeout: urllib.request.urlopen(req, timeout=timeout))

    def once(path, auth):
        req = urllib.request.Request(API + path, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bdh-sdk-hub-pin",
        })
        if auth:
            req.add_header("Authorization", f"Bearer {auth}")
        try:
            with opener(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", "replace") if e.fp else ""
            except (OSError, ValueError):
                body = ""
            if _is_rate_limited(e, body):
                raise Skip(f"rate limited (HTTP {e.code}) on {path}") from None
            if e.code >= 500:
                raise Skip(f"HTTP {e.code} on {path}") from None
            if auth and e.code in (401, 403, 404):
                return once(path, "")  # The hub is public: try anonymously.
            if e.code == 404 and "/compare/" in path:
                return {"status": "missing"}  # Readable repo, unknown commit.
            raise ApiError(f"HTTP {e.code} on {path}" + (" (anonymous)" if token else "")) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise Skip(f"network error on {path}: {e}") from None

    return lambda path: once(path, token)


def main(argv, get=None):
    pins_by_file = {}
    for wf in WORKFLOWS:
        pins_by_file[wf.relative_to(ROOT).as_posix()] = parse_pins(wf.read_text())
    for name, pins in pins_by_file.items():
        for workflow, ref in pins:
            print(f"{name}: {HUB_REPO}/{workflow}@{ref}")
    problems = offline_problems(pins_by_file)
    if problems:
        print("hub pin check: online check not run (offline checks failed)")
    elif "--offline" in argv:
        print("hub pin check: online check not run (--offline)")
    else:
        pin = next(ref for pins in pins_by_file.values() for _, ref in pins)
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        problems, skips = online_problems(pin, get or api_get(token))
        if skips:
            reason = "; ".join(skips)
            what = "skipped" if not problems else "partly skipped (the findings below still fail)"
            print(f"hub pin check: online check {what}: {reason}")
            print(f"::warning title=hub pin check skipped::{reason}")
        elif not problems:
            print(f"hub pin check: online check performed: {pin} is on hub main and has "
                  f"the latest changes to {', '.join(WATCHED_PATHS)}"
                  + ("" if token else " (anonymous)"))
        else:
            print("hub pin check: online check performed")
    for p in problems:
        print(f"::error title=hub pin::{p}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
