"""Phone notifications to the hub's owner, for things that need a person.

An app tells the owner something went wrong (a job keeps failing, a device
dropped off) and the hub pushes it to their phone through ntfy::

    from bdh_sdk import notify

    notify.phone("Backup failed", "Disk full on the NAS", key="backup", priority="high",
                 click="/status/")

The hub prefixes the title with its name and the app's, so the app doesn't.
``key`` dedupes: the hub sends the same app's ``key`` at most once every 6
hours (no ``key``, no dedupe), and each app gets at most 20 an hour. ``click``
is a path within the app the notification opens (only when the hub knows its
own address). Needs the ``notify.phone`` permission.

:func:`phone` returns True when the hub took the notification for sending and
False when it didn't (no permission, no ntfy topic set on the hub, a repeat,
over the rate limit, the hub unreachable). It never raises for those, so it is
safe in an ``except`` block; only bad arguments raise ``ValueError``.

In a container (after :func:`bdh_sdk.rpc.install`) the call goes to the hub
broker as ``notify.phone``, which takes the app from its token. In-process the
hub installs its own backend with :func:`set_backend` and the app passes its id
(``app="cameras"``). Without a backend notifications are only recorded in
memory (:func:`sent`), which is what unit tests get.

This module does not import Django.
"""
import logging
import os

from .alerts import _hub_path

__all__ = [
    "MAX_KEY", "MAX_MESSAGE", "MAX_TITLE", "PRIORITIES", "MemoryNotifyBackend", "check", "phone",
    "sent", "set_backend",
]

log = logging.getLogger(__name__)

MAX_TITLE = 120
MAX_MESSAGE = 2000
MAX_KEY = 100
#: ntfy's priorities, lowest first.
PRIORITIES = ("min", "low", "default", "high", "urgent")

_APP_ENV = "BDH_APP_ID"


def _text(name, value, limit):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    if len(value) > limit:
        raise ValueError(f"{name} is at most {limit} characters")
    return value


def check(title, message, key=None, priority="default", click=None):
    """The notification as the broker's payload; ``ValueError`` when an argument is bad."""
    _text("title", title, MAX_TITLE)
    _text("message", message, MAX_MESSAGE)
    if key is not None:
        _text("key", key, MAX_KEY)
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}, got {priority!r}")
    if click is not None and not _hub_path(click):
        raise ValueError(f"click must be a path within the app starting with '/', got {click!r}")
    return {"title": title, "message": message, "key": key, "priority": priority, "click": click}


class MemoryNotifyBackend:
    """Records notifications instead of sending them: the default, and what tests get."""

    def __init__(self):
        self.sent = []

    def phone(self, app_id, note):
        self.sent.append({"app": app_id, **note})
        return True


_backend = MemoryNotifyBackend()


def set_backend(backend):
    """Install the backend behind :func:`phone`; ``None`` restores the memory one.

    A backend has ``phone(app_id, note) -> bool``, ``note`` being what
    :func:`check` returns. A backend with ``app_from_token = True`` (the
    broker's) doesn't need the app id.
    """
    global _backend
    _backend = backend if backend is not None else MemoryNotifyBackend()


def sent():
    """Notifications the memory backend recorded (``[]`` under any other backend)."""
    return list(_backend.sent) if isinstance(_backend, MemoryNotifyBackend) else []


def phone(title, message, *, key=None, priority="default", click=None, app=None):
    """Push ``title``/``message`` to the owner's phone; True when the hub took it."""
    note = check(title, message, key, priority, click)
    app_id = "" if getattr(_backend, "app_from_token", False) else (app or os.environ.get(_APP_ENV, ""))
    try:
        return bool(_backend.phone(app_id, note))
    except Exception as exc:  # noqa: BLE001 - a notification must never break its caller
        log.warning("phone notification %r not sent: %s", key or title[:40],
                    getattr(exc, "code", None) or type(exc).__name__)
        return False
