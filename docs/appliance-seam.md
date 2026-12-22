# Appliance seam

```
seam: 1.3
status: final
owners: M5 (S1, S4, S12, S14, S15, S16), M3 (S2, S3, S5–S11, S13)
co-signed: M3 engineer (1501388e) and M5 engineer, 2026-12-06, on sha256 bbe748a94009efbe2ea7cab1ec754e29a8bfd1135d2497159ed10ee05317b5f8 (commit db02cee); only this header changed since
erratum 1: S1 water_heater/1 setpoint has no step and a 0.5 °C tolerance (was half_step), approved by the lead 2026-12-06; co-signed by M3 and M5 (sha256 f8471b11a8b440315071f65d7aef4a2fb3b82944f21e041a46772bdc0046fe83)
seam 1.1 (minor, additive): S1 base type generator/1 (sensors only, no controls), approved by the lead 2026-12-08; co-signed by bdh-reviewer 05614897 in the bdh-connector-generac plan review
seam 1.3 (minor, additive): S1 base type laundry/1 (sensors only, no controls), in the GE SmartHQ plan v16.3 approved by bdh-reviewer (BlackDiamondHub#592)
```

This is the contract between the hub's appliance command pipeline, connector apps and consumer apps.
The hub, the SDK (`bdh_sdk.appliances`, `bdh_sdk.appliance_contracts`, `bdh_sdk.testing`) and every
connector follow it. A change to anything here bumps `seam` and needs both owners to sign it again.
An additive change (a new base type, a new optional field) bumps the minor (`1.1`); the wire field
`seam` in the S2 envelope and S4 body carries only the major (`1`), so a minor bump never changes
what the hub sends or what a connector accepts.
Sections S15 and S16 are frozen text, adopted word for word by both milestones.

Words used throughout:
- **hub**: the BlackDiamondHub Django process.
- **connector**: an app whose spec names a `connector` module. It may also have pages (connector + UI).
- **self-sourced**: the connector talks to its vendor itself and writes through `execute` (S4).
- **in-hub**: the hub drives the device link itself (ESPHome, HA).
- Times are epoch seconds (float). The hub's clock is authoritative, and connectors allow 5 s of skew.

## S1. Contract format (owner M5)

A contract is JSON, the same in the SDK, the app manifest, the catalog entry and the hub's
`ApplianceContract` row:

```json
{
  "id": "petkit.feeder/1", "minor": 0, "title": "PetKit feeder",
  "extends": "pet_feeder/1",
  "owner": "petkit",
  "sensitivity": "normal",
  "rate": {"appliance_cap": "20/h"},
  "sensors":  {"petkit_desiccant_days": {"kind": "num", "unit": "d"}},
  "controls": {
    "petkit_schedule_edit": {"type": "object", "fields": {}, "kind": "action", "confirm": "screen",
                             "observe": null, "guest": false}
  }
}
```

**Contract keys**
- `id`: a base type `<name>/<major>` (`lights/1`), or an extension `<owner>.<name>/<major>`
  (`gemstone.lights/1`).
- `minor`: an integer ≥ 0.
- `title`: 1–80 characters.
- `extends`: null for a base type, otherwise the base id.
- `owner`: `"hub"` for base types, otherwise the catalog app id, which must equal the id's namespace.
- `sensitivity`: `normal` or `sensitive`. It's inherited from the base and can't be lowered.
- `rate.appliance_cap` (optional): `"N/<s|min|h|d>"`, a physical-send cap per **appliance** across
  every control, class and force (S7).
- `sensors`: `{name: {kind, unit?, required?}}`, where `kind` is `bool`, `num`, `str` or `list`.
- `controls`: `{name: ControlDef}`.

**ControlDef keys**

| Key | Values |
|---|---|
| `type` | `bool`; `int` (`min`, `max`, `step`); `num` (`min`, `max`, `step?`); `enum` (`values`: a static list of strings, or `"dynamic"`); `object` (`fields`, the `contracts._check` subset plus int/num/enum) |
| `kind` | `state` (becomes an intent, S11) or `action` (one-shot, logged) |
| `label`, `unit` | Display only. They're excluded from the schema digest. |
| `observe` | **Required** (0.67): `null` (no sensor; settles on the connector's word, class C), `{sensor, equals: "value", within, tolerance?}` (class A) or `{sensor, changes: true, within}` (class B, actions only). A control without the key is refused, so nothing becomes class C by omission (`ControlDef.settle_class`). `within` is the readback window in seconds. `tolerance` is a number ≥ 0 or `"half_step"` (step / 2). |
| `rate` | Per principal class, `{"guest"?, "admin"?, "hub"?: "N/<unit>"}` (S7 class quotas; admin force skips them). Plus `min_interval_s?` (a per-appliance cooldown) and `cap?: "N/<unit>"`, a physical-send cap per (appliance, control) that force can't pass. |
| `guest` | bool, the default for guest use when the connector is shared with guests (S11). Default false. |
| `confirm` | absent, or `"screen"`: only the hub's S14 redeem path can submit it. It refuses every voice, page and tool ticket. |
| `alert_external` | bool. An unexplained change raises an override (S10). Default false. |

**Rules**
- Extension sensor and control names start with `<owner>_` (for example `gemstone_pattern`).
- Extensions of the reserved sensitive names `lock`, `camera`, `presence` and `alarm_panel` are refused.
- Only a first-party publisher may declare a base type (S12).
- **Minor versions are additive only:** new optional sensors and controls, widened ranges, more enum
  values. Anything else needs a new major id. `is_additive(old, new)` is enforced by the SDK at spec
  time and in app CI (the `bdh-app.json` diff), and again by the hub at update.
- **Authority changes need admin review even when additive** (S12): a new control, a widened range
  or enum, a looser `guest`, `rate`, `rate.cap` or sensitivity, or a removed `confirm`.
- **Dynamic descriptor** (`ap.describe(key, descriptor)`): `{"<control>": [{"id", "label"}, ...]}`
  for a dynamic enum (at most 200 entries; labels 1–80 characters), or `{"<control>": {"min"?, "max"?}}`,
  which narrows a static range and never widens it.
- **Canonical schema digest:** SHA-256 of the sorted-key, compact JSON of the contract without
  `title`, `label` and `unit`.
- **Canonical value digest** (S5, S14): SHA-256 of `{"control": c, "key": k, "value": v}` as
  sorted-key compact JSON after `check_command` has normalised `v`.

**Base types**

| | Sensors | Controls |
|---|---|---|
| `lights/1` | `online` (bool, required), `on` (bool, required), `brightness_pct` (num %) | `power` bool, state, observe `on` equals, within 10, cap 60/min; `brightness_pct` int 1–100, state, observe equals, within 10, guest 30/min, cap 60/min |
| `pet_feeder/1` | `online` (required), `feeding`, `food_low` (bool), `last_fed_at` (num, epoch), `last_fed_portions` (num) | `feed` int 1..descriptor `max`, action, `confirm: "screen"`, observe `last_fed_at` changes, within 180, `min_interval_s` 120, cap 6/h, `guest: false` |
| `water_heater/1` | as today, plus `mode_setting` (str), `vacation_on` (bool) | M3: `mode` enum, `setpoint` num 40–70 °C with no step and tolerance 0.5 (°C; the connector enforces the device's own grid), `vacation` bool, all within 60, `guest: false`; contract `rate.appliance_cap` 20/h |
| `heat_pump/1` | as today | none |
| `generator/1` | `online` (bool, required), `state` (str, required: `ready`, `running`, `exercising`, `warning`, `fault`, `off`, `offline`, `unknown`), `running`, `utility_lost` (bool; set only from vendor evidence, else null), `battery_v` (num V), `run_hours` (num h), `last_seen_at`, `exercise_due_at`, `exercise_started_at`, `next_exercise_at` (num, epoch), `exercise_result` (str: `ok`, `failed`, `missed`, `skipped`, `unconfirmed`, `pending`), `exercise_minutes` (num min), `maintenance_due` (bool), `fault_codes` (list) | none (monitor-only) |
| `laundry/1` | `online` (bool, required), `state` (str, required: `off`, `standby`, `running`, `paused`, `delayed`, `finished`, `fault`, `unknown`), `kind` (str: `washer`, `dryer`, `combo`), `cycle` (str), `phase` (str: `fill`, `wash`, `rinse`, `spin`, `drain`, `dry`, `cool_down`, `steam`, `tumble`, `other`, `none`), `remaining_s`, `delay_remaining_s` (num s), `door_open`, `door_locked` (bool), `cycle_started_at`, `last_finished_at` (num, epoch), `fault_codes` (list); signal family `laundry_fault` reserved (codes `drain_timeout`, `laundry_fault`) | none (monitor-only) |

A field belongs in a base type only if two unrelated vendors would both report it the same way and the
generic Appliances UI or the assistant needs it. Everything else goes in an extension.

## S2. Command envelope, states and reasons (owner M3)

**Envelope** (the hub makes it; connectors receive it in execute, S4):

| Field | |
|---|---|
| `seam` | 1 |
| `command_id` | hub-made, uuid4 |
| `request_id?` | caller-made (≤ 64 characters), unique per (scope, request_id) for 24 h: `inst:<install>` for broker calls and S14 redemptions, `ui:<user>` for hub UI clicks. See **Replay** below. |
| `correlation_id` | groups N commands of one user action (for example one per controller) |
| `key`, `contract`, `control`, `value` | `contract` is the effective id (an extension id when the binding has one) |
| `principal_class` | `guest`, `admin` or `hub` |
| `via` | `screen`, `voice`, `tool`, `page`, `hub` |
| `confirmation?` | the S14 `Confirmation` id, set only by the hub's redeem path |
| `issued_at`, `send_by` | `send_by` is the last moment a write may start |
| `observe_by?` | `send_by + observe.within`, fixed at accept (S16.4); absent when `observe` is null |
| `binding_gen`, `auth_epoch` | captured at accept (S15.2) |

**Replay** (M8): for a broker call or an S14 redemption, the hub checks the credential first (the
ticket, its binding and its session's `vid`, S5) and only then looks up the request id. A missing,
malformed or foreign `vid`, or a bad ticket, is `bad_ticket` and looks nothing up. Each receipt
stores its caller (SHA-256 of user, principal class and `vid`). The same caller with the same payload
gets the recorded result with `replayed: true`, even with its spent ticket or a fresh one. Another
caller (another session of the same install, the same user and role included), a different payload,
or a receipt stored before callers were, gets `refused(request_id_reused)`: never the earlier
result, state or `command_id`. `FakeAppliances` follows the same rule.

**States:** `accepted → dispatched → observed | confirmed | timed_out`, plus `refused(reason)` and
`failed(reason)`.
- `refused` promises nothing was sent.
- `failed` means something was or may have been sent.
- `observed` means the target was observed after the send. It isn't proof of cause.
- `confirmed` (seam 1.2, final) means the connector's vendor API positively confirmed the write. Only
  a control with `observe=None` (settle class C) can end `confirmed` (S16.2).
- **Final `dispatched`** (class C): a class-C command whose connector answered `accepted` (not
  `confirmed`) under its permit ends `dispatched` ("Sent") at `send_by` plus the grace. It is final and
  never becomes `timed_out` or `confirmed`.
- Reader levels: a reader at `reasons: 2` sees `confirmed`; an older reader sees a final `dispatched`.
- A command never ends `failed(uncertain)`. A lost ack ends `observed` or `timed_out` (S16.5).
- How each class settles: A (value match) and B (attempt-bound) end `observed` from evidence (S16.4)
  or `timed_out`; C ends `confirmed` or a final `dispatched`.

**Closed reason enum** (UX group in brackets):
- `refused`, policy [neutral "Not changed" / "Not allowed"]:
  - `invalid_value`, `unknown_control`, `not_granted`, `needs_ticket`, `bad_ticket`;
  - `guest_not_allowed`, `not_shared`, `needs_screen`, `rate_limited`, `cap_reached`;
  - `control_not_approved`, `writes_disabled`, `local_override`, `request_id_reused`, `authority_changed`.
- `refused`, link [red "Not sent"]:
  - `no_connector`, `connector_changed`, `stale_attempt`, `not_bound`, `hub_unreachable`;
  - `not_admitted`, `source_unavailable`, `not_ready`, `deadline`, `handoff_timeout`;
  - `send_error`, `invalid_translation`, `fence_mismatch`, `already_permitted`;
  - the connector's `offline`, `busy`, `device_refused`;
  - `paused` (the hub's appliance control is paused). The hub sends it only to a caller that sent
    `reasons: 2` (or more) on the consumer op, or, for a push, whose install generation negotiated it;
    any other caller hears `writes_disabled`. Never a connector reason.
- `failed`: `not_applied` [red "Not set"], `superseded` [neutral]. `timed_out` [amber "Not confirmed"].
- **`already_permitted` is attempt-level only** (S4). It is never a command's reason and never
  replaces one, and it's not in the reason-priority list. The command resolves through the permit
  holder's result or S16. `result_text` still maps it ("Not sent").
- **Only the current permit holder may write, for both transports** (S4 write permit). Execute grants
  the permit in `appliances.preflight`. The in-hub transport grants it in txn B (S3 step 4).
- `send_error` is only for nothing having left the hub (connection refused, DNS or TLS failure before
  the request was written). Any error after bytes may have left makes the attempt `uncertain` (S16.5).
- **Reason priority** when several checks fail at one step:
  - `authority_changed` › `bad_ticket` › `not_granted` › `not_shared` › `guest_not_allowed`;
  - › `needs_screen` › `control_not_approved` › `writes_disabled` › `local_override`;
  - › `connector_changed` › `no_connector` › `not_admitted` › `source_unavailable` › `not_ready`;
  - › `invalid_translation` › `deadline` › `cap_reached` › `handoff_timeout`.
  - A failure in capture, claim or the final check compares the captured pair with the current one
    first. If they differ, the reason is `authority_changed`.
- `bdh_sdk.appliances.result_text(state, reason, ...)` maps every state and reason to its words. A
  test fails on an unmapped code.

## S3. Transport (owner M3)

`dispatch(command, binding_ticket) -> Dispatched | Refused`, in four steps.

1. **Accept** (under the appliance lock and the epoch row `FOR SHARE`):
   - the session is live;
   - policy and the class quota pass;
   - capture per S15.2;
   - `Command(accepted)`.
2. **Translate** (in-hub only; no DB lock): capture the binding and translate the command, pinned to
   the binding's image.
3. **Claim** (txn A, appliance lock): re-check every policy fresh, the epoch and both caps. Insert a
   `CommandAttempt(claimed)`, which becomes the current attempt.
4. **Final check** (txn B, appliance lock, epoch row `FOR SHARE`): re-run the claim's checks, then
   hand off:
   - **In-hub:** mark the attempt `sending`, run the S15.4 checks 1–3, and grant the write permit
     (S4: compare-and-set `Command.permit_attempt` from NULL; if another attempt holds it, the
     attempt is `not_sent` and makes no write). Then hand off synchronously with a wait of 1 s or
     less, and commit. The handoff returning `sent` is the ack.
   - **`ExecuteTransport` (self-sourced, M5):** mark the attempt `sending` and commit. Then send the
     signed execute (S4), with no lock held during network I/O. The response is the ack (S15.3,
     S16.2). The permit is granted by the connector's `appliances.preflight`.
     - **Execute never retries automatically, with one exception.** ExecuteTransport makes one signed
       request, with its own error mapping (S4 "HTTP status"), not M2's `connector._call` retry path.
     - **The one retry case:** the local connection was refused before any byte was written, **and**
       no permit was granted for that attempt (`Command.permit_attempt` is not that attempt, read
       under the command row lock). A retry is a new attempt from step 3.
     - **Never retried:** every other error, including a 502 or any other 5xx, a timeout, a reset, or
       a `ConnectionError` after connect. The attempt is `uncertain`, the command resolves through
       S16.5, and no new attempt is made.
- Lock order everywhere: appliance, then command, then attempt. A report never deadlocks dispatch.
- Exactly one physical write per dispatch.
- M3's in-hub write gate (`BDH_DEVICE_WRITE_HOSTS`) applies to in-hub links only, not to execute.

## S4. Execute (owner M5)

`POST /_bdh/appliances/execute` on the connector's runtime (Django and headless alike). It's signed by
the hub like every `/_bdh/` call: method, path, time, a single-use nonce and the body hash, under the
app token. The hub calls it through the supervisor, pinned to the admitted image.

**Request body**
```json
{"seam": 1,
 "appliance": {"key": "…", "type": "pet_feeder/1", "extends": "petkit.feeder/1", "name": "…", "local_id": "…"},
 "command": {"command_id": "…", "attempt_id": "…", "request_id": null, "correlation_id": "…",
             "key": "…", "contract": "petkit.feeder/1", "control": "feed", "value": 1,
             "principal_class": "admin", "via": "screen", "confirmation": "…",
             "issued_at": 0.0, "send_by": 0.0, "observe_by": 0.0,
             "binding_gen": 7, "auth_epoch": 12},
 "fence": {"binding": 41, "install": 9, "version": "0.3.0b1", "image": "sha256:…"}}
```

**Response** (HTTP 200)
```json
{"result": "accepted", "note": "…"}
{"result": "refused", "reason": "<S2 link reason>", "message": "…"}
{"result": "uncertain"}
```
- `refused` only with zero vendor writes (S16.2). A connector may refuse with `offline`, `busy`,
  `device_refused`, `invalid_value`, `deadline`, `connector_changed`, `fence_mismatch` and the S15.4
  reasons.
- **HTTP status:** a 4xx (unsigned, a bad body, not a connector) means the handler didn't run; the
  hub records `refused(send_error)`. A 5xx (including the supervisor's 502), a timeout or no response
  is indeterminate: the attempt is `uncertain` (S16.5), and it is never retried (S3).

**Write permit (one per command, granted by the hub, the authority):**
- **Storage:** `Command.permit_attempt` (nullable FK to the attempt) and `Command.permitted_at` live in
  M3's `Command` table and are added by M3's migration.
  - M5's `appliances.preflight` writes them, in the same transaction as the S15.4 checks: the command
    row is locked, then compare-and-set from NULL to the caller's attempt, with `permitted_at = now`.
  - The in-hub transport writes them the same way in txn B (S3).
  - Nothing ever clears them, including the startup sweep.
- Only the attempt holding the permit may make a vendor write.
- **Preflight outcomes:**
  - S15.4 checks fail: the S15.4 reason, and no permit is granted.
  - S15.4 checks pass, and the permit is NULL or already this attempt's: `{ok: true, authority}`, and
    the permit is this attempt's. `authority` is the admitted-authority digest the command was accepted
    under (the envelope's optional `command.authority`).
  - **Authority fence (SDK side):** an `ok` without a well-formed `authority` (a hub without the
    permit-time authority check, e.g. one rolled back past it) is `refused(hub_unreachable)` with zero
    writes; an `authority` other than `command.authority` (when the envelope has one) is
    `refused(authority_changed)` with zero writes.
  - S15.4 checks pass, and another attempt holds the permit: `{ok: false, reason: "already_permitted"}`.
    The connector makes zero writes.
- **The permit never reopens,** whatever happens: a timeout, a restart, a late ack, a lost preflight
  answer, a lost result, or a `refused` from the holder.
  - A command whose permit is held resolves through the holder's execute result and S16 (`observed`
    or `timed_out`), never through a second write.
  - A permit-holding attempt that answers `refused` (zero writes) ends the command `refused(reason)`,
    with no new attempt.
- **A stalled read never takes the permit.** Only a passing preflight grants it, and preflight is
  called immediately before the write.
- **A lost preflight answer** (the SDK's 1 s timeout) is `refused(hub_unreachable)` with zero writes,
  even if the hub granted the permit. Like any permit-holding refusal, the command ends
  `refused(hub_unreachable)` and is never re-sent. This is truthful, because the connector never writes
  without a preflight answer, so there were zero writes.

**SDK steps, in order:**
1. **Verify:** signature, body shape, `seam == 1`, and `appliance.key == command.key`.
   - The fence:
     - `fence.image` must equal `BDH_IMAGE_DIGEST`, which the supervisor sets at container create
       (M5 supervisor PR);
     - `fence.version` must equal `BDH_APP_VERSION`;
     - the install and the token generation are proven by the HMAC key (one token per install,
       rotated on reinstall).
   - When the environment lacks a value, the check fails closed.
   - A mismatch is `refused(fence_mismatch)`.
2. **Deadline:** `now ≥ send_by` is `refused(deadline)`, before the claim.
3. **Claim** in `/data/.bdh/commands.sqlite` (WAL, `synchronous=FULL`): `BEGIN IMMEDIATE`, then insert
   `(attempt_id PRIMARY KEY, key, command_id, payload_digest, target, boot_id, state='started')`.
   - `payload_digest` covers key, contract, control and value; `target` is `fence.binding`.
   - A storage failure is `refused(busy)`, before any vendor I/O.
4. **Existing rows, checked inside the same transaction:**
   - **Any row for (key, command_id) with another payload or target:** `refused(fence_mismatch)`, and the
     handler doesn't run.
   - **The same `attempt_id`** (a replay):
     - `done`: the stored result is returned;
     - `started` in this boot: wait until `send_by` + 5 s, then return the stored result, or `uncertain`;
     - `started` from an old boot: `uncertain`. It is never re-run.
   - **Another attempt of the same command:** the new attempt is claimed and runs its reads. Claims
     are per attempt, so a stalled earlier attempt never blocks it. The write is still guarded by the
     hub permit (step 5) and the local guard below.
   - **Local write guard** (a second guard; the hub permit is the authority): the handler is not run,
     and the stored result is returned, when any attempt of (key, command_id) has:
     - a stored `accepted` or `uncertain`;
     - a `permitted` row;
     - a `started` row from an old boot (answered `uncertain`).

     A stored `refused` (zero writes) doesn't block a later attempt.
5. **Handler:** run `<connector>.execute(appliance, command) -> Accepted | Refused`.
   - The connector does its reads, then calls `ap.preflight(command)` (S15.4 plus the write permit)
     **immediately before its single vendor write**.
   - **On `ok`:** the SDK first re-checks the local guard. It then sets the row to `permitted` and
     commits (`synchronous=FULL`) before returning to the handler, so a restart after the permit
     finds a `permitted` row and never writes again.
   - A refusal from the preflight (including `already_permitted`) is returned as the execute result,
     with zero writes.
   - A second `ap.preflight` in one execute call raises, and the harness fails the test: one write per
     dispatch.
   - An `Accepted` without a passed preflight is logged as an error, and the `ExecuteHarness` fails the
     test.
6. **Store** the result (`done`) and answer. An exception after `permitted` is stored and answered as
   `uncertain`. Rows are pruned 24 h after `send_by`, swept hourly.

**Permit tests** (through the real broker, with no mock of preflight; a vendor double counts writes):
- **(a)** Attempt 1 stalls in its reads, before preflight. The harness makes attempt 2 current through
  the hub's one retry case (a local connection refused before any byte, with no permit). Attempt 2
  takes the permit and writes once. Attempt 1 is then released, and its preflight gives `stale_attempt`.
  Total: 1 write.
- **(b)** Attempt 1 takes the permit and writes, and its execute result is delayed, then dropped. The
  harness forces attempt 2 current. Attempt 2's preflight gives `already_permitted`. Total: 1 write.
  The command ends `observed` (a bound report) or `timed_out`, per S16.
- **(c)** The connector is killed between the permit and the write, then restarted. A replay of
  attempt 1 gives `uncertain` with no write. A forced attempt 2 gives `already_permitted`. Total: 0
  writes, and the command ends `timed_out`.
- **(d)** Execute gets a supervisor 502, a read timeout, or a `ConnectionError` after the send: exactly
  one HTTP request, no second attempt, the attempt is `uncertain`, and the command ends through S16.
  The negative control routes execute through M2's `connector._call`, and (d) fails (two requests).
- **(e)** A lost preflight answer (the hub grants the permit, and the answer is dropped): 0 writes,
  the command ends `refused(hub_unreachable)`, and no new attempt.
- **(f)** Local guard: with the hub permit check disabled in a test build, a replay after `accepted`
  still makes 0 writes.

**Connector-side ops** (broker, token-authenticated, permission `appliances.register` or
`appliances.report`):

| Op | Body | Answer |
|---|---|---|
| `appliances.register` | `{local_id, type, extends?, name, identity?}` | `{status: proposed\|connected\|refused, key?, reason?}`; idempotent per (install, local_id); at most 50 open proposals, then `refused(too_many)` |
| `appliances.mine` | `{}` | `{appliances: [ApplianceRef]}`, this install's connected appliances |
| `appliances.describe` | `{key, descriptor}` | `{accepted}` |
| `appliances.preflight` | `{attempt_id, binding_gen, auth_epoch}` | `{ok: true}` (the S15.4 checks passed and the write permit is granted to this attempt) or `{ok: false, reason}` (an S15.4 reason, or `already_permitted`); the SDK times out at 1 s → `hub_unreachable` |
| `appliances.report` | as today, plus `command_id?`, `attempt_id?`, `cause?` | `{accepted}`; bound reports per S16.3 |

## S5. Principal tickets (owner M3)

- **Format:** `bdhpt1.` followed by Fernet. The key is HKDF-SHA256(`SECRET_KEY`, info
  `bdh.principal-ticket.v1`). The ticket is opaque to apps, never logged and never stored; the hub
  keeps only SHA-256 of the `tid`.
- **Page tickets** go only through the hub-shell bridge. The proxy mints nothing.
  - The frame posts `{type: "bdh.ticket", key, control, value, request_id}`; the SDK's `embed.js`
    `bdh.ticket()` wraps this.
  - The shell (`embed-host.js`) accepts it only from that app's own frame on the app's origin. It
    POSTs `/_bdh/tickets/page` same-origin, with the session cookie, `X-CSRFToken`, the hub `Origin`
    and `Sec-Fetch-Site: same-origin`. The body is `{app_id, key, control, value, request_id}`, with
    `app_id` from the shell's frame map, never from the message.
  - The shell replies to that frame only:
    - `{type: "bdh.ticket.result", request_id, ok: true, ticket, expires_in}`; or
    - `{type: "bdh.ticket.result", request_id, ok: false, error, retry_after?}`, where `error` is
      passed through unchanged. The shell's own code is `unavailable`; `embed.js` adds `timeout`
      (10 s) and `no_shell`.
  - The mint's refusal codes, in check order: `method_not_allowed`, `csrf_failed`, `bad_origin`,
    `not_signed_in`, `bad_request`, `unknown_app`, `not_granted`, `unknown_control`, `invalid_value`,
    `needs_screen` (409: use S14), `rate_limited` (2 per second per session).
  - A page ticket is bound to the install, token generation, session (and its visitor id, `vid`),
    user, key, control, value digest (S1) and request_id. It is single use, with a TTL of 30 s.
  - The page sends it to its own backend in the body field `bdh_ticket`. The proxy keeps stripping
    `X-BDH-*`. The backend reads it with `ap.ticket(request)` and passes it to `ap.client.command`.
  - **Visitor id (0.67, M8 §2.1):** `ap.ticket(request)` returns an `ap.Ticket` carrying `.vid`, the
    `vid` of the request's signed `X-BDH-Identity` (`request.bdh_visitor_id`). `client.command` sends it
    as `vid`. The hub's `appliances.command` answers a page ticket whose session vid isn't the one sent
    (none, empty, another session's, or a ticket minted without one) `bad_ticket`: nothing recorded, the
    ticket not spent. A ticket lifted from one visitor's page can't be used for another visitor's request.
- **Tool tickets** are minted by `_run_app_tool` per call. They're bound to the tool session, the
  person and the display (TTL 60 s, 10 uses). The tool hook gets one as `ctx.ticket`.
- **Verification:**
  - the install, token generation and app match the caller;
  - the principal is re-resolved now and matches;
  - a page ticket matches the command exactly.
  - Any failure is `bad_ticket`, with no detail.
- **Sign-out** goes through one helper. In one transaction it locks every appliance epoch row
  (`FOR UPDATE`, in pk order), ends the session and bumps `auth_epoch`. Accept holds the same rows
  `FOR SHARE` and re-checks that the session is live.

## S6. Consumer ops (owner M3; the fake is M5's)

| Op | Notes |
|---|---|
| `appliances.state {key?, ticket?}` | a read grant, or the caller's own binding (S13); identity only with an admin ticket |
| `appliances.history {key, sensor, since, until, step, ticket?}` | 31 days or less, 5000 points or less |
| `appliances.command {key, control, value, ticket, request_id?, correlation_id?, deadline_s?}` | `appliances.control:<contract>[.<control>]` or own binding, a ticket and first-party (S12); always `refused(needs_screen)` for a `confirm: "screen"` control |
| `appliances.command_status {id}` | the submitting install only |

- **Grants:** `appliances.read|history:<contract|*>` and `appliances.control:<contract>[.<control|*>]`.
  `*` never covers a non-normal sensitivity.
- **Ticket scope:** a guest ticket narrows what the caller sees to guest-shared, normal-sensitivity
  appliances. A ticket never adds appliances. A hidden appliance gives `not_found`.
- **SDK:** `ap.client.state(key=None, ticket=None)`, `history(...)`,
  `command(key, control, value, ticket, request_id=None, correlation_id=None, deadline_s=None) -> CommandResult`,
  `status(id)`, and `wait(id, timeout)`.
- `bdh_sdk.testing.FakeAppliances` implements the same signatures. It validates with the same
  `check_command` and runs the shared vectors (Tests).

## S7. Rate limits and physical-send caps (owner M3; values from S1)

- **Class quotas** (`rate.<class>`, per appliance, control and class) count non-refused commands by
  `issued_at` at submit. Admin force skips them. They give `next_allowed_at`.
- **Physical-send caps** (`rate.cap` per (appliance, control); `rate.appliance_cap` per appliance)
  can't be passed by force. They count attempts over a rolling window W:
  - `claimed` or `sending` always counts;
  - `sent` counts while `sent_at > now − W`;
  - `uncertain` counts while `latest_send > now − W`, where `latest_send` is `send_by`, plus 5 s for
    execute;
  - `not_sent` never counts.
  - An attempt's own row is excluded from its own checks. The reservation is released only by a
    proven `not_sent`.
- `min_interval_s` is enforced by the connector as well (for example PetKit's cooldown) and is never
  relaxed by force.

## S8. Readback (owner M3)

- The `observe` rule decides `observed`.
- **In-hub:** a reading counts when it comes from the attempt's binding and mapping version, from the
  same link session after `seq_at_send` or from a later session, at or before `observe_by`.
- **Self-sourced:** only reports bound to the attempt count (S16.3, S16.4). A report without
  `command_id` never counts. PetKit's "Fed" is a `last_fed_at` report that the connector ties to its
  own write's vendor record.
- **`not_applied`:** after a 10 s settle, a fenced reading shows another value and no further change
  arrives before `observe_by`.
- **Overlap:** the newest command wins. When a later command on the same control is handed off, the
  earlier non-final ones end `failed(superseded)`.

## S9. Result push (owner M3)

- Topic `_appliances/commands/<command_id>`, payload
  `CommandResult {command_id, state, reason?, at, value_observed?}`.
- `ap.client.wait(id, timeout)` waits for a final state by push, falling back to polling every 2 s.
- "Accepted, then pushed": no broker call waits on a device.

## S10. External changes and causes (owner M3)

- `report(..., cause=)` labels a change the connector made on its own:
  - `connector_schedule`: an automation armed by an authorized command;
  - `vendor_schedule`: a vendor-side schedule set through an admin control.
- An unexplained change against an active intent becomes `ControlOverride` when `alert_external` is
  set; otherwise it's recorded as `external_change`.

## S11. Policy (owner M3; S14 is M5's)

- **Guest control:**
  - the connector must be guest-shared (hub sharing);
  - the control must have `guest: true`, or a per-appliance guest switch set by an admin. For
    example, "Guests can feed" is off by default, and seeing PetKit never grants feeding.
  - Otherwise `not_shared` or `guest_not_allowed`.
- **Kinds:** `kind: state` commands from admins or guests become 24 h intents. `kind: action` commands are
  one-shot and logged.
- `confirm: "screen"` controls go through S14 only.

## S12. Registry (owner M5)

- **Lookup:** `appliances.registry.get(contract_id)` returns the effective contract (base merged with
  the extension). `allowed(appliance, control)` returns the static definition narrowed by the
  appliance's descriptor. Both M3's validator and `FakeAppliances` use `check_command`.
- **First-party:** `settings.FIRST_PARTY_PUBLISHERS`, together with `bindings.trusted_publisher`.
  - Only first-party publishers may declare base types.
  - Any verified publisher may declare extensions; they need admin approval.
  - Only first-party installs may command (S6).
- **Approval** is stored per (verified image digest, canonical schema digest). Admission (install,
  auto-update, rebuild, rollback, same-version reinstall) admits an image only when its pair is
  approved; otherwise the image is held. Validation uses the contract approved for the admitted
  image.
- **`ApplianceRef`** carries `type` (the base) and `extends` (the extension id or null). The binding
  stores the extension id, and the envelope's `contract` is that id.

## S13. Own-binding grant (owner M3)

A connector + UI app may read and command its own install's bound appliances with a ticket, with no
separate `appliances.*` grant. It's checked against the active binding on every call, so a rebind
removes it at once.

## S14. Screen confirmation (owner M5; M3's pipeline enforces it)

1. **Prepare.**
   - The app page calls `bdh.confirm({key, control, value, request_id})`, which posts to the hub
     shell.
   - The shell accepts it only from the app's frame on the app's origin. It POSTs
     `/appliances/confirm/prepare` on the hub origin, with the session cookie, CSRF and Origin.
   - The hub re-resolves the principal and checks the grant, sharing and the approved contract.
   - It creates a `Confirmation` with:
     - id, session key hash, user id and class;
     - install, `binding_gen`, `auth_epoch`;
     - key, control, value digest (S1), request_id;
     - expiry in 60 s, and `state = pending`.
   - The sheet's text comes from the hub, never from the app's message.
2. **Hold.** The hub shell draws the sheet and the hold button. The app is cross-origin and can't
   script it.
3. **Redeem.** The shell POSTs `/appliances/confirm/<id>/redeem` on the hub origin, with CSRF,
   Origin and `Sec-Fetch-Site: same-origin`.
   - In one transaction, under the appliance lock, `UPDATE … SET state='used' WHERE id AND
     state='pending' AND expires>now AND session AND user AND binding_gen=<current> AND
     auth_epoch=<current>`. Exactly one redeem wins; anything else is `refused(stale)`.
   - The hub then submits the command itself: `via=screen`, `confirmation=<id>`, the app as the
     submitting install, the value from the row. It passes the bound `binding_gen`/`auth_epoch` to
     accept (S15.2) and returns `command_id` to the frame.
4. **Pipeline rule.** A `confirm: "screen"` control needs a `used` confirmation that matches
   (install, key, control, value digest) and is linked to no other command (a unique FK). A page,
   tool or voice ticket alone is `refused(needs_screen)`.
5. **Voice.** A tool can only ask the hub to open the sheet on the kiosk the voice session runs on.
   The hold still happens on the screen.
6. **No shell.** `bdh.confirm` rejects with `no_shell`, and the page shows "Open on the hub to …".
7. **Sessions.** Anonymous guests get distinct server-backed sessions.
8. **Browser boundary.**
   - The proxy strips `Cookie` and `Authorization`.
   - The session cookie is `SameSite=Lax` and `HttpOnly`.
   - Prepare and redeem need the CSRF token and the hub `Origin`.
9. **Redaction.** Logs and audit show only the confirmation id's prefix; tickets and values are
   redacted.

## S15. Authority epoch, capture and the pre-write check (seam: 1; owner M5)

Normative text for `bdh-sdk/docs/appliance-seam.md`. M3 and M5 adopt it word for word.

### S15.1 Values

- `binding_gen`: the generation of the appliance's active Binding (M2).
- `auth_epoch`: a per-appliance integer. It is bumped in the same transaction as any change that could
  narrow who may command the appliance: guest sharing, "Guests can feed", a grant change, an unbind or
  rebind, or a sign-out that ends a ticket's session. M3's sharing and grant code bumps it too.

### S15.2 Capture at accept (never refreshed)

- **With a screen confirmation:**
  - Redeem returns the confirmation's bound `binding_gen` and `auth_epoch`, the values stored at
    prepare.
  - The pipeline's accept step takes **those exact values**. If they differ from the current values, it
    refuses the command with `refused(authority_changed)`.
- **Without a screen confirmation:** accept captures the current values once.
- In both cases the captured values are stored on the command and **never change for that command**. No
  step refreshes them.
- **Every attempt** carries the captured values. The per-attempt fence (seam §5a.4 `still(t)`) refuses
  with `refused(authority_changed)` if the current values differ.

### S15.3 Attempts and states

- Each attempt has an `attempt_id` that is unique per attempt. A command has at most one current
  attempt.
- The hub sends execute while the attempt is in **`sending`**. The command becomes `dispatched` only
  after the connector's dispatch ack, i.e. the execute response `accepted`.
- A retry creates a new attempt. The previous attempt stops being current.
- The signed execute body carries `command_id`, `attempt_id`, `binding_gen`, `auth_epoch` and `send_by`,
  inside the HMAC.

### S15.4 Pre-write check: `appliances.preflight(attempt_id, binding_gen, auth_epoch)`

The connector calls it after all its preflight vendor reads and **immediately before the first vendor
write byte**. The SDK accessor is `ap.preflight(cmd)`.

It passes only when **all** of these hold:
1. the attempt is the **current** attempt of its command, and is in `sending`;
2. `binding_gen` and `auth_epoch` equal the **current** values;
3. `now < send_by`;
4. the caller is the connector bound to that appliance, authenticated with its broker token.

Anything else refuses, and the connector makes **zero vendor writes**:

| Failure | Reason |
|---|---|
| attempt not current, or not in `sending` | `stale_attempt` |
| `binding_gen` or `auth_epoch` changed | `authority_changed` |
| deadline passed (hub or connector clock) | `deadline` |
| caller not the bound connector | `not_bound` |

Fail closed:
- A hub error, a 1 s timeout or an unreachable hub gives `refused(hub_unreachable)`, with zero writes.
- The connector returns the refusal as its execute response, and the SDK claim (§5a / §12.5) is finalised
  with it.

M3's in-hub transports (ESPHome/HA) run the same four checks inside the hub, immediately before their
write.

### S15.5 Tests

All through the real broker, with **no mock of preflight or accept**: the e2e harness, run once with a
headless SDK connector and once with M3's in-hub transport.
1. **Positive:** values unchanged → exactly one vendor write, and the command ends `dispatched`.
2. **Revoke before the vendor write:**
   - the vendor double blocks in a preflight read;
   - the test unshares (and, separately, rebinds);
   - the test releases the read;
   - expected: `refused(authority_changed)`, zero writes.
3. **`send_by` expiring before the vendor write:** a slow preflight read on the double → `refused(deadline)`,
   zero writes.
4. **Stale `attempt_id` after a retry:**
   - attempt 1 is delivered late, after the hub has made attempt 2 current;
   - attempt 1's preflight → `refused(stale_attempt)`, zero writes from attempt 1;
   - attempt 2 writes once.
5. **Barrier at accept:**
   - prepare, then redeem;
   - change authority (unshare, or an `auth_epoch` bump) after redeem and before submit;
   - expected: `refused(authority_changed)` at accept, zero vendor writes.
6. **Wrong caller:** another install's broker token calls preflight with a valid `attempt_id` → `not_bound`.
7. **Hub unreachable** at preflight → refused, zero writes.

## S16. Evidence that arrives before the ack (seam: 1; owner M5)

Normative text for `bdh-sdk/docs/appliance-seam.md`, after S15. M3 and M5 adopt it word for word.
It applies to self-sourced attempts (execute, S4/S15). M3's in-hub handoff is synchronous (the
handoff returning `sent` is the ack, S15.4), so it has no gap for an early report.

### S16.1 The problem

A self-sourced connector can report the result of its own write before its execute response (the
dispatch ack, S15.3) reaches the hub. Under S15 the attempt is still `sending` and the command still
`accepted` at that moment. Such a report must not be dropped, and it must not be counted against
the wrong attempt.

### S16.2 Execute responses

- The connector answers execute with exactly one of these:
  - `accepted`: it made the vendor write, or may have made it;
  - `confirmed` (SDK 0.67): the vendor's API positively confirmed the write. A connector that can
    return it declares `execute_results: 2` on every preflight. The hub takes it only from the permit
    holder that declared it, and only for a class-C control (`observe=None`); otherwise it counts as
    `accepted`. It settles the command `confirmed` at once;
  - `refused(reason)`: it made **zero** vendor writes;
  - `uncertain`: an SDK claim replay that can't tell, for example a `started` claim from an old boot.
- A class-C command answered `accepted` ends a final `dispatched` (S2). Classes A and B never settle
  from the execute response: they need evidence (S16.4).
- A connector never answers `refused` after any vendor write byte may have left. A vendor timeout or
  5xx after the request was written is `accepted`. The evidence (S16.4) then decides the outcome.

### S16.3 Reports bound to an attempt

- A report is bound to an attempt when it carries that attempt's `command_id` and `attempt_id`
  (`ap.report(..., command=cmd)` sets both).
- **Sample time.** A 0.67 connector's report declares `report_sample_time` and carries `sampled_at`,
  the time the vendor value was actually read (`ap.report(..., sampled_at=)`), not when a cached
  value was packaged. A 0.67 report without `sampled_at` is applied as data but is **never
  evidence**: a connector must pass it on every report that should settle a command (Gemstone's
  power and brightness polls, PetKit's feed record). An older connector's report counts from the
  hub's receipt time, or from its own `observed_at` when that is earlier.
- It counts only if it is authenticated: the caller is the attempt's install, by its broker token,
  with the attempt's `binding_gen` still the binding's generation. The appliance is the command's
  appliance.
- The hub applies an authenticated, bound report as an ordinary report (current values, history). It
  also **keeps it as evidence** on that attempt whenever it arrives: while the attempt is `sending`
  (before the ack), after the ack, or after a lost ack. Storing it never changes the command's state
  by itself.
- An unauthenticated report, or one bound to another command, appliance or install, is never
  evidence.
- A report that names an attempt the connector then refused (`refused`, zero writes) is a connector
  contract violation. The hub logs it and treats the refusal as indeterminate: the attempt becomes
  `uncertain`, and S16.5 applies. A `refused` result therefore never coexists with evidence.

### S16.4 What counts toward `observed`

- `observe_by` is fixed at accept: `send_by + observe.within` of the control. It never moves. The
  settle class and `observe` rule are frozen on the command at accept too; a rebuild mid-command
  doesn't change how it settles.
- Evidence on an attempt is eligible when:
  - its sample time (above) is at or after the command's `permitted_at` (the moment the permit
    holder got the write permit, S4), and at or before `observe_by`;
  - it comes from the binding generation and build the permit was granted to; and
  - its values satisfy the frozen `observe` rule (`equals` the value within `tolerance`, or
    `changes` on the named sensor).
- **Class A** (value match) counts attempt-bound reports and ordinary reports carrying the frozen
  sensor. It proves the appliance reads the value asked for after the permit, not cause.
- **Class B** (`changes`, attempt-bound) counts **only** reports bound to the attempt. An ordinary
  poll, an unrelated record or an ack never settles it: a `changes` rule can't tell the write's
  change from anyone else's, so only the record the write itself created proves it. This is how
  PetKit's "Fed" stays tied to the vendor's record id (12.3): the connector attaches `command=cmd`
  (and `sampled_at`) only to the feed record its own write created.
- Class C never settles from evidence (S16.2).
- Reconciliation reads stored evidence only, never the current value.

### S16.5 Reconciliation

- **On the ack** (`accepted`): in one transaction, the attempt becomes `sent` and the command
  `dispatched`. Then any matching evidence already stored makes the command `observed`, in the same
  transaction. A feed record seen before the ack still counts once the ack arrives.
- **Evidence after the ack:** a matching report moves a `dispatched` command to `observed`.
- **Lost ack** (a timeout or indeterminate reply after the request was written, an `uncertain`
  answer, or a startup sweep finding the attempt `sending`): the attempt becomes `uncertain`. The
  command stays open, never terminal, and the observe window runs from the command's `permitted_at`
  to `observe_by`. Matching evidence in that window makes it `observed`.
- **Closing:** a command still open at `observe_by` plus a 5 s grace for reports in flight ends
  `timed_out`. That is also how a lost ack without evidence ends.
- **A terminal result is never rewritten.** `observed`, `timed_out`, `refused(*)` and `failed(*)` are
  final. Evidence arriving after a terminal result is kept as data and changes nothing. A lost ack is
  never shown as `failed` and then `observed`.
- The command's state and the evidence check run under the appliance lock (S15 lock order: appliance,
  then command), so an ack, a report and the closing sweep can't interleave on one command.

### S16.6 Tests

All through the real broker, with no mock of the pipeline, preflight or report path: the e2e harness,
with a headless SDK connector and the vendor double.
1. **Report before ack:** the double reports the result (with `command=cmd`) and then holds the execute
   response 2 s. Expect `accepted` (attempt `sending`) with the evidence stored, then `observed` on the
   ack, with no `dispatched`-only final.
2. **Ack dropped, report arrives:** the harness drops the execute response after the write. Expect the
   attempt `uncertain`, the command open, then `observed` when the report lands before `observe_by`.
3. **Ack dropped, no report:** expect `timed_out` at `observe_by` plus the grace. Never `failed`, and
   no later state change when a late report arrives afterwards.
4. **Never `failed` then `observed`:** across tests 2 and 3, the command's state history (audit
   rows) never contains a terminal state followed by another state.
5. **Unauthenticated or misbound evidence:** a report with this `command_id` from another install,
   from the same install after a rebind (old `binding_gen`), for another appliance, or with an
   sample time before `permitted_at`, or a 0.67 report without `sampled_at`, doesn't count: the command
   ends `timed_out`.
6. **Refused with evidence:** a connector that reports with `command=cmd` and then answers `refused`
   gives `observed` (the attempt `uncertain`, a logged violation), never `refused`.
7. **PetKit:** the vendor double logs the feed record (tied to the write's record id) before the
   execute response. Expect "Fed" after the ack. Negative control: an external same-amount feed in
   the window with no record id still ends `timed_out` ("Not confirmed").
8. **Negative control for the harness:** with evidence stored only after the ack (the old rule), test
   1 ends `timed_out`, so the test can fail.


## Tests shared by both milestones

- `bdh_sdk/testing/seam_vectors.json` holds the shared vectors: commands with their expected
  `check_command` results, descriptor narrowing, S15 preflight outcomes and the S16 reconciliation
  cases. `FakeAppliances`, the hub validator and M3's pipeline tests all run them.
- **Real-broker e2e** (`appliances/tests/test_seam_e2e.py`): broker op → pipeline → `ExecuteTransport`
  → signed execute to a headless SDK connector in a subprocess → `report(command=)` → push → `wait`.
  It covers S14 (the cases in M5 plan §12.12), S15.5 and S16.6. The same scenarios run against
  `FakeAppliances`, and the results must be identical.

## Change log

- seam 1.3 (SDK 0.68): S1 adds the base type `laundry/1` (sensors only, no controls; washers, dryers and combos) and reserves the signal family `laundry_fault` for its two codes. Additive: no wire, envelope or existing-contract change.
- seam 1.2 (SDK 0.67): S2 adds the final state `confirmed`, the final class-C `dispatched` and the
  replay rule (credential before lookup, receipts bound to their caller). S16 adds the `confirmed`
  execute result, `sampled_at` sample times, the `permitted_at` cutoff (was `claimed_at`) and the
  class-B attempt-bound rule.

- seam 1.1: S1 adds the base type `generator/1` (sensors only, no controls; standby generators). Additive: no wire, envelope or existing-contract change.
- seam 1: first version (M3 + M5). Before co-sign: S4 write permit (lead ruling); M3 edits 1–5 (already_permitted in S2, permit for both transports, permit columns in M3's Command, the one retry case, guest intents).
