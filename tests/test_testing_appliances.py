"""bdh_sdk.testing.appliances: the fake hub, the seam vectors and the signed execute harness (seam S4-S16)."""
import http.client
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from bdh_sdk import appliances as ap
from bdh_sdk import rpc
from bdh_sdk.plugins import PluginSpec
from bdh_sdk.runtime import commands
from bdh_sdk.testing import FakeBroker
from bdh_sdk.testing.appliances import (ExecuteHarness, FakeAppliances, VendorDouble, install_fake_appliances,
                                        load_seam_vectors, run_seam_vector)

VECTORS = load_seam_vectors()


class SeamVectorTests(unittest.TestCase):
    def test_every_vector(self):
        n = 0
        for section in ("check_command", "descriptor", "preflight", "reconcile", "accept"):
            for case in VECTORS[section]:
                with self.subTest(section=section, case=case["name"]):
                    self.assertEqual(run_seam_vector(section, case), case["expect"])
                n += 1
        self.assertGreaterEqual(n, 40)

    def test_vectors_cover_the_seam_tests(self):
        names = " ".join(c["name"] for c in VECTORS["reconcile"])
        for test in ("S16.6-1", "S16.6-2", "S16.6-3", "S16.6-5", "S16.6-6", "S16.6-7"):
            self.assertIn(test, names)
        reasons = {c["expect"].get("reason") for c in VECTORS["preflight"]}
        self.assertEqual(reasons - {None}, {"authority_changed", "stale_attempt", "deadline", "not_bound",
                                            "already_permitted"})

    def test_negative_control_old_evidence_rule_fails_test_1(self):
        # S16.6 test 8: with evidence kept only after the ack, test 1 can't pass.
        case = next(c for c in VECTORS["reconcile"] if c["name"].startswith("S16.6-1"))
        real = FakeAppliances.__init__

        def old_rule(self, *a, **kw):
            real(self, *a, **kw)
            self.evidence_after_ack_only = True

        with mock.patch.object(FakeAppliances, "__init__", old_rule):
            got = run_seam_vector("reconcile", {**case, "steps": case["steps"] + [{"close": True}]})
        self.assertEqual(got["state"], "timed_out")


def _hub(app_id="lamp", **kw):
    hub = FakeAppliances(app_id, **kw)
    ctx = install_fake_appliances(hub)
    ctx.__enter__()
    return hub, ctx


class FakePolicyTests(unittest.TestCase):
    def setUp(self):
        self.hub = FakeAppliances("lamp")
        cm = install_fake_appliances(self.hub)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.hub.route = lambda ref, cmd: {"result": "accepted"}
        self.hub.add("lamp1", "lights/1", values={"online": True, "on": False})
        self.hub.add("feeder", "pet_feeder/1", values={"online": True, "last_fed_at": 1.0},
                     descriptor={"feed": {"max": 3}})

    def cmd(self, key, control, value, principal="admin", **kw):
        t = self.hub.ticket(key, control, value, principal=principal, request_id=kw.get("request_id"))
        return ap.client.command(key, control, value, t, **kw)

    def test_accepts_and_dispatches(self):
        res = self.cmd("lamp1", "power", True)
        self.assertEqual(res.state, "accepted")
        self.assertEqual(self.hub.commands[res.command_id]["state"], "dispatched")

    def test_ticket_rules(self):
        self.assertEqual(ap.client.command("lamp1", "power", True, None).reason, "needs_ticket")
        t = self.hub.ticket("lamp1", "power", True)
        self.assertEqual(ap.client.command("lamp1", "power", False, t).reason, "bad_ticket")
        self.assertEqual(ap.client.command("lamp1", "power", True, "bdhpt1.nope").reason, "bad_ticket")
        t = self.hub.ticket("lamp1", "power", True, ttl=1)
        self.hub.advance(2)
        self.assertEqual(ap.client.command("lamp1", "power", True, t).reason, "bad_ticket")
        t = self.hub.ticket("lamp1", "power", True)
        self.hub.sign_out()
        self.assertEqual(ap.client.command("lamp1", "power", True, t).reason, "bad_ticket")

    def test_grants(self):
        other = FakeAppliances("ui", grants=["appliances.read:lights/1"])
        other.add("lamp1", "lights/1", connector="lamp")
        with install_fake_appliances(other):
            t = other.ticket("lamp1", "power", True)
            self.assertEqual(ap.client.command("lamp1", "power", True, t).reason, "not_granted")
            self.assertEqual(len(ap.client.state()["appliances"]), 1)  # read is granted
        other = FakeAppliances("ui", grants=["appliances.control:lights/1.power"], auto_dispatch=False)
        other.add("lamp1", "lights/1", connector="lamp")
        with install_fake_appliances(other):
            self.assertEqual(ap.client.command("lamp1", "power", True, other.ticket("lamp1", "power", True)).state,
                             "accepted")
            t = other.ticket("lamp1", "brightness_pct", 5)
            self.assertEqual(ap.client.command("lamp1", "brightness_pct", 5, t).reason, "not_granted")
        third = FakeAppliances("ui", first_party=False, grants=["appliances.control:lights/1"])
        third.add("lamp1", "lights/1", connector="lamp")
        with install_fake_appliances(third):
            self.assertEqual(ap.client.command("lamp1", "power", True, third.ticket("lamp1", "power", True)).reason,
                             "not_granted")
        nobody = FakeAppliances("ui")  # own-binding rule: not its appliance
        nobody.add("lamp1", "lights/1", connector="lamp")
        with install_fake_appliances(nobody):
            with self.assertRaises(ap.HubError) as e:
                ap.client.state("lamp1")
            self.assertEqual(e.exception.code, "not_found")

    def test_guests(self):
        self.assertEqual(self.cmd("lamp1", "power", True, "guest").reason, "not_shared")
        self.hub.share("lamp1")
        self.assertEqual(self.cmd("lamp1", "power", True, "guest").state, "accepted")
        self.hub.share("feeder")
        self.assertEqual(self.cmd("feeder", "feed", 1, "guest").reason, "guest_not_allowed")
        self.hub.appliances["feeder"]["guests_can"].add("feed")
        self.assertEqual(self.cmd("feeder", "feed", 1, "guest").reason, "needs_screen")
        self.assertEqual(self.hub.confirm("feeder", "feed", 1, principal="guest")["state"], "accepted")

    def test_feed_needs_the_screen_and_the_descriptor(self):
        self.assertEqual(self.cmd("feeder", "feed", 1).reason, "needs_screen")
        self.assertEqual(self.hub.confirm("feeder", "feed", 4)["reason"], "invalid_value")
        res = self.hub.confirm("feeder", "feed", 3)
        self.assertEqual(self.hub.commands[res["command_id"]]["via"], "screen")

    def test_feed_cooldown_and_cap(self):
        first = self.hub.confirm("feeder", "feed", 1)
        self.assertEqual(self.hub.confirm("feeder", "feed", 1)["reason"], "rate_limited")
        self.assertAlmostEqual(ap.client.next_allowed("feeder", "feed"),
                               self.hub.commands[first["command_id"]]["issued_at"] + 120, places=3)
        for _ in range(5):
            self.hub.advance(121)
            self.assertEqual(self.hub.confirm("feeder", "feed", 1)["state"], "accepted")
        self.hub.advance(121)
        self.assertEqual(self.hub.confirm("feeder", "feed", 1)["reason"], "cap_reached")
        self.hub.advance(3600)
        self.assertEqual(self.hub.confirm("feeder", "feed", 1)["state"], "accepted")

    def test_guest_rate(self):
        self.hub.share("lamp1")
        for i in range(30):
            self.assertEqual(self.cmd("lamp1", "power", bool(i % 2), "guest").state, "accepted", i)
        self.assertEqual(self.cmd("lamp1", "power", True, "guest").reason, "rate_limited")
        self.assertEqual(self.cmd("lamp1", "power", True).state, "accepted")  # admins have their own quota

    def test_validation(self):
        self.assertEqual(self.cmd("lamp1", "brightness_pct", 0).reason, "invalid_value")
        self.assertEqual(self.cmd("lamp1", "color", "red").reason, "unknown_control")

    def test_consumer_shapes(self):
        state = ap.client.state("lamp1")["appliances"][0]
        self.assertEqual((state["key"], state["type"], state["values"]["on"]), ("lamp1", "lights/1", False))
        self.assertIn("observed_at", state)
        ap.report("lamp1", {"online": True, "on": True}, observed_at=self.hub.now())
        hist = ap.client.history("lamp1", "on", self.hub.now() - 60, self.hub.now() + 1)
        self.assertEqual(hist["points"][-1][1], True)
        res = self.cmd("lamp1", "power", False)
        self.assertEqual([c.command_id for c in ap.client.open_commands("lamp1")], [res.command_id])
        self.assertIsNone(ap.client.next_allowed("lamp1", "power"))
        self.assertEqual(ap.client.status(res.command_id).state, "dispatched")

    def test_no_connector(self):
        self.hub.route = None
        res = self.cmd("lamp1", "power", True)
        self.assertEqual(ap.client.status(res.command_id).reason, "no_connector")

    def test_replay_returns_the_original(self):
        a = self.cmd("lamp1", "power", True, request_id="r1")
        b = self.cmd("lamp1", "power", True, request_id="r1")
        self.assertEqual(a.command_id, b.command_id)
        self.assertEqual(len(self.hub.commands), 1)
        self.assertEqual(self.cmd("lamp1", "power", False, request_id="r1").reason, "request_id_reused")


class ClientRetryTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(ap, "COMMAND_RETRY_DELAY", 0)
        p.start()
        self.addCleanup(p.stop)
        self.hub = FakeAppliances("lamp", auto_dispatch=False)
        self.hub.add("lamp1", "lights/1")

    def command(self):
        return ap.client.command("lamp1", "power", True, self.hub.ticket("lamp1", "power", True))

    def test_in_process_faults(self):
        with install_fake_appliances(self.hub):
            self.hub.faults = ["before"]
            with self.assertLogs("bdh_sdk.appliances", "WARNING"):
                self.assertEqual(self.command().state, "accepted")
            self.hub.faults = ["before", "before"]
            with self.assertLogs("bdh_sdk.appliances", "WARNING"):
                res = self.command()
            self.assertEqual((res.state, res.reason), ("refused", "hub_unreachable"))
            self.hub.faults = ["after"]
            with self.assertLogs("bdh_sdk.appliances", "WARNING"):
                res = self.command()
            self.assertEqual(res.state, "accepted")
            self.assertEqual(len(self.hub.commands), 2)  # the replay didn't make a second one
            self.hub.faults = ["after", "before"]
            with self.assertLogs("bdh_sdk.appliances", "WARNING"):
                res = self.command()
            self.assertEqual((res.state, res.command_id), ("timed_out", None))  # "Not confirmed"
            self.assertEqual(len(self.hub.commands), 3)

    def _broker(self):
        spec = PluginSpec(id="lamp", app="lamp", connector="lamp", appliance_types=("lights/1",),
                          sources=("self",), lifecycle="always", permissions=("appliances.report",))
        broker = FakeBroker.for_plugin(spec, install=True).start()
        broker.appliance_hub = self.hub
        self.addCleanup(rpc.uninstall)
        return broker

    def test_real_502_retries_once_and_replays(self):
        broker = self._broker()
        self.addCleanup(broker.stop)
        self.hub.faults = ["after"]
        with self.assertLogs("bdh_sdk.appliances", "WARNING"):
            res = self.command()
        self.assertEqual(res.state, "accepted")
        self.assertEqual(len(broker.ops("appliances.command")), 2)
        self.assertEqual(len({p["request_id"] for p in broker.ops("appliances.command")}), 1)
        self.assertEqual(len(self.hub.commands), 1)

    def test_a_real_no_is_not_retried(self):
        broker = self._broker()
        self.addCleanup(broker.stop)
        broker.on("appliances.command", lambda p: (_ for _ in ()).throw(FakeBroker.Error("invalid", "bad", 400)))
        res = self.command()
        self.assertEqual((res.state, res.reason), ("refused", "hub_unreachable"))
        self.assertEqual(len(broker.ops("appliances.command")), 1)

    def test_connection_refused_twice_is_not_sent(self):
        broker = self._broker()
        url, token = broker.url, broker.token
        broker.stop()
        rpc.install(rpc.Client(url, token, retries=0))  # still pointed at the stopped broker
        with self.assertLogs("bdh_sdk.appliances", "WARNING"):
            res = self.command()
        self.assertEqual((res.state, res.reason), ("refused", "hub_unreachable"))
        self.assertEqual(self.hub.commands, {})

    def test_preflight_502_fails_closed_without_retry(self):
        # Barrier test (d), SDK side: a 5xx on the permit is never retried; the write doesn't happen.
        broker = self._broker()
        self.addCleanup(broker.stop)
        broker.on("appliances.preflight", lambda p: (_ for _ in ()).throw(FakeBroker.Error("x", "x", 502)))
        cmd = ap.Command("c1", "a1", "lamp1", "lights/1", "power", True, "admin", "page", time.time(),
                         time.time() + 10, 1, 0)
        with ap.execute_scope(cmd) as scope:
            with self.assertLogs("bdh_sdk.appliances", "WARNING"):
                refused = ap.preflight(cmd)
        self.assertEqual(refused.reason, "hub_unreachable")
        self.assertFalse(scope.passed)
        self.assertEqual(len(broker.ops("appliances.preflight")), 1)


# -- the signed execute endpoint -------------------------------------------------------------------

VENDOR = VendorDouble()
MODE = {}


def _execute(appliance, cmd):
    VENDOR.read()
    if not MODE.get("skip_preflight"):
        refused = ap.preflight(cmd)
        if refused:
            return refused
    VENDOR.write(cmd.control, cmd.value)
    if MODE.get("crash_after_write"):
        raise RuntimeError("vendor 500 after the write")
    if MODE.get("report", True):
        ap.report(appliance.key, {"online": True, "on": cmd.value}, command=cmd, sampled_at=time.time())
    if MODE.get("refuse_after_write"):
        return ap.Refused("offline")
    return ap.Accepted()


CONNECTOR = types.ModuleType("m5_lampconn")
CONNECTOR.execute = _execute
sys.modules["m5_lampconn"] = CONNECTOR
SPEC = PluginSpec(id="lamp", app="m5_lampconn", connector="m5_lampconn", appliance_types=("lights/1",),
                  sources=("self",), lifecycle="always", headless=True, permissions=("appliances.report",))


class ExecuteHarnessTests(unittest.TestCase):
    def setUp(self):
        global VENDOR
        VENDOR = VendorDouble()
        MODE.clear()
        self.hub = FakeAppliances("lamp")
        self.harness = ExecuteHarness(SPEC, self.hub, vendor=VENDOR)
        self.addCleanup(self.harness.close)
        self.ref = self.hub.add("lamp1", "lights/1", values={"online": True, "on": False})

    def command(self, value=True):
        return self.hub._op_command({"key": "lamp1", "control": "power", "value": value,
                                     "ticket": self.hub.ticket("lamp1", "power", value), "vid": self.hub.vid()})["command_id"]

    def test_happy_path_is_observed_with_one_write(self):
        cid = self.command()
        self.assertEqual(self.hub.status(cid).state, "observed")
        self.assertEqual(len(VENDOR.writes), 1)
        self.assertEqual(self.hub.writes_permitted(cid), 1)
        self.assertEqual(self.harness.sent[0][1:], (200, {"result": "accepted", "note": ""}))

    def test_write_without_preflight_is_caught(self):
        # Negative control: the harness must fail a connector that writes without the permit.
        MODE["skip_preflight"] = True
        with self.assertRaises(AssertionError) as e:
            self.command()
        self.assertIn("without a passed ap.preflight", str(e.exception))

    def test_accepted_without_preflight_answers_uncertain(self):
        MODE["skip_preflight"] = True
        self.harness.strict = False
        with self.assertLogs("bdh_sdk.runtime.commands", "ERROR"):
            cid = self.command()
        self.assertEqual(self.harness.sent[0][2], {"result": "uncertain"})
        # No permit, so its report is no evidence (§13.3): it never settles from it and times out.
        self.assertNotEqual(self.hub.status(cid).state, "observed")
        self.hub.advance(60)
        self.assertEqual(self.hub.status(cid).state, "timed_out")

    def test_refused_after_the_permit_is_uncertain(self):
        MODE.update(refuse_after_write=True, report=False)
        self.harness.strict = False
        with self.assertLogs("bdh_sdk.runtime.commands", "ERROR"):
            cid = self.command()
        self.assertEqual(self.harness.sent[0][2], {"result": "uncertain"})
        self.assertNotEqual(self.hub.status(cid).state, "refused")
        self.hub.advance(30)
        self.assertEqual(self.hub.status(cid).state, "timed_out")

    def test_crash_after_write_is_uncertain(self):
        MODE.update(crash_after_write=True, report=False)
        self.harness.strict = False
        with self.assertLogs("bdh_sdk.runtime.commands", "ERROR"):
            cid = self.command()
        self.assertEqual(self.harness.sent[0][2], {"result": "uncertain"})
        self.hub.advance(30)
        self.assertEqual(self.hub.status(cid).state, "timed_out")
        self.assertEqual(len(VENDOR.writes), 1)

    def test_fence(self):
        self.harness.fence_override = {"image": "sha256:" + "cd" * 32, "version": "0.0.0", "binding": 1}
        cid = self.command()
        self.assertEqual(self.hub.status(cid).reason, "fence_mismatch")
        self.assertEqual(VENDOR.writes, [])
        self.harness.fence_override = None
        with mock.patch.dict(os.environ, {"BDH_IMAGE_DIGEST": ""}):
            self.harness.strict = False
            with self.assertLogs("bdh_sdk.runtime.commands", "ERROR"):
                cid = self.command(False)
        self.assertEqual(self.hub.status(cid).reason, "fence_mismatch")
        self.assertEqual(VENDOR.writes, [])

    def test_tampered_or_unsigned_is_refused_before_the_handler(self):
        from bdh_sdk import identity

        self.hub.auto_dispatch = False
        cid = self.command()
        cmd = self.hub.begin(cid)
        raw = b'{"seam": 1}'
        headers = identity.signed_headers(self.harness.token, "POST", "/_bdh/appliances/execute", body=raw)
        self.harness.strict = False
        body = self.harness.body(self.ref, cmd)
        import json
        self.assertIsNone(self.harness.send(self.ref, cmd, raw=json.dumps(body).encode(), headers=headers))
        self.assertEqual(self.harness.sent[-1][1], 403)
        self.assertIsNone(self.harness.send(self.ref, cmd, raw=json.dumps(body).encode(), headers={}))
        self.assertEqual(self.harness.sent[-1][1], 403)
        self.assertEqual(VENDOR.reads, 0)

    def test_same_attempt_replay_writes_once(self):
        self.hub.auto_dispatch = False
        cid = self.command()
        cmd = self.hub.begin(cid)
        first = self.harness.send(self.ref, cmd)
        self.assertEqual(self.harness.send(self.ref, cmd), first)
        self.assertEqual(len(VENDOR.writes), 1)

    def test_busy_claim_store_refuses_before_any_io(self):
        blocker = Path(tempfile.mkdtemp()) / "file"
        blocker.write_text("x")
        commands.set_store(commands.ClaimStore(blocker / "commands.sqlite"))
        with self.assertLogs("bdh_sdk.runtime.commands", "WARNING"):
            cid = self.command()
        self.assertEqual(self.hub.status(cid).reason, "busy")
        self.assertEqual((VENDOR.reads, VENDOR.writes), (0, []))

    # -- the S4 permit barrier tests ---------------------------------------------------------------

    def test_a_stalled_attempt_before_the_permit(self):
        # (a) attempt 1 stalls before its preflight; attempt 2 takes the permit and writes. 1 write.
        self.hub.auto_dispatch = False
        cid = self.command()
        stall, stalled = threading.Event(), threading.Event()

        def hook(what):
            if not stalled.is_set():
                stalled.set()
                stall.wait(5)

        VENDOR.read_hook = hook
        t = threading.Thread(target=self.hub.dispatch, args=(cid,))
        t.start()
        self.assertTrue(stalled.wait(5))
        self.hub.dispatch(cid)
        stall.set()
        t.join(5)
        self.assertEqual(len(VENDOR.writes), 1)
        self.assertEqual(self.hub.writes_permitted(cid), 1)
        self.assertEqual([a for a, ans in self.hub.preflights],
                         [a["id"] for a in reversed(self.hub.commands[cid]["attempts"])])
        self.assertEqual(self.hub.preflights[-1][1], {"ok": False, "reason": "stale_attempt"})
        self.assertEqual(self.hub.status(cid).state, "observed")

    def test_b_a_lost_result_after_the_permit(self):
        # (b) attempt 1 takes the permit and writes; its answer is lost. No second write.
        MODE["report"] = False
        self.hub.auto_dispatch = False
        cid = self.command()
        self.hub.dispatch(cid, drop_ack=True)
        self.assertEqual(len(VENDOR.writes), 1)
        self.hub.dispatch(cid)  # the hub won't start another attempt
        self.assertEqual(len(self.hub.commands[cid]["attempts"]), 1)
        cmd2 = self.hub.begin(cid, force=True)
        self.assertEqual(self.harness.send(self.ref, cmd2), {"result": "accepted", "note": ""})  # local guard
        commands.set_store(commands.ClaimStore(Path(tempfile.mkdtemp()) / "c.sqlite"))  # lost local data
        cmd3 = self.hub.begin(cid, force=True)
        answer = self.harness.send(self.ref, cmd3)
        self.assertEqual(answer["reason"], "already_permitted")
        self.hub.ack(cmd3.attempt_id, answer)
        self.assertEqual(len(VENDOR.writes), 1)
        self.hub.advance(30)
        self.assertEqual(self.hub.status(cid).state, "timed_out")

    def test_c_restart_between_permit_and_write(self):
        # (c) the container restarts after the permit was recorded: no write after it.
        self.hub.auto_dispatch = False
        cid = self.command()
        cmd = self.hub.begin(cid)
        claims = commands._store
        self.assertEqual(claims.claim(cmd, 1), ("run", None))
        self.assertIsNone(claims.permit(cmd))
        commands.set_store(commands.ClaimStore(claims.path, boot_id="after-restart"))
        self.harness.strict = False
        self.assertEqual(self.harness.send(self.ref, cmd), {"result": "uncertain"})  # the replay
        cmd2 = self.hub.begin(cid, force=True)
        self.assertEqual(self.harness.send(self.ref, cmd2), {"result": "uncertain"})  # a new attempt
        self.assertEqual(VENDOR.writes, [])

    def test_report_before_ack(self):
        # S16.6 test 1 through the endpoint: the connector reports before answering.
        self.hub.auto_dispatch = False
        cid = self.command()
        cmd = self.hub.begin(cid)
        answer = self.harness.send(self.ref, cmd)
        self.assertEqual(self.hub.commands[cid]["state"], "accepted")  # evidence stored, not used yet
        self.hub.ack(cmd.attempt_id, answer)
        self.assertEqual(self.hub.status(cid).state, "observed")
        self.assertNotIn("timed_out", self.hub.history_of(cid))


class SendByAtEveryWaitTests(unittest.TestCase):
    """The send-by time passing at any wait or commit before the vendor call means zero vendor writes.

    The clock (``ap._clock``) is stepped past ``send_by`` at exactly one point per run: the vendor read,
    the claim commit, the hub's preflight answer and the permit commit. Then a forced later attempt
    must not write either (the permit stays used).
    """

    POINTS = ("read", "claim", "preflight_answer", "permit_commit")

    def setUp(self):
        global VENDOR
        VENDOR = VendorDouble()
        MODE.clear()
        self.hub = FakeAppliances("lamp")
        self.harness = ExecuteHarness(SPEC, self.hub, vendor=VENDOR)
        self.addCleanup(self.harness.close)
        self.ref = self.hub.add("lamp1", "lights/1", values={"online": True, "on": False})
        self.hub.auto_dispatch = False
        self.now = time.time()
        p = mock.patch.object(ap, "_clock", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def _run(self, point):
        cid = self.hub._op_command({"key": "lamp1", "control": "power", "value": True,
                                    "ticket": self.hub.ticket("lamp1", "power", True), "vid": self.hub.vid()})["command_id"]
        cmd = self.hub.begin(cid)
        fired = []

        def late(where):
            if where == point and not fired:
                fired.append(where)
                self.now = cmd.send_by + 1

        claims = commands.store()
        claim, permit, hub_preflight = claims.claim, claims.permit, self.hub.preflight

        def wrap(where, fn):
            def run(*a, **kw):
                out = fn(*a, **kw)
                late(where)
                return out
            return run

        VENDOR.read_hook = lambda what: late("read")
        with mock.patch.object(claims, "claim", wrap("claim", claim)), \
                mock.patch.object(claims, "permit", wrap("permit_commit", permit)), \
                mock.patch.object(self.hub, "preflight", wrap("preflight_answer", hub_preflight)):
            answer = self.harness.send(self.ref, cmd)
        VENDOR.read_hook = None
        return cid, answer, fired

    def test_late_at_every_point_writes_nothing(self):
        for point in self.POINTS:
            with self.subTest(point=point):
                self.now = time.time()
                cid, answer, fired = self._run(point)
                self.assertEqual(fired, [point])  # the clock really moved there
                self.assertEqual((answer["result"], answer.get("reason")), ("refused", "deadline"))
                self.assertEqual(VENDOR.writes, [])
                # A forced later attempt can't write under the used permit (or past send-by) either.
                cmd2 = self.hub.begin(cid, force=True)
                again = self.harness.send(self.ref, cmd2)
                self.assertNotEqual(again.get("result"), "accepted")
                self.assertEqual(VENDOR.writes, [])

    def test_permit_stays_used_after_a_late_commit(self):
        cid, answer, _ = self._run("permit_commit")
        self.assertEqual(answer.get("reason"), "deadline")
        self.assertEqual(self.hub.commands[cid]["permit"], self.hub.commands[cid]["attempts"][0]["id"])
        self.now = time.time()  # even with time back in hand, the permit is gone
        cmd2 = self.hub.begin(cid, force=True)
        self.assertEqual(self.harness.send(self.ref, cmd2)["reason"], "already_permitted")
        self.assertEqual(VENDOR.writes, [])

    def test_control_in_time_writes_once(self):
        # Negative control: with no point late, the same path writes exactly once.
        cid, answer, fired = self._run("never")
        self.assertEqual((fired, answer["result"]), ([], "accepted"))
        self.assertEqual(len(VENDOR.writes), 1)


class CommandResultParseTests(unittest.TestCase):
    """``CommandResult.from_dict`` across every state: only ``refused`` may lack a command id."""

    BAD_IDS = {"missing": ..., "null": None, "empty": "", "int": 7, "list": ["c1"], "control_char": "c\x001",
               "too_long": "c" * 300}

    def _d(self, state, cid):
        d = {"state": state, "reason": "send_error" if state in ("failed", "refused") else None, "at": 1.0}
        if cid is not ...:
            d["command_id"] = cid
        return d

    def test_every_state_with_a_valid_id_parses(self):
        for state in ap.STATES:
            with self.subTest(state=state):
                self.assertEqual(ap.CommandResult.from_dict(self._d(state, "c1")).command_id, "c1")
                self.assertEqual(ap.CommandResult.from_dict({"id": "c1", "state": state,
                                                             "reason": self._d(state, 1)["reason"]}).command_id, "c1")

    def test_a_command_state_without_a_valid_id_is_malformed(self):
        for state in ap.STATES:
            if state == "refused":
                continue
            for name, cid in self.BAD_IDS.items():
                with self.subTest(state=state, id=name):
                    with self.assertRaises(ValueError):
                        ap.CommandResult.from_dict(self._d(state, cid))

    def test_a_refusal_may_have_no_id_but_not_a_bad_one(self):
        for name, cid in self.BAD_IDS.items():
            with self.subTest(id=name):
                if name in ("missing", "null"):
                    self.assertIsNone(ap.CommandResult.from_dict(self._d("refused", cid)).command_id)
                else:
                    with self.assertRaises(ValueError):
                        ap.CommandResult.from_dict(self._d("refused", cid))

    def test_every_state_is_covered(self):
        self.assertEqual(set(ap.STATES), {"accepted", "dispatched", "observed", "confirmed", "timed_out",
                                          "refused", "failed"})


class _RawBroker:
    """A socket server that answers ``/rpc/appliances.command`` in one way per request.

    ``mode`` is one mode for every request, or a list: request N gets ``mode[N]`` (the last repeats).
    """

    def __init__(self, mode):
        self.modes = [mode] if isinstance(mode, str) else list(mode)
        self.requests, self.stop, self.lock = [], threading.Event(), threading.Lock()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.02)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/_broker"
        self.threads = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(2)
        for t in self.threads:
            t.join(2)
        self.sock.close()

    def _serve(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except (socket.timeout, OSError):
                continue
            t = threading.Thread(target=self._one, args=(conn,), daemon=True)
            t.start()
            self.threads.append(t)

    def _one(self, conn):
        with conn:
            conn.settimeout(2)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            length = int(next((ln.split(b":")[1] for ln in head.split(b"\r\n")
                               if ln.lower().startswith(b"content-length")), b"0"))
            while len(body) < length:
                body += conn.recv(65536)
            path = head.split(b" ")[1].decode()
            if not path.endswith("/rpc/appliances.command"):
                # Not ours (a stray background caller): never counts towards the mode order.
                self._answer(conn, "http_404_json")
                return
            with self.lock:
                n = len(self.requests)
                self.requests.append(json.loads(body))
            self._answer(conn, self.modes[min(n, len(self.modes) - 1)])

    def _answer(self, conn, m):
        def http(status, body, length=None, ctype="application/json"):
            conn.sendall(b"HTTP/1.1 %d X\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                         % (status, ctype.encode(), len(body) if length is None else length) + body)

        if m == "timeout_after_send":
            time.sleep(0.8)  # past the client's 0.5 s, after it sent everything
        elif m == "reset_after_send":
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        elif m == "truncated_body":
            http(200, b'{"ok": true, "result": {"command_id": "c1", "sta', length=80)
        elif m == "non_json_200":
            http(200, b"<html>ok</html>", ctype="text/html")
        elif m == "empty_200":
            http(200, b"")
        elif m == "wrong_schema_200_list":
            http(200, b"[1, 2]")
        elif m == "wrong_schema_200_no_ok":
            http(200, b'{"result": {"command_id": "c1", "state": "accepted"}}')
        elif m == "wrong_schema_200_ok_false":
            http(200, b'{"ok": false, "error": {"code": "invalid"}}')
        elif m == "wrong_schema_200_bad_result":
            http(200, b'{"ok": true, "result": {"state": "sideways"}}')
        elif m == "http_500_json":
            http(500, b'{"ok": false, "error": {"code": "error", "message": "boom"}}')
        elif m == "http_500_html":
            http(500, b"<html>boom</html>", ctype="text/html")
        elif m == "http_502":
            http(502, b"bad gateway", ctype="text/plain")
        elif m == "http_503_json":
            http(503, b'{"ok": false, "error": {"code": "unavailable"}}')
        elif m == "http_404_html":
            http(404, b"<html>nope</html>", ctype="text/html")
        elif m == "readable_no_400":
            http(400, b'{"ok": false, "error": {"code": "invalid", "message": "bad value"}}')
        elif m == "http_400_reason":
            http(400, b'{"ok": false, "error": {"code": "bad_ticket", "message": "used"}}')
        elif m == "http_401_json":
            http(401, b'{"ok": false, "error": {"code": "unauthorized", "message": "no token"}}')
        elif m == "http_403_json":
            http(403, b'{"ok": false, "error": {"code": "forbidden", "message": "token disabled"}}')
        elif m == "http_404_json":
            http(404, b'{"ok": false, "error": {"code": "not_found", "message": "no such op"}}')
        elif m == "http_409_reused":
            http(409, b'{"ok": false, "error": {"code": "request_id_reused", "message": "other value"}}')
        elif m == "http_429_json":
            http(429, b'{"ok": false, "error": {"code": "rate_limited", "message": "slow down"}}')
        elif m == "fresh_refusal_200":
            http(200, b'{"ok": true, "result": {"command_id": null, "state": "refused", "reason": "rate_limited"}}')
        elif m == "refusal_request_id_only":
            http(200, b'{"ok": true, "result": {"command_id": null, "state": "refused", "reason": "rate_limited",'
                      b' "request_id": "r-1"}}')
        elif m == "replayed_refusal_other_id":
            http(200, b'{"ok": true, "result": {"command_id": null, "state": "refused", "reason": "rate_limited",'
                      b' "request_id": "r-2", "replayed": true}}')
        elif m == "replayed_refusal":
            http(200, b'{"ok": true, "result": {"command_id": null, "state": "refused", "reason": "rate_limited",'
                      b' "request_id": "r-1", "replayed": true}}')
        elif m == "no_id_observed":
            http(200, b'{"ok": true, "result": {"state": "observed"}}')
        elif m == "no_id_accepted":
            http(200, b'{"ok": true, "result": {"state": "accepted", "request_id": "r-1"}}')
        elif m == "null_id_dispatched":
            http(200, b'{"ok": true, "result": {"command_id": null, "state": "dispatched"}}')
        elif m == "empty_id_observed":
            http(200, b'{"ok": true, "result": {"command_id": "", "state": "observed"}}')
        elif m == "wrong_type_id_observed":
            http(200, b'{"ok": true, "result": {"command_id": 7, "state": "observed"}}')
        elif m == "malformed_id_failed":
            http(200, b'{"ok": true, "result": {"command_id": "c\\u00001", "state": "failed", "reason": "send_error"}}')
        elif m == "too_long_id_timed_out":
            http(200, b'{"ok": true, "result": {"command_id": "' + b"c" * 300 + b'", "state": "timed_out"}}')
        elif m == "bad_id_refusal_replayed":
            http(200, b'{"ok": true, "result": {"command_id": 7, "state": "refused", "reason": "rate_limited",'
                      b' "request_id": "r-1", "replayed": true}}')
        elif m == "other_request_observed":
            http(200, b'{"ok": true, "result": {"command_id": "c9", "state": "observed", "request_id": "r-2"}}')
        elif m == "other_request_refused":
            http(200, b'{"ok": true, "result": {"command_id": null, "state": "refused", "reason": "rate_limited",'
                      b' "request_id": "r-2"}}')
        elif m == "request_id_null_observed":
            http(200, b'{"ok": true, "result": {"command_id": "c9", "state": "observed", "request_id": null}}')
        elif m == "other_request_accepted":
            http(200, b'{"ok": true, "result": {"command_id": "c2", "state": "accepted", "request_id": "r-2"}}')
        elif m == "success_accepted":
            http(200, b'{"ok": true, "result": {"command_id": "c1", "state": "accepted"}}')
        elif m == "success_replayed":
            http(200, b'{"ok": true, "result": {"command_id": "c1", "state": "dispatched", "request_id": "r-1",'
                      b' "replayed": true}}')
        else:
            raise AssertionError(m)


class TransportFailureTests(unittest.TestCase):
    """Every way ``client.command`` can fail to get a readable answer, through the real rpc client.

    Only two are definitely not sent (no connection was ever made); every other one may hide a
    command the hub took, so it must never read "Not sent": it retries once with the same request
    id and then shows "Not confirmed".
    """

    NOT_SENT = ("connect_refused", "connect_timeout")
    MAYBE_SENT = ("timeout_after_send", "reset_after_send", "truncated_body", "non_json_200", "empty_200",
                  "wrong_schema_200_list", "wrong_schema_200_no_ok", "wrong_schema_200_ok_false",
                  "wrong_schema_200_bad_result", "http_500_json", "http_500_html", "http_502", "http_503_json",
                  "http_404_html", "no_id_observed", "no_id_accepted", "null_id_dispatched", "empty_id_observed",
                  "wrong_type_id_observed", "malformed_id_failed", "too_long_id_timed_out",
                  "bad_id_refusal_replayed", "other_request_accepted", "other_request_observed",
                  "other_request_refused", "replayed_refusal_other_id", "request_id_null_observed")
    #: Readable ok envelopes that aren't a valid answer to *this* request (the rpc layer passes them):
    #: a bad result, or one that echoes another request_id.
    BAD_RESULTS = ("wrong_schema_200_bad_result", "no_id_observed", "no_id_accepted", "null_id_dispatched",
                   "empty_id_observed", "wrong_type_id_observed", "malformed_id_failed", "too_long_id_timed_out",
                   "bad_id_refusal_replayed", "other_request_accepted", "other_request_observed",
                   "other_request_refused", "replayed_refusal_other_id", "request_id_null_observed")

    def setUp(self):
        p = mock.patch.object(ap, "COMMAND_RETRY_DELAY", 0)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(rpc.uninstall)

    def _command(self, url, retried=True):
        rpc.install(rpc.Client(url, "tok", retries=0, timeout=0.5))
        if not retried:
            with self.assertNoLogs("bdh_sdk.appliances", "WARNING"):
                return ap.client.command("lamp1", "power", True, "bdhpt1.x", request_id="r-1")
        with self.assertLogs("bdh_sdk.appliances", "WARNING"):
            return ap.client.command("lamp1", "power", True, "bdhpt1.x", request_id="r-1")

    def _words(self, res):
        return ap.result_text(res.state, res.reason).words

    def test_definitely_not_sent(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()  # nothing listens: refused
        res = self._command(f"http://127.0.0.1:{port}/_broker")
        self.assertEqual((res.state, res.reason, self._words(res)), ("refused", "hub_unreachable", "Not sent"))

        server = _RawBroker("readable_no_400")
        self.addCleanup(server.close)

        def no_connect(conn):
            raise TimeoutError("timed out")  # the connect timed out: no byte left

        with mock.patch("http.client.HTTPConnection.connect", no_connect):
            res = self._command(server.url)
        self.assertEqual((res.state, res.reason, self._words(res)), ("refused", "hub_unreachable", "Not sent"))
        self.assertEqual(server.requests, [])

    def test_maybe_sent_is_never_not_sent(self):
        for mode in self.MAYBE_SENT:
            with self.subTest(mode=mode):
                server = _RawBroker(mode)
                try:
                    res = self._command(server.url)
                finally:
                    server.close()
                self.assertEqual((res.state, res.command_id), ("timed_out", None))
                self.assertEqual(self._words(res), "Not confirmed")
                self.assertNotEqual(self._words(res), "Not sent")
                # One retry, with the same request id, and only then "Not confirmed".
                self.assertEqual([r["request_id"] for r in server.requests], ["r-1", "r-1"])

    # Answers a retry can get after the first attempt may have been sent, besides MAYBE_SENT.
    READABLE_NOS = ("readable_no_400", "http_400_reason", "http_401_json", "http_403_json", "http_404_json",
                    "http_409_reused", "http_429_json")
    UNATTRIBUTED_REFUSALS = ("fresh_refusal_200", "refusal_request_id_only")
    #: The only retry answers that settle a maybe-sent first attempt, and what they settle it to.
    SETTLES = {"success_accepted": ("accepted", None), "success_replayed": ("dispatched", None),
               "replayed_refusal": ("refused", "rate_limited")}
    #: What each answer that is valid for this request means as the FIRST reply (no retry).
    FIRST_ANSWERS = {
        "readable_no_400": ("refused", "hub_unreachable"), "http_400_reason": ("refused", "bad_ticket"),
        "http_401_json": ("refused", "hub_unreachable"), "http_403_json": ("refused", "hub_unreachable"),
        "http_404_json": ("refused", "hub_unreachable"), "http_409_reused": ("refused", "request_id_reused"),
        "http_429_json": ("refused", "rate_limited"), "fresh_refusal_200": ("refused", "rate_limited"),
        "refusal_request_id_only": ("refused", "rate_limited"), "success_accepted": ("accepted", None),
        "success_replayed": ("dispatched", None), "replayed_refusal": ("refused", "rate_limited")}

    @property
    def ANSWERS(self):
        return self.MAYBE_SENT + self.READABLE_NOS + self.UNATTRIBUTED_REFUSALS + tuple(self.SETTLES)

    def test_every_mode_is_classified(self):
        self.assertFalse(set(self.NOT_SENT) & set(self.MAYBE_SENT))
        everything = self.ANSWERS
        self.assertEqual(len(everything), len(set(everything)))
        modes = {ln.split('"')[1] for ln in Path(__file__).read_text(encoding="utf-8").splitlines()
                 if ln.strip().startswith(("if m == \"", "elif m == \""))}
        self.assertEqual(modes, set(everything))
        # Every answer is either maybe-sent or has a defined meaning as a first reply, never both.
        self.assertEqual(set(self.FIRST_ANSWERS), set(everything) - set(self.MAYBE_SENT))

    def test_first_reply_is_checked_like_a_retry(self):
        # The same answer set as the first reply. One valid for this request is the result, with no
        # retry; anything else (another request's id included) is maybe sent and goes to the retry.
        for first in self.ANSWERS:
            with self.subTest(first=first):
                server = _RawBroker([first, "success_accepted"])
                try:
                    res = self._command(server.url, retried=first not in self.FIRST_ANSWERS)
                finally:
                    server.close()
                if first in self.FIRST_ANSWERS:
                    self.assertEqual((res.state, res.reason), self.FIRST_ANSWERS[first])
                    self.assertEqual(len(server.requests), 1)
                else:
                    # Retried with the same request id and settled by the retry's command, never
                    # by the first reply (an "observed" for r-2 must not read "Fed.").
                    self.assertEqual((res.state, res.command_id), ("accepted", "c1"))
                    self.assertEqual([r["request_id"] for r in server.requests], ["r-1", "r-1"])

    def test_retry_matrix_only_a_command_or_a_replayed_record_settles_it(self):
        # Every maybe-sent first attempt (another request's answer included) x every answer. Only a
        # command, or a refusal the hub marks as the replay of this request_id, changes "Not
        # confirmed"; a readable 4xx (a token disabled before the replay lookup), a fresh refusal,
        # another request's answer or another failure never reads "Not sent".
        retries = self.ANSWERS
        for first in self.MAYBE_SENT:
            for retry in retries:
                with self.subTest(first=first, retry=retry):
                    server = _RawBroker([first, retry])
                    try:
                        res = self._command(server.url)
                    finally:
                        server.close()
                    self.assertEqual([r["request_id"] for r in server.requests], ["r-1", "r-1"])
                    if retry in self.SETTLES:
                        self.assertEqual((res.state, res.reason), self.SETTLES[retry])
                    else:
                        self.assertEqual((res.state, res.reason, res.command_id), ("timed_out", None, None))
                        self.assertEqual(self._words(res), "Not confirmed")

    def test_control_a_readable_no_after_a_definite_not_sent_is_refused(self):
        # Negative control: when the first attempt never connected, nothing may have been sent, so
        # the retry's readable no (and a fresh refusal) is the answer.
        for retry, want in (("http_403_json", ("refused", "hub_unreachable")),
                            ("http_429_json", ("refused", "rate_limited")),
                            ("fresh_refusal_200", ("refused", "rate_limited"))):
            with self.subTest(retry=retry):
                server = _RawBroker(retry)
                real, calls = http.client.HTTPConnection.connect, []

                def first_fails(conn, real=real, calls=calls):
                    calls.append(1)
                    if len(calls) == 1:
                        raise ConnectionRefusedError("refused")
                    return real(conn)

                try:
                    with mock.patch("http.client.HTTPConnection.connect", first_fails):
                        res = self._command(server.url)
                finally:
                    server.close()
                self.assertEqual((res.state, res.reason), want)
                self.assertEqual(len(server.requests), 1)

    def test_control_a_readable_no_is_refused_without_retry(self):
        # Negative control: the hub's readable no is a real refusal, sent once and never retried.
        server = _RawBroker("readable_no_400")
        self.addCleanup(server.close)
        rpc.install(rpc.Client(server.url, "tok", retries=0, timeout=0.5))
        res = ap.client.command("lamp1", "power", True, "bdhpt1.x", request_id="r-1")
        self.assertEqual((res.state, res.reason), ("refused", "hub_unreachable"))
        self.assertEqual(len(server.requests), 1)

    def test_rpc_errors_say_maybe_sent(self):
        for mode in self.MAYBE_SENT:
            if mode in self.BAD_RESULTS:
                continue  # a readable envelope: the SDK's CommandResult check catches it (above)
            for deadline in (None, 5.0):  # _send and the deadline-bound _send_by
                with self.subTest(mode=mode, deadline=deadline):
                    server = _RawBroker(mode)
                    try:
                        with self.assertRaises(rpc.BrokerError) as e:
                            rpc.Client(server.url, "tok", retries=0, timeout=0.5).call(
                                "appliances.command", {},
                                deadline=None if deadline is None else time.monotonic() + deadline)
                    finally:
                        server.close()
                    self.assertTrue(e.exception.maybe_sent)

    def test_rpc_connect_failures_say_not_sent(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        for deadline in (None, 5.0):
            with self.subTest(deadline=deadline):
                with self.assertRaises(rpc.BrokerError) as e:
                    rpc.Client(f"http://127.0.0.1:{port}/_broker", "tok", retries=0, timeout=0.5).call(
                        "appliances.command", {}, deadline=None if deadline is None else time.monotonic() + deadline)
                self.assertFalse(e.exception.maybe_sent)

    def test_bad_results_are_rpc_successes(self):
        # Control for the skip above: the rpc layer hands these over; only the SDK's one answer
        # check (_command_answer, used for every reply) rejects them.
        for mode in self.BAD_RESULTS:
            with self.subTest(mode=mode):
                server = _RawBroker(mode)
                try:
                    answer = rpc.Client(server.url, "tok", retries=0, timeout=0.5).call("appliances.command", {})
                finally:
                    server.close()
                with self.assertRaises(ValueError):
                    ap._command_answer(answer, "r-1")

    def test_maybe_sent_is_keyword_only(self):
        with self.assertRaises(TypeError):
            rpc.BrokerError("m", "c", 500, None, None, True)


if __name__ == "__main__":
    unittest.main()
