// node --test tests/js: bdh.ticket / bdh.confirm in embed.js against a fake hub shell (plan 12.19, S5, S14).
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '..', '..', 'bdh_sdk', 'runtime', 'static', 'bdh', 'embed.js'), 'utf8');
const HUB = 'http://192.168.1.179:8000';

function load({ framed = true, hubMeta = HUB } = {}) {
  const listeners = {};
  const posted = [];
  const win = {
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    crypto: globalThis.crypto,
  };
  const parent = framed ? { postMessage(msg, target) { posted.push({ msg: JSON.parse(JSON.stringify(msg)), target }); } } : win;
  win.parent = parent;
  const document = {
    currentScript: null,
    readyState: 'complete',
    title: 'Lamp',
    body: null,
    documentElement: { classList: { add() {} }, scrollHeight: 100 },
    querySelector(sel) { return sel === 'meta[name="bdh-hub-origin"]' && hubMeta ? { content: hubMeta } : null; },
    getElementById() { return null; },
    addEventListener() {},
  };
  const ctx = {
    window: win, document, console, URL, Promise, Uint32Array, Date, JSON, Error, String, Object,
    crypto: globalThis.crypto,
    setTimeout: (...a) => setTimeout(...a),
    clearTimeout: (...a) => clearTimeout(...a),
    requestAnimationFrame() {},
    getComputedStyle() { return { backgroundColor: '' }; },
  };
  vm.runInNewContext(SRC, ctx);
  const deliver = (data, { origin = HUB, source = parent } = {}) =>
    (listeners.message || []).forEach((fn) => fn({ origin, source, data }));
  const asks = () => posted.filter((p) => p.msg.type === 'bdh.ticket' || p.msg.type === 'bdh.confirm');
  return { bdh: win.bdh, posted, asks, deliver, parent };
}

// The promise's outcome if it has settled by the next turn, else null (still waiting).
const settled = (p) => Promise.race([p.then((v) => ({ v }), (e) => ({ e })), new Promise((r) => setImmediate(() => r(null)))]);
// Values made inside the vm have its prototypes; compare them as plain data.
const plain = (v) => JSON.parse(JSON.stringify(v));
const REQ = { key: 'lamp1', control: 'power', value: true };

test('ticket posts exactly key/control/value/request_id to the hub origin and resolves on its reply', async () => {
  const f = load();
  const p = f.bdh.ticket({ ...REQ, request_id: 'r-1', app_id: 'evil', extra: 1 });
  assert.deepStrictEqual(f.asks(), [{ target: HUB, msg: { bdh: 1, type: 'bdh.ticket', key: 'lamp1', control: 'power', value: true, request_id: 'r-1' } }]);
  f.deliver({ type: 'bdh.ticket.result', request_id: 'r-1', ok: true, ticket: 'bdhpt1.abc', expires_in: 30 });
  assert.deepStrictEqual(plain(await p), { ticket: 'bdhpt1.abc', request_id: 'r-1', expires_in: 30 });
});

test('a generated request_id is used for the reply', async () => {
  const f = load();
  const p = f.bdh.ticket(REQ);
  const id = f.asks()[0].msg.request_id;
  assert.match(id, /^r[0-9a-z]+$/);
  f.deliver({ type: 'bdh.ticket.result', request_id: id, ok: true, ticket: 'bdhpt1.x', expires_in: 30 });
  assert.strictEqual((await p).request_id, id);
});

test('replies from another origin or another window are ignored', async () => {
  const f = load();
  const p = f.bdh.ticket({ ...REQ, request_id: 'r-2' });
  const good = { type: 'bdh.ticket.result', request_id: 'r-2', ok: true, ticket: 'bdhpt1.forged', expires_in: 30 };
  f.deliver(good, { origin: 'http://evil.example' });
  f.deliver(good, { source: {} });
  f.deliver(good, { origin: 'http://192.168.1.179:9100' }); // an app port is not the hub
  assert.strictEqual(await settled(p), null);
  f.deliver({ ...good, ticket: 'bdhpt1.real' });
  assert.strictEqual((await p).ticket, 'bdhpt1.real');
});

test('an unknown request_id, a wrong reply type or a non-string id is ignored', async () => {
  const f = load();
  const p = f.bdh.ticket({ ...REQ, request_id: 'r-3' });
  f.deliver({ type: 'bdh.ticket.result', request_id: 'r-other', ok: true, ticket: 'bdhpt1.x' });
  f.deliver({ type: 'bdh.confirm.result', request_id: 'r-3', ok: true, command_id: 'c1' });
  f.deliver({ type: 'bdh.ticket.result', request_id: 3, ok: true, ticket: 'bdhpt1.x' });
  f.deliver(null);
  assert.strictEqual(await settled(p), null);
  f.deliver({ type: 'bdh.ticket.result', request_id: 'r-3', ok: false, error: 'not_granted' });
  await assert.rejects(p, { code: 'not_granted' });
});

test('a reply is used once; a second one for the same id is ignored', async () => {
  const f = load();
  const p = f.bdh.ticket({ ...REQ, request_id: 'r-4' });
  f.deliver({ type: 'bdh.ticket.result', request_id: 'r-4', ok: true, ticket: 'bdhpt1.one', expires_in: 30 });
  f.deliver({ type: 'bdh.ticket.result', request_id: 'r-4', ok: true, ticket: 'bdhpt1.two', expires_in: 30 });
  assert.strictEqual((await p).ticket, 'bdhpt1.one');
});

test('each hub refusal passes through as err.code, with retry_after', async () => {
  const codes = ['method_not_allowed', 'csrf_failed', 'bad_origin', 'not_signed_in', 'bad_request', 'unknown_app',
    'not_granted', 'unknown_control', 'invalid_value', 'needs_screen', 'rate_limited', 'unavailable'];
  for (const code of codes) {
    const f = load();
    const p = f.bdh.ticket({ ...REQ, request_id: 'r-' + code });
    f.deliver({ type: 'bdh.ticket.result', request_id: 'r-' + code, ok: false, error: code,
      ...(code === 'rate_limited' ? { retry_after: 2 } : {}) });
    await assert.rejects(p, (err) => {
      assert.strictEqual(err.code, code);
      assert.strictEqual(err.retry_after, code === 'rate_limited' ? 2 : undefined);
      return true;
    });
  }
});

test('a reply that is neither ok nor carries an error code is unavailable', async () => {
  const f = load();
  const p = f.bdh.ticket({ ...REQ, request_id: 'r-5' });
  f.deliver({ type: 'bdh.ticket.result', request_id: 'r-5', ok: 'yes' });
  await assert.rejects(p, { code: 'unavailable' });
});

test('no hub answer: timeout after 10 s (ticket) and 120 s (confirm)', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const f = load();
  const p = f.bdh.ticket({ ...REQ, request_id: 'r-6' });
  const c = f.bdh.confirm({ ...REQ, request_id: 'r-7' });
  t.mock.timers.tick(9999);
  assert.strictEqual(await settled(p), null);
  t.mock.timers.tick(1);
  await assert.rejects(p, { code: 'timeout' });
  assert.strictEqual(await settled(c), null);
  t.mock.timers.tick(110000);
  await assert.rejects(c, { code: 'timeout' });
  // A late reply after the timeout does nothing.
  f.deliver({ type: 'bdh.ticket.result', request_id: 'r-6', ok: true, ticket: 'bdhpt1.late' });
});

test('no_shell when not framed or the hub origin is unknown, and nothing is posted', async () => {
  for (const opts of [{ framed: false }, { hubMeta: null }, { hubMeta: 'ftp://192.168.1.179' }]) {
    const f = load(opts);
    await assert.rejects(f.bdh.ticket(REQ), { code: 'no_shell' });
    await assert.rejects(f.bdh.confirm(REQ), { code: 'no_shell' });
    assert.deepStrictEqual(f.asks(), []);
  }
});

test('bad requests are refused locally, including a request_id already waiting', async () => {
  const f = load();
  await assert.rejects(f.bdh.ticket({ key: 'lamp1', control: 'power' }), { code: 'bad_request' });
  await assert.rejects(f.bdh.ticket({ key: 1, control: 'power', value: 1 }), { code: 'bad_request' });
  await assert.rejects(f.bdh.ticket(null), { code: 'bad_request' });
  f.bdh.ticket({ ...REQ, request_id: 'dup' }).catch(() => {});
  await assert.rejects(f.bdh.ticket({ ...REQ, request_id: 'dup' }), { code: 'bad_request' });
  assert.strictEqual(f.asks().length, 1);
});

test('confirm with an object asks the hub sheet and resolves with the command id', async () => {
  const f = load();
  const p = f.bdh.confirm({ key: 'feeder', control: 'feed', value: 1, request_id: 'r-8' });
  assert.deepStrictEqual(f.asks()[0].msg, { bdh: 1, type: 'bdh.confirm', key: 'feeder', control: 'feed', value: 1, request_id: 'r-8' });
  f.deliver({ type: 'bdh.ticket.result', request_id: 'r-8', ok: true, ticket: 'bdhpt1.x' }); // the other pair
  assert.strictEqual(await settled(p), null);
  f.deliver({ type: 'bdh.confirm.result', request_id: 'r-8', ok: true, command_id: 'cmd-9' });
  assert.deepStrictEqual(plain(await p), { command_id: 'cmd-9', request_id: 'r-8' });
});

test('confirm refusals pass through with the hub words', async () => {
  for (const code of ['cancelled', 'refused', 'not_granted', 'unavailable']) {
    const f = load();
    const p = f.bdh.confirm({ ...REQ, request_id: 'c-' + code });
    f.deliver({ type: 'bdh.confirm.result', request_id: 'c-' + code, ok: false, error: code, message: 'Words' });
    await assert.rejects(p, { code, message: 'Words' });
  }
});

test('actionTicket posts kind action with exactly op/args/request_id and resolves on its reply', async () => {
  const f = load();
  const args = { route: 'tvs_via_usa', tv: 'office', on: true };
  const p = f.bdh.actionTicket({ op: 'network_routes.set', args, request_id: 'a-1', key: 'x', app_id: 'evil' });
  assert.deepStrictEqual(plain(f.asks()), [{ target: HUB, msg: { bdh: 1, type: 'bdh.ticket', kind: 'action', op: 'network_routes.set', args, request_id: 'a-1' } }]);
  f.deliver({ type: 'bdh.ticket.result', request_id: 'a-1', ok: true, ticket: 'bdhat1.abc', expires_in: 30 });
  assert.deepStrictEqual(plain(await p), { ticket: 'bdhat1.abc', request_id: 'a-1', expires_in: 30 });
});

test('actionTicket passes a guest refusal through and refuses bad requests locally', async () => {
  const f = load();
  const p = f.bdh.actionTicket({ op: 'network_routes.set', args: { tv: 'office', on: true }, request_id: 'a-2' });
  f.deliver({ type: 'bdh.ticket.result', request_id: 'a-2', ok: false, error: 'not_admitted' });
  await assert.rejects(p, { code: 'not_admitted' });
  const before = f.asks().length;
  await assert.rejects(f.bdh.actionTicket({ args: {} }), { code: 'bad_request' });
  await assert.rejects(f.bdh.actionTicket({ op: 'x', args: [1] }), { code: 'bad_request' });
  await assert.rejects(f.bdh.actionTicket({ op: 'x' }), { code: 'bad_request' });
  assert.strictEqual(f.asks().length, before);
});
