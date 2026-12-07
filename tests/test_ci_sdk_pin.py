"""app-ci.yml's choice of bdh-sdk: the hub's own pin unless sdk_ref says otherwise.

The helper's source lives in the workflow (so it matches the workflow ref an
app calls); these tests run that same source. They exist because app-ci once
defaulted sdk_ref to v0 and installed it over the hub's pin: when hub main
moved to a newer SDK, every app on the defaults failed with an ImportError.
"""
import re
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "app-ci.yml"
CI = ROOT / ".github" / "workflows" / "ci.yml"

# The hub's real requirements.txt line format (BlackDiamondHub, release wheel URL).
HUB_LINE = ("bdh-sdk @ https://github.com/blackdiamondhub/bdh-sdk/releases/download/"
            "v0.65.0b3/bdh_sdk-0.65.0b3-py3-none-any.whl")


def pin_source():
    lines = WORKFLOW.read_text().splitlines()
    begin = next(i for i, line in enumerate(lines) if line.strip() == "# BEGIN bdh_sdk_pin")
    end = next(i for i, line in enumerate(lines) if line.strip() == "# END bdh_sdk_pin")
    return textwrap.dedent("\n".join(lines[begin:end + 1])) + "\n"


def load():
    module = types.ModuleType("bdh_sdk_pin")
    exec(compile(pin_source(), "bdh_sdk_pin.py", "exec"), module.__dict__)
    return module


def sdk_installed():
    try:
        version("bdh-sdk")
        return True
    except PackageNotFoundError:
        return False


def requirements(*lines):
    return "\n".join(("Django==5.1.4", "# bdh-sdk is pinned below", *lines, "requests==2.32.3")) + "\n"


class HubPinTests(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_every_pin_form_gives_its_version(self):
        for line, version in (
            (HUB_LINE, "0.65.0b3"),
            (HUB_LINE + "#sha256=6e67877d45cb13530ee944606f6d3c8451d0c304c938585ca1a9ac9d1652fcb8", "0.65.0b3"),
            ("bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@v0.64.1", "0.64.1"),
            ("bdh-sdk==0.66.0b1", "0.66.0b1"),
            ("bdh_sdk == 0.64.0 ; python_version >= '3.12'", "0.64.0"),
            ("bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@v0", None),
            ("bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@main", None),
        ):
            with self.subTest(line=line):
                self.assertEqual(self.m.hub_pin(requirements(line)), (line, version))

    def test_comments_and_lookalikes_are_not_the_pin(self):
        text = requirements("# bdh-sdk==0.1.0", "bdh-sdk-extras==9.9", "  " + HUB_LINE + "  # the SDK")
        self.assertEqual(self.m.hub_pin(text), (HUB_LINE, "0.65.0b3"))

    def test_no_pin(self):
        self.assertEqual(self.m.hub_pin(requirements()), (None, None))


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_default_installs_exactly_the_hubs_pin(self):
        for empty in ("", "  ", None):
            out = self.m.plan(requirements(HUB_LINE), empty)
            self.assertEqual(out["spec"], HUB_LINE)
            self.assertEqual(out["hub_pin"], "0.65.0b3")

    def test_explicit_ref_is_installed_from_git(self):
        out = self.m.plan(requirements(HUB_LINE), "v0.65.0b4")
        self.assertEqual(out["spec"], "bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@v0.65.0b4")
        self.assertEqual(out["hub_pin"], "0.65.0b3")

    def test_hub_without_a_pin_falls_back_to_stable(self):
        for ref in ("", "v0"):
            out = self.m.plan(requirements(), ref)
            self.assertEqual(out["spec"], "bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@v0")
            self.assertEqual(out["hub_pin"], "")
            self.assertEqual(out["sdk_ref"], "")


class AliasTests(unittest.TestCase):
    """sdk_ref: v0 is the moving "current stable" alias, so it means the hub's pin.

    Several apps set it explicitly from when v0 was app-ci's default; it must
    behave exactly like the default, not install stable over a newer hub pin.
    """

    def setUp(self):
        self.m = load()

    def test_v0_plans_exactly_like_the_default(self):
        default = self.m.plan(requirements(HUB_LINE), "")
        for ref in ("v0", " v0 ", "v0\n"):
            with self.subTest(ref=ref):
                out = self.m.plan(requirements(HUB_LINE), ref)
                self.assertEqual(out["spec"], default["spec"])
                self.assertEqual(out["hub_pin"], default["hub_pin"])
                self.assertEqual(out["sdk_ref"], "")
                self.assertIn("means the hub's pin", out["note"])

    def test_v0_is_checked_like_the_default(self):
        for installed in ("0.64.0", "0.65.0b3", "0.66.0"):
            with self.subTest(installed=installed):
                self.assertEqual(self.m.problem(installed, "0.65.0b3", "v0", "main"),
                                 self.m.problem(installed, "0.65.0b3", "", "main"))

    def test_only_the_bare_alias_is_special(self):
        for ref in ("v0.64.0", "v0.63.0", "v00", "v0-old", "main"):
            with self.subTest(ref=ref):
                self.assertEqual(self.m.effective_ref(ref), ref)
                self.assertEqual(self.m.plan(requirements(HUB_LINE), ref)["sdk_ref"], ref)

    def test_older_explicit_ref_still_fails(self):
        why = self.m.problem("0.63.0", "0.65.0b3", "v0.63.0", "main")
        self.assertIn("sdk_ref v0.63.0 is bdh-sdk 0.63.0, older than the 0.65.0b3", why)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_explicit_ref_older_than_the_hub_pin_fails_clearly(self):
        why = self.m.problem("0.64.0", "0.65.0b3", "v0.64.0", "main")
        self.assertIn("sdk_ref v0.64.0 is bdh-sdk 0.64.0, older than the 0.65.0b3", why)
        self.assertIn("Remove sdk_ref", why)
        self.assertIn("v0.65.0b3 or newer", why)

    def test_explicit_ref_at_or_above_the_pin_passes(self):
        for installed in ("0.65.0b3", "0.65.0b4", "0.65.0", "0.66.0b1"):
            with self.subTest(installed=installed):
                self.assertIsNone(self.m.problem(installed, "0.65.0b3", "v" + installed, "main"))

    def test_default_must_match_the_pin_exactly(self):
        self.assertIsNone(self.m.problem("0.65.0b3", "0.65.0b3", "", "main"))
        self.assertIn("pins 0.65.0b3", self.m.problem("0.64.0", "0.65.0b3", "", "main"))
        self.assertIn("pins 0.65.0b3", self.m.problem("0.66.0", "0.65.0b3", "", "main"))

    def test_no_known_pin_never_blocks(self):
        self.assertIsNone(self.m.problem("0.64.0", "", "v0", "main"))

    def test_cli_plan_and_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "bdh_sdk_pin.py"
            script.write_text(pin_source())
            req = Path(tmp) / "requirements.txt"
            req.write_text(requirements(HUB_LINE))
            out = subprocess.run([sys.executable, str(script), "plan", str(req), ""],
                                 capture_output=True, text=True, check=True).stdout
            self.assertEqual(out.splitlines(), [f"spec={HUB_LINE}", "hub_pin=0.65.0b3", "sdk_ref="])
            out = subprocess.run([sys.executable, str(script), "plan", str(req), "v0"],
                                 capture_output=True, text=True, check=True).stdout
            self.assertEqual(out.splitlines(), [f"spec={HUB_LINE}", "hub_pin=0.65.0b3", "sdk_ref="])
            if not sdk_installed():
                self.skipTest("check reads the installed bdh-sdk (release.yml runs the tests uninstalled)")
            # check reads the installed bdh-sdk: a pin far above it must fail
            # for an explicit ref, with a GitHub error annotation.
            run = subprocess.run([sys.executable, str(script), "check", "99.0", "v0.64.0", "main"],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn("::error title=bdh-sdk older than the hub's pin::", run.stderr)


class WorkflowShapeTests(unittest.TestCase):
    """Every SDK install goes through the sdk job; the defaults use the hub's pin."""

    def setUp(self):
        self.text = WORKFLOW.read_text()

    def test_sdk_ref_defaults_to_empty(self):
        block = re.search(r"\n      sdk_ref:\n(.*?)\n      \w", self.text, re.S).group(1)
        self.assertIn('default: ""', block)

    def test_no_job_installs_sdk_ref_directly(self):
        self.assertNotIn("bdh-sdk@${{ inputs.sdk_ref }}", self.text)
        self.assertEqual(self.text.count('pip install "$BDH_SDK_SPEC"'), 2)
        self.assertEqual(self.text.count("BDH_SDK_SPEC: ${{ needs.sdk.outputs.spec }}"), 2)

    def test_jobs_that_install_the_sdk_need_the_sdk_job(self):
        for job in ("hub", "selenium"):
            m = re.search(rf"\n  {job}:\n    needs: sdk\n", self.text)
            self.assertIsNotNone(m, job)
        self.assertIn("needs: [sdk, image]", self.text)

    def test_stack_e2e_gets_the_sdk_jobs_ref_so_v0_means_the_pin_there_too(self):
        job = re.search(r"\n  stack-e2e:\n(.*?)(\n  \S|\Z)", self.text, re.S).group(1)
        self.assertIn("sdk_ref: ${{ needs.sdk.outputs.sdk_ref }}", job)
        self.assertNotIn("inputs.sdk_ref", job)
        self.assertIn("sdk_ref: ${{ steps.pick.outputs.sdk_ref }}", self.text)

    def test_ci_runs_app_ci_on_its_defaults(self):
        ci = CI.read_text()
        job = re.search(r"\n  app-ci-defaults:\n(.*?)(\n  \S|\Z)", ci, re.S).group(1)
        self.assertIn("uses: ./.github/workflows/app-ci.yml", job)
        inputs = job.split("    with:\n", 1)[1]
        self.assertIn("scaffold: true", inputs)
        self.assertNotIn("sdk_ref", inputs)
        self.assertNotIn("hub_ref", inputs)


if __name__ == "__main__":
    unittest.main()
