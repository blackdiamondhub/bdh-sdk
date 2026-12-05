"""Cap how many HTTP requests the runtime serves at once.

Django's ASGI handler runs each request's sync code in its own thread
(asgiref ``ThreadSensitiveContext``), so every in-flight request is a thread,
and every thread counts against the container's pids limit (128 by default in
the supervisor). Without a cap, about 100 concurrent requests exhaust it:
``can't start new thread``, and the app answers 500 until the burst passes.

:class:`ConcurrencyLimit` wraps the HTTP application. At most ``limit``
requests run at once; up to ``queue`` more wait (as coroutines, no thread) for
at most ``wait`` seconds; the rest get ``503`` with ``Retry-After``. A waiting
request whose client disconnects gives up its place at once; to notice, it
reads the request while waiting, holding at most :data:`BODY_PER_REQUEST`
of body per request and :data:`BODY_BUDGET` in all (a request that doesn't
fit is left unread until it runs). The supervisor's
health probe (``GET``/``HEAD /_bdh/health``) is never queued, so a busy app
stays healthy. Websockets and lifespan pass straight through.

The cap counts requests, not threads: an app whose views start their own
threads (a fan-out pool per request, a big discovery pool) must bound those
itself so the total stays under the pids limit.

``BDH_MAX_REQUESTS`` overrides the default limit (1-:data:`MAX_LIMIT`).
"""
import asyncio
import collections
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
BODY_BUDGET = 4 * 1024 * 1024       # body bytes all waiting requests may buffer together
BODY_PER_REQUEST = 1024 * 1024      # and any one of them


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
    """Cancel ``task`` and wait for it without raising its error: its result if
    it finished first, else None. Only this coroutine's own cancellation
    propagates."""
    if not task.done():
        task.cancel()
    await asyncio.wait({task})
    if task.cancelled() or task.exception() is not None:
        return None
    return task.result()


class ConcurrencyLimit:
    """ASGI middleware: at most ``limit`` HTTP requests in flight (see module doc)."""

    def __init__(self, app, limit=None, queue=None, wait=WAIT_SECONDS,
                 exempt=(HEALTH_PATH,), body_budget=BODY_BUDGET,
                 body_per_request=BODY_PER_REQUEST):
        self.app = app
        self.limit = limit if limit is not None else limit_from_env()
        self.queue = queue if queue is not None else self.limit * QUEUE_FACTOR
        self.wait = wait
        self.exempt = frozenset(exempt)
        self.body_budget = body_budget
        self.body_per_request = body_per_request
        self.held = 0           # slots taken: running, or handed to a waiter about to run
        self.running = 0        # requests inside the app
        self.waiting = 0
        self.refused = 0
        self.gone = 0           # waiting requests whose client disconnected
        self.body_reserved = 0  # body bytes waiting requests may buffer
        self.body_held = 0      # body bytes waiting requests have buffered
        self.body_peak = 0
        self._waiters = collections.deque()  # one future per waiting request, oldest first
        self._logged = 0.0

    @property
    def free(self):
        return self.limit - self.held

    def _is_exempt(self, scope):
        return scope.get("path") in self.exempt and scope.get("method") in ("GET", "HEAD")

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or self._is_exempt(scope):
            return await self.app(scope, receive, send)
        # Decide synchronously, before any await, so a burst arriving in one
        # loop pass can't all see a free place.
        if self.held < self.limit and not self._waiters:
            self.held += 1
            early = []
        elif self.waiting >= self.queue:
            return await self._busy(send, "queue full")
        else:
            admitted, early = await self._wait(scope, receive)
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
            self._release()

    def _release(self):
        """Give a slot back, handing it straight to the oldest waiter."""
        self.held -= 1
        while self._waiters and self.held < self.limit:
            slot = self._waiters.popleft()
            if not slot.done():
                slot.set_result(True)
                self.held += 1

    def _reserve(self, scope):
        """Body bytes this waiter may buffer while queued, or None: don't read.

        Only a request whose ``Content-Length`` fits both the per-request cap
        and what is left of the shared budget is read while it waits; it
        reserves that much up front, so the bytes held never pass the budget.
        Any other request is not read until it runs (and can't notice its
        client leaving meanwhile)."""
        headers = dict(scope.get("headers") or ())
        if b"transfer-encoding" in headers:
            return None
        try:
            size = int(headers.get(b"content-length", b"0"))
        except ValueError:
            return None
        if not 0 <= size <= self.body_per_request or self.body_reserved + size > self.body_budget:
            return None
        self.body_reserved += size
        return size

    async def _wait(self, scope, receive):
        """Wait for a slot while watching the client.

        Returns ``(True, messages)`` with a slot held, ``(False, [])`` on
        timeout, or ``(None, [])`` if the client disconnected first. Request
        messages read while waiting are returned so the app still gets them.
        Whatever happens (timeout, disconnect, a receive error, cancellation)
        the place, the slot and the body budget are given back."""
        loop = asyncio.get_running_loop()
        slot = loop.create_future()
        self._waiters.append(slot)
        self.waiting += 1
        reserved = self._reserve(scope)
        reading = reserved is not None
        deadline = loop.time() + self.wait
        early, held, recv = [], 0, None
        gone = admitted = False
        try:
            while not slot.done():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                if recv is None and reading:
                    recv = asyncio.ensure_future(receive())
                await asyncio.wait({slot} if recv is None else {slot, recv},
                                   timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                if recv is not None and recv.done():
                    message = recv.result()
                    recv = None
                    early.append(message)
                    if message.get("type") == "http.disconnect":
                        gone = True
                        break
                    size = len(message.get("body", b""))
                    held += size
                    self.body_held += size
                    self.body_peak = max(self.body_peak, self.body_held)
                    if message.get("more_body") and held >= reserved:
                        reading = False  # more than it declared: stop until it runs
            admitted = slot.done() and not gone
        finally:
            # Synchronous, so it happens even if the receive failed or this
            # request was cancelled.
            self.waiting -= 1
            self.body_held -= held
            if reserved:
                self.body_reserved -= reserved
            if not admitted:
                if slot.done() and not slot.cancelled():
                    self._release()  # handed a slot it won't use: pass it on
                else:
                    slot.cancel()
                    with contextlib.suppress(ValueError):
                        self._waiters.remove(slot)
            if recv is not None:
                try:
                    message = await _settle(recv)
                except asyncio.CancelledError:
                    if admitted:
                        self._release()
                    raise
                if admitted and message is not None:
                    early.append(message)
                    if message.get("type") == "http.disconnect":
                        # It left in the same pass the slot came: pass it on.
                        admitted, gone = False, True
                        self._release()
        if gone:
            return None, []
        if not admitted:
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
