"""bdh_sdk.testing.appliances: the fake hub, the seam vectors and the signed execute harness (seam S4-S16)."""
import os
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
        ap.report(appliance.key, {"online": True, "on": cmd.value}, command=cmd)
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
                                     "ticket": self.hub.ticket("lamp1", "power", value)})["command_id"]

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
        self.assertEqual(self.hub.status(cid).state, "observed")  # its evidence still counts (S16.5)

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


if __name__ == "__main__":
    unittest.main()
