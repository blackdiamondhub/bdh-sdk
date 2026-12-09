"""0.67.0b1, plan §13.1: every control has exactly one settlement class, and only an explicit
``observe=None`` is class C ("no sensor"). Nothing reaches C by omission or fall-through."""
import copy
import pickle
import unittest

from bdh_sdk import appliance_contracts as ac
from bdh_sdk.appliance_contracts import ControlDef

STATE = {"type": "bool", "kind": "state", "label": "On"}
ACTION = {"type": "int", "kind": "action", "label": "Go", "min": 1, "max": 3}


class ObserveRequiredTests(unittest.TestCase):
    def test_a_control_without_observe_is_refused(self):
        for d in (STATE, ACTION, {"type": "object", "kind": "action", "fields": {}}):
            with self.subTest(d=d):
                with self.assertRaisesRegex(ValueError, "observe must be given"):
                    ControlDef.from_dict(d)
                with self.assertRaisesRegex(ValueError, "observe must be given"):
                    ControlDef(**{k: v for k, v in d.items()})

    def test_an_explicit_none_is_class_c(self):
        self.assertEqual(ControlDef.from_dict({**STATE, "observe": None}).settle_class, ac.SETTLE_NO_SENSOR)
        self.assertEqual(ControlDef(type="bool", kind="action", observe=None).settle_class, "C")

    def test_the_classes(self):
        eq = {"sensor": "on", "equals": "value", "within": 10}
        ch = {"sensor": "last", "changes": True, "within": 60}
        table = (({**STATE, "observe": eq}, "A"), ({**ACTION, "observe": eq}, "A"),
                 ({**ACTION, "observe": ch}, "B"), ({**STATE, "observe": None}, "C"),
                 ({**ACTION, "observe": None}, "C"))
        for d, want in table:
            with self.subTest(d=d):
                self.assertEqual(ControlDef.from_dict(d).settle_class, want)

    def test_malformed_observe_is_a_validation_error_never_a_class(self):
        for obs in ({}, {"sensor": "on"}, {"sensor": "on", "within": 10},
                    {"sensor": "on", "equals": "value", "changes": True, "within": 10},
                    {"sensor": "on", "equals": "other", "within": 10},
                    {"sensor": "on", "changes": False, "within": 10},
                    {"sensor": "on", "equals": "value", "within": 10, "extra": 1},
                    {"equals": "value", "within": 10}, "on", [], False, 0):
            with self.subTest(obs=obs), self.assertRaises(ValueError):
                ControlDef.from_dict({**ACTION, "observe": obs})
        with self.assertRaises(ValueError):  # a state can't settle on "it changed"
            ControlDef.from_dict({**STATE, "observe": {"sensor": "on", "changes": True, "within": 10}})

    def test_round_trips_keep_the_class(self):
        for d in ({**STATE, "observe": None}, {**ACTION, "observe": {"sensor": "s", "changes": True, "within": 5}}):
            c = ControlDef.from_dict(d)
            for clone in (ControlDef.from_dict(c.to_dict()), copy.deepcopy(c), pickle.loads(pickle.dumps(c))):
                self.assertEqual(clone.settle_class, c.settle_class)
                self.assertEqual(clone, c)
            self.assertIn("observe", c.to_dict())

    def test_every_base_control_has_one_class(self):
        want = {("lights/1", "power"): "A", ("lights/1", "brightness_pct"): "A", ("pet_feeder/1", "feed"): "B"}
        for cid, contract in ac.BASE.items():
            for name, ctl in contract.controls.items():
                with self.subTest(contract=cid, control=name):
                    self.assertIn(ctl.settle_class, ("A", "B", "C"))
                    if (cid, name) in want:
                        self.assertEqual(ctl.settle_class, want[(cid, name)])
                    if cid == "water_heater/1":
                        self.assertEqual(ctl.settle_class, "A")

    def test_an_extension_control_without_observe_is_refused(self):
        ext = {"id": "acme.lights/1", "title": "Acme lights", "extends": "lights/1", "owner": "acme",
               "sensors": {"acme_scene": {"kind": "str"}},
               "controls": {"acme_scene_set": {"type": "bool", "kind": "action", "label": "Scene"}}}
        with self.assertRaisesRegex(ValueError, "observe must be given"):
            ac.validate_extension(ext, "acme")
        ext["controls"]["acme_scene_set"]["observe"] = None
        c = ac.validate_extension(ext, "acme")
        self.assertEqual(ac.effective(c).controls["acme_scene_set"].settle_class, "C")

    def test_an_extension_observing_an_undeclared_sensor_is_refused(self):
        ext = {"id": "acme.lights/1", "title": "Acme lights", "extends": "lights/1", "owner": "acme",
               "sensors": {}, "controls": {"acme_go": {"type": "bool", "kind": "action", "label": "Go",
                                                       "observe": {"sensor": "acme_nope", "changes": True,
                                                                   "within": 10}}}}
        with self.assertRaisesRegex(ValueError, "unknown sensor"):
            ac.effective(ac.validate_extension(ext, "acme"))


if __name__ == "__main__":
    unittest.main()
