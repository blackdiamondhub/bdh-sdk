# Changelog

## 0.65.0b1 (2026-12-06)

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

## 0.63.0 (2026-12-04)

Promotes 0.63.0b1 to stable with no code changes.

- Shared press-and-hold button for physical or costly actions: `data-bdh-hold`,
  `bdh/hold.js` and `bdh/hold.css` loaded by the runtime `base.html`, and the
  `bdh.hold()` API (#94). See the README section "Hold buttons".
