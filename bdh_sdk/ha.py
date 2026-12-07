"""Home Assistant client for hub apps.

Fetches entity states and history and calls services over the REST API, and
runs registry commands over the WebSocket API.

A hub can talk to several Home Assistant instances (one per site). Every call
takes an optional ``instance`` id; ``None`` means the default instance.
:func:`instances` lists them. The hub supplies the instances with
:func:`set_provider`; without one there is a single instance, ``ha``, whose
connection comes from ``HOMEASSISTANT_URL`` and ``HOMEASSISTANT_ACCESS_TOKEN``
(Django settings when configured, otherwise the environment).

Needs ``requests`` (and ``websocket-client`` for :func:`ws_commands`):
install ``bdh-sdk[ha]``. The hub already ships both.
"""
import json
import logging
import os
import re
import time
from urllib.parse import urljoin

from .settings import _django_settings

__all__ = [
    "DEFAULT_INSTANCE",
    "HAError",
    "TIMEOUT",
    "allowed_targets",
    "call_service",
    "get_all_states",
    "get_entity_state",
    "get_entity_states",
    "get_history",
    "get_registry",
    "get_static",
    "get_tts",
    "instances",
    "post_service",
    "set_backend",
    "set_provider",
    "static_url",
    "upload_media",
    "ws_commands",
]

logger = logging.getLogger(__name__)

TIMEOUT = 10  # seconds

DEFAULT_INSTANCE = "ha"


class HAError(Exception):
    """Raised when a Home Assistant call that must succeed fails."""


_backend = None


def set_backend(backend):
    """Route every call through ``backend`` (an object with this module's
    public functions as methods) instead of calling Home Assistant directly.

    Apps running in their own container use the hub broker this way and
    never see the hub's token. ``None`` restores direct calls.
    """
    global _backend
    _backend = backend


def _setting(name, default=None):
    settings = _django_settings()
    value = getattr(settings, name, None) if settings is not None else None
    if value in (None, ""):
        value = os.environ.get(name, default)
    return value


_provider = None


def set_provider(provider):
    """Use ``provider`` for the list of instances and their connections.

    ``provider`` has ``instances()`` (a list of dicts with ``id``, ``name``,
    ``site`` and ``default``) and ``connection(instance)`` (``(url, token)``
    for an instance id, ``None`` meaning the default; raises :class:`HAError`
    for an unknown id). ``None`` restores the single environment instance.
    """
    global _provider
    _provider = provider


class _EnvProvider:
    def instances(self):
        return [{"id": DEFAULT_INSTANCE, "name": "Home Assistant", "site": "", "default": True}]

    def connection(self, instance):
        if instance not in (None, DEFAULT_INSTANCE):
            raise HAError(f"unknown Home Assistant instance {instance!r}")
        return (_setting("HOMEASSISTANT_URL", "http://homeassistant.local:8123"),
                _setting("HOMEASSISTANT_ACCESS_TOKEN", ""))


def _conn(instance):
    return (_provider or _EnvProvider()).connection(instance)


def _base_url(instance=None):
    return _conn(instance)[0]


def _headers(token):
    return {
        "Authorization": "Bearer " + (token or ""),
        "Content-Type": "application/json",
    }


def _kw(instance, deadline=None):
    kw = {} if instance is None else {"instance": instance}
    if deadline is not None:
        kw["deadline"] = deadline
    return kw


def _timeout(deadline):
    """Per-request timeout: :data:`TIMEOUT`, or less when ``deadline`` is near."""
    if deadline is None:
        return TIMEOUT
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HAError("deadline passed")
    return min(TIMEOUT, remaining)


def instances():
    """The Home Assistant instances: dicts with ``id``, ``name``, ``site`` and
    ``default`` (exactly one is the default)."""
    if _backend is not None:
        return _backend.instances()
    return (_provider or _EnvProvider()).instances()


def get_entity_state(entity_id, instance=None, *, deadline=None):
    """State dict (``entity_id``, ``state``, ``attributes``) or None on failure.

    ``deadline`` (a ``time.monotonic()`` value) bounds the call, here and in
    the other helpers that take it.
    """
    if _backend is not None:
        return _backend.get_entity_state(entity_id, **_kw(instance, deadline))
    import requests

    try:
        base, token = _conn(instance)
        timeout = _timeout(deadline)
    except HAError as exc:
        logger.error("%s", exc)
        return None
    url = urljoin(base, f"/api/states/{entity_id}")
    try:
        resp = requests.get(url, headers=_headers(token), timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
        logger.warning("HA returned %s for %s", resp.status_code, entity_id)
    except requests.RequestException as exc:
        logger.error("Failed to get state for %s: %s", entity_id, exc)
    return None


def get_entity_states(entity_ids, instance=None):
    """Dict of entity_id -> state dict for the wanted entities ({} on failure)."""
    if _backend is not None:
        return _backend.get_entity_states(entity_ids, **_kw(instance))
    import requests

    try:
        base, token = _conn(instance)
    except HAError as exc:
        logger.error("%s", exc)
        return {}
    url = urljoin(base, "/api/states")
    try:
        resp = requests.get(url, headers=_headers(token), timeout=TIMEOUT)
        if resp.status_code == 200:
            wanted = set(entity_ids)
            return {s["entity_id"]: s for s in resp.json() if s["entity_id"] in wanted}
        logger.warning("HA returned %s fetching all states", resp.status_code)
    except requests.RequestException as exc:
        logger.error("Failed to fetch states: %s", exc)
    return {}


def get_history(entity_ids, start, end=None, instance=None):
    """State history between ``start`` and ``end`` (timezone-aware datetimes).

    Returns entity_id -> list of (iso_timestamp, state), oldest first, or {}
    on failure.
    """
    if _backend is not None:
        return _backend.get_history(entity_ids, start, end, **_kw(instance))
    import requests

    try:
        base, token = _conn(instance)
    except HAError as exc:
        logger.error("%s", exc)
        return {}
    url = urljoin(base, f"/api/history/period/{start.isoformat()}")
    params = {
        "filter_entity_id": ",".join(entity_ids),
        "minimal_response": "",
        "no_attributes": "",
    }
    if end is not None:
        params["end_time"] = end.isoformat()
    try:
        resp = requests.get(url, headers=_headers(token), params=params, timeout=TIMEOUT)
        if resp.status_code != 200:
            logger.warning("HA returned %s fetching history", resp.status_code)
            return {}
        result = {}
        for series in resp.json():
            if not series:
                continue
            # With minimal_response only the first item carries entity_id.
            eid = series[0].get("entity_id")
            result[eid] = [
                (item.get("last_changed") or item.get("last_updated"), item.get("state"))
                for item in series
            ]
        return result
    except (requests.RequestException, ValueError) as exc:
        logger.error("Failed to fetch history: %s", exc)
    return {}


def call_service(domain, service, entity_id, extra_data=None, instance=None, path=None,
                 *, deadline=None):
    """Call ``domain.service`` on ``entity_id``. Returns (success, error or None).

    Pass ``entity_id=None`` for services that take no entity (e.g. ``notify``).
    ``entity_id`` is one entity id or a list of them; put targets only there,
    never in ``extra_data``. Behind the hub broker the call must fit the app's
    scoped ``ha.call:<domain>.<service>@<target>`` grants
    (:mod:`bdh_sdk.ha_scope`); a call outside them raises
    :class:`bdh_sdk.rpc.PermissionDenied` with ``reason`` and ``entity_name``.
    ``path`` names the app feature making the call (one of its manifest
    ``ha_paths``) so the admin can see each was exercised.

    A refusal by Home Assistant reads ``"HA returned <status>: ..."``; any
    other error means the outcome is unknown (the call may still apply).
    """
    if _backend is not None:
        if path is not None:
            return _backend.call_service(domain, service, entity_id, extra_data, path=path,
                                         **_kw(instance, deadline))
        return _backend.call_service(domain, service, entity_id, extra_data,
                                     **_kw(instance, deadline))
    import requests

    try:
        base, token = _conn(instance)
        timeout = _timeout(deadline)
    except HAError as exc:
        return False, str(exc)
    url = urljoin(base, f"/api/services/{domain}/{service}")
    payload = {} if entity_id is None else {"entity_id": entity_id}
    if extra_data:
        payload.update(extra_data)
    try:
        resp = requests.post(url, headers=_headers(token), json=payload, timeout=timeout)
        if resp.status_code == 200:
            return True, None
        msg = f"HA returned {resp.status_code}: {resp.text[:200]}"
        logger.warning(msg)
        return False, msg
    except requests.RequestException as exc:
        msg = f"Request failed: {exc}"
        logger.error(msg)
        return False, msg


def post_service(domain, service, body, instance=None):
    """POST exactly ``body`` to ``domain.service`` (the hub broker sends only
    the payload :func:`bdh_sdk.ha_scope.check_call` returned). Returns
    (success, error or None). Not for apps: they use :func:`call_service`."""
    if _backend is not None:
        raise HAError("post_service is only for the hub")
    import requests

    try:
        base, token = _conn(instance)
    except HAError as exc:
        return False, str(exc)
    url = urljoin(base, f"/api/services/{domain}/{service}")
    try:
        resp = requests.post(url, headers=_headers(token), json=body, timeout=TIMEOUT,
                             allow_redirects=False)
        if resp.status_code == 200:
            return True, None
        msg = f"HA returned {resp.status_code}: {resp.text[:200]}"
        logger.warning(msg)
        return False, msg
    except requests.RequestException as exc:
        msg = f"Request failed: {exc}"
        logger.error(msg)
        return False, msg


def allowed_targets(domain, service, instance=None):
    """The entities (for notify, ``"notify.<service>"`` names) this app may
    aim ``domain.service`` at, with friendly names: a list of
    ``{"entity_id", "name"}``. Behind the broker this is what the admin
    picked or approved; ``None`` when the hub can't say (an older hub, or no
    broker), so the app should fall back to its own list.
    """
    if _backend is not None and hasattr(_backend, "allowed_targets"):
        return _backend.allowed_targets(domain, service, **_kw(instance))
    return None


def upload_media(folder, filename, data, content_type, instance=None):
    """Upload ``data`` to HA's local media under ``folder`` (created if missing).

    Returns the file's ``media-source://`` id. Needs an admin token. Raises
    HAError on failure.
    """
    if _backend is not None:
        return _backend.upload_media(folder, filename, data, content_type, **_kw(instance))
    import requests

    base, token = _conn(instance)
    url = urljoin(base, "/api/media_source/local_source/upload")
    target = "media-source://media_source/local/" + folder.strip("/")
    try:
        resp = requests.post(
            url,
            headers={"Authorization": "Bearer " + (token or "")},
            data={"media_content_id": target},
            files={"file": (filename, data, content_type)},
            timeout=TIMEOUT,
            allow_redirects=False,  # the token goes to HA's own upload endpoint only
        )
    except requests.RequestException as exc:
        raise HAError(f"upload {filename} failed: {exc}") from exc
    if resp.status_code != 200:
        raise HAError(f"HA returned {resp.status_code} uploading {filename}: {resp.text[:200]}")
    return resp.json()["media_content_id"]


def get_tts(engine_id, message, options=None, instance=None):
    """Speak ``message`` with the TTS entity ``engine_id``.

    Returns ``(audio bytes, content type)``. Raises HAError on failure.
    """
    if _backend is not None:
        return _backend.get_tts(engine_id, message, options, **_kw(instance))
    import requests

    base, token = _conn(instance)
    url = urljoin(base, "/api/tts_get_url")
    payload = {"engine_id": engine_id, "message": message}
    if options:
        payload["options"] = options
    try:
        resp = requests.post(url, headers=_headers(token), json=payload, timeout=TIMEOUT,
                             allow_redirects=False)
        if resp.status_code != 200:
            raise HAError(f"HA returned {resp.status_code} for TTS: {resp.text[:200]}")
        # "url" uses HA's external URL; "path" works from the hub's LAN address.
        # Only a TTS file on the configured origin is fetched, without
        # following redirects: the token never goes anywhere else.
        audio_url = tts_audio_url(base, resp.json()["path"])
        audio = requests.get(audio_url, headers=_headers(token), timeout=30, allow_redirects=False)
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise HAError(f"TTS failed: {exc}") from exc
    if audio.status_code != 200 or not audio.content:
        raise HAError(f"HA returned {audio.status_code} fetching TTS audio")
    return audio.content, audio.headers.get("Content-Type", "audio/mpeg")


TTS_PREFIX = "/api/tts_proxy/"
_TTS_FILE_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,199}")


def tts_audio_url(base, path):
    """The URL :func:`get_tts` fetches for the ``path`` HA returned: on
    ``base``'s origin (see :func:`static_url`), one file directly under
    ``/api/tts_proxy/``, no query. Raises ValueError otherwise."""
    from urllib.parse import unquote

    url = static_url(base, path)
    if "?" in path or not path.startswith(TTS_PREFIX):
        raise ValueError("TTS audio must be a file under " + TTS_PREFIX)
    name = unquote(path[len(TTS_PREFIX):])
    if not _TTS_FILE_RE.fullmatch(name) or ".." in name:
        raise ValueError("TTS audio must be a file under " + TTS_PREFIX)
    return url


def get_all_states(instance=None, *, deadline=None):
    """Every entity state of one instance as a list. Raises HAError on failure."""
    if _backend is not None:
        return _backend.get_all_states(**_kw(instance, deadline))
    import requests

    base, token = _conn(instance)
    url = urljoin(base, "/api/states")
    timeout = _timeout(deadline)
    try:
        resp = requests.get(url, headers=_headers(token), timeout=timeout)
    except requests.RequestException as exc:
        raise HAError(f"states fetch failed: {exc}") from exc
    if resp.status_code != 200:
        raise HAError(f"HA returned {resp.status_code} fetching states")
    return resp.json()


def get_static(path, instance=None):
    """Bytes of a static file served by HA (e.g. an integration's card JS)."""
    if _backend is not None:
        return _backend.get_static(path, **_kw(instance))
    import requests

    try:
        url = static_url(_base_url(instance), path)
    except ValueError as exc:
        raise HAError(str(exc)) from None
    try:
        resp = requests.get(url, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException as exc:
        raise HAError(f"fetch {path} failed: {exc}") from exc
    if resp.status_code != 200:
        raise HAError(f"HA returned {resp.status_code} for {path}")
    return resp.content


def static_url(base, path):
    """The URL :func:`get_static` fetches for ``path``: on ``base``'s own
    scheme, host and port, with no user info, query-only tricks or ``..``.

    Raises ValueError for anything that would leave Home Assistant.
    """
    from urllib.parse import unquote, urlsplit

    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") \
            or "\\" in path or "#" in path or any(ord(c) < 0x20 or ord(c) == 0x7f for c in path):
        raise ValueError("path must be an absolute path on Home Assistant")
    decoded = unquote(path.split("?", 1)[0])
    segments = decoded.split("/")[1:]
    if any(s in ("", ".", "..") for s in segments[:-1]) or segments[-1] in (".", "..") \
            or "\\" in decoded or "//" in decoded:
        raise ValueError("path may not contain '.', '..' or empty segments")
    want, got = urlsplit(base), urlsplit(urljoin(base, path))
    if (got.scheme, got.hostname, got.port) != (want.scheme, want.hostname, want.port) \
            or got.username or got.password:
        raise ValueError("path must stay on Home Assistant")
    return got.geturl()


def ws_commands(*messages, instance=None):
    """Run WebSocket commands (dicts like ``{"type": "config/device_registry/list"}``)
    over one connection and return their results in order.

    Used for data REST doesn't expose (entity / device registries). Raises
    HAError on any failure.
    """
    if _backend is not None:
        return _backend.ws_commands(*messages, **_kw(instance))
    import websocket

    base, token = _conn(instance)
    base = base.rstrip("/")
    url = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/api/websocket"
    try:
        ws = websocket.create_connection(url, timeout=TIMEOUT)
    except (OSError, websocket.WebSocketException) as exc:
        raise HAError(f"connect failed: {exc}") from exc
    try:
        ws.recv()  # auth_required
        ws.send(json.dumps({"type": "auth", "access_token": token}))
        if json.loads(ws.recv()).get("type") != "auth_ok":
            raise HAError("auth failed")
        results = []
        for i, message in enumerate(messages, start=1):
            ws.send(json.dumps({**message, "id": i}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == i:
                    break
            if not msg.get("success"):
                raise HAError(f"{message.get('type')} failed: {msg.get('error')}")
            results.append(msg.get("result"))
        return results
    except (OSError, ValueError, websocket.WebSocketException) as exc:
        raise HAError(f"websocket command failed: {exc}") from exc
    finally:
        ws.close()


_ENTITY_FIELDS = ("entity_id", "device_id", "area_id", "platform", "translation_key",
                  "disabled_by", "hidden_by", "entity_category", "name", "original_name")
_DEVICE_FIELDS = ("id", "name", "name_by_user", "manufacturer", "model", "area_id", "disabled_by")


def get_registry(platform=None, instance=None):
    """The entity, device and area registries, trimmed to what apps need.

    Returns ``{"entities": [...], "devices": [...], "areas": [...],
    "unit_system": {...}}``. Entities carry ``entity_id``, ``device_id``,
    ``area_id``, ``platform``, ``translation_key``, ``disabled_by``,
    ``hidden_by``, ``entity_category``, ``name`` and ``original_name``;
    ``platform`` keeps only that integration's entities. Devices are the ones
    those entities belong to, with ``id``, ``name``, ``name_by_user``,
    ``manufacturer``, ``model``, ``area_id`` and ``disabled_by``. Areas are
    ``{"area_id", "name"}`` for the areas those entities or devices are in.
    ``unit_system`` comes from HA's config. Hubs older than SDK 0.38 send no
    ``areas`` (and none of the newer fields), so read them with ``.get``.

    In a container the broker answers this (op ``ha.registry``) and returns
    only the entities the app's ``ha.read`` grants cover. Raises HAError on
    failure.
    """
    if _backend is not None:
        return _backend.get_registry(platform=platform, **_kw(instance))
    entities, devices, areas, config = ws_commands(
        {"type": "config/entity_registry/list"},
        {"type": "config/device_registry/list"},
        {"type": "config/area_registry/list"},
        {"type": "get_config"},
        instance=instance,
    )
    ents = [
        {k: e.get(k) for k in _ENTITY_FIELDS}
        for e in entities or ()
        if e.get("entity_id") and (platform is None or e.get("platform") == platform)
    ]
    device_ids = {e["device_id"] for e in ents if e["device_id"]}
    devs = [{k: d.get(k) for k in _DEVICE_FIELDS} for d in devices or () if d.get("id") in device_ids]
    area_ids = {x["area_id"] for x in (*ents, *devs) if x["area_id"]}
    ars = [{"area_id": a.get("area_id"), "name": a.get("name")}
           for a in areas or () if a.get("area_id") in area_ids]
    return {"entities": ents, "devices": devs, "areas": ars,
            "unit_system": dict((config or {}).get("unit_system") or {})}


def __getattr__(name):
    # ``requests`` (and charset_normalizer) cost a few MB, and an app in a
    # container talks to Home Assistant through the broker instead, so it is
    # imported on first use. ``bdh_sdk.ha.requests`` still works.
    if name == "requests":
        import requests
        return requests
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
