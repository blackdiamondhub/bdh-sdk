"""Per-app settings lookup for hub apps.

Apps read their configuration with :func:`app_setting` instead of reaching
into ``os.environ`` or ``django.conf.settings`` directly, so every app's
settings live under one predictable namespace (``BDH_<APPID>_<KEY>``) while
old un-namespaced names keep working during migration.

This module does not import Django at import time.
"""
import contextlib
import contextvars
import os
import re
import sys
import unicodedata

__all__ = ["MissingSetting", "SettingsUnavailable", "app_setting", "as_bool", "clean_text",
           "normalize_text", "set_store", "setting_name", "strict"]

_MISSING = object()
_store = None
# Set inside strict(): (deadline,) - a tuple so None (no deadline) is distinct from unset.
_strict = contextvars.ContextVar("bdh_settings_strict", default=None)
_NON_ALNUM = re.compile(r"[^A-Za-z0-9]")

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off", ""})


class MissingSetting(KeyError):
    """A required app setting is not set anywhere and has no default."""

    def __str__(self):
        return str(self.args[0]) if self.args else "missing setting"


class SettingsUnavailable(Exception):
    """Under :func:`strict`, the saved-settings store couldn't be read."""


@contextlib.contextmanager
def strict(deadline=None):
    """Read saved settings authoritatively inside this block.

    Normally :func:`app_setting` may answer from a short cache, or from the
    last value it saw when the hub can't be reached. Inside ``strict()`` each
    lookup asks the store now and raises :class:`SettingsUnavailable` when it
    can't (by ``deadline``, a ``time.monotonic()`` value, if given). "Nothing
    saved" still falls through to the environment and the default. Use it
    for a check that must not act on an old value, e.g. a safety limit read
    right before a write.
    """
    token = _strict.set((deadline,))
    try:
        yield
    finally:
        _strict.reset(token)


def setting_name(app_id, key):
    """Namespaced name for ``key`` of ``app_id``, e.g. ``BDH_WIFI_SSID``."""
    return _NON_ALNUM.sub("_", f"BDH_{app_id}_{key}".upper())


def as_bool(value):
    """Parse a boolean setting. Accepts 1/true/yes/on and 0/false/no/off."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError(f"not a boolean: {value!r}")


# ``text`` settings: one paragraph of plain text. The same rules are in
# runtime/static/bdh/textsetting.js (the Settings page counter); both are
# checked against text_vectors.json.
#
# Line and paragraph breaks become spaces (step 2 of normalize_text).
_BREAKS = frozenset("\r\n\t\v\f\x85\u2028\u2029")
# Bidi embeddings, overrides, isolates and marks: removed (step 3). Other
# format characters (ZWJ, ZWNJ, emoji tags, ...) are kept.
_BIDI = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c")
# A Python str holding a surrogate code point is malformed text (step 1).
_SURROGATE = re.compile("[\ud800-\udfff]")


def clean_text(value):
    """Steps 1-4 of :func:`normalize_text` without the length check.

    Returns the cleaned text, or ``None`` when ``value`` isn't a ``str`` or
    isn't well-formed Unicode (a lone surrogate, which can't be encoded as
    UTF-8 and which PostgreSQL's JSONB refuses).
    """
    if not isinstance(value, str) or _SURROGATE.search(value):
        return None
    out = []
    space = False
    for ch in value:
        if ch in _BREAKS:
            ch = " "
        elif ch in _BIDI or unicodedata.category(ch) == "Cc":
            continue
        if ch.isspace():
            space = True
            continue
        if space and out:
            out.append(" ")
        space = False
        out.append(ch)
    return "".join(out)


def normalize_text(value, max_length):
    """The stored form of a ``text`` setting, or ``None`` when it's invalid.

    In order:

    1. a value that isn't a ``str``, or that holds a lone surrogate
       (U+D800-U+DFFF), is invalid; astral characters are fine;
    2. CR, LF, TAB, VT, FF, U+0085, U+2028 and U+2029 become spaces;
    3. every other control character (Unicode category Cc, C0 and C1) and
       the bidi controls U+202A-U+202E, U+2066-U+2069, U+200E, U+200F and
       U+061C are removed; other format characters (ZWJ, ZWNJ, emoji
       sequences) are kept;
    4. runs of ``str.isspace()`` characters become one space, and the ends
       are stripped;
    5. the result is invalid when it has more than ``max_length`` code
       points.

    No Unicode normalisation (NFC) and never truncation. The hub calls this
    (through ``Setting.parse``) before saving; apps call it again on what
    they read, since stored values and fallbacks reach them unchecked.
    """
    text = clean_text(value)
    if text is None or len(text) > max_length:
        return None
    return text


def set_store(lookup):
    """Install the saved-settings store that :func:`app_setting` checks first.

    ``lookup(app_id, key)`` returns the saved value or raises ``KeyError``
    when nothing is saved. The hub installs one backed by its database;
    pass ``None`` to remove it.
    """
    global _store
    _store = lookup


def _django_settings():
    # Settings can only be configured once django.conf is imported; don't
    # import Django just to find that out (headless apps never load it).
    if "django.conf" not in sys.modules:
        return None
    try:
        from django.conf import settings
    except ImportError:
        return None
    try:
        return settings if settings.configured else None
    except Exception:
        return None


def app_setting(app_id, key, default=_MISSING, *, legacy=(), cast=None):
    """Return the value of setting ``key`` for app ``app_id``.

    Lookup order (first hit wins):

    0. The value saved on the hub's Settings page, when a store is
       installed (see :func:`set_store`).
    1. Environment variable ``BDH_<APPID>_<KEY>`` (upper-cased, every
       non-alphanumeric character replaced by ``_``).
    2. The first environment variable in ``legacy`` that is set (old
       un-namespaced names such as ``WIFI_SSID``).
    3. Django settings, only when Django is installed *and* configured:
       ``settings.BDH_<APPID>_<KEY>``, then each ``legacy`` name in order.
    4. ``default``.

    An environment variable counts as set when it is present, even if empty.
    If nothing is found and no ``default`` was given, :class:`MissingSetting`
    is raised. ``cast`` (e.g. ``int`` or :func:`as_bool`) is applied to the
    result only when it is a string, so non-string Django settings and
    defaults are returned unchanged.
    """
    if isinstance(legacy, str):
        legacy = (legacy,)
    name = setting_name(app_id, key)
    value = _MISSING

    if _store is not None:
        mode = _strict.get()
        try:
            if mode is None:
                value = _store(app_id, key)
            elif hasattr(_store, "fresh"):
                value = _store.fresh(app_id, key, deadline=mode[0])
            else:
                # A store without a cache (the hub's own, on its database).
                value = _store(app_id, key)
        except KeyError:
            value = _MISSING
        except SettingsUnavailable:
            raise
        except Exception as exc:
            if mode is None:
                raise
            raise SettingsUnavailable(f"setting {app_id}.{key}: {exc}") from exc

    if value is _MISSING:
        for env_name in (name, *legacy):
            if env_name in os.environ:
                value = os.environ[env_name]
                break

    if value is _MISSING:
        settings = _django_settings()
        if settings is not None:
            for attr in (name, *legacy):
                if hasattr(settings, attr):
                    value = getattr(settings, attr)
                    break

    if value is _MISSING:
        if default is _MISSING:
            tried = ", ".join((name, *legacy))
            raise MissingSetting(
                f"setting {key!r} for app {app_id!r} is not set (tried {tried})"
            )
        value = default

    if cast is not None and isinstance(value, str):
        value = cast(value)
    return value
