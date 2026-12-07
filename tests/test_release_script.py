"""release.sh: publish and verify the release before moving v0; reruns finish the job.

Runs the real script against a local origin repo and a fake `gh` that keeps
releases in a directory. The order matters because apps use app-ci.yml@v0 and
the hub pins the release wheel URL: v0 must never name a version whose wheel
can't be downloaded, and a run that died after tagging must be recoverable.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / ".github" / "scripts"
RELEASE_SH = SCRIPTS / "release.sh"

FAKE_GH = textwrap.dedent('''
    import json, os, shutil, subprocess, sys
    from fnmatch import fnmatch
    from pathlib import Path

    state_path = Path(os.environ["FAKE_GH_STATE"])
    store = Path(os.environ["FAKE_GH_STORE"])
    state = json.loads(state_path.read_text())
    args = sys.argv[1:]
    state["calls"].append(" ".join(args[:2]))

    def save():
        state_path.write_text(json.dumps(state))

    def origin_sha(ref):
        rows = dict(reversed(line.split("\t")) for line in subprocess.run(
            ["git", "ls-remote", "origin", f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}"],
            capture_output=True, text=True, check=True).stdout.splitlines())
        return rows.get(f"refs/tags/{ref}^{{}}") or rows.get(f"refs/tags/{ref}")

    assert args[0] == "release", args
    cmd, tag, rest = args[1], args[2], args[3:]
    releases = state["releases"]
    if cmd == "view":
        save()
        if tag not in releases:
            print("release not found", file=sys.stderr)
            sys.exit(1)
        if "assets" in rest:
            for name in releases[tag]:
                print(name)
        sys.exit(0)
    if cmd in ("create", "upload"):
        if os.environ.get("FAKE_GH_FAIL") == cmd:
            save()
            sys.exit(1)
        if cmd == "create":
            assert "--verify-tag" in rest and origin_sha(tag), "tag not pushed before create"
            assert tag not in releases
            releases[tag] = []
            state["v0_when_published"] = origin_sha("v0")
            state["prerelease"] = "--prerelease" in rest
        files = [a for a in rest if not a.startswith("--") and Path(a).is_file()
                 and not a.endswith(".md")]
        (store / tag).mkdir(parents=True, exist_ok=True)
        for f in files:
            shutil.copy(f, store / tag / Path(f).name)
            if Path(f).name not in releases[tag]:
                releases[tag].append(Path(f).name)
        save()
        sys.exit(0)
    if cmd == "download":
        out = Path(rest[rest.index("--dir") + 1])
        patterns = [rest[i + 1] for i, a in enumerate(rest) if a == "--pattern"]
        for name in releases.get(tag, []):
            if any(fnmatch(name, p) for p in patterns):
                data = (store / tag / name).read_bytes()
                if os.environ.get("FAKE_GH_CORRUPT") == name:
                    data = b"not what was uploaded"
                (out / name).write_bytes(data)
        save()
        sys.exit(0)
    sys.exit(f"fake gh: unsupported {args}")
''')


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def build_dist(dist, version):
    dist.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dist / f"bdh_sdk-{version}-py3-none-any.whl", "w") as z:
        z.writestr("bdh_sdk/__init__.py", f'__version__ = "{version}"\n')
        z.writestr(f"bdh_sdk-{version}.dist-info/METADATA",
                   f"Metadata-Version: 2.1\nName: bdh-sdk\nVersion: {version}\n\n")
    data = f"version = {version}\n".encode()
    with tarfile.open(dist / f"bdh_sdk-{version}.tar.gz", "w:gz") as t:
        info = tarfile.TarInfo(f"bdh_sdk-{version}/PKG-INFO")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))


@unittest.skipIf(os.name == "nt" or not shutil.which("bash") or not shutil.which("git"),
                 "release.sh needs bash and git (runs on Linux CI and builder)")
class ReleaseScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        origin, self.work = self.tmp / "origin.git", self.tmp / "work"
        git(self.tmp, "init", "-q", "--bare", str(origin))
        git(self.tmp, "init", "-q", str(self.work))
        git(self.work, "config", "user.name", "t")
        git(self.work, "config", "user.email", "t@example.com")
        git(self.work, "remote", "add", "origin", str(origin))
        self.commits = {}
        for version in ("0.63.0", "0.64.0", "0.64.1", "0.65.0b3", "0.63.2"):
            (self.work / "v.txt").write_text(version)
            git(self.work, "add", "v.txt")
            git(self.work, "commit", "-q", "-m", version)
            self.commits[version] = git(self.work, "rev-parse", "HEAD")
        for version in ("0.63.0", "0.64.0"):
            git(self.work, "tag", "-a", f"v{version}", "-m", version, self.commits[version])
        git(self.work, "tag", "-a", "v0", "-m", "0.64.0", self.commits["0.64.0"])
        git(self.work, "push", "-q", "origin", "HEAD:refs/heads/main", "--tags")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "fake_gh.py").write_text(FAKE_GH)
        gh = bin_dir / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir / "fake_gh.py"}" "$@"\n')
        gh.chmod(0o755)
        self.state = self.tmp / "gh.json"
        self.store = self.tmp / "store"
        self.state.write_text(json.dumps({"releases": {"v0.63.0": [], "v0.64.0": []}, "calls": []}))
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def run_release(self, version, checkout=None, build=True, **env):
        git(self.work, "checkout", "-q", checkout or self.commits[version])
        dist = self.tmp / "dist"
        shutil.rmtree(dist, ignore_errors=True)
        if build:
            build_dist(dist, version)
        prerelease = "true" if "b" in version else "false"
        run = subprocess.run(["bash", str(RELEASE_SH)], cwd=self.work, capture_output=True, text=True,
                             env={**os.environ, "PATH": self.path, "VERSION": version, "TAG": f"v{version}",
                                  "MAJOR": "v0", "PRERELEASE": prerelease, "DIST": str(dist),
                                  "SCRIPTS": str(SCRIPTS), "GITHUB_REPOSITORY": "blackdiamondhub/bdh-sdk",
                                  "FAKE_GH_STATE": str(self.state), "FAKE_GH_STORE": str(self.store), **env})
        return run, json.loads(self.state.read_text())

    def origin(self, ref):
        try:
            return git(self.tmp / "origin.git", "rev-parse", "-q", "--verify", f"refs/tags/{ref}^{{commit}}")
        except subprocess.CalledProcessError:
            return None

    def assets(self, state, version):
        return sorted(state["releases"].get(f"v{version}", []))

    def full(self, version):
        return sorted([f"bdh_sdk-{version}-py3-none-any.whl", f"bdh_sdk-{version}.tar.gz"])

    def test_new_stable_publishes_verifies_then_moves_v0(self):
        run, state = self.run_release("0.64.1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.assets(state, "0.64.1"), self.full("0.64.1"))
        self.assertEqual(self.origin("v0.64.1"), self.commits["0.64.1"])
        # v0 was still on 0.64.0 when the release was published...
        self.assertEqual(state["v0_when_published"], self.commits["0.64.0"])
        # ...and moved only after the assets were verified.
        self.assertEqual(self.origin("v0"), self.commits["0.64.1"])
        out = run.stdout
        self.assertLess(out.index("verified"), out.index("moved v0 to v0.64.1"))

    def test_tag_without_a_release_is_finished_on_rerun(self):
        run, state = self.run_release("0.64.1", FAKE_GH_FAIL="create")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.origin("v0.64.1"), self.commits["0.64.1"])
        self.assertEqual(self.origin("v0"), self.commits["0.64.0"], "v0 moved without a release")
        self.assertNotIn("v0.64.1", state["releases"])
        run, state = self.run_release("0.64.1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("tag v0.64.1 exists", run.stdout)
        self.assertEqual(self.assets(state, "0.64.1"), self.full("0.64.1"))
        self.assertEqual(self.origin("v0"), self.commits["0.64.1"])

    def test_release_missing_an_asset_gets_it_then_v0_moves(self):
        run, state = self.run_release("0.64.1", FAKE_GH_FAIL="create")
        state["releases"]["v0.64.1"] = [f"bdh_sdk-0.64.1-py3-none-any.whl"]
        (self.store / "v0.64.1").mkdir(parents=True)
        build_dist(self.store / "v0.64.1", "0.64.1")
        (self.store / "v0.64.1" / "bdh_sdk-0.64.1.tar.gz").unlink()
        self.state.write_text(json.dumps(state))
        run, state = self.run_release("0.64.1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("uploaded bdh_sdk-0.64.1.tar.gz to the existing release", run.stdout)
        self.assertEqual(self.assets(state, "0.64.1"), self.full("0.64.1"))
        self.assertEqual(self.origin("v0"), self.commits["0.64.1"])

    def test_missing_asset_without_a_build_fails_and_leaves_v0(self):
        self.run_release("0.64.1", FAKE_GH_FAIL="create")
        run, _ = self.run_release("0.64.1", build=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("wasn't built", run.stderr)
        self.assertEqual(self.origin("v0"), self.commits["0.64.0"])

    def test_a_bad_published_asset_fails_and_leaves_v0(self):
        for name in ("bdh_sdk-0.64.1-py3-none-any.whl", "bdh_sdk-0.64.1.tar.gz"):
            with self.subTest(name=name):
                self.setUp()
                run, _ = self.run_release("0.64.1", FAKE_GH_CORRUPT=name)
                self.assertNotEqual(run.returncode, 0, run.stdout)
                self.assertIn("::error title=release::", run.stderr)
                self.assertEqual(self.origin("v0"), self.commits["0.64.0"])

    def test_failed_upload_leaves_v0(self):
        self.run_release("0.64.1", FAKE_GH_FAIL="create")
        state = json.loads(self.state.read_text())
        state["releases"]["v0.64.1"] = []
        self.state.write_text(json.dumps(state))
        run, _ = self.run_release("0.64.1", FAKE_GH_FAIL="upload")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.origin("v0"), self.commits["0.64.0"])

    def test_a_finished_release_is_left_alone(self):
        self.run_release("0.64.1")
        state = json.loads(self.state.read_text())
        state["calls"] = []
        self.state.write_text(json.dumps(state))
        run, state = self.run_release("0.64.1", build=False)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("v0 already at v0.64.1", run.stdout)
        self.assertNotIn("release create", state["calls"])
        self.assertNotIn("release upload", state["calls"])

    def test_beta_never_moves_v0(self):
        run, state = self.run_release("0.65.0b3")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertTrue(state["prerelease"])
        self.assertEqual(self.assets(state, "0.65.0b3"), self.full("0.65.0b3"))
        self.assertEqual(self.origin("v0"), self.commits["0.64.0"])

    def test_older_maintenance_release_never_moves_v0_back(self):
        run, state = self.run_release("0.63.2")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.assets(state, "0.63.2"), self.full("0.63.2"))
        self.assertEqual(self.origin("v0"), self.commits["0.64.0"])


class WorkflowTests(unittest.TestCase):
    """release.yml hands publishing and the v0 move to release.sh, in that order."""

    def setUp(self):
        self.text = (ROOT / ".github" / "workflows" / "release.yml").read_text()

    def test_v0_moves_only_inside_release_sh(self):
        self.assertNotIn("git tag -fa", self.text)
        self.assertNotIn("gh release create", self.text)
        self.assertIn('bash "$RUNNER_TEMP/release/release.sh"', self.text)

    def test_an_existing_tag_is_built_from_the_tag(self):
        self.assertIn('git checkout -q "${TAG}^{commit}"', self.text)
        self.assertNotIn("nothing to release", self.text)


if __name__ == "__main__":
    unittest.main()
