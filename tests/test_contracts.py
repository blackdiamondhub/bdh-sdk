import json
import os
import threading
import time
import unittest
from unittest import mock

from bdh_sdk import contracts, events, shares
from bdh_sdk.contracts import ContractError
from bdh_sdk.testing import FakeBroker

CAL = "calendar.upcoming/1"
SHARE = {"name": "calendar-upcoming", "type": "application/json", "title": "Upcoming events",
         "contract": CAL}


def event(**over):
    out = {"id": "f4:abc@google.com", "occurrence": "", "title": "PUW ➤ SEA Alaska Flight 2152",
           "start": "2026-12-18T18:53:00Z", "end": "2026-12-18T20:16:00Z", "all_day": False,
           "location": "Pullman/Moscow Regional Airport"}
    out.update(over)
    return out


def snapshot(*evs):
    return {"generated": "2026-12-03T17:00:00Z", "events": list(evs or [event()])}


class ValidateTests(unittest.TestCase):
    def test_accepts(self):
        contracts.validate(CAL, snapshot())
        contracts.validate(CAL, {"generated": "", "events": []})
        contracts.validate(CAL, snapshot(event(occurrence="2026-12-18T18:53:00Z", title="", location=""),
                                         event(id="x" * 300, title="t" * 200, location="l" * 200,
                                               occurrence="o" * 40, all_day=True)))
        self.assertEqual(json.loads(contracts.encode(CAL, snapshot())), snapshot())
        self.assertNotIn(b" ", contracts.encode(CAL, {"generated": "", "events": []}))
        self.assertIn("➤".encode(), contracts.encode(CAL, snapshot()))

    def test_rejects(self):
        bad = [
            [],
            {"events": []},
            {"generated": "", "events": [], "extra": 1},
            {"generated": 1, "events": []},
            {"generated": "", "events": {}},
            {"generated": "", "events": [event()] * 2001},
            snapshot(event(id="")),
            snapshot(event(id="x" * 301)),
            snapshot(event(occurrence="x" * 41)),
            snapshot(event(title="x" * 201)),
            snapshot(event(location="x" * 201)),
            snapshot(event(all_day=1)),
            snapshot(event(all_day="false")),
            snapshot(event(start=None)),
            snapshot(event(notes="secret")),
            snapshot({k: v for k, v in event().items() if k != "end"}),
            snapshot("not an object"),
        ]
        for data in bad:
            with self.subTest(data=str(data)[:80]), self.assertRaises(ContractError):
                contracts.validate(CAL, data)
        with self.assertRaises(ContractError):
            contracts.validate("calendar.unknown/1", snapshot())
        big = snapshot(*[event(id=str(i), title="t" * 200, location="l" * 200) for i in range(2000)])
        with self.assertRaises(ContractError):
            contracts.encode(CAL, big)  # valid, but over 1 MB


class ContractsBase(unittest.TestCase):
    def setUp(self):
        contracts._reset()
        self.broker = FakeBroker(app_id="hub_calendar", install=True).start()
        self.addCleanup(self.broker.stop)
        self.addCleanup(contracts._reset)
        self.broker.set_manifest_shares("hub_calendar", [SHARE])
        self.broker.grant_read("flights", CAL)
        self.broker.app_titles["hub_calendar"] = "Calendar"
        patcher = mock.patch.dict(os.environ, {"BDH_APP_ID": ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def as_app(self, app_id):
        self.broker.app_id = app_id
        os.environ["BDH_APP_ID"] = app_id


class PublishTests(ContractsBase):
    def test_publish_and_dedupe(self):
        self.as_app("hub_calendar")
        self.assertEqual(contracts.publish(CAL, snapshot()), 1)
        self.assertIsNone(contracts.publish(CAL, snapshot()))  # same bytes: nothing sent
        self.assertEqual(len(self.broker.ops("shares.publish")), 1)
        self.assertEqual([e[0] for e in self.broker.share_events], ["hub_calendar", "flights"])
        self.assertEqual(self.broker.share_events[-1][2]["contract"], CAL)
        with self.assertRaises(ContractError):
            contracts.publish(CAL, {"generated": "", "events": [], "x": 1})

    def test_needs_a_declared_share_and_allowed_provider(self):
        self.as_app("someone")
        self.broker.set_manifest_shares("someone", [SHARE])
        with self.assertRaises(shares.SharesError) as cm:
            contracts.publish(CAL, snapshot())
        self.assertEqual(cm.exception.code, "invalid")
        self.as_app("nobody")
        with self.assertRaises(ContractError):
            contracts.publish(CAL, snapshot())

    def test_hub_validates_too(self):
        self.as_app("hub_calendar")
        with self.assertRaises(shares.SharesError) as cm:
            shares.publish("calendar-upcoming", b'{"generated":"","events":[],"x":1}')
        self.assertEqual(cm.exception.code, "invalid")

    def test_rate_limited_publishes_coalesce(self):
        self.as_app("hub_calendar")
        self.broker.contract_publish_interval = 0.5
        name = SHARE["name"]
        with mock.patch.object(contracts, "MIN_INTERVAL", 1.0):
            self.assertEqual(contracts.publish(CAL, snapshot(), name=name), 1)
            self.assertIsNone(contracts.publish(CAL, snapshot(event(title="a")), name=name))
            self.assertIsNone(contracts.publish(CAL, snapshot(event(title="b")), name=name))
            self.assertEqual(len(self.broker.ops("shares.publish")), 1)
            deadline = time.monotonic() + 5
            while len(self.broker.ops("shares.publish")) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(len(self.broker.ops("shares.publish")), 2)
        self.as_app("flights")
        self.assertEqual(contracts.open_all(CAL)[0].data["events"][0]["title"], "b")

    def test_hub_rate_limit_is_retried(self):
        # A fresh process (no local timestamp) still gets rate_limited by the hub.
        self.as_app("hub_calendar")
        self.broker.contract_publish_interval = 1.0
        name = SHARE["name"]
        self.assertEqual(contracts.publish(CAL, snapshot(), name=name), 1)
        contracts._reset()
        with mock.patch.object(contracts, "MIN_INTERVAL", 1.0):
            self.assertIsNone(contracts.publish(CAL, snapshot(event(title="later")), name=name))
            deadline = time.monotonic() + 5
            while not contracts._published and time.monotonic() < deadline:
                time.sleep(0.02)
        revs = self.broker.share_revisions[("hub_calendar", "calendar-upcoming")]
        self.assertEqual(revs[-1]["revision"], 2)

    def test_reverting_to_published_data_cancels_pending(self):
        self.as_app("hub_calendar")
        with mock.patch.object(contracts, "MIN_INTERVAL", 60):
            contracts.publish(CAL, snapshot())
            contracts.publish(CAL, snapshot(event(title="a")))
            self.assertTrue(contracts._pending)
            contracts.publish(CAL, snapshot())
            self.assertFalse(contracts._pending)
            self.assertFalse(contracts._timers)


class ConsumerTests(ContractsBase):
    def publish(self, data, app="hub_calendar"):
        self.as_app(app)
        self.broker.contract_publish_interval = 0
        with mock.patch.object(contracts, "MIN_INTERVAL", 0):
            contracts.publish(CAL, data)
        self.as_app("flights")

    def test_open_all_caches_with_if_rev(self):
        self.publish(snapshot())
        (ds,) = contracts.open_all(CAL)
        self.assertEqual((ds.provider, ds.provider_title, ds.name), ("hub_calendar", "Calendar", "calendar-upcoming"))
        self.assertEqual(ds.data, snapshot())
        self.assertGreater(ds.rev, 0)
        self.assertEqual(len(self.broker.ops("shares.open")), 1)
        self.assertEqual(contracts.open_all(CAL), [ds])  # unchanged rev: no open
        self.assertEqual(len(self.broker.ops("shares.open")), 1)
        self.publish(snapshot(event(title="new")))
        (ds2,) = contracts.open_all(CAL)
        self.assertEqual(ds2.data["events"][0]["title"], "new")
        self.assertEqual(self.broker.ops("shares.open")[-1]["if_rev"], ds.rev)

    def test_not_modified_reuses_cache(self):
        self.publish(snapshot())
        (ds,) = contracts.open_all(CAL)
        self.assertIsNone(shares.open_share("hub_calendar", "calendar-upcoming", if_rev=ds.rev))
        # The list moved on but the open raced back to the same revision.
        with mock.patch.object(contracts, "_list", return_value={"shares": [
                {"provider": "hub_calendar", "name": "calendar-upcoming", "contract": CAL, "rev": ds.rev + 1}]}):
            self.assertEqual(contracts.open_all(CAL), [ds])

    def test_vanished_and_revoked_providers_drop(self):
        self.publish(snapshot())
        self.assertEqual(len(contracts.open_all(CAL)), 1)
        self.broker.revoke_read("flights", CAL)
        self.assertEqual(contracts.open_all(CAL), [])
        self.assertEqual(contracts._datasets, {})
        self.assertEqual(contracts.state(CAL), contracts.DECLINED)
        with self.assertRaises(shares.SharesError) as cm:
            shares.open_share("hub_calendar", "calendar-upcoming")
        self.assertEqual(cm.exception.code, "forbidden")

    def test_legacy_grant_does_not_open_contract_shares(self):
        self.publish(snapshot())
        self.as_app("other")
        self.broker.grant_share("other", "hub_calendar", "calendar-upcoming")
        self.assertEqual(contracts.open_all(CAL), [])
        self.assertEqual(shares.list_shares(), [])

    def test_unpublished_provider_and_own_shares_skipped(self):
        self.as_app("flights")
        self.assertEqual(contracts.open_all(CAL), [])
        self.assertEqual(contracts.state(CAL), contracts.GRANTED)
        self.as_app("hub_calendar")
        self.publish(snapshot())
        self.as_app("hub_calendar")
        self.assertEqual(contracts.open_all(CAL), [])

    def test_invalid_data_dropped(self):
        self.publish(snapshot())
        (ds,) = contracts.open_all(CAL)
        bad = json.dumps({"generated": "", "events": [], "x": 1}).encode()
        opened = shares.Opened(revision=2, type="application/json", title="", data=bad, rev=ds.rev + 1)
        with mock.patch.object(contracts, "_list", return_value={"shares": [
                {"provider": "hub_calendar", "name": "calendar-upcoming", "contract": CAL, "rev": ds.rev + 1}]}), \
                mock.patch.object(shares, "open_share", return_value=opened), \
                self.assertLogs("bdh_sdk.contracts", "WARNING"):
            self.assertEqual(contracts.open_all(CAL), [])
        self.assertEqual(contracts._datasets, {})

    def test_state(self):
        self.as_app("flights")
        self.broker.share_manifests.pop("hub_calendar")
        self.assertEqual(contracts.state(CAL), contracts.NO_PROVIDER)
        self.broker.set_manifest_shares("hub_calendar", [SHARE])
        self.assertEqual(contracts.state(CAL), contracts.GRANTED)
        self.broker.revoke_read("flights", CAL)
        self.assertEqual(contracts.state(CAL), contracts.DECLINED)
        # A provider the contract doesn't allow doesn't count.
        self.broker.grant_read("flights", CAL)
        self.broker.share_manifests.pop("hub_calendar")
        self.broker.set_manifest_shares("rogue", [SHARE])
        self.assertEqual(contracts.state(CAL), contracts.NO_PROVIDER)

    def test_for_plugin_seeds_reads(self):
        from bdh_sdk import PluginSpec
        spec = PluginSpec(id="flights", app="flights", reads=[{"contract": CAL, "why": "Finds flights."}])
        broker = FakeBroker.for_plugin(spec)
        self.assertEqual(broker.contract_reads["flights"], {CAL})


class OnChangeTests(ContractsBase):
    def setUp(self):
        super().setUp()
        events.reset()
        self.addCleanup(events.reset)
        self.as_app("flights")
        self.seen = []
        self.done = threading.Event()

        def handler(provider, name):
            self.seen.append((provider, name))
            self.done.set()
        self.sub = contracts.on_change(CAL, handler)

    def test_event_with_contract(self):
        events.deliver("_shares/hub_calendar/calendar-upcoming",
                       {"provider": "hub_calendar", "name": "calendar-upcoming", "revision": 3,
                        "contract": CAL, "rev": 9})
        events.deliver("_shares/sp/events", {"provider": "sp", "name": "events", "revision": 1})
        events.deliver("_shares/x/y", {"provider": "x", "name": "y", "revision": 1,
                                       "contract": "other.thing/1"})
        events.deliver("_shares/flights/calendar-upcoming",
                       {"provider": "flights", "name": "calendar-upcoming", "contract": CAL})
        self.assertTrue(events.flush())
        time.sleep(0.2)  # "sp/events" is looked up on a thread
        self.assertEqual(self.seen, [("hub_calendar", "calendar-upcoming")])

    def test_event_without_contract_is_looked_up(self):
        events.deliver("_shares/hub_calendar/calendar-upcoming",
                       {"provider": "hub_calendar", "name": "calendar-upcoming", "revision": 3})
        self.assertTrue(self.done.wait(5))
        self.assertEqual(self.seen, [("hub_calendar", "calendar-upcoming")])


if __name__ == "__main__":
    unittest.main()
