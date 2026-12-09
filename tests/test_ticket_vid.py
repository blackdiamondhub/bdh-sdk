"""0.67.0b1, M8 §2.1: a page ticket travels with the visitor id (``vid``) of the request it came with.

The hub's ``appliances.command`` answers a page ticket without its session's vid ``bad_ticket``; the SDK
must carry the vid from the signed identity to ``client.command`` without the app doing anything.
"""
import copy
import json
import pickle
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from bdh_sdk import appliances as ap
from bdh_sdk import identity as ident
from bdh_sdk.testing.appliances import FakeAppliances, install_fake_appliances

TOKEN = "app-token"
T = "bdhpt1.abcDEF_123-x"


class _Recorder:
    """A backend that records each consumer call and answers ``accepted``."""

    def __init__(self):
        self.calls = []

    def consumer(self, op, payload):
        self.calls.append((op, dict(payload)))
        if op == "command":
            return {"command_id": str(uuid.uuid4()), "state": "accepted", "reason": None, "at": 1.0,
                    "value_observed": None}
        return {"appliances": [], "commands": [], "next_allowed_at": None}


class TicketTypeTests(unittest.TestCase):
    def test_a_ticket_is_the_string_plus_its_vid(self):
        t = ap.Ticket(T, "vid_A-1")
        self.assertIsInstance(t, str)
        self.assertEqual(t, T)
        self.assertEqual(t.vid, "vid_A-1")
        self.assertEqual(json.dumps({"t": t}), json.dumps({"t": T}))
        self.assertNotIn(T, repr(t))  # never the ticket itself in a log line
        for clone in (pickle.loads(pickle.dumps(t)), copy.copy(t), copy.deepcopy(t)):
            self.assertEqual((clone, clone.vid), (T, "vid_A-1"))

    def test_a_malformed_vid_is_dropped_not_sent(self):
        for bad in (None, 5, "", "has space", "x" * 65, "ä", "a/b"):
            with self.subTest(bad=bad):
                self.assertEqual(ap.Ticket(T, bad).vid, "")


class TicketFromRequestTests(unittest.TestCase):
    def tearDown(self):
        ap.set_backend(None)

    def test_the_request_vid_rides_on_the_ticket(self):
        req = SimpleNamespace(POST={"bdh_ticket": T}, bdh_visitor_id="vidA")
        t = ap.ticket(req)
        self.assertEqual((t, t.vid), (T, "vidA"))

    def test_json_bodies_too(self):
        req = SimpleNamespace(POST={}, content_type="application/json", body=json.dumps({"bdh_ticket": T}).encode(),
                              bdh_visitor_id="vidB")
        self.assertEqual(ap.ticket(req).vid, "vidB")

    def test_without_identity_the_backend_hook_supplies_it(self):
        # Tests post to views without the hub's signed identity; the fake hub knows the ticket's session.
        hub = FakeAppliances("ui")
        hub.add("lamp1", "lights/1", connector="ui")
        with install_fake_appliances(hub):
            raw = str(hub.ticket("lamp1", "power", True, session="s7"))
            self.assertEqual(ap.ticket(SimpleNamespace(POST={"bdh_ticket": raw})).vid, hub.vid("s7"))
            # The request's own vid wins over the hook.
            self.assertEqual(ap.ticket(SimpleNamespace(POST={"bdh_ticket": raw}, bdh_visitor_id="mine")).vid,
                             "mine")

    def test_no_hook_and_no_identity_means_no_vid(self):
        ap.set_backend(_Recorder())
        self.assertEqual(ap.ticket(SimpleNamespace(POST={"bdh_ticket": T})).vid, "")

    def test_a_bad_ticket_is_still_none(self):
        self.assertIsNone(ap.ticket(SimpleNamespace(POST={"bdh_ticket": "nope"}, bdh_visitor_id="v")))


class ClientSendsVidTests(unittest.TestCase):
    def setUp(self):
        self.rec = _Recorder()
        ap.set_backend(self.rec)

    def tearDown(self):
        ap.set_backend(None)

    def sent(self, op="command"):
        return [p for o, p in self.rec.calls if o == op][-1]

    def test_command_sends_the_tickets_vid(self):
        ap.client.command("lamp1", "power", True, ap.Ticket(T, "vidA"))
        p = self.sent()
        self.assertEqual((p["ticket"], p["vid"]), (T, "vidA"))
        self.assertIs(type(p["ticket"]), str)  # the plain string on the wire

    def test_an_explicit_vid_wins(self):
        ap.client.command("lamp1", "power", True, ap.Ticket(T, "vidA"), vid="vidB")
        self.assertEqual(self.sent()["vid"], "vidB")
        ap.client.command("lamp1", "power", True, T, vid="vidC")
        self.assertEqual(self.sent()["vid"], "vidC")

    def test_a_plain_ticket_sends_no_vid(self):
        ap.client.command("lamp1", "power", True, T)
        self.assertNotIn("vid", self.sent())

    def test_a_bad_explicit_vid_is_a_caller_error(self):
        for bad in (5, "", "has space", "x" * 65):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ap.client.command("lamp1", "power", True, T, vid=bad)
        self.assertEqual([o for o, _ in self.rec.calls], [])

    def test_ticketed_reads_send_it_too(self):
        t = ap.Ticket(T, "vidR")
        ap.client.state("lamp1", ticket=t)
        ap.client.history("lamp1", "on", 1, 2, ticket=t)
        ap.client.next_allowed("lamp1", "power", ticket=t)
        ap.client.open_commands("lamp1", ticket=t)
        for op in ("state", "history", "next_allowed", "open_commands"):
            with self.subTest(op=op):
                self.assertEqual(self.sent(op)["vid"], "vidR")


class FakeVidGateTests(unittest.TestCase):
    """The fake hub holds the gate the hub does, so app tests catch a ticket sent without its vid."""

    def setUp(self):
        self.hub = FakeAppliances("ui", auto_dispatch=False)
        self.hub.add("lamp1", "lights/1", connector="ui")
        self._ctx = install_fake_appliances(self.hub)
        self._ctx.__enter__()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def test_the_session_vid_passes(self):
        res = ap.client.command("lamp1", "power", True, self.hub.ticket("lamp1", "power", True))
        self.assertEqual(res.state, "accepted")

    def test_no_vid_or_another_sessions_is_bad_ticket_and_spends_nothing(self):
        cases = {
            "no vid": lambda t: ap.client.command("lamp1", "power", True, str(t)),
            "other session": lambda t: ap.client.command("lamp1", "power", True, t, vid=self.hub.vid("s2")),
            "raw, empty vid": lambda t: ap.CommandResult.from_dict(self.hub.consumer(
                "command", {"key": "lamp1", "control": "power", "value": True, "ticket": str(t), "vid": ""})),
        }
        for name, send in cases.items():
            with self.subTest(name):
                t = self.hub.ticket("lamp1", "power", True)
                res = send(t)
                self.assertEqual((res.state, res.reason), ("refused", "bad_ticket"))
                self.assertEqual(self.hub.tickets[str(t)]["uses"], 1)  # not spent
                self.assertEqual(self.hub.commands, {})
                # Positive control: the same ticket with its vid still works.
                self.assertEqual(ap.client.command("lamp1", "power", True, t).state, "accepted")
                self.hub.commands.clear()
                self.hub.requests.clear()

    def test_a_hub_before_the_gate(self):
        self.hub.require_vid = False
        t = self.hub.ticket("lamp1", "power", True)
        self.assertEqual(ap.client.command("lamp1", "power", True, str(t)).state, "accepted")

    def test_tool_tickets_bind_the_person_not_a_visitor(self):
        t = self.hub.ticket(principal="admin", kind="tool")
        self.assertEqual(ap.client.command("lamp1", "power", True, str(t)).state, "accepted")

    def test_screen_confirm_carries_it(self):
        self.assertEqual(self.hub.confirm("lamp1", "power", True)["state"], "accepted")

    def test_the_vid_is_checked_before_any_grant(self):
        """An unbound ticket never shows whether a grant (or the appliance) exists: bad_ticket first."""
        hub = FakeAppliances("ui", grants=[], auto_dispatch=False)
        hub.add("lamp1", "lights/1", connector="other")
        for key in ("lamp1", "ghost"):
            with self.subTest(key=key):
                bare = hub.consumer("command", {"key": key, "control": "power", "value": True,
                                                "ticket": str(hub.ticket(key, "power", True))})
                self.assertEqual((bare["state"], bare["reason"]), ("refused", "bad_ticket"))
                t = hub.ticket(key, "power", True)
                bound = hub.consumer("command", {"key": key, "control": "power", "value": True, "ticket": str(t),
                                                 "vid": t.vid})
                self.assertEqual((bound["state"], bound["reason"]), ("refused", "not_granted"))


class FakeReplayCallerTests(unittest.TestCase):
    """Review r1 H (M8 §2.3.1), as the hub: the credential and its vid before the receipt is looked up, and
    the receipt only to the caller that made it. Never another session's command id."""

    BASE = {"key": "lamp1", "control": "power", "value": True, "request_id": "r1"}

    def setUp(self):
        self.hub = FakeAppliances("ui", auto_dispatch=False)
        self.hub.add("lamp1", "lights/1", connector="ui")
        self.t = self.hub.ticket("lamp1", "power", True, request_id="r1")
        self.first = self.send(ticket=str(self.t), vid=self.t.vid)
        self.assertEqual(self.first["state"], "accepted")

    def send(self, **extra):
        return self.hub.consumer("command", {**self.BASE, **extra})

    def assert_no_leak(self, res, reason):
        self.assertEqual((res["state"], res["reason"], res.get("command_id"), res.get("replayed", False)),
                         ("refused", reason, None, False), res)
        self.assertNotIn(self.first["command_id"], json.dumps(res))
        self.assertEqual(len(self.hub.commands), 1)

    def test_a_missing_malformed_or_foreign_vid_never_gets_the_receipt(self):
        for name, vid in (("no vid", None), ("empty", ""), ("not a string", 5), ("malformed", self.t.vid + "x"),
                          ("another session's", self.hub.vid("s2"))):
            with self.subTest(name):
                extra = {"ticket": str(self.t)}
                if vid is not None:
                    extra["vid"] = vid
                self.assert_no_leak(self.send(**extra), "bad_ticket")

    def test_no_ticket_or_an_unknown_one_never_gets_the_receipt(self):
        self.assert_no_leak(self.send(), "needs_ticket")
        self.assert_no_leak(self.send(ticket="bdhpt1.nope", vid=self.t.vid), "bad_ticket")

    def test_another_valid_caller_gets_request_id_reused(self):
        for name, kw in (("another session", {"session": "s2"}), ("a guest", {"session": "s3", "principal": "guest"})):
            with self.subTest(name):
                theirs = self.hub.ticket("lamp1", "power", True, request_id="r1", **kw)
                self.assert_no_leak(self.send(ticket=str(theirs), vid=theirs.vid), "request_id_reused")
                self.assertEqual(self.hub.tickets[str(theirs)]["uses"], 1)  # nothing spent

    def test_the_same_session_retrying_gets_its_receipt(self):
        """The negative control: the spent ticket, and a fresh one of the same session, are replayed."""
        fresh = self.hub.ticket("lamp1", "power", True, request_id="r1")
        for name, t in (("the same ticket", self.t), ("a fresh ticket", fresh)):
            with self.subTest(name):
                again = self.send(ticket=str(t), vid=t.vid)
                self.assertEqual((again["command_id"], again["replayed"]), (self.first["command_id"], True))
        self.assertEqual(len(self.hub.commands), 1)

    def test_the_screen_confirm_path_shares_the_rule(self):
        """S14 (``confirm``) submits through the same op: another session's confirm of the id is reused."""
        first = self.hub.confirm("lamp1", "power", False, request_id="c1")
        self.assertEqual(first["state"], "accepted")
        with mock.patch.object(self.hub, "vid", side_effect=lambda session="s1": "fakevid-other"):
            theirs = self.hub.confirm("lamp1", "power", False, request_id="c1")
        self.assertEqual((theirs["state"], theirs["reason"], theirs.get("command_id")),
                         ("refused", "request_id_reused", None))
        again = self.hub.confirm("lamp1", "power", False, request_id="c1")
        self.assertEqual((again["command_id"], again["replayed"]), (first["command_id"], True))


@mock.patch.dict("os.environ", {"BDH_APP_TOKEN": TOKEN})
class MiddlewareVidTests(unittest.TestCase):
    def setUp(self):
        try:
            import django  # noqa: F401
        except ImportError:
            self.skipTest("django not installed")
        from django.conf import settings
        if not settings.configured:
            settings.configure()

    def _req(self, who):
        h = ident.signed_headers(TOKEN, "POST", "/x/", who)
        return SimpleNamespace(path="/x/", method="POST", headers=h, body=b"", get_full_path=lambda: "/x/",
                               POST={"bdh_ticket": T})

    def test_the_signed_vid_reaches_the_ticket(self):
        mw = ident.IdentityMiddleware(lambda r: r)
        req = self._req({"u": "steve", "mode": "admin", "vid": "hubVid_22chars-abcdefg"})
        mw(req)
        self.assertEqual(req.bdh_visitor_id, "hubVid_22chars-abcdefg")
        self.assertEqual(ap.ticket(req).vid, "hubVid_22chars-abcdefg")

    def test_no_or_odd_vid_is_empty(self):
        mw = ident.IdentityMiddleware(lambda r: r)
        for who in ({"u": "steve"}, {"vid": 7}, {"vid": None}, {}):
            with self.subTest(who=who):
                req = self._req(who)
                mw(req)
                self.assertEqual(req.bdh_visitor_id, "")


if __name__ == "__main__":
    unittest.main()
