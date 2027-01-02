import unittest
from unittest import mock

from bdh_sdk import network_routes as nr
from bdh_sdk import rpc
from bdh_sdk.appliances import Ticket
from bdh_sdk.plugins import valid_permission
from bdh_sdk.testing import FakeBroker

TVS = {"tvs_via_usa": [
    {"key": "office", "label": "Office", "mode": "toggle", "state": "off"},
    {"key": "living_room", "label": "Living Room", "mode": "network", "state": "on"},
]}


class PermissionTests(unittest.TestCase):
    def test_grammar(self):
        self.assertTrue(valid_permission("unifi.route:tvs_via_usa"))
        for bad in ("unifi.route:", "unifi.route:*", "unifi.route:TVs", "unifi.route:a.b", "unifi.route",
                    "unifi.route:" + "a" * 41, "unifi.write", "unifi.route:1tv"):
            with self.subTest(bad=bad):
                self.assertFalse(valid_permission(bad))
        self.assertEqual(nr.permission("tvs_via_usa"), "unifi.route:tvs_via_usa")


class ArgsTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(nr.set_backend, None)
        nr.set_backend(nr.MemoryRoutesBackend({k: [dict(t) for t in v] for k, v in TVS.items()}))

    def test_action_args_are_exact_and_on_is_a_real_bool(self):
        self.assertEqual(nr.action_args("tvs_via_usa", "office", True),
                         {"route": "tvs_via_usa", "tv": "office", "on": True})
        for on in (1, 0, "true", None):
            with self.subTest(on=on), self.assertRaises(ValueError):
                nr.action_args("tvs_via_usa", "office", on)
        for tv in ("Office", "", "a b", "../x", 3):
            with self.subTest(tv=tv), self.assertRaises(ValueError):
                nr.action_args("tvs_via_usa", tv, True)

    def test_set_needs_a_ticket_and_request_id(self):
        with self.assertRaises(ValueError):
            nr.set("tvs_via_usa", "office", True, ticket="t", request_id="")
        with self.assertRaises(nr.RouteError) as ctx:
            nr.set("tvs_via_usa", "office", True, ticket="", request_id="r1")
        self.assertEqual(ctx.exception.code, "bad_ticket")

    def test_memory_backend(self):
        self.assertEqual(nr.status("tvs_via_usa")["tvs"][0]["state"], "off")
        res = nr.set("tvs_via_usa", "office", True, ticket=Ticket("bdhat1.x", vid="v1"), request_id="r1")
        self.assertEqual(res["result"], "confirmed")
        self.assertEqual(nr.backend().calls[-1], {"route": "tvs_via_usa", "tv": "office", "on": True,
                                                  "ticket": "bdhat1.x", "vid": "v1", "request_id": "r1"})
        self.assertEqual(nr.set("tvs_via_usa", "office", True, ticket="t", request_id="r2")["result"], "unchanged")
        with self.assertRaises(nr.RouteError) as ctx:
            nr.set("tvs_via_usa", "living_room", False, ticket="t", request_id="r3")
        self.assertEqual(ctx.exception.code, "invalid")
        self.assertFalse(nr.status("other_route")["configured"])

    def test_set_answers_only_route_result_and_seq(self):
        # Code-review check 5: the app re-reads status; set never carries states it could show stale.
        res = nr.set("tvs_via_usa", "office", True, ticket="t", request_id="r1")
        self.assertEqual(res, {"route": "tvs_via_usa", "result": "confirmed", "seq": 1})
        self.assertEqual(set(nr.set("tvs_via_usa", "office", True, ticket="t", request_id="r2")),
                         {"route", "result", "seq"})

    def test_another_apps_install_is_forbidden(self):
        nr.backend().forbidden = True
        for call in (lambda: nr.status("tvs_via_usa"),
                     lambda: nr.set("tvs_via_usa", "office", True, ticket="t", request_id="r1")):
            with self.assertRaises(nr.RouteError) as ctx:
                call()
            self.assertEqual(ctx.exception.code, "forbidden")
        self.assertEqual(nr.backend().tvs["tvs_via_usa"][0]["state"], "off")

    def test_a_stopped_route_says_how_far_the_stop_got(self):
        b = nr.backend()
        b.route_state = "stopped"
        self.assertEqual(nr.status("tvs_via_usa")["stop_state"], "stopping")
        b.stop_state = "disabled"
        self.assertEqual(nr.status("tvs_via_usa")["stop_state"], "disabled")
        with self.assertRaises(nr.RouteError) as ctx:
            nr.set("tvs_via_usa", "office", True, ticket="t", request_id="r1")
        self.assertEqual(ctx.exception.code, "stopped")
        self.assertNotIn("stop_state", {**nr.status("other_route")})


class BrokerTests(unittest.TestCase):
    def broker(self, permissions):
        spec = mock.Mock(id="device_control", permissions=permissions)
        broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(broker.stop)
        broker.routes.tvs = {k: [dict(t) for t in v] for k, v in TVS.items()}
        return broker

    def test_goes_to_the_broker_with_the_grant(self):
        broker = self.broker(("unifi.route:tvs_via_usa",))
        self.assertIsInstance(nr.backend(), rpc.NetworkRoutesBackend)
        self.assertEqual(nr.status("tvs_via_usa")["tvs"][1]["mode"], "network")
        res = nr.set("tvs_via_usa", "office", True, ticket=Ticket("bdhat1.x", vid="v9"), request_id="r1")
        self.assertEqual(res["result"], "confirmed")
        self.assertEqual(broker.ops("network_routes.set"), [{"route": "tvs_via_usa", "tv": "office", "on": True,
                                                             "ticket": "bdhat1.x", "vid": "v9",
                                                             "request_id": "r1"}])

    def test_refusals_come_back_as_route_errors(self):
        self.broker(("unifi.route:tvs_via_usa",))
        with self.assertRaises(nr.RouteError) as ctx:
            nr.set("tvs_via_usa", "living_room", True, ticket="t", request_id="r1")
        self.assertEqual(ctx.exception.code, "invalid")

    def test_another_route_is_forbidden(self):
        broker = self.broker(("unifi.route:other",))
        for call in (lambda: nr.status("tvs_via_usa"),
                     lambda: nr.set("tvs_via_usa", "office", True, ticket="t", request_id="r1")):
            with self.assertRaises(nr.RouteError) as ctx:
                call()
            self.assertEqual(ctx.exception.code, "forbidden")
        self.assertEqual(broker.routes.calls, [])

    def test_set_is_never_retried_and_a_lost_answer_is_unconfirmed(self):
        client = mock.Mock()
        client.call.side_effect = rpc.BrokerError("cut", "unavailable", maybe_sent=True)
        backend = rpc.NetworkRoutesBackend(client)
        res = backend.set({"route": "tvs_via_usa", "tv": "office", "on": True, "ticket": "t", "request_id": "r"})
        self.assertEqual(res["result"], "unconfirmed")
        self.assertEqual(client.call.call_count, 1)
        self.assertNotIn("network_routes.set", rpc._READ_OPS)
        client.call.side_effect = rpc.BrokerError("no", "busy", 409, maybe_sent=False)
        with self.assertRaises(nr.RouteError) as ctx:
            backend.set({"route": "tvs_via_usa", "tv": "office", "on": True, "ticket": "t", "request_id": "r"})
        self.assertEqual(ctx.exception.code, "busy")

    def test_a_hub_error_reply_to_set_is_unconfirmed_not_a_failure(self):
        # Code-review check 5: a 5xx (the hub may have written) reads as "may have landed", never "failed".
        client = mock.Mock()
        client.call.side_effect = rpc.BrokerError("boom", "error", 500, maybe_sent=True)
        res = rpc.NetworkRoutesBackend(client).set({"route": "tvs_via_usa", "tv": "office", "on": True,
                                                    "ticket": "t", "request_id": "r"})
        self.assertEqual(res, {"route": "tvs_via_usa", "result": "unconfirmed", "seq": None})
        client.call.side_effect = rpc.BrokerError("boom", "error", 500, maybe_sent=True)
        with self.assertRaises(nr.RouteError):  # a status read is never turned into an answer
            rpc.NetworkRoutesBackend(client).status({"route": "tvs_via_usa"})

    def test_uninstall_restores_memory(self):
        self.broker(("unifi.route:tvs_via_usa",))
        rpc.uninstall()
        self.assertIsInstance(nr.backend(), nr.MemoryRoutesBackend)


if __name__ == "__main__":
    unittest.main()
