"""Cap how many HTTP requests the runtime serves at once.

Django's ASGI handler runs each request's sync code in its own thread
(asgiref ``ThreadSensitiveContext``), so every in-flight request is a thread,
and every thread counts against the container's pids limit (128 by default in
the supervisor). Without a cap, about 100 concurrent requests exhaust it:
``can't start new thread``, and the app answers 500 until the burst passes.

:class:`ConcurrencyLimit` wraps the HTTP application. At most ``limit``
requests run at once; up to ``queue`` more wait (as coroutines, no thread) for
at most ``wait`` seconds; the rest get ``503`` with ``Retry-After``. A waiting
request whose client disconnects gives up its place at once. The supervisor's
health probe (``GET``/``HEAD /_bdh/health``) is never queued, so a busy app
stays healthy. Websockets and lifespan pass straight through.

The cap counts requests, not threads: an app whose views start their own
threads (a fan-out pool per request, a big discovery pool) must bound those
itself so the total stays under the pids limit.

``BDH_MAX_REQUESTS`` overrides the default limit (1-:data:`MAX_LIMIT`).
"""
import asyncio
import contextlib
import logging
import os
import time

from .middleware import HEALTH_PATH

log = logging.getLogger(__name__)

ENV = "BDH_MAX_REQUESTS"
PIDS_LIMIT = 128      # the supervisor's default pids_limit per app container
# 16 request threads, plus asyncio's default executor (at most 32), the app's
# own workers and the interpreter's, leave over half the pids budget for
# threads an app's views start themselves.
DEFAULT_LIMIT = 16
MAX_LIMIT = 32
QUEUE_FACTOR = 2      # waiting requests allowed per running one
WAIT_SECONDS = 5.0    # longest a request waits for a slot (the hub proxy allows 30 s)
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


async def _settle(task):
    """Cancel ``task`` and wait for it; its result if it finished first, else None."""
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    return None if task.cancelled() or task.exception() is not None else task.result()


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
        self.gone = 0         # waiting requests whose client disconnected
        self._slots = asyncio.Semaphore(self.limit)
        self._logged = 0.0

    def _is_exempt(self, scope):
        return scope.get("path") in self.exempt and scope.get("method") in ("GET", "HEAD")

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or self._is_exempt(scope):
            return await self.app(scope, receive, send)
        if self._slots.locked() and self.waiting >= self.queue:
            return await self._busy(send, "queue full")
        self.waiting += 1
        try:
            admitted, early = await self._admit(receive)
        finally:
            self.waiting -= 1
        if admitted is None:
            self.gone += 1
            return None  # the client left while waiting: nobody to answer
        if not admitted:
            return await self._busy(send, "waited %gs" % self.wait)
        self.running += 1
        try:
            return await self.app(scope, self._replay(early, receive), send)
        finally:
            self.running -= 1
            self._slots.release()

    async def _admit(self, receive):
        """Wait for a slot while watching the client.

        Returns ``(True, messages)`` with a slot held, ``(False, [])`` on
        timeout, or ``(None, [])`` if the client disconnected first. Request
        messages read while waiting are returned so the app still gets them."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait
        acquire = asyncio.ensure_future(self._slots.acquire())
        early, recv, finished = [], None, False
        try:
            while not acquire.done():
                if recv is None:
                    recv = asyncio.ensure_future(receive())
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                await asyncio.wait({acquire, recv}, timeout=remaining,
                                   return_when=asyncio.FIRST_COMPLETED)
                if recv.done():
                    message = recv.result()
                    recv = None
                    early.append(message)
                    if message.get("type") == "http.disconnect":
                        break
            finished = True
        finally:
            # Also runs when this request is cancelled: never leak a slot.
            if recv is not None:
                message = await _settle(recv)
                if message is not None:
                    early.append(message)
            got = await _settle(acquire) is True
            gone = any(m.get("type") == "http.disconnect" for m in early)
            if got and (gone or not finished):
                self._slots.release()
                got = False
        if gone:
            return None, []
        if not got:
            return False, []
        return True, early

    @staticmethod
    def _replay(early, receive):
        if not early:
            return receive
        pending = list(early)

        async def replay():
            if pending:
                return pending.pop(0)
            return await receive()
        return replay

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
