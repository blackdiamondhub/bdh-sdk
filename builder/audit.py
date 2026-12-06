#!/usr/bin/env python3
"""Audit an app's locked dependencies (bdh-lock.txt) against OSV.

    python builder/audit.py --lock bdh-lock.txt --app weather --mode warn \
        [--exceptions audit-exceptions.json] [--context pr|release|build|promote]

``builder/audit.sh`` installs the pinned pip-audit (audit-requirements.txt,
``--require-hashes``) and calls this. It runs pip-audit on the exact
``name==version`` pairs in the lock and decides from pip-audit's JSON, never
from its exit code:

- The scan is *usable* only if the JSON parses and lists every locked
  (name, version) pair exactly once, with no ``skip_reason`` and with a
  ``vulns`` list (a package without one wasn't fully scanned). Anything else
  (OSV unreachable, a version pip-audit didn't scan, a malformed lock) is
  reported as "scan failed", separately from "vulnerable".
- A finding is excepted only by a valid entry in the catalog's
  audit-exceptions.json that matches the advisory (id or alias), the app
  (or "*"), the package AND the locked version.
- Exceptions without ``approved_by``, with a bad date, expired, or valid for
  more than 90 days are not honoured and are reported.

Modes: ``warn`` never fails. ``fail`` fails on a non-excepted finding, an
unusable scan, or a bad exception that names this app (or "*"). In the
``pr`` context an unusable scan only warns (OSV outages shouldn't block PRs;
the release, build and promote paths retry instead).

Exit codes: 0 pass (or warn), 1 fail, 2 usage error.
"""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

MAX_EXCEPTION_DAYS = 90
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9.+!_-]+)$")
DIRECT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*) @ (\S+)$")
HASH = re.compile(r"^--hash=sha256:[0-9a-f]{64}$")
COMMENT = re.compile(r"(^|\s)#.*$")
EXCEPTION_KEYS = {"id", "app", "package", "version", "reason", "approved_by", "approved", "expires"}


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


class LockError(Exception):
    pass


def logical_lines(text):
    """[(first line number, text)]: pip's requirement-file line rules, i.e.
    comments (``#`` at the start or after whitespace) removed, then lines
    ending in a backslash joined to the next (pip-compile's layout)."""
    out, buf, start = [], [], None
    for n, raw in enumerate(text.splitlines(), 1):
        line = COMMENT.sub("", raw).rstrip()
        if start is None:
            if not line.strip():
                continue
            start = n
        cont = line.endswith("\\")
        buf.append(line[:-1] if cont else line)
        if not cont:
            out.append((start, " ".join(buf).strip()))
            buf, start = [], None
    if buf and " ".join(buf).strip():
        out.append((start, " ".join(buf).strip()))
    return out


def parse_lock(text):
    """[(name, version, source)] from a bdh-lock.txt or a pip-compile
    ``--generate-hashes`` file; source is "index" or "url"."""
    out = []
    for n, line in logical_lines(text):
        parts = line.split()
        hashes = [p for p in parts if p.startswith("--hash")]
        req = " ".join(p for p in parts if not p.startswith("--hash"))
        if not hashes or not all(HASH.match(h) for h in hashes):
            raise LockError(f"line {n}: missing or malformed --hash")
        m = PIN.match(req)
        if m:
            out.append((canonical(m.group(1)), m.group(2), "index"))
            continue
        m = DIRECT.match(req)
        if m:
            # A wheel pinned by URL: scan the name and version in its file
            # name (OSV then reports on that PyPI release).
            fname = unquote(Path(urlparse(m.group(2)).path).name)
            bits = fname.split("-")
            if not fname.endswith(".whl") or len(bits) < 5:
                raise LockError(f"line {n}: direct URL is not a wheel")
            if canonical(bits[0]) != canonical(m.group(1)):
                raise LockError(f"line {n}: wheel {fname} doesn't match {m.group(1)}")
            out.append((canonical(m.group(1)), bits[1], "url"))
            continue
        raise LockError(f"line {n}: not a pinned requirement")
    names = [n for n, _, _ in out]
    if len(names) != len(set(names)):
        raise LockError("a package is locked twice")
    return out


def check_scan(scan, locked):
    """(findings, error). findings: [{package, version, id, aliases, fix_versions}]."""
    if not isinstance(scan, dict) or not isinstance(scan.get("dependencies"), list):
        return [], "scan output is not pip-audit JSON"
    seen = {}
    for dep in scan["dependencies"]:
        if not isinstance(dep, dict) or not isinstance(dep.get("name"), str):
            return [], "scan output has a malformed dependency"
        key = canonical(dep["name"])
        if dep.get("skip_reason"):
            return [], f"{key} was skipped: {dep['skip_reason']}"
        if key in seen:
            return [], f"{key} appears twice in the scan"
        seen[key] = dep
    findings = []
    for name, version, _ in locked:
        dep = seen.pop(name, None)
        if dep is None:
            return [], f"{name} {version} is missing from the scan"
        if dep.get("version") != version:
            return [], f"{name}: scanned {dep.get('version')}, locked {version}"
        vulns = dep.get("vulns")
        if not isinstance(vulns, list) or not all(isinstance(v, dict) for v in vulns):
            # pip-audit always writes "vulns" for a scanned package ([] when
            # clean): without it the scan is incomplete, never clean.
            return [], f"{name} {version}: the scan has no vulnerability list (incomplete)"
        for v in vulns:
            findings.append({
                "package": name,
                "version": version,
                "id": v.get("id", "?"),
                "aliases": list(v.get("aliases") or []),
                "fix_versions": list(v.get("fix_versions") or []),
            })
    if seen:
        return [], f"scan lists packages not in the lock: {', '.join(sorted(seen))}"
    return findings, None


def _date(value):
    return dt.date.fromisoformat(value) if isinstance(value, str) else None


def load_exceptions(data, today):
    """(valid, problems). Each problem is (entry or None, reason)."""
    if data is None:
        return [], []
    entries = data.get("exceptions") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return [], [(None, "audit-exceptions.json has no exceptions list")]
    valid, problems = [], []
    for e in entries:
        if not isinstance(e, dict):
            problems.append((None, "an exception is not an object"))
            continue
        missing = {"id", "app", "package", "version", "approved_by", "approved", "expires", "reason"} - set(e)
        if missing or set(e) - EXCEPTION_KEYS:
            problems.append((e, "malformed (keys: missing %s, unknown %s)" % (
                sorted(missing) or "none", sorted(set(e) - EXCEPTION_KEYS) or "none")))
            continue
        if not str(e["approved_by"]).strip():
            problems.append((e, "not approved"))
            continue
        try:
            approved, expires = _date(e["approved"]), _date(e["expires"])
        except ValueError:
            approved = expires = None
        if not approved or not expires:
            problems.append((e, "bad approved/expires date"))
            continue
        if (expires - approved).days > MAX_EXCEPTION_DAYS:
            problems.append((e, f"valid for more than {MAX_EXCEPTION_DAYS} days"))
            continue
        if expires < today:
            problems.append((e, f"expired {expires.isoformat()}"))
            continue
        versions = e["version"] if isinstance(e["version"], list) else [e["version"]]
        if not versions or not all(isinstance(v, str) and v and v != "*" for v in versions):
            problems.append((e, "version must name the exact locked version(s)"))
            continue
        valid.append(dict(e, version=versions, package=canonical(e["package"])))
    return valid, problems


def excepted_by(finding, app, exceptions):
    ids = {finding["id"], *finding["aliases"]}
    for e in exceptions:
        if (e["id"] in ids and e["app"] in (app, "*") and e["package"] == finding["package"]
                and finding["version"] in e["version"]):
            return e
    return None


def run_pip_audit(locked, pip_audit):
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp, "requirements.txt")
        req.write_text("".join(f"{n}=={v}\n" for n, v, _ in locked))
        out = Path(tmp, "out.json")
        cmd = [*pip_audit, "-r", str(req), "--no-deps", "--disable-pip",
               "--vulnerability-service", "osv", "--progress-spinner", "off",
               "-f", "json", "-o", str(out)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"pip-audit didn't run: {exc}"
        if not out.exists():
            tail = (proc.stderr or "").strip().splitlines()[-1:] or ["no output"]
            return None, f"pip-audit wrote no report ({tail[0][:200]})"
        try:
            return json.loads(out.read_text()), None
        except ValueError:
            return None, "pip-audit report is not JSON"


def decide(*, mode, context, app, locked, scan, scan_error, exceptions_data, today):
    """The audit result as a dict; ``result["fail"]`` says whether to fail the step."""
    valid, problems = load_exceptions(exceptions_data, today)
    relevant_problems = [(e, why) for e, why in problems
                         if e is None or e.get("app") in (app, "*")]
    findings, error = ([], scan_error) if scan_error else check_scan(scan, locked)
    open_, excepted = [], []
    for f in findings:
        e = excepted_by(f, app, valid)
        (excepted if e else open_).append(dict(f, exception=e and e["reason"]))
    usable = error is None
    status = "scan failed" if not usable else ("vulnerable" if open_ else "clean")
    fail = False
    if mode == "fail":
        fail = bool(open_) or bool(relevant_problems) or (not usable and context != "pr")
    return {
        "app": app, "mode": mode, "context": context, "status": status, "fail": fail,
        "error": error, "packages": len(locked),
        "direct_urls": sorted(n for n, _, s in locked if s == "url"),
        "findings": open_, "excepted": excepted,
        "exception_problems": [{"id": (e or {}).get("id"), "package": (e or {}).get("package"),
                                "problem": why} for e, why in relevant_problems],
    }


def summary_markdown(r):
    lines = [f"### Dependency audit: {r['status']} ({r['mode']} mode)", ""]
    lines.append(f"{r['packages']} locked packages, scanned against OSV.")
    if r["direct_urls"]:
        lines.append("Pinned by URL (scanned by the name and version in the wheel file name): "
                     + ", ".join(r["direct_urls"]) + ".")
    if r["error"]:
        lines += ["", f"**Scan failed:** {r['error']}"]
    if r["findings"]:
        lines += ["", "| Package | Version | Advisory | Fixed in |", "|---|---|---|---|"]
        for f in r["findings"]:
            lines.append(f"| {f['package']} | {f['version']} | {f['id']} | "
                         f"{', '.join(f['fix_versions']) or '-'} |")
    if r["excepted"]:
        lines += ["", "Excepted:"]
        lines += [f"- {f['package']} {f['version']} {f['id']}: {f['exception']}" for f in r["excepted"]]
    if r["exception_problems"]:
        lines += ["", "Exceptions not honoured:"]
        lines += [f"- {p['id'] or '?'} ({p['package'] or '?'}): {p['problem']}" for p in r["exception_problems"]]
    if r["mode"] == "warn" and r["status"] != "clean":
        lines += ["", "Warn mode: this doesn't fail the build yet."]
    return "\n".join(lines) + "\n"


def annotations(r):
    level = "error" if r["fail"] else "warning"
    out = []
    if r["error"]:
        out.append(f"::{level} title=Dependency audit::scan failed: {r['error']}")
    for f in r["findings"]:
        out.append(f"::{level} title=Dependency audit::{f['package']} {f['version']} "
                   f"has {f['id']} (fixed in {', '.join(f['fix_versions']) or 'no release yet'})")
    for p in r["exception_problems"]:
        out.append(f"::{level} title=Dependency audit::exception {p['id'] or '?'} not honoured: {p['problem']}")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--lock", required=True)
    ap.add_argument("--app", required=True)
    ap.add_argument("--mode", choices=["warn", "fail"], default="warn")
    ap.add_argument("--context", choices=["pr", "release", "build", "promote"], default="pr")
    ap.add_argument("--exceptions", help="audit-exceptions.json (missing file = none)")
    ap.add_argument("--scan-json", help="use this pip-audit JSON instead of running pip-audit (tests)")
    ap.add_argument("--pip-audit", default=f"{sys.executable} -m pip_audit")
    ap.add_argument("--today", help="YYYY-MM-DD (tests)")
    ap.add_argument("--json-out", help="write the result here")
    args = ap.parse_args(argv)

    today = dt.date.fromisoformat(args.today) if args.today else dt.datetime.now(dt.timezone.utc).date()
    exceptions_data = None
    if args.exceptions and Path(args.exceptions).exists():
        try:
            exceptions_data = json.loads(Path(args.exceptions).read_text())
        except ValueError:
            exceptions_data = {"exceptions": None}
    scan = scan_error = None
    try:
        locked = parse_lock(Path(args.lock).read_text())
    except (OSError, LockError) as exc:
        locked, scan_error = [], f"lock unreadable: {exc}"
    if scan_error is None and locked:
        if args.scan_json:
            try:
                scan = json.loads(Path(args.scan_json).read_text())
            except (OSError, ValueError) as exc:
                scan_error = f"scan output unreadable: {exc}"
        else:
            scan, scan_error = run_pip_audit(locked, args.pip_audit.split())
    elif scan_error is None:
        scan = {"dependencies": []}  # nothing locked beyond the runtime base

    result = decide(mode=args.mode, context=args.context, app=args.app, locked=locked,
                    scan=scan, scan_error=scan_error, exceptions_data=exceptions_data, today=today)
    for line in annotations(result) if result["status"] != "clean" or result["exception_problems"] else []:
        print(line)
    md = summary_markdown(result)
    print(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(md)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(result, indent=2) + "\n")
    return 1 if result["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
