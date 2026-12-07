"""The runtime's scroll hint (bdh/scrollhint.js + scrollhint.css) on app pages (#105).

The runtime's copy must match the hub's: the chevron never lies over text or a
control (the hub's #487 ``fit()``), never shows on a phone, goes at the end of
the scroll, and decorative art (aria-hidden or fixed, graphic only, like the
snow report's mountains) doesn't hide it, while text and controls always count
(hub #512). UI rule 23.

The browser tests load the runtime's own ``base.html`` and
``hub_settings/_layout.html``, rendered by Django in a subprocess, in Chromium
through Playwright; the runtime's static files are served from the package and
the CDN stylesheets are replaced by small offline stubs. They skip when
Playwright, its Chromium or Django isn't installed, unless
BDH_HOLD_REQUIRE_BROWSER or BDH_REQUIRE_BROWSER is set (CI's browser job),
where a missing browser fails. The static checks always run.
"""

import json
import mimetypes
import os
import re
import subprocess
import sys
import time
import unittest
from importlib.util import find_spec
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "bdh_sdk" / "runtime"
STATIC = RUNTIME / "static" / "bdh"
SCROLLHINT_JS = (STATIC / "scrollhint.js").read_text(encoding="utf-8")
SCROLLHINT_CSS = (STATIC / "scrollhint.css").read_text(encoding="utf-8")
REQUIRE_BROWSER = bool(os.environ.get("BDH_HOLD_REQUIRE_BROWSER") or os.environ.get("BDH_REQUIRE_BROWSER"))

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional
    if REQUIRE_BROWSER:
        raise
    sync_playwright = None

HAS_DJANGO = find_spec("django") is not None
if REQUIRE_BROWSER and not HAS_DJANGO:  # pragma: no cover
    raise ImportError("the scroll hint browser tests render the runtime's templates with Django")

ORIGIN = "http://app.test"

# Offline stand-ins for the CDN stylesheets base.html loads: what the layout
# needs from Bootstrap's reboot, and a chevron-sized glyph for Font Awesome.
BOOTSTRAP_STUB = """
*, *::before, *::after { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
       font-size: 1rem; line-height: 1.5; }
h1, h2, h3, p { margin-top: 0; }
button, input, select, textarea { font: inherit; }
.container-fluid { width: 100%; padding-right: 12px; padding-left: 12px; margin-right: auto; margin-left: auto; }
.visually-hidden { position: absolute !important; width: 1px !important; height: 1px !important;
    padding: 0 !important; margin: -1px !important; overflow: hidden !important; clip: rect(0, 0, 0, 0) !important;
    white-space: nowrap !important; border: 0 !important; }
"""
FONTAWESOME_STUB = """
.fas, .fa-solid { display: inline-block; font-style: normal; width: 1em; height: 1em; line-height: 1; }
.fa-chevron-down::before { content: "\\2304"; }
"""

# A blank app page: the hub's own tests ran on its login page.
BLANK = """{% extends 'base.html' %}
{% block content %}<h1 class="visually-hidden">Blank</h1>{% endblock %}"""

# Like the voice app's wake-word clips page (bdh-app-voice 0.3.0b15): a settings
# page in the runtime's layout with a card holding a table whose last column
# has the label buttons, the player beside them, real-length text, and the
# pager under the card on the right.
TRANSCRIPT = ("Can you show me the seasonal pies available at Pagliacci? Okay, that's how you do it. "
              "UW is better than Harvard for physics and computer science. "
              "Pneumonoultramicroscopicsilicovolcanoconiosis.")
CLIPS = """{% extends 'hub_settings/_layout.html' %}
{% block title %}Wake-word clips{% endblock %}
{% block section %}
<style>
  .vd-tbl { width: 100%; border-collapse: collapse; font-size: 14.5px; }
  .vd-tbl th { text-align: left; color: var(--mut); font-weight: 500; font-size: 13px; padding: 10px 8px;
               border-bottom: 1px solid var(--line); white-space: nowrap; }
  .vd-tbl td { padding: 9px 8px; border-bottom: 1px solid var(--line); vertical-align: middle; }
  .vd-tbl tr:last-child td { border-bottom: 0; }
  .vd-tbl small { color: var(--mut); }
  .vd-time, .vd-nw { white-space: nowrap; }
  .vd-tbl td.vd-tx { min-width: 72px; max-width: 280px; color: var(--mut); font-size: 13.5px; overflow-wrap: anywhere; }
  .vd-tbl audio { display: block; height: 48px; width: 148px; }
  .vd-acts { display: grid; grid-template-columns: repeat(2, minmax(136px, max-content)); gap: 12px; }
  .vd-b { display: inline-flex; align-items: center; justify-content: center; gap: 8px; min-width: 112px;
          min-height: 48px; padding: 0 12px; font-size: 15px; font-weight: 600; border: 1px solid var(--line); }
  .vd-pages { display: flex; gap: 10px; justify-content: flex-end; margin: 12px 4px; }
  .vd-pages a { display: inline-flex; align-items: center; min-height: 48px; padding: 0 16px; color: var(--acc2); }
</style>
<div class="hst-head"><div><h2>Wake-word clips</h2>
  <p>Every wake the screens heard. Label them so the wake word gets better.</p></div></div>
<div class="hst-card">
  <table class="vd-tbl">
    <thead><tr><th>Time</th><th>Score</th><th>Woke</th><th>Suggested</th><th>Then you said</th><th>Clip</th>
      <th>Label</th></tr></thead>
    <tbody>
    {% for c in clips %}
    <tr class="vd-row">
      <td><span class="vd-time">Fri, Dec 4 · {{ c.time }}</span><br>
        <small><span class="vd-nw">192.168.1.99&nbsp;·</span> Hey Juniper</small></td>
      <td>{{ c.score }}%</td>
      <td>Yes<br><small>max_seconds, 6 turns</small></td>
      <td>{{ c.sug }}</td>
      <td class="vd-tx">{{ transcript }}</td>
      <td><audio controls preload="none" aria-label="The {{ c.time }} clip"></audio></td>
      <td><form class="vd-acts" onsubmit="return false">
        {% if c.ai %}<button class="hst-btn ghost vd-b">Confirm</button>{% endif %}
        <button class="hst-btn ghost vd-b">True wake</button>
        <button class="hst-btn ghost vd-b">False wake</button>
        {% if c.ai %}<button class="hst-btn ghost vd-b">Clear</button>{% endif %}
      </form></td>
    </tr>
    {% endfor %}
    </tbody>
  </table>
</div>
<nav class="vd-pages"><a href="#newer">Newer</a><a href="#older">Older</a></nav>
{% endblock %}"""

# Like the snow report (bdh-app-snow-report): cards of text in a centred
# column over a fixed, aria-hidden mountain silhouette along the bottom.
SNOW = """{% extends 'base.html' %}
{% block body_class %}mc-page{% endblock %}
{% block extra_head %}
<style>
  body.mc-page { background: radial-gradient(ellipse 120% 80% at 50% 0%, #1d3350 0%, #0c1622 55%, #060a10 100%) fixed;
                 color: #e8eef5; --hub-scroll-hint-bg: #060a10; }
  .mc-stage { max-width: 1240px; margin: 0 auto; padding: 24px 16px 22vh; position: relative; z-index: 1; }
  .mc-grid { display: grid; grid-template-columns: repeat(12, 1fr); gap: 18px; }
  .mc-card { grid-column: span 6; background: rgba(255,255,255,.05); border: 1px solid rgba(255,255,255,.08);
             border-radius: 22px; padding: 22px; }
  .mc-card.span-12 { grid-column: span 12; }
  .mc-card h2 { font-size: 15px; letter-spacing: .1em; text-transform: uppercase; color: #9fb4cc; }
  .mc-card p { font-size: 18px; line-height: 1.5; margin: 0 0 8px; }
  .mc-mountains { position: fixed; left: 0; right: 0; bottom: 0; width: 100%; height: 20vh; z-index: 0;
                  pointer-events: none; }
  @media (max-width: 760px) { .mc-card { grid-column: span 12; } }
</style>
{% endblock %}
{% block navbar_extras %}<a class="mc-units" href="?units=imperial" aria-label="Switch between metric and imperial units"
   style="display:inline-flex;padding:3px;border-radius:999px;text-decoration:none;background:rgba(255,255,255,.08)">
  <span style="padding:6px 13px;color:#0c1622;background:#7bf;border-radius:999px">°C · m</span>
  <span style="padding:6px 13px;color:#8fa3bd">°F · ft</span></a>{% endblock %}
{% block content %}
<div class="mc-stage">
  <h1 class="visually-hidden">Mountain Conditions</h1>
  <div class="mc-grid">
    {% for card in cards %}
    <section class="mc-card{% if forloop.first %} span-12{% endif %}">
      <h2>{{ card.title }}</h2>
      {% for line in card.lines %}<p class="sh-text">{{ line }}</p>{% endfor %}
    </section>
    {% endfor %}
  </div>
  <p class="mc-source">Sun Peaks Resort conditions · forecast by Open-Meteo</p>
</div>
<svg class="mc-mountains" viewBox="0 0 1200 200" preserveAspectRatio="none" aria-hidden="true">
  <path d="M0 200 L0 120 L120 70 L210 110 L330 40 L430 105 L520 75 L640 130 L760 55 L880 115 L980 80 L1090 125 L1200 90 L1200 200 Z" fill="#fff" fill-opacity=".04"/>
  <path d="M0 200 L0 150 L150 105 L260 145 L390 95 L520 150 L660 110 L800 160 L930 120 L1060 155 L1200 125 L1200 200 Z" fill="#fff" fill-opacity=".06"/>
</svg>
{% endblock %}"""

TIMES = ["10:05 AM", "9:12 AM", "8:47 AM", "7:31 AM", "6:02 PM", "5:44 PM", "4:18 PM", "3:09 PM",
         "2:55 PM", "1:27 PM", "12:40 PM", "11:03 AM"]
CONTEXTS = {
    "blank": (BLANK, {}),
    "clips": (CLIPS, {
        "transcript": TRANSCRIPT,
        "clips": [{"time": t, "score": 80 + i, "ai": i % 3 == 1, "sug": "true" if i % 2 else ""}
                  for i, t in enumerate(TIMES)],
    }),
    "snow": (SNOW, {"cards": [
        {"title": "Today", "lines": ["Light snow, 4 cm overnight. Village high -3°, low -9°.",
                                     "Alpine winds 20-35 km/h from the southwest, easing this afternoon."]},
        {"title": "Right now on the mountain", "lines": ["Village -5°", "Mid-mountain -8°", "Alpine -12°"]},
        {"title": "Snow", "lines": ["New 4 cm", "24 h 6 cm", "7 days 31 cm", "Base 142 cm"]},
        {"title": "Lifts", "lines": ["Sunburst Express open", "Crystal open", "Morrisey open", "Burfield closed"]},
        {"title": "Runs", "lines": ["124 of 138 open", "Grooming: Five Mile, Cariboo, Sunburst, Rambler"]},
        {"title": "Forecast", "lines": ["Sat: snow, -4° / -10°", "Sun: flurries, -6° / -12°",
                                        "Mon: sunny, -8° / -15°", "Tue: cloudy, -5° / -11°"]},
        {"title": "Road", "lines": ["Sun Peaks Road: compact snow, winter tires required."]},
        {"title": "Hourly", "lines": [f"{h}: -{4 + i % 5}°, snow {i % 3} cm, wind {15 + 2 * i} km/h"
                                      for i, h in enumerate(["8 AM", "9 AM", "10 AM", "11 AM", "12 PM",
                                                             "1 PM", "2 PM", "3 PM", "4 PM", "5 PM"])]},
        {"title": "Avalanche", "lines": ["Alpine: moderate", "Treeline: low", "Below treeline: low",
                                         "Wind slabs on north and east aspects near ridgecrests."]},
    ]}),
}
# The clips page in the wide Settings layout (#100): at 1920 it has no gutter.
CONTEXTS["clips-wide"] = (CLIPS.replace("{% block section %}",
                                        "{% block hst_main_class %} hst-wide{% endblock %}\n{% block section %}"),
                          CONTEXTS["clips"][1])

RENDER = r"""
import json, sys
import django
from django.conf import settings
settings.configure(
    DEBUG=False, INSTALLED_APPS=["django.contrib.staticfiles"], STATIC_URL="/static/",
    TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [sys.argv[1]]}],
)
django.setup()
from django.template import engines
engine = engines["django"]
pages = json.load(sys.stdin)
# What the runtime's context processors give every page.
base = {"hub_brand": {"name": "Black Diamond Lodge"}, "hub_nav_title": "", "hub_origin": "http://hub.test"}
json.dump({name: engine.from_string(src).render({**base, **ctx}) for name, (src, ctx) in pages.items()},
          sys.stdout)
"""


_PAGES = {}


def render_pages():
    """The fixture pages through the runtime's real templates (Django can only be set up
    once per process, and other tests set it up their own way)."""
    if not _PAGES:
        out = subprocess.run([sys.executable, "-c", RENDER, str(RUNTIME / "templates")],
                             input=json.dumps(CONTEXTS), capture_output=True, text=True, timeout=120)
        if out.returncode:
            raise RuntimeError(f"rendering the fixture pages failed:\n{out.stderr}")
        # The CDN files are stubbed, so their integrity hashes would block them.
        _PAGES.update({name: re.sub(r'\s(?:integrity|crossorigin)="[^"]*"', "", html)
                       for name, html in json.loads(out.stdout).items()})
    return _PAGES


def _browser_available():
    if sync_playwright is None or not HAS_DJANGO:
        return False
    if REQUIRE_BROWSER:
        return True  # let a launch failure fail the tests
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:  # browser not installed
        return False


class StaticTests(unittest.TestCase):
    """The runtime's copy has the hub's overlap check and decorative-layer rule."""

    def test_the_runtime_copy_has_the_overlap_check(self):
        for needle in ("function fit(", "function contents(", "if (PHONE.matches) return false;",
                       "var spot = fit(el, left, right, top, bottom, h);"):
            self.assertIn(needle, SCROLLHINT_JS)
        self.assertIn(".hub-scroll-hint.gutter", SCROLLHINT_CSS)

    def test_the_runtime_copy_has_the_placement_fixes(self):
        # #105: one gutter per scroller, fixed boxes escape plain clipping
        # wrappers, and media players are controls.
        for needle in ("function gutter(", "function layout(", "fixedHome",
                       "audio[controls], video[controls]", "function stuck(", "gutter(el, left, right, h)"):
            self.assertIn(needle, SCROLLHINT_JS)
        # A query container doesn't hold fixed boxes (#105 review).
        self.assertNotIn("containerType", SCROLLHINT_JS)
        # The side is latched: rescans don't clear it (#105 review).
        self.assertIn("if (found.content.length) sides.set(", SCROLLHINT_JS)
        self.assertNotIn("sides.clear();\n        var want", SCROLLHINT_JS.replace("\r\n", "\n"))
        # ...and outlives the hint element: removing a hint keeps it.
        self.assertIn("var sides = new WeakMap();", SCROLLHINT_JS)
        self.assertNotIn("sides.delete(el); }", SCROLLHINT_JS)

    def test_the_runtime_copy_skips_only_graphic_decorative_layers(self):
        for needle in ("function decor(", "function graphicOnly(", "function inControl(",
                       "if (inControl(n, scope)) { content.push(cb); continue; }",
                       "if (decor(n, scope, page, art)) continue;"):
            self.assertIn(needle, SCROLLHINT_JS)

    def test_a_phone_is_narrow_or_short(self):
        # UI rule 23: at most 600 px wide or at most 500 px tall, so a phone turned
        # sideways counts. The hub's hub/static/hub/scrollhint.js has the same line
        # (the hub's copy is the source; this one is synced byte for byte).
        self.assertIn("var PHONE = window.matchMedia ? window.matchMedia('(max-width: 600px), (max-height: 500px)')"
                      " : { matches: false };", SCROLLHINT_JS)
        self.assertEqual(len(re.findall(r"matchMedia\(", SCROLLHINT_JS)), 1, "one phone test")

    def test_base_html_loads_it(self):
        base = (RUNTIME / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertIn("bdh/scrollhint.js", base)
        self.assertIn("bdh/scrollhint.css", base)


# Runs a function body with `arguments`, as Selenium's execute_script does.
def _wrap(body):
    return "(a) => (function () {" + body + "\n}).apply(null, a)"


@unittest.skipUnless(_browser_available(), "Playwright with Chromium and Django needed")
class _Browser(unittest.TestCase):
    viewport = {"width": 1280, "height": 800}
    is_mobile = False

    @classmethod
    def setUpClass(cls):
        cls.pages = render_pages()
        cls._pw = sync_playwright().start()
        cls.browser = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()

    def setUp(self):
        self.ctx = self.browser.new_context(viewport=self.viewport, is_mobile=self.is_mobile,
                                            device_scale_factor=1, has_touch=self.is_mobile)
        self.ctx.route("**/*", self._serve)
        self.page = self.ctx.new_page()
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.addCleanup(self.ctx.close)

    def tearDown(self):
        self.assertEqual(self.errors, [], "script errors on the page")

    def _serve(self, route):
        url = route.request.url
        if url.startswith(ORIGIN + "/static/"):
            path = (RUNTIME / "static" / url[len(ORIGIN + "/static/"):].split("?")[0]).resolve()
            if (RUNTIME / "static").resolve() in path.parents and path.is_file():
                return route.fulfill(status=200, body=path.read_bytes(),
                                     content_type=mimetypes.guess_type(str(path))[0] or "application/octet-stream")
            return route.fulfill(status=404, body="")
        if url.startswith(ORIGIN + "/page/"):
            name = url[len(ORIGIN + "/page/"):].split("?")[0].split("#")[0]
            return route.fulfill(status=200, body=self.pages[name], content_type="text/html; charset=utf-8")
        if "bootstrap" in url and url.endswith(".css"):
            return route.fulfill(status=200, body=BOOTSTRAP_STUB, content_type="text/css")
        if "font-awesome" in url and url.endswith(".css"):
            return route.fulfill(status=200, body=FONTAWESOME_STUB, content_type="text/css")
        if url.endswith(".js"):
            return route.fulfill(status=200, body="", content_type="application/javascript")
        return route.abort()

    def open(self, name="blank"):
        self.page.goto(f"{ORIGIN}/page/{name}", wait_until="load")
        self.page.wait_for_function("() => !!window.hubScrollHint")

    def js(self, body, *args):
        return self.page.evaluate(_wrap(body), list(args))

    def frames(self, n=2):
        self.page.evaluate(
            "n => new Promise(done => { const f = () => (--n > 0 ? requestAnimationFrame(f) : done());"
            " requestAnimationFrame(f); })", n)

    def until(self, cond, what, timeout=5):
        end = time.monotonic() + timeout
        while True:
            got = cond()
            if got:
                return got
            if time.monotonic() > end:
                self.fail(f"timed out waiting for: {what}")
            self.page.wait_for_timeout(50)


# --- The hub's tests (BlackDiamondHub hub/tests/test_scrollhint.py), on the runtime ---

# The hub hides scrollbars everywhere; the runtime doesn't, so these boxes hide
# their own to keep the hub's geometry.
NO_BAR = "<style>#sh-box{scrollbar-width:none}#sh-box::-webkit-scrollbar{display:none}</style>"

LIST = """
document.head.insertAdjacentHTML('beforeend', '""" + NO_BAR + """');
const box = document.createElement('div');
box.id = 'sh-box';
box.style.cssText = 'position:fixed;left:100px;top:100px;width:400px;height:300px;overflow-y:auto';
if (arguments[0]) box.dataset.scrollHint = arguments[0];
box.innerHTML = '<div style="height:1200px"></div>';
document.body.appendChild(box);
window.hubScrollHint.refresh();
"""

# hitControls(hint): the controls painted under a hint, found by hit-testing
# points across its box (the hint itself takes no pointer events), every
# layer at each, down to a fixture marked data-test-cover (the hub's tests lay
# opaque test pages over its login form). Nothing else ends the search: an
# opaque-looking layer can be see-through (an opacity:.25 parent). This checks
# what the browser paints, not the geometry scrollhint.js works from (#105).
HIT = """
const HIT_CONTROL = 'a[href], button, summary, input, select, textarea, label, audio[controls], '
    + 'video[controls], [role=button], [role=link], [role=switch], [role=checkbox], '
    + '[tabindex]:not([tabindex="-1"])';
const hitControls = (hint) => {
    const h = hint.getBoundingClientRect(), out = [];
    for (let x = h.left + 2; x < h.right; x += 12) for (let y = h.top + 2; y < h.bottom; y += 8) {
        if (x >= innerWidth || y >= innerHeight) continue;
        // Every layer under the point, not only the topmost (#105 review).
        for (const e of document.elementsFromPoint(x, y)) {
            const c = e.closest(HIT_CONTROL);
            if (c && !out.includes(c)) out.push(c);
            if (e.hasAttribute('data-test-cover')) break;
        }
    }
    return out.map(c => c.id || c.getAttribute('aria-label') || c.textContent.trim() || c.tagName);
};
"""


class HubScrollHintTests(_Browser):
    """The shared chevron on scroll containers it finds by itself."""

    def setUp(self):
        super().setUp()
        self.open("blank")

    def hint_on(self):
        return self.js(
            "const h = document.getElementById('sh-box').parentNode.querySelector(':scope > .hub-scroll-hint');"
            "return h ? h.classList.contains('on') : null")

    def hint_box(self):
        return self.js(
            "const h = document.getElementById('sh-box').parentNode.querySelector(':scope > .hub-scroll-hint');"
            "const r = h.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.width), Math.round(r.height),"
            " h.classList.contains('gutter')]")

    def test_inner_scroller_gets_a_chevron_until_the_end(self):
        self.js(LIST, None)
        self.assertEqual(self.js("const e = document.getElementById('sh-box'); return e.offsetWidth - e.clientWidth"), 0)
        self.until(lambda: self.hint_on() is True, "chevron on")
        # Nothing under it: the full-width fade, as before.
        self.assertEqual(self.hint_box()[1:], [400, 80, False])
        self.js("const e = document.getElementById('sh-box'); e.scrollTop = e.scrollHeight")
        self.until(lambda: self.hint_on() is False, "chevron gone at the end")

    def test_chevron_hides_while_something_covers_the_scroller(self):
        self.js(LIST, None)
        self.until(lambda: self.hint_on() is True, "chevron on")
        self.js("const o = document.createElement('div'); o.id = 'sh-cover';"
                "o.style.cssText = 'position:fixed;inset:0;z-index:999;background:#000';"
                "document.body.appendChild(o)")
        self.until(lambda: self.hint_on() is False, "chevron off under the cover")
        self.js("document.getElementById('sh-cover').remove()")
        self.until(lambda: self.hint_on() is True, "chevron back")

    def test_opt_out(self):
        self.js(LIST, "off")
        self.assertIsNone(self.hint_on())

    # The hint never lies over text, a control or a row, even one the edge of
    # the scroller cuts off. Rows are [width, left margin, height, gap after, tag].
    ROWS = """
    document.head.insertAdjacentHTML('beforeend', '""" + NO_BAR + """');
    const box = document.createElement('div');
    box.id = 'sh-box';
    box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;overflow-y:auto;background:#123';
    box.innerHTML = arguments[0].map(([w, l, h, g, tag], i) => tag === 'p'
        ? `<p class="sh-row" style="margin:0 0 ${g}px ${l}px;width:${w}px;line-height:${h}px;color:#fff">Line ${i}</p>`
        : `<button class="sh-row" style="display:block;margin:0 0 ${g}px ${l}px;height:${h}px;width:${w}px">Row ${i}</button>`
    ).join('');
    document.body.appendChild(box);
    window.hubScrollHint.refresh();
    """
    # What the hint paints over now: rows and text boxes inside the scroller's
    # visible area that meet the hint while it is painted at all.
    PAINTED_OVER = """
    const box = document.getElementById('sh-box'), b = box.getBoundingClientRect();
    const hint = box.parentNode.querySelector(':scope > .hub-scroll-hint');
    if (!hint || parseFloat(getComputedStyle(hint).opacity) === 0) return [];
    const h = hint.getBoundingClientRect(), out = [];
    const meet = (r) => {
        const t = Math.max(r.top, b.top), btm = Math.min(r.bottom, b.bottom);
        return btm > t && r.left < h.right && h.left < r.right && t < h.bottom && h.top < btm;
    };
    box.querySelectorAll('.sh-row').forEach(e => { if (meet(e.getBoundingClientRect())) out.push(e.textContent); });
    const w = document.createTreeWalker(box, NodeFilter.SHOW_TEXT), range = document.createRange();
    for (let n = w.nextNode(); n; n = w.nextNode()) {
        range.selectNodeContents(n);
        for (const r of range.getClientRects()) if (meet(r)) out.push('text: ' + n.nodeValue);
    }
    return out;
    """
    # The same, by hit-testing (HIT): controls painted under the box's hint.
    BOX_HIT = HIT + """
    const hint = document.getElementById('sh-box').parentNode.querySelector(':scope > .hub-scroll-hint');
    return hint && parseFloat(getComputedStyle(hint).opacity) > 0 ? hitControls(hint) : [];
    """

    def assert_never_paints_over(self, upto=900):
        """Step through the list, then sweep it with smooth scrolls, checking
        every frame the hint is painted in (a capture listener's frame runs
        after scrollhint.js has placed it, just before the paint)."""
        shown = 0
        for top in range(0, upto, 7):
            self.js("document.getElementById('sh-box').scrollTop = arguments[0]", top)
            self.frames()
            self.assertEqual(self.js(self.PAINTED_OVER), [], f"scrolled to {top}")
            self.assertEqual(self.js(self.BOX_HIT), [], f"scrolled to {top}")
            shown += bool(self.hint_on())
        self.js("const check = new Function(arguments[0]); window.__shBad = [];"
                "const box = document.getElementById('sh-box');"
                "box.addEventListener('scroll', () => requestAnimationFrame(() => {"
                "  const o = check(); if (o.length) window.__shBad.push([box.scrollTop, o]); }));", self.PAINTED_OVER)
        for target in (upto, 0, upto // 2, upto):
            self.js("document.getElementById('sh-box').scrollTo({top: arguments[0], behavior: 'smooth'})", target)
            self.frames(40)
        self.assertEqual(self.js("return window.__shBad"), [], "painted over a row mid-scroll")
        return shown

    def test_chevron_moves_beside_rows_it_would_cover(self):
        # Rows down the left half; the right half is empty: a bare chevron there.
        self.js(self.ROWS, [[300, 0, 40, 30, "button"]] * 14)
        self.until(lambda: self.hint_on() is True, "chevron on")
        left, width, height, gutter = self.hint_box()
        self.assertTrue(gutter)
        self.assertGreaterEqual(left, 100 + 300)
        self.assertEqual(self.js(self.PAINTED_OVER), [])
        self.assertGreater(self.assert_never_paints_over(), 50, "the chevron stays up beside the rows")

    def test_staggered_rows_keep_it_clear_of_each_row(self):
        rows = []
        for _ in range(8):
            rows += [[260, 0, 40, 24, "button"], [260, 340, 40, 24, "p"], [600, 0, 40, 24, "button"]]
        self.js(self.ROWS, rows)
        self.frames(3)
        self.assert_never_paints_over(1500)

    def test_chevron_shrinks_under_full_width_rows_or_goes(self):
        # Full-width rows with 60 px between them: no gutter. Under the last
        # whole row there is room for a short fade; a row cut off by the bottom
        # edge leaves no room, so no chevron (the cut-off row says "more").
        self.js(self.ROWS, [[600, 0, 40, 60, "button"]] * 12)
        self.until(lambda: self.hint_on() is True, "chevron on")
        left, width, height, gutter = self.hint_box()
        self.assertFalse(gutter)
        self.assertEqual(width, 600)
        self.assertLess(height, 60)
        self.assertEqual(self.js(self.PAINTED_OVER), [])
        self.js("document.getElementById('sh-box').scrollTop = 20")  # a row cut off at 280-300
        self.until(lambda: self.hint_on() is False, "chevron gone over a cut-off row")
        self.assertEqual(float(self.js(
            "return getComputedStyle(document.getElementById('sh-box').parentNode"
            ".querySelector(':scope > .hub-scroll-hint')).opacity")), 0, "gone at once, no fade over the row")
        self.assert_never_paints_over()

    # Decorative art is not content (hub #512). A page whose art is pinned
    # along the bottom still gets its chevron. Being fixed or aria-hidden does
    # not make text or controls art: they still count.
    #
    # In a 1280-wide window the rows leave a gutter either side and the chevron
    # takes the right one (#105), its box at 946-1010; `extra` puts things
    # there (EXTRA_LEFT).
    PAGE = """
    const [art, bar, extra] = arguments;
    const wrap = document.createElement('div');
    wrap.id = 'sh-page';
    wrap.style.cssText = 'position:absolute;z-index:30;top:70px;left:calc(50% - 300px);width:600px';
    wrap.innerHTML = Array.from({length: 40}, (_, i) =>
        `<p class="sh-row" style="margin:0 0 20px;line-height:40px;background:#234;color:#fff">Line ${i}</p>`).join('');
    document.body.appendChild(wrap);
    if (art) {
        const ns = 'http://www.w3.org/2000/svg', svg = document.createElementNS(ns, 'svg');
        svg.id = 'sh-art';
        svg.setAttribute('viewBox', '0 0 1200 200');
        svg.setAttribute('preserveAspectRatio', 'none');
        svg.setAttribute('aria-hidden', 'true');
        svg.style.cssText = 'position:fixed;left:0;right:0;bottom:0;width:100%;height:160px;z-index:0;pointer-events:none';
        svg.innerHTML = '<path d="M0 200 L0 120 L300 40 L600 110 L900 20 L1200 90 L1200 200 Z" fill="#345"/>';
        document.body.appendChild(svg);
    }
    if (bar) {
        const b = document.createElement('div');
        b.id = 'sh-bar';
        b.style.cssText = 'position:fixed;left:0;right:0;bottom:0;height:56px;z-index:40';
        // Where the chevron would sit in the right gutter if the bar were skipped whole.
        b.innerHTML = '<button id="sh-bar-btn" style="position:absolute;left:calc(50% + 290px);top:6px;width:120px;height:44px">Save</button>';
        document.body.appendChild(b);
    }
    if (extra) document.body.insertAdjacentHTML('beforeend', extra);
    window.hubScrollHint.refresh();
    """
    # The page's own hint and what it lies over: .sh-row and .sh-block boxes,
    # and #sh-bar-btn. `hit` is what is painted under it, found by hit-testing
    # (HIT), not by the geometry scrollhint.js itself uses.
    PAGE_HINT = HIT + """
    const hints = Array.from(document.querySelectorAll('body > .hub-scroll-hint'));
    const hint = hints.find(h => h.classList.contains('on'));
    if (!hint) return {count: hints.length, on: false, over: [], hit: []};
    const h = hint.getBoundingClientRect(), out = [];
    const meet = (r) => r.width > 0 && r.left < h.right && h.left < r.right && r.top < h.bottom && h.top < r.bottom;
    document.querySelectorAll('.sh-row, .sh-block, #sh-bar-btn').forEach(e => {
        if (meet(e.getBoundingClientRect())) out.push(e.textContent); });
    return {count: hints.length, on: true, over: out, gutter: hint.classList.contains('gutter'),
            box: [h.left, h.top, h.width, h.height].map(Math.round), hit: hitControls(hint)};
    """
    # Left edge of an `extra` that covers the chevron's right-gutter spot.
    EXTRA_LEFT = "left:calc(50% + 290px)"

    def page_hint(self):
        return self.js(self.PAGE_HINT)

    def test_the_hit_check_sees_through_a_faded_layer(self):
        # #105 review: a solid child of an opacity:.25 parent lets the button
        # under it show through, so hit-testing reports the button. Only a
        # fixture marked data-test-cover ends the search.
        found = self.js(HIT + """
        const at = (l) => `position:fixed;z-index:60;left:${l}px;top:200px;width:120px;height:44px`;
        document.body.insertAdjacentHTML('beforeend',
            `<button id="sh-faded" style="${at(20)}">Faded</button>`
            + `<div style="${at(10)};z-index:61;width:140px;height:64px;top:190px;opacity:.25">`
            + '<div style="width:100%;height:100%;background:#123"></div></div>'
            + `<button id="sh-covered" style="${at(180)}">Covered</button>`
            + `<div data-test-cover style="${at(170)};z-index:61;width:140px;height:64px;top:190px;background:#123"></div>`);
        const probe = (l) => {
            const p = document.createElement('div');
            p.style.cssText = at(l) + ';z-index:62;width:64px;pointer-events:none';
            document.body.appendChild(p);
            return hitControls(p);
        };
        return [probe(30), probe(190)];
        """)
        self.assertIn("sh-faded", found[0])
        self.assertNotIn("sh-covered", found[1])

    # Rows down the middle, both gutters free, and a Save button stuck to the
    # bottom of the window in the right gutter until its section (the first
    # 1500 px) scrolls away.
    STICKY = """
    const wrap = document.createElement('div');
    wrap.id = 'sh-page';
    wrap.style.cssText = 'position:absolute;z-index:30;top:70px;left:calc(50% - 300px);width:600px';
    wrap.innerHTML = Array.from({length: 40}, (_, i) =>
        `<p class="sh-row" style="margin:0 0 20px;line-height:40px;background:#234;color:#fff">Line ${i}</p>`).join('');
    const sec = document.createElement('div');
    sec.style.cssText = 'position:absolute;z-index:31;top:70px;left:0;right:0;height:1500px;pointer-events:none';
    sec.innerHTML = '<div style="height:1400px"></div><div style="position:sticky;bottom:0;display:flex;'
        + 'justify-content:flex-end;padding:6px 10px"><button class="sh-block" style="pointer-events:auto;'
        + 'width:120px;height:44px">Save</button></div>';
    document.body.append(wrap, sec);
    window.hubScrollHint.refresh();
    """

    def test_scrolling_and_rescans_never_move_the_chevron_to_the_other_side(self):
        # #105 review: the side is picked once per page and width. The sticky
        # button takes the right gutter at the top, so the chevron starts on
        # the left; once the button has scrolled away, a rescan (or turning
        # the hint off and on) keeps it there.
        self.js(self.STICKY)
        self.frames(3)
        self.until(lambda: self.page_hint()["on"], "chevron at the top")
        width = self.js("return innerWidth")
        sides = []

        def side(where):
            hint = self.page_hint()
            self.assertEqual((hint["over"], hint["hit"]), ([], []), (where, hint))
            if hint["on"] and hint["gutter"]:
                sides.append((where, "left" if hint["box"][0] + hint["box"][2] / 2 < width / 2 else "right"))
            return hint

        top = side("top")
        self.assertTrue(top["gutter"], top)
        for y in (300, 700, 1000, 1200):
            self.js(SCROLL_TO, y)
            self.frames()
            self.js("window.hubScrollHint.refresh()")
            self.frames(3)
            side(f"rescan at {y}")
        bottom = self.js("return document.querySelector('.sh-block').getBoundingClientRect().bottom")
        self.assertGreater(bottom, 0)
        self.assertLess(bottom, self.js("return innerHeight") - 200, "the button has scrolled up out of the band")
        # #105 review: turning the hint off and on again (a rescan each way)
        # keeps the side; the latch outlives the hint element.
        self.js("document.body.setAttribute('data-scroll-hint', 'off'); window.hubScrollHint.refresh()")
        self.frames(3)
        self.assertEqual(self.js("return document.querySelectorAll('.hub-scroll-hint').length"), 0)
        self.js("document.body.removeAttribute('data-scroll-hint'); window.hubScrollHint.refresh()")
        self.frames(3)
        again = side("off and on again at 1200")
        self.assertTrue(again["on"] and again["gutter"], again)
        self.js(SCROLL_TO, 0)
        self.frames()
        self.js("window.hubScrollHint.refresh()")
        self.frames(3)
        side("back at the top")
        self.assertGreaterEqual(len(sides), 3, sides)
        self.assertEqual(len({s for _, s in sides}), 1, sides)

    def test_fixed_decorative_art_does_not_hide_the_page_chevron(self):
        self.js(self.PAGE, True, False, None)
        self.until(lambda: self.page_hint()["on"], "chevron beside the rows, over the art")
        hint = self.page_hint()
        self.assertTrue(hint["gutter"], hint)
        self.assertEqual(hint["over"], [])
        # Right of the rows, where the `extra` tests below put things.
        width = self.js("return innerWidth")
        self.assertGreaterEqual(hint["box"][0], width // 2 + 300, hint)
        self.assertLess(hint["box"][0], width // 2 + 410, hint)
        self.js("window.scrollTo(0, document.documentElement.scrollHeight)")
        self.until(lambda: not self.page_hint()["on"], "chevron gone at the end of the page")

    def assert_page_chevron_avoids(self, extra, show=True, inject=True):
        """The chevron is up (if `show`), and over neither the rows nor the
        thing in its spot, by geometry or by hit-testing. A fixed thing there
        keeps it from the gutter (it stays on its side), so it may go."""
        if inject:
            self.js(self.PAGE, True, extra == "bar", None if extra == "bar" else extra)
        if show:
            self.until(lambda: self.page_hint()["on"], "chevron beside the rows")
        else:
            self.frames(5)
        hint = self.page_hint()
        self.assertEqual(hint["over"], [], hint)
        self.assertEqual(hint["hit"], [], hint)
        return hint

    def test_controls_pinned_along_the_bottom_still_count(self):
        # A fixed bar with a button is not art: the chevron never lies over the button.
        self.assert_page_chevron_avoids("bar", show=False)

    def test_text_in_a_fixed_footer_still_counts(self):
        self.assert_page_chevron_avoids(
            '<div style="position:fixed;left:0;right:0;bottom:0;height:56px;z-index:40">'
            f'<span class="sh-block" style="position:absolute;{self.EXTRA_LEFT};top:16px;width:120px;color:#fff">'
            'Lifts open</span></div>', show=False)

    def test_visible_aria_hidden_text_still_counts(self):
        self.assert_page_chevron_avoids(
            f'<div class="sh-block" aria-hidden="true" style="position:absolute;z-index:40;{self.EXTRA_LEFT};'
            'top:calc(100vh - 50px);width:max-content;line-height:30px;color:#fff">12 cm new</div>')

    def test_control_inside_an_aria_hidden_wrapper_still_counts(self):
        self.assert_page_chevron_avoids(
            f'<div aria-hidden="true" style="position:absolute;z-index:40;{self.EXTRA_LEFT};top:calc(100vh - 50px);'
            'width:120px"><span><button class="sh-block" style="width:120px;height:40px">Go</button></span></div>')

    ICON = '<path d="M2 2h20v20H2z" fill="#fff"/>'

    def test_fixed_icon_only_summary_still_counts(self):
        self.assert_page_chevron_avoids(
            f'<details style="position:fixed;z-index:40;{self.EXTRA_LEFT};bottom:10px;width:120px;margin:0">'
            '<summary class="sh-block" style="display:block;height:40px">'
            f'<svg width="24" height="24" viewBox="0 0 24 24">{self.ICON}</svg></summary>'
            '<p>Details</p></details>', show=False)

    def test_fixed_svg_button_still_counts(self):
        self.assert_page_chevron_avoids(
            '<svg class="sh-block" role="button" tabindex="0" aria-label="Close" viewBox="0 0 24 24"'
            f' style="position:fixed;z-index:40;{self.EXTRA_LEFT};bottom:10px;width:120px;height:40px">'
            f'{self.ICON}</svg>', show=False)

    # #105 (reviewer): a fixed control is painted outside a plain
    # overflow:hidden wrapper (only a transformed one holds it), so it counts.
    # Put where the chevron goes in either gutter, so the check doesn't
    # depend on the side.
    def test_fixed_control_in_a_clipping_wrapper_still_counts(self):
        btn = ('<button class="sh-block" style="position:fixed;z-index:40;left:{};bottom:10px;width:120px;'
               'height:44px">{}</button>')
        extra = ('<div style="overflow:hidden;width:10px;height:10px">'
                 + btn.format("calc(50% - 420px)", "Left") + btn.format("calc(50% + 290px)", "Right") + '</div>')
        self.js(self.PAGE, True, False, extra)
        self.assertEqual(self.js(
            "return document.elementFromPoint(innerWidth / 2 + 350, innerHeight - 30).textContent"), "Right",
            "the button is painted outside its wrapper")
        self.assert_page_chevron_avoids(extra, show=False, inject=False)

    def test_a_query_container_wrapper_does_not_hold_a_fixed_control(self):
        # container-type is not a containing block for fixed boxes (unlike
        # transform, filter, contain: paint...): the button still escapes the
        # clipping wrapper and is painted, so it counts (#105 review).
        btn = ('<button class="sh-block" style="position:fixed;z-index:40;left:{};bottom:10px;width:120px;'
               'height:44px">{}</button>')
        for kind in ("inline-size", "size"):
            with self.subTest(container_type=kind):
                self.open("blank")
                extra = (f'<div style="overflow:hidden;width:10px;height:10px;container-type:{kind}">'
                         + btn.format("calc(50% - 420px)", "Left") + btn.format("calc(50% + 290px)", "Right")
                         + '</div>')
                self.js(self.PAGE, True, False, extra)
                self.assertEqual(self.js(
                    "return document.elementFromPoint(innerWidth / 2 + 350, innerHeight - 30).textContent"), "Right",
                    "the button is painted outside its wrapper")
                self.assert_page_chevron_avoids(extra, show=False, inject=False)

    def test_a_transformed_wrapper_does_clip_a_fixed_control(self):
        # The same wrapper with a transform holds the fixed button (it is
        # clipped away, not painted), so the chevron keeps its gutter.
        hint = self.assert_page_chevron_avoids(
            '<div style="overflow:hidden;width:10px;height:10px;transform:translateZ(0)">'
            '<button class="sh-gone" style="position:fixed;left:calc(50% + 290px);bottom:10px;width:120px;'
            'height:44px">Hidden</button></div>')
        self.assertTrue(hint["gutter"], hint)

    def test_control_inside_an_aria_hidden_wrapper_counts_in_an_inner_scroller(self):
        # As the fade test below, but the strip along the bottom holds a button:
        # the full-width fade would cover it, so the chevron goes beside it.
        self.js("document.head.insertAdjacentHTML('beforeend', '" + NO_BAR + "');"
                "const box = document.createElement('div'); box.id = 'sh-box';"
                "box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;"
                "overflow-y:auto;background:#123';"
                "box.innerHTML = '<p class=\"sh-row\" style=\"margin:0;line-height:40px;color:#fff\">Line 0</p>'"
                " + '<div style=\"height:1200px\"></div>'"
                " + '<div aria-hidden=\"true\" style=\"position:sticky;bottom:0;height:60px\"><span>'"
                " + '<button class=\"sh-row\" style=\"margin:10px 0 0 40px;width:120px;height:40px\">Go</button>'"
                " + '</span></div>';"
                "document.body.appendChild(box); window.hubScrollHint.refresh();")
        self.until(lambda: self.hint_on() is True, "chevron on")
        self.assertTrue(self.hint_box()[3], self.hint_box())
        self.assertEqual(self.js(self.PAINTED_OVER), [])
        self.assertEqual(self.js(self.BOX_HIT), [])

    def test_decorative_element_does_not_suppress_the_fade(self):
        # One full-width row at the top (no gutter) and art stuck along the
        # bottom of the scroller: the band holds only art, so the full-width
        # fade shows. The same art without aria-hidden counts as content (an
        # image) and takes the band.
        self.js("document.head.insertAdjacentHTML('beforeend', '" + NO_BAR + "');"
                "const box = document.createElement('div'); box.id = 'sh-box';"
                "box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;"
                "overflow-y:auto;background:#123';"
                "box.innerHTML = '<button class=\"sh-row\" style=\"display:block;width:100%;height:40px\">Row 0</button>'"
                " + '<div style=\"height:1200px\"></div>'"
                " + '<svg id=\"sh-art\" aria-hidden=\"true\" viewBox=\"0 0 600 60\" preserveAspectRatio=\"none\"'"
                " + ' style=\"position:sticky;bottom:0;display:block;width:100%;height:60px\">'"
                " + '<path d=\"M0 60 L300 0 L600 60 Z\" fill=\"#456\"/></svg>';"
                "document.body.appendChild(box); window.hubScrollHint.refresh();")
        self.until(lambda: self.hint_on() is True, "chevron on")
        self.assertEqual(self.hint_box()[1:], [600, 80, False])
        self.js("document.getElementById('sh-art').removeAttribute('aria-hidden')")
        self.until(lambda: self.hint_on() is False, "chevron off when the art is content")

    # #105 (reviewer): a media player is a control, in a table or not. Rows
    # down the left, a player beside each: the chevron goes right of the players.
    def assert_players_count(self, player):
        self.js("document.head.insertAdjacentHTML('beforeend', '" + NO_BAR + "');"
                "const box = document.createElement('div'); box.id = 'sh-box';"
                "box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;"
                "overflow-y:auto;background:#123';"
                "box.innerHTML = Array.from({length: 10}, (_, i) => '<button class=\"sh-row\" style=\"display:block;"
                "margin:0 0 12px;width:300px;height:40px\">Row ' + i + '</button>' + arguments[0]).join('');"
                "document.body.appendChild(box); window.hubScrollHint.refresh();", player)
        self.until(lambda: self.hint_on() is True, "chevron on")
        self.assertGreaterEqual(self.hint_box()[0], 100 + 510, self.hint_box())
        self.assertGreater(self.assert_never_paints_over(700), 20, "the chevron stays up beside the players")

    def test_an_audio_player_outside_a_table_counts(self):
        self.assert_players_count('<audio controls class="sh-row" aria-label="Clip" style="display:block;'
                                  'margin:0 0 12px 310px;width:200px;height:40px"></audio>')

    def test_a_video_player_outside_a_table_counts(self):
        self.assert_players_count('<video controls class="sh-row" aria-label="Clip" style="display:block;'
                                  'margin:0 0 12px 310px;width:200px;height:112px;background:#000"></video>')

    # #105 (ux): a page laid out like the snow report: a centred column of
    # cards (max 1460 px, 40 px side padding) on a full-width background,
    # cards across the full column, tiles in them, a short footer line.
    SNOW_JS = """
    const [pad, height, toolbar] = arguments;
    const card = (body, flex) => `<div class="sh-card" style="flex:${flex || 1};min-width:0;background:#1c2633;`
        + `border:1px solid #2c3a4a;border-radius:16px;padding:24px">${body}</div>`;
    const icon = '<svg width="40" height="40" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9" fill="#7bf"/></svg>';
    const tile = (t) => `<div class="sh-tile" style="flex:1;min-width:0;background:#2a3544;border-radius:12px;`
        + `padding:12px;text-align:center;line-height:24px">${t}</div>`;
    const line = (t) => `<p style="margin:0 0 8px;line-height:24px">${t}</p>`;
    const tiles = (ts) => `<div style="display:flex;gap:16px">${ts.map(tile).join('')}</div>`;
    const row = (inner) => `<div style="display:flex;gap:20px;margin-bottom:20px">${inner}</div>`;
    const day = (d) => `${d}<br>Dec 5<br>${icon}<br>Light snow<br>2° / -5°<br>-4° / -11° alpine<br>0 cm snow`;
    const hour = (h) => `${h}:00<br>${icon}<br>-3°<br>10 km/h`;
    const wrap = document.createElement('div');
    wrap.id = 'sh-page';
    wrap.style.cssText = `position:absolute;z-index:30;top:62px;left:0;right:0;padding:14px ${pad}px 40px;`
        + 'background:#0b1520;color:#e8eef5;font:16px/1.5 Arial, sans-serif';
    // The runtime's in-flow top toolbar (navbar_extras), its switch
    // right-aligned 22 px from the edge, inside the right gutter.
    const switches = ['°C · m', '°F · ft'].map(t => `<a href="#" style="display:inline-block;padding:6px 13px;`
        + `border-radius:999px;background:#2a3544;color:#fff;text-decoration:none">${t}</a>`).join('');
    wrap.innerHTML = (toolbar ? `<div class="sh-toolbar" style="display:flex;justify-content:flex-end;`
            + `margin:-14px -${pad}px 14px;padding:6px 22px">${switches}</div>` : '')
        + '<div style="max-width:1460px;margin:0 auto">'
        + row(card(line('TODAY') + line('Cloudy with sunny breaks developing this afternoon.')
              + `<div style="height:${height}px"></div>` + line('2°C village high · -4°C alpine high'), 1.4)
              + card(line('RIGHT NOW ON THE MOUNTAIN') + `<div style="height:${height}px"></div>` + line('Valley · 1,255 m')))
        + row(card(line('SNOWFALL') + tiles(['0 cm<br>NEW SNOW', '0 cm<br>24 HR', '0 cm<br>48 HR', '41 cm<br>7 DAYS'])
              + line('Updated December 5th at 4:04pm'), 2)
              + card(line('SNOW BASE') + tiles(['55 cm<br>MID MOUNTAIN', '63 cm<br>ALPINE'])))
        + row(card(line('5-DAY FORECAST') + tiles(['Today', 'Sun', 'Mon', 'Tue', 'Wed'].map(day))))
        + row(card(line('HOURLY') + tiles(['9', '10', '11', '12', '13', '14', '15', '16'].map(hour))))
        + row(card(line('WIND') + '<div style="display:flex;justify-content:space-around">'
              + ['Top of the World', 'Sunburst Express, Tower 18', 'Morrisey Express, Tower 10']
                  .map(t => `<div>${line(t)}${line('18 km/h')}</div>`).join('') + '</div>'))
        + '<p style="text-align:center;color:#99a;margin:0;line-height:24px">'
        + 'Sun Peaks Resort conditions · forecast by Open-Meteo</p></div>';
    document.body.appendChild(wrap);
    window.hubScrollHint.refresh();
    """
    # The page's hint: where it is, the text it lies over, the cards and tiles
    # it meets, the cards' right edge, and the controls hit-testing finds under it.
    SNOW_HINT = HIT + """
    const hint = Array.from(document.querySelectorAll('body > .hub-scroll-hint')).find(h => h.classList.contains('on'));
    if (!hint) return {on: false};
    const h = hint.getBoundingClientRect(), page = document.getElementById('sh-page');
    const meet = (r) => r.width > 0 && r.left < h.right && h.left < r.right && r.top < h.bottom && h.top < r.bottom;
    const over = [], cards = [];
    const w = document.createTreeWalker(page, NodeFilter.SHOW_TEXT), range = document.createRange();
    for (let n = w.nextNode(); n; n = w.nextNode()) {
        if (!n.nodeValue.trim()) continue;
        range.selectNodeContents(n);
        for (const r of range.getClientRects()) if (meet(r)) over.push(n.nodeValue.trim());
    }
    let right = 0;
    page.querySelectorAll('.sh-card, .sh-tile').forEach(c => {
        const r = c.getBoundingClientRect();
        right = Math.max(right, r.right);
        if (meet(r)) cards.push(c.className + ' ' + [r.left, r.top, r.right, r.bottom].map(Math.round));
    });
    return {on: true, gutter: hint.classList.contains('gutter'), box: [h.left, h.top, h.width, h.height].map(Math.round),
            x: Math.round(h.left + h.width / 2), over: over, cards: cards, cardsRight: Math.round(right),
            hit: hitControls(hint)};
    """

    def snow(self, width, height, pad=40, card=200, script=None, toolbar=False):
        self.page.set_viewport_size({"width": width, "height": height})
        self.open("blank")
        self.js(script or self.SNOW_JS, pad, card, toolbar)
        self.frames(3)

    def snow_sweep(self, step=15):
        """The hint at every `step` px down the page, each checked: never over
        text, never over a control by hit-testing, and gone at the end."""
        self.assertGreater(self.js(SCROLL_MAX), 100, "the page scrolls")
        out, y = [], 0
        while True:
            last = y >= self.js(SCROLL_MAX)
            self.js(SCROLL_TO, y)
            self.frames()
            hint = self.js(self.SNOW_HINT)
            if hint["on"]:
                self.assertEqual(hint["over"], [], (y, hint))
                self.assertEqual(hint["hit"], [], (y, hint))
            out.append((y, hint))
            if last:
                break
            y = min(y + step, self.js(SCROLL_MAX))
        self.assertFalse(out[-1][1]["on"], ("gone at the end", out[-3:]))
        return out

    def test_gutter_chevron_stays_outside_every_card(self):
        # Cards nearly as wide as the window leave a 40 px gutter: the chevron
        # sits there, never across a card's edge or in its padding.
        for w, h in ((1280, 800), (1366, 768), (1440, 900)):
            with self.subTest(width=w):
                self.snow(w, h)
                gutters = [(y, hint) for y, hint in self.snow_sweep() if hint["on"] and hint["gutter"]]
                self.assertTrue(gutters, "a gutter chevron somewhere")
                for y, hint in gutters:
                    self.assertEqual(hint["cards"], [], (y, hint))

    def test_chevron_keeps_the_right_side_all_the_way_down(self):
        # Right of the cards at every width, at one x all the way down: not
        # the left gutter, and not beside the footer line.
        for w, h in ((1280, 800), (1440, 900), (1680, 1050), (1920, 1080)):
            with self.subTest(width=w):
                self.snow(w, h)
                xs = set()
                for y, hint in self.snow_sweep():
                    if hint["on"] and hint["gutter"]:
                        self.assertGreaterEqual(hint["box"][0], hint["cardsRight"], (y, hint))
                        xs.add(hint["x"])
                self.assertEqual(len(xs), 1, xs)

    def test_a_top_toolbar_does_not_push_the_chevron_left(self):
        # #105 (ux): a switch in the right strip at the top of the page never
        # scrolls into the chevron's band, so it doesn't decide the side: the
        # chevron stays right of the cards, at one x, at every width.
        for w, h in ((1280, 800), (1366, 768), (1440, 900), (1680, 1050), (1920, 1080)):
            with self.subTest(width=w):
                self.snow(w, h, toolbar=True)
                self.assertGreater(self.js(
                    "return document.querySelector('.sh-toolbar a:last-child').getBoundingClientRect().right"),
                    w - 40, "the switch reaches into the right gutter")
                xs = set()
                for y, hint in self.snow_sweep():
                    if hint["on"] and hint["gutter"]:
                        self.assertGreaterEqual(hint["box"][0], hint["cardsRight"], (y, hint))
                        self.assertEqual(hint["cards"], [], (y, hint))
                        xs.add(hint["x"])
                self.assertEqual(len(xs), 1, xs)

    def test_first_screen_gets_a_hint_when_cards_nearly_fill_the_width(self):
        # Content below the fold and tiles cut off by the bottom edge: no room
        # for a fade, but the 40 px gutter outside the cards takes the chevron.
        for w, h in ((1366, 768), (1440, 900)):
            with self.subTest(width=w):
                self.snow(w, h)
                self.until(lambda: self.js(self.SNOW_HINT)["on"], "a hint at the top")
                hint = self.js(self.SNOW_HINT)
                self.assertTrue(hint["gutter"], hint)
                self.assertEqual((hint["over"], hint["cards"], hint["hit"]), ([], [], []), hint)

    # A card across the whole width but 12 px either side (no gutter), ending
    # with a line just above the bottom of the window, more below.
    NO_GUTTER = """
    const [pad] = arguments;
    const wrap = document.createElement('div');
    wrap.id = 'sh-page';
    wrap.style.cssText = `position:absolute;z-index:30;top:70px;left:0;right:0;padding:0 ${pad}px 40px;`
        + 'background:#0b1520;color:#e8eef5;font:16px/1.5 Arial, sans-serif';
    const card = 'background:#1c2633;border:1px solid #2c3a4a;border-radius:16px';
    wrap.innerHTML = `<div class="sh-card" style="position:relative;height:calc(100vh - 130px);${card}">`
        + '<p style="position:absolute;left:24px;bottom:0;margin:0;line-height:24px">Updated 4:04pm</p></div>'
        + `<div style="height:240px"></div><div class="sh-card" style="height:600px;${card}"></div>`;
    document.body.appendChild(wrap);
    window.hubScrollHint.refresh();
    """

    def test_no_gutter_falls_back_to_the_fade(self):
        # Not a gap beside the line inside the card: the fade under the line.
        self.snow(1366, 768, pad=12, script=self.NO_GUTTER)
        self.until(lambda: self.js(self.SNOW_HINT)["on"], "the fade")
        hint = self.js(self.SNOW_HINT)
        self.assertFalse(hint["gutter"], hint)
        self.assertLessEqual(hint["box"][3], 60, hint)
        self.assertEqual((hint["over"], hint["hit"]), ([], []), hint)
        self.snow_sweep()


class HubScrollHintPhoneTests(_Browser):
    viewport = {"width": 390, "height": 844}
    is_mobile = True

    def test_no_chevron_on_a_phone(self):
        self.open("blank")
        self.js(LIST.replace("left:100px", "left:0").replace("width:400px", "width:390px"), None)
        self.frames(3)
        self.page.wait_for_timeout(1100)  # a periodic rescan too
        self.assertFalse(self.js("const h = document.querySelector('#sh-box ~ .hub-scroll-hint');"
                                 "return !!h && h.classList.contains('on')"))
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.until(lambda: self.js("const h = document.querySelector('#sh-box ~ .hub-scroll-hint');"
                                   "return !!h && h.classList.contains('on')"), "chevron back on a wide screen")

    def test_no_chevron_on_a_phone_turned_sideways(self):
        # A phone is at most 600 px wide or at most 500 px tall (UI rule 23, #111).
        # The box leaves a gutter either side, so without the height check the
        # chevron would show in it.
        on = ("const h = document.querySelector('#sh-box ~ .hub-scroll-hint');"
              "return !!h && h.classList.contains('on')")
        for size in LANDSCAPE_PHONES:
            with self.subTest(size=size):
                self.page.set_viewport_size(size)
                self.open("blank")
                self.js(LIST.replace("top:100px", "top:40px"), None)
                self.frames(3)
                self.page.wait_for_timeout(1100)  # a periodic rescan too
                self.assertFalse(self.js(on), size)
                self.js("document.getElementById('sh-box').scrollTop = 100")
                self.frames(3)
                self.assertFalse(self.js(on), f"{size} after scrolling")
                # The same box on a screen just taller than a phone gets its chevron.
                self.page.set_viewport_size({"width": size["width"], "height": 501})
                self.until(lambda: self.js("document.getElementById('sh-box').scrollTop = 0;"
                                           "window.hubScrollHint.refresh();" + on),
                           f"chevron at {size['width']}x501")


# Phones turned sideways: iPhone 14, iPhone SE/8, iPhone 14 Pro Max.
LANDSCAPE_PHONES = ({"width": 844, "height": 390}, {"width": 667, "height": 375}, {"width": 932, "height": 430})


# --- App pages in the runtime's layout (#105) ---

# Everything a person reads or taps that the page's own chevron is painted over
# now: controls (incl. media players) and lines of text, as far as they show on
# screen (cut to the viewport and to clipping ancestors). Decorative graphics
# (the mountains) aren't listed: the hint may lie over them. `hit` is the same
# for controls by hit-testing (HIT): what is painted, not worked out from boxes.
APP_PAINTED_OVER = HIT + """
const hint = Array.from(document.querySelectorAll('body > .hub-scroll-hint'))
    .find(h => h.classList.contains('on') || parseFloat(getComputedStyle(h).opacity) > 0);
if (!hint) return {on: false, over: [], hit: []};
const h = hint.getBoundingClientRect(), vw = innerWidth, vh = innerHeight, out = [];
const cut = (n, r) => {
    const c = {left: Math.max(r.left, 0), top: Math.max(r.top, 0), right: Math.min(r.right, vw),
               bottom: Math.min(r.bottom, vh)};
    for (let a = n.parentElement; a && a !== document.body; a = a.parentElement) {
        const cs = getComputedStyle(a);
        if (cs.overflowX === 'visible' && cs.overflowY === 'visible') continue;
        const k = a.getBoundingClientRect();
        c.left = Math.max(c.left, k.left); c.right = Math.min(c.right, k.right);
        c.top = Math.max(c.top, k.top); c.bottom = Math.min(c.bottom, k.bottom);
    }
    return c;
};
const meet = (c) => c.right - c.left > 0.5 && c.bottom - c.top > 0.5
    && c.left < h.right - 0.5 && h.left + 0.5 < c.right && c.top < h.bottom - 0.5 && h.top + 0.5 < c.bottom;
const shown = (e) => e.checkVisibility({opacityProperty: true, visibilityProperty: true});
const CONTROLS = 'a[href], button, input:not([type=hidden]), select, textarea, summary, audio[controls],'
    + ' video[controls], [role=button], [role=link], [role=checkbox], [role=switch], [tabindex]:not([tabindex="-1"])';
document.querySelectorAll(CONTROLS).forEach(e => {
    if (e.closest('.hub-scroll-hint') || !shown(e)) return;
    if (meet(cut(e, e.getBoundingClientRect())))
        out.push(e.tagName.toLowerCase() + ': ' + (e.getAttribute('aria-label') || e.textContent.trim()).slice(0, 40));
});
const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT), range = document.createRange();
for (let n = w.nextNode(); n; n = w.nextNode()) {
    if (!/\\S/.test(n.nodeValue) || !n.parentElement || n.parentElement.closest('.hub-scroll-hint')
        || !shown(n.parentElement)) continue;
    range.selectNodeContents(n);
    for (const r of range.getClientRects()) {
        if (meet(cut(n, r))) { out.push('text: ' + n.nodeValue.trim().slice(0, 40)); break; }
    }
}
return {on: true, over: out, gutter: hint.classList.contains('gutter'),
        box: [h.left, h.top, h.width, h.height].map(Math.round), hit: hitControls(hint)};
"""

# base.css gives html and body height:100% and overflow-x:hidden, so on a
# runtime page the body is the scroller, not the window.
SC = ("const sc = (() => { const b = document.body;"
      " return getComputedStyle(b).overflowY !== 'visible' && b.scrollHeight > b.clientHeight"
      " ? b : document.scrollingElement; })();\n")
SCROLL_MAX = SC + "return sc.scrollHeight - sc.clientHeight"
SCROLL_TO = SC + "sc.scrollTo({top: arguments[0], behavior: arguments[1] || 'instant'})"


class AppPageTests(_Browser):
    """The chevron on whole app pages, at the desktop widths Stefan reviews at and
    the 1920x1080 wall display."""

    WIDTHS = (1280, 1440, 1680, 1920)

    def hint(self):
        return self.js(APP_PAINTED_OVER)

    def sweep(self, step=29):
        """Step down the page, then smooth-scroll it, checking every painted frame.
        Returns how many steps showed the chevron, and the spots it took."""
        bottom = self.js(SCROLL_MAX)
        self.assertGreater(bottom, 300, "the fixture page scrolls")
        shown, spots = 0, set()
        for top in list(range(0, bottom, step)) + [bottom]:
            self.js(SCROLL_TO, top)
            self.frames()
            got = self.hint()
            self.assertEqual(got["over"], [], f"{self.page.viewport_size} at scrollY {top}: {got}")
            self.assertEqual(got["hit"], [], f"{self.page.viewport_size} at scrollY {top}: {got}")
            if got["on"]:
                shown += 1
                spots.add(f"gutter {got['box'][0] + got['box'][2] // 2}" if got["gutter"] else "fade")
        # On the scroller itself (target phase): after scrollhint.js's capture
        # listener on the document, so this frame callback runs after it has
        # placed the hint.
        self.js(SC + "const check = new Function(arguments[0]); window.__shBad = [];"
                "(sc === document.scrollingElement ? window : sc).addEventListener('scroll', () =>"
                "  requestAnimationFrame(() => {"
                "    const o = check(); if (o.over.length || o.hit.length) window.__shBad.push([sc.scrollTop, o]); }));",
                APP_PAINTED_OVER)
        for target in (bottom, 0, bottom // 2, bottom):
            self.js(SCROLL_TO, target, "smooth")
            self.frames(60)
        self.assertEqual(self.js("return window.__shBad"), [],
                         f"{self.page.viewport_size}: painted over content mid-scroll")
        return shown, spots

    def at_end_it_goes(self):
        self.js(SCROLL_TO, self.js(SCROLL_MAX))
        self.page.wait_for_timeout(1100)  # past a periodic rescan
        self.frames(3)
        self.assertFalse(self.hint()["on"], f"{self.page.viewport_size}: chevron left at the end of the page")

    def test_clips_page_chevron_never_covers_a_control_or_text(self):
        for width in self.WIDTHS:
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 1080})
                self.open("clips")
                self.until(lambda: self.hint()["on"], f"chevron on at the top ({width} px)")
                shown, spots = self.sweep()
                self.assertGreater(shown, 0)
                self.at_end_it_goes()

    def test_clips_page_last_row_is_never_covered_near_the_end(self):
        # Where the bug showed: the last row's player and label buttons sit
        # just above the pager, near the bottom-right, as the page ends.
        for width in self.WIDTHS:
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 1080})
                self.open("clips")
                bottom = self.js(SCROLL_MAX)
                for back in range(0, 260, 4):
                    self.js(SCROLL_TO, bottom - back)
                    self.frames()
                    got = self.hint()
                    self.assertEqual(got["over"], [], f"{width} px, {back} px from the end: {got}")
                    self.assertEqual(got["hit"], [], f"{width} px, {back} px from the end: {got}")

    def test_wide_clips_page_chevron_never_covers_a_row_or_button(self):
        # #100: the wide layout leaves no right gutter at 1920, so the chevron
        # takes the bottom fade where there is room and otherwise stays away.
        for width, height in ((1280, 800), (1920, 1080)):
            with self.subTest(size=(width, height)):
                self.page.set_viewport_size({"width": width, "height": height})
                self.open("clips-wide")
                self.assertIn("hst-main hst-wide", self.pages["clips-wide"])
                self.sweep()
                self.at_end_it_goes()

    def test_snow_page_keeps_its_chevron_over_the_mountains(self):
        self.page.set_viewport_size({"width": 1920, "height": 1080})
        self.open("snow")
        self.until(lambda: self.hint()["on"], "chevron on over the fixed mountain art")
        got = self.hint()
        self.assertEqual(got["over"], [], got)
        shown, spots = self.sweep()
        self.assertGreater(shown, 0)
        self.at_end_it_goes()

    def test_snow_page_keeps_one_side_at_every_width(self):
        # One gutter spot, right of the cards, all the way down; never on the
        # left or beside the footer line, and the °C/°F switch in the top
        # toolbar doesn't push it left (ux, #105).
        for width in (1280, 1366, 1440, 1680, 1920):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 1080})
                self.open("snow")
                self.assertGreater(self.js("return document.querySelector('.mc-units').getBoundingClientRect().right"),
                                   width - 40, "the switch reaches into the right gutter")
                right = self.js("return Math.max(...Array.from(document.querySelectorAll('.mc-card'),"
                                " c => c.getBoundingClientRect().right))")
                shown, spots = self.sweep()
                gutters = {s for s in spots if s.startswith("gutter")}
                self.assertLessEqual(len(gutters), 1, spots)
                if width >= 1680:
                    self.assertEqual(len(gutters), 1, spots)
                for s in gutters:
                    self.assertGreater(int(s.split()[1]), right, spots)
                self.at_end_it_goes()

    def test_snow_page_counts_text_on_the_mountains(self):
        # The art is decorative only while it holds no text: a caption on it
        # is content, and the chevron keeps clear of it.
        self.page.set_viewport_size({"width": 1920, "height": 1080})
        self.open("snow")
        self.js("const s = document.querySelector('.mc-mountains');"
                "const t = document.createElementNS('http://www.w3.org/2000/svg', 'text');"
                "t.setAttribute('x', '0'); t.setAttribute('y', '190'); t.setAttribute('font-size', '40');"
                "t.setAttribute('fill', '#fff'); t.setAttribute('textLength', '1200');"
                "t.textContent = 'Sun Peaks Tod Mountain 2152 m'; s.appendChild(t);"
                "window.hubScrollHint.refresh();")
        self.frames(3)
        self.assertEqual(self.hint()["over"], [])


class AppPagePhoneTests(_Browser):
    viewport = {"width": 390, "height": 844}
    is_mobile = True

    def test_no_chevron_on_app_pages_on_a_phone(self):
        for size in ({"width": 390, "height": 844},) + LANDSCAPE_PHONES:
            for name in ("clips", "snow"):
                with self.subTest(page=name, size=size):
                    self.page.set_viewport_size(size)
                    self.no_chevron(name)

    def no_chevron(self, name):
        self.open(name)
        bottom = self.js(SCROLL_MAX)
        self.assertGreater(bottom, 300)
        for top in list(range(0, bottom, 97)) + [bottom]:
            self.js(SCROLL_TO, top)
            self.frames()
            self.assertFalse(self.js(APP_PAINTED_OVER)["on"], f"{name} {self.page.viewport_size} at scrollY {top}")
        self.page.wait_for_timeout(1100)  # a periodic rescan
        self.js(SCROLL_TO, 0)
        self.frames(3)
        self.assertFalse(self.js(APP_PAINTED_OVER)["on"], name)


if __name__ == "__main__":
    unittest.main()
