# Changelog

## 0.69.0b1 (unreleased)

- `bdh_sdk.network_routes` (#82 in bdh-app-device-control): `status(route)` and
  `set(route, tv, on, ticket=, request_id=)` for network routes the hub manages, e.g. Sun Peaks'
  "TVs via USA" UniFi traffic route. New permission `unifi.route:<route>`; `set` needs an admin's
  action ticket for exactly `{route, tv, on}` and is never retried (a lost answer is `unconfirmed`).
  The app never sees the UniFi key, the route or any MAC.
- `bdh.actionTicket({op, args, request_id})` in `embed.js`: asks the hub shell for an admin action
  ticket (the hub's `/_bdh/tickets/action`); guests get `not_admitted`.
- `FakeBroker` serves `network_routes.*` from a `MemoryRoutesBackend` (`broker.routes`).

## 0.68.3 (2026-12-30)

CI only; the `bdh_sdk` package is unchanged from 0.68.0.

- `app-ci.yml` (and the SDK's own `ci.yml`) call the hub's `stack-e2e.yml` at
  `a8f211b8` (hub#614). The stack test no longer counts the supervisor's hub-level
  probe as app traffic, and the `e2e_probe` app declares `min_hub=1` (hub#613).
  `hub-pin` fails on main until this pin moves (#149).

## 0.68.2 (2026-12-30)

CI only; the `bdh_sdk` package is unchanged from 0.68.0.

- `app-ci.yml` (and the SDK's own `ci.yml`) call the hub's `stack-e2e.yml` at
  `1ccd673a` (hub#612). Its stack lock runs the supervisor with container evidence
  (224da8cf), the app runtime on SDK 0.68.0 (2671537b) and the SDK at `v0` 7011fcb9.
  `hub-pin` failed on main until this pin moved (#147).

## 0.68.1 (2026-12-29)

CI only; the `bdh_sdk` package is unchanged from 0.68.0.

- `app-ci.yml` (and the SDK's own `ci.yml`) call the hub's `stack-e2e.yml` at
  `510cdff6` (hub#611). It includes hub#609, which sorts catalog versions in PEP 440
  order (before it, an app whose catalog has only beta entries, door_watch 0.1.0b1,
  failed stack-e2e, #144), and hub#611, whose e2e fake Home Assistant answers
  `list_for_display` so scoped `ha.call` works.
- New `hub-pin.yml` workflow (`.github/scripts/hub_pin.py`, on PRs, pushes and nightly): fails when that pin isn't a full
  SHA, the pins disagree, the pin isn't on hub main, or it is behind the newest hub
  commit that touched `stack-e2e.yml` or `tests/e2e/`. Skips with a warning only on an
  outage (rate limit, 5xx, network); access errors are retried anonymously and fail if
  they persist.

## 0.68.0 (2026-12-22)

- Final release of 0.68.0b1 and 0.68.0b2.
- `PluginSpec` without an account whose `settings` hold a non-`Setting` entry no longer raises `AttributeError` in `_check_account`; it reaches the hub's normal settings validation again (#142).

## 0.68.0b2 (2026-12-22)

- `account_accept` answers 400 for an integer deadline too large for a float. It used to raise `OverflowError` from `math.isfinite()` and answer 500. The range check now runs first.

## 0.68.0b1 (2026-12-22)

For the GE SmartHQ laundry connector (BlackDiamondHub#592). Needs the matching hub release for
the new broker ops; on an older hub the new calls fail closed as described.

- **Text-only alerts.** `Alert(message=..., tone="" | "warn")`: a pop-up with only text, no
  embedded page. `embed_url` is now optional; exactly one of `embed_url` and `message` is set.
  `message` is at most `MAX_MESSAGE` (400) characters; `tone` is one of `TONES`. Embedded alerts
  are unchanged. An older hub refuses a text-only alert.
- **`laundry/1`** base type (monitor-only) with `LAUNDRY_STATES`, `LAUNDRY_KINDS`,
  `LAUNDRY_PHASES`; the signal family `laundry_fault` is reserved for the codes
  `drain_timeout` and `laundry_fault`. Seam 1.3.
- **`ApplianceRef.binding_gen`** (optional int) round-trips.
- **Connector accounts.** `PluginSpec(account=, account_accept=, account_settings=)` and the
  `account` / `account_accept` remote hooks: signed admin only (`identity.signed_admin`, which
  needs a literal `staff: true` and the new `HubUser.uid`; `HubUser.is_staff` is unchanged), a
  finite epoch-ms signed deadline (else 400; one that passes while the request waits for the
  worker is answered outcome `stale`, reason `expired`, and the app isn't called), and failures
  logged by class name only (never the code). The remote manifest lists `account_settings` for
  account-enabled plugins only.
  `AccountState` (with the optional `machines` list and `machines_cred_rev`), `AccountResult`
  (with `retry_at`, required for `busy`, `daily_limit`, `too_soon` and `too_many`) and
  `normalize_code()` (6 digits; spaces and dashes stripped).
- **Speakers.** `announce(..., respect_quiet_hours=True)` asks the hub to skip speakers in quiet
  hours (`QUIET`, or `"quiet"` without `detail`). `NotSent` is raised when the broker
  connection was refused, so the hub can't have played it.
- **`bdh_sdk.quiet_hours.now()`** reads the hub's quiet hours (`hub.quiet_hours`); raises
  `Unavailable` when it can't.
- **Fenced secrets.** `secrets.set(name, value, rev=, cred_rev=)` returns a `SetResult`
  (`written`, `same`, `conflict`, `cred_changed`); `secrets.get_record(name)` returns a
  `Record(value, rev, cred_rev)`. A fenced write first probes the read-only
  `secrets.get_record`, so a hub without them raises `secrets.Unsupported` before any write.
  A versioned secret can't be deleted (`ValueError`; the hub answers `versioned`).
  `FakeBroker` and the memory backend follow the hub's rule, and `FakeAppliances.mine()`
  reports `binding_gen`.

## 0.67.2b1 (2026-12-16)

- **Secret-looking query values never reach a log line** (bdh-app-voice#47). uvicorn logs
  every websocket handshake with its full query string (`"WebSocket /path?..." [accepted]`,
  `... 403`) even with `access_log=False`, so the display's signed screen id
  (`/voice/api/listen?...&screen=...`) sat in the voice container's log. New
  `bdh_sdk.logredact`: `redact(text)` replaces the value of each query parameter whose
  name is secret-looking with `[redacted]` and keeps the name. The rule is anchored on
  names, not URL structure: a name counts wherever it follows a boundary (start,
  whitespace, `? & # ; / ! " ' ( , =`, or `%3F %26 %23 %2F %3B`) and is followed by `=`
  or `%3D`, so queries, fragments, hash routes and nested redirect targets are all
  covered. A value runs to a raw `&`, `#`, whitespace, `"`, `'`, `<`, `>` or the end (a
  `%26`, `;`, `?` or backslash inside it is part of it); after `%3D` it also stops at
  `%26` and `%23`. A name is secret if, percent-decoded, it is one of the exact names
  (`screen`, `sig`, `code`, `pin`, `otp`, `session`, `ticket`, `token`, `key`, `secret`,
  ...) or one of its words, split on `_ - . ~ +` and camelCase, is one (`api_key`,
  `apiKey`, `X-Amz-Signature`, `id-token`); `keyboard`, `author`, `pinned` are not.
  Idempotent. The vectors are `bdh_sdk/testing/logredact_vectors.json`, shared with the
  hub MCP and the BDH Display.
- Redaction is on output only: `RedactFormatter` wraps a handler's formatter and
  redacts the text it produces; log records are never changed, so other handlers see
  them as logged. The runtime wraps uvicorn's formatters
  (`log_config=logredact.uvicorn_log_config()`), the Django console handler's, and the
  headless root handlers' (`logredact.protect(handler)`). A line with no `=` or `%3D` is
  not scanned. A handler an app adds itself is its own to protect.
- `identity.verify` logs a replayed signature's path without its query.
- Limits: a value logged without a `name=` before it (a bare token in a message, a header
  dump) is not recognised; neither is a name outside the list, nor doubly encoded
  nesting (`%253F`), nor a name after a non-boundary character (`x:token=`). A secret
  value containing a raw `'` ends at it, so the rest of that value is logged. Lines written before this
  version are not rewritten; they age out with the normal app update and Docker log
  rotation.

## 0.67.1 (2026-12-12)

The reviewed 0.67.0 final. **0.67.0 was published early**: the release workflow publishes
on a push to `release/*`, and the first push of the `release/0.67.0` branch released
0.67.0 from commit 5c4fd11 (and moved `v0` there) before review. That 0.67.0 has the
correlation-id change below except that a command with **no** correlation id kept none
in the fake (the hub gives it a fresh UUID), and it has neither the vendored
Bootstrap/Font Awesome nor the off-host lint. The v0.67.0 tag and release are left as
they are; use 0.67.1. The hub, supervisor and apps pin 0.67.1.

Everything listed under 0.67.0 below is in 0.67.1.

## 0.67.0 (2026-12-12, published early from 5c4fd11; see 0.67.1)

Final of 0.67.0b1 and 0.67.0b2 (below), and the first final since 0.64.1, so it also
finalises 0.65.0b2 to 0.66.0b4. All 29 stable apps were checked at their stable tags
(lint, `hub_smoke`, their tests on hub main) with 0.67.0 and with the hub's 0.66.0b4:
identical results.

- **`FakeAppliances` keeps the correlation id as the hub does.** A UUID is kept (as the
  hub writes it), any other id becomes `uuid5(NAMESPACE_URL, "bdh:<sending app>:<id>")`
  (`appliances.control.consumer._correlation`), and no id gets a fresh UUID, as the hub's
  pipeline does. The connector's
  Execute and the command record carry that, so an app matching its own non-UUID id
  against what comes back fails against the fake as it would on a hub (Gemstone 0.3.0b6).
- **Rollout:** the hub's vid gate (M8) merges only after stable Gemstone and PetKit
  built on 0.67.0 are installed at both sites; the hub's pin to 0.67.0 rides with it.
- **The runtime serves Bootstrap 5.3.3 and Font Awesome 6.0.0-beta3 itself**
  (`runtime/static/vendor/`, the hub's copies byte for byte); `base.html` no longer loads
  them from cdn.jsdelivr.net and cdnjs, so an app page renders when a CDN or its DNS is
  down (cdn.jsdelivr.net answered NXDOMAIN on Mercer Island's resolvers, 2026-12-12).
  Pages that don't extend `base.html` can use `{% static 'vendor/...' %}` too.
- **`bdh_sdk.lint` reports off-host assets**: a `<link href>`, `<script src>` or CSS
  `@import`/`url()` pointing at another host. A warning in this release (exit status
  unchanged), since flights, frame, inventory, restaurants, shuttle, timers and
  vacation_mode still load from CDNs; `bdh-lint: allow-offhost` skips a line.

## 0.67.0b2

Test tooling only: no runtime or wire change.

- **`FakeAppliances` settles from readings, as the hub does (§13.3).** A report that
  names no command now settles an open class-A (value-match) command when it carries
  the command's frozen sensor, was sampled within `permitted_at` .. `observe_by`
  (`sampled_at` on a 0.67 report; the receipt time, or an earlier `observed_at`, on an
  older one) and arrives through the command's binding. It is stored on the permit
  holder and waits for that attempt's ack. Class B (attempt-bound, a Fed) still needs
  the attempt's own correlated report, and a rebind before the reconcile settles
  nothing. Before this, the fake counted only reports naming the command, so an app
  could not show a power change settling as observed against it.
- Seam vectors: seven `S13.3` reconcile cases for plain readings.

## 0.67.0b1

Appliances: the hub execute path (M5 H2) and the M8 visitor-id gate. Ship to apps only
on a hub that runs H2 (BlackDiamondHub #568 or later).

- **Results:** a new execute result `Confirmed` (wire `"confirmed"`, "the vendor's API
  positively confirmed this write"). A connector returning it declares
  `execute_results: 2` on every preflight; the hub takes it only for a control with
  `observe=None` (class C) from the permit holder, otherwise it counts as `Accepted`.
  `confirmed` is a new final state (`STATES`, `FINAL_STATES`); a reader at
  `reasons: 1` sees it as a final `dispatched` ("Sent").
- **Reasons:** `paused` (control paused for maintenance) in `LINK_REASONS` and
  `REASON_WORDS`. `command`, `command_status` and `open_commands` send `reasons: 2`.
- **Authority fence:** `preflight` refuses a permit without the hub's authority
  (`hub_unreachable`) or with a different one (`authority_changed`).
- **`report(..., sampled_at=)`:** the time the vendor value was sampled. On a 0.67 hub a
  report without it isn't evidence that settles a command (§13.3).
- **`ControlDef.observe` is required** (breaking for contracts that omit it): `None` for
  a control with no sensor, else a dict. A control without the key is refused, so
  nothing becomes "no sensor" by omission. `ControlDef.settle_class` gives the §13.1
  class (`SETTLE_VALUE_MATCH` "A", `SETTLE_ATTEMPT_BOUND` "B", `SETTLE_NO_SENSOR` "C").
- **Tickets carry the visitor id:** `ap.ticket(request)` returns an `ap.Ticket` (a `str`)
  with `.vid`, from the hub's signed identity (`request.bdh_visitor_id`, new).
  `client.command` (and the reads that take a ticket) send it as `vid`; pass
  `vid=` for a plain-string ticket. Hubs with the M8 gate answer a page ticket without
  its session's vid `bad_ticket`, so apps must be rebuilt on 0.67 before it ships.
- **`FakeAppliances`:** settles like the hub (`confirmed`, final `dispatched`, sample
  times, frozen settle class and observe rule per command), and requires the vid
  (`require_vid`; `vid(session)`, `ticket_vid(ticket)`). `confirm()` and the seam
  vectors send it. It checks the credential and vid before a request id's receipt
  and replays a receipt only to the caller that made it, as the hub does.
- **Rollout (lead ruling):** the bdh-supervisor runtime pin to 0.67 stays held. The
  Gemstone and PetKit betas must pass `sampled_at` (Gemstone's power settle, PetKit's
  correlated "Fed") before any runtime-only rebuild. The hub's vid gate merges only
  after SDK 0.67.0 final **and** stable Gemstone and PetKit images built on it are
  installed at both sites.

## 0.66.0b4

- **Appliances, `generator/1`:** a new base type for standby generators,
  sensors only (no controls). `online` and `state` are required; `state` is one
  of `GENERATOR_STATES`, `exercise_result` one of `EXERCISE_RESULTS`, and
  `utility_lost` is set only from vendor evidence (otherwise null). Connectors
  extend it (`generac.generator/1`) for vendor-only fields.

## Unreleased (workflow only)

- **App release base:** `app-release.yml` now picks the runtime base itself
  (`hub-api-<N>-beta` for a pre-release, `hub-api-<N>` for a final version, or
  `runtime_channel`) and passes it to `app_artifacts.sh` as its base argument.
  The builder comes from `sdk_ref` (default `v0`), and builders before 0.65.0b3
  ignore `BDH_RUNTIME_CHANNEL`, so a beta app needing a beta SDK still failed to
  lock on the stable base (bdh-app-appliances 0.1.0b2).

## 0.66.0b3

- **Lint, connector split on the hub side:** `plugin.py` may import
  `<app>.connector.contract` so the PluginSpec can declare its contract
  extensions, and nothing else of the connector (not `reads`). Importing it runs
  `connector/__init__.py` and `connector/contract.py` on the hub, so every
  import anywhere in those two files (top level or in a function, lazy or not)
  must be the standard library or `bdh_sdk`, and the contract must be the single
  module `contract.py`, not a package. In those three files any use of
  `importlib` (an import, an alias or an attribute) or `__import__` is an error,
  whatever it loads. The lint reads source; it isn't a sandbox.
- **Connector template:** `connector/__init__.py` imports nothing and
  `PluginSpec.connector` names the module with `execute`
  (`"<app>.connector.execute"`). Existing connectors whose `__init__.py` loads
  `execute` lazily point `connector` at that module instead.

## 0.66.0b2

- **Hold button:** losing pointer capture no longer cancels a hold. Chrome can drop a
  mouse's capture on the next move with the button still down, which cancelled the hold
  as `cancel`; the hold now carries on without capture (moves past the slop and leaving
  the button still cancel as `slide`) and ends on `pointerup`, `pointercancel`, a
  removed or disabled button (`invalid`), or a capture lost with nothing pressed.
  A still pointer sends no more events once capture is gone, so the hold re-checks the
  last pointer point on scroll, resize, page changes and just before it acts: a button
  scrolled or pushed out from under the pointer cancels as `slide`, one covered by
  something else as `invalid`.

## 0.66.0b1

The appliance model for connectors that talk to their own vendor, and
appliance control (BDH M5 with M3; seam `docs/appliance-seam.md`, `seam: 1`,
co-signed). Needs a hub with the matching broker ops before apps use it.

- **Capabilities.** A connector may have pages, tiles and tools. `kind` is
  derived; the manifest carries `capabilities` (`ui`, `tools`,
  `connector`), `sources` (`bridge`, `self`, `hybrid`), `extensions` and
  `requires`.
- **Contracts** (`bdh_sdk.appliance_contracts`): the base types `lights/1`
  and `pet_feeder/1` join `water_heater/1` and `heat_pump/1` with controls;
  apps add namespaced `Extension`s. `check_command` is shared with the hub.
- **Connectors:** `ap.register`, `ap.mine`, `ap.describe`; `execute` with
  `ap.preflight` (the hub's one write permit per command), served as the
  signed `POST /_bdh/appliances/execute` with a local command store and the
  image/version/binding fence; `ap.report(..., command=cmd)` as evidence.
  `ap.preflight` checks `send_by` again after the hub's answer and the
  permit's commit: a late one is `Refused("deadline")`, with no write and
  the permit still used.
- **Consumers:** `ap.client` (`state`, `history`, `command`, `status`,
  `wait`, `next_allowed`) with permissions
  `appliances.read|history|control:<contract>`; `ap.ticket(request)`;
  `ap.result_text`. `command` retries a lost answer once with the same
  `request_id` and reports "Not confirmed" when the hub may have taken it.
  After a maybe-sent attempt, only a command or a refusal the hub marks as
  the replay of that `request_id` (`replayed: true` plus the same
  `request_id`) settles it; a readable 4xx or a fresh refusal on the retry
  stays "Not confirmed". The fake hub marks its replays the same way.
  `CommandResult.from_dict` rejects any state but `refused` without a valid
  `command_id` (a refusal may have none, never a bad one); such an answer is
  malformed, so maybe sent. Every reply, first or retry, goes through one
  check: a valid result and, when the hub echoes a `request_id`, ours; an
  answer for another request is malformed too.
- **rpc:** `BrokerError.maybe_sent` (keyword-only). Only a connection that
  was never made, or a readable 4xx error, is "not sent"; a timeout or reset
  once connected, a 5xx, or an answer that can't be read (truncated, not
  JSON, a 200 without `ok`) may have been acted on. The client connects with
  `http.client` so the two are told apart.
- **embed.js:** `bdh.ticket({key, control, value})` and
  `bdh.confirm({key, control, value})` through the hub shell; a string
  `bdh.confirm(message)` is unchanged.
- **Control translation** for bridge connectors (`ClimateCmd`, `SelectCmd`,
  M3).
- **Testing:** `FakeAppliances`, `ExecuteHarness`, `VendorDouble` and the
  shared seam vectors. `bdh_sdk.testing` is now a package (imports are
  unchanged).
- **Scaffold:** `--connector [--no-ui]` writes a connector + UI starter.
- **Lint:** the connector/UI import split.
- **Displays:** `displays.status()` adds `screens`: each enrolled wall screen by its stable
  id and name, with its newest signed render sample from BDH Display 1.19
  (`observed_at`, `received_at`, `eligible`, `data`) or `None`. Only samples
  whose HMAC checked out on the hub get here; `eligible` is False for one
  that echoes no recent hub nonce or was over 90 s old on arrival (never
  count it toward an action). Screens are never joined to `clients` by IP.
  Older hubs read as `screens == []`. `FakeBroker.screens` sets them in
  tests. For the unifi_screens frozen-screen reboot (0.2.0b1).

## 0.65.0b5 (2026-12-06)

Includes everything in 0.65.0b4 below.

Homepage row steppers (blackdiamondhub/bdh-sdk#117, bdh-app-speakers#22).

- `Stepper(down, up, text, icon="")` and `StatusRow.stepper`: a
  `[down] text [up]` control on a second line under a status row, e.g.
  volume in 5% steps. `text` is at most `STEPPER_TEXT_MAX` (8) characters;
  a row with a stepper has at most `STEPPER_MAX_ACTIONS` (2) actions; the
  two ids are slugs distinct from each other and from the row's actions.
  A stepper that breaks a rule is dropped and its row is kept. Stepper ids
  reach `run_action` only from the homepage, never from the assistant.
- `Action.disabled`: drawn but not pressable; the hub refuses it. On the
  wire `"disabled": true` appears only when set, so existing statuses are
  byte-identical.
- `Status.fresh` (default True): False tells the homepage the status was
  built from older or partial data (`"fresh": false` on the wire).
- `bdh_sdk.hooks.clean_action(d)` / `clean_stepper(d, row_action_ids)`: the
  wire rules, shared as test vectors with the hub. Flags must be real bools
  (no coercion): an action with `primary=1` is now dropped.
- `bdh_sdk.testing.status_wire(status)`: the wire dict, raising
  `StatusDropped` when a row, action or stepper would be left out (the
  class of bug behind bdh-app-speakers#22, where every row was dropped).
- `bdh_sdk.settings.strict(deadline=None)`: inside it saved settings are
  read from the hub now (`SettingsLookup.fresh`), and a failure raises
  `SettingsUnavailable` instead of using a cached value.
- `rpc.Client.call(..., deadline=)` and `deadline=` on `ha.get_entity_state`,
  `ha.call_service` and `ha.get_all_states`: one monotonic deadline for the
  whole call, retries included; a reply still arriving at the deadline is
  cut off. Writes are still never retried. `AppState.get(key, default,
  deadline=)` passes it to the broker state read.

## 0.65.0b4 (2026-12-06)

Includes everything in 0.65.0b3 below.

- Scoped Home Assistant calls (`bdh_sdk.ha_scope`). An `ha.call` grant can now
  name what it may reach: `ha.call:<domain>.<service>@<target>`, where the
  target is one entity (`@switch.office_tv_socket_1`), entities the admin
  picks on the hub (`@pick:switch.*`, with `<domain>.*` meaning only the
  reviewed services of that domain), scenes the admin approves one at a time
  (`scene.turn_on@approve:scene`) or `@none` for a reviewed service that takes
  no entity (`notify.mobile_app_<name>`). An optional `<instance>:` prefix
  scopes it to another Home Assistant. Only services in the reviewed table
  can be scoped; scenes, scripts, automations and `input_*` helpers can't be
  picked. The unscoped `ha.call:<domain>.<service>` still parses (legacy) so
  older manifests load; hubs refuse it once every catalog app has moved.
- `check_call` validates a call against the table: typed fields, unknown
  fields refused, targets only in `entity_id` (a string or a list of 1-20;
  no comma lists, `all`, globs or templates), no `entity_id`/`target`/
  `area_id`/`device_id`/`floor_id`/`label_id` in the service data, and
  `media_player.join`'s `group_members` checked as targets too. Notify takes
  only `title` (<=120) and `message` (<=1000); no `data`, and a `message`
  that the companion app would run as a command (`clear_notification`,
  `request_location_update`, `TTS`, `command_*`, or any lone
  `snake_case` token) is refused. Every wrong JSON type in service data
  (null, array, object, a number too big for a float) is `malformed`.
- Where a legacy and a scoped grant name the same service, the scoped
  grants decide (`ha_scope.governing`); a legacy grant overlapping scoped
  ones that can't apply (another instance, or invalid) is refused as
  `ambiguous_grant`.
- `ha.get_tts` fetches only a file directly under `/api/tts_proxy/` on Home
  Assistant's own origin, and follows no redirects.
- A refused call raises `PermissionDenied` with `reason` (`out_of_scope`,
  `indirect_target`, `unknown_field`, ...) and `entity_name`.
  `ha.call_service(..., path="on_demand:<name>")` tags the app feature
  making the call; `ha.allowed_targets(domain, service)` lists what the
  admin chose (None from an older hub).
- `PluginSpec` takes `min_hub` (required, >= 1, with scoped grants; a hub
  older than that won't install the version) and `ha_paths` (the features
  that call HA). Both appear in the manifest only when set. A manifest may
  not mix scoped and unscoped `ha.call` grants.
- `ha.ws_commands` is no longer available to apps (it reached all of Home
  Assistant): the broker backend raises `HAError`. The hub still uses it
  in-process. No app called it.
- `ha.get_static` stays on Home Assistant's own scheme, host and port (no
  absolute URLs, `//host`, user info, `..` or empty segments, also when
  percent-encoded) and doesn't follow redirects.
- `FakeBroker` enforces scoped grants like the hub: `pick()` plays the
  admin's picks, `ha_legacy_ok = False` plays a hub that refuses legacy
  grants, and refusals carry `reason`/`entity_name`.
- The runtime announces its container to the hub at startup (one read of
  its own state keys, `state.keys`, which needs no grant; not `hub.brand`,
  which hubs answered with a 500), so after an update the hub settles the app's Home
  Assistant access without waiting for its first real call.

## 0.65.0b3 (2026-12-06)

- Settings: a `text` setting type (`bdh_sdk.plugins.TEXT`) for one paragraph
  of plain text, with a required `max_length` (1-2000) and an optional
  `placeholder` (blackdiamondhub/bdh-app-voice#41). A `text` row with missing
  or malformed bounds raises when the spec is built; `max_length` and
  `placeholder` on any other type raise too.
- `bdh_sdk.settings.normalize_text(value, max_length)` (and `clean_text`):
  the one normalisation rule, used by `Setting.parse` for `text` rows ("Too
  long: 328 characters, 300 at most.", "Must be text.") and by apps when
  they read the value back. Text with a lone surrogate is invalid.
- `Setting(site_facts_note=True)`: asks the hub to show what it already
  tells apps about the place under the field. Default off.
- Manifest (`/_bdh/manifest`): `text` rows carry `max_length` and
  `placeholder`; a row with the note carries `site_facts_note: true`. Rows
  of the other types are byte-identical to 0.65.0b2. A hub without `text`
  support drops the row.
- `bdh/textsetting.js`: the Settings page counter (ES5). Enter is cancelled
  at keydown and beforeinput (not while an IME composes); an on-screen
  keyboard must ask with a cancelable keydown first. Any other line break
  becomes a space with a note. It sizes the field under either box-sizing,
  and sizes a field hidden at load when it is shown or focused. Comes with
  `bdh_sdk/text_vectors.json` shared by the Python and browser parity tests.
- App image builds (`builder/app_artifacts.sh`, used by `app-ci.yml` and
  `app-release.yml`) pick the runtime base the catalog will build on: a
  pre-release app version locks and smoke-tests on
  `bdh-app-runtime:hub-api-<N>-beta` (falling back to `hub-api-<N>` only
  when the beta tag is missing; any other pull error fails the job), a final
  one on `hub-api-<N>`. Before, both always used
  the stable base, so a beta app needing a beta SDK couldn't be released.
  New `runtime_channel` input (`auto`, `stable`, `beta`); the base used is
  written to `base.txt` and shown in the job summary.

## 0.65.0b2 (2026-12-06)

- Settings: an opt-in wide layout for table-heavy pages (#100, UI rule 45).
  Fill `{% block hst_main_class %} hst-wide{% endblock %}` and the content
  fills the shell at 1920 (up to 1864 px), left-aligned; the heading
  paragraph, `.hst-note` and `.hst-prose` stay at most 900 px. Form pages keep
  900 px, and below 761 px both are the same.
- `python -m bdh_sdk.lint` also fails on a page that sets its own `max-width`
  on `.hst-main` (cameras popups, gemstone settings: move them to `hst-wide`
  before this reaches `v0`). It reads selectors and declarations: a rule
  whose last compound is the column (`.hst-main[data-x]`, `:is(.hst-main)`)
  counts, and one that styles another element (`:has(.hst-main)`,
  `:not(.hst-main)`, `.hst-main p`) or sets `--max-width` doesn't. A comment
  inside a selector is nothing (`.hst-main/**/.page` is one compound), nested
  CSS counts (the parent's own declarations and `&` rules), and one-colon
  pseudo-elements (`:before`, `:after`, `:first-line`, `:first-letter`) are
  not the column.
- Settings buttons: a disabled `.hst-btn` has no fill, grey text and a grey
  outline instead of 40 % opacity; an enabled ghost button uses the full text
  colour; a link styled `.hst-btn` centres its label (#95).
- Settings header: fixed button labels never wrap (`.hst-btn` is `nowrap`
  and at most its column wide). A label built from data, such as
  `Connect {{ appliance.name }}`, takes `.hst-btn.wrap`: it wraps inside its
  column and the button grows from 48 px to fit. A
  `.hst-head` that starts with its title block wraps: the actions sit
  top-right beside the title, or on their own row below it, left-aligned,
  when they don't fit (phones), so the paragraph keeps the full width.
- Settings rows wrap at every width: controls wider than the row drop below
  the label and wrap among themselves (the label still gives way first, as
  before). `.hst-card` hides overflow, so a long row of buttons used to be
  cut off on a phone.
- Touch targets are at least 48x48 like the hub's (UI rule 1): `.hst-btn`,
  `.hst-in`, the `.hst-tog` tap box, `.hst-reset`, `.hst-app` links, the
  toolbar's `.navbar-toggle-btn`, `bdh.confirm` buttons and the copied
  navbar styles were 34-44 px.
- The scroll-down chevron treats a viewport at most 600 px wide **or at most
  500 px tall** as a phone, so a phone turned sideways gets no chevron (#111,
  UI rule 23). `bdh/scrollhint.js` is byte-identical to the hub's again
  (BlackDiamondHub `fix/scrollhint-landscape-phone`).

## 0.64.0 (2026-12-06)

Promotes 0.64.0b4 to stable with no code changes (soaked on Mercer Island
since 2026-12-05). What's new since 0.63.1, detailed in the beta entries below:

- Compact hold buttons wrap their second line instead of cutting it with an
  ellipsis (0.64.0b2). The hub's temporary override can go once it pins this.
- The runtime caps concurrent HTTP requests: 16 run, up to 32 wait up to 5 s,
  the rest get `503` with `Retry-After: 2` (`BDH_MAX_REQUESTS`, 1-32;
  0.64.0b2).
- A database that fails to open at startup logs the SQLite code and the data
  volume's free space first (0.64.0b3).
- The scroll-down chevron matches the hub's placement rules again (0.64.0b4).
- `events.flush()`/`reset()` no longer hang when a handler finishes in the
  same loop pass (0.64.0b1).

## 0.64.0b4 (2026-12-05)

- The runtime's scroll-down chevron (`bdh/scrollhint.js`) is byte-identical
  to the hub's again (BlackDiamondHub `fix/scrollhint-placement`): it is
  never placed over text or a control (the hub's #487 overlap check, now
  including `audio[controls]`, `video[controls]` and fixed controls inside
  an `overflow:hidden` wrapper, which only a transform, filter, perspective,
  `contain` or `backdrop-filter` holds, not `container-type`), ignores
  decorative `aria-hidden` and fixed art (#512), keeps one side of the page
  (right preferred) without crossing a card edge, with only content that can
  scroll under it deciding the side (a top toolbar's switch doesn't push it
  left; the side is picked once per page and viewport width, so scrolling
  and rescans never move it), falls back to a bottom fade when no gutter
  fits, never shows on phones and hides at the end of the scroll (#105).

## 0.64.0b3 (2026-12-05)

- When the runtime's database fails to open at startup (in Django setup or
  `migrate`), it logs one line with the SQLite extended code and the free
  space and inodes on the data volume before the original traceback, e.g.
  `SQLite error at startup: SQLITE_IOERR_SHMSIZE; /data: 0 bytes and 1200
  inodes free; the data volume (or the disk under it) is full` ("possible
  cause: low space" under 1 MiB; no exception text). The report is best
  effort and never replaces the original error. A stopped app leaves its WAL
  and `-shm` files (uvicorn re-raises SIGTERM, so nothing closes the
  database), and the next start's WAL recovery truncates `-shm` and grows it
  again, so a full disk shows up there as a bare `disk I/O error` in
  `migrate`. Tests hand the database over between runtimes 20 times while
  the old one still has it open, and fail a WAL recovery with a write cap to
  check the message.

## 0.64.0b2 (2026-12-05)

- The compact hold button wraps instead of cutting text: when the label and
  its second line don't fit on one line, the second line goes under the label
  and the button grows taller. No hold style uses an ellipsis or one-line
  clipping any more (a CSS check and a rendered check at 390 and 1920 px). The
  hub's temporary override can go once it pins this SDK.
- The runtime caps concurrent HTTP requests (`bdh_sdk.runtime.limits`). Each
  request is a thread and threads count against the container's pids limit
  (128), so a burst of ~100 requests used to fail with `can't start new
  thread` and 500s. Now at most 16 run at once (`BDH_MAX_REQUESTS`, 1-32), up
  to 32 more wait up to 5 s (a request whose connection closes leaves the
  queue; queued bodies are buffered up to 1 MiB each, 4 MiB in all), and
  the rest get `503` with `Retry-After: 2`. `GET`/`HEAD /_bdh/health` is never
  queued; websockets aren't counted. Apps that start threads per request must
  bound their own pools (README, "Running in a container"). A stress test
  serves a real app under a simulated pids limit, including clients that
  disconnect while queued or while their request runs.

## 0.64.0b1 (2026-12-04)

- `events.flush()` and `events.reset()` no longer hang the event loop when an
  async handler finishes in the same loop pass the flush starts in. `_drain`
  now drops finished tasks itself and yields every pass, instead of waiting
  for their done-callbacks, which `gather()` over already-done tasks never let
  run. App test suites saw each later `reset()` wait out its 5 s timeout.
  A test reproduces the timing.

## 0.63.1 (2026-12-05)

Maintenance release from release/0.63 (0.63.0 plus one CI fix; no runtime change).

- `app-ci.yml`: the Selenium job runs on Postgres with the hub's real settings, and
  a guard runner refuses live-server/Selenium tests on in-memory SQLite or any
  database but Postgres (#102, #103). Fixes the TransactionManagementError /
  timeout flakes in app Selenium jobs.
- `release.yml`: also releases from `release/*` branches; the major tag (`v0`)
  moves only for the newest stable version.

## 0.63.0 (2026-12-04)

Promotes 0.63.0b1 to stable with no code changes.

- Shared press-and-hold button for physical or costly actions: `data-bdh-hold`,
  `bdh/hold.js` and `bdh/hold.css` loaded by the runtime `base.html`, and the
  `bdh.hold()` API (#94). See the README section "Hold buttons".
