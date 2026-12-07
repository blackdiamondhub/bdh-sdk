/* Press-and-hold button for actions with a real-world effect or a cost
 * (feed the cat, unlock a door, place an order) and admin removals.
 * Loaded by the runtime base.html after embed.js. See the README, "Hold buttons".
 *
 *   <button type="button" class="bdh-hold" data-bdh-hold
 *           data-hold-variant="bar|round|compact"   (default bar)
 *           data-hold-ms="3000"                     (default 3000; compact 1500)
 *           data-hold-pending="Sending"             (label while the app works)
 *           data-hold-tone="danger">                (removals)
 *       <span class="lbl">Feed 2 portions</span><span class="sub">0.2 cup</span>
 *   </button>
 *
 * Round: <div class="bdh-hold-round"><button ... data-hold-variant="round" aria-label="Unlock front door">
 *        <svg>glyph</svg></button><span class="lbl">Front door</span></div>
 *
 * Only <button> elements hold. Write type="button" in the markup (the script
 * also forces it) so a tap or Enter can never submit a form; a form-posting
 * action does its own fetch in the bound function. Holding the primary pointer (touch, mouse, pen) or
 * Space/Enter for the duration fires `bdh:hold` once and puts the button in
 * data-hold="pending" until the app reports a result. Letting go early,
 * sliding off (16 px slop), losing the pointer, the button being removed,
 * hidden or disabled, the page hiding or the window losing focus cancels
 * (`bdh:holdcancel`) and the fill drains back; a quick tap also nudges the
 * button. There is no click action and no visible instruction.
 *
 * window.bdh.hold(el, fn)                 bind fn(el, detail) as the button's action (one per
 *                                         button; a second call replaces it, null unbinds).
 *                                         fn returns 'ok'|'maybe'|'err'|'idle',
 *                                         {state, label, sub, ...} or a Promise of either.
 *                                         Anything else, a throw or a rejection shows 'maybe';
 *                                         a rejection may only carry {state: 'err'|'maybe'}.
 * window.bdh.hold.state(el, state, opts)  state: idle|pending|ok|maybe|err;
 *                                         opts: label, sub, reset (ms, 0 = stay), toast
 * window.bdh.hold.label(el, label, sub)   change the idle label (kept through pending/results;
 *                                         cancels a hold in progress)
 * window.bdh.hold.cancel([el])            cancel a hold in progress (all when no el)
 *
 * ES5 and conservative CSS: the kiosk is an Android 9 WebView.
 */
(function () {
    'use strict';
    var bdh = window.bdh = window.bdh || {};
    if (bdh.hold) return;

    var SLOP_PX = 16, TAP_MS = 600, TAP_MIN = 0.12, NUDGE_MS = 400, OK_RESET_MS = 5000, LIVE_MS = 50;
    var DEFAULT_MS = 3000, COMPACT_MS = 1500, MIN_MS = 300;
    var RING_C = 289.03; // 2 * PI * 46, the ring circle's circumference in its viewBox
    var STATES = {idle: 1, holding: 1, pending: 1, ok: 1, maybe: 1, err: 1};
    var RESULTS = {ok: 1, maybe: 1, err: 1};
    var OUTCOMES = {idle: 1, ok: 1, maybe: 1, err: 1};
    var LABELS = {pending: 'Sending', ok: 'Done', maybe: 'No reply', err: 'Failed'};
    var TOAST_LEVEL = {ok: 'success', maybe: 'warning', err: 'error', pending: 'info'};
    var ICONS = {
        pending: '<circle cx="12" cy="12" r="9" opacity=".3"/><path d="M12 3a9 9 0 0 1 9 9"/>',
        ok: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
        maybe: '<path d="M12 5v9.5"/><path d="M12 19v.01"/>',
        err: '<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>'
    };
    var HINT_ID = 'bdh-hold-hint';
    var REJECTED = {maybe: 1, err: 1};
    function has(map, key) { return typeof key === 'string' && Object.prototype.hasOwnProperty.call(map, key); }
    var active = [];

    function now() { return window.performance && performance.now ? performance.now() : Date.now(); }
    function warn(msg) { if (window.console && console.warn) console.warn('bdh.hold: ' + msg); }
    function esc(s) { var d = document.createElement('span'); d.textContent = s; return d.innerHTML; }
    function byRef(el) { return typeof el === 'string' ? document.querySelector(el) : el; }

    function iconHTML(state) {
        return '<svg class="bdh-hold-ico bdh-hold-ico-' + state + '" viewBox="0 0 24 24" aria-hidden="true" ' +
            'focusable="false" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" ' +
            'stroke-linejoin="round">' + (has(ICONS, state) ? ICONS[state] : '') + '</svg>';
    }

    function variant(el) {
        var v = el.getAttribute('data-hold-variant');
        return v === 'round' || v === 'compact' ? v : 'bar';
    }

    function holdMs(el) {
        var ms = parseInt(el.getAttribute('data-hold-ms'), 10);
        if (isNaN(ms)) return variant(el) === 'compact' ? COMPACT_MS : DEFAULT_MS;
        return Math.max(MIN_MS, ms);
    }

    // One polite status line for results and a shared, hidden "Press and hold"
    // description, both created up front so the first update is announced.
    var live = null, liveTimer = 0;
    function ensureLive() {
        if (live || !document.body) return live;
        var box = document.createElement('div');
        box.className = 'bdh-hold-live';
        box.innerHTML = '<span id="' + HINT_ID + '">Press and hold</span>';
        live = document.createElement('span');
        live.setAttribute('role', 'status');
        live.setAttribute('aria-live', 'polite');
        box.appendChild(live);
        document.body.appendChild(box);
        return live;
    }
    // The latest call wins: a vetoed or quickly replaced state is never read
    // out. Clearing (text null) only drops what the same button queued, so one
    // button going idle can't swallow another button's result.
    var liveFrom = null;
    function announce(text, el) {
        if (!text) {
            if (liveTimer && liveFrom === el) { clearTimeout(liveTimer); liveTimer = 0; liveFrom = null; }
            return;
        }
        if (!ensureLive()) return;
        clearTimeout(liveTimer);
        liveFrom = el;
        live.textContent = '';
        liveTimer = setTimeout(function () { liveTimer = 0; liveFrom = null; live.textContent = text; }, LIVE_MS);
    }

    function setup(el, r) {
        if (el.tagName !== 'BUTTON') {
            r.bad = true;
            warn('data-bdh-hold needs a <button>; this ' + el.tagName.toLowerCase() + ' will not hold');
            return;
        }
        if ((el.getAttribute('type') || '').toLowerCase() !== 'button') {
            if (el.form) warn('hold button set to type="button"; write it in the markup, and post from the bound function');
            el.setAttribute('type', 'button');
        }
        // A fresh record starts idle, even if the markup was cloned from a live button.
        el.setAttribute('data-hold', 'idle');
        el.removeAttribute('aria-busy');
        el.classList.remove('bdh-hold-nudge');
        if (!el.classList.contains('bdh-hold')) el.classList.add('bdh-hold');
        ensureLive();
        var desc = el.getAttribute('aria-describedby') || '';
        if ((' ' + desc + ' ').indexOf(' ' + HINT_ID + ' ') < 0) {
            el.setAttribute('aria-describedby', desc ? desc + ' ' + HINT_ID : HINT_ID);
        }
        if (variant(el) === 'round') {
            if (!el.querySelector('.bdh-hold-ring')) {
                el.insertAdjacentHTML('afterbegin',
                    '<svg class="bdh-hold-ring" viewBox="0 0 100 100" aria-hidden="true" focusable="false">' +
                    '<circle class="bdh-hold-trk" cx="50" cy="50" r="46"/>' +
                    '<circle class="bdh-hold-prg" cx="50" cy="50" r="46"/></svg>');
            }
        } else if (!el.querySelector('.bdh-hold-fill')) {
            el.insertAdjacentHTML('afterbegin', '<span class="bdh-hold-fill" aria-hidden="true"></span>');
        }
    }

    function rec(el) {
        if (!el._bdhHold) {
            el._bdhHold = {el: el, timer: 0, t0: 0, ms: DEFAULT_MS, source: '', pointer: null, key: null,
                           saved: null, resetTimer: 0, nudgeTimer: 0, gen: 0, op: 0, fn: null,
                           bad: false};
            setup(el, el._bdhHold);
        }
        return el._bdhHold;
    }

    function upgrade(root) {
        if (!root || !root.querySelectorAll) return;
        if (root.matches && root.matches('[data-bdh-hold]')) rec(root);
        var list = root.querySelectorAll('[data-bdh-hold]');
        for (var i = 0; i < list.length; i++) rec(list[i]);
    }

    function holdFrom(node) {
        return node && node.closest ? node.closest('[data-bdh-hold]') : null;
    }

    // The round variant's label sits outside the button, in .bdh-hold-round.
    function host(el) {
        if (variant(el) !== 'round') return el;
        var p = el.parentNode;
        return p && p.classList && p.classList.contains('bdh-hold-round') ? p : null;
    }

    // Can this button act right now? Checked before a hold starts, while it
    // runs (DOM changes) and again at the moment it completes.
    function eligible(el) {
        if (!document.documentElement.contains(el) || !el.hasAttribute('data-bdh-hold')) return false;
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
        if (el.matches(':disabled')) return false; // a disabled <fieldset> ancestor
        if (el.closest('[hidden],[inert],[aria-disabled="true"]')) return false;
        if (!el.getClientRects().length) return false; // display:none here or above
        var cs = window.getComputedStyle(el);
        if (cs.visibility !== 'visible') return false; // visibility:hidden/collapse here or above
        return !document.hidden;
    }

    function fire(el, type, detail) {
        var ev;
        try {
            ev = new CustomEvent(type, {bubbles: true, cancelable: true, detail: detail || {}});
        } catch (e) {
            ev = document.createEvent('CustomEvent');
            ev.initCustomEvent(type, true, true, detail || {});
        }
        return el.dispatchEvent(ev);
    }

    // Progress shown without animation (p 0..1), then handed back to the CSS,
    // which animates from there: up to 1 while holding, down to 0 (the drain)
    // otherwise.
    function freeze(el, p) {
        var fill = el.querySelector('.bdh-hold-fill');
        var prg = el.querySelector('.bdh-hold-prg');
        if (fill) { fill.style.transition = 'none'; fill.style.transform = 'scaleX(' + p + ')'; }
        if (prg) { prg.style.transition = 'none'; prg.style.strokeDashoffset = String(RING_C * (1 - p)); }
        void el.offsetWidth;
    }
    function unfreeze(el) {
        var fill = el.querySelector('.bdh-hold-fill');
        var prg = el.querySelector('.bdh-hold-prg');
        if (fill) { fill.style.transition = ''; fill.style.transform = ''; }
        if (prg) { prg.style.transition = ''; prg.style.strokeDashoffset = ''; }
    }

    // Only aria-busy is ours; aria-disabled always belongs to the app.
    function mark(el, state) {
        el.setAttribute('data-hold', state);
        var h = host(el);
        if (h && h !== el) h.setAttribute('data-hold', state);
        if (state === 'pending') el.setAttribute('aria-busy', 'true');
        else el.removeAttribute('aria-busy');
    }

    function untrack(r) {
        var i = active.indexOf(r);
        if (i >= 0) active.splice(i, 1);
    }

    function nudge(el) {
        var r = rec(el);
        el.classList.remove('bdh-hold-nudge');
        void el.offsetWidth;
        el.classList.add('bdh-hold-nudge');
        clearTimeout(r.nudgeTimer);
        r.nudgeTimer = setTimeout(function () { el.classList.remove('bdh-hold-nudge'); }, NUDGE_MS);
    }

    function restore(el, r) {
        var h = host(el);
        var icons = el.querySelectorAll('.bdh-hold-ico');
        for (var i = 0; i < icons.length; i++) icons[i].parentNode.removeChild(icons[i]);
        if (!r.saved) return;
        if (h) {
            var lbl = h.querySelector('.lbl'), sub = h.querySelector('.sub');
            if (lbl) {
                if (r.saved.lbl === null) lbl.parentNode.removeChild(lbl);
                else lbl.innerHTML = r.saved.lbl;
            }
            if (sub) {
                if (r.saved.sub === null) sub.parentNode.removeChild(sub);
                else sub.innerHTML = r.saved.sub;
            } else if (r.saved.sub) {
                setText(h, 'sub', '').innerHTML = r.saved.sub;
            }
        }
        r.saved = null;
    }

    function setText(h, cls, text) {
        if (!h) return null;
        var node = h.querySelector('.' + cls);
        if (!node && text != null) {
            node = document.createElement('span');
            node.className = cls;
            var lbl = h.querySelector('.lbl');
            if (cls === 'sub' && lbl && lbl.parentNode) lbl.parentNode.insertBefore(node, lbl.nextSibling);
            else h.appendChild(node);
        }
        if (node) node.textContent = text || '';
        return node;
    }

    function releasePointer(r) {
        var id = r.pointer;
        r.pointer = null;
        if (id === null) return;
        try { if (r.el.hasPointerCapture(id)) r.el.releasePointerCapture(id); } catch (e) { /* gone */ }
    }

    function stopTimer(r) {
        clearTimeout(r.timer);
        r.timer = 0;
        releasePointer(r);
        r.key = null;
        untrack(r);
    }

    function apply(el, state, opts) {
        opts = opts || {};
        var r = rec(el);
        r.gen++;
        if (r.timer) stopTimer(r);
        clearTimeout(r.resetTimer);
        r.resetTimer = 0;
        var h = host(el);
        unfreeze(el);

        if (state === 'idle') {
            restore(el, r);
            if (opts.label != null) setText(h, 'lbl', String(opts.label));
            if (opts.sub != null) setText(h, 'sub', String(opts.sub));
            freeze(el, 0);
            mark(el, 'idle');
            unfreeze(el);
            announce(null, el);
            return el;
        }

        var lblNode = h ? h.querySelector('.lbl') : null, subNode = h ? h.querySelector('.sub') : null;
        if (!r.saved) r.saved = {lbl: lblNode ? lblNode.innerHTML : null, sub: subNode ? subNode.innerHTML : null};
        var label = opts.label != null ? String(opts.label)
            : state === 'pending' ? (el.getAttribute('data-hold-pending') || LABELS.pending) : has(LABELS, state) ? LABELS[state] : '';
        var sub = opts.sub != null ? String(opts.sub) : '';

        var old = el.querySelectorAll('.bdh-hold-ico');
        for (var i = 0; i < old.length; i++) old[i].parentNode.removeChild(old[i]);
        if (variant(el) === 'round') {
            // The ring spins while pending; results swap the glyph for an icon.
            if (has(RESULTS, state)) el.insertAdjacentHTML('beforeend', iconHTML(state));
            setText(h, 'lbl', label);
        } else if (h) {
            var lbl = setText(h, 'lbl', label);
            if (lbl) lbl.insertAdjacentHTML('afterbegin', iconHTML(state));
        }
        if (subNode || sub) setText(h, 'sub', sub);
        mark(el, state);
        var spoken = sub ? label + '. ' + sub : label;
        if (opts.silent) announce(null, el); else announce(spoken, el);

        if (opts.toast && bdh.toast) {
            bdh.toast(opts.toast === true ? spoken : String(opts.toast), opts.toastLevel || (has(TOAST_LEVEL, state) ? TOAST_LEVEL[state] : 'info'));
        }
        var reset = opts.reset != null ? Number(opts.reset) : state === 'ok' ? OK_RESET_MS : 0;
        if (has(RESULTS, state) && reset > 0) {
            var g = r.gen;
            r.resetTimer = setTimeout(function () { if (r.gen === g) apply(el, 'idle'); }, reset);
        }
        return el;
    }

    // Public: an app-set state supersedes any action still running for this
    // button, so its late result can't overwrite it.
    function setState(el, state, opts) {
        el = byRef(el);
        if (!el || !has(STATES, state) || state === 'holding') return el;
        var r = rec(el);
        if (r.bad) return el;
        r.op++;
        return apply(el, state, opts);
    }

    function start(el, source) {
        var r = rec(el);
        if (r.bad || r.timer || el.getAttribute('data-hold') === 'pending' || !eligible(el)) return false;
        var g = ++r.gen;
        if (!fire(el, 'bdh:holdstart', {source: source})) return false;
        // A holdstart listener may have disabled, removed, cancelled or set a state.
        if (r.gen !== g || r.timer || el.getAttribute('data-hold') === 'pending' || !eligible(el)) return false;
        if (has(RESULTS, el.getAttribute('data-hold'))) apply(el, 'idle');
        r.ms = holdMs(el);
        r.source = source;
        r.t0 = now();
        r.gen++;
        el.style.setProperty('--bdh-hold-ms', r.ms + 'ms');
        clearTimeout(r.nudgeTimer);
        el.classList.remove('bdh-hold-nudge');
        freeze(el, 0);
        mark(el, 'holding');
        unfreeze(el);
        r.timer = setTimeout(function () { due(el); }, r.ms);
        active.push(r);
        return true;
    }

    function cancel(el, reason) {
        var r = el && el._bdhHold;
        if (!r || !r.timer) return;
        stopTimer(r);
        r.gen++;
        var elapsed = now() - r.t0;
        var tap = reason === 'release' && elapsed < TAP_MS;
        var p = Math.min(1, Math.max(0, elapsed / r.ms));
        if (tap) p = Math.max(p, TAP_MIN);
        freeze(el, p);
        mark(el, 'idle');
        unfreeze(el);
        if (tap) nudge(el);
        fire(el, 'bdh:holdcancel', {reason: tap ? 'tap' : reason, elapsed: Math.round(elapsed)});
    }

    function due(el) {
        var r = el._bdhHold;
        if (!r || !r.timer) return;
        // Timers can fire early (touch, throttling); only a full hold counts.
        var left = r.ms - (now() - r.t0);
        if (left > 0) { r.timer = setTimeout(function () { due(el); }, left); return; }
        if (!eligible(el)) { cancel(el, 'invalid'); return; }
        if (!looseCheck(r)) return;
        stopTimer(r);
        var op = ++r.op;
        var detail = {source: r.source, ms: r.ms};
        apply(el, 'pending', {silent: true});
        var go = fire(el, 'bdh:hold', detail);
        // A bdh:hold listener that set a state (or removed the button) owns the result.
        if (r.op !== op || el.getAttribute('data-hold') !== 'pending') return;
        // Vetoed, or a listener removed, hid or disabled the button: nothing runs.
        if (!go || !eligible(el)) { apply(el, 'idle'); return; }
        announce(el.getAttribute('data-hold-pending') || LABELS.pending, el);
        if (r.fn) invoke(el, r, op, detail);
    }

    function invoke(el, r, op, detail) {
        var out;
        try { out = r.fn(el, detail); } catch (e) { finish(el, op, e, true); return; }
        if (out && typeof out.then === 'function') {
            try {
                out.then(function (v) { finish(el, op, v); }, function (e) { finish(el, op, e, true); });
            } catch (e) { finish(el, op, e, true); }
        } else {
            finish(el, op, out);
        }
    }

    // Apply a managed action's result, unless something newer owns the button.
    // A failure or an unusable result can still mean the action happened, so
    // it shows 'maybe' ("No reply"), never a definite failure. A rejection is
    // never a success: it may only narrow to {state: 'err'|'maybe'}.
    function finish(el, op, value, failed) {
        var r = el._bdhHold;
        if (!r || r.op !== op || el.getAttribute('data-hold') !== 'pending') return;
        var allowed = failed ? REJECTED : OUTCOMES;
        if (!failed && has(allowed, value)) { apply(el, value); return; }
        if (value && typeof value === 'object' && has(allowed, value.state)) { apply(el, value.state, value); return; }
        warn(failed ? 'action failed; showing "maybe"' : 'action returned no result; showing "maybe"');
        apply(el, 'maybe');
    }

    function cancelAll(reason) {
        var list = active.slice();
        for (var i = 0; i < list.length; i++) cancel(list[i].el, reason);
    }

    function checkActive() {
        var list = active.slice();
        for (var i = 0; i < list.length; i++) if (!eligible(list[i].el)) cancel(list[i].el, 'invalid');
        checkLoose();
    }

    // A pointer hold that lost capture holds only while the point the pointer was
    // last seen at is on the button: off its box is 'slide', anything else on top
    // of it there (an overlay, other content) is 'invalid'. Returns false once cancelled.
    function looseCheck(r) {
        if (!r.loose || !r.timer || r.pointer === null) return true;
        var b = r.el.getBoundingClientRect();
        if (r.px < b.left || r.px > b.right || r.py < b.top || r.py > b.bottom) {
            cancel(r.el, 'slide');
            return false;
        }
        var hit = document.elementFromPoint(r.px, r.py);
        if (!hit || (hit !== r.el && !r.el.contains(hit))) {
            cancel(r.el, 'invalid');
            return false;
        }
        return true;
    }

    function checkLoose() {
        var list = active.slice();
        for (var i = 0; i < list.length; i++) looseCheck(list[i]);
    }


    function hold(el, fn) {
        el = byRef(el);
        if (!el) return el;
        var r = rec(el);
        if (fn === null) r.fn = null;
        else if (typeof fn === 'function') r.fn = fn;
        return el;
    }
    hold.state = setState;
    hold.cancel = function (el) {
        el = byRef(el);
        if (el) {
            var r = rec(el);
            r.gen++; // also stops a hold that a holdstart listener is about to start
            cancel(el, 'api');
        } else {
            cancelAll('api');
        }
    };
    hold.label = function (el, label, sub) {
        el = byRef(el);
        if (!el) return el;
        var r = rec(el);
        if (r.timer) cancel(el, 'changed');
        if (r.saved) {
            if (label != null) r.saved.lbl = esc(String(label));
            if (sub !== undefined) r.saved.sub = sub === null ? null : esc(String(sub));
        } else {
            var h = host(el);
            if (label != null) setText(h, 'lbl', String(label));
            if (sub !== undefined) {
                if (sub === null) {
                    var s = h && h.querySelector('.sub');
                    if (s) s.parentNode.removeChild(s);
                } else {
                    setText(h, 'sub', String(sub));
                }
            }
        }
        return el;
    };
    hold.upgrade = upgrade;
    bdh.hold = hold;

    // Input. Listeners sit on the document (capture), so buttons added later
    // work without an init call and app handlers can't swallow the release.
    document.addEventListener('pointerdown', function (e) {
        var el = holdFrom(e.target);
        if (!el) return;
        var r = rec(el);
        e.preventDefault(); // no focus steal, text selection or compat mouse events
        // Only one primary pointer drives a hold; extra fingers and buttons are ignored.
        if (r.bad || e.button !== 0 || !e.isPrimary || r.pointer !== null || r.key) return;
        if (!start(el, 'pointer')) return;
        r.pointer = e.pointerId;
        r.loose = false;
        r.px = e.clientX; r.py = e.clientY;
        try { el.setPointerCapture(e.pointerId); } catch (err) { /* synthetic: pointerout covers it */ }
    }, true);

    function holdOf(e) {
        for (var i = 0; i < active.length; i++) if (active[i].pointer === e.pointerId) return active[i];
        return null;
    }

    // With capture (touch, mouse) the pointer never "leaves", so check it is
    // still over the button, with some slop for a wobbly finger.
    document.addEventListener('pointermove', function (e) {
        var r = holdOf(e);
        if (!r) return;
        // A mouse chord (left held, right pressed, left let go) sends no
        // pointerup until the last button is up; the primary bit tells.
        if (typeof e.buttons === 'number' && !(e.buttons & 1)) { cancel(r.el, 'release'); return; }
        r.px = e.clientX; r.py = e.clientY;
        var b = r.el.getBoundingClientRect();
        if (e.clientX < b.left - SLOP_PX || e.clientX > b.right + SLOP_PX ||
            e.clientY < b.top - SLOP_PX || e.clientY > b.bottom + SLOP_PX) cancel(r.el, 'slide');
    }, true);
    // Without capture: leaving the button, or the page/frame altogether.
    document.addEventListener('pointerout', function (e) {
        var r = holdOf(e);
        if (!r) return;
        var to = e.relatedTarget;
        if (to && to.nodeType === 1 && r.el.contains(to)) return;
        if (r.el.hasPointerCapture && r.el.hasPointerCapture(e.pointerId)) return;
        cancel(r.el, 'slide');
    }, true);
    document.addEventListener('pointerup', function (e) {
        var r = holdOf(e);
        if (r) cancel(r.el, 'release');
    }, true);
    document.addEventListener('pointercancel', function (e) {
        var r = holdOf(e);
        if (r) cancel(r.el, 'cancel');
    }, true);
    // Losing capture isn't the pointer ending: Chrome can drop a mouse's capture
    // on the next move while the button is still down. The hold carries on
    // without it (the move and pointerout checks above), and ends only when the
    // pointer is no longer pressed. A removed or disabled button is cancelled by
    // the observer as 'invalid'; pointerup and pointercancel come as their own events.
    // A still pointer sends nothing when the button moves away from under it or
    // something covers it, so a hold without capture also checks where the pointer
    // was last seen (looseCheck) on scroll, on page changes and before it acts.
    document.addEventListener('lostpointercapture', function (e) {
        var r = holdOf(e);
        if (!r) return;
        if (!eligible(r.el)) { cancel(r.el, 'invalid'); return; }
        if (typeof e.buttons === 'number' && !(e.buttons & 1)) { cancel(r.el, 'cancel'); return; }
        r.loose = true;
        looseCheck(r);
    }, true);
    document.addEventListener('scroll', function () { checkLoose(); }, true);
    window.addEventListener('resize', function () { checkLoose(); });

    document.addEventListener('click', function (e) {
        var el = holdFrom(e.target);
        if (!el) return;
        e.preventDefault();
        e.stopPropagation();
    }, true);
    document.addEventListener('contextmenu', function (e) {
        if (holdFrom(e.target)) e.preventDefault();
    }, true);

    function holdKey(e) {
        if (e.key === ' ' || e.key === 'Spacebar') return ' ';
        return e.key === 'Enter' ? 'Enter' : null;
    }
    document.addEventListener('keydown', function (e) {
        var k = holdKey(e);
        if (!k) return;
        var el = holdFrom(e.target);
        if (!el) return;
        e.preventDefault();
        var r = rec(el);
        if (e.repeat || r.key || r.pointer !== null) return;
        if (start(el, 'key')) r.key = k;
    }, true);
    document.addEventListener('keyup', function (e) {
        var k = holdKey(e);
        if (!k) return;
        var el = holdFrom(e.target);
        if (!el) return;
        e.preventDefault();
        if (el._bdhHold && el._bdhHold.key === k) cancel(el, 'release');
    }, true);
    document.addEventListener('focusout', function (e) {
        var el = holdFrom(e.target);
        if (el && el._bdhHold && el._bdhHold.key) cancel(el, 'blur');
    }, true);

    document.addEventListener('visibilitychange', function () { if (document.hidden) cancelAll('hidden'); });
    window.addEventListener('pagehide', function () { cancelAll('hidden'); });
    window.addEventListener('blur', function () { cancelAll('blur'); });

    function ready() {
        ensureLive();
        upgrade(document);
        if (window.MutationObserver && document.body) {
            new MutationObserver(function (records) {
                for (var i = 0; i < records.length; i++) {
                    var added = records[i].addedNodes;
                    for (var j = 0; j < added.length; j++) if (added[j].nodeType === 1) upgrade(added[j]);
                }
                // A button removed, hidden or disabled mid-hold stops at once.
                if (active.length) checkActive();
            }).observe(document.documentElement, {
                childList: true, subtree: true, attributes: true,
                attributeFilter: ['data-bdh-hold', 'disabled', 'aria-disabled', 'hidden', 'inert', 'style', 'class']
            });
        }
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ready);
    else ready();
})();
