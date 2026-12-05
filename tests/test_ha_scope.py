"""Scoped ha.call grants: grammar, the reviewed table, payload checks and matching.

The class-level property: no call reaches an entity (or a service) that a
grant doesn't name, whatever field the app puts it in.
"""
import json
import unittest
import urllib.request

from bdh_sdk import ha, ha_scope, plugins, rpc
from bdh_sdk.ha_scope import ScopeError, allowed, authorize, call_grant_problem, check_call, parse_call_grant
from bdh_sdk.testing import FakeBroker

SW = "ha.call:switch.turn_on@switch.office_tv_socket_1"


def _reason(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except ScopeError as exc:
        return exc.reason
    return None


class GrammarTests(unittest.TestCase):
    VALID = [
        SW,
        "ha.call:switch.*@pick:switch.*",
        "ha.call:switch.turn_off@pick:switch.*_tv_socket_*",
        "ha.call:light.turn_on@ha_bdl:light.kitchen_main_lights",
        "ha.call:light.*@ha_bdl:pick:light.*",
        "ha.call:scene.turn_on@approve:scene",
        "ha.call:scene.turn_on@scene.movie",
        "ha.call:input_boolean.turn_on@input_boolean.home_away_mode_enabled",
        "ha.call:notify.mobile_app_stefan@none",
        "ha.call:notify.*@pick:notify.*",
        "ha.call:media_player.join@pick:media_player.*",
        "ha.call:number.set_value@number.aeco_1988_hot_tank_target_temperature",
        "ha.call:climate.set_temperature@climate.main_floor",
        # legacy still parses during the transition
        "ha.call:switch.turn_on",
        "ha.call:switch.*",
    ]
    INVALID = [
        "ha.call:switch.turn_on@switch.*",               # direct glob
        "ha.call:switch.turn_on@light.kitchen",           # cross-domain
        "ha.call:switch.turn_on@none",                    # none for a targeted service
        "ha.call:switch.*@switch.office_tv_socket_1",     # * without pick
        "ha.call:switch.*@none",
        "ha.call:scene.turn_on@pick:scene.*",             # scenes never picked
        "ha.call:scene.*@pick:scene.*",
        "ha.call:input_boolean.turn_on@pick:input_boolean.*",
        "ha.call:script.turn_on@script.turn_on_heat",     # not in the table
        "ha.call:automation.trigger@automation.x",
        "ha.call:homeassistant.turn_on@switch.x",
        "ha.call:switch.turn_on@approve:scene",
        "ha.call:notify.notify@none",                     # only mobile_app_*
        "ha.call:notify.mobile_app_stefan@notify.mobile_app_stefan",
        "ha.call:notify.persistent_notification@none",
        "ha.call:tts.speak@none",
        "ha.call:switch.turn_on@pick:light.*",            # pick outside the domain
        "ha.call:switch.turn_on@switch.a,switch.b",
        "ha.call:switch.turn_on@all",
        "ha.call:switch.turn_on@",
        "ha.ws",
    ]

    def test_valid(self):
        for perm in self.VALID:
            with self.subTest(perm=perm):
                self.assertTrue(plugins.valid_permission(perm))

    def test_invalid(self):
        for perm in self.INVALID:
            with self.subTest(perm=perm):
                self.assertFalse(plugins.valid_permission(perm))

    def test_parse(self):
        g = parse_call_grant("ha.call:light.*@ha_bdl:pick:light.*")
        self.assertEqual((g.domain, g.service, g.kind, g.target, g.instance, g.cap),
                         ("light", "*", "pick", "light.*", "ha_bdl", "pick:light.*"))
        self.assertEqual(parse_call_grant("ha.call:scene.turn_on@approve:scene").cap, "approve:scene")
        self.assertEqual(parse_call_grant("ha.call:switch.turn_on").kind, "legacy")
        self.assertIsNone(parse_call_grant("ha.read:switch.*"))

    def test_problem_words(self):
        self.assertIn("reviewed", call_grant_problem("ha.call:script.turn_on@script.x"))
        self.assertEqual(call_grant_problem("ha.call:switch.turn_on"), "legacy")
        self.assertEqual(plugins.permission_problem("ha.call:scene.turn_on@pick:scene.*"),
                         "scene can't be picked; name each entity")

    def test_every_table_service_has_a_valid_grant(self):
        for (d, s), spec in ha_scope.SERVICES.items():
            with self.subTest(service=f"{d}.{s}"):
                target = "none" if spec.targetless else f"{d}.x"
                self.assertIsNone(call_grant_problem(f"ha.call:{d}.{s}@{target}"))


class ManifestTests(unittest.TestCase):
    def spec(self, **kw):
        return plugins.PluginSpec(id="x", app="x", **kw)

    def test_scoped_needs_min_hub(self):
        with self.assertRaisesRegex(ValueError, "min_hub"):
            self.spec(permissions=[SW])
        s = self.spec(permissions=[SW], min_hub=1, ha_paths=["on_demand:tv"])
        m = s.manifest()
        self.assertEqual((m["min_hub"], m["ha_paths"]), (1, ["on_demand:tv"]))

    def test_old_manifests_unchanged(self):
        m = self.spec(permissions=["ha.call:switch.turn_on"]).manifest()
        self.assertNotIn("min_hub", m)
        self.assertNotIn("ha_paths", m)

    def test_no_mixing_scoped_and_legacy(self):
        with self.assertRaisesRegex(ValueError, "mixes"):
            self.spec(permissions=[SW, "ha.call:light.turn_on"], min_hub=1)

    def test_bad_paths(self):
        for bad in (["x"], ["scheduled:"], ["daily:x"], "scheduled:x", ["on_demand:a", "on_demand:a"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.spec(ha_paths=bad)

    def test_bad_min_hub(self):
        for bad in (-1, True, "1", 1.0):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.spec(min_hub=bad)

    def test_legacy_permissions(self):
        self.assertEqual(plugins.legacy_permissions([SW, "ha.call:light.*", "alerts"]), ["ha.call:light.*"])


class PayloadTests(unittest.TestCase):
    """Every way a target can ride in a payload, and every field type."""

    def test_canonical_body(self):
        c = check_call("light", "turn_on", "light.a", {"brightness": 128})
        self.assertEqual(c.body, {"entity_id": "light.a", "brightness": 128})
        c = check_call("climate", "set_temperature", ["climate.a", "climate.b"],
                       {"temperature": 5, "hvac_mode": "heat"})
        self.assertEqual(c.targets, ("climate.a", "climate.b"))
        self.assertEqual(c.body["entity_id"], ["climate.a", "climate.b"])
        c = check_call("notify", "mobile_app_stefan", None, {"title": "t", "message": "m"})
        self.assertEqual((c.targets, c.body), (("notify.mobile_app_stefan",), {"title": "t", "message": "m"}))
        c = check_call("number", "set_value", "number.x", {"value": "-20"})
        self.assertEqual(c.body["value"], "-20")
        c = check_call("media_player", "join", "media_player.a", {"group_members": ["media_player.b"]})
        self.assertEqual(c.extra_targets, ("media_player.b",))

    REFUSED = [
        # (domain, service, entity_id, extra_data, reason)
        ("switch", "turn_on", None, None, "malformed"),
        ("switch", "turn_on", "all", None, "indirect_target"),
        ("switch", "turn_on", "none", None, "indirect_target"),
        ("switch", "turn_on", "switch.*", None, "indirect_target"),
        ("switch", "turn_on", "switch.a, switch.b", None, "malformed"),
        ("switch", "turn_on", "switch.a,switch.b", None, "malformed"),
        ("switch", "turn_on", ["switch.a", "switch.a"], None, "malformed"),
        ("switch", "turn_on", [], None, "malformed"),
        ("switch", "turn_on", [f"switch.s{i}" for i in range(21)], None, "malformed"),
        ("switch", "turn_on", 5, None, "malformed"),
        ("switch", "turn_on", [5], None, "malformed"),
        ("switch", "turn_on", "light.a", None, "malformed"),
        ("switch", "turn_on", "{{ states.switch | list }}", None, "template"),
        ("switch", "turn_on", "switch.a", {"entity_id": "switch.b"}, "conflicting_target"),
        ("switch", "turn_on", "switch.a", {"target": {"entity_id": "switch.b"}}, "conflicting_target"),
        ("switch", "turn_on", None, {"entity_id": "switch.b"}, "conflicting_target"),
        ("switch", "turn_on", "switch.a", {"area_id": "kitchen"}, "indirect_target"),
        ("switch", "turn_on", "switch.a", {"device_id": "abc"}, "indirect_target"),
        ("switch", "turn_on", "switch.a", {"floor_id": "f1"}, "indirect_target"),
        ("switch", "turn_on", "switch.a", {"label_id": "heat"}, "indirect_target"),
        ("switch", "turn_on", "switch.a", {"brightness": 1}, "unknown_field"),
        ("switch", "turn_on", "switch.a", "not a dict", "malformed"),
        ("light", "turn_on", "light.a", {"brightness": 256}, "malformed"),
        ("light", "turn_on", "light.a", {"brightness": True}, "malformed"),
        ("light", "turn_on", "light.a", {"brightness": 1, "brightness_pct": 1}, "malformed"),
        ("light", "turn_on", "light.a", {"transition": 1}, "unknown_field"),
        ("cover", "set_cover_position", "cover.a", {}, "malformed"),
        ("cover", "set_cover_position", "cover.a", {"position": "50"}, "malformed"),
        ("scene", "turn_on", ["scene.a", "scene.b"], None, "malformed"),
        ("scene", "turn_on", "scene.a", {"transition": 2}, "unknown_field"),
        ("climate", "set_temperature", "climate.a", {"temperature": 99}, "malformed"),
        ("climate", "set_temperature", "climate.a", {"temperature": float("nan")}, "malformed"),
        ("climate", "set_temperature", "climate.a", {"temperature": 20, "hvac_mode": "boost"}, "malformed"),
        ("climate", "set_temperature", "climate.a", {"target_temp_high": 20, "temperature": 2}, "unknown_field"),
        ("climate", "set_preset_mode", "climate.a", {"preset_mode": "{{ x }}"}, "template"),
        ("climate", "set_preset_mode", "climate.a", {"preset_mode": "a;b"}, "malformed"),
        ("input_boolean", "turn_on", ["input_boolean.a", "input_boolean.b"], None, "malformed"),
        ("number", "set_value", "number.a", {"value": "1e9"}, "malformed"),
        ("number", "set_value", "number.a", {"value": "{{1}}"}, "malformed"),
        ("media_player", "join", "media_player.a", {"group_members": ["switch.b"]}, "malformed"),
        ("media_player", "join", "media_player.a", {"group_members": "media_player.b,media_player.c"}, "malformed"),
        ("media_player", "volume_set", "media_player.a", {"volume_level": 2}, "malformed"),
        ("media_player", "play_media", "media_player.a", {"media_content_id": "x"}, "not_reviewed"),
        ("notify", "mobile_app_x", None, {"message": "m", "data": {"actions": []}}, "unknown_field"),
        ("notify", "mobile_app_x", None, {"message": "x" * 1001}, "malformed"),
        ("notify", "mobile_app_x", None, {"title": "x" * 121, "message": "m"}, "malformed"),
        ("notify", "mobile_app_x", None, {"message": "{{ states('lock.door') }}"}, "template"),
        ("notify", "mobile_app_x", "notify.mobile_app_x", {"message": "m"}, "conflicting_target"),
        ("notify", "notify", None, {"message": "m"}, "not_reviewed"),
        ("notify", "send_message", None, {"message": "m"}, "not_reviewed"),
        ("homeassistant", "turn_on", "switch.a", None, "not_reviewed"),
        ("script", "turn_on", "script.turn_on_heat", None, "not_reviewed"),
        ("script", "turn_on_heat", None, None, "not_reviewed"),
        ("automation", "trigger", "automation.a", None, "not_reviewed"),
        ("switch", "turn_on", "switch.a", {"entity_id": None}, "conflicting_target"),
        (None, "turn_on", "switch.a", None, "malformed"),
    ]

    def test_refused(self):
        for d, s, e, x, reason in self.REFUSED:
            with self.subTest(call=(d, s, e, x)):
                self.assertEqual(_reason(check_call, d, s, e, x), reason)

    def test_every_table_service_accepts_its_minimal_payload(self):
        minimal = {"position": 1, "temperature": 20, "preset_mode": "none", "hvac_mode": "off",
                   "value": 1, "volume_level": 0.5, "is_volume_muted": False,
                   "group_members": ["media_player.b"], "message": "m"}
        for (d, s), spec in ha_scope.SERVICES.items():
            data = {k: minimal[k] for k, f in spec.fields.items() if f.required}
            with self.subTest(service=f"{d}.{s}"):
                check_call(d, s, None if spec.targetless else f"{d}.a", data)


class MatchTests(unittest.TestCase):
    """Class-level: across every target form, nothing outside the grant passes."""

    GRANTS = [
        "ha.call:switch.turn_on@switch.office_tv_socket_1",
        "ha.call:light.*@pick:light.kitchen_*",
        "ha.call:scene.turn_on@approve:scene",
        "ha.call:notify.mobile_app_stefan@none",
        "ha.call:media_player.join@pick:media_player.*",
        "ha.call:cover.open_cover@ha_bdl:cover.deck",
    ]
    PICKS = {("ha", "pick:light.kitchen_*"): {"light.kitchen_main", "light.bedroom"},
             ("ha", "approve:scene"): {"scene.movie"},
             ("ha", "pick:media_player.*"): {"media_player.a", "media_player.b"}}

    def ok(self, d, s, e=None, x=None, instance=None, grants=None):
        c = check_call(d, s, e, x)
        return authorize(grants or self.GRANTS, c, instance=instance, picks=self.PICKS)

    def test_allowed(self):
        self.assertEqual(self.ok("switch", "turn_on", "switch.office_tv_socket_1"), "scoped")
        self.assertEqual(self.ok("light", "turn_on", "light.kitchen_main", {"brightness": 3}), "scoped")
        self.assertEqual(self.ok("light", "toggle", "light.kitchen_main"), "scoped")
        self.assertEqual(self.ok("scene", "turn_on", "scene.movie"), "scoped")
        self.assertEqual(self.ok("notify", "mobile_app_stefan", None, {"message": "m"}), "scoped")
        self.assertEqual(self.ok("media_player", "join", "media_player.a",
                                 {"group_members": ["media_player.b"]}), "scoped")
        self.assertEqual(self.ok("cover", "open_cover", "cover.deck", instance="ha_bdl"), "scoped")

    def test_refused(self):
        cases = [
            ("switch", "turn_off", "switch.office_tv_socket_1"),      # other service
            ("switch", "turn_on", "switch.living_room_tv_socket_1"),  # other entity
            ("switch", "turn_on", ["switch.office_tv_socket_1", "switch.patio_deck_heaters"]),
            ("light", "turn_on", "light.kitchen_island"),             # glob matches, not picked
            ("light", "turn_on", "light.bedroom"),                    # picked, outside the cap glob
            ("scene", "turn_on", "scene.cooking"),                    # not approved
            ("notify", "mobile_app_guest", None, {"message": "m"}),
            ("media_player", "join", "media_player.a", {"group_members": ["media_player.c"]}),
            ("cover", "open_cover", "cover.deck", None, "ha"),        # wrong instance
            ("cover", "open_cover", "cover.deck"),                    # default instance
        ]
        for case in cases:
            d, s, e, *rest = case
            x = rest[0] if rest else None
            inst = rest[1] if len(rest) > 1 else None
            with self.subTest(case=case):
                self.assertEqual(_reason(self.ok, d, s, e, x, inst), "out_of_scope")

    def test_picks_on_another_instance_dont_count(self):
        picks = {("ha_bdl", "pick:light.kitchen_*"): {"light.kitchen_main"}}
        c = check_call("light", "turn_on", "light.kitchen_main")
        with self.assertRaises(ScopeError):
            authorize(self.GRANTS, c, picks=picks)

    def test_legacy(self):
        c = check_call("switch", "turn_on", "switch.anything")
        self.assertEqual(authorize(["ha.call:switch.turn_on"], c), "legacy")
        self.assertEqual(authorize(["ha.call:switch.*"], c), "legacy")
        with self.assertRaises(ScopeError):
            authorize(["ha.call:light.*"], c)

    def test_star_never_admits_an_unreviewed_service(self):
        self.assertIsNone(allowed(["ha.call:light.*@pick:light.*"], "light", "turn_on_everything",
                                  "light.kitchen_main", picks=self.PICKS))

    def test_invalid_grants_are_ignored(self):
        c = check_call("scene", "turn_on", "scene.movie")
        with self.assertRaises(ScopeError):
            authorize(["ha.call:scene.turn_on@pick:scene.*"], c,
                      picks={("ha", "pick:scene.*"): {"scene.movie"}})

    def test_can_call_counts_scoped_grants(self):
        from bdh_sdk import grants
        self.assertTrue(grants.can_call([SW], "switch", "turn_on"))
        self.assertFalse(grants.can_call([SW], "switch", "turn_off"))
        self.assertTrue(grants.can_call(["ha.call:light.*@pick:light.*"], "light", "toggle"))
        self.assertFalse(grants.can_call(["ha.call:light.*@pick:light.*"], "light", "flash"))
        self.assertTrue(grants.can_call(["ha.call:light.*"], "light", "flash"))  # legacy


class StaticUrlTests(unittest.TestCase):
    BASE = "http://ha.local:8123"

    def test_ok(self):
        self.assertEqual(ha.static_url(self.BASE, "/api/media_player_proxy/media_player.a?token=x&cache=1"),
                         "http://ha.local:8123/api/media_player_proxy/media_player.a?token=x&cache=1")

    def test_refused(self):
        for path in ["http://evil/x", "//evil/x", "https://ha.local:8123/x", "/a/../api/states",
                     "/a/%2e%2e/api", "/a/%2E%2E/api", "/a//b", "/%2f%2fevil/x", "x", "",
                     "/a\\b", "/a%5c..%5cb", "/a\x00", "/a#frag", "/./api", None]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                ha.static_url(self.BASE, path)

    def test_at_sign_stays_a_path(self):
        self.assertEqual(ha.static_url(self.BASE, "/@evil/x"), "http://ha.local:8123/@evil/x")


class GetStaticTransportTests(unittest.TestCase):
    """Against a real HTTP server: a redirect is not followed."""

    def setUp(self):
        import http.server
        import threading

        hits = self.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                if self.path.startswith("/redirect"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/secret")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b"img"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.srv.server_port}"

        class P:
            def instances(self):
                return [{"id": "ha", "name": "HA", "site": "", "default": True}]

            def connection(self, instance=None):
                return url, "tok"

        ha.set_provider(P())
        self.addCleanup(ha.set_provider, None)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def test_fetches_on_ha(self):
        self.assertEqual(ha.get_static("/local/x.png"), b"img")

    def test_redirect_not_followed(self):
        with self.assertRaises(ha.HAError):
            ha.get_static("/redirect")
        self.assertEqual(self.hits, ["/redirect"])

    def test_off_host_refused_without_a_request(self):
        with self.assertRaises(ha.HAError):
            ha.get_static("//example.com/x")
        self.assertEqual(self.hits, [])


class FakeBrokerTests(unittest.TestCase):
    def call(self, perms, *args, picks=(), legacy_ok=True, **kw):
        with FakeBroker(permissions=perms, install=True) as b:
            b.ha_legacy_ok = legacy_ok
            b.on("ha.call_service", lambda p: [True, None])
            for cap, ents in picks:
                b.pick(cap, *ents)
            self.sent = b.ops("ha.call_service")
            return ha.call_service(*args, **kw)

    def test_scoped_refusal_has_reason(self):
        with self.assertRaises(rpc.PermissionDenied) as cm:
            self.call([SW], "switch", "turn_on", "switch.patio_deck_heaters")
        self.assertEqual((cm.exception.reason, cm.exception.entity_name),
                         ("out_of_scope", "switch.patio_deck_heaters"))

    def test_payload_refusal_has_reason(self):
        with self.assertRaises(rpc.PermissionDenied) as cm:
            self.call([SW], "switch", "turn_on", "switch.office_tv_socket_1", {"area_id": "x"})
        self.assertEqual(cm.exception.reason, "indirect_target")

    def test_scoped_ok_and_path_sent(self):
        with FakeBroker(permissions=[SW], install=True) as b:
            b.on("ha.call_service", lambda p: [True, None])
            self.assertEqual(ha.call_service("switch", "turn_on", "switch.office_tv_socket_1",
                                             path="on_demand:tv"), (True, None))
            ha.call_service("switch", "turn_on", "switch.office_tv_socket_1")
            sent = b.ops("ha.call_service")
        self.assertEqual(sent[0]["path"], "on_demand:tv")
        self.assertNotIn("path", sent[1])

    def test_picks(self):
        perms = ["ha.call:switch.*@pick:switch.*"]
        with self.assertRaises(rpc.PermissionDenied):
            self.call(perms, "switch", "turn_on", "switch.a")
        self.assertEqual(self.call(perms, "switch", "turn_on", "switch.a",
                                   picks=[("pick:switch.*", ["switch.a"])]), (True, None))

    def test_legacy_passes_until_refused(self):
        perms = ["ha.call:switch.turn_on"]
        self.assertEqual(self.call(perms, "switch", "turn_on", "switch.any"), (True, None))
        with self.assertRaises(rpc.PermissionDenied) as cm:
            self.call(perms, "switch", "turn_on", "switch.any", legacy_ok=False)
        self.assertEqual(cm.exception.reason, "legacy_grant")

    def test_allowed_targets(self):
        perms = ["ha.call:switch.*@pick:switch.*", SW]
        with FakeBroker(permissions=perms, install=True) as b:
            b.pick("pick:switch.*", "switch.a")
            b.ha_states["ha"] = [{"entity_id": "switch.a", "attributes": {"friendly_name": "A"}}]
            got = ha.allowed_targets("switch", "turn_on")
        self.assertEqual(got, [{"entity_id": "switch.a", "name": "A"},
                               {"entity_id": "switch.office_tv_socket_1", "name": "switch.office_tv_socket_1"}])

    def test_ws_commands_unavailable(self):
        with FakeBroker(permissions=["ha.read:*"], install=True):
            with self.assertRaisesRegex(ha.HAError, "not available"):
                ha.ws_commands({"type": "config/entity_registry/list"})


class ErrorFieldsTests(unittest.TestCase):
    def test_client_reads_reason_and_name(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.dumps({"ok": False, "error": {"code": "forbidden", "message": "no",
                                                          "reason": "out_of_scope",
                                                          "entity_name": "Patio Deck Heaters"}}).encode()
                self.send_response(403)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = rpc.Client(f"http://127.0.0.1:{srv.server_port}", "t")
            with self.assertRaises(rpc.PermissionDenied) as cm:
                c.call("ha.call_service", {})
            self.assertEqual((cm.exception.reason, cm.exception.entity_name),
                             ("out_of_scope", "Patio Deck Heaters"))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
