import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from bdh_sdk import hooks
from bdh_sdk.plugins import CHOICE, Action, PluginSpec, Reading, Setting, Shortcut, Status, StatusRow, Stay
from bdh_sdk.provides import (
    BACKGROUNDS, LIVE, PHOTOS, SAVER, SEASON, STATS, Background, SaverImage, SaverSource, SeasonHint,
    Stat,
)

HERE = __name__
seen = []


def status():
    return Status("2 open", level="warn", refresh=1, rows=(
        StatusRow("front", "Front door", image="javascript:alert(1)",
                  actions=(Action("close", "fa-solid fa-x"), Action("bad id!", "x"))),
        StatusRow("no good", "skipped"),
        StatusRow("garage", "Garage", image="/cameras/snap.jpg", dimmed=True),
    ))


def status_for(mode):
    return f"mode {mode}"


def shortcuts():
    return [Shortcut("movie", "Movie", "fa-film", modes=frozenset({"owner", "guest"})),
            Shortcut("bad id", "x", "y")]


def stay():
    return Stay("Smith", owner=True)


def run_shortcut(shortcut_id):
    seen.append(shortcut_id)
    return "done"


def run_action(row_id, action_id, mode=None):
    seen.append((row_id, action_id, mode))


def stats():
    when = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    return [Stat("snow", "Snow", value=12), Stat("snow", "dup", value=1),
            Stat("lift", "First lift", time=when), Stat("other", "nope", value=1)]


def backgrounds():
    return [Background("a", "A", "/bg/a.jpg"), Background("a", "dup", "/x"),
            Background("b", "B", "")]


def saver():
    return [SaverImage("cams", "village", "/cam/v.jpg", label="Village " * 30, refresh_seconds=60),
            SaverImage("cams", "village", "/cam/dup.jpg", refresh_seconds=60),
            SaverImage("cams", "nolive", "/cam/n.jpg"),
            SaverImage("album", "p1", "/photos/1.jpg", caption="Ski day", refresh_seconds=5),
            SaverImage("other", "x", "/x.jpg", refresh_seconds=60)]


def many_photos():
    return [SaverImage("album", f"p{i}", f"/p/{i}.jpg") for i in range(250)]


def season():
    return SeasonHint("winter", "snow")


def broken():
    return 42


def spec(**kw):
    return PluginSpec(id="demo", app="demo", **kw)


class RunTests(unittest.TestCase):
    def setUp(self):
        seen.clear()

    def test_status(self):
        out = hooks.run(spec(status=f"{HERE}.status"), "status")
        self.assertEqual(out["level"], "warn")
        self.assertEqual(out["refresh"], hooks.MIN_REFRESH)
        self.assertEqual([r["id"] for r in out["rows"]], ["front", "garage"])
        front, garage = out["rows"]
        self.assertEqual(front["image"], "")
        self.assertEqual([a["id"] for a in front["actions"]], ["close"])
        self.assertEqual((garage["image"], garage["dimmed"]), ("/cameras/snap.jpg", True))

    def test_status_countdown(self):
        with mock.patch("time.time", return_value=0):
            out = hooks.status_value(Status("Egg {left}", ends_at=1000.0, rows=(
                StatusRow("egg", "Egg", detail="{left} · ends 6:30 PM", ends_at=3700.5),
                StatusRow("tea", "Tea", detail="Done", ends_at=50.0))))
        self.assertEqual((out["text"], out["text_tpl"], out["ends_at"]), ("Egg 16:40", "Egg {left}", 1000.0))
        egg, tea = out["rows"]
        self.assertEqual((egg["detail"], egg["detail_tpl"], egg["ends_at"]),
                         ("1:01:41 · ends 6:30 PM", "{left} · ends 6:30 PM", 3700.5))
        self.assertEqual(tea["detail"], "Done")
        self.assertNotIn("ends_at", tea)
        self.assertEqual(hooks.fmt_left(-5), "0:00")

    def test_status_readings(self):
        out = hooks.status_value(Status("−8°C up top", readings=(
            Reading("Up top", -8, "C"), Reading("Lodge", -2.5, "C"))))
        self.assertEqual(out["readings"], [
            {"label": "Up top", "value": -8, "unit": "C"},
            {"label": "Lodge", "value": -2.5, "unit": "C"}])
        self.assertNotIn("readings", hooks.status_value(Status("plain")))
        with self.assertRaises(TypeError):
            hooks.status_value(Status("bad", readings=("−8",)))

    def test_status_gets_mode_when_it_asks(self):
        out = hooks.run(spec(status=f"{HERE}.status_for"), "status", mode="guest")
        self.assertEqual(out, {"text": "mode guest", "level": "info"})

    def test_bad_return_type(self):
        with self.assertRaises(TypeError):
            hooks.run(spec(status=f"{HERE}.broken"), "status")

    def test_shortcuts_and_stay(self):
        out = hooks.run(spec(shortcuts=f"{HERE}.shortcuts"), "shortcuts")
        self.assertEqual(out, [{"id": "movie", "title": "Movie", "icon": "fa-film",
                                "order": 100, "modes": ["dashboard", "guest", "owner"]}])
        # Both stay keys: hubs before 0.57 read the legacy "owner".
        self.assertEqual(hooks.run(spec(stay=f"{HERE}.stay"), "stay"),
                         {"guest": "Smith", "arrival": None, "checkout": None, "admin": True, "owner": True})

    def test_stay_id_is_passed_on_and_checked(self):
        from bdh_sdk.hooks import stay_value

        self.assertEqual(stay_value(Stay("Smith", id="a1b2"))["id"], "a1b2")
        self.assertNotIn("id", stay_value(Stay("Smith")))
        for bad in (" ", "x" * 65, 5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                stay_value(Stay("Smith", id=bad))

    def test_run_shortcut_and_action(self):
        s = spec(run_shortcut=f"{HERE}.run_shortcut", run_action=f"{HERE}.run_action")
        self.assertEqual(hooks.run(s, "run_shortcut", shortcut_id="movie"), "done")
        self.assertIsNone(hooks.run(s, "run_action", row_id="r", action_id="a", mode="owner"))
        self.assertEqual(seen, ["movie", ("r", "a", "admin")])

    def test_legacy_hook_modes_reach_the_app_as_roles(self):
        s = spec(status=f"{HERE}.status_for")
        self.assertEqual(hooks.run(s, "status", mode="owner")["text"], "mode admin")
        self.assertEqual(hooks.run(s, "status", mode="dashboard")["text"], "mode guest")
        self.assertEqual(hooks.run(s, "status", mode="admin")["text"], "mode admin")

    def test_provide(self):
        s = spec(provides={STATS: f"{HERE}.stats", BACKGROUNDS: f"{HERE}.backgrounds",
                           SEASON: f"{HERE}.season"},
                 stat_keys=(("snow", "Snow"), ("lift", "First lift")))
        self.assertEqual(hooks.run(s, "provide", capability=STATS), {
            "snow": {"label": "Snow", "order": 100, "value": "12"},
            "lift": {"label": "First lift", "order": 100, "time": "2026-01-01T12:00:00Z"},
        })
        self.assertEqual([b["id"] for b in hooks.run(s, "provide", capability=BACKGROUNDS)], ["a"])
        self.assertEqual(hooks.run(s, "provide", capability=SEASON),
                         {"season": "winter", "reason": "snow"})
        self.assertEqual(hooks.season_value(SeasonHint("winter", "Opening day", date(2026, 11, 26))),
                         {"season": "winter", "reason": "Opening day", "opens_on": "2026-11-26"})

    def test_provide_saver(self):
        sources = (SaverSource("cams", "Mountain cams", kind=LIVE),
                   SaverSource("album", "Family album", kind=PHOTOS))
        s = spec(provides={SAVER: f"{HERE}.saver"}, saver_sources=sources)
        got = hooks.run(s, "provide", capability=SAVER)
        self.assertEqual(got, [
            {"source": "cams", "id": "village", "url": "/cam/v.jpg",
             "label": ("Village " * 30)[:120], "caption": "", "refresh_seconds": 60},
            {"source": "album", "id": "p1", "url": "/photos/1.jpg", "label": "",
             "caption": "Ski day"},
        ])
        s = spec(provides={SAVER: f"{HERE}.many_photos"}, saver_sources=sources)
        self.assertEqual(len(hooks.run(s, "provide", capability=SAVER)), 200)
        with self.assertRaises(TypeError):
            hooks.saver_value(sources, stats())

    def test_setting_options(self):
        s = spec(settings=(Setting("units", "Units", CHOICE, choices=(("m", "Metric"), "imperial")),))
        self.assertEqual(hooks.run(s, "setting_options", key="units"),
                         [["m", "Metric"], ["imperial", "imperial"]])

    def test_missing_hooks(self):
        s = spec()
        for hook, kw in [("status", {}), ("card", {}), ("run_action", {}),
                         ("provide", {"capability": STATS}), ("setting_options", {"key": "x"}),
                         ("nope", {})]:
            with self.subTest(hook), self.assertRaises(hooks.HookNotFound):
                hooks.run(s, hook, **kw)


if __name__ == "__main__":
    unittest.main()


class OccupancyTests(unittest.TestCase):
    def setUp(self):
        occ_calls.clear()

    def occ_spec(self, **kw):
        return spec(occupancy=f"{HERE}.occ", occupancy_status=f"{HERE}.occ_status",
                    occupancy_label="TV photos", lifecycle="always", **kw)

    def test_request_passes_state_id_and_aware_arrival(self):
        hooks.run(self.occ_spec(), "occupancy", state="preparing", request_id="op-1",
                  arrival="2026-12-20T23:00:00Z")
        state, rid, arrival = occ_calls[0]
        self.assertEqual((state, rid), ("preparing", "op-1"))
        self.assertEqual(arrival, datetime(2026, 12, 20, 23, tzinfo=timezone.utc))

    def test_bad_requests_never_reach_the_app(self):
        from bdh_sdk.occupancy import BadRequest

        for kw in ({"state": "asleep", "request_id": "x"}, {"state": "away", "request_id": ""},
                   {"state": "away", "request_id": "x" * 65}, {"state": "away", "request_id": None},
                   {"state": "away", "request_id": "x", "arrival": "2026-12-20T23:00:00"},
                   {"state": "away", "request_id": "x", "arrival": "soon"}):
            with self.subTest(kw=kw), self.assertRaises(BadRequest):
                hooks.run(self.occ_spec(), "occupancy", **kw)
        self.assertEqual(occ_calls, [])

    def test_status_default_and_shape(self):
        self.assertEqual(hooks.run(self.occ_spec(), "occupancy_status"),
                         {"state": "home", "phase": "done", "request_id": None, "detail": "",
                          "updated": None})
        occ_calls.append(("away", "op-2", None))
        out = hooks.run(self.occ_spec(), "occupancy_status")
        self.assertEqual((out["state"], out["phase"], out["request_id"]), ("away", "partial", "op-2"))
        self.assertEqual(len(out["detail"]), 300)
        self.assertEqual(out["updated"], "2026-12-01T08:00:00Z")

    def test_missing_hooks(self):
        for hook in ("occupancy", "occupancy_status"):
            with self.subTest(hook=hook), self.assertRaises(hooks.HookNotFound):
                hooks.run(spec(), hook, state="away", request_id="x")

    def test_status_validation(self):
        from bdh_sdk.occupancy import OccupancyStatus

        for kw in ({"state": "gone"}, {"phase": "nearly"}, {"updated": datetime(2026, 1, 1)}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                OccupancyStatus(**kw)
        with self.assertRaises(TypeError):
            hooks.run(spec(occupancy=f"{HERE}.occ", occupancy_status=f"{HERE}.broken",
                           occupancy_label="x", lifecycle="always"), "occupancy_status")

    def test_spec_rules(self):
        ok = dict(occupancy="a.b", occupancy_status="a.c", occupancy_label="TV photos")
        self.assertEqual(spec(lifecycle="always", **ok).manifest()["occupancy_label"], "TV photos")
        self.assertEqual(spec().manifest()["occupancy_label"], "")
        bad = [dict(occupancy="a.b", occupancy_label="x", lifecycle="always"),
               dict(ok),  # on_demand
               dict(ok, occupancy_label="", lifecycle="always"),
               dict(ok, occupancy_label="x" * 41, lifecycle="always"),
               dict(occupancy_label="TV photos")]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                spec(**kw)


occ_calls = []


def occ(state, request_id, arrival=None):
    occ_calls.append((state, request_id, arrival))


def occ_status():
    from bdh_sdk.occupancy import OccupancyStatus

    if not occ_calls:
        return None
    state, rid, _ = occ_calls[-1]
    return OccupancyStatus(state, "partial", rid, "x" * 500,
                           datetime(2026, 12, 1, 0, tzinfo=timezone(timedelta(hours=-8))))
