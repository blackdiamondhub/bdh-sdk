"""M5 H2 §12 / P1: the preflight authority fence, the ``paused`` reason, the reasons:2 handshake and a
tolerant ``open_commands``."""
import sys
import time
import types
import unittest

from bdh_sdk import appliances as ap
from bdh_sdk.plugins import PluginSpec
from bdh_sdk.testing.appliances import ExecuteHarness, FakeAppliances, VendorDouble, install_fake_appliances

VENDOR = VendorDouble()
SEEN = []


def _execute(appliance, cmd):
    SEEN.append(cmd)
    VENDOR.read()
    refused = ap.preflight(cmd)
    if refused:
        return refused
    VENDOR.write(cmd.control, cmd.value)
    ap.report(appliance.key, {"online": True, "on": cmd.value}, command=cmd, sampled_at=time.time())
    return ap.Accepted()


CONNECTOR = types.ModuleType("m5_fenceconn")
CONNECTOR.execute = _execute
sys.modules["m5_fenceconn"] = CONNECTOR
SPEC = PluginSpec(id="lamp", app="m5_fenceconn", connector="m5_fenceconn", appliance_types=("lights/1",),
                  sources=("self",), lifecycle="always", headless=True, permissions=("appliances.report",))


class AuthorityFenceTests(unittest.TestCase):
    def setUp(self):
        global VENDOR
        VENDOR = VendorDouble()
        SEEN.clear()
        self.hub = FakeAppliances("lamp")
        self.harness = ExecuteHarness(SPEC, self.hub, vendor=VENDOR)
        self.addCleanup(self.harness.close)
        self.hub.add("lamp1", "lights/1", values={"online": True, "on": False})

    def command(self):
        return self.hub._op_command({"key": "lamp1", "control": "power", "value": True,
                                     "ticket": self.hub.ticket("lamp1", "power", True), "vid": self.hub.vid()})["command_id"]

    def test_ok_with_the_commands_authority_writes_once(self):
        # Also the negative control for the two refusals below: the same rig writes when the fence holds.
        cid = self.command()
        self.assertEqual(self.hub.status(cid).state, "observed")
        self.assertEqual(len(VENDOR.writes), 1)
        self.assertEqual(SEEN[0].authority, self.hub.commands[cid]["authority"])
        self.assertRegex(SEEN[0].authority, r"^[0-9a-f]{64}$")

    def test_an_ok_without_authority_is_refused_with_no_write(self):
        # A hub rolled back past the permit-time authority check answers a bare ok: fail closed.
        self.hub.legacy_preflight = True
        with self.assertLogs("bdh_sdk.appliances", "WARNING") as logs:
            cid = self.command()
        self.assertTrue(any("no authority" in m for m in logs.output))
        res = self.hub.status(cid)
        self.assertEqual((res.state, res.reason), ("refused", "hub_unreachable"))
        self.assertEqual(VENDOR.writes, [])

    def test_an_ok_naming_another_authority_is_refused_with_no_write(self):
        # The hub admitted a different authority than the one the command was sent under (same id).
        def swap(payload):
            rec = next(iter(self.hub.commands.values()))
            new = "ab" * 32
            rec["authority"] = self.hub.appliances["lamp1"]["authority"] = new

        self.hub.on_preflight = swap
        cid = self.command()
        res = self.hub.status(cid)
        self.assertEqual((res.state, res.reason), ("refused", "authority_changed"))
        self.assertEqual(VENDOR.writes, [])

    def test_a_same_id_authority_change_gets_no_permit(self):
        self.hub.auto_dispatch = False
        cid = self.command()
        self.hub.change_authority("lamp1")  # same contract id, same epoch
        self.hub.dispatch(cid)
        self.assertEqual(self.hub.status(cid).reason, "authority_changed")
        self.assertEqual(self.hub.writes_permitted(cid), 0)
        self.assertEqual(VENDOR.writes, [])

    def test_the_memory_backend_still_passes(self):
        self.assertRegex(ap.MEMORY_AUTHORITY, r"^0{64}$")


class CommandAuthorityFieldTests(unittest.TestCase):
    BASE = dict(command_id="c1", attempt_id="a1", key="lamp1", contract="lights/1", control="power", value=True,
                principal_class="admin", via="page", issued_at=1.0, send_by=11.0, binding_gen=1, auth_epoch=0)

    def test_round_trips_and_is_optional(self):
        cmd = ap.Command(**self.BASE, authority="ab" * 32)
        self.assertEqual(ap.Command.from_dict(cmd.to_dict()).authority, "ab" * 32)
        self.assertIsNone(ap.Command.from_dict(ap.Command(**self.BASE).to_dict()).authority)

    def test_rejects_a_non_digest(self):
        for bad in ("", "AB" * 32, "ab" * 31, 7, "zz" * 32):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ap.Command(**self.BASE, authority=bad)


class PausedReasonTests(unittest.TestCase):
    def setUp(self):
        self.hub = FakeAppliances("lamp")
        cm = install_fake_appliances(self.hub)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.hub.route = lambda ref, cmd: {"result": "accepted"}
        self.hub.add("lamp1", "lights/1", values={"online": True, "on": False})
        self.sent = []
        real = self.hub.consumer

        def spy(op, payload):
            self.sent.append((op, dict(payload)))
            return real(op, payload)

        self.hub.consumer = spy

    def test_paused_reaches_the_app(self):
        self.hub.paused = True
        res = ap.client.command("lamp1", "power", True, self.hub.ticket("lamp1", "power", True))
        self.assertEqual((res.state, res.reason), ("refused", "paused"))
        self.assertEqual(ap.REASON_WORDS["paused"], "Control is paused for now. Try again later.")
        self.assertIn("paused", ap.LINK_REASONS)
        self.assertNotIn("paused", ap.CONNECTOR_REASONS)

    def test_an_older_caller_hears_writes_disabled(self):
        # Negative control: without reasons:2 the same pause is the old reason.
        self.hub.paused = True
        out = self.hub.consumer("command", {"key": "lamp1", "control": "power", "value": True,
                                            "ticket": self.hub.ticket("lamp1", "power", True), "vid": self.hub.vid()})
        self.assertEqual(out["reason"], "writes_disabled")

    def test_every_consumer_op_says_reasons_2(self):
        res = ap.client.command("lamp1", "power", True, self.hub.ticket("lamp1", "power", True))
        ap.client.status(res.command_id)
        ap.client.open_commands("lamp1")
        ops = {op: p.get("reasons") for op, p in self.sent}
        self.assertEqual(ops, {"command": 2, "command_status": 2, "open_commands": 2})
        self.assertEqual(ap.REASONS_LEVEL, 2)

    def test_command_result_reads_paused(self):
        r = ap.CommandResult.from_dict({"command_id": None, "state": "refused", "reason": "paused", "at": 1.0})
        self.assertEqual(r.reason, "paused")


class TolerantOpenCommandsTests(unittest.TestCase):
    ROWS = [{"command_id": "c1", "state": "observed", "reason": None, "at": 1.0},
            {"command_id": "c2", "state": "refused", "reason": "a_reason_from_a_newer_hub", "at": 2.0},
            {"command_id": "c3", "state": "sideways", "at": 3.0},
            "not a row",
            {"command_id": "c4", "state": "dispatched", "reason": None, "at": 4.0}]

    def setUp(self):
        self.hub = FakeAppliances("lamp")
        cm = install_fake_appliances(self.hub)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.hub.add("lamp1", "lights/1")
        self.hub._op_open_commands = lambda p: {"commands": list(self.ROWS)}

    def test_bad_rows_are_left_out_and_logged(self):
        with self.assertLogs("bdh_sdk.appliances", "WARNING") as logs:
            got = ap.client.open_commands("lamp1")
        self.assertEqual([r.command_id for r in got], ["c1", "c4"])
        self.assertEqual(len(logs.output), 3)

    def test_negative_control_each_bad_row_alone_fails_to_parse(self):
        for row in self.ROWS[1:4]:
            with self.subTest(row=row), self.assertRaises((ValueError, TypeError, KeyError, AttributeError)):
                ap.CommandResult.from_dict(row)

    def test_a_non_list_answer_is_empty(self):
        self.hub._op_open_commands = lambda p: {"commands": "nope"}
        self.assertEqual(ap.client.open_commands("lamp1"), [])


if __name__ == "__main__":
    unittest.main()
