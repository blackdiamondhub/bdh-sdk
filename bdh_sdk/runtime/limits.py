"""Cap how many HTTP requests the runtime serves at once.

Django's ASGI handler runs each request's sync code in its own thread
(asgiref ``ThreadSensitiveContext``), so every in-flight request is a thread,
and every thread counts against the container's pids limit (128 by default in
the supervisor). Without a cap, about 100 concurrent requests exhaust it:
``can't start new thread``, and the app answers 500 until the burst passes.

:class:`ConcurrencyLimit` wraps the HTTP application. At most ``limit``
requests run at once; up to ``queue`` more wait (as coroutines, no thread) for
at most ``wait`` seconds; the rest get ``503`` with ``Retry-After``. The
supervisor's health probe is never queued, so a busy app stays healthy.
Websockets and lifespan pass straight through.

``BDH_MAX_REQUESTS`` overrides the default limit (1-:data:`MAX_LIMIT`).
"""
import asyncio
import logging
import os
import time

from .middleware import HEALTH_PATH

log = logging.getLogger(__name__)

ENV = "BDH_MAX_REQUESTS"
# Sized under the supervisor's pids limit (128): 32 request threads, plus
# asyncio's default executor (up to min(32, cpus + 4)), the app's own workers
# and the interpreter's, leaves roughly half the budget spare.
DEFAULT_LIMIT = 32
MAX_LIMIT = 64
QUEUE_FACTOR = 2      # waiting requests allowed per running one
WAIT_SECONDS = 10.0   # longest a request waits for a slot
RETRY_AFTER = 2       # seconds, sent with 503
LOG_EVERY = 60.0      # seconds between "busy" warnings


def limit_from_env(environ=None):
    """The request cap from ``BDH_MAX_REQUESTS``, or :data:`DEFAULT_LIMIT`."""
    raw = (environ if environ is not None else os.environ).get(ENV, "").strip()
    if not raw:
        return DEFAULT_LIMIT
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s=%r is not a number; using %d", ENV, raw, DEFAULT_LIMIT)
        return DEFAULT_LIMIT
    if not 1 <= value <= MAX_LIMIT:
        clamped = min(max(value, 1), MAX_LIMIT)
        log.warning("%s=%d is outside 1-%d; using %d", ENV, value, MAX_LIMIT, clamped)
        return clamped
    return value


class ConcurrencyLimit:
    """ASGI middleware: at most ``limit`` HTTP requests in flight (see module doc)."""

    def __init__(self, app, limit=None, queue=None, wait=WAIT_SECONDS,
                 exempt=(HEALTH_PATH,)):
        self.app = app
        self.limit = limit if limit is not None else limit_from_env()
        self.queue = queue if queue is not None else self.limit * QUEUE_FACTOR
        self.wait = wait
        self.exempt = frozenset(exempt)
        self.running = 0
        self.waiting = 0
        self.refused = 0
        self._slots = asyncio.Semaphore(self.limit)
        self._logged = 0.0

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") in self.exempt:
            return await self.app(scope, receive, send)
        if self._slots.locked() and self.waiting >= self.queue:
            return await self._busy(send, "queue full")
        self.waiting += 1
        try:
            await asyncio.wait_for(self._slots.acquire(), self.wait)
        except asyncio.TimeoutError:
            return await self._busy(send, "waited %gs" % self.wait)
        finally:
            self.waiting -= 1
        self.running += 1
        try:
            return await self.app(scope, receive, send)
        finally:
            self.running -= 1
            self._slots.release()

    async def _busy(self, send, why):
        self.refused += 1
        now = time.monotonic()
        if now - self._logged >= LOG_EVERY:
            self._logged = now
            log.warning("busy (%s): %d running, %d waiting; answered 503 (%d so far)",
                        why, self.running, self.waiting, self.refused)
        body = b"Busy, try again shortly.\n"
        await send({"type": "http.response.start", "status": 503, "headers": [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"content-length", str(len(body)).encode()),
            (b"retry-after", str(RETRY_AFTER).encode()),
            (b"cache-control", b"no-store"),
        ]})
        await send({"type": "http.response.body", "body": body})
