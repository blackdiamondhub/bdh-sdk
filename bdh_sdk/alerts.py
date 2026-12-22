"""Pop-up alerts on the hub's screens.

An app pushes an :class:`Alert` and every open hub page (any mode, any page)
shows it in a modal: a title, an optional line of text and an ``<iframe>`` of
``embed_url``. The hub wakes the screensaver for it and closes it after
``ttl`` seconds. Pushing again with the same ``key`` while it is showing just
restarts the timer, and a different alert replaces the one on screen.

A text-only alert sets ``message`` (at most :data:`MAX_MESSAGE` characters,
shown in large type) instead of ``embed_url``; exactly one of the two must be
set. ``tone`` picks one of the hub's fixed styles (:data:`TONES`): ``""`` for
the default, ``"warn"`` for a problem. The hub renders the text as plain text
and draws a fixed glyph for the tone.

A new alert plays ``sound``: ``None`` for the hub's default chime,
:data:`SILENT` for none, one of :data:`CHIMES`, or a path to an audio file
on the hub. Set ``speak`` and the screens then read it out (Home Assistant
text-to-speech, see :func:`bdh_sdk.speakers.tts_audio`). Repeats with the
same ``key`` stay quiet unless ``resound`` is set, and the hub's night window
is always quiet.

Set ``admins_only`` for an alert only signed-in admins may see (e.g. from a
camera guests can't watch). Screens that aren't signed in never get it: no
sound, no title, no frame.

:func:`dismiss` closes an alert on every screen, e.g. once it has been dealt
with somewhere else.

The hub installs the delivery functions with :func:`set_sender`; without them
(unit tests, scripts) pushing only logs at debug level. :func:`push` and
:func:`dismiss` are safe to call from any thread, including one running its
own event loop, and never block.

This module does not import Django at import time.
"""
import logging
import re
from dataclasses import asdict, dataclass

__all__ = ["CHIMES", "MAX_MESSAGE", "SILENT", "TONES", "Alert", "apush", "dismiss", "push",
           "set_sender"]

log = logging.getLogger(__name__)

MAX_TTL = 600
# The longest text-only pop-up message.
MAX_MESSAGE = 400
# The styles a text-only pop-up may ask for.
TONES = ("", "warn")
# The longest text the hub speaks (about 15 s): announcements and Alert.speak.
MAX_TTS_TEXT = 200
MAX_SPEAK = MAX_TTS_TEXT

_APP_ID = re.compile(r"^[a-z0-9_]+$")

# Built-in chimes the hub can play, in the order its pickers list them.
CHIMES = (
    "ding-dong", "soft-bell", "rising-trio", "notify", "westminster", "glass-ping",
    "low-pulse", "knock-knock", "ding-dong-ding", "harp-sweep", "kalimba", "single-ding",
)
SILENT = "none"


_PATH_CHARS = re.compile(r'^[\x21-\x7e]*$')
_PATH_BAD = re.compile(r'["<>`{}#\\]|%(?![0-9A-Fa-f]{2})|%([01][0-9a-f]|7f)', re.I)
_PATH_ENCODED = re.compile(r'%(2e|2f|5c|25)', re.I)
MAX_PATH = 1024


def _hub_path(value):
    """A same-origin path a browser can't resolve anywhere else.

    No dot segments (raw or percent-encoded), encoded separators, backslashes,
    ``//``, whitespace, control or non-ASCII characters, or fragments: the hub
    shows the page in an iframe on every screen, so it must be exactly the path
    it says it is.
    """
    if not isinstance(value, str) or not value.startswith("/") or len(value) > MAX_PATH:
        return False
    if not _PATH_CHARS.match(value) or _PATH_BAD.search(value):
        return False
    path = value.split("?", 1)[0]
    if _PATH_ENCODED.search(path):
        return False
    return "//" not in path and not any(seg in (".", "..") for seg in path.split("/"))


@dataclass(frozen=True)
class Alert:
    app: str
    key: str
    title: str
    embed_url: str = ""
    body: str = ""
    ttl: int = 60
    wake: bool = True
    sound: str | None = None
    speak: str = ""
    resound: bool = False
    admins_only: bool = False
    message: str = ""
    tone: str = ""

    def __post_init__(self):
        if not isinstance(self.app, str) or not _APP_ID.match(self.app):
            raise ValueError(f"invalid app id: {self.app!r}")
        if not self.key or not isinstance(self.key, str):
            raise ValueError("alert key is required")
        if not self.title or not isinstance(self.title, str):
            raise ValueError("alert title is required")
        if not isinstance(self.embed_url, str):
            raise ValueError(f"embed_url must be a path on the hub, got {self.embed_url!r}")
        if not isinstance(self.message, str) or len(self.message) > MAX_MESSAGE:
            raise ValueError(f"message must be text of at most {MAX_MESSAGE} characters")
        if not isinstance(self.tone, str) or self.tone not in TONES:
            raise ValueError(f"tone must be one of {TONES!r}, got {self.tone!r}")
        if bool(self.embed_url) == bool(self.message):
            raise ValueError("exactly one of embed_url and message is required")
        # Same-origin paths only: the hub loads this in an iframe on every screen.
        if self.embed_url and not _hub_path(self.embed_url):
            raise ValueError(f"embed_url must be a path on the hub, got {self.embed_url!r}")
        if isinstance(self.ttl, bool) or not isinstance(self.ttl, int) or not 1 <= self.ttl <= MAX_TTL:
            raise ValueError(f"ttl must be 1-{MAX_TTL} seconds, got {self.ttl!r}")
        snd = self.sound
        if snd is not None and snd != SILENT and snd not in CHIMES and not _hub_path(snd):
            raise ValueError(f"sound must be None, {SILENT!r}, a chime name or a path on the hub, got {snd!r}")
        if not isinstance(self.speak, str) or len(self.speak) > MAX_SPEAK:
            raise ValueError(f"speak must be text of at most {MAX_SPEAK} characters")
        if not isinstance(self.admins_only, bool):
            raise ValueError(f"admins_only must be True or False, got {self.admins_only!r}")

    def as_dict(self):
        return asdict(self)


_sender = None
_dismisser = None


def set_sender(sender, dismisser=None):
    """Install the hub's delivery functions; ``None`` removes them.

    ``sender(alert)`` and ``dismisser(app, key)`` must be thread-safe and must
    not block.
    """
    global _sender, _dismisser
    _sender = sender
    _dismisser = dismisser


def push(alert: Alert) -> None:
    """Show ``alert`` on the hub's screens."""
    if not isinstance(alert, Alert):
        raise TypeError(f"expected an Alert, got {type(alert).__name__}")
    if _sender is None:
        log.debug("no alert sender installed; dropping %s", alert.key)
        return
    _sender(alert)


async def apush(alert: Alert) -> None:
    """:func:`push` for async code; it doesn't block either."""
    push(alert)

def dismiss(app: str, key: str) -> None:
    """Close the alert ``key`` from ``app`` on every screen showing it."""
    if not isinstance(app, str) or not _APP_ID.match(app):
        raise ValueError(f"invalid app id: {app!r}")
    if not key or not isinstance(key, str):
        raise ValueError("alert key is required")
    if _dismisser is None:
        log.debug("no alert dismisser installed; dropping %s", key)
        return
    _dismisser(app, key)
