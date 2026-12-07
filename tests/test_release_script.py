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
    # A fake gh keeping releases like GitHub does: create makes a draft,
    # uploads, then publishes; a draft's assets aren't on the public URL.
    import json, os, shutil, subprocess, sys
    from pathlib import Path

    state_path = Path(os.environ["FAKE_GH_STATE"])
    store = Path(os.environ["FAKE_GH_STORE"])
    public = Path(os.environ["FAKE_GH_PUBLIC"])
    fail = os.environ.get("FAKE_GH_FAIL")
    state = json.loads(state_path.read_text())
    args = sys.argv[1:]
    state["calls"].append(" ".join(args[:2]))

    def save():
        state_path.write_text(json.dumps(state))

    def die():
        save()
        sys.exit(1)

    def origin_sha(ref):
        rows = dict(reversed(line.split("\t")) for line in subprocess.run(
            ["git", "ls-remote", "origin", f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}"],
            capture_output=True, text=True, check=True).stdout.splitlines())
        return rows.get(f"refs/tags/{ref}^{{}}") or rows.get(f"refs/tags/{ref}")

    def sync(tag):
        # What https://github.com/<repo>/releases/download/<tag>/ serves.
        if releases[tag]["draft"]:
            return
        (public / tag).mkdir(parents=True, exist_ok=True)
        for name in releases[tag]["assets"]:
            data = (store / tag / name).read_bytes()
            if os.environ.get("FAKE_GH_CORRUPT") == name:
                data = b"not what was uploaded"
            (public / tag / name).write_bytes(data)

    def publish(tag):
        releases[tag]["draft"] = False
        state["v0_when_published"] = origin_sha("v0")
        sync(tag)

    def upload(tag, rest):
        (store / tag).mkdir(parents=True, exist_ok=True)
        for f in rest:
            if f.startswith("--") or f.endswith(".md") or not Path(f).is_file():
                continue
            shutil.copy(f, store / tag / Path(f).name)
            if Path(f).name not in releases[tag]["assets"]:
                releases[tag]["assets"].append(Path(f).name)

    assert args[0] == "release", args
    cmd, tag, rest = args[1], args[2], args[3:]
    releases = state["releases"]
    if cmd == "view":
        if tag not in releases:
            print("release not found", file=sys.stderr)
            die()
        if "isDraft" in rest:
            print("true" if releases[tag]["draft"] else "false")
        elif "assets" in rest:
            for name in releases[tag]["assets"]:
                print(name)
    elif cmd == "create":
        if fail == "create":
            die()
        assert "--verify-tag" in rest and origin_sha(tag), "tag not pushed before create"
        assert tag not in releases
        releases[tag] = {"assets": [], "draft": True}
        state["prerelease"] = "--prerelease" in rest
        upload(tag, rest)
        if fail == "create-before-publish":
            die()
        publish(tag)
    elif cmd == "upload":
        if fail == "upload":
            die()
        upload(tag, rest)
        sync(tag)
    elif cmd == "edit":
        assert rest == ["--draft=false"], rest
        if fail == "edit":
            die()
        publish(tag)
    else:
        sys.exit(f"fake gh: unsupported {args}")
    save()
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
        self.public = self.tmp / "public"
        self.public.mkdir()
        done = {"assets": [], "draft": False}
        self.state.write_text(json.dumps({"releases": {"v0.63.0": done, "v0.64.0": done}, "calls": []}))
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
                                  "FAKE_GH_STATE": str(self.state), "FAKE_GH_STORE": str(self.store),
                                  "FAKE_GH_PUBLIC": str(self.public),
                                  "DOWNLOAD_BASE": self.public.as_uri(), **env})
        return run, json.loads(self.state.read_text())

    def origin(self, ref):
        try:
            return git(self.tmp / "origin.git", "rev-parse", "-q", "--verify", f"refs/tags/{ref}^{{commit}}")
        except subprocess.CalledProcessError:
            return None

    def assets(self, state, version):
        return sorted(state["releases"].get(f"v{version}", {}).get("assets", []))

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
        state["releases"]["v0.64.1"] = {"assets": ["bdh_sdk-0.64.1-py3-none-any.whl"], "draft": False}
        for where in (self.store, self.public):
            build_dist(where / "v0.64.1", "0.64.1")
            (where / "v0.64.1" / "bdh_sdk-0.64.1.tar.gz").unlink()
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
        state["releases"]["v0.64.1"] = {"assets": [], "draft": False}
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
        self.assertNotIn("release edit", state["calls"])

    def test_a_create_that_died_before_publishing_is_published_on_rerun(self):
        # gh release create = draft, upload, publish. Dying between the last
        # two leaves every asset uploaded but none public: pip gets a 404.
        run, state = self.run_release("0.64.1", FAKE_GH_FAIL="create-before-publish")
        self.assertNotEqual(run.returncode, 0)
        self.assertTrue(state["releases"]["v0.64.1"]["draft"])
        self.assertEqual(self.assets(state, "0.64.1"), self.full("0.64.1"))
        self.assertFalse((self.public / "v0.64.1").exists())
        self.assertEqual(self.origin("v0"), self.commits["0.64.0"])
        # The rerun has nothing to upload (release.yml doesn't even build) but
        # must still publish before it verifies and moves v0.
        run, state = self.run_release("0.64.1", build=False)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("published the draft release v0.64.1", run.stdout)
        self.assertFalse(state["releases"]["v0.64.1"]["draft"])
        self.assertEqual(state["v0_when_published"], self.commits["0.64.0"])
        self.assertEqual(self.origin("v0"), self.commits["0.64.1"])
        self.assertLess(run.stdout.index("published the draft"), run.stdout.index("moved v0"))

    def test_a_draft_that_wont_publish_leaves_v0(self):
        self.run_release("0.64.1", FAKE_GH_FAIL="create-before-publish")
        run, state = self.run_release("0.64.1", build=False, FAKE_GH_FAIL="edit")
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertIn("can't publish the draft release v0.64.1", run.stderr)
        self.assertTrue(state["releases"]["v0.64.1"]["draft"])
        self.assertEqual(self.origin("v0"), self.commits["0.64.0"])

    def test_assets_missing_from_the_public_url_leave_v0(self):
        # Published per the API, but the public URL doesn't serve the wheel.
        self.run_release("0.64.1", FAKE_GH_FAIL="create-before-publish")
        state = json.loads(self.state.read_text())
        state["releases"]["v0.64.1"]["draft"] = False
        self.state.write_text(json.dumps(state))
        run, _ = self.run_release("0.64.1", build=False)
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertIn("isn't publicly downloadable", run.stderr)
        self.assertEqual(self.origin("v0"), self.commits["0.64.0"])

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

    def test_release_sh_verifies_the_public_url_the_hub_pins(self):
        sh = RELEASE_SH.read_text()
        self.assertIn("DOWNLOAD_BASE:-https://github.com/${GITHUB_REPOSITORY}/releases/download}", sh)
        self.assertIn('"$base/$TAG/$name"', sh)
        # Unauthenticated: not through gh, no token header.
        self.assertNotIn("gh release download", sh)
        self.assertNotIn("Authorization", sh)
        self.assertLess(sh.index("--draft=false"), sh.index("curl "))
        self.assertLess(sh.index("curl "), sh.index('git push -f origin "refs/tags/$MAJOR"'))


if __name__ == "__main__":
    unittest.main()
