"""The runtime's Settings layout (``hub_settings/_layout.html``): widths, touch
targets and the disabled button.

- UI rule 45: two widths only. Form pages stay at 900 px; a table-heavy page opts
  in to ``hst-wide`` through the ``hst_main_class`` block and fills the shell at
  1920 (1864 px cap), left-aligned, with running text kept at 900. Below 761 px
  both are the same. No page sets its own width (``bdh_sdk.lint``, test_lint.py).
- UI rule 1: every control on a settings page, the toolbar and ``bdh.confirm`` is
  at least 48x48 (the SDK's were 44 tall while the hub's were 48).
- #95: a disabled ``.hst-btn`` looks disabled (not just faded), and an enabled
  ghost button doesn't.

The browser tests render the fixtures through the runtime's real templates in
Chromium, like test_scrollhint.py (whose harness they reuse), and skip the same
way when Playwright or Django is missing (CI's browser job requires them).
"""

import json
import re
import subprocess
import sys
import unittest

try:
    from tests import test_scrollhint as sh
except ImportError:  # run from inside tests/
    import test_scrollhint as sh

LAYOUT = (sh.RUNTIME / "templates" / "hub_settings" / "_layout.html").read_text(encoding="utf-8")
BASE_CSS = (sh.STATIC / "base.css").read_text(encoding="utf-8")
EMBED_JS = (sh.STATIC / "embed.js").read_text(encoding="utf-8")

TRANSCRIPT = ("Can you show me the seasonal pies available at Pagliacci? Okay, that's how you do it. "
              "UW is better than Harvard for physics and computer science.")
LEAD = ("Every wake the screens heard in the last 30 days, newest first. Label the ones the model got wrong "
        "so the next wake-word model learns from them; clips you don't label are deleted after 30 days. "
        "Nothing here leaves the hub unless you download the dataset.")

# A settings page with a table-heavy card, every shared control and a note.
# WIDE is the same page opted in to the wide layout.
PAGE = """{% extends 'hub_settings/_layout.html' %}
{% block title %}Example settings{% endblock %}
{% block navbar_extras %}<button type="button" class="navbar-toggle-btn active" id="units">°C</button>{% endblock %}
@@WIDE@@
{% block section %}
<style>
  .ex-tbl { width: 100%; border-collapse: collapse; font-size: 14.5px; }
  .ex-tbl th, .ex-tbl td { padding: 10px 12px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: middle; }
  .ex-tbl .nw { white-space: nowrap; }
  @media (max-width: 600px) { .ex-tbl thead { display: none; } .ex-tbl tr { display: grid; grid-template-columns: 1fr auto; gap: 4px 12px; padding: 10px 12px; border-bottom: 1px solid var(--line); } .ex-tbl td { padding: 0; border: 0; } .ex-tbl td.tx { grid-column: 1 / -1; } } /* phone-fit */
</style>
<div class="hst-head"><div><h2>Example</h2><p id="lead">""" + LEAD + """</p></div>
  <div class="act"><a class="hst-btn ghost" id="link-btn" href="#dataset">Download dataset</a>
    <button class="hst-btn" id="save" form="f" data-save>Save</button></div></div>
<div class="hst-note ok" id="note">""" + LEAD + """</div>
<form id="f" onsubmit="return false">
<div class="hst-card"><h3>Clips</h3>
  <table class="ex-tbl" id="tbl"><thead><tr><th>Time</th><th>Score</th><th>Then you said</th><th>Label</th></tr></thead>
  <tbody>{% for t in times %}<tr><td class="nw">Fri, Dec 4 · {{ t }}</td><td>87%</td><td class="tx">{{ transcript }}</td>
    <td><button type="button" class="hst-btn ghost">True wake</button></td></tr>{% endfor %}</tbody></table></div>
<div class="hst-card"><h3>General</h3>
  <div class="hst-row"><div class="lbl"><b>Enabled</b><small>Turn the feature on.</small></div>
    <div class="ctl"><label class="hst-tog"><input type="checkbox" name="on" aria-label="Enabled"><span></span></label></div></div>
  <div class="hst-row"><div class="lbl"><b>Timeout</b></div>
    <div class="ctl"><input class="hst-in num" type="number" name="n" value="5" aria-label="Timeout">
      <span class="hst-unit">s</span><button type="button" class="hst-reset">Reset</button></div></div>
  <div class="hst-row"><div class="lbl"><b>Name</b></div>
    <div class="ctl"><input class="hst-in txt" name="t" value="Lodge" aria-label="Name"></div></div>
  <div class="hst-row"><div class="lbl"><b>Time</b></div>
    <div class="ctl"><input class="hst-in time" type="time" name="at" value="03:00" aria-label="Time"></div></div>
  <div class="hst-row"><div class="lbl"><b>Mode</b></div>
    <div class="ctl"><select class="hst-in" name="m" aria-label="Mode"><option>Auto</option><option>Manual</option></select></div></div>
  <div class="hst-row multi"><div class="lbl"><b>Rooms</b></div>
    <div class="hst-picks"><label class="hst-pick"><input type="checkbox" name="r" value="a">Living room</label>
      <label class="hst-pick"><input type="checkbox" name="r" value="b">Loft</label></div></div>
  <div class="hst-row"><div class="lbl"><b>Buttons</b></div><div class="ctl">
    <button type="button" class="hst-btn" id="btn-on">Test</button>
    <button type="button" class="hst-btn" id="btn-off" disabled>Test</button>
    <button type="button" class="hst-btn ghost" id="ghost-on">Refresh</button>
    <button type="button" class="hst-btn ghost" id="ghost-off" disabled>Refresh</button>
    <a class="hst-btn ghost" id="aria-off" href="#older" aria-disabled="true" tabindex="-1">Older</a>
    <button type="button" class="hst-btn ghost" id="icon-on"><i class="fas fa-download" aria-hidden="true"></i> Download</button>
    <button type="button" class="hst-btn ghost" id="icon-off" disabled><i class="fas fa-download" aria-hidden="true"></i> Download</button></div></div>
  <div class="hst-row"><div class="lbl"><b>Connector</b><small>A label built from data.</small></div>
    <div class="ctl"><a class="hst-btn ghost wrap" id="long-row" href="#connect">Connect {{ long_name }} ›</a></div></div>
</div>
<div class="hst-card"><h3>Apps</h3>
  <div class="hst-app"><div class="ph">V</div><div class="lbl"><b>Voice</b><small>0.3.0</small></div><a href="#manage">Manage</a></div></div>
<div class="hst-head" id="long-head"><div class="act"><a class="hst-btn ghost wrap" id="long-act" href="#connect">Connect {{ long_name }} ›</a>
  <button type="button" class="hst-btn" disabled>Connect it first</button></div></div>
</form>
{% endblock %}"""

PAGES = {
    "form": (PAGE.replace("@@WIDE@@", ""), {}),
    "wide": (PAGE.replace("@@WIDE@@", "{% block hst_main_class %} hst-wide{% endblock %}"), {}),
    "blank": (sh.BLANK, {}),
}
# A 64-character appliance name, as the hub's "Connect <name> ›" shows it (#100 review).
LONG_NAME = "Rheem ProTerra hybrid heat pump water heater, upstairs plant rm."
CTX = {"times": [f"{h}:{m:02d} PM" for h in range(1, 9) for m in (5, 35)], "transcript": TRANSCRIPT, "long_name": LONG_NAME}

# In the hub's iframe an app page has no scrollbar (the frame is as tall as the page).
NO_SCROLLBAR = "html, body { scrollbar-width: none; } ::-webkit-scrollbar { display: none; }"

# The relative luminance contrast of two CSS colours, the first composited over
# the second when it is translucent.
CONTRAST = """
const rgba = (s) => { const m = s.match(/rgba?\\(([^)]+)\\)/); if (!m) return null;
    const p = m[1].split(/[ ,\\/]+/).filter(Boolean).map(Number); return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1]; };
const over = (f, b) => [0, 1, 2].map(i => f[i] * f[3] + b[i] * (1 - f[3])).concat([1]);
const lum = (c) => { const l = c.slice(0, 3).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
    return .2126 * l[0] + .7152 * l[1] + .0722 * l[2]; };
const contrast = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + .05) / (Math.min(x, y) + .05); };
"""


BUTTON = re.compile(r"""<(a|button)\b((?:"[^"]*"|'[^']*'|[^'">])*)>(.*?)</\1\s*>""", re.S | re.I)
CLASS_ATTR = re.compile(r"""\bclass\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+)""", re.I)


def labels_without_wrap(text):
    """Line numbers of .hst-btn elements whose label holds a {{ value }} and that
    aren't .wrap (the hub's test_settings_width.py has the same scan)."""
    found = []
    for m in BUTTON.finditer(text):
        cls = CLASS_ATTR.search(m.group(2))
        classes = cls.group(1).strip("\"'").split() if cls else []
        if "hst-btn" in classes and "wrap" not in classes and "{{" in re.sub(r"<[^>]*>", "", m.group(3)):
            found.append(text.count("\n", 0, m.start()) + 1)
    return found


def render(pages):
    out = subprocess.run([sys.executable, "-c", sh.RENDER, str(sh.RUNTIME / "templates")],
                         input=json.dumps({k: (src, {**CTX, **ctx}) for k, (src, ctx) in pages.items()}),
                         capture_output=True, text=True, timeout=120)
    if out.returncode:
        raise RuntimeError(f"rendering the fixture pages failed:\n{out.stderr}")
    return {k: re.sub(r'\s(?:integrity|crossorigin)="[^"]*"', "", html) for k, html in json.loads(out.stdout).items()}


class StaticTests(unittest.TestCase):
    def test_button_labels_never_wrap(self):
        self.assertRegex(LAYOUT, r"\.hst-btn\s*\{[^}]*white-space:\s*nowrap")
        self.assertRegex(LAYOUT, r"\.hst-head:has\(> div:first-child:not\(\.act\)\)\s*\{\s*flex-wrap:\s*wrap")
        self.assertRegex(LAYOUT, r"\.hst-head \.act\s*\{[^}]*flex-wrap:\s*wrap")

    def test_a_label_built_from_data_wraps(self):
        # #100 review: every .hst-btn nowrap ran "Connect <appliance name> ›"
        # 609 px wide in a 342 px column. Fixed labels stay on one line, capped
        # at the column; a label built from data carries .wrap.
        self.assertRegex(LAYOUT, r"\.hst-btn\s*\{[^}]*white-space:\s*nowrap;\s*max-width:\s*100%")
        rule = re.search(r"\.hst-btn\.wrap\s*\{([^}]*)\}", LAYOUT)
        self.assertIsNotNone(rule)
        for decl in ("white-space: normal", "overflow-wrap: anywhere", "height: auto", "min-height: 48px"):
            self.assertIn(decl, rule.group(1))
        found = [f"{p.relative_to(sh.RUNTIME)}:{n}" for p in sorted((sh.RUNTIME / "templates").rglob("*.html"))
                 for n in labels_without_wrap(p.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])

    def test_the_label_scan_finds_a_data_label(self):
        self.assertEqual(labels_without_wrap('<a class="hst-btn ghost" href="x">Connect {{ appliance.name }} ›</a>'), [1])
        self.assertEqual(labels_without_wrap('<p>\n<button\n class="x hst-btn">To {{ n|default:"a" }}</button>'), [2])
        self.assertEqual(labels_without_wrap('<a class="hst-btn ghost wrap">Connect {{ appliance.name }}</a>'), [])
        self.assertEqual(labels_without_wrap('<a class="hst-btn" title="{{ a.name }}">Open</a>'), [])
        self.assertEqual(labels_without_wrap('<a class="link">{{ a.name }}</a>'), [])
        self.assertEqual(labels_without_wrap(PAGE), [])

    def test_rows_wrap_rather_than_overflow_the_card(self):
        self.assertRegex(LAYOUT, r"\.hst-row\s*\{[^}]*flex-wrap:\s*wrap")
        self.assertRegex(LAYOUT, r"\.hst-row \.ctl\s*\{[^}]*flex-wrap:\s*wrap[^}]*max-width:\s*100%")

    def test_the_layout_has_the_wide_hook(self):
        self.assertIn('<main class="hst-main{% block hst_main_class %}{% endblock %}">', LAYOUT)
        self.assertRegex(LAYOUT, r"\.hst-main\s*\{[^}]*max-width:\s*900px")
        self.assertRegex(LAYOUT, r"\.hst-main\.hst-wide\s*\{\s*max-width:\s*1864px")

    def test_controls_are_48_px_in_the_stylesheets(self):
        # The browser tests measure them; this catches a regression without a browser.
        for sheet, selector in ((LAYOUT, r"\.hst-btn"), (LAYOUT, r"\.hst-in"), (LAYOUT, r"\.hst-tog"),
                                (BASE_CSS, r"\.hub-ava"), (BASE_CSS, r"\.feedback-button"),
                                (BASE_CSS, r"\.navbar \.nav-link\.nav-ghost"), (BASE_CSS, r"\.navhub-home"),
                                (BASE_CSS, r"\.navbar-toggle-btn")):
            body = re.search(r"(?m)^\s*" + selector + r"\s*\{([^}]*)\}", sheet)
            self.assertIsNotNone(body, selector)
            sizes = [int(n) for n in re.findall(r"(?<![\w-])(?:min-)?height:\s*(\d+)px", body.group(1))]
            self.assertTrue(sizes and min(sizes) >= 48, f"{selector}: {sizes}")
        self.assertIn("min-height:48px;min-width:48px;", EMBED_JS)

    def test_disabled_is_not_just_faded(self):
        rule = re.search(r"\.hst-btn:disabled[^{]*\{([^}]*)\}", LAYOUT)
        self.assertIsNotNone(rule)
        self.assertNotIn("opacity", rule.group(1))


class _Page(sh._Browser):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pages = {**cls.pages, **render(PAGES)}

    def show(self, name, width, height):
        self.page.set_viewport_size({"width": width, "height": height})
        self.open(name)
        self.page.add_style_tag(content=NO_SCROLLBAR)
        self.frames(2)

    def rect(self, selector):
        return self.js("const r = document.querySelector(arguments[0]).getBoundingClientRect();"
                       "return {left: r.left, right: r.right, width: r.width, top: r.top, height: r.height,"
                       " vw: document.documentElement.clientWidth}", selector)


class SettingsWidthTests(_Page):
    """UI rule 45 and the #100 acceptance criteria."""

    def test_wide_page_fills_the_wall_display(self):
        self.show("wide", 1920, 1080)
        self.assertIn('class="hst-main hst-wide"', self.pages["wide"])
        main = self.rect(".hst-main")
        self.assertGreaterEqual(main["width"], 1856, main)
        self.assertLessEqual(main["vw"] - main["right"], 28, main)

    def test_form_page_stays_at_900(self):
        self.show("form", 1920, 1080)
        self.assertIn('class="hst-main"', self.pages["form"])
        main = self.rect(".hst-main")
        self.assertEqual(round(main["width"]), 900, main)

    def test_wide_stops_at_1864_and_keeps_the_left_edge(self):
        for width in (1920, 2560):
            with self.subTest(width=width):
                self.show("form", width, 1200)
                form = self.rect(".hst-main")
                self.show("wide", width, 1200)
                wide = self.rect(".hst-main")
                self.assertLessEqual(wide["width"], 1864, wide)
                self.assertEqual(wide["left"], form["left"], "left-aligned, never centred")
                if width == 2560:
                    self.assertEqual(round(wide["width"]), 1864, wide)

    def test_running_text_on_a_wide_page_stays_at_900(self):
        self.show("wide", 1920, 1080)
        for selector in ("#lead", "#note"):
            self.assertLessEqual(self.rect(selector)["width"], 900, selector)
        self.assertGreater(self.rect(".hst-card")["width"], 1800, "the cards widen")

    def test_the_table_gets_the_room(self):
        self.show("form", 1920, 1080)
        narrow = self.rect("#tbl td.tx")["width"]
        self.show("wide", 1920, 1080)
        wide = self.rect("#tbl td.tx")["width"]
        self.assertGreaterEqual(wide, 300)
        self.assertGreater(wide, narrow + 300)

    def test_phones_and_narrow_screens_look_the_same_either_way(self):
        for width, height in ((390, 844), (700, 1000), (760, 1000)):
            with self.subTest(size=(width, height)):
                got = {}
                for name in ("form", "wide"):
                    self.show(name, width, height)
                    got[name] = (self.rect(".hst-main"), self.rect("#tbl"))
                self.assertEqual(got["form"], got["wide"])

    def test_no_sideways_scroll_on_a_wide_page_at_any_width(self):
        for width in (601, 760, 761, 1024, 1280, 1440, 1680, 1920):
            with self.subTest(width=width):
                self.show("wide", width, 1080)
                self.assertLessEqual(self.js("return document.documentElement.scrollWidth"), width)
                main = self.rect(".hst-main")
                self.assertLessEqual(main["right"], width, main)
                self.assertEqual(self.js(CLIPPED), [])


# The header's title block, its actions and every button label on the page.
HEADER = """
const head = document.querySelector('.hst-head'), block = head.firstElementChild, act = head.querySelector('.act');
const box = (e) => { const r = e.getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width}; };
const wrapped = [];
for (const b of document.querySelectorAll('.hst-btn')) {
    if (!b.checkVisibility() || b.classList.contains('wrap')) continue;  // .wrap labels may wrap
    // The label's text lines (an icon's own box sits at its own height, so it doesn't count).
    const tops = new Set(), walk = document.createTreeWalker(b, NodeFilter.SHOW_TEXT);
    for (let t; (t = walk.nextNode());) {
        if (!t.textContent.trim()) continue;
        const r = document.createRange(); r.selectNodeContents(t);
        for (const q of r.getClientRects()) if (q.width > 0) tops.add(Math.round(q.top));
    }
    const lines = tops.size;
    if (lines > 1 || b.scrollWidth > b.clientWidth + 1) wrapped.push(`${b.textContent.trim()} (${lines} lines)`);
}
const main = document.querySelector('.hst-main');
return {head: box(head), block: box(block), act: box(act), p: box(head.querySelector('p')), main: box(main),
        buttons: Array.from(act.querySelectorAll('.hst-btn'), b => b.getBoundingClientRect().height),
        wrapped, overflow: main.scrollWidth - main.clientWidth, page: document.documentElement.scrollWidth - innerWidth};
"""


# Every card's content inside the card (.hst-card hides overflow, so the
# document can't show what it cuts off), and every control inside the column.
CLIPPED = """
const out = [], main = document.querySelector('.hst-main').getBoundingClientRect();
const name = (e) => `${e.tagName.toLowerCase()}${e.id ? '#' + e.id : ''} "${(e.textContent || e.name || '').trim().slice(0, 20)}"`;
const outside = (r, c) => r.left < c.left - 1 || r.right > c.right + 1;
for (const card of document.querySelectorAll('.hst-card')) {
    if (!card.checkVisibility()) continue;
    const c = card.getBoundingClientRect();
    if (card.scrollWidth > card.clientWidth + 1)
        out.push(`card "${(card.querySelector('h3') || card).textContent.trim().slice(0, 20)}": ${card.scrollWidth - card.clientWidth} px hidden`);
    for (const e of card.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea, label, table, td')) {
        if (!e.checkVisibility()) continue;
        const r = e.getBoundingClientRect();
        if (outside(r, c)) out.push(`${name(e)} ${Math.round(r.left)}-${Math.round(r.right)} past the card ${Math.round(c.left)}-${Math.round(c.right)}`);
    }
}
for (const e of document.querySelectorAll('.hst-main a[href], .hst-main button, .hst-main input:not([type=hidden])')) {
    if (!e.checkVisibility()) continue;
    const r = e.getBoundingClientRect();
    if (outside(r, main)) out.push(`${name(e)} past the column`);
}
return out;
"""


class HeaderTests(_Page):
    """The page header (#100 UX review): button labels never wrap; the actions sit
    top-right beside the title, or on their own row below it on a phone."""

    def test_actions_top_right_on_one_line_on_wide_screens(self):
        for name in ("form", "wide"):
            for width, height in ((1920, 1080), (1440, 900)):
                with self.subTest(page=name, size=(width, height)):
                    self.show(name, width, height)
                    got = self.js(HEADER)
                    self.assertEqual(got["wrapped"], [])
                    self.assertLess(got["act"]["top"], got["block"]["bottom"], "beside the title, not below it")
                    self.assertLessEqual(abs(got["act"]["right"] - got["head"]["right"]), 1, "flush right")
                    self.assertLessEqual(got["p"]["width"], 900)

    def test_actions_get_their_own_row_on_a_phone(self):
        for name in ("form", "wide"):
            with self.subTest(page=name):
                self.show(name, 390, 844)
                got = self.js(HEADER)
                self.assertGreaterEqual(got["p"]["width"], 300, got["p"])
                self.assertGreaterEqual(got["act"]["top"], got["p"]["bottom"], "below the paragraph")
                self.assertLessEqual(abs(got["act"]["left"] - got["head"]["left"]), 1, "left-aligned")
                self.assertTrue(got["buttons"] and min(got["buttons"]) >= 48, got["buttons"])
                self.assertEqual(got["wrapped"], [])
                self.assertLessEqual(got["page"], 0, "no sideways scroll")
                self.assertLessEqual(got["overflow"], 0)
                self.assertEqual(self.js(CLIPPED), [])

    def test_no_button_label_wraps_from_601_to_1920(self):
        for name in ("form", "wide"):
            for width in range(601, 1921, 41):
                with self.subTest(page=name, width=width):
                    self.show(name, width, 900)
                    got = self.js(HEADER)
                    self.assertEqual(got["wrapped"], [])
                    self.assertLessEqual(got["overflow"], 0, "nothing overflows .hst-main")
                    self.assertLessEqual(got["page"], 0, "no sideways scroll")
                    self.assertLessEqual(got["act"]["right"], got["head"]["right"] + 1)
                    self.assertEqual(self.js(CLIPPED), [], "a card cuts something off")

    def test_nothing_is_cut_off_on_a_phone(self):
        for name in ("form", "wide"):
            for width, height in ((390, 844), (360, 800), (600, 900)):
                with self.subTest(page=name, size=(width, height)):
                    self.show(name, width, height)
                    self.assertEqual(self.js(CLIPPED), [])


# A .wrap button with a long label from data: its box and its text inside its
# column (and its card, in a row), at least 48 px tall.
DATA_LABEL = """
const out = {}, main = document.querySelector('.hst-main').getBoundingClientRect();
for (const id of ['long-row', 'long-act']) {
    const b = document.getElementById(id), r = b.getBoundingClientRect(), range = document.createRange();
    range.selectNodeContents(b);
    const t = Array.from(range.getClientRects()).filter(q => q.width > 0);
    const box = (b.closest('.hst-card') || b.closest('.hst-main')).getBoundingClientRect();
    out[id] = {btn: [r.left, r.right, r.height], text: [Math.min(...t.map(q => q.left)), Math.max(...t.map(q => q.right))],
               col: [Math.max(main.left, box.left), Math.min(main.right, box.right)],
               lines: new Set(t.map(q => Math.round(q.top))).size, cut: b.scrollWidth - b.clientWidth};
}
out.page = document.documentElement.scrollWidth - innerWidth;
return out;
"""


class DataLabelTests(_Page):
    """#100 review: a label built from data (.wrap) wraps inside its column."""

    def check(self, name, width, height):
        self.show(name, width, height)
        got = self.js(DATA_LABEL)
        self.assertLessEqual(got.pop("page"), 0, "no sideways scroll")
        for id_, d in got.items():
            with self.subTest(button=id_):
                left, right = d["col"]
                self.assertGreaterEqual(d["btn"][0], left - 1, d)
                self.assertLessEqual(d["btn"][1], right + 1, d)
                self.assertGreaterEqual(d["text"][0], d["btn"][0], d)
                self.assertLessEqual(d["text"][1], d["btn"][1], d)
                self.assertLessEqual(d["cut"], 1, d)
                self.assertGreaterEqual(d["btn"][2], 48, d)
        return got

    def test_long_name_stays_in_its_column_on_a_phone_and_the_wall(self):
        self.assertEqual(len(LONG_NAME), 64)
        for name in ("form", "wide"):
            for width, height in ((390, 844), (1920, 1080)):
                with self.subTest(page=name, size=(width, height)):
                    got = self.check(name, width, height)
                    if width == 390:
                        self.assertGreater(got["long-act"]["lines"], 1, "wraps on a phone")

    def test_long_name_sweep(self):
        for width in (360, 601, 761, 1024, 1440):
            with self.subTest(width=width):
                self.check("form", width, 900)


# Every control a person can tap, measured by what takes the tap: a checkbox
# inside a label is tapped through its label.
CONTROLS = """
const SEL = 'a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button]';
const out = [];
for (const e of document.querySelectorAll(SEL)) {
    if (!e.checkVisibility({visibilityProperty: true})) continue;
    const t = (e.matches('input[type=checkbox], input[type=radio]') && e.closest('label')) || e;
    const r = t.getBoundingClientRect();
    if (r.width < 48 || r.height < 48)
        out.push(`${t.tagName.toLowerCase()}.${t.className || e.className} "${(t.textContent || e.name || '').trim().slice(0, 24)}" `
                 + `${Math.round(r.width)}x${Math.round(r.height)}`);
}
return out;
"""


class ControlSizeTests(_Page):
    """UI rule 1: nothing on an SDK settings page is smaller than 48x48."""

    def test_settings_controls_are_at_least_48(self):
        for name in ("form", "wide"):
            for width, height in ((1920, 1080), (1280, 800), (390, 844), (844, 390)):
                with self.subTest(page=name, size=(width, height)):
                    self.show(name, width, height)
                    self.assertGreater(self.js("return document.querySelectorAll('.hst-btn').length"), 5)
                    self.assertEqual(self.js(CONTROLS), [])

    def test_confirm_dialog_buttons_are_at_least_48(self):
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(size=(width, height)):
                self.show("blank", width, height)
                self.js("window.bdh.confirm('Remove this feed?', {ok: 'Remove'})")
                self.frames(2)
                sizes = self.js("return Array.from(document.querySelectorAll('.bdh-dialog button'),"
                                " b => [b.offsetWidth, b.offsetHeight])")
                self.assertEqual(len(sizes), 2)
                for w, h in sizes:
                    self.assertGreaterEqual(min(w, h), 48, sizes)

    def test_link_buttons_centre_their_label(self):
        self.show("form", 1920, 1080)
        got = self.js("const a = document.getElementById('link-btn'), b = a.getBoundingClientRect();"
                      "const r = document.createRange(); r.selectNodeContents(a); const t = r.getBoundingClientRect();"
                      "return [b.top + b.height / 2, t.top + t.height / 2, b.height]")
        self.assertGreaterEqual(got[2], 48)
        self.assertLessEqual(abs(got[0] - got[1]), 2, got)


class DisabledButtonTests(_Page):
    """#95: a disabled .hst-btn looks disabled; an enabled ghost button doesn't."""

    LOOK = CONTRAST + """
const card = rgba(getComputedStyle(document.querySelector('.hst-card')).backgroundColor);
const look = (id) => { const e = document.getElementById(id), cs = getComputedStyle(e);
    const bg = over(rgba(cs.backgroundColor), card), fg = rgba(cs.color);
    const ring = rgba(cs.boxShadow || '') ;
    return {bg: bg.slice(0, 3).map(Math.round), fg: fg.slice(0, 3), opacity: +cs.opacity,
            text: contrast(fg, bg), ring: ring && /inset/.test(cs.boxShadow) ? contrast(over(ring, card), card) : 0}; };
return Object.fromEntries(['btn-on', 'btn-off', 'ghost-on', 'ghost-off', 'save', 'aria-off', 'icon-on', 'icon-off']
    .map(id => [id, look(id)]));
"""

    def looks(self):
        return self.js(self.LOOK)

    def test_disabled_looks_disabled_on_the_wall_display_and_a_phone(self):
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(size=(width, height)):
                self.show("form", width, height)
                got = self.looks()
                on, off, ghost, ghost_off = got["btn-on"], got["btn-off"], got["ghost-on"], got["ghost-off"]
                for d in (off, ghost_off):
                    self.assertEqual(d["opacity"], 1, "not just faded")
                    self.assertGreaterEqual(d["ring"], 3, f"a visible outline (3:1): {d}")
                    self.assertGreaterEqual(d["text"], 3, f"readable: {d}")
                # One disabled look, whatever the variant, and unlike either enabled one.
                self.assertEqual(off, ghost_off)
                for enabled in (on, ghost):
                    self.assertNotEqual(enabled["bg"], off["bg"])
                    self.assertNotEqual(enabled["fg"], off["fg"])
                    self.assertEqual(enabled["ring"], 0)
                # An enabled ghost button reads as enabled: full text colour, not the muted grey.
                self.assertGreaterEqual(ghost["text"], 7, ghost)
                # The Save button starts disabled and looks it; an edit enables it.
                self.assertEqual(got["save"], off)
                self.page.fill("input[name=t]", "Loft")
                self.frames(2)
                self.assertEqual(self.looks()["save"], on)

    def test_disabled_links_and_icon_buttons_look_the_same(self):
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(size=(width, height)):
                self.show("form", width, height)
                got = self.looks()
                self.assertEqual(got["aria-off"], got["btn-off"], "an aria-disabled link")
                self.assertEqual(got["icon-off"], got["btn-off"], "a disabled button with an icon")
                self.assertNotEqual(got["icon-on"]["fg"], got["icon-off"]["fg"])
                icon = self.js("""const b = document.getElementById('icon-off'), i = b.querySelector('i');
                    const r = document.createRange(); r.selectNodeContents(b.lastChild);
                    const t = r.getBoundingClientRect(), k = i.getBoundingClientRect(), o = b.getBoundingClientRect();
                    return {same: getComputedStyle(i).color === getComputedStyle(b).color, opacity: +getComputedStyle(i).opacity,
                            gap: t.left - k.right, mid: [k.top + k.height / 2, t.top + t.height / 2, o.top + o.height / 2]}""")
                self.assertTrue(icon["same"], "the icon greys with the label")
                self.assertEqual(icon["opacity"], 1)
                self.assertTrue(6 <= icon["gap"] <= 10, f"one gap between icon and label, not gap plus a space: {icon}")
                self.assertLessEqual(max(icon["mid"]) - min(icon["mid"]), 2, icon)

    def test_disabled_link_takes_no_tap(self):
        self.show("form", 1920, 1080)
        self.page.click("#aria-off", force=True)
        self.frames(2)
        self.assertNotIn("#older", self.page.url)
        self.assertEqual(self.js("return getComputedStyle(document.getElementById('aria-off')).pointerEvents"), "none")

    def test_hover_does_not_light_up_a_disabled_button(self):
        self.show("form", 1920, 1080)
        before = self.looks()["ghost-off"]
        self.page.hover("#ghost-off")
        self.frames(2)
        self.assertEqual(self.looks()["ghost-off"], before)


class ToggleTests(_Page):
    """The switch draws 58x34; its whole 58x48 box takes the tap."""

    def test_the_whole_box_takes_the_tap(self):
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(size=(width, height)):
                self.show("form", width, height)
                self.js("document.querySelector('.hst-tog').scrollIntoView({block: 'center'})")
                self.frames(2)
                box = self.rect(".hst-tog")
                self.assertGreaterEqual(min(box["width"], box["height"]), 48, box)
                # Corners and edges of the box, outside the drawn switch.
                spots = [(box["left"] + 2, box["top"] + 2), (box["right"] - 2, box["top"] + 2),
                         (box["left"] + 2, box["top"] + box["height"] - 2), (box["left"] + box["width"] / 2, box["top"] + 1)]
                for x, y in spots:
                    self.assertEqual(self.js("const e = document.elementFromPoint(arguments[0], arguments[1]);"
                                             "return e && e.name", x, y), "on", (x, y))
                    before = self.js("return document.querySelector('input[name=on]').checked")
                    self.page.mouse.click(x, y)
                    self.frames(1)
                    self.assertNotEqual(self.js("return document.querySelector('input[name=on]').checked"), before, (x, y))


if __name__ == "__main__":
    unittest.main()
