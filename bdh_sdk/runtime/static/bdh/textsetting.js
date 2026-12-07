/* "text" settings: one paragraph of plain text with a character counter.
 * The hub's Settings page loads this for Setting(type=TEXT) rows. The
 * cleaning rules are bdh_sdk.settings.normalize_text's (steps 2-4); both are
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
 * Enter adds nothing; pasted line breaks become spaces at once and show the
 * breaks note until the page reloads. The field grows to fit its text.
 *
 * window.bdh.textSetting.clean(s)   the cleaned text (no length check)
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

  function clean(s) {
    var out = '', space = false, i, c;
    s = String(s);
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

  // Code points, as Python's len(): a surrogate pair is one, a lone surrogate one.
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

  function grow(el) {
    el.style.height = 'auto';
    var cs = window.getComputedStyle(el);
    var border = parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth);
    el.style.height = (el.scrollHeight + border) + 'px';
  }

  function update(el, announce) {
    var max = parseInt(el.getAttribute('data-max-length'), 10);
    var n = length(clean(el.value));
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

  // The value with one "\n" (or "\r\n") inserted somewhere, i.e. Enter on the
  // hub's on-screen keyboard: undo it.
  function isEnter(prev, now) {
    var d = now.length - prev.length, i = 0;
    if (d !== 1 && d !== 2) return false;
    while (i < prev.length && prev.charAt(i) === now.charAt(i)) i++;
    var ins = now.substr(i, d);
    return (ins === '\n' || ins === '\r\n') && now.slice(i + d) === prev.slice(i);
  }

  function onInput(e) {
    var el = e.target, v = el.value;
    if (hasBreak(v)) {
      var pos = el.selectionStart;
      if (isEnter(el._bdhPrev || '', v)) {
        el.value = el._bdhPrev || '';
        try { el.setSelectionRange(pos - 1, pos - 1); } catch (err) { /* not focusable */ }
      } else {
        el.value = toSpaces(v);
        try { el.setSelectionRange(pos, pos); } catch (err) { /* not focusable */ }
        var note = find('data-bdh-text-breaks', el.id);
        if (note) note.hidden = false;
      }
    }
    el._bdhPrev = el.value;
    update(el, true);
  }

  function onKey(e) {
    if (e.key === 'Enter' || e.keyCode === 13) e.preventDefault();
  }

  function init(root) {
    var els = (root || document).querySelectorAll('textarea[data-bdh-text]');
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el._bdhText) { update(el, false); continue; }
      el._bdhText = true;
      el._bdhPrev = el.value;
      el.addEventListener('input', onInput);
      el.addEventListener('keydown', onKey);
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
