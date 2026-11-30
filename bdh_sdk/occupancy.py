"""Occupancy participants: apps that know what "away", "preparing" and "home" mean.

An orchestrator (a vacation app, or an outside one through the hub's
occupancy API) tells every participating app the lodge's new state and then
polls each one until it reports it is there. Each app decides for itself what
the state means for its own devices, e.g. the Frame app clears its photos off
the TVs before going away.

An app takes part by giving its :class:`~bdh_sdk.plugins.PluginSpec` both hooks:

- ``occupancy``: ``(state, request_id, arrival=None) -> None``. ``state`` is one
  of :data:`STATES`; ``arrival`` is an aware datetime (or None) when people
  are expected, sent with ``preparing``. The hub calls it with a short
  timeout, so record the request durably and do the work in the background.
  It must be idempotent: the same ``request_id`` may arrive twice when a reply
  is lost. A newer request replaces an older one. Raise
  :class:`OccupancyError` to refuse (e.g. "not set up").
- ``occupancy_status``: ``() -> OccupancyStatus``. Called like ``status``;
  answer from the app's own records, never from the devices.

``preparing`` means "people arrive at ``arrival``, be ready by then"; apps with
nothing different to do treat it like ``home``.
"""
from dataclasses import dataclass
from datetime import datetime, timezone

__all__ = [
    "AWAY", "PREPARING", "HOME", "STATES", "WORKING", "DONE", "PARTIAL", "FAILED", "PHASES",
    "MAX_DETAIL", "MAX_REQUEST_ID", "BadRequest", "OccupancyError", "OccupancyStatus", "parse_arrival",
    "status_value",
]

AWAY = "away"
PREPARING = "preparing"
HOME = "home"
STATES = (AWAY, PREPARING, HOME)

# working: still at it. done: there. partial: did what it could (some devices
# unreachable), the orchestrator carries on with a warning. failed: gave up.
WORKING = "working"
DONE = "done"
PARTIAL = "partial"
FAILED = "failed"
PHASES = (WORKING, DONE, PARTIAL, FAILED)

MAX_DETAIL = 300
MAX_REQUEST_ID = 64
MAX_LABEL = 40


class OccupancyError(Exception):
    """Raised by an ``occupancy`` hook to refuse a request; the message is shown."""


class BadRequest(ValueError):
    """The hub sent an occupancy request that isn't valid."""


@dataclass(frozen=True)
class OccupancyStatus:
    """Where an app is: the ``state`` it holds or is working toward, the
    ``request_id`` that asked for it (None if never asked), how far along it
    is and a short ``detail`` for people, e.g. "4 of 5 TVs cleared"."""

    state: str = HOME
    phase: str = DONE
    request_id: str | None = None
    detail: str = ""
    updated: datetime | None = None

    def __post_init__(self):
        if self.state not in STATES:
            raise ValueError(f"occupancy state must be one of {STATES}")
        if self.phase not in PHASES:
            raise ValueError(f"occupancy phase must be one of {PHASES}")
        if self.updated is not None and self.updated.tzinfo is None:
            raise ValueError("OccupancyStatus.updated must be timezone-aware")


def check_request(state, request_id):
    """Raise BadRequest unless ``state``/``request_id`` are a valid request."""
    if state not in STATES:
        raise BadRequest(f"occupancy state must be one of {STATES}")
    if (not isinstance(request_id, str) or not request_id or len(request_id) > MAX_REQUEST_ID
            or not request_id.isprintable()):
        raise BadRequest(f"occupancy request_id must be 1-{MAX_REQUEST_ID} printable chars")


def parse_arrival(value):
    """An ISO-8601 string (as sent over the wire) as an aware datetime, or None."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        when = value
    else:
        try:
            when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise BadRequest(f"occupancy arrival {value!r} is not an ISO datetime") from None
    if when.tzinfo is None:
        raise BadRequest("occupancy arrival must include a timezone")
    return when


def status_value(result):
    """An ``occupancy_status`` hook result as JSON."""
    if result is None:
        result = OccupancyStatus()
    if not isinstance(result, OccupancyStatus):
        raise TypeError(f"occupancy_status hook returned {type(result).__name__}")
    updated = result.updated.astimezone(timezone.utc) if result.updated else None
    return {
        "state": result.state,
        "phase": result.phase,
        "request_id": result.request_id,
        "detail": str(result.detail or "")[:MAX_DETAIL],
        "updated": updated.isoformat().replace("+00:00", "Z") if updated else None,
    }
