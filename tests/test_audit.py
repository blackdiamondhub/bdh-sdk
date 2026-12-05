"""builder/audit.py: decides from pip-audit JSON, matching package AND version."""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("bdh_audit", ROOT / "builder" / "audit.py")
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)

H = "--hash=sha256:" + "ab" * 32
TODAY = date(2026, 12, 6)
LOCK = f"# header\nurllib3==1.26.4 {H}\nidna==3.21 {H}\n"
VULN = {"id": "PYSEC-2026-1994", "fix_versions": ["2.6.0"], "aliases": ["CVE-2025-66471", "GHSA-2xpw-w6gg-jr37"]}


def scan(*deps):
    return {"dependencies": list(deps), "fixes": []}


def dep(name, version, *vulns, **extra):
    return {"name": name, "version": version, "vulns": list(vulns), **extra}


def exception(**over):
    e = {"id": "GHSA-2xpw-w6gg-jr37", "app": "weather", "package": "urllib3", "version": "1.26.4",
         "reason": "not reachable", "approved_by": "lead", "approved": "2026-12-01", "expires": "2027-02-01"}
    e.update(over)
    return e


def run(lock=LOCK, result=None, error=None, exceptions=None, mode="fail", context="release", app="weather"):
    locked = audit.parse_lock(lock)
    return audit.decide(mode=mode, context=context, app=app, locked=locked, scan=result,
                        scan_error=error, exceptions_data=exceptions, today=TODAY)


VULNERABLE = scan(dep("urllib3", "1.26.4", VULN), dep("idna", "3.21"))
CLEAN = scan(dep("urllib3", "2.6.0"), dep("idna", "3.21"))
CLEAN_LOCK = f"urllib3==2.6.0 {H}\nidna==3.21 {H}\n"


class ParseLock(unittest.TestCase):
    def test_pins_and_direct_urls(self):
        lock = LOCK + f"my-dep @ https://github.com/o/r/releases/download/v1/my_dep-1.4.0-py3-none-any.whl {H}\n"
        self.assertEqual(audit.parse_lock(lock), [
            ("urllib3", "1.26.4", "index"), ("idna", "3.21", "index"), ("my-dep", "1.4.0", "url")])

    def test_malformed(self):
        for bad in ["urllib3>=1.0 " + H, "urllib3==1.26.4", "urllib3==1.26.4 --hash=sha256:zz",
                    f"x @ https://e.com/x-1.0.tar.gz {H}", f"x @ https://e.com/y-1.0-py3-none-any.whl {H}",
                    f"a==1 {H}\nA==2 {H}"]:
            with self.subTest(bad=bad), self.assertRaises(audit.LockError):
                audit.parse_lock(bad)


class Decide(unittest.TestCase):
    def test_clean(self):
        r = run(CLEAN_LOCK, CLEAN)
        self.assertEqual((r["status"], r["fail"]), ("clean", False))

    def test_vulnerable_fails_in_fail_mode_only(self):
        r = run(result=VULNERABLE)
        self.assertEqual((r["status"], r["fail"]), ("vulnerable", True))
        self.assertEqual(r["findings"][0]["id"], "PYSEC-2026-1994")
        r = run(result=VULNERABLE, mode="warn")
        self.assertEqual((r["status"], r["fail"]), ("vulnerable", False))

    def test_scan_with_wrong_version_is_unusable(self):
        # The scan says it checked a different urllib3 than the one locked.
        r = run(result=scan(dep("urllib3", "2.6.0"), dep("idna", "3.21")))
        self.assertEqual(r["status"], "scan failed")
        self.assertIn("locked 1.26.4", r["error"])
        self.assertTrue(r["fail"])

    def test_missing_skipped_extra_or_duplicate_packages_are_unusable(self):
        for bad in [scan(dep("urllib3", "1.26.4")),
                    scan(dep("urllib3", "1.26.4"), {"name": "idna", "skip_reason": "not on PyPI"}),
                    scan(dep("urllib3", "1.26.4"), dep("idna", "3.21"), dep("six", "1.0")),
                    scan(dep("urllib3", "1.26.4"), dep("idna", "3.21"), dep("IDNA", "3.21")),
                    {"nope": []}, ["x"]]:
            with self.subTest(bad=bad):
                self.assertEqual(run(result=bad)["status"], "scan failed")

    def test_name_normalisation(self):
        lock = f"Zope.Interface==6.0 {H}\n"
        r = run(lock, scan(dep("zope-interface", "6.0")))
        self.assertEqual(r["status"], "clean")

    def test_outage_fails_release_but_only_warns_on_pr(self):
        r = run(error="pip-audit wrote no report (ConnectionError)")
        self.assertEqual((r["status"], r["fail"]), ("scan failed", True))
        r = run(error="pip-audit wrote no report (ConnectionError)", context="pr")
        self.assertEqual((r["status"], r["fail"]), ("scan failed", False))

    def test_valid_exception_matches_alias_package_and_version(self):
        r = run(result=VULNERABLE, exceptions={"exceptions": [exception()]})
        self.assertEqual((r["status"], r["fail"]), ("clean", False))
        self.assertEqual(r["excepted"][0]["exception"], "not reachable")

    def test_exception_for_another_version_is_not_honoured(self):
        r = run(result=VULNERABLE, exceptions={"exceptions": [exception(version="1.26.5")]})
        self.assertEqual((r["status"], r["fail"]), ("vulnerable", True))

    def test_exception_for_another_app_or_package_is_not_honoured(self):
        for e in [exception(app="other"), exception(package="requests"), exception(id="GHSA-xxxx")]:
            with self.subTest(e=e):
                self.assertEqual(run(result=VULNERABLE, exceptions={"exceptions": [e]})["status"], "vulnerable")

    def test_wildcard_app_exception(self):
        r = run(result=VULNERABLE, exceptions={"exceptions": [exception(app="*", version=["1.26.3", "1.26.4"])]})
        self.assertEqual(r["status"], "clean")

    def test_expired_unapproved_too_long_and_malformed_exceptions(self):
        cases = {
            "expired": exception(expires="2026-12-05"),
            "not approved": exception(approved_by=" "),
            "more than 90": exception(approved="2026-01-01", expires="2026-12-31"),
            "bad approved": exception(expires="soon"),
            "malformed": {"id": "X", "app": "weather"},
            "exact locked": exception(version="*"),
        }
        for problem, e in cases.items():
            with self.subTest(problem=problem):
                r = run(result=VULNERABLE, exceptions={"exceptions": [e]})
                self.assertEqual(r["status"], "vulnerable")
                self.assertTrue(r["fail"])
                self.assertIn(problem, r["exception_problems"][0]["problem"])

    def test_bad_exception_for_this_app_fails_even_when_clean(self):
        r = run(CLEAN_LOCK, CLEAN, exceptions={"exceptions": [exception(expires="2026-01-01", approved="2025-12-01")]})
        self.assertEqual(r["status"], "clean")
        self.assertTrue(r["fail"])
        r = run(CLEAN_LOCK, CLEAN, app="other",
                exceptions={"exceptions": [exception(expires="2026-01-01", approved="2025-12-01")]})
        self.assertFalse(r["fail"])

    def test_malformed_exceptions_file(self):
        r = run(CLEAN_LOCK, CLEAN, exceptions={"exceptions": "nope"})
        self.assertTrue(r["fail"])


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def cli(self, lock, result, *extra):
        (self.tmp / "lock").write_text(lock)
        (self.tmp / "scan.json").write_text(json.dumps(result))
        out = self.tmp / "r.json"
        code = audit.main(["--lock", str(self.tmp / "lock"), "--app", "weather", "--scan-json",
                           str(self.tmp / "scan.json"), "--today", "2026-12-06", "--json-out", str(out), *extra])
        return code, json.loads(out.read_text())

    def test_exit_codes(self):
        self.assertEqual(self.cli(LOCK, VULNERABLE, "--mode", "warn")[0], 0)
        self.assertEqual(self.cli(LOCK, VULNERABLE, "--mode", "fail", "--context", "build")[0], 1)
        self.assertEqual(self.cli(CLEAN_LOCK, CLEAN, "--mode", "fail")[0], 0)

    def test_malformed_lock_is_scan_failed(self):
        code, r = self.cli("urllib3>=1\n", CLEAN, "--mode", "fail", "--context", "release")
        self.assertEqual((code, r["status"]), (1, "scan failed"))

    def test_empty_lock_is_clean(self):
        code, r = self.cli("# nothing beyond the base\n", {"dependencies": []}, "--mode", "fail")
        self.assertEqual((code, r["status"]), (0, "clean"))

    def test_missing_exceptions_file_means_none(self):
        code, r = self.cli(LOCK, VULNERABLE, "--mode", "fail", "--exceptions", str(self.tmp / "absent.json"))
        self.assertEqual((code, r["status"]), (1, "vulnerable"))


@unittest.skipUnless(os.environ.get("BDH_AUDIT_LIVE") == "1", "set BDH_AUDIT_LIVE=1 (needs network)")
class Live(unittest.TestCase):
    """Real pip-audit from audit-requirements.txt against OSV (run on builder.mi)."""

    def audit_sh(self, lock, mode="fail"):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "bdh-lock.txt").write_text(lock)
        (tmp / "none.json").write_text('{"exceptions": []}')
        env = dict(os.environ, BDH_AUDIT_EXCEPTIONS=str(tmp / "none.json"), BDH_AUDIT_JSON=str(tmp / "r.json"))
        p = subprocess.run(["bash", str(ROOT / "builder" / "audit.sh"), str(tmp / "bdh-lock.txt"), "weather",
                            mode, "release"], env=env, capture_output=True, text=True)
        return p.returncode, json.loads((tmp / "r.json").read_text()), p.stdout + p.stderr

    def test_known_bad_pin_fails(self):
        code, r, _ = self.audit_sh(LOCK)
        self.assertEqual((code, r["status"]), (1, "vulnerable"))
        self.assertTrue(any(f["package"] == "urllib3" for f in r["findings"]))

    def test_clean_pin_passes(self):
        code, r, out = self.audit_sh(f"idna==3.21 {H}\n")
        self.assertEqual((code, r["status"]), (0, "clean"), out)

    def test_osv_unreachable_is_scan_failed(self):
        # The pinned pip-audit with an unroutable proxy stands in for an OSV outage.
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        subprocess.run(["python3", "-m", "venv", str(tmp / "v")], check=True)
        subprocess.run([str(tmp / "v/bin/pip"), "install", "-q", "--require-hashes", "-r",
                        str(ROOT / "builder" / "audit-requirements.txt")], check=True)
        (tmp / "bdh-lock.txt").write_text(LOCK)
        env = dict(os.environ, HTTPS_PROXY="http://127.0.0.1:9", https_proxy="http://127.0.0.1:9")
        p = subprocess.run([str(tmp / "v/bin/python"), str(ROOT / "builder" / "audit.py"), "--lock",
                            str(tmp / "bdh-lock.txt"), "--app", "weather", "--mode", "fail", "--context", "release",
                            "--pip-audit", f"{tmp}/v/bin/python -m pip_audit", "--json-out", str(tmp / "r.json")],
                           env=env, capture_output=True, text=True, timeout=900)
        r = json.loads((tmp / "r.json").read_text())
        self.assertEqual((p.returncode, r["status"]), (1, "scan failed"), p.stdout)
        p = subprocess.run([str(tmp / "v/bin/python"), str(ROOT / "builder" / "audit.py"), "--lock",
                            str(tmp / "bdh-lock.txt"), "--app", "weather", "--mode", "fail", "--context", "pr",
                            "--pip-audit", f"{tmp}/v/bin/python -m pip_audit"],
                           env=env, capture_output=True, text=True, timeout=900)
        self.assertEqual(p.returncode, 0, "an outage only warns on PR CI")


if __name__ == "__main__":
    unittest.main()
