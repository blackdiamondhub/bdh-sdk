# Changelog

## 0.64.0b1 (2026-12-04)

- `events.flush()` and `events.reset()` no longer hang the event loop when an
  async handler finishes in the same loop pass the flush starts in. `_drain`
  now drops finished tasks itself and yields every pass, instead of waiting
  for their done-callbacks, which `gather()` over already-done tasks never let
  run. App test suites saw each later `reset()` wait out its 5 s timeout.
  Tests reproduce the timing and an AST guard rejects async `while` loops that
  await `gather()`/`wait()` without yielding.

## 0.63.0 (2026-12-04)

Promotes 0.63.0b1 to stable with no code changes.

- Shared press-and-hold button for physical or costly actions: `data-bdh-hold`,
  `bdh/hold.js` and `bdh/hold.css` loaded by the runtime `base.html`, and the
  `bdh.hold()` API (#94). See the README section "Hold buttons".
