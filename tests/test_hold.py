"""Behaviour of the shared hold button (bdh/hold.js + hold.css).

The browser tests drive a real Chromium through Playwright with its fake clock,
so timing is exact. They skip when Playwright (or its Chromium) isn't
installed; CI's ``hold-js`` job installs both. The static checks always run.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "bdh_sdk" / "runtime" / "static" / "bdh"
HOLD_JS = (STATIC / "hold.js").read_text(encoding="utf-8")
HOLD_CSS = (STATIC / "hold.css").read_text(encoding="utf-8")
BASE_HTML = (ROOT / "bdh_sdk" / "runtime" / "templates" / "base.html").read_text(encoding="utf-8")

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional
    sync_playwright = None

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{margin:0;font-family:Arial,sans-serif} .wrap{padding:40px;width:600px}</style></head>
<body><div class="wrap" id="wrap">
  <form id="form" onsubmit="window.submits++;return false">
    <button id="bar" type="button" class="bdh-hold" data-bdh-hold aria-label="Press and hold to feed 2 portions">
      <span class="lbl">Feed 2 portions</span><span class="sub">1/4 cup</span></button>
  </form>
  <div style="height:20px"></div>
  <button id="compact" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="compact"
          data-hold-ms="1500" data-hold-tone="danger"><span class="lbl">Remove NVR</span></button>
  <div style="height:20px"></div>
  <div class="bdh-hold-round" id="roundwrap">
    <button id="round" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="round"
            data-hold-pending="Unlocking" aria-label="Press and hold to unlock the front door">
      <svg id="glyph" viewBox="0 0 24 24"><rect x="5" y="11" width="14" height="10" rx="2"/></svg></button>
    <span class="lbl">Front door</span>
  </div>
  <div style="height:20px"></div>
  <button id="off" type="button" class="bdh-hold" data-bdh-hold disabled><span class="lbl">Next feed 1:42</span></button>
  <button id="other" type="button" style="width:200px;height:48px">Other</button>
</div>
<script>
  window.log = []; window.submits = 0; window.clicks = 0; window.toasts = [];
  window.bdh = {toast: function (m, l) { window.toasts.push([m, l]); return true; }};
  document.getElementById('wrap').addEventListener('click', function () { window.clicks++; });
  ['bdh:holdstart', 'bdh:hold', 'bdh:holdcancel'].forEach(function (t) {
    document.addEventListener(t, function (e) {
      var d = e.detail || {};
      window.log.push([e.type.slice(4), e.target.id, d.reason || d.source || null]);
    });
  });
</script></body></html>"""


def _browser_available():
    if sync_playwright is None:
        return False
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:  # browser not installed
        return False


@unittest.skipUnless(_browser_available(), "playwright + chromium not installed")
class HoldButtonBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls.browser = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1000, "height": 900})
        self.page.clock.install()
        self.page.set_content(PAGE)
        self.page.add_style_tag(content=HOLD_CSS)
        self.page.add_script_tag(content=HOLD_JS)

    def tearDown(self):
        self.page.close()

    # helpers
    def js(self, expr, arg=None):
        return self.page.evaluate(expr, arg)

    def log(self):
        return self.js("window.log")

    def holds(self):
        return [e for e in self.log() if e[0] == "hold"]

    def state(self, el="bar"):
        return self.js("id => document.getElementById(id).getAttribute('data-hold')", el)

    def box(self, el):
        return self.page.locator(f"#{el}").bounding_box()

    def press(self, el="bar"):
        b = self.box(el)
        self.page.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        self.page.mouse.down()

    def tick(self, ms):
        self.page.clock.run_for(ms)

    def complete(self, el="bar", ms=3000):
        self.press(el)
        self.tick(ms)
        self.page.mouse.up()

    def text(self, sel):
        return self.js("s => document.querySelector(s).textContent.trim()", sel)

    # behaviour
    def test_full_hold_fires_once(self):
        self.press()
        self.tick(2999)
        self.assertEqual(self.holds(), [])
        self.assertEqual(self.state(), "holding")
        self.tick(1)
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])
        self.assertEqual(self.state(), "pending")
        self.page.mouse.up()
        self.tick(10000)
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])
        self.assertNotIn("holdcancel", [e[0] for e in self.log()])
        self.assertEqual(self.text("#bar .lbl"), "Sending")
        self.assertEqual(self.js("document.getElementById('bar').getAttribute('aria-busy')"), "true")

    def test_early_release_cancels(self):
        self.press()
        self.tick(1500)
        self.page.mouse.up()
        self.assertEqual(self.state(), "idle")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "release"])
        self.tick(5000)
        self.assertEqual(self.holds(), [])

    def test_quick_tap_nudges_without_text(self):
        before = self.text("#bar")
        self.press()
        self.tick(120)
        self.page.mouse.up()
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "tap"])
        self.assertTrue(self.js("document.getElementById('bar').classList.contains('bdh-hold-nudge')"))
        self.assertEqual(self.text("#bar"), before)
        self.tick(5000)
        self.assertEqual(self.holds(), [])
        self.assertFalse(self.js("document.getElementById('bar').classList.contains('bdh-hold-nudge')"))

    def test_slide_off_cancels(self):
        self.press()
        self.tick(800)
        b = self.box("bar")
        self.page.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] + 30)
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "slide"])
        self.tick(5000)
        self.page.mouse.up()
        self.assertEqual(self.holds(), [])

    def test_wobble_inside_slop_still_counts(self):
        self.press()
        b = self.box("bar")
        self.page.mouse.move(b["x"] + b["width"] + 10, b["y"] + b["height"] / 2)
        self.tick(3000)
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])

    def test_touch_hold_and_slide(self):
        touch = """([id, type, dx, dy]) => {
            const el = document.getElementById(id), b = el.getBoundingClientRect();
            el.dispatchEvent(new PointerEvent(type, {bubbles: true, cancelable: true, pointerId: 7,
              pointerType: 'touch', isPrimary: true, button: type === 'pointermove' ? -1 : 0,
              clientX: b.left + b.width / 2 + dx, clientY: b.top + b.height / 2 + dy}));
        }"""
        self.js(touch, ["bar", "pointerdown", 0, 0])
        self.tick(1000)
        # Touch keeps the pointer captured, so moves arrive at the button even off it.
        self.js(touch, ["bar", "pointermove", 0, 200])
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "slide"])
        self.js(touch, ["bar", "pointerdown", 0, 0])
        self.tick(3000)
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])

    def test_keyboard_space_hold(self):
        self.page.focus("#bar")
        self.page.keyboard.down("Space")
        self.tick(1000)
        self.page.keyboard.down("Space")  # auto-repeat must not restart the hold
        self.tick(2000)
        self.assertEqual(self.holds(), [["hold", "bar", "key"]])
        self.page.keyboard.up("Space")
        self.assertEqual(self.js("window.clicks"), 0)

    def test_keyboard_enter_hold_does_not_submit(self):
        self.page.focus("#bar")
        self.page.keyboard.down("Enter")
        self.tick(3000)
        self.page.keyboard.up("Enter")
        self.assertEqual(self.holds(), [["hold", "bar", "key"]])
        self.assertEqual(self.js("window.submits"), 0)

    def test_keyboard_early_release_and_blur(self):
        self.page.focus("#bar")
        self.page.keyboard.down("Space")
        self.tick(500)
        self.page.keyboard.up("Space")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "tap"])
        self.page.keyboard.down("Space")
        self.tick(1000)
        self.page.focus("#other")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "blur"])
        self.tick(5000)
        self.assertEqual(self.holds(), [])

    def test_hidden_tab_cancels(self):
        self.press()
        self.tick(1000)
        self.js("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "hidden"])
        self.tick(5000)
        self.assertEqual(self.holds(), [])

    def test_window_blur_cancels(self):
        self.press()
        self.tick(1000)
        self.js("window.dispatchEvent(new Event('blur'))")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "blur"])

    def test_no_second_fire_while_pending(self):
        self.complete()
        self.complete()
        self.page.focus("#bar")
        self.page.keyboard.down("Space")
        self.tick(3000)
        self.page.keyboard.up("Space")
        self.assertEqual(len(self.holds()), 1)
        self.assertEqual(self.state(), "pending")

    def test_results_and_reset(self):
        self.complete()
        self.js("bdh.hold.state(document.getElementById('bar'), 'ok', {label: 'Sent', toast: 'Fed 2 portions'})")
        self.assertEqual(self.state(), "ok")
        self.assertEqual(self.text("#bar .lbl"), "Sent")
        self.assertTrue(self.js("!!document.querySelector('#bar .lbl svg.bdh-hold-ico-ok')"))
        self.assertEqual(self.js("window.toasts"), [["Fed 2 portions", "success"]])
        self.tick(100)
        self.assertEqual(self.text(".bdh-hold-live"), "Sent")
        self.tick(5000)  # ok goes back to idle by itself
        self.assertEqual(self.state(), "idle")
        self.assertEqual(self.text("#bar .lbl"), "Feed 2 portions")
        self.assertEqual(self.text("#bar .sub"), "1/4 cup")
        self.assertFalse(self.js("!!document.querySelector('#bar .bdh-hold-ico')"))

        self.complete()
        self.js("""bdh.hold.state(document.getElementById('bar'), 'err',
                    {label: 'Not sent', sub: 'Feeder offline'})""")
        self.tick(60000)  # err stays until the next press
        self.assertEqual(self.state(), "err")
        self.assertEqual(self.text("#bar .sub"), "Feeder offline")
        self.press()
        self.assertEqual(self.state(), "holding")
        self.assertEqual(self.text("#bar .lbl"), "Feed 2 portions")
        self.tick(3000)
        self.assertEqual(len(self.holds()), 3)

    def test_disabled_and_vetoed_holds_never_start(self):
        self.press("off")
        self.tick(4000)
        self.page.mouse.up()
        self.js("""document.getElementById('bar').addEventListener('bdh:holdstart',
                    e => e.preventDefault(), {once: true})""")
        self.press("bar")
        self.tick(4000)
        self.page.mouse.up()
        self.assertEqual(self.holds(), [])
        self.assertEqual(self.state("bar"), "idle")

    def test_callback_promise(self):
        self.js("""() => {
            bdh.hold('#bar', () => new Promise(r => setTimeout(() =>
                r({state: 'maybe', label: 'No reply', sub: 'Check the bowl'}), 1000)));
            bdh.hold('#compact', () => Promise.reject(new Error('boom')));
        }""")
        self.complete()
        self.assertEqual(self.state(), "pending")
        self.tick(1000)
        self.assertEqual(self.state(), "maybe")
        self.assertEqual(self.text("#bar .sub"), "Check the bowl")
        self.complete("compact", 1500)
        self.tick(10)
        self.assertEqual(self.state("compact"), "err")
        self.assertEqual(self.text("#compact .lbl"), "Failed")

    def test_compact_duration(self):
        self.press("compact")
        self.tick(1499)
        self.assertEqual(self.holds(), [])
        self.tick(1)
        self.assertEqual(self.holds(), [["hold", "compact", "pointer"]])

    def test_round_variant(self):
        self.assertTrue(self.js("!!document.querySelector('#round .bdh-hold-ring .bdh-hold-prg')"))
        self.complete("round")
        self.assertEqual(self.state("round"), "pending")
        self.assertEqual(self.js("document.getElementById('roundwrap').getAttribute('data-hold')"), "pending")
        self.assertEqual(self.text("#roundwrap > .lbl"), "Unlocking")
        self.js("bdh.hold.state(document.getElementById('round'), 'ok', {label: 'Unlocked'})")
        self.assertTrue(self.js("!!document.querySelector('#round > svg.bdh-hold-ico-ok')"))
        self.assertEqual(self.text("#roundwrap > .lbl"), "Unlocked")
        self.tick(5000)
        self.assertEqual(self.text("#roundwrap > .lbl"), "Front door")
        self.assertFalse(self.js("!!document.querySelector('#round .bdh-hold-ico')"))
        self.assertTrue(self.js("!!document.getElementById('glyph')"))

    def test_cancel_api_and_click_suppressed(self):
        self.press()
        self.tick(500)
        self.js("bdh.hold.cancel()")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "api"])
        self.page.mouse.up()
        self.assertEqual(self.js("window.clicks"), 0)

    def test_buttons_added_later(self):
        self.js("""() => {
            document.getElementById('wrap').insertAdjacentHTML('beforeend',
              '<button id="late" type="button" class="bdh-hold" data-bdh-hold><span class="lbl">Order</span></button>');
        }""")
        self.tick(10)
        self.assertTrue(self.js("!!document.querySelector('#late .bdh-hold-fill')"))
        self.complete("late")
        self.assertEqual(self.holds(), [["hold", "late", "pointer"]])


class HoldStaticTests(unittest.TestCase):
    def test_runtime_loads_hold_after_embed(self):
        self.assertIn("bdh/hold.css", BASE_HTML)
        embed = BASE_HTML.index("bdh/embed.js")
        self.assertGreater(BASE_HTML.index("bdh/hold.js"), embed)

    def test_kiosk_webview_safe(self):
        """The Connect display runs an Android 9 WebView: no newer syntax."""
        code = re.sub(r"/\*.*?\*/|//[^\n]*", "", HOLD_JS, flags=re.S)
        for token in ("?.", "??", "catch {", "toggleAttribute", "replaceAll", "structuredClone"):
            self.assertNotIn(token, code, token)
        css = re.sub(r"/\*.*?\*/", "", HOLD_CSS, flags=re.S)
        for pattern in (r"\binset\s*:", r"(?<![-\w])gap\s*:", r":has\(", r":is\(", r":where\(",
                        r"\bclamp\(", r"aspect-ratio", r"\bmin\(", r"\bmax\("):
            self.assertIsNone(re.search(pattern, css), pattern)

    def test_result_colours_and_touch_rules(self):
        for colour in ("#15803d", "#b45309", "#b91c1c"):
            self.assertIn(colour, HOLD_CSS)
        for rule in ("touch-action: none", "-webkit-touch-callout: none", "user-select: none",
                     "prefers-reduced-motion"):
            self.assertIn(rule, HOLD_CSS)


if __name__ == "__main__":
    unittest.main()
