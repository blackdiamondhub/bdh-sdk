"""Behaviour of the shared hold button (bdh/hold.js + hold.css).

The browser tests drive a real Chromium through Playwright with its fake clock,
so timing is exact; touch tests use Chromium's own touch input (CDP). They skip
when Playwright (or its Chromium) isn't installed, unless BDH_HOLD_REQUIRE_BROWSER
is set (CI's ``hold-js`` job), where a missing browser fails. The static checks
always run.
"""

import os
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "bdh_sdk" / "runtime" / "static" / "bdh"
HOLD_JS = (STATIC / "hold.js").read_text(encoding="utf-8")
HOLD_CSS = (STATIC / "hold.css").read_text(encoding="utf-8")
BASE_HTML = (ROOT / "bdh_sdk" / "runtime" / "templates" / "base.html").read_text(encoding="utf-8")
REQUIRE_BROWSER = bool(os.environ.get("BDH_HOLD_REQUIRE_BROWSER"))

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional
    if REQUIRE_BROWSER:
        raise
    sync_playwright = None

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{margin:0;font-family:Arial,sans-serif} .wrap{padding:40px;width:600px}</style></head>
<body><div class="wrap" id="wrap">
  <form id="form" onsubmit="window.submits++;return false">
    <button id="bar" type="button" class="bdh-hold" data-bdh-hold>
      <span class="lbl">Feed 2 portions</span><span class="sub">0.2 cup</span></button>
  </form>
  <div style="height:20px"></div>
  <button id="compact" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="compact"
          data-hold-ms="1500" data-hold-tone="danger"><span class="lbl">Remove NVR</span></button>
  <button id="compact2" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="compact"
          data-hold-tone="danger"><span class="lbl">Remove camera</span></button>
  <div style="height:20px"></div>
  <div class="bdh-hold-round" id="roundwrap">
    <button id="round" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="round"
            data-hold-pending="Unlocking" aria-label="Unlock the front door">
      <svg id="glyph" viewBox="0 0 24 24"><rect x="5" y="11" width="14" height="10" rx="2"/></svg></button>
    <span class="lbl">Front door</span>
  </div>
  <div style="height:20px"></div>
  <button id="off" type="button" class="bdh-hold" data-bdh-hold disabled><span class="lbl">Next feed 1:42</span></button>
  <fieldset id="fs" style="border:0;margin:0;padding:0">
    <button id="infs" type="button" class="bdh-hold" data-bdh-hold><span class="lbl">Order</span></button>
  </fieldset>
  <form id="f2" onsubmit="window.submits++;window.submitter=(event.submitter||{}).value;return false">
    <button id="sub" class="bdh-hold" data-bdh-hold data-hold-submit name="action" value="feed">
      <span class="lbl">Feed now</span></button>
  </form>
  <div id="divhold" data-bdh-hold style="height:48px">Not a button</div>
  <button id="other" type="button" style="width:200px;height:48px">Other</button>
</div>
<script>
  window.log = []; window.submits = 0; window.clicks = 0; window.toasts = []; window.calls = 0;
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
    if REQUIRE_BROWSER:
        return True  # let a launch failure fail the tests
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:  # browser not installed
        return False


class _Browser(unittest.TestCase):
    has_touch = False

    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls.browser = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()

    def setUp(self):
        self.ctx = self.browser.new_context(viewport={"width": 1000, "height": 1100}, has_touch=self.has_touch)
        self.page = self.ctx.new_page()
        self.page.clock.install()
        self.page.set_content(PAGE)
        self.page.add_style_tag(content=HOLD_CSS)
        self.page.add_script_tag(content=HOLD_JS)

    def tearDown(self):
        self.ctx.close()

    # helpers
    def js(self, expr, arg=None):
        return self.page.evaluate(expr, arg)

    def log(self):
        return self.js("window.log")

    def holds(self):
        return [e for e in self.log() if e[0] == "hold"]

    def cancels(self):
        return [e for e in self.log() if e[0] == "holdcancel"]

    def state(self, el="bar"):
        return self.js("id => document.getElementById(id).getAttribute('data-hold')", el)

    def box(self, el):
        return self.page.locator(f"#{el}").bounding_box()

    def centre(self, el):
        b = self.box(el)
        return b["x"] + b["width"] / 2, b["y"] + b["height"] / 2

    def press(self, el="bar"):
        x, y = self.centre(el)
        self.page.mouse.move(x, y)
        self.page.mouse.down()

    def tick(self, ms):
        self.page.clock.run_for(ms)

    def complete(self, el="bar", ms=3000):
        self.press(el)
        self.tick(ms)
        self.page.mouse.up()

    def text(self, sel):
        return self.js("s => document.querySelector(s).textContent.trim()", sel)

    def spoken(self):
        return self.text(".bdh-hold-live [role=status]")

    def synthetic(self, el, type, pid=7, dx=0, dy=0, primary=True, kind="touch", related=None):
        self.js("""([id, type, pid, dx, dy, primary, kind]) => {
            const el = document.getElementById(id), b = el.getBoundingClientRect();
            el.dispatchEvent(new PointerEvent(type, {bubbles: true, cancelable: true, pointerId: pid,
              pointerType: kind, isPrimary: primary, button: type === 'pointermove' ? -1 : 0,
              buttons: type === 'pointerup' || type === 'pointercancel' ? 0 : 1,
              relatedTarget: null,
              clientX: b.left + b.width / 2 + dx, clientY: b.top + b.height / 2 + dy}));
        }""", [el, type, pid, dx, dy, primary, kind])


@unittest.skipUnless(_browser_available(), "playwright + chromium not installed")
class HoldButtonBrowserTests(_Browser):
    # basic behaviour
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
        self.assertEqual(self.cancels(), [])
        self.assertEqual(self.text("#bar .lbl"), "Sending")
        self.assertEqual(self.js("document.getElementById('bar').getAttribute('aria-busy')"), "true")
        self.assertIsNone(self.js("document.getElementById('bar').getAttribute('aria-disabled')"))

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

    def test_synthetic_touch_geometry(self):
        # A synthetic pointer can't take capture: moves are still checked against the box.
        self.synthetic("bar", "pointerdown")
        self.tick(1000)
        self.synthetic("bar", "pointermove", dy=200)
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "slide"])
        self.synthetic("bar", "pointerdown")
        self.tick(3000)
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])

    def test_pointer_leaving_without_capture_cancels(self):
        self.synthetic("bar", "pointerdown", kind="mouse")
        self.tick(500)
        self.synthetic("bar", "pointerout", kind="mouse")  # left the button/frame, relatedTarget null
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "slide"])
        self.tick(5000)
        self.assertEqual(self.holds(), [])

    def test_pointercancel_is_not_a_tap(self):
        self.synthetic("bar", "pointerdown")
        self.tick(100)
        self.synthetic("bar", "pointercancel")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "cancel"])
        self.assertFalse(self.js("document.getElementById('bar').classList.contains('bdh-hold-nudge')"))
        self.tick(5000)
        self.assertEqual(self.holds(), [])

    # Losing pointer capture (Chrome can drop a mouse's capture on the next move with the
    # button still down) is not the pointer ending. Each way a held pointer goes on after
    # losing it: staying on, sliding off, letting go; and a capture lost with nothing pressed.
    def lose_capture(self):
        x, y = self.centre("bar")
        # Capture set in pointerdown takes effect with the next event; release it once it has.
        self.js("() => { window.got = 0; document.addEventListener('gotpointercapture', () => window.got++, true); }")
        self.page.mouse.move(x + 2, y + 1)
        self.assertEqual(self.js("window.got"), 1, "the hold never took capture")
        self.js("""() => {
            window.lost = 0;
            document.addEventListener('lostpointercapture', () => window.lost++, true);
            document.getElementById('bar').releasePointerCapture(1);
        }""")
        self.page.mouse.move(x + 4, y + 2)  # Chrome hands over the loss with the next event
        self.assertEqual(self.js("window.lost"), 1)
        self.assertFalse(self.js("document.getElementById('bar').hasPointerCapture(1)"))

    def test_losing_capture_with_the_button_held_keeps_holding(self):
        self.press()
        self.tick(500)
        self.lose_capture()
        self.assertEqual(self.state(), "holding")
        self.assertEqual(self.cancels(), [])
        self.tick(2500)
        self.page.mouse.up()
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])

    def test_losing_capture_then_sliding_off_is_a_slide(self):
        self.press()
        self.tick(500)
        self.lose_capture()
        b = self.box("bar")
        self.page.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] + 60)
        self.assertEqual(self.cancels(), [["holdcancel", "bar", "slide"]])
        self.tick(5000)
        self.page.mouse.up()
        self.assertEqual(self.holds(), [])

    # After losing capture a still pointer sends nothing more, so the hold checks where it was
    # last seen: the button scrolled, pushed or covered away from under it never acts.
    def held_loose_then(self, change):
        self.press()
        self.tick(500)
        self.lose_capture()
        # Chrome sends a fake hover move after some scrolls and layout changes, but not always
        # (content growing above sends none) and other engines don't. Swallow every pointer
        # event from here on, so only hold.js's own check can catch the change.
        self.js("""() => { for (const t of ['pointermove', 'pointerover', 'pointerout',
            'pointerenter', 'pointerleave', 'mousemove', 'mouseover', 'mouseout'])
            window.addEventListener(t, (e) => e.stopImmediatePropagation(), true); }""")
        self.js(change)
        self.tick(3000)  # no further pointer event
        self.assertEqual(self.holds(), [])
        self.page.mouse.up()
        self.tick(5000)
        self.assertEqual(self.holds(), [])
        return [c[2] for c in self.cancels()]

    def test_losing_capture_then_the_page_scrolls_is_a_slide(self):
        reasons = self.held_loose_then("""() => {
            const pad = document.createElement('div'); pad.style.height = '4000px';
            document.body.appendChild(pad);
            window.scrollBy(0, 400);
            if (window.scrollY < 400) throw new Error('the page did not scroll');
        }""")
        self.assertEqual(reasons, ["slide"])

    def test_losing_capture_then_content_grows_above_is_a_slide(self):
        reasons = self.held_loose_then("""() => {
            const b = document.getElementById('bar'), top = b.getBoundingClientRect().top;
            const pad = document.createElement('div'); pad.style.height = '300px';
            b.parentNode.insertBefore(pad, b);
            if (b.getBoundingClientRect().top < top + 250) throw new Error('the button did not move');
        }""")
        self.assertEqual(reasons, ["slide"])

    def test_losing_capture_then_an_overlay_covers_it_is_invalid(self):
        reasons = self.held_loose_then("""() => {
            const o = document.createElement('div');
            o.style.cssText = 'position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.4)';
            document.body.appendChild(o);
        }""")
        self.assertEqual(reasons, ["invalid"])

    def test_losing_capture_then_an_untouched_page_still_acts(self):
        # The control for the three above: the same hold, nothing changed, acts.
        self.press()
        self.tick(500)
        self.lose_capture()
        self.js("() => { document.body.appendChild(document.createElement('p')); window.dispatchEvent(new Event('resize')); }")
        self.tick(2600)
        self.page.mouse.up()
        self.assertEqual(self.cancels(), [])
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])

    def test_losing_capture_then_letting_go_is_a_release(self):
        self.press()
        self.tick(800)
        self.lose_capture()
        self.page.mouse.up()
        self.assertEqual(self.cancels(), [["holdcancel", "bar", "release"]])
        self.tick(5000)
        self.assertEqual(self.holds(), [])

    def test_losing_capture_with_nothing_pressed_cancels(self):
        self.synthetic("bar", "pointerdown", kind="mouse")
        self.tick(500)
        self.js("""() => document.getElementById('bar').dispatchEvent(new PointerEvent('lostpointercapture',
            {bubbles: true, pointerId: 7, pointerType: 'mouse', isPrimary: true, buttons: 0}))""")
        self.assertEqual(self.cancels(), [["holdcancel", "bar", "cancel"]])
        self.tick(5000)
        self.assertEqual(self.holds(), [])

    def test_other_pointers_cannot_touch_a_hold(self):
        self.synthetic("bar", "pointerdown", pid=7)
        self.tick(1000)
        self.synthetic("bar", "pointerdown", pid=8, primary=False)  # second finger
        self.synthetic("bar", "pointerup", pid=8, primary=False)
        self.synthetic("bar", "pointercancel", pid=9)
        self.synthetic("bar", "pointermove", pid=8, dy=300, primary=False)
        self.assertEqual(self.state(), "holding")
        self.tick(2500)
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])
        # A non-primary contact alone never starts one.
        self.synthetic("infs", "pointerdown", pid=10, primary=False)
        self.tick(5000)
        self.assertEqual(self.state("infs"), "idle")

    def test_mouse_chord_releasing_the_primary_button_cancels(self):
        x, y = self.centre("bar")
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.tick(1000)
        self.page.mouse.down(button="right")
        self.page.mouse.up()  # left up, right still down: no pointerup yet
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "release"])
        self.tick(5000)
        self.page.mouse.up(button="right")
        self.assertEqual(self.holds(), [])
        # Right pressed and released during a left hold doesn't disturb it.
        self.page.mouse.down()
        self.tick(500)
        self.page.mouse.down(button="right")
        self.page.mouse.up(button="right")
        self.assertEqual(self.state(), "holding")
        self.tick(2500)
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])
        self.page.mouse.up()

    def test_primary_lift_cancels_while_a_second_finger_stays(self):
        self.synthetic("bar", "pointerdown", pid=7)
        self.tick(1000)
        self.synthetic("bar", "pointerdown", pid=8, primary=False)
        self.synthetic("bar", "pointerup", pid=7)  # first finger lifts
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "release"])
        self.synthetic("bar", "pointermove", pid=8, primary=False)
        self.tick(5000)
        self.synthetic("bar", "pointerup", pid=8, primary=False)
        self.assertEqual(self.holds(), [])
        self.assertEqual(self.state(), "idle")

    # keyboard
    def test_keyboard_space_hold(self):
        self.page.focus("#bar")
        self.page.keyboard.down("Space")
        self.tick(1000)
        self.page.keyboard.down("Space")  # auto-repeat must not restart the hold
        self.tick(2000)
        self.assertEqual(self.holds(), [["hold", "bar", "key"]])
        self.page.keyboard.up("Space")
        self.assertEqual(self.js("window.clicks"), 0)

    def test_other_hold_key_release_does_not_cancel(self):
        self.page.focus("#bar")
        self.page.keyboard.down("Space")
        self.tick(1000)
        self.js("""() => document.getElementById('bar').dispatchEvent(
            new KeyboardEvent('keyup', {key: 'Enter', bubbles: true, cancelable: true}))""")
        self.assertEqual(self.state(), "holding")
        self.tick(2000)
        self.assertEqual(self.holds(), [["hold", "bar", "key"]])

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

    # page and button changes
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

    def test_removed_or_replaced_mid_hold_never_acts(self):
        self.js("bdh.hold('#bar', () => { window.calls++; return 'ok'; })")
        self.press()
        self.tick(1000)
        self.js("""() => {
            const old = document.getElementById('bar');
            const copy = old.cloneNode(false); copy.innerHTML = '<span class="lbl">Feed 3 portions</span>';
            old.replaceWith(copy);
            window.removed = old;
        }""")
        self.tick(5000)
        self.page.mouse.up()
        self.assertEqual(self.js("window.calls"), 0)
        self.assertEqual(self.holds(), [])
        self.assertEqual(self.js("window.removed.getAttribute('data-hold')"), "idle")
        self.assertEqual(self.state(), "idle")  # the replacement isn't holding either

    def test_disabled_mid_hold_cancels(self):
        self.js("bdh.hold('#bar', () => { window.calls++; return 'ok'; })")
        self.press()
        self.tick(1000)
        self.js("document.getElementById('bar').disabled = true")
        self.tick(1)
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "invalid"])
        self.tick(5000)
        self.assertEqual(self.js("window.calls"), 0)

    def test_fieldset_disabled_mid_hold_and_before(self):
        self.press("infs")
        self.tick(500)
        self.js("document.getElementById('fs').disabled = true")
        self.tick(1)
        self.assertEqual(self.log()[-1], ["holdcancel", "infs", "invalid"])
        self.page.mouse.up()
        self.complete("infs")
        self.assertEqual(self.holds(), [])

    def test_hidden_by_css_is_rechecked_at_commit(self):
        # A stylesheet rule causes no DOM mutation; the commit-time check still stops it.
        self.press()
        self.tick(1000)
        self.js("document.styleSheets[0].insertRule('#bar{display:none}', 0)")
        self.tick(2500)
        self.assertEqual(self.holds(), [])
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "invalid"])

    def test_hidden_by_visibility_is_rechecked_at_commit(self):
        self.js("bdh.hold('#bar', () => { window.calls++; return 'ok'; })")
        self.press()
        self.tick(1000)
        self.js("document.styleSheets[0].insertRule('#form{visibility:hidden}', 0)")  # no DOM mutation
        self.tick(2500)
        self.assertEqual(self.holds(), [])
        self.assertEqual(self.js("window.calls"), 0)
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "invalid"])

    def test_opting_out_mid_hold_cancels(self):
        self.js("bdh.hold('#bar', () => { window.calls++; return 'ok'; })")
        self.press()
        self.tick(1000)
        self.js("document.getElementById('bar').removeAttribute('data-bdh-hold')")
        self.tick(1)
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "invalid"])
        self.tick(5000)
        self.assertEqual(self.js("window.calls"), 0)

    def test_disabled_by_a_hold_listener_skips_the_action(self):
        self.js("""() => { bdh.hold('#bar', () => { window.calls++; return 'ok'; });
            document.getElementById('bar').addEventListener('bdh:hold', e => { e.target.disabled = true; }, {once: true}); }""")
        self.complete()
        self.assertEqual(self.js("window.calls"), 0)
        self.assertEqual(self.state(), "idle")
        self.tick(200)
        self.assertEqual(self.spoken(), "")

    def test_app_aria_disabled_survives_pending(self):
        self.complete()
        self.js("document.getElementById('bar').setAttribute('aria-disabled', 'true')")
        self.js("bdh.hold.state('#bar', 'ok')")
        self.tick(6000)
        self.assertEqual(self.state(), "idle")
        self.assertEqual(self.js("document.getElementById('bar').getAttribute('aria-disabled')"), "true")
        self.complete()
        self.assertEqual(len(self.holds()), 1)

    def test_no_second_fire_while_pending(self):
        self.complete()
        self.complete()
        self.page.focus("#bar")
        self.page.keyboard.down("Space")
        self.tick(3000)
        self.page.keyboard.up("Space")
        self.assertEqual(len(self.holds()), 1)
        self.assertEqual(self.state(), "pending")

    # results, labels, announcements
    def test_results_and_reset(self):
        self.complete()
        self.js("bdh.hold.state(document.getElementById('bar'), 'ok', {label: 'Sent', toast: 'Fed 2 portions'})")
        self.assertEqual(self.state(), "ok")
        self.assertEqual(self.text("#bar .lbl"), "Sent")
        self.assertTrue(self.js("!!document.querySelector('#bar .lbl svg.bdh-hold-ico-ok')"))
        self.assertEqual(self.js("window.toasts"), [["Fed 2 portions", "success"]])
        self.tick(100)
        self.assertEqual(self.spoken(), "Sent")
        self.tick(5000)  # ok goes back to idle by itself
        self.assertEqual(self.state(), "idle")
        self.assertEqual(self.text("#bar .lbl"), "Feed 2 portions")
        self.assertEqual(self.text("#bar .sub"), "0.2 cup")
        self.assertFalse(self.js("!!document.querySelector('#bar .bdh-hold-ico')"))

        self.complete()
        self.js("""bdh.hold.state(document.getElementById('bar'), 'err',
                    {label: 'Not sent', sub: 'Feeder offline', toast: true})""")
        self.assertEqual(self.js("window.toasts")[-1], ["Not sent. Feeder offline", "error"])
        self.tick(60000)  # err stays until the next press
        self.assertEqual(self.state(), "err")
        self.assertEqual(self.text("#bar .sub"), "Feeder offline")
        self.press()
        self.assertEqual(self.state(), "holding")
        self.assertEqual(self.text("#bar .lbl"), "Feed 2 portions")
        self.tick(3000)
        self.assertEqual(len(self.holds()), 3)

    def test_results_are_white_on_solid_colour_in_every_variant_and_theme(self):
        for night in (False, True):
            self.js("n => document.body.classList.toggle('theme-night', n)", night)
            for el in ("bar", "compact", "round"):
                for state, bg in (("ok", "rgb(21, 128, 61)"), ("maybe", "rgb(180, 83, 9)"), ("err", "rgb(185, 28, 28)")):
                    self.js("([id, s]) => bdh.hold.state('#' + id, s)", [el, state])
                    got = self.js("""id => { const b = document.getElementById(id), i = b.querySelector('.bdh-hold-ico');
                        return [getComputedStyle(b).backgroundColor, getComputedStyle(i).color]; }""", el)
                    self.assertEqual(got, [bg, "rgb(255, 255, 255)"], (el, state, night))

    def test_label_update_survives_pending_and_cancels_a_hold(self):
        self.complete()
        self.js("bdh.hold.label('#bar', 'Feed 3 portions', '0.3 cup')")
        self.assertEqual(self.text("#bar .lbl"), "Sending")
        self.js("bdh.hold.state('#bar', 'ok')")
        self.tick(5000)
        self.assertEqual(self.text("#bar .lbl"), "Feed 3 portions")
        self.assertEqual(self.text("#bar .sub"), "0.3 cup")
        self.press()
        self.tick(1000)
        self.js("bdh.hold.label('#bar', 'Feed 1 portion', '0.1 cup')")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "changed"])
        self.tick(5000)
        self.assertEqual(len(self.holds()), 1)
        self.assertEqual(self.text("#bar .lbl"), "Feed 1 portion")

    def test_announcements_coalesce_and_skip_vetoes(self):
        self.js("""document.getElementById('bar').addEventListener('bdh:hold',
                    e => e.preventDefault(), {once: true})""")
        self.complete()
        self.tick(200)
        self.assertEqual(self.spoken(), "")
        self.assertEqual(self.state(), "idle")
        self.complete()
        self.tick(200)
        self.assertEqual(self.spoken(), "Sending")
        self.complete("round")
        self.js("bdh.hold.state('#round', 'ok', {label: 'Unlocked'})")  # faster than the announcement
        self.tick(200)
        self.assertEqual(self.spoken(), "Unlocked")
        self.assertEqual(self.js("document.querySelectorAll('.bdh-hold-live').length"), 1)
        self.assertIn("bdh-hold-hint", self.js("document.getElementById('bar').getAttribute('aria-describedby')"))

    # callbacks and re-entry
    def test_holdstart_listener_that_disables_or_cancels_wins(self):
        self.js("""document.getElementById('bar').addEventListener('bdh:holdstart',
                    e => { e.target.disabled = true; }, {once: true})""")
        self.press()
        self.tick(4000)
        self.page.mouse.up()
        self.assertEqual(self.state(), "idle")
        self.js("""() => { const b = document.getElementById('bar'); b.disabled = false;
                    b.addEventListener('bdh:holdstart', () => bdh.hold.cancel(b), {once: true}); }""")
        self.press()
        self.tick(4000)
        self.page.mouse.up()
        self.assertEqual(self.holds(), [])
        self.assertEqual(self.state(), "idle")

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

    def test_binding_is_replaced_not_stacked(self):
        self.js("""() => { window.a = 0; window.b = 0;
            bdh.hold('#bar', () => { window.a++; return 'ok'; });
            bdh.hold('#bar', () => { window.b++; return 'ok'; }); }""")
        self.complete()
        self.assertEqual(self.js("[window.a, window.b]"), [0, 1])
        self.assertEqual(self.state(), "ok")
        self.js("bdh.hold('#bar', null)")
        self.tick(6000)
        self.complete()
        self.assertEqual(self.js("[window.a, window.b]"), [0, 1])
        self.assertEqual(self.state(), "pending")

    def test_completion_veto_skips_the_action(self):
        self.js("""() => { bdh.hold('#bar', () => { window.calls++; return 'ok'; });
            document.getElementById('bar').addEventListener('bdh:hold', e => e.preventDefault(), {once: true}); }""")
        self.complete()
        self.assertEqual(self.js("window.calls"), 0)
        self.assertEqual(self.state(), "idle")
        self.complete()
        self.assertEqual(self.js("window.calls"), 1)

    def test_stale_result_cannot_touch_a_newer_hold(self):
        self.js("bdh.hold('#bar', () => new Promise(r => { window.first = r; }))")
        self.complete()
        self.js("bdh.hold.state('#bar', 'idle')")  # the app gave up on it
        self.js("bdh.hold('#bar', () => new Promise(r => { window.second = r; }))")
        self.complete()
        self.assertEqual(self.state(), "pending")
        self.js("window.first('ok')")
        self.tick(1)
        self.assertEqual(self.state(), "pending")
        self.js("window.second({state: 'err', label: 'Not sent', sub: 'Feeder offline'})")
        self.tick(1)
        self.assertEqual(self.state(), "err")
        self.assertEqual(self.text("#bar .sub"), "Feeder offline")

    def test_callback_results(self):
        self.js("""() => {
            bdh.hold('#bar', () => new Promise(r => setTimeout(() =>
                r({state: 'maybe', label: 'No reply', sub: 'Check the bowl'}), 1000)));
            bdh.hold('#compact', () => Promise.reject(new Error('network')));
            bdh.hold('#infs', () => undefined);
            bdh.hold('#round', () => Promise.reject({state: 'err', label: 'Not unlocked'}));
        }""")
        self.complete()
        self.assertEqual(self.state(), "pending")
        self.tick(1000)
        self.assertEqual(self.state(), "maybe")
        self.assertEqual(self.text("#bar .sub"), "Check the bowl")
        self.complete("compact", 1500)
        self.tick(10)
        self.assertEqual(self.state("compact"), "maybe")  # a lost request may have been sent
        self.assertEqual(self.text("#compact .lbl"), "No reply")
        self.complete("infs")
        self.assertEqual(self.state("infs"), "maybe")  # no result never strands it in pending
        self.complete("round")
        self.tick(10)
        self.assertEqual(self.state("round"), "err")
        self.assertEqual(self.text("#roundwrap > .lbl"), "Not unlocked")

    def test_unconfirmed_or_invalid_results_never_read_as_success(self):
        cases = [("Promise.reject('ok')", "maybe"), ("Promise.reject({state: 'ok'})", "maybe"),
                 ("Promise.reject({state: 'err', label: 'Not sent'})", "err"),
                 ("'toString'", "maybe"), ("({state: 'constructor'})", "maybe"),
                 ("Promise.resolve('__proto__')", "maybe"), ("'holding'", "maybe"), ("'pending'", "maybe"),
                 ("({then() { throw new Error('x'); }})", "maybe")]
        for expr, want in cases:
            self.js("bdh.hold.state('#bar', 'idle')")
            self.js(f"bdh.hold('#bar', () => {expr})")
            self.complete()
            self.tick(10)
            self.assertEqual(self.state(), want, expr)
        self.js("bdh.hold.state('#bar', 'toString')")
        self.js("bdh.hold.state('#bar', 'hasOwnProperty')")
        self.assertEqual(self.state(), "maybe")

    def test_announcements_belong_to_their_button(self):
        # A's ok auto-reset lands inside B's 50 ms announcement window.
        self.js("bdh.hold.state('#round', 'ok', {label: 'Unlocked', reset: 100})")
        self.tick(80)
        self.js("bdh.hold.state('#bar', 'err', {label: 'Not sent', sub: 'Feeder offline'})")
        self.tick(30)
        self.assertEqual(self.state("round"), "idle")
        self.tick(100)
        self.assertEqual(self.spoken(), "Not sent. Feeder offline")

    # forms and markup
    def test_form_button_is_forced_to_type_button(self):
        self.assertEqual(self.js("document.getElementById('sub').type"), "button")
        self.page.focus("#sub")
        self.page.keyboard.press("Enter")
        self.page.keyboard.press("Space")
        x, y = self.centre("sub")
        self.page.mouse.click(x, y)
        self.js("document.getElementById('sub').click()")
        self.assertEqual(self.js("window.submits"), 0)

    def test_a_hold_never_submits_its_form(self):
        # Form posting is the bound function's job (fetch); there is no submit
        # path, so no double action, no stuck pending on an invalid form.
        self.assertFalse(self.js("'submit' in bdh.hold"))
        self.js("bdh.hold('#sub', () => { window.calls++; return 'ok'; })")
        self.complete("sub")
        self.page.focus("#sub")
        self.page.keyboard.down("Enter")
        self.tick(3000)
        self.page.keyboard.up("Enter")
        self.assertEqual(self.js("[window.submits, window.calls]"), [0, 2])  # two holds, two calls
        self.assertEqual(self.js("document.getElementById('sub').type"), "button")

    def test_non_button_markup_is_rejected(self):
        self.assertFalse(self.js("!!document.querySelector('#divhold .bdh-hold-fill')"))
        self.complete("divhold")
        self.assertEqual(self.holds(), [])
        self.assertEqual(self.js("window.clicks"), 0)

    # variants and motion
    def test_compact_defaults_to_1500(self):
        self.press("compact2")
        self.tick(1499)
        self.assertEqual(self.holds(), [])
        self.tick(1)
        self.assertEqual(self.holds(), [["hold", "compact2", "pointer"]])

    def test_explicit_duration(self):
        self.js("document.getElementById('compact2').setAttribute('data-hold-ms', '3000')")
        self.press("compact2")
        self.tick(2999)
        self.assertEqual(self.holds(), [])
        self.tick(1)
        self.assertEqual(len(self.holds()), 1)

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

    def _motion(self):
        return self.js("""() => {
            const cs = s => getComputedStyle(document.querySelector(s));
            return {fill: cs('#bar .bdh-hold-fill').transitionDuration,
                    ring: cs('#round .bdh-hold-prg').transitionDuration};
        }""")

    def test_motion_default(self):
        self.assertEqual(self._motion(), {"fill": "0.35s", "ring": "0.35s"})  # the drain
        self.press()
        self.assertEqual(self._motion()["fill"], "3s")

    def test_reduced_motion_keeps_linear_progress_only(self):
        self.page.emulate_media(reduced_motion="reduce")
        self.assertEqual(self._motion(), {"fill": "0s", "ring": "0s"})  # no drain: snaps back
        self.press()
        self.assertEqual(self._motion()["fill"], "3s")
        self.assertEqual(self.js("getComputedStyle(document.querySelector('#bar .bdh-hold-fill')).transitionTimingFunction"),
                         "linear")
        self.page.mouse.up()
        self.press("round")
        self.assertEqual(self._motion()["ring"], "3s")
        self.page.mouse.up()  # a tap: no nudge animation
        self.assertEqual(self.js("getComputedStyle(document.getElementById('round')).animationName"), "none")
        self.complete()
        self.assertEqual(self.js("getComputedStyle(document.querySelector('#bar .bdh-hold-ico-pending')).animationName"),
                         "none")

    def test_cancel_api_and_click_suppressed(self):
        self.press()
        self.tick(500)
        self.js("bdh.hold.cancel()")
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "api"])
        self.page.mouse.up()
        self.assertEqual(self.js("window.clicks"), 0)

    def test_buttons_added_later(self):
        self.js("""() => {
            document.getElementById('wrap').insertAdjacentHTML('afterbegin',
              '<button id="late" type="button" class="bdh-hold" data-bdh-hold><span class="lbl">Order</span></button>');
        }""")
        self.tick(10)
        self.assertTrue(self.js("!!document.querySelector('#late .bdh-hold-fill')"))
        self.complete("late")
        self.assertEqual(self.holds(), [["hold", "late", "pointer"]])


@unittest.skipUnless(_browser_available(), "playwright + chromium not installed")
class HoldButtonTouchTests(_Browser):
    """Chromium's own touch input (CDP), so capture and pointer ids are real."""

    has_touch = True

    def setUp(self):
        super().setUp()
        self.cdp = self.ctx.new_cdp_session(self.page)

    def touch(self, type, points):
        self.cdp.send("Input.dispatchTouchEvent", {
            "type": type,
            "touchPoints": [{"x": x, "y": y, "id": i} for i, (x, y) in points],
        })

    def test_touch_hold_completes(self):
        c = self.centre("bar")
        self.touch("touchStart", [(0, c)])
        self.tick(2999)
        self.assertEqual(self.state(), "holding")
        self.tick(1)
        self.touch("touchEnd", [])
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])

    def test_touch_short_release_and_slide_off(self):
        c = self.centre("bar")
        self.touch("touchStart", [(0, c)])
        self.tick(1000)
        self.touch("touchEnd", [])
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "release"])
        self.touch("touchStart", [(0, c)])
        self.tick(1000)
        self.touch("touchMove", [(0, (c[0] + 8, c[1] + 10))])  # inside the slop
        self.assertEqual(self.state(), "holding")
        self.touch("touchMove", [(0, (c[0], c[1] + 200))])
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "slide"])
        self.touch("touchMove", [(0, c)])  # back on: a cancelled hold stays cancelled
        self.tick(5000)
        self.touch("touchEnd", [])
        self.assertEqual(self.holds(), [])

    def test_touchcancel(self):
        c = self.centre("bar")
        self.touch("touchStart", [(0, c)])
        self.tick(200)
        self.touch("touchCancel", [])
        self.assertEqual(self.log()[-1], ["holdcancel", "bar", "cancel"])
        self.tick(5000)
        self.assertEqual(self.holds(), [])

    def test_extra_contacts_do_not_disturb_or_complete(self):
        c, o = self.centre("bar"), self.centre("other")
        self.touch("touchStart", [(0, c)])
        self.tick(500)
        self.touch("touchStart", [(0, c), (1, o)])  # a second finger elsewhere
        self.touch("touchMove", [(0, c), (1, (o[0] + 300, o[1]))])
        self.assertEqual(self.state(), "holding")
        self.tick(2500)
        self.assertEqual(self.holds(), [["hold", "bar", "pointer"]])
        self.touch("touchEnd", [])
        # A second finger on the same button neither restarts nor extends the hold.
        # (CDP's touchEnd lifts every finger at once; lifting only the first is
        # covered by test_other_pointers_cannot_touch_a_hold.)
        f = self.centre("infs")
        self.touch("touchStart", [(0, f)])
        self.tick(300)
        self.touch("touchStart", [(0, f), (1, (f[0] + 20, f[1]))])
        self.assertEqual(self.state("infs"), "holding")
        self.tick(700)
        self.touch("touchEnd", [])
        self.assertEqual(self.log()[-1], ["holdcancel", "infs", "release"])
        self.tick(5000)
        self.assertEqual([h for h in self.holds() if h[1] == "infs"], [])


WRAP_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{margin:0;font-family:Arial,sans-serif} .row{padding:8px 16px}</style></head>
<body>
 <div class="row"><button id="c-long" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="compact"
   data-hold-tone="danger"><span class="lbl">Remove Garage NVR</span><span class="sub">garage-nvr-2.slivinski.example.lan</span></button></div>
 <div class="row"><button id="c-word" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="compact"
   data-hold-tone="danger"><span class="lbl">Remove</span><span class="sub">averyveryverylongunbrokenhostnamethatcannotwrapatall.example</span></button></div>
 <div class="row"><button id="c-lbl" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="compact"
   ><span class="lbl">Remove the garage NVR, its cameras and every recording</span></button></div>
 <div class="row"><button id="c-short" type="button" class="bdh-hold" data-bdh-hold data-hold-variant="compact"
   data-hold-tone="danger"><span class="lbl">Remove</span><span class="sub">NVR</span></button></div>
 <div class="row"><button id="bar" type="button" class="bdh-hold" data-bdh-hold>
   <span class="lbl">Feed two portions to both cats now</span><span class="sub">0.2 cup each, last fed 2 hours ago</span></button></div>
 <div class="row"><div class="bdh-hold-round"><button id="round" type="button" class="bdh-hold" data-bdh-hold
   data-hold-variant="round" aria-label="Unlock"><svg viewBox="0 0 24 24"></svg></button>
   <span class="lbl">Front door and garage side door</span></div></div>
</body></html>"""


@unittest.skipUnless(_browser_available(), "playwright + chromium not installed")
class HoldTextWrapTests(_Browser):
    """At phone width every hold's text is shown in full: it wraps, never cut."""

    WIDTHS = (390, 1920)

    def setUp(self):
        pass

    def load(self, width, night=False, state=None):
        self.ctx = self.browser.new_context(viewport={"width": width, "height": 900})
        self.page = self.ctx.new_page()
        self.page.set_content(WRAP_PAGE)
        self.page.add_style_tag(content=HOLD_CSS)
        if night:
            self.js("document.body.className = 'theme-night'")
        if state:
            self.js("s => document.querySelectorAll('.bdh-hold').forEach(b => b.setAttribute('data-hold', s))", state)

    def tearDown(self):
        if getattr(self, "ctx", None):
            self.ctx.close()

    def texts(self):
        """Each hold text element: its own overflow and whether its button clips it."""
        return self.js("""() => Array.from(document.querySelectorAll(
            '.bdh-hold .lbl, .bdh-hold .sub, .bdh-hold-round > .lbl')).map(el => {
              const cs = getComputedStyle(el), r = el.getBoundingClientRect();
              const btn = el.closest('.bdh-hold') || el.parentElement;
              const b = btn.getBoundingClientRect();
              return {id: (btn.id || btn.parentElement.id) + ' ' + el.className, text: el.textContent,
                textOverflow: cs.textOverflow, whiteSpace: cs.whiteSpace,
                scrollW: el.scrollWidth, clientW: el.clientWidth, scrollH: el.scrollHeight, clientH: el.clientHeight,
                inside: r.left >= b.left - 0.5 && r.right <= b.right + 0.5 && r.top >= b.top - 0.5 && r.bottom <= b.bottom + 0.5,
                round: !el.closest('.bdh-hold')};
            })""")

    def rect(self, sel):
        return self.js("s => { const r = document.querySelector(s).getBoundingClientRect();"
                       " return {top: r.top, bottom: r.bottom, height: r.height}; }", sel)

    def test_no_hold_text_is_cut(self):
        for width in self.WIDTHS:
            for night in (False, True):
                for state in (None, "ok", "err"):
                    self.load(width, night, state)
                    for t in self.texts():
                        with self.subTest(width=width, night=night, state=state, el=t["id"]):
                            self.assertNotEqual(t["textOverflow"], "ellipsis")
                            self.assertNotIn(t["whiteSpace"], ("nowrap", "pre"))
                            self.assertLessEqual(t["scrollW"], t["clientW"] + 1, t["text"])
                            self.assertLessEqual(t["scrollH"], t["clientH"] + 1, t["text"])
                            if not t["round"]:
                                self.assertTrue(t["inside"], t["text"])
                    self.ctx.close()
                    self.ctx = None

    def test_compact_wraps_the_second_line_under_the_label_at_phone_width(self):
        self.load(390)
        for bid in ("c-long", "c-word"):
            with self.subTest(button=bid):
                lbl, sub = self.rect(f"#{bid} .lbl"), self.rect(f"#{bid} .sub")
                self.assertGreaterEqual(sub["top"], lbl["bottom"] - 1)
                # The button grows to hold both lines plus its 6 px padding.
                self.assertGreaterEqual(self.rect(f"#{bid}")["height"], sub["bottom"] - lbl["top"] + 12 - 1)
        lbl = self.rect("#c-lbl .lbl")
        self.assertGreater(lbl["height"], 30)  # the long label itself takes two lines
        # Short text still fits on one 48 px row.
        lbl, sub = self.rect("#c-short .lbl"), self.rect("#c-short .sub")
        self.assertLess(sub["top"], lbl["bottom"])
        self.assertEqual(round(self.rect("#c-short")["height"]), 48)

    def test_compact_stays_on_one_line_when_it_fits(self):
        self.load(1920)
        lbl, sub = self.rect("#c-long .lbl"), self.rect("#c-long .sub")
        self.assertLess(sub["top"], lbl["bottom"])
        self.assertEqual(round(self.rect("#c-long")["height"]), 48)


class HoldStaticTests(unittest.TestCase):
    def test_hold_text_is_never_truncated(self):
        """No hold text style cuts text: no ellipsis, line clamp or one-line clipping.

        The only nowrap allowed is the visually hidden screen-reader line."""
        css = re.sub(r"/\*.*?\*/", "", HOLD_CSS, flags=re.S)
        rules = re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        self.assertGreater(len(rules), 20)
        for selector, body in rules:
            selector, body = " ".join(selector.split()), body.lower()
            with self.subTest(selector=selector):
                self.assertIsNone(re.search(r"text-overflow\s*:\s*(?!clip\b)", body), body)
                self.assertNotIn("line-clamp", body)
                if re.search(r"white-space\s*:\s*(nowrap|pre\b)", body):
                    self.assertEqual(selector, ".bdh-hold-live")
                if re.search(r"\.(lbl|sub)\b", selector):
                    self.assertIsNone(re.search(r"overflow(-x)?\s*:\s*(hidden|clip)", body), body)

    def test_runtime_loads_hold_after_embed(self):
        self.assertIn("bdh/hold.css", BASE_HTML)
        embed = BASE_HTML.index("bdh/embed.js")
        self.assertGreater(BASE_HTML.index("bdh/hold.js"), embed)

    def test_kiosk_webview_safe(self):
        """Plain ES5 and conservative CSS (CI also parses hold.js as ES5 with acorn)."""
        code = re.sub(r"/\*.*?\*/|//[^\n]*", "", HOLD_JS, flags=re.S)
        code = re.sub(r"'(?:\\.|[^'\\\n])*'", "''", code)
        for token in ("?.", "??", "=>", "`", "catch {", "toggleAttribute", "replaceAll",
                      "structuredClone", "requestSubmit"):
            self.assertNotIn(token, code, token)
        self.assertIsNone(re.search(r"\b(let|const|class|async|await)\b", code))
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
