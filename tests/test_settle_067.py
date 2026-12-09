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
        if cmd.control == "power":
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
