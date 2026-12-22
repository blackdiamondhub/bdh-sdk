"""A hub app without Django: just the hub's ``/_bdh/`` endpoints over ASGI.

``python -m bdh_sdk.runtime`` serves an app whose spec says
``headless=True`` with :func:`application` on uvicorn instead of Django.
A headless app has no pages, models, templates or websockets (connectors,
background workers), so it skips Django's import, setup, ORM and middleware
and runs in a fraction of the memory.

It answers the hub exactly like the Django runtime (the same
:mod:`bdh_sdk.runtime.endpoints` code):

- ``GET|HEAD /_bdh/health``: unsigned liveness for the supervisor.
- ``GET /_bdh/manifest``, ``POST /_bdh/hook``, ``POST /_bdh/events``,
  ``GET /_bdh/push/authorize``, ``GET /_bdh/appliances/mapping``,
  ``POST /_bdh/appliances/decode``, ``POST /_bdh/appliances/execute`` and
  ``POST /_bdh/appliances/translate``.

Every other request must carry the hub's signature like
:class:`bdh_sdk.identity.IdentityMiddleware` checks it (method, full path,
time, single-use nonce, identity and, for ``/_bdh/`` paths, the body hash)
and gets 403 without one, 405 for the wrong method on a ``/_bdh/`` path and
404 for anything else. Nothing here imports Django.
"""
import asyncio
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module

from .. import identity
from . import endpoints

__all__ = ["application", "main", "setup"]

log = logging.getLogger(__name__)

# Django's DATA_UPLOAD_MAX_MEMORY_SIZE in the Django runtime.
MAX_BODY = 10 * 1024 * 1024
HEALTH_PATH = "/_bdh/health"


class _Headers(dict):
    """Request headers by lower-case name (``get`` ignores case, like Django's)."""

    def get(self, key, default=None):
        return super().get(key.lower(), default)


class Request:
    """What the endpoints (and ``push.authorize`` callbacks) see of a request.

    Mirrors the attributes :class:`~bdh_sdk.identity.IdentityMiddleware`
    sets on a Django request.
    """

    def __init__(self, method, path, query, headers, body):
        self.method = method
        self.path = path
        self.query_string = query
        self.headers = headers
        self.body = body
        self.user = identity.ANONYMOUS
        self.bdh_internal = path.startswith(identity.INTERNAL_PREFIX)
        self.bdh_mode = "guest"
        self.bdh_stay_key = ""
        self.bdh_hub_origin = ""
        self.bdh_identity = {}

    def get_full_path(self):
        return self.path + ("?" + self.query_string if self.query_string else "")


def _routes():
    return {
        "/_bdh/manifest": ("GET", lambda spec, req: (200, endpoints.describe(spec))),
        "/_bdh/hook": ("POST", lambda spec, req: endpoints.hook(spec, endpoints.json_body(req.body),
                                                                   req.bdh_identity)),
        "/_bdh/events": ("POST", lambda spec, req: endpoints.events(endpoints.json_body(req.body))),
        "/_bdh/push/authorize": ("GET", lambda spec, req: endpoints.push_authorize(spec, req)),
        "/_bdh/appliances/mapping": ("GET", lambda spec, req: endpoints.appliances_mapping(spec)),
        "/_bdh/appliances/decode": (
            "POST", lambda spec, req: endpoints.appliances_decode(spec, endpoints.json_body(req.body))),
        "/_bdh/appliances/execute": (
            "POST", lambda spec, req: endpoints.appliances_execute(spec, endpoints.json_body(req.body))),
        "/_bdh/appliances/translate": (
            "POST", lambda spec, req: endpoints.appliances_translate(spec, endpoints.json_body(req.body))),
    }


# Routes that run on the execute pool instead of the single worker (a vendor call can take seconds).
_OWN_POOL = frozenset({"/_bdh/appliances/execute"})


async def _send_json(send, status, payload, head=False):
    body = json.dumps(payload, separators=(",", ":")).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
    ]})
    await send({"type": "http.response.body", "body": b"" if head else body})


async def _send_text(send, status, text):
    body = text.encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
    ]})
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive):
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_BODY:
            return False
        chunks.append(chunk)
        if not message.get("more_body"):
            return b"".join(chunks)


def application(spec, token=None):
    """The ASGI app serving ``spec`` (a headless :class:`~bdh_sdk.plugins.PluginSpec`).

    ``token`` defaults to ``BDH_APP_TOKEN``. Handlers run one at a time on a
    single worker thread, like Django's sync views under ASGI.
    """
    token = os.environ.get("BDH_APP_TOKEN", "") if token is None else token
    routes = _routes()
    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bdh-headless")

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4404})
            return
        method = scope["method"].upper()
        path = scope["path"]
        if path == HEALTH_PATH and method in ("GET", "HEAD"):
            status, payload = endpoints.health(spec)
            return await _send_json(send, status, payload, head=method == "HEAD")
        raw_path = scope.get("raw_path") or path.encode()
        query = scope.get("query_string", b"").decode("latin-1")
        headers = _Headers((k.decode("latin-1").lower(), v.decode("latin-1"))
                           for k, v in scope.get("headers") or ())
        body = await _read_body(receive)
        if body is None:
            return
        if body is False:
            return await _send_json(send, 413, {"error": "too large"})
        request = Request(method, path, query, headers, body)
        full_path = raw_path.decode("latin-1") + ("?" + query if query else "")
        ident = identity.verify(token, method, full_path, headers,
                                body=body if request.bdh_internal else None)
        if ident is None:
            return await _send_text(send, 403, "not signed by the hub")
        request.user = identity.user_for(ident)
        request.bdh_identity = ident
        request.bdh_mode = str(ident.get("mode") or "guest")
        request.bdh_stay_key = str(ident.get("stay") or "")
        request.bdh_hub_origin = str(ident.get("o") or "")
        route = routes.get(path)
        if route is None:
            return await _send_json(send, 404, {"error": "not found"})
        want, handler = route
        if method != want:
            return await _send_json(send, 405, {"error": "method not allowed"})
        # Every route is under /_bdh/, so the signature covered the body too.
        loop = asyncio.get_running_loop()
        pool = worker
        if path in _OWN_POOL:
            from . import commands

            pool = commands.EXECUTOR
        status, payload = await loop.run_in_executor(pool, handler, spec, request)
        await _send_json(send, status, payload)

    return app


def setup(spec):
    """Configure logging, time zone and the broker, then run the app's ``startup``."""
    from .. import logredact

    logging.basicConfig(level=os.environ.get("BDH_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s")
    # Secret-looking query values out of the root handlers' output (#47).
    for handler in logging.getLogger().handlers:
        logredact.protect(handler)
    tz = os.environ.get("BDH_TIME_ZONE")
    if tz and hasattr(time, "tzset"):
        # What Django does with TIME_ZONE, so local time matches the Django runtime.
        os.environ["TZ"] = tz
        time.tzset()
    from .. import rpc

    if rpc.configured() and not rpc.installed():
        rpc.install()
        rpc.announce()
    import_module(spec.app)
    if spec.startup:
        module, _, name = spec.startup.rpartition(".")
        getattr(import_module(module), name)()


def main(spec):
    """Serve the headless app ``spec`` with uvicorn (one worker, no websockets)."""
    import uvicorn

    setup(spec)
    uvicorn.run(
        application(spec),
        host=os.environ.get("BDH_HOST", "0.0.0.0"),
        port=int(os.environ.get("BDH_PORT", "8000")),
        workers=1,
        lifespan="off",
        ws="none",
        access_log=False,
        proxy_headers=False,
        server_header=False,
        log_config=None,
    )
