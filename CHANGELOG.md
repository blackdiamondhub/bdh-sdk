# Changelog

## 0.66.0b1 (unreleased)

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
- **Consumers:** `ap.client` (`state`, `history`, `command`, `status`,
  `wait`, `next_allowed`) with permissions
  `appliances.read|history|control:<contract>`; `ap.ticket(request)`;
  `ap.result_text`. `command` retries a lost answer once with the same
  `request_id` and reports "Not confirmed" when the hub may have taken it.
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
