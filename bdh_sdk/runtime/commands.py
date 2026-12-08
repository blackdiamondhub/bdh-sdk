"""The connector side of a hub command: ``POST /_bdh/appliances/execute`` (seam S4).

The hub sends one signed execute per command attempt. This module checks the
fence and the deadline, claims the attempt in ``/data/.bdh/commands.sqlite``,
runs the connector's ``execute(appliance, command)`` inside
:func:`bdh_sdk.appliances.execute_scope` and stores the answer, so that:

- a replayed attempt never runs the handler twice (its stored answer, or
  ``uncertain`` when it never finished);
- a command that already wrote, or may have, never writes again from this
  container (the local write guard; the hub's write permit is the authority);
- a restart between the permit and the write finds a ``permitted`` row and
  answers ``uncertain`` instead of writing.

Rows are kept 24 h past their ``send_by`` and pruned hourly.
"""
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger(__name__)

#: This process's boot: a ``started`` row from another boot never finished.
BOOT_ID = uuid.uuid4().hex
#: How long a replay of a running attempt waits past ``send_by`` for its answer.
REPLAY_GRACE = 5.0
PRUNE_AFTER = 24 * 3600
PRUNE_EVERY = 3600
#: Executes run here, off the request thread (a vendor call can take seconds).
EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bdh-execute")

STARTED, PERMITTED, DONE = "started", "permitted", "done"
UNCERTAIN = {"result": "uncertain"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    key TEXT NOT NULL,
    command_id TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    target INTEGER NOT NULL,
    boot_id TEXT NOT NULL,
    state TEXT NOT NULL,
    result TEXT,
    send_by REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS attempts_command ON attempts (key, command_id);
CREATE INDEX IF NOT EXISTS attempts_send_by ON attempts (send_by);
"""


def refused(reason, message=""):
    return {"result": "refused", "reason": reason, "message": message}


class Busy(Exception):
    """The claim store can't be used; answered ``refused(busy)`` before any vendor I/O."""


class ClaimStore:
    """The attempts table. Every method opens its own connection (thread-safe)."""

    def __init__(self, path=None, boot_id=None):
        if path is None:
            path = Path(os.environ.get("BDH_DATA_DIR", "/data")) / ".bdh" / "commands.sqlite"
        self.path = Path(path)
        self.boot_id = boot_id or BOOT_ID
        self._ready = False
        self._lock = threading.Lock()
        self._pruned = 0.0

    def _connect(self):
        try:
            if not self._ready:
                with self._lock:
                    if not self._ready:
                        self.path.parent.mkdir(parents=True, exist_ok=True)
                        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
                        try:
                            conn.execute("PRAGMA journal_mode=WAL")
                            conn.executescript(_SCHEMA)
                        finally:
                            conn.close()
                        self._ready = True
            conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            conn.execute("PRAGMA synchronous=FULL")
            return conn
        except (OSError, sqlite3.Error) as exc:
            raise Busy(str(exc)) from exc

    def _txn(self, fn):
        """Run ``fn(conn)`` in ``BEGIN IMMEDIATE`` and commit; :class:`Busy` on any storage error."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                out = fn(conn)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return out
        except sqlite3.Error as exc:
            raise Busy(str(exc)) from exc
        finally:
            conn.close()

    # -- the S4 steps ----------------------------------------------------------------------------

    def claim(self, command, target):
        """Claim ``command``'s attempt. Returns ``("run", None)`` or ``(what, answer)`` to answer now.

        ``what`` is ``"answer"`` (a stored or refused answer) or ``"wait"``
        (the same attempt is running in this boot: poll :meth:`result`).
        """
        def step(conn):
            rows = conn.execute(
                "SELECT attempt_id, payload_digest, target, boot_id, state, result FROM attempts "
                "WHERE key = ? AND command_id = ?", (command.key, command.command_id)).fetchall()
            for _attempt, digest, row_target, _boot, _state, _result in rows:
                if digest != command.payload_digest or row_target != target:
                    return "answer", refused("fence_mismatch", "Another payload was sent under this command.")
            for attempt, _digest, _target, boot, state, result in rows:
                if attempt != command.attempt_id:
                    continue
                if state == DONE:
                    return "answer", json.loads(result)
                if boot == self.boot_id:
                    return "wait", None
                return "answer", UNCERTAIN
            guard = self._guard(rows)
            if guard is not None:
                return "answer", guard
            conn.execute(
                "INSERT INTO attempts (attempt_id, key, command_id, payload_digest, target, boot_id, state, "
                "send_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (command.attempt_id, command.key, command.command_id, command.payload_digest, target,
                 self.boot_id, STARTED, command.send_by))
            return "run", None

        return self._txn(step)

    def _guard(self, rows):
        """The local write guard over a command's rows: an answer when it may already have written."""
        for _attempt, _digest, _target, boot, state, result in rows:
            if state == DONE:
                stored = json.loads(result)
                if stored.get("result") in ("accepted", "confirmed", "uncertain"):
                    return stored
            elif state == PERMITTED:
                return UNCERTAIN
            elif boot != self.boot_id:
                return UNCERTAIN
        return None

    def permit(self, command):
        """The hub granted the write permit: re-check the guard and commit ``permitted``.

        Returns None when the write may go ahead, else the answer to give instead.
        """
        def step(conn):
            rows = conn.execute(
                "SELECT attempt_id, payload_digest, target, boot_id, state, result FROM attempts "
                "WHERE key = ? AND command_id = ? AND attempt_id != ?",
                (command.key, command.command_id, command.attempt_id)).fetchall()
            guard = self._guard(rows)
            if guard is not None:
                return guard
            n = conn.execute("UPDATE attempts SET state = ? WHERE attempt_id = ? AND state = ?",
                             (PERMITTED, command.attempt_id, STARTED)).rowcount
            return None if n == 1 else UNCERTAIN

        return self._txn(step)

    def store(self, command, answer):
        def step(conn):
            conn.execute("UPDATE attempts SET state = ?, result = ? WHERE attempt_id = ?",
                         (DONE, json.dumps(answer), command.attempt_id))

        self._txn(step)

    def result(self, attempt_id):
        """``(state, answer)`` of an attempt, or None."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT state, result FROM attempts WHERE attempt_id = ?",
                               (attempt_id,)).fetchone()
        except sqlite3.Error as exc:
            raise Busy(str(exc)) from exc
        finally:
            conn.close()
        if row is None:
            return None
        return row[0], json.loads(row[1]) if row[1] else None

    def prune(self, now=None, force=False):
        now = time.time() if now is None else now
        if not force and now - self._pruned < PRUNE_EVERY:
            return 0
        self._pruned = now

        def step(conn):
            return conn.execute("DELETE FROM attempts WHERE send_by < ?", (now - PRUNE_AFTER,)).rowcount

        try:
            return self._txn(step)
        except Busy:
            log.warning("pruning commands.sqlite failed", exc_info=True)
            return 0


_store = None
_store_lock = threading.Lock()


def store():
    global _store
    with _store_lock:
        if _store is None:
            _store = ClaimStore()
        return _store


def set_store(claims):
    """Use ``claims`` (a :class:`ClaimStore`) from now on (tests); None for the default."""
    global _store
    with _store_lock:
        _store = claims


def check_fence(fence):
    """The S4 fence against this container's environment; a refused answer, or None."""
    if not isinstance(fence, dict):
        return refused("fence_mismatch", "No fence.")
    image = os.environ.get("BDH_IMAGE_DIGEST", "")
    version = os.environ.get("BDH_APP_VERSION", "")
    if not image or not version:
        log.error("execute refused: BDH_IMAGE_DIGEST or BDH_APP_VERSION isn't set")
        return refused("fence_mismatch", "This container doesn't know its image.")
    if fence.get("image") != image or fence.get("version") != version:
        return refused("fence_mismatch", "The hub expected another image of this app.")
    binding = fence.get("binding")
    if isinstance(binding, bool) or not isinstance(binding, int) or binding < 0:
        return refused("fence_mismatch", "No binding in the fence.")
    return None


def execute(module, appliance, command, target, claims=None):
    """Steps 2–6 of S4 for a verified request: the answer dict (``accepted``, ``refused`` or ``uncertain``)."""
    from .. import appliances as ap

    claims = claims or store()
    claims.prune()
    if ap._clock() >= command.send_by:
        return refused("deadline", "The command's send-by time passed.")
    try:
        what, answer = claims.claim(command, target)
    except Busy:
        log.warning("execute %s: claim store unavailable", command.attempt_id, exc_info=True)
        return refused("busy", "The connector couldn't record the command.")
    if what == "answer":
        return answer
    if what == "wait":
        return _wait(claims, command)

    def on_permit():
        try:
            answer = claims.permit(command)
        except Busy:
            log.warning("execute %s: couldn't record the permit", command.attempt_id, exc_info=True)
            return ap.Refused("busy", "The connector couldn't record the command.")
        if answer is None:
            return None
        scope.blocked = answer
        return ap.Refused("busy", "This command was already sent.")

    with ap.execute_scope(command, on_permit) as scope:
        scope.blocked = None
        try:
            out = module.execute(appliance, command)
        except Exception:
            log.exception("execute %s of %s failed", command.attempt_id, command.key)
            out = None
        answer = _answer(scope, command, out)
    try:
        claims.store(command, answer)
    except Busy:
        log.error("execute %s: couldn't store the answer %s", command.attempt_id, answer.get("result"))
    return answer


def _answer(scope, command, out):
    from .. import appliances as ap

    if scope.blocked is not None:
        # The local guard stopped the write: the earlier attempt's answer stands.
        return scope.blocked
    if isinstance(out, ap.Refused):
        if scope.passed:
            log.error("execute %s refused after its preflight passed; answering uncertain", command.attempt_id)
            return dict(UNCERTAIN)
        return out.to_dict()
    if isinstance(out, (ap.Accepted, ap.Confirmed)):
        if not scope.passed:
            # It may have written without the hub's permit: never claim it didn't.
            log.error("execute %s answered %s without a passed ap.preflight", command.attempt_id,
                      type(out).__name__)
            return dict(UNCERTAIN)
        return out.to_dict()
    if scope.passed:
        if out is not None:
            log.error("execute %s returned %s, not Accepted or Refused", command.attempt_id, type(out).__name__)
        return dict(UNCERTAIN)
    if out is not None:
        log.error("execute %s returned %s, not Accepted or Refused", command.attempt_id, type(out).__name__)
    return refused("busy", "The connector failed before sending.")


def _wait(claims, command):
    until = command.send_by + REPLAY_GRACE
    while time.time() < until:
        time.sleep(0.1)
        try:
            row = claims.result(command.attempt_id)
        except Busy:
            break
        if row and row[0] == DONE:
            return row[1]
    return dict(UNCERTAIN)
