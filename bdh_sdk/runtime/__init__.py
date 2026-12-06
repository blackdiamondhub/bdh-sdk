"""Run one hub app on its own, in its container.

The supervisor starts ``python -m bdh_sdk.runtime`` with:

- ``BDH_APP_ID``: the app to serve (its ``blackdiamondhub.plugins`` entry point).
- ``BDH_BROKER_URL`` / ``BDH_APP_TOKEN``: the hub broker and this app's token.
- ``BDH_PORT`` (default 8000), ``BDH_DATA_DIR`` (default ``/data``).
- ``BDH_HUB_BRAND`` (JSON), ``BDH_TIME_ZONE``, ``BDH_SECRET_KEY`` (optional).

Requires the ``runtime`` extra.
"""
import logging
import os
from functools import lru_cache

__all__ = ["app_spec", "main"]

APP_ENV = "BDH_APP_ID"
# Below this much free space on the data volume, a SQLite error at startup is
# most likely the volume being full.
LOW_SPACE = 1 << 20

log = logging.getLogger(__name__)


def _sqlite_error(exc):
    """The :class:`sqlite3.Error` behind ``exc`` (Django wraps it), or None."""
    import sqlite3

    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, sqlite3.Error):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


def db_error_report(exc, path):
    """One line on a SQLite error and the free space where the database lives.

    SQLite reports most failed writes as ``disk I/O error``; the extended code
    says which (``SQLITE_IOERR_SHMSIZE`` when WAL recovery can't grow the
    ``-shm`` file, which is what a full volume does). Returns None when ``exc``
    isn't a SQLite error.
    """
    err = _sqlite_error(exc)
    if err is None:
        return None
    code = getattr(err, "sqlite_errorname", None) or "unknown code"
    parts = [f"SQLite error at startup: {err} ({code})"]
    folder = os.path.dirname(os.path.abspath(path))
    try:
        st = os.statvfs(folder)
    except OSError as e:
        parts.append(f"can't stat {folder}: {e}")
    else:
        free = st.f_bavail * st.f_frsize
        parts.append(f"{folder} has {free} bytes and {st.f_favail} inodes free")
        if free < LOW_SPACE or st.f_favail == 0:
            parts.append("the data volume (or the disk under it) is full; free space and restart the app")
    return "; ".join(parts)


def explain_db_error(exc):
    """Log :func:`db_error_report` for ``exc`` on the app's database, if it applies."""
    try:
        from django.conf import settings

        path = str(settings.DATABASES["default"]["NAME"])
        report = db_error_report(exc, path)
    except Exception:  # never mask the real error
        log.exception("couldn't explain the database error")
        return
    if report:
        log.error("%s", report)


@lru_cache(maxsize=1)
def app_spec():
    """The :class:`~bdh_sdk.plugins.PluginSpec` named by ``BDH_APP_ID``."""
    from importlib.metadata import entry_points

    from ..plugins import ENTRY_POINT_GROUP, PluginSpec

    app_id = os.environ.get(APP_ENV, "")
    if not app_id:
        raise RuntimeError(f"{APP_ENV} is not set")
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        if ep.name != app_id:
            continue
        spec = ep.load()
        if not isinstance(spec, PluginSpec) or spec.id != app_id:
            raise RuntimeError(f"entry point {ep.name!r} is not the PluginSpec for {app_id!r}")
        return spec
    raise RuntimeError(f"no {ENTRY_POINT_GROUP} entry point named {app_id!r}")


def setup():
    """Configure Django for the app and point the SDK at the broker."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bdh_sdk.runtime.settings")
    from .. import rpc

    if rpc.configured() and not rpc.installed():
        rpc.install()
    import django

    django.setup()


def main(argv=None):
    """Migrate the app's database, then serve it with uvicorn (one worker).

    A headless app (``PluginSpec(headless=True)``) is served without Django
    by :mod:`bdh_sdk.runtime.headless` instead.
    """
    spec = app_spec()
    if spec.headless:
        from . import headless

        return headless.main(spec)
    import uvicorn
    from django.core.management import call_command

    setup()
    try:
        call_command("migrate", interactive=False, verbosity=1)
    except Exception as exc:
        explain_db_error(exc)
        raise
    uvicorn.run(
        "bdh_sdk.runtime.asgi:application",
        host=os.environ.get("BDH_HOST", "0.0.0.0"),
        port=int(os.environ.get("BDH_PORT", "8000")),
        workers=1,
        lifespan="off",
        access_log=False,
        proxy_headers=False,
        server_header=False,
    )
