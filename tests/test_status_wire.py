"""Status wire rules (bdh-sdk#117): actions, row steppers, ``fresh``,
``testing.status_wire``, ``settings.strict`` and call deadlines."""
import json
import socket
import threading
import time
import unittest
from importlib import resources
from unittest import mock

from bdh_sdk import ha, hooks, rpc, settings
from bdh_sdk.plugins import Action, Status, StatusRow, Stepper
from bdh_sdk.testing import FakeBroker, StatusDropped, status_wire

VECTORS = json.loads(resources.files("bdh_sdk").joinpath("status_vectors.json").read_text())

PAUSE = Action("pause", "fa-solid fa-pause", "Pause", primary=True)
NEXT = Action("next", "fa-solid fa-forward-step", "Next")
DOWN = Action("vol_down", "fa-solid fa-minus", "Volume down")
UP = Action("vol_up", "fa-solid fa-plus", "Volume up")


def stepper(**kw):
    return Stepper(**{"down": DOWN, "up": UP, "text": "35%", **kw})


class VectorTests(unittest.TestCase):
    def test_action_vectors(self):
        for v in VECTORS["action"]:
            with self.subTest(v["name"]):
                self.assertEqual(hooks.clean_action(v["in"]), v["out"])

    def test_stepper_vectors(self):
        for v in VECTORS["stepper"]:
            with self.subTest(v["name"]):
                self.assertEqual(hooks.clean_stepper(v["in"], v["row_actions"]), v["out"])


class StatusValueTests(unittest.TestCase):
    def row(self, **kw):
        return StatusRow(**{"id": "g-abc", "title": "Kitchen", "actions": (PAUSE, NEXT), **kw})

    def test_stepper_on_the_wire(self):
        out = hooks.status_value(Status("1 playing", rows=(self.row(stepper=stepper(
            up=Action("vol_up", "fa-solid fa-plus", "Volume up", disabled=True), text="Max 27%")),)))
        row = out["rows"][0]
        self.assertEqual([a["id"] for a in row["actions"]], ["pause", "next"])
        self.assertEqual(row["stepper"]["text"], "Max 27%")
        self.assertEqual(row["stepper"]["down"]["id"], "vol_down")
        self.assertIs(row["stepper"]["up"]["disabled"], True)
        self.assertNotIn("disabled", row["stepper"]["down"])

    def test_malformed_stepper_drops_only_the_stepper(self):
        bad = [stepper(text="123456789"),
               stepper(up=DOWN),
               stepper(up=Action("next", "x")),
               stepper(down=Action("bad id", "x")),
               stepper(up=Action("vol_up", "x", disabled=1)),
               stepper(icon=None),
               Stepper(DOWN, "not an action", "1%")]
        for s in bad:
            with self.subTest(s=s):
                out = hooks.status_value(Status("x", rows=(self.row(stepper=s),)))
                row = out["rows"][0]
                self.assertNotIn("stepper", row)
                self.assertEqual([a["id"] for a in row["actions"]], ["pause", "next"])

    def test_stepper_budget_three_actions(self):
        row = self.row(actions=(PAUSE, NEXT, Action("stop", "x")), stepper=stepper())
        out = hooks.status_value(Status("x", rows=(row,)))["rows"][0]
        self.assertNotIn("stepper", out)
        self.assertEqual(len(out["actions"]), 3)

    def test_legacy_status_is_byte_identical(self):
        # What 0.65.0b3 sent for the same status, key for key.
        out = hooks.status_value(Status("1 playing", rows=(self.row(detail="Song"),),
                                        actions=(PAUSE,)))
        self.assertEqual(out, {
            "text": "1 playing", "level": "info",
            "rows": [{"id": "g-abc", "title": "Kitchen", "detail": "Song", "image": "",
                      "dimmed": False, "actions": [
                          {"id": "pause", "icon": "fa-solid fa-pause", "label": "Pause",
                           "primary": True},
                          {"id": "next", "icon": "fa-solid fa-forward-step", "label": "Next",
                           "primary": False}]}],
            "actions": [{"id": "pause", "icon": "fa-solid fa-pause", "label": "Pause",
                         "primary": True}]})

    def test_fresh(self):
        self.assertNotIn("fresh", hooks.status_value(Status("x")))
        self.assertIs(hooks.status_value(Status("x", fresh=False))["fresh"], False)

    def test_disabled_tile_action(self):
        out = hooks.status_value(Status("x", actions=(Action("a", "i", disabled=True),)))
        self.assertIs(out["actions"][0]["disabled"], True)


class StatusWireTests(unittest.TestCase):
    """The class guard: a declared row or action that never reaches the hub."""

    def test_passes_a_clean_status(self):
        out = status_wire(Status("x", rows=(StatusRow("g-1", "A", actions=(PAUSE, NEXT),
                                                      stepper=stepper()),)))
        self.assertEqual(out["rows"][0]["stepper"]["up"]["id"], "vol_up")

    def test_raises_on_a_dropped_row(self):
        # bdh-app-speakers#22: Sonos ids made every row invalid, so Skip never showed.
        with self.assertRaisesRegex(StatusDropped, "row 'sonos:RINCON_1'"):
            status_wire(Status("x", rows=(StatusRow("sonos:RINCON_1", "A", actions=(NEXT,)),)))

    def test_raises_on_a_dropped_action_or_stepper(self):
        with self.assertRaisesRegex(StatusDropped, "action 'nope!'"):
            status_wire(Status("x", actions=(Action("nope!", "i"),)))
        with self.assertRaisesRegex(StatusDropped, "stepper 'g-1'"):
            status_wire(Status("x", rows=(StatusRow("g-1", "A", stepper=stepper(text="far too long")),)))

    def test_is_an_assertion_error(self):
        self.assertTrue(issubclass(StatusDropped, AssertionError))


class StrictSettingsTests(unittest.TestCase):
    def setUp(self):
        self.broker = FakeBroker().start()
        self.addCleanup(self.broker.stop)
        self.client = rpc.Client(self.broker.url, "test-token", backoff=0)
        self.lookup = rpc.SettingsLookup(self.client, ttl=60)
        settings.set_store(self.lookup)
        self.addCleanup(settings.set_store, None)
        self.value = {"found": True, "value": "27"}
        self.broker.on("settings.get", lambda p: self.value)

    def test_strict_reads_now_not_from_cache(self):
        self.assertEqual(settings.app_setting("speakers", "cap"), "27")
        self.value = {"found": True, "value": "15"}
        self.assertEqual(settings.app_setting("speakers", "cap"), "27")  # cached
        with settings.strict():
            self.assertEqual(settings.app_setting("speakers", "cap"), "15")

    def test_strict_raises_when_the_hub_cannot_answer(self):
        self.assertEqual(settings.app_setting("speakers", "cap"), "27")
        self.broker.stop()
        self.assertEqual(settings.app_setting("speakers", "cap"), "27")  # not strict: stale ok
        with settings.strict(), self.assertRaises(settings.SettingsUnavailable):
            settings.app_setting("speakers", "cap", default="100")

    def test_strict_nothing_saved_uses_default(self):
        self.value = {"found": False}
        with settings.strict():
            self.assertEqual(settings.app_setting("speakers", "cap", default="100"), "100")

    def test_strict_store_without_fresh(self):
        def store(app_id, key):
            raise RuntimeError("db down")
        settings.set_store(store)
        with settings.strict(), self.assertRaises(settings.SettingsUnavailable):
            settings.app_setting("speakers", "cap", default="1")

    def test_strict_honours_the_deadline(self):
        self.broker.on("settings.get", lambda p: (time.sleep(1.0), self.value)[1])
        start = time.monotonic()
        with settings.strict(deadline=start + 0.3), self.assertRaises(settings.SettingsUnavailable):
            settings.app_setting("speakers", "cap", default="1")
        self.assertLess(time.monotonic() - start, 0.8)


class _RawServer:
    """A socket server that answers each connection with ``behaviour(conn)``."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.requests = 0
        self.stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.requests += 1
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    received = b""

    def _one(self, conn):
        try:
            self.received += conn.recv(65536)
            self.behaviour(conn, self.stop)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.stop.set()
        self.sock.close()


BODY = b'{"ok": true, "result": {"found": true, "value": 1}}'


def late(delay):
    def go(conn, stop):
        stop.wait(delay)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                     + str(len(BODY)).encode() + b"\r\n\r\n" + BODY)
    return go


def silent(conn, stop):
    stop.wait(30)


def drip(conn, stop):
    head = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(BODY)).encode() + b"\r\n\r\n")
    for i in range(len(head + BODY)):
        if stop.wait(0.1):
            return
        conn.sendall((head + BODY)[i:i + 1])


def drip_body(close_delimited):
    """The head arrives at once, so ``getresponse()`` returns; only the body drips. With
    ``Connection: close`` http.client hands the socket to the response (``conn.sock`` is None)."""
    def go(conn, stop):
        length = b"" if close_delimited else b"Content-Length: " + str(len(BODY)).encode() + b"\r\n"
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                     + length + b"\r\n")
        for i in range(len(BODY)):
            if stop.wait(0.1):
                return
            conn.sendall(BODY[i:i + 1])
    return go


class DeadlineTests(unittest.TestCase):
    def server(self, behaviour):
        s = _RawServer(behaviour)
        self.addCleanup(s.close)
        return rpc.Client(s.url, "t", timeout=10, backoff=0), s

    def assertCut(self, client, op, budget=0.4, slack=0.5):
        start = time.monotonic()
        with self.assertRaises(rpc.BrokerError) as cm:
            client.call(op, {}, deadline=start + budget)
        self.assertLess(time.monotonic() - start, budget + slack)
        return cm.exception

    def test_late_reply_is_cut_at_the_deadline(self):
        client, _ = self.server(late(2.0))
        self.assertEqual(self.assertCut(client, "ha.call_service").code, "timeout")

    def test_no_reply(self):
        client, _ = self.server(silent)
        self.assertEqual(self.assertCut(client, "settings.get").code, "timeout")

    def test_drip_cannot_hold_the_caller(self):
        # Each byte comes well inside the per-read timeout; only a whole-call deadline stops it.
        client, _ = self.server(drip)
        self.assertEqual(self.assertCut(client, "settings.get", budget=0.6).code, "timeout")

    def test_connection_close_body_drip_is_cut(self):
        # The body drips for ~5 s; the call must end at the 120 ms deadline, not when the body does.
        client, _ = self.server(drip_body(close_delimited=False))
        self.assertEqual(self.assertCut(client, "ha.call_service", budget=0.12, slack=0.25).code, "timeout")

    def test_close_delimited_body_drip_is_cut(self):
        client, _ = self.server(drip_body(close_delimited=True))
        self.assertEqual(self.assertCut(client, "settings.get", budget=0.12, slack=0.25).code, "timeout")

    def test_deadline_passing_during_connect_sends_nothing(self):
        import http.client
        client, s = self.server(late(0))
        real = http.client.HTTPConnection.connect

        def slow_connect(conn):
            real(conn)
            time.sleep(0.3)
        with mock.patch.object(http.client.HTTPConnection, "connect", slow_connect):
            with self.assertRaises(rpc.BrokerError) as cm:
                client.call("ha.call_service", {}, deadline=time.monotonic() + 0.1)
        self.assertEqual(cm.exception.code, "timeout")
        time.sleep(0.1)
        self.assertEqual(s.received, b"")  # the request was never written

    def test_in_time_reply_is_returned(self):
        client, _ = self.server(late(0.05))
        self.assertEqual(client.call("settings.get", {}, deadline=time.monotonic() + 2),
                         {"found": True, "value": 1})

    def test_reads_retry_only_inside_the_deadline_and_writes_never(self):
        def refuse(conn, stop):
            conn.sendall(b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n")
        client, s = self.server(refuse)
        client.backoff = 0.2
        with self.assertRaises(rpc.BrokerError):
            client.call("settings.get", {}, deadline=time.monotonic() + 0.1)
        self.assertEqual(s.requests, 1)  # the first backoff wouldn't fit
        with self.assertRaises(rpc.BrokerError):
            client.call("ha.call_service", {}, deadline=time.monotonic() + 5)
        self.assertEqual(s.requests, 2)

    def test_past_deadline_sends_nothing(self):
        client, s = self.server(late(0))
        with self.assertRaises(rpc.BrokerError) as cm:
            client.call("ha.call_service", {}, deadline=time.monotonic() - 1)
        self.assertEqual((cm.exception.code, s.requests), ("timeout", 0))

    def test_ha_helpers_pass_the_deadline(self):
        client = mock.Mock()
        client.call.return_value = [True, None]
        backend = rpc.HABackend(client)
        ha.set_backend(backend)
        self.addCleanup(ha.set_backend, None)
        ha.call_service("media_player", "volume_set", "media_player.k", {"volume_level": 0.3},
                        deadline=123.0)
        self.assertEqual(client.call.call_args.kwargs["deadline"], 123.0)
        client.call.return_value = []
        ha.get_all_states(deadline=124.0)
        self.assertEqual(client.call.call_args.kwargs["deadline"], 124.0)
        client.call.return_value = None
        ha.get_entity_state("media_player.k", deadline=125.0)
        self.assertEqual(client.call.call_args.kwargs["deadline"], 125.0)
        ha.get_entity_state("media_player.k")
        self.assertNotIn("deadline", client.call.call_args.kwargs)

    def test_app_state_passes_the_deadline(self):
        from bdh_sdk import storage

        client = mock.Mock()
        client.call.return_value = {"found": True, "value": 5}
        storage.set_state_backend(rpc.StateBackend(client))
        self.addCleanup(storage.set_state_backend, None)
        self.assertEqual(storage.app_state("speakers").get("k", deadline=9.0), 5)
        self.assertEqual(client.call.call_args.kwargs["deadline"], 9.0)
        storage.app_state("speakers").get("k")
        self.assertNotIn("deadline", client.call.call_args.kwargs)
        storage.set_state_backend(None)  # memory backend ignores it
        self.assertEqual(storage.app_state("speakers").get("k", 1, deadline=9.0), 1)


if __name__ == "__main__":
    unittest.main()
