"""The hub pin guard (.github/scripts/hub_pin.py, bdh-sdk#144), offline.

0.68.0's app-ci.yml called the hub's stack-e2e.yml at a commit from before
hub#609, so beta-only apps failed stack-e2e. The guard's online checks run in
CI (hub-pin.yml); here a fake API stands in for GitHub.
"""
import contextlib
import email.message
import io
import json
import unittest
import urllib.error
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = spec_from_file_location("hub_pin", ROOT / ".github" / "scripts" / "hub_pin.py")
hub_pin = module_from_spec(_spec)
_spec.loader.exec_module(hub_pin)

PIN = "1" * 40
NEWER = "2" * 40
OLD = "3" * 40
E2E = hub_pin.STACK_E2E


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
            "      - uses: 'blackdiamondhub/BlackDiamondHub/.github/workflows/x.yml@main' # c\n"
        )
        self.assertEqual(hub_pin.parse_pins(text), [(E2E, PIN), (".github/workflows/x.yml", "main")])

    def test_old_org_name_is_not_a_pin(self):
        text = f"    uses: blackdiamondlodge/BlackDiamondHub/.github/workflows/stack-e2e.yml@{PIN}\n"
        self.assertEqual(hub_pin.parse_pins(text), [])

    def test_real_workflows_each_call_stack_e2e_at_one_full_sha(self):
        names = [wf.name for wf in hub_pin.WORKFLOWS]
        self.assertEqual(sorted(names), ["app-ci.yml", "ci.yml"])
        pins = {wf.name: hub_pin.parse_pins(wf.read_text()) for wf in hub_pin.WORKFLOWS}
        for name in names:
            self.assertIn(E2E, [w for w, _ in pins[name]], name)
        self.assertEqual(hub_pin.offline_problems(pins), [])

    def test_guard_runs_on_prs_and_nightly(self):
        text = (ROOT / ".github" / "workflows" / "hub-pin.yml").read_text()
        for needle in ("pull_request:", "schedule:", "- cron:", "python .github/scripts/hub_pin.py"):
            self.assertIn(needle, text)


class OfflineTests(unittest.TestCase):
    def test_short_sha_branch_and_tag_fail(self):
        for ref in ("b106d683", "main", "v1"):
            problems = hub_pin.offline_problems({"a.yml": [(E2E, ref)]})
            self.assertTrue(any("full 40-character" in p for p in problems), ref)

    def test_disagreeing_pins_fail(self):
        problems = hub_pin.offline_problems({"a.yml": [(E2E, PIN)], "b.yml": [(E2E, NEWER)]})
        self.assertTrue(any("disagree" in p for p in problems))

    def test_one_file_missing_its_stack_e2e_call_fails(self):
        # One good pin elsewhere must not carry a file that lost its call.
        for missing in ([], [(".github/workflows/other.yml", PIN)]):
            problems = hub_pin.offline_problems({"app-ci.yml": [(E2E, PIN)], "ci.yml": missing})
            self.assertEqual(len(problems), 1, missing)
            self.assertIn("ci.yml: no `uses:", problems[0])

    def test_main_fails_when_a_real_workflow_loses_its_call(self):
        texts = {wf: wf.read_text() for wf in hub_pin.WORKFLOWS}
        app_ci = hub_pin.WORKFLOWS[0]
        orig = Path.read_text

        def read_text(self, *a, **k):
            if self == app_ci:
                return texts[app_ci].replace("blackdiamondhub/BlackDiamondHub/.github/workflows/stack-e2e.yml",
                                             "./.github/workflows/stack-e2e.yml")
            return orig(self, *a, **k)
        Path.read_text = read_text
        try:
            code, out = run_main(get=None)
        finally:
            Path.read_text = orig
        self.assertEqual(code, 1)
        self.assertIn("app-ci.yml: no `uses:", out)
        self.assertIn("online check not run", out)


def fake_api(main_vs_pin, latest, latest_vs_pin, fail=None):
    """main_vs_pin: compare main...pin status; latest: newest sha on a watched path.
    fail: {path substring: exception} raised instead of answering."""
    calls = []

    def get(path):
        calls.append(path)
        for key, exc in (fail or {}).items():
            if key in path:
                raise exc
        if path.startswith(f"/repos/{hub_pin.HUB_REPO}/commits?"):
            return [{"sha": latest, "commit": {"message": "hub fix (#609)\n\nbody"}}] if latest else []
        if "/compare/main..." in path:
            return {"status": main_vs_pin}
        if f"/compare/{latest}..." in path:
            return {"status": latest_vs_pin}
        raise AssertionError(path)
    get.calls = calls
    return get


def run_main(get):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = hub_pin.main([], get=get)
    return code, out.getvalue()


class OnlineTests(unittest.TestCase):
    def test_pin_is_main(self):
        self.assertEqual(hub_pin.online_problems(PIN, fake_api("identical", PIN, None)), ([], []))

    def test_pin_behind_main_but_has_latest_e2e_change(self):
        self.assertEqual(hub_pin.online_problems(PIN, fake_api("behind", OLD, "ahead")), ([], []))

    def test_pin_behind_latest_e2e_change_fails(self):
        # The 0.68.0 case: pin b106d683, hub#609 changed tests/e2e/catalog.py after it.
        problems, skips = hub_pin.online_problems(PIN, fake_api("behind", NEWER, "behind"))
        self.assertEqual(skips, [])
        self.assertEqual(len(problems), len(hub_pin.WATCHED_PATHS))
        self.assertIn(NEWER, problems[0])
        self.assertIn("hub fix (#609)", problems[0])

    def test_pin_off_main_fails(self):
        for status in ("ahead", "diverged", "missing"):
            problems, _ = hub_pin.online_problems(PIN, fake_api(status, NEWER, "ahead"))
            self.assertEqual(len(problems), 1, status)
            self.assertIn("not on hub main", problems[0])

    def test_path_with_no_history_is_fine(self):
        self.assertEqual(hub_pin.online_problems(PIN, fake_api("behind", None, None)), ([], []))

    def test_watches_stack_e2e_and_tests_e2e(self):
        get = fake_api("identical", PIN, None)
        hub_pin.online_problems(PIN, get)
        joined = " ".join(get.calls)
        self.assertIn("path=.github%2Fworkflows%2Fstack-e2e.yml", joined)
        self.assertIn("path=tests%2Fe2e", joined)

    def test_proven_drift_survives_a_later_skip(self):
        # stack-e2e.yml drift is proven, then the tests/e2e lookup hits a rate limit.
        get = fake_api("behind", NEWER, "behind",
                       fail={"path=tests%2Fe2e": hub_pin.Skip("rate limited (HTTP 403) on x")})
        problems, skips = hub_pin.online_problems(PIN, get)
        self.assertEqual(len(problems), 1)
        self.assertIn("stack-e2e.yml", problems[0])
        self.assertEqual(skips, ["rate limited (HTTP 403) on x"])
        code, out = run_main(get=fake_api("behind", NEWER, "behind",
                                          fail={"path=tests%2Fe2e": hub_pin.Skip("rate limited")}))
        self.assertEqual(code, 1)
        self.assertIn("online check partly skipped (the findings below still fail): rate limited", out)
        self.assertIn("::error title=hub pin::", out)

    def test_proven_drift_survives_an_earlier_skip(self):
        get = fake_api("behind", NEWER, "behind",
                       fail={"/compare/main...": hub_pin.Skip("HTTP 502 on x")})
        problems, skips = hub_pin.online_problems(PIN, get)
        self.assertEqual(len(problems), len(hub_pin.WATCHED_PATHS))
        self.assertEqual(skips, ["HTTP 502 on x"])

    def test_api_error_fails_and_keeps_other_findings(self):
        get = fake_api("behind", NEWER, "behind",
                       fail={"path=tests%2Fe2e": hub_pin.ApiError("HTTP 404 on x")})
        problems, skips = hub_pin.online_problems(PIN, get)
        self.assertEqual(skips, [])
        self.assertEqual(len(problems), 2)
        self.assertIn("GitHub API error: HTTP 404 on x", problems[1])


class MainLogTests(unittest.TestCase):
    """The log always says whether the online check ran."""

    def test_skip_exits_zero_with_reason(self):
        def get(path):
            raise hub_pin.Skip("rate limited (HTTP 429) on /x")
        code, out = run_main(get=get)
        self.assertEqual(code, 0)
        self.assertIn("hub pin check: online check skipped: rate limited (HTTP 429) on /x", out)
        self.assertIn("::warning title=hub pin check skipped::", out)

    def test_persistent_api_error_fails(self):
        def get(path):
            raise hub_pin.ApiError("HTTP 403 on /x (anonymous)")
        code, out = run_main(get=get)
        self.assertEqual(code, 1)
        self.assertIn("::error title=hub pin::GitHub API error: HTTP 403", out)

    def test_clean_run_says_performed(self):
        pin = hub_pin.parse_pins(hub_pin.WORKFLOWS[0].read_text())[0][1]

        def get(path):
            if "/commits?" in path:
                return [{"sha": pin}]
            return {"status": "identical"}
        code, out = run_main(get=get)
        self.assertEqual(code, 0)
        self.assertIn(f"hub pin check: online check performed: {pin} is on hub main", out)


def http_error(code, headers=None, body=b""):
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError("u", code, "m", msg, io.BytesIO(body))


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def scripted(answers):
    """A urlopen that pops answers in order; records whether each call had auth."""
    seen = []

    def urlopen(req, timeout=None):
        seen.append(req.get_header("Authorization") is not None)
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return Resp(json.dumps(answer).encode())
    urlopen.seen = seen
    return urlopen


class ApiGetTests(unittest.TestCase):
    COMMITS = "/repos/x/commits?sha=main"
    COMPARE = "/repos/x/compare/main...abc"

    def test_outages_skip(self):
        # Factories: an HTTPError's body can only be read once.
        for make in (
            lambda: http_error(403, {"x-ratelimit-remaining": "0"}),
            lambda: http_error(403, {"retry-after": "60"}),
            lambda: http_error(403, body=b'{"message": "You have exceeded a secondary rate limit"}'),
            lambda: http_error(429),
            lambda: http_error(502),
            lambda: urllib.error.URLError("no route"),
            lambda: TimeoutError(),
        ):
            for token in ("", "t"):
                err = make()
                get = hub_pin.api_get(token, urlopen=scripted([err]))
                with self.assertRaises(hub_pin.Skip, msg=(err, token)):
                    get(self.COMMITS)

    def test_auth_errors_with_token_retry_anonymously(self):
        for code in (401, 403, 404):
            urlopen = scripted([http_error(code), [{"sha": PIN}]])
            get = hub_pin.api_get("t", urlopen=urlopen)
            self.assertEqual(get(self.COMMITS), [{"sha": PIN}])
            self.assertEqual(urlopen.seen, [True, False], code)

    def test_persistent_access_errors_fail(self):
        for code in (401, 403, 404):
            for token in ("", "t"):
                answers = [http_error(code)] + ([http_error(code)] if token else [])
                get = hub_pin.api_get(token, urlopen=scripted(answers))
                with self.assertRaises(hub_pin.ApiError, msg=(code, token)):
                    get(self.COMMITS)

    def test_compare_404_on_a_readable_repo_is_missing_commit(self):
        get = hub_pin.api_get("t", urlopen=scripted([http_error(404), http_error(404)]))
        self.assertEqual(get(self.COMPARE), {"status": "missing"})

    def test_ok(self):
        get = hub_pin.api_get("", urlopen=scripted([{"status": "identical"}]))
        self.assertEqual(get(self.COMPARE), {"status": "identical"})


if __name__ == "__main__":
    unittest.main()
