"""0.67 settlement (plan §13): ``confirmed`` for controls with no sensor, a final ``dispatched``, the
``execute_results`` handshake and report sample times, as the fake hub settles them like the real one."""
import time
import unittest

from bdh_sdk import appliances as ap
from bdh_sdk.appliance_contracts import ControlDef
from bdh_sdk.testing.appliances import CLOSE_GRACE, CONFIRM_WINDOW, FakeAppliances, install_fake_appliances

EXT = ap.register_extension({
    "id": "lamp.lights/1", "title": "Lamp lights", "extends": "lights/1", "owner": "lamp", "sensors": {},
    "controls": {"lamp_scene": {"kind": "action", "type": "bool", "label": "Scene", "observe": None,
                                "guest": False, "alert_external": False, "rate": {"cap": "60/min"}}},
})


class _Base(unittest.TestCase):
    def setUp(self):
        self.hub = FakeAppliances("lamp")
        cm = install_fake_appliances(self.hub)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.hub.add("lamp1", "lamp.lights/1", values={"online": True, "on": False})
        self.answer = ap.Accepted()
        self.sampled = "after"
        self.preflights = []
        self.hub.on_preflight = self.preflights.append
        self.hub.serve(self.execute)

    def execute(self, appliance, cmd):
        refused = ap.preflight(cmd)
        if refused:
            return refused
        if cmd.control == "power" and self.sampled != "skip":
            at = {"after": self.hub.now(), "before": self.hub.now() - 30, "none": None}[self.sampled]
            ap.report(appliance.key, {"online": True, "on": cmd.value}, command=cmd, sampled_at=at)
        return self.answer

    def cmd(self, control, value=True):
        t = self.hub.ticket("lamp1", control, value)
        return ap.client.command("lamp1", control, value, t)

    def close(self):
        self.hub.advance(CONFIRM_WINDOW + CLOSE_GRACE + 30)


class ConfirmedTests(_Base):
    def test_confirmed_settles_a_control_with_no_sensor(self):
        self.answer = ap.Confirmed()
        res = self.cmd("lamp_scene")
        got = self.hub.status(res.command_id)
        self.assertEqual(got.state, "confirmed")
        self.assertTrue(got.final)
        self.assertEqual(ap.result_text(got.state, app="Lamp").detail, "Confirmed by Lamp")

    def test_preflight_says_execute_results_2(self):
        self.cmd("lamp_scene")
        self.assertEqual(self.preflights[0].get("execute_results"), ap.EXECUTE_RESULTS_LEVEL)
        self.assertEqual(ap.EXECUTE_RESULTS_LEVEL, 2)

    def test_negative_legacy_connector_confirmed_is_only_sent(self):
        # A connector whose preflight didn't say execute_results 2 can't confirm: final "Sent".
        self.hub.on_preflight = lambda p: p.pop("execute_results", None)
        self.answer = ap.Confirmed()
        res = self.cmd("lamp_scene")
        self.assertEqual(self.hub.status(res.command_id).state, "dispatched")
        self.close()
        got = self.hub.status(res.command_id)
        self.assertEqual((got.state, got.final, got.ended), ("dispatched", True, True))

    def test_accepted_on_no_sensor_ends_a_final_sent(self):
        res = self.cmd("lamp_scene")
        pending = self.hub.status(res.command_id)
        self.assertFalse(pending.final)
        self.close()
        got = self.hub.status(res.command_id)
        self.assertEqual((got.state, got.final), ("dispatched", True))
        self.assertNotEqual(self.hub.commands[res.command_id]["state"], "timed_out")
        # A final Sent has no waiting line; a pending one keeps it.
        self.assertEqual(ap.result_text("dispatched", final=True, waiting="Checking…").detail, "")
        self.assertEqual(ap.result_text("dispatched", waiting="Checking…").detail, "Checking…")

    def test_confirmed_on_a_control_with_a_sensor_is_an_accepted(self):
        self.answer = ap.Confirmed()
        self.sampled = "none"  # no evidence: only the reading may settle it
        res = self.cmd("power")
        self.assertEqual(self.hub.status(res.command_id).state, "dispatched")
        self.close()
        self.assertEqual(self.hub.status(res.command_id).state, "timed_out")

    def test_older_reader_sees_confirmed_as_a_final_sent(self):
        self.answer = ap.Confirmed()
        res = self.cmd("lamp_scene")
        old = self.hub.consumer("command_status", {"id": res.command_id, "reasons": 1})
        self.assertEqual((old["state"], old.get("final")), ("dispatched", True))
        new = self.hub.consumer("command_status", {"id": res.command_id, "reasons": 2})
        self.assertEqual(new["state"], "confirmed")

    def test_confirmed_without_a_preflight_answers_uncertain(self):
        from bdh_sdk.runtime import commands
        cmd = ap.Command("c1", "a1", "lamp1", "lamp.lights/1", "lamp_scene", True, "admin", "page",
                         time.time(), time.time() + 10, 1, 0)
        with ap.execute_scope(cmd) as scope:
            scope.blocked = None  # as commands.run sets it; no preflight was called, so passed is False
            with self.assertLogs("bdh_sdk", "ERROR"):
                out = commands._answer(scope, cmd, ap.Confirmed())
        self.assertEqual(out["result"], "uncertain")


class SampleTimeTests(_Base):
    def test_sample_after_the_permit_observes(self):
        res = self.cmd("power")
        self.assertEqual(self.hub.status(res.command_id).state, "observed")

    def test_negative_sample_before_the_permit_is_not_evidence(self):
        self.sampled = "before"
        res = self.cmd("power")
        self.assertEqual(self.hub.status(res.command_id).state, "dispatched")
        self.close()
        self.assertEqual(self.hub.status(res.command_id).state, "timed_out")

    def test_report_without_a_sample_time_is_not_evidence(self):
        self.sampled = "none"
        res = self.cmd("power")
        self.close()
        self.assertEqual(self.hub.status(res.command_id).state, "timed_out")
        self.assertTrue(self.hub.reports[-1]["report_sample_time"])
        self.assertNotIn("sampled_at", self.hub.reports[-1])
        self.assertTrue(self.hub.appliances["lamp1"]["values"]["on"])  # the values still count

    def test_report_payload(self):
        ap.report("lamp1", {"online": True}, sampled_at=123.0)
        self.assertEqual((self.hub.reports[-1]["report_sample_time"], self.hub.reports[-1]["sampled_at"]),
                         (True, 123.0))


class ReadingTests(_Base):
    """§13.3 readings, as the hub settles them (BlackDiamondHub ``appliances/tests/test_h2_settle.py``
    ``ClassATests``; same test names): a plain report, naming no command, settles an open class-A command
    when it carries the frozen sensor sampled after the permit. The shared seam vectors (``S13.3 …``)
    script the same cases."""

    def setUp(self):
        super().setUp()
        self.sampled = "skip"  # the connector reports nothing bound: only plain readings can settle

    def sent(self):
        res = self.cmd("power")
        self.assertEqual(self.hub.status(res.command_id).state, "dispatched")
        return res.command_id

    def permitted_at(self, cid):
        return self.hub.commands[cid]["attempts"][-1]["permitted_at"]

    def test_ack_then_a_reading(self):
        cid = self.sent()
        ap.report("lamp1", {"online": True, "on": True}, sampled_at=self.hub.now())
        got = self.hub.status(cid)
        self.assertEqual((got.state, got.value_observed), ("observed", True))
        self.assertEqual([e["source"] for e in self.hub.commands[cid]["attempts"][-1]["evidence"]], ["reading"])

    def test_a_reading_with_another_value_settles_nothing(self):
        cid = self.sent()
        ap.report("lamp1", {"online": True, "on": False}, sampled_at=self.hub.now())
        self.assertEqual(self.hub.status(cid).state, "dispatched")

    def test_a_pre_permit_sample_is_not_evidence(self):
        cid = self.sent()
        ap.report("lamp1", {"online": True, "on": True}, sampled_at=self.permitted_at(cid) - 5)
        self.assertEqual(self.hub.status(cid).state, "dispatched")
        self.assertEqual(self.hub.commands[cid]["attempts"][-1]["evidence"], [])

    def test_a_067_report_without_a_sample_time_is_not_evidence(self):
        cid = self.sent()
        ap.report("lamp1", {"online": True, "on": True})
        self.assertEqual(self.hub.status(cid).state, "dispatched")
        self.assertTrue(self.hub.appliances["lamp1"]["values"]["on"])  # the value still counts as data

    def test_a_066_report_counts_from_receipt_not_its_own_time(self):
        cid = self.sent()
        self.hub.report("lamp", {"key": "lamp1", "values": {"on": True}, "observed_at": self.permitted_at(cid) - 30})
        self.assertEqual(self.hub.status(cid).state, "dispatched")
        self.hub.report("lamp", {"key": "lamp1", "values": {"on": True}, "observed_at": self.hub.now() + 3600})
        self.assertEqual(self.hub.status(cid).state, "observed")
        ev = self.hub.commands[cid]["attempts"][-1]["evidence"][0]["observed_at"]
        self.assertLessEqual(ev, self.hub.now())

    def test_a_reading_for_another_appliance_settles_nothing(self):
        self.hub.add("lamp2", "lamp.lights/1", values={"online": True, "on": False})
        cid = self.sent()
        ap.report("lamp2", {"online": True, "on": True}, sampled_at=self.hub.now())
        self.assertEqual(self.hub.status(cid).state, "dispatched")

    def test_a_reading_after_observe_by_settles_nothing(self):
        cid = self.sent()
        ap.report("lamp1", {"online": True, "on": True}, sampled_at=self.hub.commands[cid]["observe_by"] + 1)
        self.assertEqual(self.hub.status(cid).state, "dispatched")
        self.assertEqual(self.hub.commands[cid]["attempts"][-1]["evidence"], [])  # not stored (store_evidence)

    def test_a_reading_before_the_ack_waits_for_it(self):
        hub = FakeAppliances("lamp", auto_dispatch=False)
        with install_fake_appliances(hub):
            hub.add("lamp1", "lamp.lights/1", values={"online": True, "on": False})
            hub.serve(lambda appliance, cmd: ap.preflight(cmd) or ap.Accepted())
            res = ap.client.command("lamp1", "power", True, hub.ticket("lamp1", "power", True))
            cmd = hub.begin(res.command_id)
            hub.preflight("lamp", {"attempt_id": cmd.attempt_id, "binding_gen": cmd.binding_gen,
                                   "auth_epoch": cmd.auth_epoch})
            ap.report("lamp1", {"online": True, "on": True}, sampled_at=hub.now())
            self.assertEqual(hub.status(res.command_id).state, "accepted")  # still sending: waits
            hub.ack(cmd.attempt_id, {"result": "accepted"})
            self.assertEqual(hub.status(res.command_id).state, "observed")

    def test_a_rebind_before_reconcile_settles_nothing(self):
        hub = FakeAppliances("lamp", auto_dispatch=False)
        with install_fake_appliances(hub):
            hub.add("lamp1", "lamp.lights/1", values={"online": True, "on": False})
            hub.serve(lambda appliance, cmd: ap.preflight(cmd) or ap.Accepted())
            res = ap.client.command("lamp1", "power", True, hub.ticket("lamp1", "power", True))
            cmd = hub.begin(res.command_id)
            hub.preflight("lamp", {"attempt_id": cmd.attempt_id, "binding_gen": cmd.binding_gen,
                                   "auth_epoch": cmd.auth_epoch})
            ap.report("lamp1", {"online": True, "on": True}, sampled_at=hub.now())
            self.assertTrue(hub.commands[res.command_id]["attempts"][-1]["evidence"])
            hub.rebind("lamp1")
            hub.ack(cmd.attempt_id, {"result": "accepted"})
            self.assertEqual(hub.status(res.command_id).state, "dispatched")

    def test_a_reading_through_another_binding_is_not_stored(self):
        cid = self.sent()
        self.hub.rebind("lamp1")
        ap.report("lamp1", {"online": True, "on": True}, sampled_at=self.hub.now())
        self.assertEqual(self.hub.commands[cid]["attempts"][-1]["evidence"], [])

    def test_a_class_b_command_never_settles_from_a_reading(self):
        hub = FakeAppliances("pk")
        with install_fake_appliances(hub):
            hub.add("feeder", "pet_feeder/1", values={"online": True, "last_fed_at": 1000})
            hub.serve(lambda appliance, cmd: ap.preflight(cmd) or ap.Accepted())
            cid = hub.confirm("feeder", "feed", 1)["command_id"]  # a feed is confirmed on the screen (S14)
            self.assertEqual(hub.commands[cid]["settle_class"], "B")
            self.assertEqual(hub.status(cid).state, "dispatched")
            ap.report("feeder", {"online": True, "last_fed_at": hub.now(), "last_fed_portions": 1},
                      sampled_at=hub.now())
            self.assertEqual(hub.status(cid).state, "dispatched")


class FreezeTests(_Base):
    """§13.5: a command settles by the class and observe rule frozen when it was accepted, not by a
    contract rebuilt while it runs."""

    def rebuild(self, observe):
        ext = {**EXT.to_dict(), "controls": {"lamp_scene": {**EXT.controls["lamp_scene"].to_dict(),
                                                            "observe": observe}}}
        ap.register_extension(ext)
        self.addCleanup(ap.register_extension, EXT)

    def test_a_no_sensor_command_stays_class_c_after_a_rebuild_adds_a_sensor(self):
        self.hub.auto_dispatch = False
        self.answer = ap.Confirmed()
        res = self.cmd("lamp_scene")
        self.rebuild({"sensor": "on", "equals": "value", "within": 10})
        self.assertEqual(ap.contract("lamp.lights/1").controls["lamp_scene"].settle_class, "A")
        self.hub.dispatch(res.command_id)
        self.assertEqual(self.hub.status(res.command_id).state, "confirmed")

    def test_a_class_a_command_stays_class_a_after_a_rebuild_drops_its_sensor(self):
        self.rebuild({"sensor": "on", "equals": "value", "within": 10})
        self.hub.auto_dispatch = False
        self.answer = ap.Confirmed()
        res = self.cmd("lamp_scene")
        ap.register_extension(EXT)  # the next build: no sensor (class C)
        self.hub.dispatch(res.command_id)
        self.assertEqual(self.hub.status(res.command_id).state, "dispatched")  # a confirmed is only accepted
        self.close()
        self.assertEqual(self.hub.status(res.command_id).state, "timed_out")


class WireTests(unittest.TestCase):
    def test_final_dispatched_round_trips(self):
        r = ap.CommandResult.from_dict({"command_id": "c", "state": "dispatched", "final": True})
        self.assertTrue(r.final)
        self.assertEqual(r.to_dict()["final"], True)
        self.assertNotIn("final", ap.CommandResult.from_dict({"command_id": "c", "state": "dispatched"}).to_dict())
        self.assertFalse(ap.CommandResult.from_dict({"command_id": "c", "state": "dispatched"}).final)
        self.assertNotIn("final", ap.CommandResult.from_dict({"command_id": "c", "state": "observed",
                                                              "final": True}).to_dict())

    def test_confirmed_is_final(self):
        self.assertIn("confirmed", ap.FINAL_STATES)
        self.assertEqual(ap.Confirmed().to_dict()["result"], "confirmed")

    def test_state_control_cannot_observe_changes(self):
        with self.assertRaises(ValueError):
            ControlDef.from_dict({"kind": "state", "type": "bool", "label": "On",
                                  "observe": {"sensor": "on", "changes": True, "within": 10}})
