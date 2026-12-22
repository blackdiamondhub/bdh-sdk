"""SDK 0.68.0 (GE SmartHQ, BlackDiamondHub#592): text-only alerts, laundry/1, the account
hooks, binding_gen, quiet hours, speakers' respect_quiet_hours/NotSent and fenced secrets."""
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from importlib.util import find_spec
from pathlib import Path

from bdh_sdk import alerts, identity, plugins, quiet_hours, rpc, secrets, speakers
from bdh_sdk import appliance_contracts as ac
from bdh_sdk import appliances as ap
from bdh_sdk.runtime import endpoints
from bdh_sdk.testing import FakeBroker

ROOT = Path(__file__).resolve().parents[1]
ADMIN = {"u": "sam", "staff": True, "mode": "admin", "uid": 7}
CODE = "481516"

# What the fake account hooks saw (reset per test).
SEEN = []


def fake_account(user, cred_rev):
    SEEN.append(("account", user, cred_rev))
    if cred_rev == "boom":
        raise RuntimeError("secret detail")
    if cred_rev == "junk":
        return {"state": "ok"}
    return ap.AccountState("needs_mfa", challenge="c1", purpose="mfa", mfa_stage="code",
                           machines=("D828A1B2C3",), machines_cred_rev=cred_rev)


def fake_accept(challenge, user, cred_rev, deadline, *, action, code=None):
    SEEN.append(("accept", challenge, user, cred_rev, deadline, action, code))
    if challenge == "boom":
        raise RuntimeError(f"GE said no to {code}")
    if challenge == "too_soon":
        return ap.AccountResult("too_soon", retry_at=1767000000.0)
    return ap.AccountResult("accepted", "ok")


def _spec(**kw):
    base = dict(id="smarthq", app="smarthq", kind="connector", headless=True, connector="smarthq.connector",
                appliance_types=("laundry/1",), lifecycle="always",
                settings=(plugins.Setting("email", "Email"), plugins.Setting("password", "Password",
                                                                              type=plugins.SECRET)),
                account=f"{__name__}.fake_account", account_accept=f"{__name__}.fake_accept",
                account_settings=("email", "password"))
    base.update(kw)
    return plugins.PluginSpec(**base)


def _future_ms(seconds=30):
    return int((time.time() + seconds) * 1000)


class TextAlertTests(unittest.TestCase):
    def test_text_only_alert(self):
        a = alerts.Alert("smarthq", "done-1", "Laundry", message="The laundry cycle has completed.")
        self.assertEqual(a.embed_url, "")
        self.assertEqual(a.as_dict()["message"], "The laundry cycle has completed.")
        self.assertEqual(alerts.Alert("smarthq", "f", "Laundry", message="x", tone="warn").tone, "warn")

    def test_exactly_one_content_source(self):
        with self.assertRaises(ValueError):
            alerts.Alert("smarthq", "k", "T")
        with self.assertRaises(ValueError):
            alerts.Alert("smarthq", "k", "T", "/smarthq/x", message="both")

    def test_message_limit(self):
        alerts.Alert("smarthq", "k", "T", message="m" * alerts.MAX_MESSAGE)
        with self.assertRaises(ValueError):
            alerts.Alert("smarthq", "k", "T", message="m" * (alerts.MAX_MESSAGE + 1))
        with self.assertRaises(ValueError):
            alerts.Alert("smarthq", "k", "T", message=5)

    def test_tone_is_a_fixed_set(self):
        self.assertEqual(alerts.TONES, ("", "warn"))
        for tone in ("x", "danger", None, "WARN"):
            with self.subTest(tone=tone), self.assertRaises(ValueError):
                alerts.Alert("smarthq", "k", "T", message="m", tone=tone)

    def test_positional_embed_alert_unchanged(self):
        a = alerts.Alert("cameras", "ring", "Doorbell", "/cameras/popup", "body", 30)
        self.assertEqual((a.embed_url, a.body, a.ttl, a.message, a.tone), ("/cameras/popup", "body", 30, "", ""))
        with self.assertRaises(ValueError):
            alerts.Alert("cameras", "ring", "Doorbell", "https://evil.example/")

    def test_no_icon_field(self):
        with self.assertRaises(TypeError):
            alerts.Alert("smarthq", "k", "T", message="m", icon="/x.svg")

    def test_short_ttl_allowed(self):
        self.assertEqual(alerts.Alert("smarthq", "k", "T", message="m", ttl=15).ttl, 15)


class LaundryContractTests(unittest.TestCase):
    def test_shape(self):
        c = ac.BASE["laundry/1"]
        self.assertFalse(c.controls)
        self.assertTrue(c.sensors["online"].required)
        self.assertTrue(c.sensors["state"].required)
        self.assertIn("remaining_s", c.sensors)
        self.assertIn("finished", ac.LAUNDRY_STATES)
        self.assertEqual(ac.LAUNDRY_KINDS, ("washer", "dryer", "combo"))

    def test_round_trip_and_digest(self):
        c = ac.BASE["laundry/1"]
        again = ac.Contract.from_dict(json.loads(json.dumps(c.to_dict())))
        self.assertEqual(again.to_dict(), c.to_dict())
        self.assertEqual(ac.schema_digest(again), ac.schema_digest(c))

    def test_decoded_checks(self):
        ap.Decoded({"online": True, "state": "running", "remaining_s": 1200}).check("laundry/1")
        with self.assertRaises(ValueError):
            ap.Decoded({"online": True, "state": "running", "remaining_s": "soon"}).check("laundry/1")

    def test_laundry_fault_codes_reserved(self):
        self.assertEqual(ap.LAUNDRY_FAULT_CODES, ("drain_timeout", "laundry_fault"))
        ap.Signal("drain_timeout", ap.LAUNDRY_FAULT, ap.PROBLEM, True, "Drain timed out.")
        with self.assertRaises(ValueError):
            ap.Signal("E42", ap.LAUNDRY_FAULT, ap.PROBLEM, True, "x")
        self.assertNotIn(ap.LAUNDRY_FAULT, ap.FAMILIES)

    def test_seam_row_names_every_sensor_and_enum_value(self):
        import re
        text = (ROOT / "docs" / "appliance-seam.md").read_text(encoding="utf-8")
        row = next(line for line in text.splitlines() if line.startswith("| `laundry/1` |"))
        named = set(re.findall(r"`([a-z_]+)`", row))
        c = ac.BASE["laundry/1"]
        for word in (*c.sensors, *ac.LAUNDRY_STATES, *ac.LAUNDRY_KINDS, *ac.LAUNDRY_PHASES,
                     *ap.LAUNDRY_FAULT_CODES):
            with self.subTest(word):
                self.assertIn(word, named)


class BindingGenTests(unittest.TestCase):
    def test_round_trip(self):
        ref = ap.ApplianceRef("d828a1b2c3", "laundry/1", "Upstairs", binding_gen=3)
        self.assertEqual(ap.ApplianceRef.from_dict(ref.to_dict()), ref)
        self.assertEqual(ref.to_dict()["binding_gen"], 3)
        self.assertNotIn("binding_gen", ap.ApplianceRef("k", "laundry/1", "n").to_dict())

    def test_negative_refused(self):
        for bad in (-1, True, "1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ap.ApplianceRef("k", "laundry/1", "n", binding_gen=bad)


class AccountWireTests(unittest.TestCase):
    def test_state_round_trip(self):
        s = ap.AccountState("needs_mfa", email="a@example.com", challenge="c", purpose="mfa", mfa_stage="code",
                            tries_left=2, last_error="too_soon", retry_at=1767000000.0,
                            machines=["D828A1B2C3", "AB12CD34"], machines_cred_rev="r9")
        self.assertEqual(s.machines, ("D828A1B2C3", "AB12CD34"))
        self.assertEqual(ap.AccountState.from_dict(json.loads(json.dumps(s.to_dict()))), s)
        self.assertEqual(ap.AccountState("ok").to_dict(), {"state": "ok"})

    def test_machines_bounds(self):
        ap.AccountState("ok", machines=tuple(f"SER{i:05d}" for i in range(ap.MAX_ACCOUNT_MACHINES)),
                        machines_cred_rev="r")
        for machines in (tuple(f"SER{i:05d}" for i in range(ap.MAX_ACCOUNT_MACHINES + 1)),
                         ("lower123",), ("SHORT",), ("A" * 17,), ("AB12CD34", "AB12CD34"), (12345678,)):
            with self.subTest(machines=machines), self.assertRaises(ValueError):
                ap.AccountState("ok", machines=machines, machines_cred_rev="r")
        with self.assertRaises(ValueError):
            ap.AccountState("ok", machines=("AB12CD34",))  # no cred_rev

    def test_challenge_and_purpose_together(self):
        with self.assertRaises(ValueError):
            ap.AccountState("needs_mfa", challenge="c")
        with self.assertRaises(ValueError):
            ap.AccountState("bogus")

    def test_result(self):
        r = ap.AccountResult("too_soon", retry_at=1767000000.0)
        self.assertEqual(ap.AccountResult.from_dict(r.to_dict()), r)
        for outcome in ("busy", "daily_limit", "too_soon", "too_many", "finishing", "not_lan", "error"):
            ap.AccountResult(outcome)
        with self.assertRaises(ValueError):
            ap.AccountResult("nope")
        for reason in ("busy", "daily_limit", "too_soon", "too_many"):
            self.assertIn(reason, ap.ACCOUNT_ERRORS)

    def test_normalize_code(self):
        for typed in ("123456", "123 456", "123-456", "123\u2013456", " 123 456 "):
            with self.subTest(typed=typed):
                self.assertEqual(ap.normalize_code(typed), "123456")
        for bad in ("12345", "1234567", "12a456", "", None, 123456, "\uff11\uff12\uff13\uff14\uff15\uff16"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ap.normalize_code(bad)


class PluginSpecAccountTests(unittest.TestCase):
    def test_valid(self):
        s = _spec()
        self.assertEqual(s.account_settings, ("email", "password"))

    def test_refusals(self):
        for kw in (dict(account=None), dict(account_settings=()), dict(account_settings=("nope",)),
                   dict(account_settings=("email", "email")), dict(account_settings="email"),
                   dict(account=None, account_accept=None)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                _spec(**kw)


class UidTests(unittest.TestCase):
    def test_uid_kept_only_when_valid(self):
        self.assertEqual(identity.user_for(ADMIN).uid, 7)
        for bad in (True, 0, -3, "7", 7.0):
            with self.subTest(bad=bad):
                self.assertIsNone(identity.user_for({**ADMIN, "uid": bad}).uid)
        self.assertIsNone(identity.ANONYMOUS.uid)

    def test_signed_admin(self):
        self.assertTrue(identity.signed_admin(ADMIN))
        for ident in (None, {}, {**ADMIN, "mode": "guest"}, {**ADMIN, "staff": False},
                      {k: v for k, v in ADMIN.items() if k != "uid"}, {**ADMIN, "uid": True}):
            with self.subTest(ident=ident):
                self.assertFalse(identity.signed_admin(ident))


class AccountHookTests(unittest.TestCase):
    def setUp(self):
        SEEN.clear()
        self.spec = _spec()

    def hook(self, body, ident=ADMIN):
        return endpoints.hook(self.spec, body, ident)

    def accept(self, **kw):
        body = {"hook": "account_accept", "challenge": "c1", "cred_rev": "r1", "deadline": _future_ms()}
        body.update(kw)
        return self.hook({k: v for k, v in body.items() if v is not None})

    def test_refused_without_signed_admin(self):
        for ident in (None, {}, {**ADMIN, "mode": "guest"}, {**ADMIN, "staff": False},
                      {k: v for k, v in ADMIN.items() if k != "uid"}):
            for name in ("account", "account_accept"):
                with self.subTest(ident=ident, hook=name):
                    body = {"hook": name, "cred_rev": "r1", "challenge": "c1", "deadline": _future_ms()}
                    self.assertEqual(self.hook(body, ident), endpoints.FORBIDDEN)
        self.assertEqual(SEEN, [])

    def test_missing_hook_is_404(self):
        spec = plugins.PluginSpec(id="plain", app="plain")
        self.assertEqual(endpoints.hook(spec, {"hook": "account", "cred_rev": "r"}, ADMIN)[0], 404)

    def test_account_state(self):
        status, body = self.hook({"hook": "account", "cred_rev": "r1"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["machines"], ["D828A1B2C3"])
        self.assertEqual(body["result"]["machines_cred_rev"], "r1")
        user = SEEN[0][1]
        self.assertIsInstance(user, identity.HubUser)
        self.assertEqual(user.uid, 7)

    def test_account_failures(self):
        self.assertEqual(self.hook({"hook": "account"})[0], 400)
        self.assertEqual(self.hook({"hook": "account", "cred_rev": "boom"}), (500, {"error": "hook failed"}))
        self.assertEqual(self.hook({"hook": "account", "cred_rev": "junk"}), (500, {"error": "hook failed"}))

    def test_bad_requests(self):
        cases = (dict(action="mfa_options"), dict(action="mfa_send", code=CODE), dict(action="mfa_verify"),
                 dict(action="mfa_verify", code=481516), dict(code=CODE), dict(challenge=5),
                 dict(cred_rev=None))
        for kw in cases:
            with self.subTest(kw=kw):
                self.assertEqual(self.accept(**kw)[0], 400)
        self.assertEqual(SEEN, [])

    def test_success_passes_user_and_args(self):
        deadline = _future_ms()
        status, body = self.accept(action="mfa_verify", code=CODE, deadline=deadline)
        self.assertEqual((status, body), (200, {"result": {"outcome": "accepted", "next_state": "ok"}}))
        _, challenge, user, cred_rev, got_deadline, action, code = SEEN[0]
        self.assertEqual((challenge, cred_rev, got_deadline, action, code), ("c1", "r1", deadline, "mfa_verify", CODE))
        self.assertEqual((user.username, user.uid), ("sam", 7))
        self.assertEqual(self.accept()[1]["result"]["outcome"], "accepted")
        self.assertEqual(SEEN[-1][5], "accept")

    def test_retry_at_on_the_wire(self):
        self.assertEqual(self.accept(challenge="too_soon", action="mfa_send")[1],
                         {"result": {"outcome": "too_soon", "retry_at": 1767000000.0}})

    def test_past_or_missing_deadline_is_stale_and_app_not_called(self):
        stale = (200, {"result": {"outcome": "stale", "reason": "expired"}})
        for deadline in (_future_ms(-1), None, True, "9999999999999"):
            with self.subTest(deadline=deadline):
                self.assertEqual(self.accept(deadline=deadline, action="mfa_verify", code=CODE), stale)
        self.assertEqual(SEEN, [])

    def test_request_queued_past_its_deadline_is_stale(self):
        # A request that waited behind a stalled worker: valid when signed, expired when it runs.
        body = {"hook": "account_accept", "challenge": "c1", "cred_rev": "r1", "action": "mfa_verify",
                "code": CODE, "deadline": int((time.time() + 0.2) * 1000)}
        time.sleep(0.3)
        self.assertEqual(self.hook(body)[1]["result"]["outcome"], "stale")
        self.assertEqual(SEEN, [])

    def test_exception_is_sanitised(self):
        with self.assertLogs("bdh_sdk.runtime.endpoints", logging.INFO) as logs:
            status, body = self.accept(challenge="boom", action="mfa_verify", code=CODE)
        self.assertEqual((status, body), (500, {"outcome": "error"}))
        text = "\n".join(logs.output)
        self.assertNotIn(CODE, text)
        self.assertNotIn("GE said", text)
        self.assertIn("RuntimeError", text)
        self.assertTrue(all(r.exc_info is None for r in logs.records))


@unittest.skipIf(find_spec("uvicorn") is None, "runtime extra not installed")
class HeadlessAccountHookTests(unittest.TestCase):
    """The headless runtime passes the verified identity to the account hooks, end to end."""

    PKG = '''
from bdh_sdk import appliances as ap


def account(user, cred_rev):
    return ap.AccountState("ok", machines=("AB12CD34",), machines_cred_rev=cred_rev)


def accept(challenge, user, cred_rev, deadline, *, action, code=None):
    return ap.AccountResult("accepted" if user.uid == 7 else "rejected", "ok")
'''
    PLUGIN = '''
from bdh_sdk.plugins import PluginSpec, Setting

spec = PluginSpec(id="smarthq", app="smarthq", kind="connector", headless=True, connector="smarthq",
                  appliance_types=("laundry/1",),
                  settings=(Setting("email", "Email"),), account="smarthq.account",
                  account_accept="smarthq.accept", account_settings=("email",), lifecycle="always")
'''
    SCRIPT = '''
import asyncio, json, os, time
from bdh_sdk import identity, runtime
from bdh_sdk.runtime import headless

spec = runtime.app_spec()
headless.setup(spec)
app = headless.application(spec)
TOKEN = os.environ["BDH_APP_TOKEN"]


def signed(body, ident=None):
    raw = json.dumps(body).encode()
    headers = identity.signed_headers(TOKEN, "POST", "/_bdh/hook", ident, body=raw)

    async def run():
        sent, chunks = [], [raw]

        async def receive():
            return {"type": "http.request", "body": chunks.pop(0) if chunks else b"", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": "/_bdh/hook", "raw_path": b"/_bdh/hook",
                 "query_string": b"", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
        await app(scope, receive, send)
        return [sent[0]["status"], json.loads(sent[1]["body"])]
    return asyncio.run(run())


ADMIN = {"u": "sam", "staff": True, "mode": "admin", "uid": 7}
dl = int((time.time() + 30) * 1000)
out = {
    "account": signed({"hook": "account", "cred_rev": "r1"}, ADMIN),
    "accept": signed({"hook": "account_accept", "challenge": "c", "cred_rev": "r1", "deadline": dl,
                      "action": "mfa_verify", "code": "123456"}, ADMIN),
    "no_ident": signed({"hook": "account", "cred_rev": "r1"})[0],
    "guest": signed({"hook": "account", "cred_rev": "r1"}, {**ADMIN, "mode": "guest"})[0],
    "no_uid": signed({"hook": "account", "cred_rev": "r1"}, {"u": "sam", "staff": True, "mode": "admin"})[0],
}
print("RESULT" + json.dumps(out))
'''

    def test_identity_reaches_the_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp, "smarthq")
            pkg.mkdir()
            (pkg / "__init__.py").write_text(self.PKG, encoding="utf-8")
            (pkg / "plugin.py").write_text(self.PLUGIN, encoding="utf-8")
            dist = Path(tmp, "smarthq-0.1.dist-info")
            dist.mkdir()
            (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: smarthq\nVersion: 0.1\n")
            (dist / "entry_points.txt").write_text("[blackdiamondhub.plugins]\nsmarthq = smarthq.plugin:spec\n")
            env = {k: v for k, v in os.environ.items() if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
            env.update(BDH_APP_ID="smarthq", BDH_APP_TOKEN="tok", BDH_DATA_DIR=tmp,
                       PYTHONPATH=os.pathsep.join([tmp, str(ROOT)]))
            proc = subprocess.run([sys.executable, "-c", textwrap.dedent(self.SCRIPT)], env=env,
                                  capture_output=True, text=True, timeout=60)
        line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULT")), None)
        self.assertIsNotNone(line, proc.stderr)
        out = json.loads(line[len("RESULT"):])
        self.assertEqual(out["account"], [200, {"result": {"state": "ok", "machines_cred_rev": "r1",
                                                           "machines": ["AB12CD34"]}}])
        self.assertEqual(out["accept"], [200, {"result": {"outcome": "accepted", "next_state": "ok"}}])
        self.assertEqual((out["no_ident"], out["guest"], out["no_uid"]), (403, 403, 403))

    def test_manifest_lists_the_account_hooks(self):
        hooks = endpoints.describe(_spec())["hooks"]
        self.assertIn("account", hooks)
        self.assertIn("account_accept", hooks)


class QuietHoursTests(unittest.TestCase):
    def setUp(self):
        self.broker = FakeBroker(install=True, app_id="smarthq").start()
        self.addCleanup(self.broker.stop)

    def test_now(self):
        self.broker.quiet_hours["quiet"] = True
        got = quiet_hours.now()
        self.assertEqual(got["quiet"], True)
        self.assertEqual(got["announce_respects_quiet_hours"], True)

    def test_bad_or_missing_answers_are_unavailable(self):
        for bad in ({"quiet": "yes", "from": "22:00", "until": "07:00", "source": "default"},
                    {"quiet": True, "from": "25:00", "until": "07:00", "source": "default"},
                    {"quiet": True, "from": "22:00", "until": "07:00", "source": "elsewhere"}, None, []):
            self.broker.on("hub.quiet_hours", lambda p, bad=bad: bad)
            with self.subTest(bad=bad), self.assertRaises(quiet_hours.Unavailable):
                quiet_hours.now()

        def unknown(p):
            raise FakeBroker.Error("unknown_op", "no such op", 404)
        self.broker.on("hub.quiet_hours", unknown)
        with self.assertRaises(quiet_hours.Unavailable):
            quiet_hours.now()

    def test_no_broker(self):
        rpc.uninstall()
        with self.assertRaises(quiet_hours.Unavailable):
            quiet_hours.now()

    def test_permission_rule_is_open(self):
        broker = FakeBroker(permissions=[], install=True, app_id="smarthq").start()
        self.addCleanup(broker.stop)
        self.assertFalse(quiet_hours.now()["quiet"])


class SpeakersQuietTests(unittest.TestCase):
    def setUp(self):
        self.broker = FakeBroker(install=True, app_id="smarthq").start()
        self.addCleanup(self.broker.stop)
        self.broker.speakers = [{"id": "a", "name": "A", "kind": "sonos", "caps": {"audio": True}},
                                {"id": "b", "name": "B", "kind": "sonos", "caps": {"audio": True}}]

    def test_flag_must_be_bool(self):
        for bad in (1, "true", None):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                speakers.announce("hi", ["a"], respect_quiet_hours=bad)

    def test_flag_sent_only_when_set(self):
        speakers.announce("hi", ["a"])
        self.assertNotIn("respect_quiet_hours", self.broker.ops("speakers.announce")[-1])
        speakers.announce("hi", ["a"], respect_quiet_hours=True)
        self.assertIs(self.broker.ops("speakers.announce")[-1]["respect_quiet_hours"], True)

    def test_quiet(self):
        self.broker.quiet_hours["quiet"] = True
        self.assertEqual(speakers.announce("hi", ["a", "b"], respect_quiet_hours=True), speakers.QUIET)
        self.assertEqual(speakers.announce("hi", ["a", "x"], respect_quiet_hours=True), ["x"])
        self.assertEqual(speakers.announce("hi", ["a", "b"], detail=True, respect_quiet_hours=True),
                         {"a": speakers.QUIET, "b": speakers.QUIET})
        # Without the flag quiet hours don't apply.
        self.assertEqual(speakers.announce("hi", ["a"]), [])

    def test_not_sent_when_connection_refused(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        rpc.install(rpc.Client(f"http://127.0.0.1:{port}", "t"))
        with self.assertRaises(speakers.NotSent) as cm:
            speakers.announce("hi", ["a"], respect_quiet_hours=True)
        self.assertIsInstance(cm.exception, speakers.AnnounceError)
        self.assertFalse(cm.exception.maybe_sent)

    def test_other_failures_are_not_not_sent(self):
        def timeout(p):
            raise FakeBroker.Error("bad_gateway", "x", 502)
        self.broker.on("speakers.announce", timeout)
        with self.assertRaises(rpc.BrokerError) as cm:
            speakers.announce("hi", ["a"])
        self.assertNotIsInstance(cm.exception, speakers.NotSent)

    def test_ha_direct_ignores_flag(self):
        rpc.uninstall()
        self.assertIsNone(speakers._backend)


class FencedSecretsMemoryTests(unittest.TestCase):
    def setUp(self):
        secrets.set_backend(None)
        self.addCleanup(secrets.set_backend, None)
        self.backend = secrets._backend

    def test_rev_table(self):
        S = secrets.SetResult
        self.assertEqual(secrets.set("tok", "v1", app="smarthq", rev=1), S("written", 1))
        self.assertEqual(secrets.set("tok", "v1", app="smarthq", rev=1), S("same", 1))
        self.assertEqual(secrets.set("tok", "other", app="smarthq", rev=1), S("conflict", 1))
        self.assertEqual(secrets.set("tok", "v2", app="smarthq", rev=2), S("written", 2))
        self.assertEqual(secrets.set("tok", "late", app="smarthq", rev=1), S("conflict", 2))
        self.assertEqual(secrets.get("tok", app="smarthq"), "v2")
        self.assertEqual(secrets.get_record("tok", app="smarthq"), secrets.Record("v2", 2, ""))

    def test_unversioned_row_accepts_any_rev(self):
        secrets.set("tok", "plain", app="smarthq")
        self.assertIsNone(secrets.set("tok", "plain2", app="smarthq"))
        self.assertEqual(secrets.set("tok", "v", app="smarthq", rev=5).result, "written")

    def test_cred_changed(self):
        self.backend.cred_rev = "r2"
        self.assertEqual(secrets.set("tok", "v", app="smarthq", rev=1, cred_rev="r1").result, "cred_changed")
        self.assertIsNone(secrets.get("tok", app="smarthq"))
        self.assertEqual(secrets.set("tok", "v", app="smarthq", rev=1, cred_rev="r2").result, "written")

    def test_bad_args(self):
        for rev in (0, -1, True, "1", 1.5):
            with self.subTest(rev=rev), self.assertRaises(ValueError):
                secrets.set("tok", "v", app="smarthq", rev=rev)
        with self.assertRaises(TypeError):
            secrets.set("tok", "v", app="smarthq", cred_rev=5)

    def test_backend_without_fence_is_unsupported(self):
        class Old:
            def get(self, a, n):
                raise KeyError(n)

            def set(self, a, n, v):
                raise AssertionError("must not write")

            def delete(self, a, n):
                pass
        secrets.set_backend(Old())
        with self.assertRaises(secrets.Unsupported):
            secrets.set("tok", "v", app="smarthq", rev=1)
        with self.assertRaises(secrets.Unsupported):
            secrets.get_record("tok", app="smarthq")


class FencedSecretsBrokerTests(unittest.TestCase):
    def setUp(self):
        self.broker = FakeBroker(install=True, app_id="smarthq").start()
        self.addCleanup(self.broker.stop)

    def test_round_trip(self):
        self.broker.cred_rev = "r1"
        self.assertEqual(secrets.get_record("tok"), secrets.Record(None, None, "r1"))
        self.assertEqual(secrets.set("tok", "v1", rev=1, cred_rev="r1"), secrets.SetResult("written", 1))
        self.assertEqual(secrets.set("tok", "v1", rev=1), secrets.SetResult("same", 1))
        self.assertEqual(secrets.set("tok", "zz", rev=1), secrets.SetResult("conflict", 1))
        self.assertEqual(secrets.set("tok", "v2", rev=2, cred_rev="old").result, "cred_changed")
        self.assertEqual(secrets.get_record("tok"), secrets.Record("v1", 1, "r1"))
        self.assertEqual(self.broker.secrets[("smarthq", "tok")], "v1")
        payload = self.broker.ops("secrets.set")[0]
        self.assertEqual((payload["rev"], payload["cred_rev"]), (1, "r1"))

    def test_get_record_is_uncached_and_read_only(self):
        secrets.set("tok", "v1", rev=1)
        secrets.get_record("tok")
        secrets.get_record("tok")
        self.assertEqual(len(self.broker.ops("secrets.get_record")), 2)
        self.assertIn("secrets.get_record", rpc._READ_OPS)
        self.assertIn("hub.quiet_hours", rpc._READ_OPS)

    def test_older_hub_is_unsupported_before_any_write(self):
        def unknown(p):
            raise FakeBroker.Error("unknown_op", "no such op", 404)
        self.broker.on("secrets.get_record", unknown)
        with self.assertRaises(secrets.Unsupported):
            secrets.get_record("tok")
        self.assertEqual(self.broker.ops("secrets.set"), [])

    def test_unfenced_reply_is_unsupported(self):
        self.broker.on("secrets.set", lambda p: None)  # an older hub: writes and answers nothing
        with self.assertRaises(secrets.Unsupported):
            secrets.set("tok", "v", rev=1)

    def test_bad_rev_refused_by_fake(self):
        with self.assertRaises(rpc.BrokerError):
            rpc.client().call("secrets.set", {"name": "tok", "value": "v", "rev": True})


if __name__ == "__main__":
    unittest.main()
