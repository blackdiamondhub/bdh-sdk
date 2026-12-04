"""Keeping an on-demand app awake, and waking it at a time.

The hub stops an ``on_demand`` app after 10 idle minutes. An app that is busy
with something nobody is looking at (a running timer, a flight in the air)
says so with a **hold**: "keep me up until T". It asks to be started at a
time with a **wake**. Both are named by a ``key`` the app picks
(``timer:3``, ``flight:AC123``) and only ever apply to the calling app.

When a hold ends, the app gets the normal idle window from then. A hold can
be at most 24 hours ahead (call :func:`hold` again to keep going), a wake at
most 30 days ahead, and an app can have up to 20 of each. A time in the past
clears it. A wake doesn't start an app an admin stopped.

Apps that the hub doesn't run in a container (and apps with no broker, e.g.
plain unit tests) are always up, so these calls do nothing there. Errors from
the hub raise :class:`bdh_sdk.rpc.BrokerError`.
"""
from datetime import datetime

__all__ = ["MAX_REASON", "cancel_wake", "hold", "release", "wake_at"]

MAX_REASON = 120


def _iso(when, name):
    if not isinstance(when, datetime) or when.tzinfo is None:
        raise TypeError(f"{name} must be an aware datetime")
    return when.isoformat()


def _call(op, payload):
    from . import rpc

    if not rpc.installed():
        return
    rpc.client().call(op, payload)


def hold(key, until, reason=""):
    """Stay awake until ``until`` (an aware datetime). Calling again moves it."""
    _call("lifecycle.hold", {"key": key, "until": _iso(until, "until"),
                             "reason": str(reason or "")[:MAX_REASON]})


def release(key):
    """End the hold ``key`` now (no error if there isn't one)."""
    _call("lifecycle.release", {"key": key})


def wake_at(key, at, reason=""):
    """Have the hub start this app at ``at`` (an aware datetime) if it's asleep then."""
    _call("lifecycle.wake_at", {"key": key, "at": _iso(at, "at"),
                                "reason": str(reason or "")[:MAX_REASON]})


def cancel_wake(key):
    """Forget the wake ``key`` (no error if there isn't one)."""
    _call("lifecycle.cancel_wake", {"key": key})
