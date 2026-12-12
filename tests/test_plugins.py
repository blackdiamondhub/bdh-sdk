import dataclasses
import json
import os
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

import bdh_sdk
from bdh_sdk.plugins import BOOL, CHOICE, INT, MULTI, TIME, valid_permission
from bdh_sdk import (
    ALL_MODES,
    API_VERSION,
    Card,
    ENTRY_POINT_GROUP,
    INFO,
    ADMIN,
    ADMIN_ONLY,
    GUEST,
    PluginSpec,
    SettingsPage,
    Reading,
    Setting,
    Shortcut,
    Stay,
    Status,
    Tile,
)


class ContractTests(unittest.TestCase):
    def test_spec_defaults(self):
        spec = PluginSpec(id="wifi", app="wifi")
        self.assertEqual(spec.api_version, API_VERSION)
        self.assertEqual(spec.tiles, ())
        for name in ("urls", "url_prefix", "status", "shortcuts",
                     "run_shortcut", "run_action", "websocket_routes", "stay", "card"):
            self.assertIsNone(getattr(spec, name), name)

    def test_prefix_defaults_to_id_and_honours_override(self):
        self.assertEqual(PluginSpec(id="wifi", app="wifi").prefix, "wifi/")
        self.assertEqual(
            PluginSpec(id="wifi", app="wifi", url_prefix="net/").prefix, "net/"
        )
        self.assertEqual(PluginSpec(id="home", app="home", url_prefix="").prefix, "")

    def test_tile_status_shortcut_defaults(self):
        tile = Tile(title="Wi-Fi", url_name="wifi:index",
                    icon="wifi/hub/icon.svg", section="lodge")
        self.assertEqual((tile.subtitle, tile.order, tile.modes), ("", 100, ALL_MODES))
        self.assertEqual(Status("ok").level, INFO)
        shortcut = Shortcut(id="movie", title="Movie", icon="fa-solid fa-film")
        self.assertEqual(shortcut.modes, ADMIN_ONLY)
        self.assertEqual(ADMIN_ONLY, frozenset({ADMIN}))
        self.assertEqual(ALL_MODES, frozenset({GUEST, ADMIN}))


class RoleTests(unittest.TestCase):
    """0.57 renamed "owner" to "admin" and folded "dashboard" into "guest";
    0.59 removed the old names."""

    def test_old_names_are_gone(self):
        import bdh_sdk.plugins as plugins

        for name in ("OWNER", "OWNER_ONLY", "DASHBOARD"):
            self.assertFalse(hasattr(bdh_sdk, name), name)
        for name in ("normalize_mode", "normalize_modes", "wire_mode", "wire_modes", "LEGACY_STAY_KEY"):
            self.assertFalse(hasattr(plugins, name), name)
        with self.assertRaises(TypeError):
            Stay("A", owner=True)

    def test_modes_must_be_roles(self):
        from bdh_sdk.plugins import allows
        from bdh_sdk.tools import Tool

        for bad in ({"owner"}, {"dashboard"}, {"guest", "owner"}):
            with self.assertRaises(ValueError):
                Tile("t", "u", "i", "more", modes=bad)
            with self.assertRaises(ValueError):
                Shortcut("s", "t", "i", modes=bad)
            with self.assertRaises(ValueError):
                Tool("t", "T", "d.", modes=bad)
        with self.assertRaises(ValueError):
            Shortcut("s", "t", "i", modes="admin")
        self.assertEqual(Tile("t", "u", "i", "more", modes=[GUEST]).modes, frozenset({GUEST}))
        self.assertTrue(allows(ADMIN_ONLY, "admin"))
        self.assertFalse(allows(ADMIN_ONLY, "guest"))
        self.assertFalse(allows({"guest"}, "dashboard"))
        self.assertFalse(allows(ALL_MODES, "owner"))

    def test_stay_admin_flag(self):
        from bdh_sdk.plugins import stay_is_admin

        self.assertTrue(Stay("A", admin=True).admin)
        self.assertFalse(Stay("A").admin)
        self.assertTrue(stay_is_admin({"admin": True}))
        self.assertFalse(stay_is_admin({"owner": True}))
        self.assertFalse(stay_is_admin(None))

    def test_core_never_spells_the_old_mode_names(self):
        """"owner"/"dashboard" are no longer modes: a new spot that spells
        them should use ADMIN/GUEST (or another word)."""
        import re

        # (file, a piece of the line): the unrelated "owner" of a share blob. An appliance contract's
        # "owner" (seam S1) is the app that owns it, not a mode: the whole registry module may say it.
        allowed = {("testing/__init__.py", "(owner, sha256)")}
        allowed_files = {"appliance_contracts.py"}
        root = Path(bdh_sdk.__file__).parent
        bad = []
        for path in sorted(root.rglob("*")):
            if path.suffix not in {".py", ".html", ".js", ".css", ".txt"} or path.name == "qr.py":
                continue
            rel = path.relative_to(root).as_posix()
            if rel.startswith("runtime/static/vendor/"):  # third-party Bootstrap/Font Awesome, the hub's copies
                continue
            words = r"dashboard" if path.name in allowed_files else r"owner|dashboard"
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(words, line, re.I) and not any(
                        name == rel and piece in line for name, piece in allowed):
                    bad.append(f"{path.relative_to(root)}:{n}: {line.strip()}")
        self.assertEqual(bad, [])

    def test_dataclasses_are_frozen(self):
        objs = [
            PluginSpec(id="wifi", app="wifi"),
            Tile(title="t", url_name="u", icon="i", section="more"),
            Status("x"),
            Shortcut(id="s", title="t", icon="i"),
            Stay("Smith"),
            Card("Vacation mode"),
            Reading("Hot tub", 39, "C"),
        ]
        for obj in objs:
            field = dataclasses.fields(obj)[0].name
            with self.subTest(type(obj).__name__), \
                    self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(obj, field, "changed")

    def test_package_metadata(self):
        self.assertEqual(ENTRY_POINT_GROUP, "blackdiamondhub.plugins")
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        with pyproject.open("rb") as f:
            self.assertEqual(bdh_sdk.__version__, tomllib.load(f)["project"]["version"])
        for name in bdh_sdk.__all__:
            self.assertTrue(hasattr(bdh_sdk, name), name)

    def test_import_does_not_load_django(self):
        code = (
            "import sys, json, bdh_sdk, bdh_sdk.settings, bdh_sdk.testing;"
            "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] == 'django')))"
        )
        env = dict(os.environ)
        env.pop("DJANGO_SETTINGS_MODULE", None)
        env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
        proc = subprocess.run([sys.executable, "-c", code], env=env,
                              capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(proc.stdout), [])


class ManifestTests(unittest.TestCase):
    def test_defaults(self):
        m = PluginSpec(id="wifi", app="wifi").manifest()
        self.assertEqual(
            (m["network"], m["lifecycle"], m["memory_mb"], m["permissions"], m["companions"]),
            ("outbound", "on_demand", 96, [], []),
        )
        self.assertEqual(m["wake_every"], 0)

    def test_wake_every(self):
        m = PluginSpec(id="weather", app="weather", wake_every=4 * 3600).manifest()
        self.assertEqual(m["wake_every"], 4 * 3600)

    def test_valid_permissions(self):
        perms = ("ha.read:sensor.*", "ha.read:*", "ha.read:light.kitchen",
                 "ha.call:light.turn_on", "ha.call:scene.*",
                 "events.publish:cameras/motion", "events.subscribe:cameras/#",
                 "alerts", "speakers", "media", "displays.read", "stays.read", "assistant.control",
                 "notify.phone", "prefs.read", "appliances.report")
        spec = PluginSpec(id="a", app="a", permissions=perms)
        self.assertEqual(spec.manifest()["permissions"], sorted(perms))

    def test_rejects_bad_manifest(self):
        bad = [
            {"permissions": ("ha.call:*",)},
            {"permissions": ("ha.read:Light.X",)},
            {"permissions": ("ha.*",)},
            {"permissions": ("docker",)},
            {"permissions": ("events.publish:",)},
            {"network": "host"},
            {"lifecycle": "sometimes"},
            {"memory_mb": 1024},
            {"memory_mb": 8},
            {"memory_mb": "96"},
            {"companions": ("redis",)},
            {"companions": ("go2rtc", "aec")},
            {"companions": ("aec",), "network": "lan"},
            {"wake_every": 60},
            {"wake_every": 30 * 24 * 3600},
            {"wake_every": "3600"},
            {"wake_every": True},
        ]
        for kwargs in bad:
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                with self.assertRaises(ValueError):
                    PluginSpec(id="a", app="a", **kwargs)

    def test_aec_companion(self):
        spec = PluginSpec(id="a", app="a", network="lan", companions=("go2rtc", "aec"))
        self.assertEqual(spec.manifest()["companions"], ["go2rtc", "aec"])

    def test_connector(self):
        m = PluginSpec(id="a", app="a").manifest()
        self.assertEqual((m["kind"], m["appliance_types"]), ("app", []))
        spec = PluginSpec(id="rheem", app="rheem", kind="connector", appliance_types=["water_heater/1"],
                          connector="rheem.connector", lifecycle="always")
        self.assertEqual(spec.appliance_types, ("water_heater/1",))
        m = spec.manifest()
        self.assertEqual((m["kind"], m["appliance_types"]), ("connector", ["water_heater/1"]))
        self.assertEqual((m["capabilities"], m["sources"]), (["connector"], ["bridge"]))
        # kind is derived: left out it's the same; with pages it's an app that also has a connector
        self.assertEqual(PluginSpec(id="rheem", app="rheem", appliance_types=["water_heater/1"],
                                    connector="rheem.connector", lifecycle="always").kind, "connector")
        both = PluginSpec(id="petkit", app="petkit", urls="petkit.urls", appliance_types=["pet_feeder/1"],
                          connector="petkit.connector", lifecycle="always", sources=["self"])
        self.assertEqual((both.kind, both.manifest()["capabilities"], both.manifest()["sources"]),
                         ("app", ["ui", "connector"], ["self"]))
        self.assertNotIn("sources", PluginSpec(id="a", app="a").manifest())
        hash(spec)

    def test_headless(self):
        spec = PluginSpec(id="rheem", app="rheem", kind="connector", appliance_types=["water_heater/1"],
                          connector="rheem.connector", headless=True, startup="rheem.start", lifecycle="always")
        self.assertTrue(spec.headless)
        self.assertFalse(PluginSpec(id="a", app="a").headless)
        bad = [
            {"headless": 1},
            {"startup": "rheem.start"},
            {"headless": True, "startup": "not a path"},
            {"headless": True, "urls": "a.urls"},
            {"headless": True, "tiles": (Tile(title="A", url_name="a", icon="a/i.svg", section="more"),)},
            {"headless": True, "app": "a.apps.AConfig"},
        ]
        for kwargs in bad:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                PluginSpec(**{"id": "a", "app": "a", **kwargs})

    def test_rejects_bad_connector(self):
        ok = {"kind": "connector", "appliance_types": ("water_heater/1",), "connector": "rheem.connector",
              "lifecycle": "always"}
        PluginSpec(id="a", app="a", **ok)  # the positive control: each case below breaks one thing
        bad = [
            {"kind": "driver"},
            {**ok, "appliance_types": ()},
            {**ok, "connector": None},
            {**ok, "connector": "rheem connector"},
            {**ok, "appliance_types": ("fridge/1",)},
            {**ok, "appliance_types": "water_heater/1"},
            {**ok, "appliance_types": ("water_heater/1", "water_heater/1")},
            {**ok, "lifecycle": "on_demand"},
            {**ok, "sources": ("cloud",)},
            {**ok, "sources": ()},
            {**ok, "sources": ("self", "self")},
            {**ok, "requires": ("not a contract",)},
            {**ok, "kind": "app"},
            {"appliance_types": ("water_heater/1",)},
            {"connector": "rheem.connector"},
            {"sources": ("self",)},
        ]
        for kwargs in bad:
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                with self.assertRaises(ValueError):
                    PluginSpec(id="a", app="a", **kwargs)

    def test_shares_and_reads(self):
        self.assertEqual(PluginSpec(id="a", app="a").manifest()["shares"], [])
        self.assertEqual(PluginSpec(id="a", app="a").manifest()["reads"], [])
        share = {"name": "events", "type": "text/calendar", "title": "Sun Peaks events"}
        spec = PluginSpec(id="sp", app="sp", shares=[share], reads=["text/calendar", "image/png",
                                                                      "text/calendar"])
        self.assertEqual(spec.shares, (share,))
        self.assertEqual(spec.manifest()["shares"], [share])
        self.assertEqual(spec.manifest()["reads"], ["image/png", "text/calendar"])
        hash(spec)

    def test_rejects_bad_shares(self):
        ok = {"name": "events", "type": "text/calendar", "title": "Events"}
        bad = [
            [{**ok, "name": "Events"}],
            [{**ok, "name": "-x"}],
            [{**ok, "name": "x" * 41}],
            [{**ok, "type": "calendar"}],
            [{**ok, "type": "Text/Calendar"}],
            [{**ok, "title": ""}],
            [{**ok, "title": "x" * 81}],
            [{**ok, "extra": 1}],
            [{"name": "events", "type": "text/calendar"}],
            [ok, {**ok, "title": "Again"}],
            ["events"],
            ok,
        ]
        for shares in bad:
            with self.subTest(shares=str(shares)), self.assertRaises(ValueError):
                PluginSpec(id="a", app="a", shares=shares)
        for reads in (["calendar"], ["text/calendar "], "text/calendar"):
            with self.subTest(reads=reads), self.assertRaises(ValueError):
                PluginSpec(id="a", app="a", reads=reads)
        PluginSpec(id="a", app="a", shares=[{**ok, "name": "x" * 40, "title": "x" * 80}])

    def test_contract_reads_add_permissions(self):
        read = {"contract": "calendar.upcoming/1", "why": "Finds flights in your calendar."}
        spec = PluginSpec(id="flights", app="flights", permissions=("alerts",),
                          reads=["text/calendar", read])
        self.assertEqual(spec.permissions, ("alerts", "reads:calendar.upcoming/1"))
        self.assertEqual(spec.contract_reads, ("calendar.upcoming/1",))
        manifest = spec.manifest()
        self.assertEqual(manifest["permissions"], ["alerts", "reads:calendar.upcoming/1"])
        self.assertEqual(manifest["reads"], ["text/calendar", read])
        hash(spec)
        # Declaring the permission too doesn't duplicate it.
        spec = PluginSpec(id="f", app="f", permissions=["reads:calendar.upcoming/1"], reads=[read])
        self.assertEqual(spec.permissions, ("reads:calendar.upcoming/1",))
        self.assertTrue(valid_permission("reads:flights.upcoming/12"))

    def test_rejects_bad_contract_reads(self):
        ok = {"contract": "calendar.upcoming/1", "why": "Because."}
        bad = [
            {**ok, "contract": "calendar/1"},
            {**ok, "contract": "calendar.upcoming"},
            {**ok, "contract": "Calendar.upcoming/1"},
            {**ok, "contract": "calendar.upcoming/v1"},
            {**ok, "contract": "1cal.upcoming/1"},
            {**ok, "contract": "calendar.up-coming/1"},
            {**ok, "why": ""},
            {**ok, "why": "   "},
            {**ok, "why": "x" * 121},
            {**ok, "why": None},
            {"contract": "calendar.upcoming/1"},
            {**ok, "extra": 1},
        ]
        for read in bad:
            with self.subTest(read=str(read)), self.assertRaises(ValueError):
                PluginSpec(id="a", app="a", reads=[read])
        with self.assertRaises(ValueError):
            PluginSpec(id="a", app="a", reads=[ok, {**ok, "why": "Again."}])
        PluginSpec(id="a", app="a", reads=[{**ok, "why": "x" * 120}])
        for perm in ("reads:calendar/1", "reads:", "reads:calendar.upcoming/1/2"):
            self.assertFalse(valid_permission(perm), perm)

    def test_contract_shares(self):
        share = {"name": "calendar-upcoming", "type": "application/json", "title": "Upcoming events",
                 "contract": "calendar.upcoming/1"}
        spec = PluginSpec(id="hub_calendar", app="c", shares=[share])
        self.assertEqual(spec.manifest()["shares"], [share])
        for bad in ({**share, "type": "text/calendar"}, {**share, "contract": "calendar"},
                    {**share, "contract": None}):
            with self.subTest(share=str(bad)), self.assertRaises(ValueError):
                PluginSpec(id="a", app="a", shares=[bad])

if __name__ == "__main__":
    unittest.main()

def _rooms():
    return [("u1", "Kitchen"), "u2"]


def _broken():
    raise OSError("no network")


class SettingTests(unittest.TestCase):
    def test_as_list_unset_is_empty(self):
        from bdh_sdk.plugins import as_list
        self.assertEqual(as_list(None), [])
        self.assertEqual(as_list("a, b,a"), ["a", "b"])

    def test_parse_by_type(self):
        self.assertIs(Setting("a", "A", type=BOOL).parse("on"), True)
        self.assertIs(Setting("a", "A", type=BOOL).parse(""), False)
        self.assertEqual(Setting("a", "A", type=INT, minimum=1, maximum=60).parse(" 15 "), 15)
        self.assertEqual(Setting("a", "A", type=TIME).parse("6:00"), "06:00")
        self.assertEqual(Setting("a", "A").parse("  hi "), "hi")
        pick = Setting("a", "A", type=CHOICE, choices=(("fall", "Fall"), "winter"))
        self.assertEqual(pick.options, (("fall", "Fall"), ("winter", "winter")))
        self.assertEqual(pick.parse("winter"), "winter")
        multi = Setting("a", "A", type=MULTI, choices=("x", "y", "z"))
        self.assertEqual(multi.parse(["y", "x", "y"]), ["y", "x"])
        self.assertEqual(multi.parse(" x, z "), ["x", "z"])
        self.assertEqual(multi.parse('["z"]'), ["z"])
        self.assertEqual(multi.parse(""), [])

    def test_choices_from_callable(self):
        dyn = Setting("a", "A", type=MULTI, choices_from="tests.test_plugins._rooms")
        self.assertEqual(dyn.options, (("u1", "Kitchen"), ("u2", "u2")))
        # Values the callable no longer offers (an offline device) are kept.
        self.assertEqual(dyn.parse(["u1", "gone"]), ["u1", "gone"])
        broken = Setting("a", "A", type=CHOICE, choices_from="tests.test_plugins._broken")
        self.assertEqual(broken.options, ())

    def test_parse_rejects_bad_input(self):
        cases = [
            (Setting("a", "A", type=BOOL), "maybe"),
            (Setting("a", "A", type=INT), "1.5"),
            (Setting("a", "A", type=INT, minimum=1), "0"),
            (Setting("a", "A", type=INT, maximum=60), "61"),
            (Setting("a", "A", type=TIME), "24:00"),
            (Setting("a", "A", type=TIME), "7:5"),
            (Setting("a", "A", type=CHOICE, choices=("x",)), "y"),
            (Setting("a", "A", type=MULTI, choices=("x",)), "x,y"),
            (Setting("a", "A", type=MULTI, choices=("x",)), '{"x": 1}'),
        ]
        for setting, raw in cases:
            with self.subTest(setting=setting.type, raw=raw), self.assertRaises(ValueError):
                setting.parse(raw)

    def test_declaration_is_checked(self):
        with self.assertRaises(ValueError):
            Setting("a", "A", type="colour")
        with self.assertRaises(ValueError):
            Setting("a", "A", type=CHOICE)
        with self.assertRaises(ValueError):
            Setting("a", "A", type=MULTI)

    def test_spec_settings_default_empty(self):
        self.assertEqual(PluginSpec(id="wifi", app="wifi").settings, ())

    def test_settings_pages(self):
        page = SettingsPage("Feeds", "calendar:feeds", subtitle="iCal links")
        spec = PluginSpec(id="calendar", app="calendar", settings_pages=(page,))
        self.assertEqual(spec.settings_pages[0].url_name, "calendar:feeds")
        self.assertEqual(PluginSpec(id="wifi", app="wifi").settings_pages, ())
        with self.assertRaises(ValueError):
            SettingsPage("", "calendar:feeds")
