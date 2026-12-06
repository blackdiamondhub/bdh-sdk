"""The dependency-audit steps of app-ci.yml and app-release.yml, run as written.

Each test pulls the step's ``run:`` script out of the workflow and runs it in
bash (``set -euo pipefail`` included) against a stub audit.sh that exits with
a chosen code, so the workflow path itself is tested, not a copy of it.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = {
    "app-ci.yml": ("pr", "image"),
    "app-release.yml": ("release", "release"),
}
STEP = "- name: Audit locked dependencies"
HAS_BASH = shutil.which("bash") is not None


def step(workflow, name=STEP):
    """(the step's YAML lines, its run: script)."""
    lines = (ROOT / ".github" / "workflows" / workflow).read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == name)
    step_indent = len(lines[start]) - len(lines[start].lstrip())
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) <= step_indent), len(lines))
    block = lines[start:end]
    run = next(i for i, line in enumerate(block) if line.strip() == "run: |")
    indent = len(block[run + 1]) - len(block[run + 1].lstrip())
    script = [line[indent:] for line in block[run + 1:]]
    return block, "\n".join(script) + "\n"


def gate(workflow):
    lines = (ROOT / ".github" / "workflows" / workflow).read_text().splitlines()
    begin = next(i for i, line in enumerate(lines) if line.strip() == "# BEGIN bdh_audit_gate")
    end = next(i for i, line in enumerate(lines) if line.strip() == "# END bdh_audit_gate")
    return [line.strip() for line in lines[begin:end + 1]]


STUB = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$STUB_ARGS"
exit "$STUB_RC"
"""


@unittest.skipUnless(HAS_BASH, "needs bash")
class AuditStepTests(unittest.TestCase):
    def run_step(self, workflow, mode, rc=None, stub=True):
        """(exit code, output, args audit.sh got or None)."""
        _, where = WORKFLOWS[workflow]
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = tmp / "runner"
        art = runner / "image" if where == "image" else tmp / "release"
        art.mkdir(parents=True)
        (art / "bdh-app.json").write_text(json.dumps({"id": "weather"}))
        (art / "bdh-lock.txt").write_text("")
        # The app's own sdk_ref checkout has an audit.sh that must never run.
        sdk = tmp / ".bdh-sdk" / "builder"
        sdk.mkdir(parents=True)
        (sdk / "audit.sh").write_text("#!/usr/bin/env bash\necho WRONG-SCANNER; exit 0\n")
        if stub:
            pinned = tmp / ".bdh-audit" / "builder"
            pinned.mkdir(parents=True)
            (pinned / "audit.sh").write_text(STUB)
        args = tmp / "args"
        env = {**os.environ, "RUNNER_TEMP": str(runner), "AUDIT": mode, "STUB_RC": str(rc or 0),
               "STUB_ARGS": str(args)}
        env.pop("BDH_AUDIT_SDK", None)
        _, script = step(workflow)
        p = subprocess.run(["bash", "-c", script], check=False, cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
        got = args.read_text().split("\n")[:-1] if args.exists() else None
        if got:
            lock = got[0]
            got[0] = os.path.relpath(lock, tmp) if os.path.isabs(lock) else lock
        self.assertNotIn("WRONG-SCANNER", p.stdout)
        return p.returncode, p.stdout + p.stderr, got

    def test_warn_never_fails_whatever_audit_sh_exits_with(self):
        for workflow in WORKFLOWS:
            for rc in (0, 1, 2, 3, 127):
                with self.subTest(workflow=workflow, rc=rc):
                    code, out, args = self.run_step(workflow, "warn", rc)
                    self.assertEqual(code, 0, out)
                    self.assertIsNotNone(args)
                    if rc:
                        self.assertIn(f"audit.sh exited {rc}; not blocking", out)

    def test_fail_fails_on_any_non_zero_exit(self):
        for workflow in WORKFLOWS:
            for rc in (1, 2, 3, 127):
                with self.subTest(workflow=workflow, rc=rc):
                    code, out, _ = self.run_step(workflow, "fail", rc)
                    self.assertNotEqual(code, 0)
                    self.assertIn(f"audit.sh exited {rc} in fail mode", out)
            with self.subTest(workflow=workflow, rc=0):
                self.assertEqual(self.run_step(workflow, "fail", 0)[0], 0)

    def test_the_pinned_scanner_gets_the_lock_app_mode_and_context(self):
        for workflow, (context, where) in WORKFLOWS.items():
            with self.subTest(workflow=workflow):
                _, _, args = self.run_step(workflow, "warn", 0)
                lock = "runner/image/bdh-lock.txt" if where == "image" else "release/bdh-lock.txt"
                self.assertEqual(args, [lock, "weather", "warn", context])

    def test_a_missing_scanner_fails_in_fail_mode_and_warns_otherwise(self):
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                code, out, _ = self.run_step(workflow, "fail", stub=False)
                self.assertNotEqual(code, 0)
                self.assertIn("nothing can audit in fail mode", out)
                code, out, _ = self.run_step(workflow, "warn", stub=False)
                self.assertEqual(code, 0)
                self.assertIn("not audited (warn mode)", out)

    def test_an_unknown_mode_fails(self):
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                code, _, args = self.run_step(workflow, "warning", 0)
                self.assertNotEqual(code, 0)
                self.assertIsNone(args)


class AuditWiringTests(unittest.TestCase):
    def test_both_workflows_share_one_gate(self):
        self.assertEqual(gate("app-ci.yml"), gate("app-release.yml"))

    def test_the_scanner_is_pinned_apart_from_sdk_ref(self):
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                text = (ROOT / ".github" / "workflows" / workflow).read_text()
                self.assertRegex(text, r"      audit_ref:\n(?:        .*\n)*?        default: v0\n")
                self.assertRegex(text, re.compile(
                    r"repository: blackdiamondhub/bdh-sdk\n\s+ref: \$\{\{ inputs\.audit_ref \}\}\n\s+path: \.bdh-audit"))
                _, script = step(workflow)
                self.assertNotIn(".bdh-sdk", script)
                self.assertIn("set -euo pipefail", script)

    def test_release_audits_before_it_attests_or_publishes(self):
        text = (ROOT / ".github" / "workflows" / "app-release.yml").read_text()
        self.assertLess(text.index(STEP), text.index("- name: Attest build provenance"))
        self.assertLess(text.index(STEP), text.index("- name: Tag and create release"))


if __name__ == "__main__":
    unittest.main()
