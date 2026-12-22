"""Per-app secrets: passwords, API keys and tokens an app needs at run time.

The hub keeps secrets encrypted (AES-256-GCM, key outside the database) and
each one belongs to a single app. An app reads and writes only its own:

    from bdh_sdk import secrets

    password = secrets.get("protect_password_1")
    secrets.set("refresh_token", new_token)   # e.g. a rotated OAuth token
    secrets.delete("refresh_token")

In a container (after :func:`bdh_sdk.rpc.install`) the calls go to the hub
broker, which works out the app from its token: the ``app`` argument is not
sent and can't reach another app's secrets. In-process (apps installed into
the hub itself) the hub installs a database backend with :func:`set_backend`
and the app passes its id: ``secrets.get("protect_password_1", app="cameras")``.
Without a backend, secrets live in memory (what unit tests get).

Values are text, kept in memory only; the SDK never writes them to disk or
logs them. A secret declared as a ``secret`` :class:`~bdh_sdk.plugins.Setting`
is entered on the hub's Settings page, which never shows it again.

:func:`get` falls back to the environment (``BDH_<APP>_<NAME>``, then any
``legacy`` names) when the store has no value, so a secret can move out of a
``.env`` without the app changing again.

Fenced writes (SDK 0.68+): ``set(name, value, rev=n)`` writes only if the
stored revision is missing or lower than ``n`` and answers a
:class:`SetResult` (``written``, ``same`` for a retry of the same write, or
``conflict``); with ``cred_rev=`` it also writes nothing (``cred_changed``)
when the app's credential settings changed since that revision was read.
:func:`get_record` reads the value with its ``rev`` and the current
``cred_rev``. A hub without them raises :class:`Unsupported`, before
anything is written.

This module does not import Django.
"""
import os
import re
from collections import namedtuple

__all__ = ["MAX_LENGTH", "SET_RESULTS", "MemorySecretBackend", "Record", "SetResult", "Unsupported",
           "delete", "get", "get_record", "set", "set_backend"]

#: What a fenced :func:`set` can answer.
SET_RESULTS = ("written", "same", "conflict", "cred_changed")

#: A fenced :func:`set`'s answer: ``result`` from :data:`SET_RESULTS`, and the stored ``rev``.
SetResult = namedtuple("SetResult", "result rev")
#: :func:`get_record`'s answer. ``value`` and ``rev`` are ``None`` when the secret isn't set.
Record = namedtuple("Record", "value rev cred_rev")


class Unsupported(Exception):
    """The hub can't fence secret writes (``secrets.get_record`` / ``rev`` need SDK 0.68 on the hub)."""


#: The longest value the store accepts (characters).
MAX_LENGTH = 8192

_APP_ID = re.compile(r"^[a-z0-9_]+$")
_NAME = re.compile(r"^[a-z0-9_]{1,64}$")
_APP_ENV = "BDH_APP_ID"


def check_name(name):
    if not isinstance(name, str) or not _NAME.match(name):
        raise ValueError(f"invalid secret name: {name!r}")
    return name


def check_value(value):
    if not isinstance(value, str):
        raise TypeError("a secret must be a string")
    if not value:
        raise ValueError("a secret can't be empty; use delete()")
    if len(value) > MAX_LENGTH:
        raise ValueError(f"a secret is at most {MAX_LENGTH} characters")
    return value


def _app(app):
    app = app or os.environ.get(_APP_ENV, "")
    if not app and getattr(_backend, "app_from_token", False):
        return ""
    if not isinstance(app, str) or not _APP_ID.match(app):
        raise ValueError("secrets need the app id: pass app=... (or set BDH_APP_ID)")
    return app


class MemorySecretBackend:
    """In-process backend: the default, and the one tests use."""

    def __init__(self):
        self._data = {}
        self._revs = {}
        #: What get_record reports as the app's credential revision; tests change it.
        self.cred_rev = ""

    def get(self, app_id, name):
        return self._data[(app_id, name)]

    def set(self, app_id, name, value):
        self._data[(app_id, name)] = value
        self._revs.pop((app_id, name), None)

    def delete(self, app_id, name):
        if (app_id, name) in self._revs:
            raise ValueError("a versioned secret can't be deleted")
        self._data.pop((app_id, name), None)
        self._revs.pop((app_id, name), None)

    def get_record(self, app_id, name):
        key = (app_id, name)
        return Record(self._data.get(key), self._revs.get(key), self.cred_rev)

    def set_fenced(self, app_id, name, value, rev=None, cred_rev=None):
        key = (app_id, name)
        return _fence(self._data, self._revs, key, value, rev, cred_rev, self.cred_rev)


def _fence(data, revs, key, value, rev, cred_rev, current_cred_rev):
    """The hub's fenced-write rule, shared by the memory backend and FakeBroker."""
    if cred_rev is not None and cred_rev != current_cred_rev:
        return SetResult("cred_changed", revs.get(key))
    stored = revs.get(key)
    if rev is None or stored is None or stored < rev:
        data[key] = value
        if rev is None:
            revs.pop(key, None)
        else:
            revs[key] = rev
        return SetResult("written", rev)
    if stored == rev and data.get(key) == value:
        return SetResult("same", rev)
    return SetResult("conflict", stored)


_backend = MemorySecretBackend()


def set_backend(backend):
    """Install the backend behind this module; ``None`` restores memory.

    A backend has ``get(app_id, name)`` (raises ``KeyError`` when unset),
    ``set(app_id, name, value)`` and ``delete(app_id, name)``.
    """
    global _backend
    _backend = backend if backend is not None else MemorySecretBackend()


def get(name, default=None, *, app=None, legacy=()):
    """The secret ``name``, else ``BDH_<APP>_<NAME>`` or a ``legacy`` env var, else ``default``."""
    app_id = _app(app)
    check_name(name)
    try:
        value = _backend.get(app_id, name)
    except KeyError:
        value = None
    if value:
        return value
    own = (f"BDH_{app_id.upper()}_{name.upper()}",) if app_id else ()
    for env in (*own, *legacy):
        value = os.environ.get(env)
        if value:
            return value
    return default


def set(name, value, *, app=None, rev=None, cred_rev=None):  # noqa: A001 - mirrors get/delete
    """Store ``value`` as the secret ``name`` (replacing any old value).

    With ``rev`` (a positive int) and/or ``cred_rev`` (a str) the write is
    fenced and returns a :class:`SetResult`; see the module docs. Raises
    :class:`Unsupported` when the backend can't fence.
    """
    app_id, name, value = _app(app), check_name(name), check_value(value)
    if rev is None and cred_rev is None:
        _backend.set(app_id, name, value)
        return None
    if rev is not None and (isinstance(rev, bool) or not isinstance(rev, int) or rev < 1):
        raise ValueError("rev must be a positive int")
    if cred_rev is not None and not isinstance(cred_rev, str):
        raise TypeError("cred_rev must be a str")
    fenced = getattr(_backend, "set_fenced", None)
    if fenced is None:
        raise Unsupported("this backend can't fence secret writes")
    res = fenced(app_id, name, value, rev=rev, cred_rev=cred_rev)
    if not isinstance(res, SetResult) or res.result not in SET_RESULTS:
        raise Unsupported("the hub didn't answer a fenced write")
    return res


def get_record(name, *, app=None):
    """The secret ``name`` with its ``rev`` and the app's ``cred_rev``, as a :class:`Record`.

    Read-only; raises :class:`Unsupported` on a hub without fenced secrets.
    """
    app_id, name = _app(app), check_name(name)
    reader = getattr(_backend, "get_record", None)
    if reader is None:
        raise Unsupported("this backend has no get_record")
    return reader(app_id, name)


def delete(name, *, app=None):
    """Forget the secret ``name``; no error if it isn't set.

    Raises ``ValueError`` for a versioned secret (one written with ``rev``):
    the hub refuses to delete those, and the value and ``rev`` stay.
    """
    _backend.delete(_app(app), check_name(name))
