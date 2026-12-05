# Changelog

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
