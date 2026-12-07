"""Which screens are checking in with the hub.

Every hub page posts a heartbeat about once a minute. :func:`status` returns
the last one per client IP, so an app (a screen watchdog, say) can tell a
screen that went quiet from one that is fine. Needs the ``displays.read``
permission.

``ready_since`` is when the hub started serving pages. A screen can't have
checked in before then, so treat a quiet screen as unknown until the hub has
been up for longer than your staleness limit.

``screens`` lists the hub's enrolled wall screens by their stable id, each
with its newest **signed** render sample from the BDH Display app (1.19 and
later), or ``None``. The hub stores only samples whose HMAC checked out, so
an ordinary page can't add or erase one. Screens are never joined to
``clients`` by IP: bind to the screen ``id``. Older hubs send no screens,
which reads as ``[]``.
"""
from datetime import datetime

__all__ = ["status"]


def status():
    """``{"ready_since", "now", "clients": [...], "screens": [...]}``.

    ``clients``: ``[{"ip", "last_seen", "age_seconds"}]``.
    ``screens``: ``[{"id", "name", "render"}]``, where ``render`` is ``None``
    or ``{"observed_at", "received_at", "eligible", "data"}``: ``received_at``
    is the hub's clock when the sample arrived, ``observed_at`` when the hub
    issued the nonce the sample echoes, less the device's own monotonic age of
    the sample (never later than the truth; never from the device clock).
    ``eligible`` is False when the sample echoes no recent hub nonce, or was
    over 90 s old on arrival: keep it for display, but never count it toward
    an action.
    ``data`` is the v1 sample dict (``screen_on``, ``visible``,
    ``fault_lines``, ``frame_age_s``, ...).

    All datetimes are timezone-aware; ``age_seconds`` is an int measured on
    the hub's clock.
    """
    from . import rpc

    raw = rpc.client().call("displays.status") or {}
    return {
        "ready_since": _when(raw.get("ready_since")),
        "now": _when(raw.get("now")),
        "clients": [
            {"ip": c.get("ip"), "last_seen": _when(c.get("last_seen")),
             "age_seconds": c.get("age_seconds")}
            for c in raw.get("clients") or () if isinstance(c, dict)
        ],
        "screens": [
            {"id": s.get("id"), "name": s.get("name"), "render": _render(s.get("render"))}
            for s in raw.get("screens") or () if isinstance(s, dict) and s.get("id")
        ],
    }


def _render(value):
    if not isinstance(value, dict) or not isinstance(value.get("data"), dict):
        return None
    received, observed = _when(value.get("received_at")), _when(value.get("observed_at"))
    if received is None or observed is None:
        return None
    return {"observed_at": observed, "received_at": received, "eligible": value.get("eligible") is True,
            "data": dict(value["data"])}


def _when(value):
    return datetime.fromisoformat(value) if isinstance(value, str) and value else None
