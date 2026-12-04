/* Press-and-hold button for actions with a real-world effect or a cost
 * (feed the cat, unlock a door, place an order) and admin removals.
 * Loaded by the runtime base.html after embed.js. See the README, "Hold buttons".
 *
 *   <button type="button" class="bdh-hold" data-bdh-hold
 *           data-hold-variant="bar|round|compact"   (default bar)
 *           data-hold-ms="3000"                     (default 3000; 1500 for admin removals)
 *           data-hold-pending="Sending"             (label while the app works)
 *           aria-label="Press and hold to feed 2 portions">
 *       <span class="lbl">Feed 2 portions</span><span class="sub">1/4 cup</span>
 *   </button>
 *
 * Round: <div class="bdh-hold-round"><button ... data-hold-variant="round">
 *        <svg>glyph</svg></button><span class="lbl">Front door</span></div>
 *
 * Holding the primary pointer (touch, mouse, pen) or Space/Enter for the
 * duration fires `bdh:hold` once and puts the button in `data-hold="pending"`
 * until the app reports a result with bdh.hold.state(). Letting go early,
 * sliding off (16 px slop), the page hiding or the window losing focus
 * cancels (`bdh:holdcancel`, detail.reason release|tap|slide|hidden|blur|api)
 * and the fill drains back; a quick tap also nudges the button. There is no
 * click action and no visible instruction: the fill is the affordance.
 *
 * window.bdh.hold(el, fn)                 fn(el, detail) on a completed hold; may return
 *                                         'ok'|'maybe'|'err', {state, label, sub, ...} or a
 *                                         Promise of either (a rejection shows err)
 * window.bdh.hold.state(el, state, opts)  state: idle|pending|ok|maybe|err;
 *                                         opts: label, sub, reset (ms, 0 = stay), toast
 * window.bdh.hold.cancel([el])            cancel a hold in progress (all when no el)
 *
 * Plain ES5-ish code and CSS: the kiosk is an Android 9 WebView.
 */
(function () {
    'use strict';
    var bdh = window.bdh = window.bdh || {};
    if (bdh.hold) return;

    var SLOP_PX = 16, TAP_MS = 600, TAP_MIN = 0.12, NUDGE_MS = 400, OK_RESET_MS = 5000;
    var DEFAULT_MS = 3000, MIN_MS = 300;
    var RING_C = 289.03; // 2 * PI * 46, the ring circle's circumference in its viewBox
    var STATES = {idle: 1, holding: 1, pending: 1, ok: 1, maybe: 1, err: 1};
    var RESULTS = {ok: 1, maybe: 1, err: 1};
    var LABELS = {pending: 'Sending', ok: 'Done', maybe: 'No reply', err: 'Failed'};
    var TOAST_LEVEL = {ok: 'success', maybe: 'warning', err: 'error', pending: 'info'};
    var ICONS = {
        pending: '<circle cx="12" cy="12" r="9" opacity=".3"/><path d="M12 3a9 9 0 0 1 9 9"/>',
        ok: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
        maybe: '<path d="M12 5v9.5"/><path d="M12 19v.01"/>',
        err: '<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>'
    };
    var active = [];

    function now() { return window.performance && performance.now ? performance.now() : Date.now(); }

    function iconHTML(state) {
        return '<svg class="bdh-hold-ico bdh-hold-ico-' + state + '" viewBox="0 0 24 24" aria-hidden="true" ' +
            'focusable="false" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" ' +
            'stroke-linejoin="round">' + ICONS[state] + '</svg>';
    }

    function variant(el) {
        var v = el.getAttribute('data-hold-variant');
        return v === 'round' || v === 'compact' ? v : 'bar';
    }

    function holdMs(el) {
        var ms = parseInt(el.getAttribute('data-hold-ms'), 10);
        return isNaN(ms) ? DEFAULT_MS : Math.max(MIN_MS, ms);
    }

    function setup(el) {
        if (!el.getAttribute('data-hold') || !STATES[el.getAttribute('data-hold')]) el.setAttribute('data-hold', 'idle');
        if (!el.classList.contains('bdh-hold')) el.classList.add('bdh-hold');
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
            el._bdhHold = {el: el, timer: 0, t0: 0, ms: DEFAULT_MS, source: '', pointer: null, key: false,
                           saved: null, resetTimer: 0, nudgeTimer: 0};
            setup(el);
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

    var live = null;
    function announce(text) {
        if (!text || !document.body) return;
        if (!live) {
            live = document.createElement('div');
            live.className = 'bdh-hold-live';
            live.setAttribute('role', 'status');
            live.setAttribute('aria-live', 'polite');
            document.body.appendChild(live);
        }
        live.textContent = '';
        setTimeout(function () { live.textContent = text; }, 50);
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

    function mark(el, state) {
        el.setAttribute('data-hold', state);
        var h = host(el);
        if (h && h !== el) h.setAttribute('data-hold', state);
        if (state === 'pending') {
            el.setAttribute('aria-busy', 'true');
            el.setAttribute('aria-disabled', 'true');
            el._bdhHoldAriaDisabled = true;
        } else {
            el.removeAttribute('aria-busy');
            if (el._bdhHoldAriaDisabled) { el.removeAttribute('aria-disabled'); el._bdhHoldAriaDisabled = false; }
        }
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
            }
        }
        r.saved = null;
    }

    function setText(h, cls, text) {
        if (!h) return null;
        var node = h.querySelector('.' + cls);
        if (!node && text) {
            node = document.createElement('span');
            node.className = cls;
            var lbl = h.querySelector('.lbl');
            if (cls === 'sub' && lbl && lbl.parentNode) lbl.parentNode.insertBefore(node, lbl.nextSibling);
            else h.appendChild(node);
        }
        if (node) node.textContent = text || '';
        return node;
    }

    function setState(el, state, opts) {
        if (typeof el === 'string') el = document.querySelector(el);
        if (!el || !STATES[state] || state === 'holding') return el;
        opts = opts || {};
        var r = rec(el);
        if (r.timer) { clearTimeout(r.timer); r.timer = 0; r.pointer = null; r.key = false; untrack(r); }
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
            return el;
        }

        var lblNode = h ? h.querySelector('.lbl') : null, subNode = h ? h.querySelector('.sub') : null;
        if (!r.saved) r.saved = {lbl: lblNode ? lblNode.innerHTML : null, sub: subNode ? subNode.innerHTML : null};
        var label = opts.label != null ? String(opts.label)
            : state === 'pending' ? (el.getAttribute('data-hold-pending') || LABELS.pending) : LABELS[state];
        var sub = opts.sub != null ? String(opts.sub) : '';

        var old = el.querySelectorAll('.bdh-hold-ico');
        for (var i = 0; i < old.length; i++) old[i].parentNode.removeChild(old[i]);
        if (variant(el) === 'round') {
            // The ring spins while pending; results swap the glyph for an icon.
            if (RESULTS[state]) el.insertAdjacentHTML('beforeend', iconHTML(state));
            setText(h, 'lbl', label);
        } else if (h) {
            var lbl = setText(h, 'lbl', label);
            if (lbl) lbl.insertAdjacentHTML('afterbegin', iconHTML(state));
        }
        setText(h, 'sub', sub);
        mark(el, state);
        announce(sub ? label + '. ' + sub : label);

        if (opts.toast && bdh.toast) bdh.toast(opts.toast, opts.toastLevel || TOAST_LEVEL[state]);
        var reset = opts.reset != null ? Number(opts.reset) : state === 'ok' ? OK_RESET_MS : 0;
        if (RESULTS[state] && reset > 0) r.resetTimer = setTimeout(function () { setState(el, 'idle'); }, reset);
        return el;
    }

    function start(el, source) {
        var r = rec(el), s = el.getAttribute('data-hold');
        if (r.timer || s === 'pending') return false;
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
        if (!fire(el, 'bdh:holdstart', {source: source})) return false;
        if (RESULTS[s]) setState(el, 'idle');
        r.ms = holdMs(el);
        r.source = source;
        r.t0 = now();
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
        clearTimeout(r.timer);
        r.timer = 0; r.pointer = null; r.key = false;
        untrack(r);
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
        r.timer = 0; r.pointer = null; r.key = false;
        untrack(r);
        setState(el, 'pending');
        if (!fire(el, 'bdh:hold', {source: r.source, ms: r.ms})) setState(el, 'idle');
    }

    function cancelAll(reason) {
        var list = active.slice();
        for (var i = 0; i < list.length; i++) cancel(list[i].el, reason);
    }

    function finish(el, value, failed) {
        if (failed) {
            if (window.console) console.error(value);
            setState(el, 'err', value && value.label ? value : {});
            return;
        }
        if (typeof value === 'string') setState(el, value);
        else if (value && value.state) setState(el, value.state, value);
    }

    function hold(el, fn) {
        if (typeof el === 'string') el = document.querySelector(el);
        if (!el) return el;
        rec(el);
        if (typeof fn === 'function') {
            el.addEventListener('bdh:hold', function (e) {
                var out;
                try { out = fn(el, e.detail); } catch (err) { finish(el, err, true); return; }
                if (out && typeof out.then === 'function') {
                    out.then(function (v) { finish(el, v); }, function (err) { finish(el, err, true); });
                } else if (out !== undefined) {
                    finish(el, out);
                }
            });
        }
        return el;
    }
    hold.state = setState;
    hold.cancel = function (el) {
        if (typeof el === 'string') el = document.querySelector(el);
        if (el) cancel(el, 'api'); else cancelAll('api');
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
        if (e.button !== 0 || !e.isPrimary || r.pointer !== null || r.key) return;
        if (!start(el, 'pointer')) return;
        r.pointer = e.pointerId;
        try { el.setPointerCapture(e.pointerId); } catch (err) { /* synthetic or gone */ }
    }, true);

    // Touch captures the pointer, so pointerleave never fires: check the
    // pointer is still over the button.
    document.addEventListener('pointermove', function (e) {
        var list = active.slice();
        for (var i = 0; i < list.length; i++) {
            var r = list[i];
            if (r.pointer === null || e.pointerId !== r.pointer) continue;
            var b = r.el.getBoundingClientRect();
            if (e.clientX < b.left - SLOP_PX || e.clientX > b.right + SLOP_PX ||
                e.clientY < b.top - SLOP_PX || e.clientY > b.bottom + SLOP_PX) cancel(r.el, 'slide');
        }
    }, true);

    function released(e) {
        var list = active.slice();
        for (var i = 0; i < list.length; i++) {
            if (list[i].pointer !== null && list[i].pointer === e.pointerId) cancel(list[i].el, 'release');
        }
    }
    document.addEventListener('pointerup', released, true);
    document.addEventListener('pointercancel', released, true);
    document.addEventListener('lostpointercapture', released, true);

    document.addEventListener('click', function (e) {
        if (!holdFrom(e.target)) return;
        e.preventDefault();
        e.stopPropagation();
    }, true);
    document.addEventListener('contextmenu', function (e) {
        if (holdFrom(e.target)) e.preventDefault();
    }, true);

    function isHoldKey(e) { return e.key === ' ' || e.key === 'Enter' || e.key === 'Spacebar'; }
    document.addEventListener('keydown', function (e) {
        if (!isHoldKey(e)) return;
        var el = holdFrom(e.target);
        if (!el) return;
        e.preventDefault();
        var r = rec(el);
        if (e.repeat || r.key || r.pointer !== null) return;
        if (start(el, 'key')) r.key = true;
    }, true);
    document.addEventListener('keyup', function (e) {
        if (!isHoldKey(e)) return;
        var el = holdFrom(e.target);
        if (!el) return;
        e.preventDefault();
        if (el._bdhHold && el._bdhHold.key) cancel(el, 'release');
    }, true);
    document.addEventListener('focusout', function (e) {
        var el = holdFrom(e.target);
        if (el && el._bdhHold && el._bdhHold.key) cancel(el, 'blur');
    }, true);

    document.addEventListener('visibilitychange', function () { if (document.hidden) cancelAll('hidden'); });
    window.addEventListener('pagehide', function () { cancelAll('hidden'); });
    window.addEventListener('blur', function () { cancelAll('blur'); });

    function ready() {
        upgrade(document);
        if (window.MutationObserver && document.body) {
            new MutationObserver(function (records) {
                for (var i = 0; i < records.length; i++) {
                    var added = records[i].addedNodes;
                    for (var j = 0; j < added.length; j++) if (added[j].nodeType === 1) upgrade(added[j]);
                }
            }).observe(document.body, {childList: true, subtree: true});
        }
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ready);
    else ready();
})();
