import json
import unittest
from unittest import mock

from bdh_sdk import appliances as ap
from bdh_sdk import rpc
from bdh_sdk.plugins import PluginSpec
from bdh_sdk.testing import FakeBroker


def _roundtrip(obj):
    return type(obj).from_dict(json.loads(json.dumps(obj.to_dict())))


HOWTO = ap.HowTo("Clean the air filter", ["Pull it out", "Rinse it"], "https://example.com/manual")
SIGNAL = ap.Signal("T132", ap.VENDOR_ALARM, ap.PROBLEM, True, "The element isn't heating.",
                   guest_text="Hot water may run short.", howto=HOWTO, facts={"raw": "T132"},
                   explains=[ap.NOT_HEATING])


class TypesTests(unittest.TestCase):
    def test_round_trips(self):
        mapping = ap.MappingSpec("esphome", "econet", {
            "upper": ap.Role("sensor", "upper_tank_temperature"),
            "alarm": ap.Role("text_sensor", "alarm_1", required=False, help="Alarm text"),
        }, freshness={"upper": 300})
        snapshot = ap.Snapshot("esphome", {
            "upper": ap.RoleState(48.5, {"unit_of_measurement": "°C"}, 1764633600),
            "alarm": ap.RoleState("S131", {}, 1764633601.5),
        }, changed=["upper"])
        decoded = ap.Decoded({"upper_tank_temp": 48.5, "online": True, "alarm_codes": ("S131",),
                              "mode": None},
                             events=[ap.Event("draw", 1764633600, {"litres": 40})],
                             signals=[SIGNAL, ap.Signal("S131", ap.MAINTENANCE, ap.MAINTENANCE, False, "")],
                             observed_at=1764633601.5)
        for obj in (mapping, snapshot, decoded, ap.ApplianceRef("hpwh", "water_heater/1", "Water heater")):
            with self.subTest(type(obj).__name__):
                self.assertEqual(_roundtrip(obj), obj)
        self.assertEqual(decoded.to_dict()["values"]["alarm_codes"], ["S131"])
        self.assertEqual(snapshot.changed, ("upper",))
        self.assertEqual(SIGNAL.explains, ("not_heating",))
        self.assertEqual(mapping.freshness_for("upper"), 300)
        self.assertEqual(mapping.freshness_for("alarm"), 600)

    def test_role_matches_suffix_or_whole_object_id(self):
        role = ap.Role("sensor", "upper_tank_temperature")
        self.assertTrue(role.matches("sensor.upper_tank_temperature"))
        self.assertTrue(role.matches("sensor.econet_hpwh_upper_tank_temperature"))
        self.assertFalse(role.matches("sensor.econet_hpwhupper_tank_temperature"))
        self.assertFalse(role.matches("number.econet_upper_tank_temperature"))
        self.assertFalse(role.matches(None))

    def test_maintenance_never_raises_the_verdict(self):
        self.assertEqual([ap.verdict_for(s) for s in ap.SEVERITIES],
                         [ap.GOOD, ap.CHECK, ap.PROBLEM, ap.PROBLEM])
        self.assertLess(ap.severity_rank(ap.CHECK), ap.severity_rank(ap.CRITICAL))
        with self.assertRaises(ValueError):
            ap.severity_rank("urgent")

    def test_rejects_bad_values(self):
        bad = [
            lambda: ap.HowTo("Clean", ["Rinse"], "http://example.com/manual"),
            lambda: ap.HowTo("Clean", ["Rinse"], "javascript:alert(1)"),
            lambda: ap.HowTo("Clean", []),
            lambda: ap.HowTo("Clean", "Rinse"),
            lambda: ap.Signal("bad code!", ap.OFFLINE, ap.CHECK, True, "x"),
            lambda: ap.Signal("X1", "Not-A-Family", ap.CHECK, True, "x"),
            lambda: ap.Signal("X1", ap.OFFLINE, "urgent", True, "x"),
            lambda: ap.Signal("X1", ap.OFFLINE, ap.CHECK, "yes", "x"),
            lambda: ap.Signal("X1", ap.OFFLINE, ap.CHECK, True, ""),
            lambda: ap.Signal("X1", ap.OFFLINE, ap.CHECK, True, "x", explains=[ap.OFFLINE]),
            lambda: ap.Signal("X1", ap.OFFLINE, ap.CHECK, True, "x", facts={"t": object()}),
            lambda: ap.Event("Draw", 1.0),
            lambda: ap.Event("draw", -1),
            lambda: ap.Event("draw", float("nan")),
            lambda: ap.ApplianceRef("hpwh", "fridge/1", "Fridge"),
            lambda: ap.ApplianceRef("HP WH", "water_heater/1", "Water heater"),
            lambda: ap.Role("sensor", "Upper Temp"),
            lambda: ap.MappingSpec("esphome", "econet", {}),
            lambda: ap.MappingSpec("esphome", "econet", {"u": ap.Role("sensor", "u")}, {"x": 60}),
            lambda: ap.MappingSpec("esphome", "econet", {"u": ap.Role("sensor", "u")}, {"u": 0}),
            lambda: ap.Snapshot("mqtt", {}),
            lambda: ap.Snapshot("ha", {"u": ap.RoleState("1", {}, 1.0)}, changed=["v"]),
            lambda: ap.Snapshot("ha", {"u": {"state": "1"}}),
            lambda: ap.RoleState({"x": 1}, {}, 1.0),
            lambda: ap.Decoded({"Upper": 1}),
            lambda: ap.Decoded({"upper_tank_temp": float("inf")}),
            lambda: ap.Decoded({"alarm_codes": [1, 2]}),
            lambda: ap.Decoded(signals=[SIGNAL, SIGNAL]),
            lambda: ap.Decoded(events=[{"kind": "draw"}]),
        ]
        for i, make in enumerate(bad):
            with self.subTest(i), self.assertRaises(ValueError):
                make()

    def test_decoded_checked_against_the_type(self):
        ok = ap.Decoded({"upper_tank_temp": 49, "online": False, "mode": "heat_pump",
                         "alarm_codes": [], "setpoint": None})
        self.assertIs(ok.check("water_heater/1"), ok)
        for values in ({"tank_temp": 49}, {"online": 1}, {"upper_tank_temp": True},
                       {"mode": 3}, {"alarm_codes": "S131"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                ap.Decoded(values).check("water_heater/1")
        with self.assertRaises(ValueError):
            ap.Decoded.from_dict({"values": {"online": "yes"}}, "water_heater/1")
        with self.assertRaises(ValueError):
            ok.check("fridge/1")

    def test_from_dict_rejects_malformed_payloads(self):
        for cls, d in ((ap.Snapshot, {"source": "ha", "states": []}),
                       (ap.Decoded, {"signals": [{"code": "X1"}]}),
                       (ap.Decoded, "nope"),
                       (ap.ApplianceRef, None),
                       (ap.MappingSpec, {"integration": "esphome", "device_model": "x",
                                         "roles": {"u": {"domain": "sensor"}}})):
            with self.subTest(cls=cls.__name__, d=d):
                with self.assertRaises(ValueError):
                    cls.from_dict(d)

    def test_identity(self):
        decoded = ap.Decoded({"online": True}, identity={"model": " CPROPH80 T2 ", "serial": "", "size": None})
        self.assertEqual(decoded.identity, {"model": "CPROPH80 T2", "serial": None, "size": None})
        spec = ap.MappingSpec("esphome", "econet", {"u": ap.Role("sensor", "u")}, identity={"brand": "Rheem"})
        for obj in (decoded, spec):
            with self.subTest(type(obj).__name__):
                self.assertEqual(_roundtrip(obj), obj)
        # Older peers send no identity at all.
        self.assertEqual(ap.Decoded.from_dict({"values": {}}).identity, {})
        self.assertEqual(ap.MappingSpec.from_dict({"integration": "esphome", "device_model": "x",
                                                   "roles": {"u": {"domain": "sensor", "match": "u"}}}).identity, {})
        for identity in ({"colour": "white"}, {"model": 80}, {"model": "x" * (ap.MAX_STR_VALUE + 1)}, ["model"]):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                ap.Decoded(identity=identity)
            with self.subTest(spec=identity), self.assertRaises(ValueError):
                ap.MappingSpec("esphome", "econet", {"u": ap.Role("sensor", "u")}, identity=identity)

class MemoryBackendTests(unittest.TestCase):
    def setUp(self):
        ap.set_backend(None)
        self.addCleanup(ap.set_backend, None)

    def test_records_what_would_be_sent(self):
        with mock.patch.dict("os.environ", {"BDH_APP_ID": "rheem"}), \
                mock.patch("bdh_sdk.appliances.time.time", return_value=100.0):
            self.assertTrue(ap.report("hpwh", {"hot_water_pct": 62.5}))
            self.assertTrue(ap.event("hpwh", "draw", 90, litres=40))
            self.assertTrue(ap.signal("hpwh", SIGNAL))
        self.assertEqual(ap.sent(), [
            {"op": "report", "app": "rheem", "key": "hpwh", "values": {"hot_water_pct": 62.5},
             "observed_at": 100.0},
            {"op": "event", "app": "rheem", "key": "hpwh", "kind": "draw", "observed_at": 90.0,
             "data": {"litres": 40}},
            {"op": "signal", "app": "rheem", "key": "hpwh", "signal": SIGNAL.to_dict()},
        ])

    def test_report_names_its_vendor_source(self):
        self.assertTrue(ap.report("hp1", {"operation": "defrost"}, observed_at=5, source="arctic"))
        self.assertEqual(ap.sent()[-1]["source"], "arctic")
        ap.report("hp1", {"online": True})
        self.assertNotIn("source", ap.sent()[-1])
        for bad in ("ha", "esphome", "connector", "Arctic", "a" * 13, ""):
            with self.assertRaises(ValueError):
                ap.report("hp1", {"online": True}, source=bad)

    def test_water_heater_charge_is_optional_tank_temp_is_not(self):
        wh = ap.get_type("water_heater/1")
        self.assertEqual(wh.required, ("online", "mode", "upper_tank_temp"))
        self.assertFalse(wh.sensors["hot_water_pct"].required)
        # a heater with no charge reading still reports; a bad charge value is still refused
        ap.Decoded({"online": True, "mode": "eco", "upper_tank_temp": 50.0}).check("water_heater/1")
        with self.assertRaises(ValueError):
            ap.Decoded({"hot_water_pct": "full"}).check("water_heater/1")

    def test_heat_pump_type(self):
        hp = ap.get_type("heat_pump/1")
        self.assertEqual(hp.required, ("online", "working_mode", "operation"))
        ap.Decoded({"online": True, "working_mode": "auto", "operation": "heating", "cop": 3.1,
                    "fault_codes": ["E01"]}).check("heat_pump/1")
        with self.assertRaises(ValueError):
            ap.Decoded({"hot_water_pct": 50.0}).check("heat_pump/1")

    def test_bad_arguments_raise(self):
        for call in (lambda: ap.report("HP WH", {}), lambda: ap.report("hpwh", {"x": object()}),
                     lambda: ap.report("hpwh", [1]), lambda: ap.event("hpwh", "Draw"),
                     lambda: ap.event("hpwh", "draw", blob=object()),
                     lambda: ap.signal("hpwh", SIGNAL.to_dict())):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(ap.sent(), [])

    def test_backend_failure_never_raises(self):
        class Broken:
            def report(self, app_id, payload):
                raise RuntimeError("down")
        ap.set_backend(Broken())
        with self.assertLogs("bdh_sdk.appliances", "WARNING"):
            self.assertFalse(ap.report("hpwh", {"online": True}))
        self.assertEqual(ap.sent(), [])


class BrokerTests(unittest.TestCase):
    def _broker(self, permissions=("appliances.report",)):
        spec = PluginSpec(id="rheem", app="rheem", kind="connector", appliance_types=("water_heater/1",),
                          connector="rheem.connector", permissions=permissions, lifecycle="always")
        broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(broker.stop)
        self.addCleanup(rpc.uninstall)
        return broker

    def test_goes_to_the_broker_with_the_grant(self):
        broker = self._broker()
        self.assertTrue(ap.report("hpwh", {"online": True}, observed_at=5))
        self.assertTrue(ap.event("hpwh", "element_on", 6))
        self.assertTrue(ap.signal("hpwh", SIGNAL))
        self.assertEqual([(op, p) for op, p in broker.calls], [
            ("appliances.report", {"key": "hpwh", "values": {"online": True}, "observed_at": 5.0}),
            ("appliances.event", {"key": "hpwh", "kind": "element_on", "observed_at": 6.0, "data": {}}),
            ("appliances.signal", {"key": "hpwh", "signal": SIGNAL.to_dict()}),
        ])
        self.assertEqual([r["op"] for r in broker.appliance_reports], ["report", "event", "signal"])
        self.assertEqual(ap.sent(), [])

    def test_refused_is_false_not_an_error(self):
        broker = self._broker(permissions=())
        with self.assertLogs("bdh_sdk.appliances", "WARNING"):
            self.assertFalse(ap.report("hpwh", {"online": True}))
        broker.permissions = ["appliances.report"]
        broker.appliance_keys = {"other"}
        with self.assertLogs("bdh_sdk.appliances", "WARNING"):
            self.assertFalse(ap.event("hpwh", "draw"))
        self.assertEqual(broker.appliance_reports, [])

    def test_uninstall_restores_memory(self):
        self._broker()
        rpc.uninstall()
        self.assertTrue(ap.report("hpwh", {"online": True}))
        self.assertEqual([r["op"] for r in ap.sent()], ["report"])
        ap.set_backend(None)


def _display_strings(node, key=None):
    """Every string a UI may show from a contract dict: titles, labels, units, enum values."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _display_strings(v, k)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _display_strings(v, key)
    elif isinstance(node, str) and key in ("title", "label", "unit", "values"):
        yield node


class UserWordsTests(unittest.TestCase):
    """The S1 ``owner`` wire field (the app that owns a contract) never reaches a user-facing string.

    The registry module may spell it as a field name; titles, labels, result
    words and templates may not.
    """

    WORD = __import__("re").compile(r"owner", __import__("re").I)

    def test_contract_display_strings(self):
        from bdh_sdk.appliance_contracts import BASE
        shown = [s for c in BASE.values() for s in _display_strings(c.to_dict())]
        self.assertGreater(len(shown), 10)
        self.assertEqual([s for s in shown if self.WORD.search(s)], [])

    def test_the_walker_catches_it(self):
        # Negative control: a label that says it is caught.
        bad = {"title": "Lights", "controls": {"power": {"label": "Owner's power"}}}
        self.assertEqual([s for s in _display_strings(bad) if self.WORD.search(s)], ["Owner's power"])

    def test_result_text_for_every_state_and_reason(self):
        seen = 0
        for state in ap.STATES:
            for reason in (None, *ap.REASONS):
                for kw in ({}, {"device": "heater"}, {"unconfirmed": "Check the bowl."}):
                    try:
                        text = ap.result_text(state, reason, **kw)
                    except ValueError:
                        continue
                    seen += 1
                    for part in (text.icon, text.words, text.tone, text.detail):
                        self.assertNotRegex(part, self.WORD, f"{state}/{reason}")
        self.assertGreater(seen, len(ap.REASONS))
        for reason, words in ap.REASON_WORDS.items():
            self.assertNotRegex(words, self.WORD, reason)

    def test_templates_and_static(self):
        from pathlib import Path
        import bdh_sdk
        root = Path(bdh_sdk.__file__).parent
        files = [p for p in root.rglob("*") if p.is_file() and (
            p.suffix in (".html", ".js", ".css") or p.name.endswith((".html.tmpl", ".js.tmpl", ".css.tmpl")))]
        self.assertTrue(any(p.name == "embed.js" for p in files))
        bad = [f"{p.relative_to(root)}:{n}" for p in files
               for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if self.WORD.search(line)]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
