"""The hub's quiet hours (its night window), read-only.

:func:`now` asks the hub (broker op ``hub.quiet_hours``, SDK 0.68+, no
permission needed) and returns::

    {"quiet": bool, "from": "HH:MM", "until": "HH:MM",
     "source": "display" | "default", "announce_respects_quiet_hours": True}

``announce_respects_quiet_hours`` is the hub's promise that
``speakers.announce(..., respect_quiet_hours=True)`` skips speakers in quiet
hours; only a hub that keeps it says so. A hub without the op, a broker
that isn't installed or an answer that doesn't fit raises
:class:`Unavailable`: treat that as "don't know", not as "not quiet".
"""
import re

__all__ = ["SOURCES", "Unavailable", "now"]

SOURCES = ("display", "default")
_HHMM = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


class Unavailable(Exception):
    """The hub's quiet hours can't be read (no broker, an older hub, a bad answer)."""


def now():
    """The hub's quiet hours right now; raises :class:`Unavailable`."""
    from . import rpc

    try:
        res = rpc.client().call("hub.quiet_hours", {})
    except rpc.BrokerError as exc:
        raise Unavailable(exc.code) from None
    return _check(res)


def _check(res):
    if not isinstance(res, dict):
        raise Unavailable("bad answer")
    out = {
        "quiet": res.get("quiet"),
        "from": res.get("from"),
        "until": res.get("until"),
        "source": res.get("source"),
        "announce_respects_quiet_hours": res.get("announce_respects_quiet_hours", False),
    }
    if (not isinstance(out["quiet"], bool) or not isinstance(out["announce_respects_quiet_hours"], bool)
            or not all(isinstance(out[k], str) and _HHMM.fullmatch(out[k]) for k in ("from", "until"))
            or out["source"] not in SOURCES):
        raise Unavailable("bad answer")
    return out
