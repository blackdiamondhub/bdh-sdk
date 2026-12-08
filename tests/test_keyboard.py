"""The wall-screen keyboard (bdh/keyboard.js) in Chromium, through Playwright.

blackdiamondhub/BlackDiamondHub#561: in the BDH Display kiosk Android's own
keyboard came up over ours. An app (Roborock's sign-in) re-rendered its form
and called focus() on a new field in the same task; the MutationObserver that
sets inputmode="none" only ran after that focus, by which time Blink had
already asked Android for its keyboard. These check that every way into a
field leaves it inputmode="none" by the time focus() returns, that the kiosk
marker turns the keyboard on at any width, and which fields get the number pad.

The hub ships the same file (hub/static/hub/keyboard.js); this checks the
copy apps load. Skips without Playwright/Chromium unless
BDH_HOLD_REQUIRE_BROWSER or BDH_REQUIRE_BROWSER is set (CI's browser job).
"""

import os
import unittest
from pathlib import Path

REQUIRE_BROWSER = bool(os.environ.get("BDH_HOLD_REQUIRE_BROWSER") or os.environ.get("BDH_REQUIRE_BROWSER"))

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional
    if REQUIRE_BROWSER:
        raise
    sync_playwright = None

STATIC = Path(__file__).resolve().parents[1] / "bdh_sdk" / "runtime" / "static" / "bdh"
JS = (STATIC / "keyboard.js").read_text(encoding="utf-8")
CSS = (STATIC / "keyboard.css").read_text(encoding="utf-8")

PAGE = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<p id="blank" style="height:200px">Nothing to type here.</p>
<form id="form" onsubmit="return false"><div id="slot">
<input id="first" type="text" name="first" autofocus>
</div><button type="submit">Sign in</button></form></body></html>"""

# What Roborock's settings.js does: swap the form's HTML, then focus the new
# field in the same task, before any MutationObserver callback can run.
RERENDER = """([html, id]) => {
    document.getElementById('slot').innerHTML = html;
    const el = document.getElementById(id);
    el.focus();
    return [document.activeElement === el, el.getAttribute('inputmode')];
}"""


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


@unittest.skipUnless(_browser_available(), "Playwright/Chromium not installed")
class KeyboardBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls.browser = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()

    def load(self, kiosk=True, width=1000):
        # A desktop browser (mouse, hover) at a width the touch heuristic alone
        # wouldn't turn the keyboard on for.
        ctx = self.browser.new_context(viewport={"width": width, "height": 800})
        self.addCleanup(ctx.close)
        self.page = ctx.new_page()
        self.page.set_content(PAGE)
        if kiosk:
            # The APK's addJavascriptInterface(..., "BDHDisplay"), present in every frame.
            self.page.evaluate("window.BDHDisplay = {}")
        self.page.add_style_tag(content=CSS)
        self.page.add_script_tag(content=JS)

    def js(self, expr, arg=None):
        return self.page.evaluate(expr, arg)

    def is_open(self):
        return self.js("!!document.querySelector('.hub-kb.open')")

    def tap_blank(self):
        self.page.click("#blank")

    def test_kiosk_marker_turns_it_on_at_any_width(self):
        self.load(kiosk=True, width=1000)
        self.assertTrue(self.js("!!window.hubKeyboard"))
        self.assertEqual(self.js("document.getElementById('first').getAttribute('inputmode')"), "none")

    def test_off_in_a_desktop_browser(self):
        self.load(kiosk=False, width=1920)
        self.assertFalse(self.js("!!window.hubKeyboard"))
        self.page.click("#first")
        self.assertIsNone(self.js("document.getElementById('first').getAttribute('inputmode')"))

    def test_every_field_is_suppressed_by_the_time_script_focus_returns(self):
        self.load()
        self.tap_blank()
        fields = {
            "text": '<input id="f" type="text">',
            "no type": '<input id="f">',
            "email": '<input id="f" type="email">',
            "password": '<input id="f" type="password">',
            "search": '<input id="f" type="search">',
            "url": '<input id="f" type="url">',
            "number": '<input id="f" type="number">',
            "tel": '<input id="f" type="tel">',
            "numeric code": '<input id="f" type="text" inputmode="numeric" autocomplete="one-time-code">',
            "decimal": '<input id="f" type="text" inputmode="decimal">',
            "textarea": '<textarea id="f"></textarea>',
            "paragraph": '<textarea id="f" data-bdh-text></textarea>',
        }
        for name, html in fields.items():
            with self.subTest(field=name):
                self.assertEqual(self.js(RERENDER, [html, "f"]), [True, "none"])
                self.assertTrue(self.is_open())

    def test_original_inputmode_is_kept_for_the_number_pad(self):
        self.load()
        self.tap_blank()
        self.js(RERENDER, ['<input id="f" type="text" inputmode="numeric" pattern="[0-9]{4,8}">', "f"])
        self.assertEqual(self.js("document.getElementById('f').getAttribute('data-kb-im')"), "numeric")
        self.assertTrue(self.js("document.querySelector('.hub-kb-keys').classList.contains('num')"))

    def test_fields_it_leaves_alone(self):
        self.load()
        self.tap_blank()
        for name, html in {
            "checkbox": '<input id="f" type="checkbox">',
            "date": '<input id="f" type="date">',
            "read-only": '<input id="f" type="text" readonly>',
            "opted out": '<div data-no-kb><input id="f" type="text"></div>',
        }.items():
            with self.subTest(field=name):
                self.assertEqual(self.js(RERENDER, [html, "f"])[1], None)
                self.assertFalse(self.is_open())

    def test_no_keyboard_for_a_focus_before_the_first_tap(self):
        # autofocus on load (a sign-in page) leaves the field ready but doesn't
        # cover half the screen before anyone has touched it.
        self.load()
        self.assertEqual(self.js(RERENDER, ['<input id="f" type="text">', "f"]), [True, "none"])
        self.assertFalse(self.is_open())
        self.tap_blank()
        self.assertFalse(self.is_open())
        self.js(RERENDER, ['<input id="g" type="text">', "g"])
        self.assertTrue(self.is_open())
        self.assertEqual(self.js("document.querySelector('.hub-kb-field').id"), "g")

    def test_tapping_a_field_opens_it(self):
        self.load()
        self.page.click("#first")
        self.assertTrue(self.is_open())
        self.page.click(".hub-kb-key[data-c='a']")
        self.assertEqual(self.js("document.getElementById('first').value"), "a")

    def test_submit_stays_above_the_keyboard(self):
        # PR BlackDiamondHub#563: on the 1920x1080 wall screen our keyboard opened
        # over the sign-in page's Sign in button.
        for height in (1080, 800, 720):
            with self.subTest(height=height):
                self.load(width=1920)
                self.page.set_viewport_size({"width": 1920, "height": height})
                self.js("""() => {
                    document.body.style.margin = '0';
                    document.getElementById('blank').style.height = (innerHeight - 160) + 'px';
                    document.getElementById('slot').insertAdjacentHTML('beforeend',
                        '<input id="pw" type="password" name="pw" style="display:block;height:48px">');
                    document.querySelector('button[type=submit]').style.cssText = 'display:block;height:50px';
                    document.getElementById('form').onsubmit = () => { window.sent = true; return false; };
                }""")
                self.page.click("#first")
                self.page.wait_for_function("""() => {
                    const kb = document.querySelector('.hub-kb.open');
                    return kb && Math.abs(kb.getBoundingClientRect().top - (innerHeight - kb.offsetHeight)) < 1;
                }""")
                self.page.wait_for_timeout(700)  # the smooth scroll
                got = self.js("""() => {
                    const b = document.querySelector('button[type=submit]').getBoundingClientRect();
                    const top = document.querySelector('.hub-kb').getBoundingClientRect().top;
                    const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
                    const f = document.getElementById('first').getBoundingClientRect();
                    return [b.bottom <= top, !!hit && hit.closest('button[type=submit]') !== null, f.top >= 0];
                }""")
                self.assertEqual(got, [True, True, True])
                self.page.click("button[type=submit]")
                self.assertTrue(self.js("window.sent === true"))

    def test_number_pad_only_for_digits_only_fields(self):
        self.load()
        self.tap_blank()
        cases = {
            # Roborock's emailed code.
            '<input id="f" type="text" inputmode="numeric" autocomplete="one-time-code">': True,
            # Stays' door PIN.
            '<input id="f" type="text" inputmode="numeric" pattern="[0-9]{4,8}">': True,
            '<input id="f" type="text" inputmode="numeric" pattern="\\d{6}">': True,
            '<input id="f" type="text" inputmode="numeric" pattern="\\d+">': True,
            '<input id="f" type="number">': True,
            '<input id="f" type="tel">': True,
            '<input id="f" type="text" data-kb-type="number">': True,
            # A season date (MM-DD) and a drive time (h:mm) need - and :.
            '<input id="f" type="text" inputmode="numeric" placeholder="MM-DD">': False,
            '<input id="f" type="text" inputmode="numeric" pattern="[0-9]{1,2}:[0-9]{2}">': False,
            '<input id="f" type="text" autocomplete="one-time-code">': False,
            '<input id="f" type="text">': False,
        }
        for html, num in cases.items():
            with self.subTest(field=html):
                self.js(RERENDER, [html, "f"])
                self.assertTrue(self.is_open())
                self.assertEqual(self.js("document.querySelector('.hub-kb-keys').classList.contains('num')"), num)


if __name__ == "__main__":
    unittest.main()
