"""The hub pin guard (.github/scripts/hub_pin.py, bdh-sdk#144), offline.

0.68.0's app-ci.yml called the hub's stack-e2e.yml at a commit from before
hub#609, so beta-only apps failed stack-e2e. The guard's online checks run in
CI (hub-pin job); here a fake API stands in for GitHub.
"""
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = spec_from_file_location("hub_pin", ROOT / ".github" / "scripts" / "hub_pin.py")
hub_pin = module_from_spec(_spec)
_spec.loader.exec_module(hub_pin)

PIN = "1" * 40
NEWER = "2" * 40
OLD = "3" * 40


class ParseTests(unittest.TestCase):
    def test_parses_uses_lines(self):
        text = (
            "jobs:\n"
            "  stack-e2e:\n"
            f"    uses: blackdiamondhub/BlackDiamondHub/.github/workflows/stack-e2e.yml@{PIN}\n"
            "  other:\n"
            "    uses: ./.github/workflows/app-ci.yml\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            f"      - uses: 'blackdiamondhub/BlackDiamondHub/.github/workflows/x.yml@main' # c\n"
        )
        self.assertEqual(hub_pin.parse_pins(text), [
            (".github/workflows/stack-e2e.yml", PIN),
            (".github/workflows/x.yml", "main"),
        ])

    def test_old_org_name_is_not_a_pin(self):
        text = f"    uses: blackdiamondlodge/BlackDiamondHub/.github/workflows/stack-e2e.yml@{PIN}\n"
        self.assertEqual(hub_pin.parse_pins(text), [])

    def test_real_workflows_pin_one_full_sha(self):
        pins = {wf.name: hub_pin.parse_pins(wf.read_text()) for wf in hub_pin.WORKFLOWS}
        self.assertTrue(pins["app-ci.yml"], "app-ci.yml has no hub stack-e2e pin")
        self.assertEqual(hub_pin.offline_problems(pins), [])

    def test_guard_runs_on_prs_and_nightly(self):
        text = (ROOT / ".github" / "workflows" / "hub-pin.yml").read_text()
        for needle in ("pull_request:", "schedule:", "- cron:", "python .github/scripts/hub_pin.py"):
            self.assertIn(needle, text)


class OfflineTests(unittest.TestCase):
    def test_short_sha_branch_and_tag_fail(self):
        for ref in ("b106d683", "main", "v1"):
            problems = hub_pin.offline_problems({"a.yml": [("w.yml", ref)]})
            self.assertTrue(any("full 40-character" in p for p in problems), ref)

    def test_disagreeing_pins_fail(self):
        problems = hub_pin.offline_problems({"a.yml": [("w.yml", PIN)], "b.yml": [("w.yml", NEWER)]})
        self.assertTrue(any("disagree" in p for p in problems))

    def test_no_pin_fails(self):
        self.assertTrue(hub_pin.offline_problems({"a.yml": []}))


def fake_api(main_vs_pin, latest, latest_vs_pin):
    """main_vs_pin: compare main...pin status; latest: newest sha on a watched path."""
    calls = []

    def get(path):
        calls.append(path)
        if path.startswith(f"/repos/{hub_pin.HUB_REPO}/commits?"):
            return [{"sha": latest, "commit": {"message": "hub fix (#609)\n\nbody"}}] if latest else []
        if path.endswith(f"/compare/main...{PIN}"):
            return {"status": main_vs_pin}
        if path.endswith(f"/compare/{latest}...{PIN}"):
            return {"status": latest_vs_pin}
        raise AssertionError(path)
    get.calls = calls
    return get


class OnlineTests(unittest.TestCase):
    def test_pin_is_main(self):
        self.assertEqual(hub_pin.online_problems(PIN, fake_api("identical", PIN, None)), [])

    def test_pin_behind_main_but_has_latest_e2e_change(self):
        self.assertEqual(hub_pin.online_problems(PIN, fake_api("behind", OLD, "ahead")), [])

    def test_pin_behind_latest_e2e_change_fails(self):
        # The 0.68.0 case: pin b106d683, hub#609 changed tests/e2e/catalog.py after it.
        problems = hub_pin.online_problems(PIN, fake_api("behind", NEWER, "behind"))
        self.assertEqual(len(problems), len(hub_pin.WATCHED_PATHS))
        self.assertIn(NEWER, problems[0])
        self.assertIn("hub fix (#609)", problems[0])

    def test_pin_off_main_fails(self):
        for status in ("ahead", "diverged", "missing"):
            problems = hub_pin.online_problems(PIN, fake_api(status, NEWER, "ahead"))
            self.assertEqual(len(problems), 1, status)
            self.assertIn("not on hub main", problems[0])

    def test_path_with_no_history_is_fine(self):
        self.assertEqual(hub_pin.online_problems(PIN, fake_api("behind", None, None)), [])

    def test_watches_stack_e2e_and_tests_e2e(self):
        get = fake_api("identical", PIN, None)
        hub_pin.online_problems(PIN, get)
        joined = " ".join(get.calls)
        self.assertIn("path=.github%2Fworkflows%2Fstack-e2e.yml", joined)
        self.assertIn("path=tests%2Fe2e", joined)


class SkipTests(unittest.TestCase):
    """API trouble skips with a warning and exit 0; it never fails the job."""

    def run_main(self, exc):
        def boom(path):
            raise exc
        orig = hub_pin.api_get
        hub_pin.api_get = lambda token: boom
        try:
            import contextlib
            import io
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = hub_pin.main([])
            return code, out.getvalue()
        finally:
            hub_pin.api_get = orig

    def test_skip_exits_zero_with_warning(self):
        code, out = self.run_main(hub_pin.Skip("rate limited on /x (no token)"))
        self.assertEqual(code, 0)
        self.assertIn("::warning title=hub pin check skipped::rate limited", out)

    def test_http_errors_map_to_skip(self):
        import email.message
        import urllib.error

        def http_error(code, remaining=None):
            headers = email.message.Message()
            if remaining is not None:
                headers["x-ratelimit-remaining"] = remaining
            return urllib.error.HTTPError("u", code, "m", headers, None)

        get = hub_pin.api_get("")
        orig = hub_pin.urllib.request.urlopen
        try:
            for code, remaining, path in [
                (403, "0", "/repos/x/commits?sha=main"),
                (429, None, "/repos/x/commits?sha=main"),
                (401, None, "/repos/x/commits?sha=main"),
                (404, None, "/repos/x/commits?sha=main"),
                (502, None, "/repos/x/compare/a...b"),
            ]:
                err = http_error(code, remaining)

                def urlopen(req, timeout=None, _e=err):
                    raise _e
                hub_pin.urllib.request.urlopen = urlopen
                with self.assertRaises(hub_pin.Skip, msg=code):
                    get(path)

            def urlopen(req, timeout=None):
                raise urllib.error.URLError("no route")
            hub_pin.urllib.request.urlopen = urlopen
            with self.assertRaises(hub_pin.Skip):
                get("/repos/x/commits")

            # A compare 404 on a readable repo means the commit doesn't exist.
            def urlopen(req, timeout=None):
                raise http_error(404)
            hub_pin.urllib.request.urlopen = urlopen
            self.assertEqual(get("/repos/x/compare/main...abc"), {"status": "missing"})
        finally:
            hub_pin.urllib.request.urlopen = orig


if __name__ == "__main__":
    unittest.main()
