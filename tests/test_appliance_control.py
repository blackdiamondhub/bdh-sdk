"""M3's appliance control pieces: typed device commands, translate answers, result words, grants and
the water_heater/1 controls."""
import json
import re
import unittest
from pathlib import Path

from bdh_sdk import appliance_contracts as ac
from bdh_sdk import appliances as ap
from bdh_sdk import plugins

ROOT = Path(__file__).resolve().parents[1]


def _mapping(**roles):
    base = {"upper": ap.Role("sensor", "upper_tank_temperature")}
    return ap.MappingSpec("esphome", "econet", {**base, **roles})


class DeviceCommandTests(unittest.TestCase):
    def test_climate_round_trips(self):
        for cmd in (ap.ClimateCmd("heater", preset="High Demand"), ap.ClimateCmd("heater", target_c=55),
                    ap.ClimateCmd("heater", mode="auto", preset="Off"), ap.SelectCmd("vacation", "Permanent")):
            with self.subTest(cmd):
                back = ap.device_command_from_dict(json.loads(json.dumps(cmd.to_dict())))
                self.assertEqual(back, cmd)
                self.assertIs(type(back), type(cmd))
        self.assertEqual(ap.ClimateCmd("heater", target_c=55).to_dict(),
                         {"kind": "climate", "role": "heater", "target_c": 55.0})

    def test_climate_refuses_bad_fields(self):
        for kw in ({}, {"mode": "eco"}, {"target_c": True}, {"target_c": float("nan")}, {"target_c": 400},
                   {"preset": ""}, {"preset": "x" * 81}, {"preset": "a\nb"}):
            with self.subTest(kw), self.assertRaises(ValueError):
                ap.ClimateCmd("heater", **kw)
        with self.assertRaises(ValueError):
            ap.ClimateCmd("Heater!", preset="Off")

    def test_select_refuses_bad_option(self):
        for option in ("", None, 3, "x" * 201):
            with self.subTest(option), self.assertRaises(ValueError):
                ap.SelectCmd("vacation", option)

    def test_from_dict_refuses_unknown_kinds_and_keys(self):
        for d in ({"kind": "service", "role": "x", "service": "water_heater.set"},
                  {"kind": "climate", "role": "heater", "preset": "Off", "entity_id": "climate.other"},
                  {"kind": "select", "role": "v", "option": "Off", "target_c": 3}, [], "climate"):
            with self.subTest(d), self.assertRaises(ValueError):
                ap.device_command_from_dict(d)


class TranslationTests(unittest.TestCase):
    MAPPING = _mapping(heater=ap.Role("climate", "water_heater", command=True),
                       vacation=ap.Role("select", "vacation", command=True),
                       mode_text=ap.Role("text_sensor", "mode"),
                       other_climate=ap.Role("climate", "other"))

    def test_to_dict_takes_one_command_or_a_list(self):
        self.assertEqual(ap.translation_to_dict(ap.SelectCmd("vacation", "Off")),
                         {"commands": [{"kind": "select", "role": "vacation", "option": "Off"}]})
        self.assertEqual(ap.translation_to_dict([]), {"commands": []})
        for bad in (None, "x", [{"kind": "select"}], [ap.SelectCmd("v", "Off")] * (ap.MAX_COMMANDS + 1)):
            with self.subTest(bad), self.assertRaises(TypeError):
                ap.translation_to_dict(bad)

    def test_from_dict_checks_roles_against_the_approved_mapping(self):
        ok = ap.translation_from_dict({"commands": [{"kind": "climate", "role": "heater", "preset": "Eco Mode"}]},
                                      self.MAPPING)
        self.assertEqual(ok, [ap.ClimateCmd("heater", preset="Eco Mode")])
        for role, kind in (("missing", "select"), ("mode_text", "select"), ("other_climate", "climate"),
                           ("vacation", "climate"), ("heater", "select")):
            body = {"commands": [{"kind": kind, "role": role,
                                  **({"option": "Off"} if kind == "select" else {"preset": "Off"})}]}
            with self.subTest(role=role, kind=kind), self.assertRaises(ValueError):
                ap.translation_from_dict(body, self.MAPPING)
        # Without a mapping only the shape is checked (the hub always passes one).
        self.assertEqual(len(ap.translation_from_dict({"commands": [{"kind": "select", "role": "x",
                                                                     "option": "y"}]})), 1)

    def test_from_dict_refusals(self):
        with self.assertRaises(ac.CommandError) as cm:
            ap.translation_from_dict({"refused": "not_ready", "message": "No entity info yet."})
        self.assertEqual(cm.exception.reason, "not_ready")
        for body in ({"refused": "not_granted"}, {"commands": "x"}, {"commands": [{}] * 5}, [], None):
            with self.subTest(body), self.assertRaises(ValueError):
                ap.translation_from_dict(body)

    def test_command_role_only_on_command_domains(self):
        with self.assertRaises(ValueError):
            ap.Role("sensor", "setpoint", command=True)
        with self.assertRaises(ValueError):
            ap.Role("climate", "water_heater", command="yes")

    def test_read_only_role_dict_is_unchanged(self):
        # An approved read-only mapping keeps its digest: "command" appears only when set.
        self.assertNotIn("command", ap.Role("climate", "water_heater").to_dict())
        role = ap.Role("climate", "water_heater", command=True)
        self.assertTrue(role.to_dict()["command"])
        self.assertEqual(ap.Role.from_dict(role.to_dict()), role)
        self.assertEqual(ap.MappingSpec.from_dict(self.MAPPING.to_dict()), self.MAPPING)


class ResultWordsTests(unittest.TestCase):
    def test_every_state_and_reason_has_words(self):
        self.assertEqual(set(ap.REASON_WORDS), set(ap.REASONS))
        self.assertEqual(len(ap.REASONS), len(set(ap.REASONS)))
        for state in ap.STATES:
            reasons = {"refused": [r for r in ap.REASONS if r not in ap.FAILED_REASONS],
                       "failed": list(ap.FAILED_REASONS)}.get(state, [None])
            for reason in reasons:
                with self.subTest(state=state, reason=reason):
                    t = ap.result_text(state, reason)
                    for text in (t.words, t.detail):
                        self.assertNotRegex(text, r"[a-z]+_[a-z_]+", "a code reached the words")
                        self.assertNotIn("BDH", text)
                    self.assertIn(t.tone, ("pending", "good", "warn", "bad", "neutral"))
                    self.assertTrue(t.words)

    def test_unknown_codes_raise(self):
        for state, reason in (("bogus", None), ("refused", "bogus"), ("refused", None),
                              ("refused", "not_applied"), ("failed", "deadline"), ("failed", None)):
            with self.subTest(state=state, reason=reason), self.assertRaises(ValueError):
                ap.result_text(state, reason)

    def test_plan_words(self):
        """The §7.1 table (UX 1-4)."""
        R = ap.result_text
        self.assertEqual(R("accepted").to_dict(),
                         {"icon": "spinner", "words": "Sending", "tone": "pending", "detail": ""})
        self.assertEqual(R("dispatched", waiting="Waiting for the water heater").detail,
                         "Waiting for the water heater")
        self.assertEqual((R("dispatched").words, R("dispatched").tone), ("Sent", "good"))
        self.assertEqual(R("observed", observed="55 °C · 2:05 PM").to_dict(),
                         {"icon": "check", "words": "Set", "tone": "good", "detail": "55 °C · 2:05 PM"})
        self.assertEqual(R("observed", done="Fed").words, "Fed")
        t = R("timed_out", device="heater")
        self.assertEqual((t.words, t.tone, t.detail),
                         ("Not confirmed", "warn", "It may still change. This shows the heater's next reading."))
        self.assertEqual(R("timed_out").detail, "It may still change. This shows the next reading.")
        self.assertEqual(R("timed_out", unconfirmed="Check the bowl.").detail, "Check the bowl.")
        t = R("failed", "not_applied", observed="The heater is on Energy Saver")
        self.assertEqual((t.words, t.tone, t.detail), ("Not set", "bad", "The heater is on Energy Saver"))
        self.assertEqual(R("failed", "not_applied").detail, "The device shows another value.")
        t = R("failed", "superseded")
        self.assertEqual((t.words, t.tone, t.icon), ("Replaced by a newer change", "neutral", "info"))
        t = R("refused", "rate_limited")
        self.assertEqual((t.words, t.tone, t.detail), ("Not changed: too many changes", "neutral",
                                                       "Try again shortly."))
        self.assertEqual(R("refused", "authority_changed").words,
                         "Not changed: who can change it was updated just now")
        self.assertEqual(R("refused", "writes_disabled").words, "Not allowed: control is off for this hub")
        t = R("refused", "handoff_timeout")
        self.assertEqual((t.words, t.tone, t.icon), ("Not sent", "bad", "x"))
        self.assertEqual(R("refused", "send_error").detail, "Couldn't send it. Try again.")

    def test_control_failed_is_a_family(self):
        self.assertIn(ap.CONTROL_FAILED, ap.FAMILIES)
        self.assertTrue(ap.valid_family("control_failed"))


class PermissionGrammarTests(unittest.TestCase):
    def test_valid(self):
        for perm in ("appliances.read:water_heater/1", "appliances.read:*", "appliances.history:*",
                     "appliances.history:gemstone.lights/1", "appliances.control:water_heater/1",
                     "appliances.control:water_heater/1.mode", "appliances.control:water_heater/1.*",
                     "appliances.control:gemstone.lights/1.gemstone_pattern"):
            with self.subTest(perm):
                self.assertTrue(plugins.valid_permission(perm))

    def test_invalid(self):
        for perm in ("appliances.control:*", "appliances.control:*.mode", "appliances.read:water_heater/1.mode",
                     "appliances.control:water_heater", "appliances.control:water_heater/0",
                     "appliances.write:water_heater/1", "appliances.control:Water_heater/1",
                     "appliances.control:water_heater/1.mode.x", "appliances.read:"):
            with self.subTest(perm):
                self.assertFalse(plugins.valid_permission(perm))

    def test_covers(self):
        covers = plugins.appliance_permission_covers
        self.assertTrue(covers("appliances.control:water_heater/1", "control", "water_heater/1", "mode"))
        self.assertTrue(covers("appliances.control:water_heater/1.*", "control", "water_heater/1", "mode"))
        self.assertTrue(covers("appliances.control:water_heater/1.mode", "control", "water_heater/1", "mode"))
        self.assertFalse(covers("appliances.control:water_heater/1.mode", "control", "water_heater/1",
                                "setpoint"))
        self.assertFalse(covers("appliances.control:water_heater/1", "control", "lights/1", "power"))
        self.assertFalse(covers("appliances.read:water_heater/1", "control", "water_heater/1", "mode"))
        self.assertFalse(covers("appliances.read:water_heater/1", "history", "water_heater/1"))
        self.assertTrue(covers("appliances.read:*", "read", "water_heater/1"))
        # "*" never covers a sensitive contract; naming it does.
        self.assertFalse(covers("appliances.read:*", "read", "lock/1", sensitivity="sensitive"))
        self.assertTrue(covers("appliances.read:lock/1", "read", "lock/1", sensitivity="sensitive"))
        self.assertFalse(covers("ha.read:sensor.*", "read", "water_heater/1"))
        self.assertIsNone(plugins.parse_appliance_permission("appliances.control:*"))

    def test_spec_accepts_the_grants(self):
        spec = plugins.PluginSpec(id="hpwh_ui", app="hpwh_ui", permissions=(
            "appliances.read:water_heater/1", "appliances.control:water_heater/1.mode"))
        self.assertIn("appliances.control:water_heater/1.mode", spec.manifest()["permissions"])


class WaterHeaterContractTests(unittest.TestCase):
    """water_heater/1's controls as plan §2B says (S1 base types row)."""

    C = ap.contract("water_heater/1")

    def test_controls(self):
        c = self.C
        self.assertEqual(c.rate, {"appliance_cap": "20/h"})
        self.assertEqual(set(c.controls), {"mode", "setpoint", "vacation"})
        self.assertEqual(c.sensors["mode_setting"].kind, ac.STR)
        self.assertEqual(c.sensors["vacation_on"].kind, ac.BOOL)
        mode, sp, vac = c.controls["mode"], c.controls["setpoint"], c.controls["vacation"]
        self.assertEqual(mode.values, ["off", "eco", "heat_pump", "high_demand", "electric"])
        self.assertEqual((sp.min, sp.max, sp.step, sp.unit), (40, 70, None, "°C"))
        self.assertEqual(sp.tolerance, 0.5)
        self.assertEqual(mode.rate, {"admin": "6/h", "hub": "6/h"})
        self.assertEqual(sp.rate, {"admin": "12/h", "hub": "6/h"})
        self.assertEqual(vac.rate, {"admin": "6/h", "hub": "6/h"})
        for name, ctl, sensor in (("mode", mode, "mode_setting"), ("setpoint", sp, "setpoint"),
                                  ("vacation", vac, "vacation_on")):
            with self.subTest(name):
                self.assertEqual(ctl.kind, "state")
                self.assertEqual(ctl.observe["sensor"], sensor)
                self.assertEqual(ctl.observe["within"], 60)
                self.assertFalse(ctl.guest)
                self.assertIsNone(ctl.confirm)
                self.assertTrue(ctl.alert_external)

    def test_the_board_grid_passes_the_contract(self):
        # The board's own grid (§7.3): 110 °F, then whole °C to 60. The connector refuses off-grid values.
        grid = [round((110 - 32) * 5 / 9, 2)] + list(range(44, 61))
        for v in grid:
            with self.subTest(v):
                self.assertEqual(ac.check_command(self.C, "setpoint", v), v)
        for v in (39.9, 70.1, "55", True):
            with self.subTest(v), self.assertRaises(ac.CommandError):
                ac.check_command(self.C, "setpoint", v)

    def test_readback_tolerance_covers_whole_fahrenheit(self):
        """Every grid value survives the board's whole-°F storage within the tolerance (§5.6)."""
        grid = [(110 - 32) * 5 / 9] + list(range(44, 61))
        for v in grid:
            f = v * 9 / 5 + 32
            for stored in (round(f), int(f)):
                back = (stored - 32) * 5 / 9
                with self.subTest(v=v, stored=stored):
                    self.assertLessEqual(abs(back - v), self.C.controls["setpoint"].tolerance)


class SeamTableTests(unittest.TestCase):
    def test_reason_lists_match_the_seam(self):
        text = (ROOT / "docs" / "appliance-seam.md").read_text(encoding="utf-8")
        s2 = text[text.index("**Closed reason enum**"):text.index("**`already_permitted` is attempt-level")]
        named = set(re.findall(r"`([a-z_]+)`", s2)) - {"refused", "failed", "timed_out"}
        self.assertEqual(named, set(ap.REASONS))

    def test_every_base_type_has_a_row(self):
        text = (ROOT / "docs" / "appliance-seam.md").read_text(encoding="utf-8")
        table = text[text.index("**Base types**"):text.index("## S2.")]
        rows = set(re.findall(r"^\| `([a-z_]+/[0-9]+)` \|", table, re.M))
        self.assertEqual(rows, set(ac.BASE))

    def test_generator_row_names_every_sensor_and_enum_value(self):
        text = (ROOT / "docs" / "appliance-seam.md").read_text(encoding="utf-8")
        row = next(line for line in text.splitlines() if line.startswith("| `generator/1` |"))
        named = set(re.findall(r"`([a-z_]+)`", row))
        g = ac.BASE["generator/1"]
        for word in (*g.sensors, *ac.GENERATOR_STATES, *ac.EXERCISE_RESULTS):
            with self.subTest(word):
                self.assertIn(word, named)


class GeneratorContractTests(unittest.TestCase):
    """``generator/1``: a monitor-only base type, and a vendor extension of it (generac)."""

    G = ac.BASE["generator/1"]

    def ext(self, **over):
        d = {"id": "generac.generator/1", "title": "Generac generator", "extends": "generator/1",
             "owner": "generac", "sensors": {
                 "generac_protection_hours": {"kind": "num", "unit": "h"},
                 "generac_status_text": {"kind": "str"},
                 "generac_alarm_label": {"kind": "str"},
                 "generac_exercise_set_minutes": {"kind": "num", "unit": "min"},
                 "generac_link": {"kind": "str"},
                 "generac_subscription": {"kind": "str"},
             }}
        d.update(over)
        return d

    def test_shape(self):
        self.assertEqual(self.G.owner, "hub")
        self.assertIsNone(self.G.extends)
        self.assertEqual(self.G.sensitivity, "normal")
        self.assertEqual(self.G.controls, {})
        self.assertEqual(self.G.required, ("online", "state"))
        units = {k: d.unit for k, d in self.G.sensors.items() if d.unit}
        self.assertEqual(units, {"battery_v": "V", "run_hours": "h", "exercise_minutes": "min"})
        kinds = {k: d.kind for k, d in self.G.sensors.items()}
        self.assertEqual(kinds["fault_codes"], ac.LIST)
        self.assertEqual({k for k, v in kinds.items() if v == ac.STR}, {"state", "exercise_result"})
        for k in ("last_seen_at", "exercise_due_at", "exercise_started_at", "next_exercise_at"):
            self.assertEqual(kinds[k], ac.NUM, k)

    def test_enums_are_distinct_lower_case_words(self):
        for values in (ac.GENERATOR_STATES, ac.EXERCISE_RESULTS):
            self.assertEqual(len(values), len(set(values)))
            for v in values:
                self.assertRegex(v, r"^[a-z_]+$")
        self.assertIn("unknown", ac.GENERATOR_STATES)
        self.assertIn("unconfirmed", ac.EXERCISE_RESULTS)

    def test_round_trip_and_stable_digest(self):
        again = ac.Contract.from_dict(json.loads(json.dumps(self.G.to_dict())))
        self.assertEqual(again.to_dict(), self.G.to_dict())
        self.assertEqual(ac.schema_digest(again), ac.schema_digest(self.G))

    def test_sensor_view_and_decoded_values(self):
        t = ap.get_type("generator/1")
        self.assertEqual(t.required, ("online", "state"))
        full = {"online": True, "state": "ready", "running": False, "utility_lost": None,
                "battery_v": 14.7, "run_hours": 77.0, "last_seen_at": 1765000000.0,
                "exercise_due_at": None, "exercise_result": None, "exercise_started_at": None,
                "exercise_minutes": None, "next_exercise_at": 1765652640.0, "maintenance_due": False,
                "fault_codes": []}
        ap.Decoded(full).check("generator/1")
        for bad in ({"running": "yes"}, {"battery_v": "14.7"}, {"fault_codes": "E1"}, {"volts": 1.0}):
            with self.subTest(bad), self.assertRaises(ValueError):
                ap.Decoded({**full, **bad}).check("generator/1")

    def test_a_sensors_only_extension_is_valid_and_needs_no_review(self):
        ext = ac.validate_extension(self.ext(), "generac")
        eff = ac.effective(ext)
        self.assertEqual(eff.id, "generac.generator/1")
        self.assertIn("battery_v", eff.sensors)
        self.assertIn("generac_link", eff.sensors)
        self.assertEqual(eff.controls, {})
        self.assertEqual(ac.authority_changes(None, ext), [])
        more = self.ext()
        more["sensors"] = {**more["sensors"], "generac_fuel": {"kind": "str"}}
        self.assertTrue(ac.is_additive(ext, ac.Contract.from_dict(more)))
        self.assertEqual(ac.authority_changes(ext, ac.Contract.from_dict(more)), [])

    def test_extension_rules_still_apply(self):
        with self.assertRaises(ValueError):  # another app's namespace
            ac.validate_extension(self.ext(), "kohler")
        with self.assertRaises(ValueError):  # sensor without the owner prefix
            ac.validate_extension(self.ext(sensors={"protection_hours": {"kind": "num"}}), "generac")
        with self.assertRaises(ValueError):  # a base type can't be declared by an app
            ac.validate_extension({**self.ext(), "id": "generator/2", "extends": None}, "generac")


if __name__ == "__main__":
    unittest.main()
