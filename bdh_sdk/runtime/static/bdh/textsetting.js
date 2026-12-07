/* "text" settings: one paragraph of plain text with a character counter.
 * The hub's Settings page loads this for Setting(type=TEXT) rows. The
 * cleaning rules are bdh_sdk.settings.normalize_text's (steps 1-4); both are
 * checked against bdh_sdk/text_vectors.json. The server is the authority:
 * this only shows the admin, before saving, what will be stored.
 *
 *   <textarea id="f" name="k" data-bdh-text data-max-length="300" rows="3"></textarea>
 *   <div data-bdh-text-count="f" aria-hidden="true">0 / 300</div>
 *   <div data-bdh-text-live="f" class="visually-hidden" aria-live="polite"></div>
 *   <div data-bdh-text-breaks="f" hidden>Line breaks became spaces. ...</div>
 *
 * The counter reads "N / MAX" and "N / MAX · K too many" over the limit, and
 * carries data-band="ok|near|over" (near from 90 % of MAX) for styling. The
 * live region speaks only when the band changes, never on each keystroke.
 *
 * Enter adds nothing: the keydown is cancelled (unless an IME is composing,
 * when Enter confirms the word), and so is a beforeinput insertLineBreak or
 * insertParagraph. An on-screen keyboard must therefore dispatch a cancelable
 * keydown Enter on the textarea first and change nothing when it is
 * cancelled (the hub's keyboard.js does). Any line break that still arrives
 * (a paste, a drop, a keyboard that doesn't ask) becomes a space at once and
 * shows the breaks note until the page reloads. A lone surrogate becomes
 * U+FFFD, as the form would send it.
 *
 * The field grows to fit its text, under either box-sizing. A field that
 * isn't rendered (display:none, a closed <details>, a hidden tab) is left
 * alone and sized when it is shown or focused.
 *
 * window.bdh.textSetting.clean(s)   the cleaned text (no length check), or
 *                                   null for malformed text (a lone surrogate)
 * window.bdh.textSetting.length(s)  its length in code points
 * window.bdh.textSetting.init(root) wires every [data-bdh-text] under root
 *                                   (document on load); safe to call twice.
 */
(function () {
  'use strict';

  // Step 2: these become spaces.
  var BREAKS = '\r\n\t\u000b\f\u0085\u2028\u2029';
  // Step 3 (besides C0/C1 controls): bidi controls, removed.
  var BIDI = '\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c';
  // Step 4: Python's str.isspace() outside the controls removed in step 3.
  var SPACES = ' \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a' +
    '\u202f\u205f\u3000';

  function isControl(c) {
    var n = c.charCodeAt(0);
    return n <= 0x1f || (n >= 0x7f && n <= 0x9f);
  }

  // s with each lone surrogate replaced by the string by, or null when by
  // is null and there is one (step 1).
  function surrogates(s, by) {
    var out = '', i, a, b;
    for (i = 0; i < s.length; i++) {
      a = s.charCodeAt(i);
      if (a >= 0xd800 && a <= 0xdbff) {
        b = i + 1 < s.length ? s.charCodeAt(i + 1) : 0;
        if (b >= 0xdc00 && b <= 0xdfff) { out += s.charAt(i) + s.charAt(i + 1); i++; continue; }
        if (by === null) return null;
        out += by;
      } else if (a >= 0xdc00 && a <= 0xdfff) {
        if (by === null) return null;
        out += by;
      } else {
        out += s.charAt(i);
      }
    }
    return out;
  }

  function clean(s) {
    var out = '', space = false, i, c;
    s = String(s);
    if (surrogates(s, null) === null) return null;
    for (i = 0; i < s.length; i++) {
      c = s.charAt(i);
      if (BREAKS.indexOf(c) >= 0) c = ' ';
      else if (BIDI.indexOf(c) >= 0 || isControl(c)) continue;
      if (SPACES.indexOf(c) >= 0) { space = true; continue; }
      if (space && out) out += ' ';
      space = false;
      out += c;
    }
    return out;
  }

  // Code points, as Python's len(): a surrogate pair is one.
  function length(s) {
    var n = 0, i, a, b;
    for (i = 0; i < s.length; i++) {
      a = s.charCodeAt(i);
      if (a >= 0xd800 && a <= 0xdbff && i + 1 < s.length) {
        b = s.charCodeAt(i + 1);
        if (b >= 0xdc00 && b <= 0xdfff) i++;
      }
      n++;
    }
    return n;
  }

  function hasBreak(s) {
    for (var i = 0; i < s.length; i++) if (BREAKS.indexOf(s.charAt(i)) >= 0) return true;
    return false;
  }

  function toSpaces(s) {
    var out = '', i, c;
    for (i = 0; i < s.length; i++) {
      c = s.charAt(i);
      out += BREAKS.indexOf(c) >= 0 ? ' ' : c;
    }
    return out;
  }

  function band(n, max) {
    if (n > max) return 'over';
    return n >= Math.ceil(max * 0.9) ? 'near' : 'ok';
  }

  function plural(n, word) {
    return n + ' ' + word + (n === 1 ? '' : 's');
  }

  function find(attr, id) {
    return id ? document.querySelector('[' + attr + '="' + id + '"]') : null;
  }

  function rendered(el) {
    return el.getClientRects().length > 0;
  }

  // Height to fit the text. scrollHeight is content + padding; the height
  // property is that plus the border under border-box, minus the padding
  // under content-box.
  function grow(el) {
    if (!rendered(el)) return;
    el.style.height = 'auto';
    var cs = window.getComputedStyle(el);
    var h = el.scrollHeight;
    if (cs.boxSizing === 'border-box') {
      h += parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth);
    } else {
      h -= parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
    }
    el.style.height = h + 'px';
  }

  function update(el, announce) {
    var max = parseInt(el.getAttribute('data-max-length'), 10);
    var n = length(clean(surrogates(el.value, '\ufffd')));
    var b = band(n, max);
    var count = find('data-bdh-text-count', el.id);
    if (count) {
      count.textContent = n + ' / ' + max + (b === 'over' ? ' \u00b7 ' + (n - max) + ' too many' : '');
      count.setAttribute('data-band', b);
    }
    var live = find('data-bdh-text-live', el.id);
    if (announce && live && b !== el._bdhBand) {
      live.textContent = b === 'over' ? plural(n - max, 'character') + ' too many.'
        : b === 'near' ? plural(max - n, 'character') + ' left.'
        : 'Under ' + max + ' characters.';
    }
    el._bdhBand = b;
    grow(el);
  }

  function setValue(el, v) {
    var pos = el.selectionStart;
    el.value = v;
    try { el.setSelectionRange(pos, pos); } catch (err) { /* not focusable */ }
  }

  function onInput(e) {
    var el = e.target, v = el.value, fixed = surrogates(v, '\ufffd');
    if (hasBreak(fixed)) {
      fixed = toSpaces(fixed);
      var note = find('data-bdh-text-breaks', el.id);
      if (note) note.hidden = false;
    }
    if (fixed !== v) setValue(el, fixed);
    update(el, true);
  }

  function composing(e) {
    return e.isComposing || e.keyCode === 229;
  }

  function onKey(e) {
    if (composing(e)) return;
    if (e.key === 'Enter' || e.keyCode === 13) e.preventDefault();
  }

  function onBeforeInput(e) {
    if (composing(e)) return;
    if (e.inputType === 'insertLineBreak' || e.inputType === 'insertParagraph') e.preventDefault();
  }

  function onFocus(e) {
    grow(e.target);
  }

  var seen = window.IntersectionObserver ? new window.IntersectionObserver(function (entries) {
    for (var i = 0; i < entries.length; i++) if (entries[i].isIntersecting) grow(entries[i].target);
  }) : null;

  function init(root) {
    var els = (root || document).querySelectorAll('textarea[data-bdh-text]');
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el._bdhText) { update(el, false); continue; }
      el._bdhText = true;
      el.addEventListener('input', onInput);
      el.addEventListener('keydown', onKey);
      el.addEventListener('beforeinput', onBeforeInput);
      el.addEventListener('focus', onFocus);
      if (seen) seen.observe(el);
      update(el, false);
    }
  }

  var bdh = window.bdh = window.bdh || {};
  bdh.textSetting = { clean: clean, length: length, init: init };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { init(document); });
  } else {
    init(document);
  }
  window.addEventListener('resize', function () {
    var els = document.querySelectorAll('textarea[data-bdh-text]');
    for (var i = 0; i < els.length; i++) grow(els[i]);
  });
}());
