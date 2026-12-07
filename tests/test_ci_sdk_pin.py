"""app-ci.yml's choice of hub commit and bdh-sdk.

The helper's source lives in the workflow (so it matches the workflow ref an
app calls); these tests run that same source. They exist because app-ci once
defaulted sdk_ref to v0 and installed it over the hub's pin: when hub main
moved to a newer SDK, every app on the defaults failed with an ImportError.
They also hold the rules that followed: every job uses the commits the sdk
job resolved once, and a hub pin app-ci can't read fails instead of being
taken for "no pin".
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
REPO = "https://github.com/blackdiamondhub/bdh-sdk"

# The hub's real requirements.txt line format (BlackDiamondHub, release wheel URL).
HUB_LINE = ("bdh-sdk @ https://github.com/blackdiamondhub/bdh-sdk/releases/download/"
            "v0.65.0b3/bdh_sdk-0.65.0b3-py3-none-any.whl")
HASH = "#sha256=6e67877d45cb13530ee944606f6d3c8451d0c304c938585ca1a9ac9d1652fcb8"
STABLE_SHA = "a" * 40
REF_SHA = "b" * 40


def fake_resolve(ref):
    return {"v0": STABLE_SHA}.get(ref, REF_SHA)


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


def jobs(text):
    """{job name: its text} for the workflow's jobs: section."""
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"(?m)^  ([\w-]+):\n", body)
    return dict(zip(parts[1::2], parts[2::2]))


class HubPinTests(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_every_supported_form_gives_its_version(self):
        for line, version in (
            (HUB_LINE, "0.65.0b3"),
            (HUB_LINE + HASH, "0.65.0b3"),
            ("bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@v0.64.1", "0.64.1"),
            ("bdh-sdk==0.66.0b1", "0.66.0b1"),
            ("bdh_sdk == 0.64.0", "0.64.0"),
        ):
            with self.subTest(line=line):
                self.assertEqual(self.m.hub_pin(requirements(line)), (line, version))

    def test_comments_and_lookalikes_are_not_the_pin(self):
        text = requirements("# bdh-sdk==0.1.0", "bdh-sdk-extras==9.9", "  " + HUB_LINE + "  # the SDK")
        self.assertEqual(self.m.hub_pin(text), (HUB_LINE, "0.65.0b3"))

    def test_no_bdh_sdk_line_is_no_pin(self):
        self.assertEqual(self.m.hub_pin(requirements()), (None, None))
        self.assertEqual(self.m.hub_pin(requirements("# bdh-sdk==0.1.0", "bdh-sdk-extras==9.9")),
                         (None, None))

    def test_every_other_form_fails_clearly(self):
        # Each of these would once have been read as a pin with no version
        # (unchecked) or as no pin at all (v0 installed over it).
        cases = {
            "marker": ("bdh_sdk == 0.64.0 ; python_version >= '3.12'",),
            "moving VCS tag": ("bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@v0",),
            "VCS branch": ("bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@main",),
            "VCS commit": ("bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@" + "c" * 40,),
            "VCS egg": ("git+https://github.com/blackdiamondhub/bdh-sdk@v0.65.0b3#egg=bdh_sdk",),
            "editable": ("-e git+https://github.com/blackdiamondhub/bdh-sdk@v0.65.0b3#egg=bdh-sdk",),
            "range": ("bdh-sdk>=0.65.0b3",),
            "extras": ("bdh-sdk[dev]==0.65.0b3",),
            "other wheel host": ("bdh-sdk @ https://example.com/bdh_sdk-0.65.0b3-py3-none-any.whl",),
            "wheel version mismatch": (HUB_LINE.replace("download/v0.65.0b3", "download/v0.65.0b4"),),
            "--hash on the line": ("bdh-sdk==0.65.0b3 --hash=sha256:" + "d" * 64,),
            "--hash continuation": ("bdh-sdk==0.65.0b3 \\", "    --hash=sha256:" + "d" * 64),
            "continuation": ("bdh-sdk @ \\", "    " + HUB_LINE.split(" @ ")[1]),
            "two pins": (HUB_LINE, "bdh-sdk==0.64.0"),
            "-r include": ("-r requirements-sdk.txt",),
            "--requirement include": ("--requirement=requirements-sdk.txt",),
            "-c constraints": ("-c constraints.txt", HUB_LINE),
        }
        for name, lines in cases.items():
            with self.subTest(name):
                with self.assertRaises(self.m.PinError) as ctx:
                    self.m.hub_pin(requirements(*lines))
                message = str(ctx.exception)
                self.assertIn("the hub's", message)
                self.assertTrue("bdh-sdk" in message, message)

    def test_rejected_pin_fails_the_plan_even_with_an_explicit_ref(self):
        for ref in ("", "v0", "v0.66.0b1"):
            with self.subTest(ref=ref), self.assertRaises(self.m.PinError):
                self.m.plan(requirements("bdh-sdk>=0.65"), ref, resolve=fake_resolve)


class ResolveTests(unittest.TestCase):
    """Moving refs become one commit, so every job installs the same SDK."""

    LS = "\n".join((
        f"{'1' * 40}\trefs/tags/v0",
        f"{'2' * 40}\trefs/tags/v0^{{}}",
        f"{'3' * 40}\trefs/tags/v0.65.0b4",
        f"{'4' * 40}\trefs/heads/feat/x",
        f"{'5' * 40}\trefs/heads/both",
        f"{'6' * 40}\trefs/tags/both",
        f"{'7' * 40}\trefs/heads/x/v0.65.0b4",
    ))

    def setUp(self):
        self.m = load()

    def test_annotated_tag_resolves_to_its_commit(self):
        self.assertEqual(self.m.pick_sha("v0", self.LS), "2" * 40)

    def test_lightweight_tag_and_branch(self):
        self.assertEqual(self.m.pick_sha("v0.65.0b4", self.LS), "3" * 40)
        self.assertEqual(self.m.pick_sha("feat/x", self.LS), "4" * 40)

    def test_full_sha_is_used_as_is(self):
        self.assertEqual(self.m.pick_sha("e" * 40, ""), "e" * 40)

    def test_unknown_or_ambiguous_ref_fails(self):
        for ref in ("v9.9.9", "x", "both"):
            with self.subTest(ref=ref), self.assertRaises(self.m.PinError):
                self.m.pick_sha(ref, self.LS)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def plan(self, text, ref):
        return self.m.plan(text, ref, resolve=fake_resolve)

    def test_default_installs_exactly_the_hubs_pin(self):
        for empty in ("", "  ", None):
            out = self.plan(requirements(HUB_LINE + HASH), empty)
            self.assertEqual(out["spec"], HUB_LINE + HASH)
            self.assertEqual(out["hub_pin"], "0.65.0b3")
            self.assertEqual(out["sdk_ref"], "")
            self.assertEqual(out["builder_sha"], STABLE_SHA)

    def test_explicit_ref_is_installed_from_its_commit(self):
        out = self.plan(requirements(HUB_LINE), "v0.65.0b4")
        self.assertEqual(out["spec"], f"bdh-sdk @ git+{REPO}@{REF_SHA}")
        self.assertEqual(out["hub_pin"], "0.65.0b3")
        self.assertEqual(out["sdk_ref"], REF_SHA)
        self.assertEqual(out["builder_sha"], REF_SHA)

    def test_hub_without_a_pin_falls_back_to_stables_commit(self):
        for ref in ("", "v0"):
            out = self.plan(requirements(), ref)
            self.assertEqual(out["spec"], f"bdh-sdk @ git+{REPO}@{STABLE_SHA}")
            self.assertEqual(out["hub_pin"], "")
            self.assertEqual(out["sdk_ref"], "")

    def test_no_spec_names_a_moving_git_ref(self):
        for text in (requirements(HUB_LINE), requirements()):
            for ref in ("", "v0", "main", "v0.65.0b4"):
                with self.subTest(ref=ref):
                    spec = self.plan(text, ref)["spec"]
                    if "git+" in spec:
                        self.assertRegex(spec, r"@[0-9a-f]{40}$")


class AliasTests(unittest.TestCase):
    """sdk_ref: v0 is the moving "current stable" alias, so it means the hub's pin.

    Several apps set it explicitly from when v0 was app-ci's default; it must
    behave exactly like the default, not install stable over a newer hub pin.
    """

    def setUp(self):
        self.m = load()

    def test_v0_plans_exactly_like_the_default(self):
        default = self.m.plan(requirements(HUB_LINE), "", resolve=fake_resolve)
        for ref in ("v0", " v0 ", "v0\n"):
            with self.subTest(ref=ref):
                out = self.m.plan(requirements(HUB_LINE), ref, resolve=fake_resolve)
                for key in ("spec", "hub_pin", "sdk_ref", "builder_sha"):
                    self.assertEqual(out[key], default[key], key)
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
                out = self.m.plan(requirements(HUB_LINE), ref, resolve=fake_resolve)
                self.assertEqual(out["sdk_ref"], REF_SHA)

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
        self.assertIsNone(self.m.problem("0.64.0", "", "v0.64.0", "main"))


class CliTests(unittest.TestCase):
    def run_pin(self, tmp, *args):
        script = Path(tmp) / "bdh_sdk_pin.py"
        script.write_text(pin_source())
        return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True)

    def test_unreadable_pin_fails_with_an_annotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "requirements.txt"
            req.write_text(requirements("bdh-sdk>=0.65"))
            run = self.run_pin(tmp, "plan", str(req), "")
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn("::error title=bdh-sdk pin::", run.stderr)
            self.assertEqual(run.stdout, "")

    def test_plan_resolves_against_the_real_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "requirements.txt"
            req.write_text(requirements(HUB_LINE))
            for ref in ("", "v0"):
                run = self.run_pin(tmp, "plan", str(req), ref)
                if run.returncode and "ls-remote" in run.stderr:
                    self.skipTest("no network to resolve v0")
                self.assertEqual(run.returncode, 0, run.stderr)
                lines = run.stdout.splitlines()
                self.assertEqual(lines[:3], [f"spec={HUB_LINE}", "hub_pin=0.65.0b3", "sdk_ref="])
                self.assertRegex(lines[3], r"^builder_sha=[0-9a-f]{40}$")

    def test_check_fails_an_older_explicit_ref(self):
        if not sdk_installed():
            self.skipTest("check reads the installed bdh-sdk (release.yml runs the tests uninstalled)")
        with tempfile.TemporaryDirectory() as tmp:
            run = self.run_pin(tmp, "check", "99.0", "v0.64.0", "main")
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn("::error title=bdh-sdk older than the hub's pin::", run.stderr)


class WorkflowShapeTests(unittest.TestCase):
    """The sdk job resolves hub_ref and sdk_ref once; every other job uses its outputs."""

    def setUp(self):
        self.text = WORKFLOW.read_text()
        self.jobs = jobs(self.text)

    def test_sdk_ref_defaults_to_empty(self):
        block = re.search(r"\n      sdk_ref:\n(.*?)\n      \w", self.text, re.S).group(1)
        self.assertIn('default: ""', block)

    def test_only_the_sdk_job_reads_the_moving_refs(self):
        self.assertIn("sdk", self.jobs)
        for name, job in self.jobs.items():
            if name == "sdk":
                continue
            with self.subTest(job=name):
                self.assertNotIn("inputs.hub_ref", job)
                self.assertNotIn("inputs.sdk_ref", job)
                self.assertNotIn("@v0", job.replace("app-ci.yml@v0", ""))

    def test_every_hub_checkout_uses_the_resolved_sha(self):
        checked = 0
        for name, job in self.jobs.items():
            for step in re.split(r"\n      - ", job):
                if "repository: blackdiamondhub/BlackDiamondHub" not in step:
                    continue
                if name == "sdk":
                    self.assertIn("ref: ${{ inputs.hub_ref }}", step)
                    continue
                checked += 1
                with self.subTest(job=name):
                    self.assertIn("ref: ${{ needs.sdk.outputs.hub_sha }}", step)
        self.assertEqual(checked, 2)  # hub and selenium

    def test_consumers_need_the_sdk_job_and_use_its_outputs(self):
        for name in ("hub", "selenium", "image"):
            with self.subTest(job=name):
                self.assertRegex(self.jobs[name], r"^    needs: sdk\n")
        for name in ("hub", "selenium"):
            with self.subTest(job=name):
                self.assertIn("BDH_SDK_SPEC: ${{ needs.sdk.outputs.spec }}", self.jobs[name])
                self.assertIn('pip install "$BDH_SDK_SPEC"', self.jobs[name])
        self.assertIn("ref: ${{ needs.sdk.outputs.builder_sha }}", self.jobs["image"])
        stack = self.jobs["stack-e2e"]
        self.assertIn("needs: [sdk, image]", stack)
        self.assertIn("sdk_ref: ${{ needs.sdk.outputs.sdk_ref }}", stack)
        # The stack's hub and the rest come from its stack.lock.json, pinned
        # by commit; the workflow itself is pinned by commit too.
        self.assertRegex(stack, r"stack-e2e\.yml@[0-9a-f]{40}\n")

    def test_sdk_job_publishes_the_shas(self):
        sdk = self.jobs["sdk"]
        for out in ("hub_sha", "spec", "sdk_ref", "builder_sha"):
            self.assertIn(f"{out}: ${{{{ steps.pick.outputs.{out} }}}}", sdk)
        self.assertIn('hub_sha=$(git -C hub rev-parse HEAD)', sdk)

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
