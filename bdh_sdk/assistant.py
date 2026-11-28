"""The voice assistant's on/off switch.

The hub keeps one switch for the voice assistant (the screen's "Voice
assistant" button in the top bar, Settings → Voice assistant for owners).
Off means the wall screens stop listening for the wake word altogether: the
voice app closes their listen sockets and the screens release the mic they
opened for it. It only covers the assistant; other mic users (the cameras'
talk-back) are unaffected. It stays off until someone turns it back on.

:func:`status` is open to every app. :func:`set_enabled` needs the
``assistant.control`` permission (e.g. the stays app turning the assistant
back on for the next guests). Each change records who made it
(``source``: ``screen``, ``owner``, ``app:<id>``...) and when.
"""
from dataclasses import dataclass
from datetime import datetime

__all__ = ["CONTROL", "MAX_REASON", "AssistantState", "set_enabled", "status"]

CONTROL = "assistant.control"
MAX_REASON = 120


@dataclass(frozen=True)
class AssistantState:
    """Whether the assistant is on, and the last change (None if never changed)."""

    enabled: bool
    changed_at: datetime | None = None
    source: str = ""
    reason: str = ""


def _state(raw):
    raw = raw if isinstance(raw, dict) else {}
    when = raw.get("changed_at")
    return AssistantState(
        enabled=raw.get("enabled") is not False,
        changed_at=datetime.fromisoformat(when) if isinstance(when, str) and when else None,
        source=str(raw.get("source") or ""),
        reason=str(raw.get("reason") or ""),
    )


def status():
    """The hub's :class:`AssistantState`. Raises :class:`bdh_sdk.rpc.BrokerError`
    if the hub can't say (``code == "not_found"`` on hubs without the switch)."""
    from . import rpc

    return _state(rpc.client().call("assistant.status"))


def set_enabled(enabled, reason=""):
    """Turn the assistant on or off; returns the new :class:`AssistantState`.

    ``reason`` is a short note for the owners' log (no guest names), cut to
    :data:`MAX_REASON` characters. The hub records the calling app as the
    source. Needs ``assistant.control`` (``rpc.PermissionDenied`` without it).
    """
    from . import rpc

    if not isinstance(enabled, bool):
        raise TypeError("enabled must be True or False")
    payload = {"enabled": enabled, "reason": str(reason or "")[:MAX_REASON]}
    return _state(rpc.client().call("assistant.set", payload))
