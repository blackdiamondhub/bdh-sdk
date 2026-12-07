"""``text`` settings: normalize_text, Setting(type=TEXT), the manifest wire
format across SDK/hub versions, and parity of bdh/textsetting.js with the
Python rules (bdh_sdk/text_vectors.json).

The browser tests run the real script in Chromium through Playwright. They
skip when Playwright or its Chromium isn't installed, unless
BDH_HOLD_REQUIRE_BROWSER or BDH_REQUIRE_BROWSER is set (CI's browser job),
where a missing browser fails. Everything else always runs.
"""

import json
import os
import re
import sys
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from bdh_sdk import plugins
from bdh_sdk.plugins import (BOOL, CHOICE, INT, MULTI, PLACEHOLDER_MAX, STR, TEXT, TEXT_MAX_LENGTH, PluginSpec,
                             Setting)
from bdh_sdk.runtime.endpoints import describe
from bdh_sdk.settings import clean_text, normalize_text

ROOT = Path(__file__).resolve().parents[1]
VECTORS_PATH = ROOT / "bdh_sdk" / "text_vectors.json"
VECTORS = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))["vectors"]
JS = (ROOT / "bdh_sdk" / "runtime" / "static" / "bdh" / "textsetting.js").read_text(encoding="utf-8")
FIXTURES = Path(__file__).resolve().parent / "fixtures"
REQUIRE_BROWSER = bool(os.environ.get("BDH_HOLD_REQUIRE_BROWSER") or os.environ.get("BDH_REQUIRE_BROWSER"))

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional
    if REQUIRE_BROWSER:
        raise
    sync_playwright = None


def build(v):
    if v is None:
        return None
    return v if isinstance(v, str) else "".join(piece * n for piece, n in v)


ABOUT = Setting("site_description", "About this place", TEXT, "", help="Background.",
                max_length=300, placeholder="e.g. A ski-in, ski-out vacation home.", site_facts_note=True)


def spec(*settings):
    return PluginSpec(id="demo", app="demo", settings=settings)


# --- The hub's remote decoder, as the hub has it (broker/remote.py _settings) --------------------

def decode_0_64(row):
    """The hub before text settings (broker/remote.py _settings): unknown keys ignored, an unknown type raises."""
    return Setting(key=row["key"], label=row["label"], type=row.get("type") or "str",
                   default=row.get("default"), help=row.get("help") or "",
                   choices=tuple(tuple(c) if isinstance(c, list) else c for c in row.get("choices") or ()),
                   choices_from="remote:demo" if row.get("dynamic_choices") else "",
                   minimum=row.get("minimum"), maximum=row.get("maximum"), unit=row.get("unit") or "")


def decode_new(row):
    """The hub with text settings: the new keys go to Setting as they came, so bad ones raise."""
    return Setting(key=row["key"], label=row["label"], type=row.get("type") or "str",
                   default=row.get("default"), help=row.get("help") or "",
                   choices=tuple(tuple(c) if isinstance(c, list) else c for c in row.get("choices") or ()),
                   choices_from="remote:demo" if row.get("dynamic_choices") else "",
                   minimum=row.get("minimum"), maximum=row.get("maximum"), unit=row.get("unit") or "",
                   max_length=row.get("max_length"), placeholder=row.get("placeholder", ""),
                   site_facts_note=row.get("site_facts_note", False))


def decode_all(manifest, decoder):
    """Like the hub: a row that fails to decode is logged and dropped, the rest are kept."""
    out = []
    for row in manifest["settings"]:
        try:
            out.append(decoder(row))
        except (KeyError, TypeError, ValueError):
            pass
    return out


OLD_TYPES = frozenset(plugins.SETTING_TYPES - {TEXT})

# The spec tests/fixtures/settings_wire_0.65.0b2.json was captured from
# (bdh-sdk 0.65.0b2's describe(); regenerate with that version, not this one).
B2_SETTINGS = (Setting("on", "On", BOOL, True, help="Turn it on"),
               Setting("n", "N", INT, 5, minimum=1, maximum=9, unit="s"),
               Setting("name", "Name", STR, "x"),
               Setting("c", "C", CHOICE, "a", choices=(("a", "A"), "b")),
               Setting("t", "At", plugins.TIME, "03:00"),
               Setting("key", "Key", plugins.SECRET),
               Setting("m", "Pick", MULTI, ["a"], choices=(("a", "A"), ("b", "B"))),
               Setting("md", "Pick live", MULTI, [], choices_from="demo.options.rooms"))


class NormalizeTextTests(unittest.TestCase):
    def test_vectors(self):
        for v in VECTORS:
            with self.subTest(v["name"]):
                raw, want = build(v["input"]), build(v["normalized"])
                self.assertEqual(clean_text(raw), want)
                self.assertEqual(None if want is None else len(want), v["length"])
                got = normalize_text(raw, v["max_length"])
                self.assertEqual(got, want if v["valid"] else None)

    def test_malformed_unicode_is_invalid_and_astral_is_kept(self):
        # A lone surrogate can't be stored (PostgreSQL JSONB refuses it) or sent as UTF-8.
        for raw in ("\ud800", "a\udfffb", "x" * 10 + "\ud83d", "\ude00\ud83d", "\U0001F600\udc00"):
            with self.subTest(raw=ascii(raw)):
                self.assertIsNone(clean_text(raw))
                self.assertIsNone(normalize_text(raw, 300))
                with self.assertRaises(ValueError) as cm:
                    ABOUT.parse(raw)
                self.assertEqual(str(cm.exception), "Must be text.")
        self.assertEqual(normalize_text("\U0001F600 \U0001F468\u200d\U0001F469", 300),
                         "\U0001F600 \U0001F468\u200d\U0001F469")

    def test_runtime_value_with_a_lone_surrogate_is_refused(self):
        # What an app reads back (a saved value or an env fallback) goes
        # through normalize_text again. A non-UTF-8 byte in the environment
        # arrives as a lone surrogate (surrogateescape); it is never used.
        from bdh_sdk.settings import app_setting
        with mock.patch.dict(os.environ, {"BDH_DEMO_ABOUT": "Lodge \udcff"}):
            raw = app_setting("demo", "about")
        self.assertEqual(raw, "Lodge \udcff")
        self.assertIsNone(normalize_text(raw, 300))
        with mock.patch.dict(os.environ, {"BDH_DEMO_ABOUT": "  Lodge\n"}):
            self.assertEqual(normalize_text(app_setting("demo", "about"), 300), "Lodge")

    def test_not_a_string_is_invalid(self):
        for value in (None, 1, 1.5, True, b"bytes", ["a"], {"a": 1}):
            with self.subTest(value=value):
                self.assertIsNone(normalize_text(value, 300))
                self.assertIsNone(clean_text(value))

    def test_idempotent(self):
        for v in VECTORS:
            once = clean_text(build(v["input"]))
            self.assertEqual(clean_text(once), once, v["name"])

    def test_every_code_point_follows_the_rules(self):
        # The whole of Unicode, one character at a time between letters.
        breaks = set("\r\n\t\v\f\x85\u2028\u2029")
        bidi = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c")
        for cp in range(sys.maxunicode + 1):
            ch = chr(cp)
            got = clean_text(f"a{ch}b")
            if 0xD800 <= cp <= 0xDFFF:
                want = None
            elif ch in breaks or (ch.isspace() and unicodedata.category(ch) != "Cc"):
                want = "a b"
            elif ch in bidi or unicodedata.category(ch) == "Cc":
                want = "ab"
            else:
                want = f"a{ch}b"
            if got != want:
                self.fail(f"U+{cp:04X}: {got!r} != {want!r}")

    def test_js_tables_match_python(self):
        # The JS can't use Unicode property escapes (ES5 WebView), so it lists
        # the characters; they must be exactly Python's.
        def table(name):
            m = re.search(rf"var {name} = ((?:'[^']*'\s*\+?\s*)+);", JS)
            self.assertIsNotNone(m, name)
            return set(json.loads('"' + "".join(re.findall(r"'([^']*)'", m.group(1))) + '"'))

        breaks = set("\r\n\t\v\f\x85\u2028\u2029")
        self.assertEqual(table("BREAKS"), breaks)
        self.assertEqual(table("BIDI"), set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
                                            "\u200e\u200f\u061c"))
        spaces = {chr(c) for c in range(sys.maxunicode + 1)
                  if chr(c).isspace() and unicodedata.category(chr(c)) != "Cc" and chr(c) not in breaks}
        self.assertEqual(table("SPACES"), spaces)

    def test_js_is_es5_shaped(self):
        for banned in ("=>", "let ", "const ", "`", "\\p{", "/u"):
            self.assertNotIn(banned, JS)


class TextSettingTests(unittest.TestCase):
    def test_parse_stores_the_normalised_text(self):
        self.assertEqual(ABOUT.parse("  Ski-in,\r\nski-out\u202e home. \u0007"), "Ski-in, ski-out home.")
        self.assertEqual(ABOUT.parse(""), "")
        self.assertEqual(ABOUT.parse("x" * 300), "x" * 300)
        self.assertEqual(ABOUT.parse("x" * 300 + "\n\n  "), "x" * 300)

    def test_parse_vectors(self):
        for v in VECTORS:
            s = Setting("k", "K", TEXT, max_length=v["max_length"])
            with self.subTest(v["name"]):
                if v["valid"]:
                    self.assertEqual(s.parse(build(v["input"])), build(v["normalized"]))
                else:
                    with self.assertRaises(ValueError) as cm:
                        s.parse(build(v["input"]))
                    self.assertEqual(str(cm.exception),
                                     "Must be text." if v["normalized"] is None else
                                     f"Too long: {v['length']} characters, {v['max_length']} at most.")

    def test_parse_refuses_over_the_limit(self):
        with self.assertRaises(ValueError) as cm:
            ABOUT.parse("x" * 301)
        self.assertEqual(str(cm.exception), "Too long: 301 characters, 300 at most.")
        with self.assertRaises(ValueError) as cm:
            ABOUT.parse("y" * 328)
        self.assertEqual(str(cm.exception), "Too long: 328 characters, 300 at most.")

    def test_parse_refuses_non_text(self):
        for raw in (None, 5, ["a"], b"a"):
            with self.subTest(raw=raw), self.assertRaises(ValueError) as cm:
                ABOUT.parse(raw)
            self.assertEqual(str(cm.exception), "Must be text.")

    def test_bounds_are_required_and_typed(self):
        for bad in (None, 0, -1, TEXT_MAX_LENGTH + 1, "300", 300.0, True, False):
            with self.subTest(max_length=bad), self.assertRaises(ValueError):
                Setting("k", "K", TEXT, max_length=bad)
        for ok in (1, 300, TEXT_MAX_LENGTH):
            self.assertEqual(Setting("k", "K", TEXT, max_length=ok).max_length, ok)

    def test_placeholder_is_one_clean_line(self):
        for bad in (None, 5, "x" * (PLACEHOLDER_MAX + 1), "two\nlines", " padded", "a  b", "\u202eflip",
                    "e.g. \ud800", "e.g. \udc00 lodge"):
            with self.subTest(placeholder=bad), self.assertRaises(ValueError):
                Setting("k", "K", TEXT, max_length=300, placeholder=bad)
        Setting("k", "K", TEXT, max_length=300, placeholder="x" * PLACEHOLDER_MAX)

    def test_default_must_be_valid_normalised_text(self):
        for bad in (5, "x" * 11, " x", "a\nb", ["a"], "a\ud800", "\udfff"):
            with self.subTest(default=bad), self.assertRaises(ValueError):
                Setting("k", "K", TEXT, default=bad, max_length=10)
        Setting("k", "K", TEXT, default="x" * 10, max_length=10)
        Setting("k", "K", TEXT, default=None, max_length=10)

    def test_text_keys_only_on_text_rows(self):
        with self.assertRaises(ValueError):
            Setting("k", "K", STR, max_length=300)
        with self.assertRaises(ValueError):
            Setting("k", "K", STR, placeholder="e.g. x")

    def test_site_facts_note_is_a_bool(self):
        for bad in (1, "yes", None):
            with self.subTest(flag=bad), self.assertRaises(ValueError):
                Setting("k", "K", TEXT, max_length=300, site_facts_note=bad)
        self.assertFalse(Setting("k", "K", TEXT, max_length=300).site_facts_note)
        # Generic: any row may ask for the note.
        self.assertTrue(Setting("k", "K", STR, site_facts_note=True).site_facts_note)

    def test_other_types_parse_as_before(self):
        self.assertEqual(Setting("a", "A").parse("  hi\n "), "hi")
        self.assertEqual(Setting("a", "A", INT, minimum=1).parse("3"), 3)


class ManifestTests(unittest.TestCase):
    def test_text_row_on_the_wire(self):
        row = describe(spec(ABOUT))["settings"][0]
        self.assertEqual(row, {
            "key": "site_description", "label": "About this place", "type": "text", "default": "",
            "help": "Background.", "minimum": None, "maximum": None, "unit": "",
            "choices": [], "dynamic_choices": False,
            "max_length": 300, "placeholder": "e.g. A ski-in, ski-out vacation home.",
            "site_facts_note": True,
        })

    def test_round_trip(self):
        settings = (ABOUT, Setting("plain", "Plain text", TEXT, max_length=40),
                    Setting("on", "On", BOOL, True), Setting("n", "N", INT, 5, minimum=1, maximum=9, unit="s"),
                    Setting("c", "C", CHOICE, "a", choices=(("a", "A"), ("b", "b"))))
        wire = json.loads(json.dumps(describe(spec(*settings))))
        self.assertEqual(tuple(decode_all(wire, decode_new)), settings)

    def test_rows_without_text_are_unchanged_on_the_wire(self):
        # Captured from bdh-sdk 0.65.0b2's describe() for the same spec.
        fixture = json.loads((FIXTURES / "settings_wire_0.65.0b2.json").read_text(encoding="utf-8"))
        settings = B2_SETTINGS
        self.assertEqual(describe(spec(*settings))["settings"], fixture)

    def test_opted_in_non_text_row(self):
        # The note flag on a str row: only the flag is added on the wire; an
        # old hub ignores it and keeps the row, a new hub reads it back.
        row = Setting("addr", "Address", STR, "", site_facts_note=True)
        wire = json.loads(json.dumps(describe(spec(row))))
        self.assertTrue(wire["settings"][0]["site_facts_note"])
        self.assertNotIn("max_length", wire["settings"][0])
        self.assertNotIn("placeholder", wire["settings"][0])
        with mock.patch.object(plugins, "SETTING_TYPES", OLD_TYPES):
            old = decode_all(wire, decode_0_64)
        self.assertEqual([(s.key, s.type, s.site_facts_note) for s in old], [("addr", STR, False)])
        self.assertEqual(decode_all(wire, decode_new), [row])

    def test_multi_rows_round_trip(self):
        settings = tuple(s for s in B2_SETTINGS if s.type == MULTI)
        self.assertEqual(len(settings), 2)
        wire = json.loads(json.dumps(describe(spec(*settings))))
        self.assertEqual(wire["settings"][1]["choices"], None)
        self.assertTrue(wire["settings"][1]["dynamic_choices"])
        self.assertEqual([s.key for s in decode_all(wire, decode_new)], ["m", "md"])

    def test_old_hub_drops_the_text_row_and_keeps_the_rest(self):
        # The accepted degraded state: a hub without text support never shows
        # or writes the field, and never treats it as an unbounded str.
        wire = json.loads(json.dumps(describe(spec(Setting("on", "On", BOOL, True), ABOUT,
                                                   Setting("n", "N", INT, 5)))))
        with mock.patch.object(plugins, "SETTING_TYPES", OLD_TYPES):
            got = decode_all(wire, decode_0_64)
        self.assertEqual([s.key for s in got], ["on", "n"])
        self.assertFalse(any(s.type == STR for s in got))

    def test_new_hub_reads_old_manifests(self):
        fixture = json.loads((FIXTURES / "settings_wire_0.65.0b2.json").read_text(encoding="utf-8"))
        got = decode_all({"settings": fixture}, decode_new)
        self.assertEqual([s.key for s in got], [r["key"] for r in fixture])
        self.assertTrue(all(s.max_length is None and s.placeholder == "" and not s.site_facts_note for s in got))

    def test_malformed_text_rows_are_dropped_never_unbounded(self):
        good = describe(spec(ABOUT))["settings"][0]
        bad_rows = [
            {k: v for k, v in good.items() if k != "max_length"},
            {**good, "max_length": None},
            {**good, "max_length": "300"},
            {**good, "max_length": 300.0},
            {**good, "max_length": True},
            {**good, "max_length": 0},
            {**good, "max_length": TEXT_MAX_LENGTH + 1},
            {**good, "placeholder": None},
            {**good, "placeholder": 7},
            {**good, "placeholder": "x" * (PLACEHOLDER_MAX + 1)},
            {**good, "site_facts_note": "true"},
            {**good, "default": "x" * 301},
            {**good, "default": 3},
            {**{k: v for k, v in good.items() if k not in ("type", "max_length", "placeholder")}, "type": "str",
             "max_length": 300},
        ]
        for row in bad_rows:
            with self.subTest(row={k: row.get(k) for k in ("type", "max_length", "placeholder", "default")}):
                self.assertEqual(decode_all({"settings": [row]}, decode_new), [])
        self.assertEqual(decode_all({"settings": [good]}, decode_new), [ABOUT])


def _browser_available():
    if sync_playwright is None:
        return False
    if REQUIRE_BROWSER:
        return True
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:  # browser not installed
        return False


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<style>body{margin:0;font:16px Arial,sans-serif} textarea{box-sizing:border-box;width:400px;min-height:104px;
font:16px/24px Arial,sans-serif;padding:12px;border:1px solid #888;overflow:hidden;resize:none} %(css)s</style>
</head><body><form id="form" onsubmit="window.submits++;return false"><div id="wrap"%(wrap)s>
<textarea id="about" name="about" data-bdh-text data-max-length="300" rows="3">%(value)s</textarea>
<div id="count" data-bdh-text-count="about" aria-hidden="true"></div>
<div id="live" data-bdh-text-live="about" aria-live="polite"></div>
<div id="breaks" data-bdh-text-breaks="about" hidden>Line breaks became spaces.</div>
</div></form><script>window.submits = 0;</script></body></html>"""

# The hub's on-screen keyboard (hub/static/hub/keyboard.js) at Enter on a
# textarea: ask first with a cancelable keydown, and only when nobody
# cancels it replace the selection with "\\n" and fire input.
KEYBOARD_ENTER = """() => { const el = document.getElementById('about');
    const ok = el.dispatchEvent(new KeyboardEvent('keydown',
        {key: 'Enter', code: 'Enter', bubbles: true, cancelable: true}));
    if (ok) { const s = el.selectionStart, e = el.selectionEnd;
        el.value = el.value.slice(0, s) + '\\n' + el.value.slice(e); el.setSelectionRange(s + 1, s + 1);
        el.dispatchEvent(new Event('input', {bubbles: true})); }
    return ok; }"""


@unittest.skipUnless(_browser_available(), "Playwright/Chromium not installed")
class TextSettingBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls.browser = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()

    def load(self, value="", css="", hidden=False, before=""):
        self.ctx = self.browser.new_context(viewport={"width": 600, "height": 800})
        self.addCleanup(self.ctx.close)
        self.page = self.ctx.new_page()
        self.page.set_content(PAGE % {"value": value, "css": css,
                                      "wrap": ' style="display:none"' if hidden else ""})
        if before:
            self.page.add_script_tag(content=before)
        self.page.add_script_tag(content=JS)

    def js(self, expr, arg=None):
        return self.page.evaluate(expr, arg)

    def count(self):
        return self.js("[document.getElementById('count').textContent,"
                       " document.getElementById('count').getAttribute('data-band')]")

    def live(self):
        return self.js("document.getElementById('live').textContent")

    def test_vectors_match_python(self):
        self.load()
        # Parsed in the page, so lone surrogates survive the trip.
        got = self.js("""raw => {
            const build = v => v === null ? null : typeof v === 'string' ? v : v.map(p => p[0].repeat(p[1])).join('');
            return JSON.parse(raw).vectors.map(v => {
                const c = window.bdh.textSetting.clean(build(v.input));
                return [v.name, c === build(v.normalized), c === null ? null : window.bdh.textSetting.length(c),
                        v.length];
            });
        }""", VECTORS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(got), len(VECTORS))
        for name, same, length, want in got:
            with self.subTest(name):
                self.assertTrue(same)
                self.assertEqual(length, want)

    def test_counter_bands_and_quiet_live_region(self):
        self.load()
        self.assertEqual(self.count(), ["0 / 300", "ok"])
        self.assertEqual(self.live(), "")  # nothing said on load
        box = self.page.locator("#about")
        box.fill("x" * 200)
        self.assertEqual(self.count(), ["200 / 300", "ok"])
        self.assertEqual(self.live(), "")
        box.fill("x" * 270)
        self.assertEqual(self.count(), ["270 / 300", "near"])
        self.assertEqual(self.live(), "30 characters left.")
        box.fill("x" * 285)  # same band: the region isn't rewritten
        self.assertEqual(self.live(), "30 characters left.")
        box.fill("x" * 328)
        self.assertEqual(self.count(), ["328 / 300 \u00b7 28 too many", "over"])
        self.assertEqual(self.live(), "28 characters too many.")
        box.fill("x" * 301)
        self.assertEqual(self.live(), "28 characters too many.")
        box.fill("x" * 10)
        self.assertEqual(self.count(), ["10 / 300", "ok"])
        self.assertEqual(self.live(), "Under 300 characters.")

    def test_counter_counts_what_will_be_stored(self):
        self.load()
        self.page.locator("#about").fill("  a   b\u202e  \U0001F600 ")
        self.assertEqual(self.count(), ["5 / 300", "ok"])

    def test_saved_value_counted_on_load(self):
        self.load("x" * 290)
        self.assertEqual(self.count(), ["290 / 300", "near"])
        self.assertEqual(self.live(), "")

    def test_enter_adds_nothing_and_never_submits(self):
        self.load()
        box = self.page.locator("#about")
        box.click()
        self.page.keyboard.type("ab")
        self.page.keyboard.press("Enter")
        self.page.keyboard.type("c")
        self.assertEqual(box.input_value(), "abc")
        self.assertEqual(self.js("window.submits"), 0)
        self.assertTrue(self.js("document.getElementById('breaks').hidden"))

    def test_on_screen_keyboard_enter_keeps_the_selection(self):
        # Selecting "cd" in "abcdef" and tapping the keyboard's return key
        # leaves the text and the selection as they were.
        self.load("abcdef")
        self.js("() => { const el = document.getElementById('about'); el.focus(); el.setSelectionRange(2, 4); }")
        self.assertFalse(self.js(KEYBOARD_ENTER))
        self.assertEqual(self.page.locator("#about").input_value(), "abcdef")
        self.assertEqual(self.js("(() => { const el = document.getElementById('about');"
                                 " return [el.selectionStart, el.selectionEnd]; })()"), [2, 4])
        self.assertTrue(self.js("document.getElementById('breaks').hidden"))

    def test_hardware_enter_keeps_the_selection(self):
        self.load("abcdef")
        self.js("() => { const el = document.getElementById('about'); el.focus(); el.setSelectionRange(2, 4); }")
        self.page.keyboard.press("Enter")
        self.assertEqual(self.page.locator("#about").input_value(), "abcdef")

    def test_line_break_input_types_are_cancelled_and_paste_is_not(self):
        self.load("ab")
        got = self.js("""() => { const el = document.getElementById('about');
            const fire = (t, c) => el.dispatchEvent(new InputEvent('beforeinput',
                {inputType: t, isComposing: !!c, bubbles: true, cancelable: true}));
            return [fire('insertLineBreak'), fire('insertParagraph'), fire('insertFromPaste'),
                    fire('insertText'), fire('insertParagraph', true)]; }""")
        self.assertEqual(got, [False, False, True, True, True])

    def test_newline_only_paste_becomes_a_space_with_the_note(self):
        # A pasted lone "\\n" looks like Enter by its text alone; it is kept, as a space.
        self.load("ab")
        box = self.page.locator("#about")
        self.js("() => { const el = document.getElementById('about'); el.focus(); el.setSelectionRange(1, 1); }")
        self.page.keyboard.insert_text("\n")
        self.assertEqual(box.input_value(), "a b")
        self.assertFalse(self.js("document.getElementById('breaks').hidden"))
        self.assertEqual(self.count(), ["3 / 300", "ok"])

    def test_ime_enter_is_let_through(self):
        self.load()
        got = self.js("""() => { const el = document.getElementById('about');
            const fire = (init, legacy) => { const e = new KeyboardEvent('keydown',
                Object.assign({key: 'Enter', bubbles: true, cancelable: true}, init));
                if (legacy) Object.defineProperty(e, 'keyCode', {get: () => legacy});
                return el.dispatchEvent(e); };
            return [fire({isComposing: true}), fire({}, 229), fire({}), fire({shiftKey: true})]; }""")
        self.assertEqual(got, [True, True, False, False])

    def test_lone_surrogate_becomes_a_replacement_character(self):
        # Checked in the page: Playwright would turn a lone surrogate into U+FFFD on the way out.
        self.load()
        got = self.js("""() => { const el = document.getElementById('about');
            el.value = 'a\\ud800b'; el.dispatchEvent(new Event('input', {bubbles: true}));
            return [el.value.length, el.value.charCodeAt(1)]; }""")
        self.assertEqual(got, [3, 0xFFFD])
        self.assertEqual(self.count(), ["3 / 300", "ok"])

    def test_pasted_breaks_become_spaces_with_a_note(self):
        self.load()
        box = self.page.locator("#about")
        box.click()
        self.page.keyboard.insert_text("one\ntwo\r\nthree\u2028four")
        self.assertEqual(box.input_value(), "one two  three four")
        self.assertFalse(self.js("document.getElementById('breaks').hidden"))
        self.assertEqual(self.count(), ["18 / 300", "ok"])
        box.fill("")  # the note stays until the page reloads
        self.assertFalse(self.js("document.getElementById('breaks').hidden"))

    def test_grows_to_fit_without_a_scrollbar(self):
        self.load()
        h0 = self.js("document.getElementById('about').offsetHeight")
        self.page.locator("#about").fill("word " * 60)
        h1 = self.js("document.getElementById('about').offsetHeight")
        self.assertGreater(h1, h0)
        self.assertTrue(self.js("(() => { const el = document.getElementById('about');"
                                " return el.scrollHeight <= el.clientHeight; })()"))
        self.page.locator("#about").fill("short")
        self.assertEqual(self.js("document.getElementById('about').offsetHeight"), h0)

    HEIGHT = "document.getElementById('about').offsetHeight"
    TEN_LINES = "word " * 90  # about ten lines at 400 px; three rows are about 100 px

    def test_field_hidden_at_load_is_sized_when_shown(self):
        self.load(self.TEN_LINES, css="textarea{min-height:0}", hidden=True)
        self.js("document.getElementById('wrap').style.display = ''")
        self.page.wait_for_function(f"{self.HEIGHT} > 200", timeout=3000)

    def test_field_hidden_at_load_is_sized_on_focus(self):
        # Without IntersectionObserver (old WebView) the first touch sizes it.
        self.load(self.TEN_LINES, css="textarea{min-height:0}", hidden=True,
                  before="delete window.IntersectionObserver;")
        self.js("document.getElementById('wrap').style.display = ''")
        self.assertGreater(self.js(self.HEIGHT), 60)  # its rows, never collapsed
        self.assertLess(self.js(self.HEIGHT), 150)
        self.js("document.getElementById('about').focus()")
        self.assertGreater(self.js(self.HEIGHT), 200)
        self.assertTrue(self.js("(() => { const el = document.getElementById('about');"
                                " return el.scrollHeight <= el.clientHeight; })()"))

    def test_content_box_fits_like_border_box(self):
        self.load(self.TEN_LINES, css="textarea{min-height:0}")
        border_box = self.js(self.HEIGHT)
        self.assertGreater(border_box, 200)
        self.load(self.TEN_LINES, css="textarea{min-height:0;box-sizing:content-box;width:374px}")
        self.assertEqual(self.js(self.HEIGHT), border_box)

    def test_init_twice_binds_once(self):
        self.load()
        self.js("window.bdh.textSetting.init(document)")
        self.page.locator("#about").fill("x" * 280)
        self.assertEqual(self.live(), "20 characters left.")


if __name__ == "__main__":
    unittest.main()
