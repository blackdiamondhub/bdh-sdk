import unittest
from unittest import mock

from bdh_sdk import notify, rpc
from bdh_sdk.testing import FakeBroker


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(notify.set_backend, None)
        notify.set_backend(None)

    def test_bad_arguments_raise(self):
        bad = [
            {"title": ""}, {"title": "x" * (notify.MAX_TITLE + 1)}, {"title": None},
            {"message": "  "}, {"message": "x" * (notify.MAX_MESSAGE + 1)},
            {"key": ""}, {"key": "k" * (notify.MAX_KEY + 1)},
            {"priority": "max"}, {"priority": 5},
            {"click": "status/"}, {"click": "https://evil.example/"}, {"click": "//evil.example/"},
            {"click": "/../settings/"}, {"click": "/a b"},
        ]
        for change in bad:
            args = {"title": "Backup failed", "message": "Disk full", **change}
            with self.subTest(change=change), self.assertRaises(ValueError):
                notify.phone(args.pop("title"), args.pop("message"), **args)
        self.assertEqual(notify.sent(), [])

    def test_limits_and_priorities_accepted(self):
        for priority in notify.PRIORITIES:
            self.assertTrue(notify.phone("t" * notify.MAX_TITLE, "m" * notify.MAX_MESSAGE,
                                         priority=priority, click="/status/?x=1", key="k", app="nas"))
        self.assertEqual([n["priority"] for n in notify.sent()], list(notify.PRIORITIES))
        self.assertEqual(notify.sent()[0]["app"], "nas")

    def test_memory_backend_records(self):
        with mock.patch.dict("os.environ", {"BDH_APP_ID": "backup"}):
            self.assertTrue(notify.phone("Backup failed", "Disk full", key="disk"))
        self.assertEqual(notify.sent(), [{"app": "backup", "title": "Backup failed", "message": "Disk full",
                                          "key": "disk", "priority": "default", "click": None}])

    def test_delivery_failure_never_raises(self):
        backend = mock.Mock()
        backend.phone.side_effect = OSError("down")
        notify.set_backend(backend)
        with self.assertLogs("bdh_sdk.notify", "WARNING"):
            self.assertFalse(notify.phone("t", "m"))
        backend.phone.return_value, backend.phone.side_effect = False, None
        self.assertFalse(notify.phone("t", "m"))
        self.assertEqual(notify.sent(), [])


class BrokerTests(unittest.TestCase):
    def broker(self, permissions):
        spec = mock.Mock(id="backup", permissions=permissions)
        broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(broker.stop)
        return broker

    def test_goes_to_the_broker_with_the_grant(self):
        broker = self.broker(("notify.phone",))
        self.assertTrue(notify.phone("Backup failed", "Disk full", key="disk", priority="high",
                                     click="/status/", app="ignored"))
        self.assertEqual(broker.ops("notify.phone"), [{"title": "Backup failed", "message": "Disk full",
                                                       "key": "disk", "priority": "high", "click": "/status/"}])
        self.assertEqual(broker.phone_notifications[0]["app"], "backup")
        self.assertEqual(notify.sent(), [])

    def test_without_the_grant_it_is_refused_but_does_not_raise(self):
        broker = self.broker(("alerts",))
        with self.assertLogs("bdh_sdk.notify", "WARNING") as logs:
            self.assertFalse(notify.phone("Backup failed", "Disk full"))
        self.assertIn("forbidden", logs.output[0])
        self.assertEqual(broker.phone_notifications, [])

    def test_hub_not_sending_is_false(self):
        broker = self.broker(("notify.phone",))
        broker.on("notify.phone", lambda p: {"delivered": False})
        self.assertFalse(notify.phone("t", "m"))

    def test_uninstall_restores_memory(self):
        self.broker(("notify.phone",))
        self.assertIsInstance(notify._backend, rpc.NotifyBackend)
        rpc.uninstall()
        self.assertIsInstance(notify._backend, notify.MemoryNotifyBackend)


if __name__ == "__main__":
    unittest.main()
