"""app-release.yml's choice of runtime base for the release's lock and smoke test.

The builder app-release.yml runs (builder/app_artifacts.sh) comes from sdk_ref,
which defaults to v0, the last stable SDK. Builders before 0.65.0b3 ignore
BDH_RUNTIME_CHANNEL and lock on the stable bdh-app-runtime:hub-api-<N>, so a
beta app needing a beta SDK failed with ResolutionImpossible even though the
catalog builds betas on hub-api-<N>-beta (bdh-app-appliances 0.1.0b2). The
workflow now picks the base itself and passes it as app_artifacts.sh's fourth
argument. These tests run the workflow's own selection source and check that
the chosen base reaches the builder, so a pre-release can never be locked on
the stable base again, whatever builder sdk_ref brings.
"""
import importlib.util
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "app-release.yml"
STABLE = "ghcr.io/blackdiamondhub/bdh-app-runtime:hub-api-2"

_spec = importlib.util.spec_from_file_location("release_version", ROOT / "builder" / "release_version.py")
release_version = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_version)


def steps():
    """{step name: its text} for the release job."""
    text = WORKFLOW.read_text()
    parts = re.split(r"(?m)^      - ", text.split("\n    steps:\n", 1)[1])
    out = {}
    for part in parts[1:]:
        first = part.splitlines()[0]
        out[first[len("name: "):].strip() if first.startswith("name: ") else first] = part
    return out


def pick_source():
    lines = WORKFLOW.read_text().splitlines()
    begin = next(i for i, line in enumerate(lines) if line.strip() == "# BEGIN pick_base")
    end = next(i for i, line in enumerate(lines) if line.strip() == "# END pick_base")
    return textwrap.dedent("\n".join(lines[begin:end + 1])) + "\n"


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class PickBaseTests(unittest.TestCase):
    def pick(self, prerelease, channel="auto", hub_api="2"):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "pick.sh"
            script.write_text(pick_source())
            output = Path(tmp) / "output"
            output.write_text("")
            env = {**os.environ, "HUB_API": hub_api, "RUNTIME_CHANNEL": channel,
                   "PRERELEASE": prerelease, "GITHUB_OUTPUT": str(output)}
            proc = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env)
            got = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
            return proc, got.get("base")

    def base_for_version(self, version, **kw):
        info = release_version.release_info(version)
        proc, base = self.pick("true" if info["prerelease"] else "false", **kw)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return base

    def test_pre_releases_never_use_the_stable_base(self):
        for version in ("0.1.0b2", "2.3.0a1", "2.3.0rc1", "1.0.0b18", "0.66.0b2"):
            with self.subTest(version):
                self.assertEqual(self.base_for_version(version), STABLE + "-beta")

    def test_final_versions_use_the_stable_base(self):
        for version in ("1.2.0", "0.64.0", "2.3.0.post1"):
            with self.subTest(version):
                self.assertEqual(self.base_for_version(version), STABLE)

    def test_hub_api_and_explicit_channels(self):
        self.assertEqual(self.base_for_version("1.0.0b1", hub_api="3"),
                         "ghcr.io/blackdiamondhub/bdh-app-runtime:hub-api-3-beta")
        self.assertEqual(self.base_for_version("1.0.0b1", channel="stable"), STABLE)
        self.assertEqual(self.base_for_version("1.0.0", channel="beta"), STABLE + "-beta")

    def test_unknown_input_fails_instead_of_guessing(self):
        for prerelease, channel in (("", "auto"), ("yes", "auto"), ("true", "nightly"), ("false", "")):
            with self.subTest(prerelease=prerelease, channel=channel):
                proc, base = self.pick(prerelease, channel)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertIn("::error title=runtime base::", proc.stdout)
                self.assertIsNone(base)


class WorkflowShapeTests(unittest.TestCase):
    """The picked base is what the builder gets, from the release version."""

    def setUp(self):
        self.steps = steps()

    def test_pick_step_reads_the_release_version_and_inputs(self):
        pick = self.steps["Pick the runtime base"]
        self.assertIn("id: base", pick)
        self.assertIn("PRERELEASE: ${{ steps.version.outputs.prerelease }}", pick)
        self.assertIn("RUNTIME_CHANNEL: ${{ inputs.runtime_channel }}", pick)
        self.assertIn("HUB_API: ${{ inputs.hub_api }}", pick)
        self.assertIn("if: steps.version.outputs.exists == 'false'", pick)

    def test_builder_gets_the_base_as_its_fourth_argument(self):
        names = list(self.steps)
        lock = self.steps["Lock, build and smoke-test the image"]
        self.assertLess(names.index("Pick the runtime base"), names.index("Lock, build and smoke-test the image"))
        self.assertIn("BDH_BASE: ${{ steps.base.outputs.base }}", lock)
        call = re.search(r"app_artifacts\.sh \\\n\s+(.+)", lock).group(1).split()
        self.assertEqual(call, ["dist/*.whl", "pyproject.toml", "release", '"$BDH_BASE"'])
        # Nothing left for an old builder to ignore or a new one to override with.
        self.assertNotIn("BDH_RUNTIME_CHANNEL", lock)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class BuilderHonoursTheArgumentTests(unittest.TestCase):
    """app_artifacts.sh's fourth argument is the base, and it wins over the channel."""

    def run_builder(self, version, base, channel):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        bindir = Path(tmp) / "bin"
        bindir.mkdir()
        log = Path(tmp) / "docker.log"
        fake = bindir / "docker"
        fake.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{log}"\n'
            'case "$*" in\n'
            '  "pull -q "*) exit 0 ;;\n'
            '  "image inspect "*) for a; do last=$a; done; echo "$last@sha256:abc" ;;\n'
            "esac\n")
        fake.chmod(0o755)
        (Path(tmp) / "pyproject.toml").write_text(f'[project]\nname = "x"\nversion = "{version}"\n')
        env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "BDH_BASE_ONLY": "1",
               "BDH_RUNTIME_CHANNEL": channel}
        env.pop("BDH_ALLOW_UNPINNED_BASE", None)
        proc = subprocess.run(["bash", str(ROOT / "builder" / "app_artifacts.sh"), "x.whl",
                               str(Path(tmp) / "pyproject.toml"), str(Path(tmp) / "out"), base],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [line for line in proc.stdout.splitlines() if line.startswith("base: ")][0][6:], log.read_text()

    def test_fourth_argument_is_the_base(self):
        base, log = self.run_builder("0.1.0b2", STABLE + "-beta", "stable")
        self.assertEqual(base, STABLE + "-beta@sha256:abc")
        self.assertNotIn("hub-api-2 ", log.replace("\n", " ") + " ")


if __name__ == "__main__":
    unittest.main()
