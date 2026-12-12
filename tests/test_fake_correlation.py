"""0.67.1: the fake hub keeps a command's correlation id the way the hub does.

The hub (``appliances.control.consumer._correlation``) keeps a UUID as given and replaces any other id with
``uuid5(NAMESPACE_URL, "bdh:<sending app>:<id>")``; the connector's Execute carries that. Gemstone's page
matched its own non-UUID id against the hub's answer, and passed against the fake but not the hub (live MI
0.3.0b6). The fake must hand back the same id the hub would.
"""
import unittest
import uuid

from bdh_sdk import appliances as ap
from bdh_sdk.testing.appliances import FakeAppliances, install_fake_appliances


def hub_correlation(app_id, raw):
    """``appliances.control.consumer._correlation`` on hub main, as written there (str of the UUID it keeps)."""
    if raw is None:
        return None
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"bdh:{app_id}:{raw}"))


class FakeCorrelationTests(unittest.TestCase):
    def send(self, sender, correlation_id):
        """``sender`` sends power to a lamp bound to the connector ``lamp``; the Execute the connector got."""
        got = []
        hub = FakeAppliances(sender, grants=None if sender == "lamp" else ["appliances.control:lights/1.power"])
        hub.add("lamp1", "lights/1", connector="lamp", values={"online": True, "on": False})
        hub.route = lambda ref, cmd: (got.append(cmd), {"result": "accepted"})[1]
        with install_fake_appliances(hub):
            t = hub.ticket("lamp1", "power", True)
            res = ap.client.command("lamp1", "power", True, t, correlation_id=correlation_id)
        self.assertEqual(res.state, "accepted", res)
        self.assertEqual(len(got), 1)
        self.assertEqual(hub.commands[res.command_id]["correlation_id"], got[0].correlation_id)
        return got[0].correlation_id

    def test_a_non_uuid_id_is_namespaced_to_the_sending_app_like_the_hub(self):
        for sender in ("lamp", "ui"):
            for raw in ("gs1vw4ag", "try-7", "a" * 64):
                with self.subTest(sender=sender, raw=raw):
                    got = self.send(sender, raw)
                    self.assertEqual(got, hub_correlation(sender, raw))
                    self.assertNotEqual(got, raw)
        self.assertNotEqual(self.send("lamp", "gs1"), self.send("ui", "gs1"))  # another app, another id

    def test_a_uuid_is_kept(self):
        u = str(uuid.uuid4())
        self.assertEqual(self.send("lamp", u), u)
        self.assertEqual(self.send("lamp", u.upper()), u)  # the hub keeps the UUID, not the spelling

    def test_no_id_gets_a_fresh_uuid_like_the_hub_pipeline(self):
        # pipeline.py: ``correlation_id or uuid.uuid4()`` after _correlation.
        a, b = self.send("lamp", None), self.send("ui", None)
        for got in (a, b):
            self.assertIsNotNone(got)
            self.assertEqual(str(uuid.UUID(got)), got)
        self.assertNotEqual(a, b)


if __name__ == "__main__":
    unittest.main()
