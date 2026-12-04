"""Data contracts: typed datasets one app publishes and others read.

A contract is a hub-defined, versioned JSON schema such as
``calendar.upcoming/1``. A provider app (one of the contract's allowed
providers) declares a share with ``contract`` in ``PluginSpec.shares`` and
publishes complete snapshots with :func:`publish`. A consumer app declares
``reads=[{"contract": ..., "why": ...}]``, which asks the admin for the
permission ``reads:<contract>``, and reads one dataset per provider with
:func:`open_all`.

The hub's copy of each contract is authoritative and validates every
publish; this module keeps the same definitions so apps validate locally
(before publishing and again after reading) and tests can use them.

Like :mod:`bdh_sdk.shares`, this needs the hub broker (a container app).
"""
import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import events, rpc, shares

__all__ = [
    "CONTRACTS",
    "Contract",
    "ContractError",
    "Dataset",
    "GRANTED",
    "DECLINED",
    "NO_PROVIDER",
    "encode",
    "get",
    "on_change",
    "open_all",
    "publish",
    "state",
    "validate",
]

log = logging.getLogger(__name__)

PERSONAL = "personal"
GENERAL = "general"

GRANTED = "granted"
DECLINED = "declined"
NO_PROVIDER = "no_provider"

# The hub refuses a contract share published again within this many seconds
# (``rate_limited``); :func:`publish` waits and sends the latest data instead.
MIN_INTERVAL = 60.0


class ContractError(ValueError):
    """Data doesn't match its contract, or the contract is unknown."""


@dataclass(frozen=True)
class Contract:
    """One contract: ``schema`` is a small JSON Schema subset (object with
    ``properties``/``required``/``additionalProperties: false``, array with
    ``items``/``maxItems``, string with ``minLength``/``maxLength``, boolean),
    ``max_bytes`` caps the encoded snapshot, ``providers`` are the catalog app
    ids allowed to publish it."""

    id: str
    title: str
    description: str
    schema: dict = field(hash=False)
    max_bytes: int
    sensitivity: str
    providers: tuple[str, ...]


def _obj(**props):
    return {"type": "object", "properties": props, "required": sorted(props),
            "additionalProperties": False}


def _str(min_length=0, max_length=None):
    out = {"type": "string"}
    if min_length:
        out["minLength"] = min_length
    if max_length is not None:
        out["maxLength"] = max_length
    return out


CALENDAR_UPCOMING = Contract(
    id="calendar.upcoming/1",
    title="Upcoming calendar events",
    description=("Titles, times and places of events for the next 30 days, from calendars "
                 "you've chosen to share (not notes or attendees)."),
    schema=_obj(
        generated=_str(),
        events={"type": "array", "maxItems": 2000, "items": _obj(
            id=_str(1, 300),
            occurrence=_str(0, 40),
            title=_str(0, 200),
            start=_str(),
            end=_str(),
            all_day={"type": "boolean"},
            location=_str(0, 200),
        )},
    ),
    max_bytes=1024 * 1024,
    sensitivity=PERSONAL,
    providers=("hub_calendar",),
)

CONTRACTS = {c.id: c for c in (CALENDAR_UPCOMING,)}


def get(contract):
    """The :class:`Contract` with id ``contract``; ContractError if unknown."""
    if isinstance(contract, Contract):
        return contract
    try:
        return CONTRACTS[contract]
    except (KeyError, TypeError):
        raise ContractError(f"unknown contract {contract!r}") from None


def _check(schema, value, path):
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict):
            raise ContractError(f"{path}: must be an object")
        props = schema["properties"]
        extra = sorted(str(k) for k in value if k not in props)
        if extra:
            raise ContractError(f"{path}: unknown fields {extra}")
        for key in schema.get("required", ()):
            if key not in value:
                raise ContractError(f"{path}: missing {key!r}")
        for key, sub in props.items():
            if key in value:
                _check(sub, value[key], f"{path}.{key}")
    elif kind == "array":
        if not isinstance(value, list):
            raise ContractError(f"{path}: must be an array")
        if len(value) > schema.get("maxItems", len(value)):
            raise ContractError(f"{path}: more than {schema['maxItems']} items")
        for i, item in enumerate(value):
            _check(schema["items"], item, f"{path}[{i}]")
    elif kind == "string":
        if not isinstance(value, str):
            raise ContractError(f"{path}: must be a string")
        if len(value) < schema.get("minLength", 0):
            raise ContractError(f"{path}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ContractError(f"{path}: longer than {schema['maxLength']}")
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise ContractError(f"{path}: must be true or false")
    else:  # pragma: no cover - a bad definition, not bad data
        raise ContractError(f"{path}: unsupported schema type {kind!r}")


def encode(contract, data):
    """``data`` as the compact UTF-8 JSON bytes the hub stores.

    ContractError if it doesn't validate or is over the size cap.
    """
    c = validate(contract, data)
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(body) > c.max_bytes:
        raise ContractError(f"{c.id}: {len(body)} bytes, more than {c.max_bytes}")
    return body


def validate(contract, data):
    """Check ``data`` strictly against ``contract`` (unknown fields are errors).

    Returns the :class:`Contract`; raises ContractError with the first problem.
    """
    c = get(contract)
    _check(c.schema, data, "$")
    return c


def _app_id():
    return os.environ.get(rpc.APP_ENV, "")


def _list():
    return shares._call("shares.list", {})


# --- provider ------------------------------------------------------------------

_pub_lock = threading.RLock()
_published = {}  # (contract, name) -> sha256 of the last bytes published by this process
_last_ok = {}  # (contract, name) -> time.monotonic() of that publish
_pending = {}  # (contract, name) -> bytes waiting for the rate limit window
_timers = {}  # (contract, name) -> threading.Timer
_share_names = {}  # (app id, contract) -> this app's share name for it


def _share_name(c):
    key = (os.environ.get("BDH_APP_ID", ""), c.id)
    name = _share_names.get(key)
    if name is None:
        name = _share_names[key] = _find_share_name(c)
    return name


def _find_share_name(c):
    try:
        from .runtime import app_spec
        spec = app_spec()
    except Exception:  # noqa: BLE001
        spec = None
    if spec is not None:
        names = [s["name"] for s in spec.shares if s.get("contract") == c.id]
    else:
        me = _app_id()
        names = [s.get("name") for s in shares.list_shares()
                 if s.get("contract") == c.id and (not me or s.get("provider") == me)]
    if not names:
        raise ContractError(f"this app declares no share with contract {c.id!r} in PluginSpec.shares")
    return names[0]


def publish(contract, data, *, name=None):
    """Publish ``data`` as this app's latest snapshot of ``contract``.

    Validates locally, encodes compact JSON and publishes it to the share
    declared with that contract (or ``name``). Returns the new revision
    number, or None when nothing was sent now: the bytes are what this
    process last published, or the hub's once-a-minute limit applies, in
    which case the latest data is sent when the window ends (later calls
    replace it). ContractError for invalid data; SharesError for other hub
    refusals.
    """
    c = get(contract)
    body = encode(c, data)
    key = (c.id, name or _share_name(c))
    sha = hashlib.sha256(body).hexdigest()
    with _pub_lock:
        if _published.get(key) == sha:
            _drop_pending(key)
            return None
        if key in _pending:
            _pending[key] = body
            return None
        wait = _wait(key)
        if wait > 0:
            _defer(key, body, wait)
            return None
        return _send(key, body, sha)


def _wait(key):
    last = _last_ok.get(key)
    return 0 if last is None else MIN_INTERVAL - (time.monotonic() - last)


def _send(key, body, sha):
    try:
        revision = shares.publish(key[1], body)
    except shares.SharesError as exc:
        if exc.code != "rate_limited":
            raise
        _defer(key, body, MIN_INTERVAL)
        return None
    _published[key] = sha
    _last_ok[key] = time.monotonic()
    return revision


def _drop_pending(key):
    _pending.pop(key, None)
    timer = _timers.pop(key, None)
    if timer is not None:
        timer.cancel()


def _defer(key, body, wait):
    _pending[key] = body
    if key not in _timers:
        timer = threading.Timer(max(wait, 0.01), _flush, args=(key,))
        timer.daemon = True
        _timers[key] = timer
        timer.start()


def _flush(key):
    with _pub_lock:
        _timers.pop(key, None)
        body = _pending.pop(key, None)
        if body is None:
            return
        sha = hashlib.sha256(body).hexdigest()
        if _published.get(key) == sha:
            return
        try:
            _send(key, body, sha)
        except Exception:  # noqa: BLE001
            log.warning("delayed publish of %s (%s) failed", key[0], key[1], exc_info=True)


# --- consumer ------------------------------------------------------------------

@dataclass(frozen=True)
class Dataset:
    """One provider's latest snapshot of a contract; ``data`` passed
    :func:`validate` here too. ``rev`` is the hub's unique revision id."""

    provider: str
    provider_title: str
    name: str
    rev: int
    data: Any = field(hash=False, compare=False)


_read_lock = threading.Lock()
_datasets = {}  # (contract, provider, name) -> Dataset
_names = {}  # (provider, name) -> contract, from the last shares.list


def _remember(listed):
    for s in listed:
        _names[(s.get("provider"), s.get("name"))] = s.get("contract")


def open_all(contract):
    """Every dataset of ``contract`` this app may read, one per provider share.

    Unchanged datasets come from a cache (``if_rev``). Providers no longer
    listed (uninstalled, or the read revoked) drop out; data that doesn't
    validate is skipped with a warning. Raises SharesError if the hub can't
    be asked (keep what you had and retry later).
    """
    c = get(contract)
    me = _app_id()
    listed = list(_list().get("shares") or [])
    entries = [s for s in listed if s.get("contract") == c.id and s.get("provider") != me]
    out = []
    with _read_lock:
        _remember(listed)
        live = {(c.id, s.get("provider"), s.get("name")) for s in entries}
        for key in [k for k in _datasets if k[0] == c.id and k not in live]:
            del _datasets[key]
    for s in entries:
        provider, name = s.get("provider"), s.get("name")
        key = (c.id, provider, name)
        rev = int(s.get("rev") or 0)
        if not rev:
            continue
        with _read_lock:
            cached = _datasets.get(key)
        if cached is not None and cached.rev == rev:
            out.append(cached)
            continue
        try:
            opened = shares.open_share(provider, name, if_rev=cached.rev if cached else None)
        except shares.SharesError as exc:
            if exc.code in ("forbidden", "not_found"):
                with _read_lock:
                    _datasets.pop(key, None)
            elif cached is not None:
                log.info("couldn't refresh %s from %s (%s); using the cached copy", c.id, provider, exc.code)
                out.append(cached)
            continue
        if opened is None:
            if cached is not None:
                out.append(cached)
            continue
        try:
            data = json.loads(opened.data.decode("utf-8"))
            validate(c, data)
        except (ValueError, UnicodeDecodeError) as exc:
            log.warning("ignoring %s from %s/%s: %s", c.id, provider, name, exc)
            with _read_lock:
                _datasets.pop(key, None)
            continue
        ds = Dataset(provider=provider, provider_title=s.get("provider_title") or provider, name=name,
                     rev=opened.rev or rev, data=data)
        with _read_lock:
            _datasets[key] = ds
        out.append(ds)
    return out


def state(contract):
    """``"granted"`` (the admin approved ``reads:<contract>`` and some app
    provides it), ``"no_provider"`` (approved, but no provider is installed)
    or ``"declined"`` (not approved). Raises SharesError if the hub can't be
    asked."""
    c = get(contract)
    res = _list()
    listed = list(res.get("shares") or [])
    with _read_lock:
        _remember(listed)
    reads = res.get("reads")
    if reads is not None and c.id not in reads:
        return DECLINED
    me = _app_id()
    if any(s.get("contract") == c.id and s.get("provider") != me for s in listed):
        return GRANTED
    return NO_PROVIDER


def on_change(contract, handler: Callable[[str, str], Any]):
    """Call ``handler(provider, name)`` when a provider publishes ``contract``.

    Wraps the hub's ``_shares/<provider>/<name>`` event, which only reaches a
    running app: also call :func:`open_all` on start and on a timer. The
    handler runs on the events thread and must not block. Returns the
    :class:`bdh_sdk.events.Subscription`.
    """
    c = get(contract)
    if not callable(handler):
        raise TypeError("handler must be callable")

    def matched(provider, name):
        try:
            handler(provider, name)
        except Exception:  # noqa: BLE001
            log.exception("contract %s handler failed", c.id)

    def lookup(provider, name):
        try:
            listed = list(_list().get("shares") or [])
        except shares.SharesError:
            return
        with _read_lock:
            _remember(listed)
            found = _names.get((provider, name))
        if found == c.id:
            matched(provider, name)

    def on_event(event):
        data = event.data if isinstance(event.data, dict) else {}
        parts = event.topic.split("/")
        provider = data.get("provider") or (parts[1] if len(parts) > 2 else "")
        name = data.get("name") or (parts[2] if len(parts) > 2 else "")
        if not provider or provider == _app_id():
            return
        if "contract" in data:
            found = data.get("contract")
        else:
            with _read_lock:
                found = _names.get((provider, name), ...)
            if found is ...:
                threading.Thread(target=lookup, args=(provider, name), name="bdh-contracts", daemon=True).start()
                return
        if found == c.id:
            matched(provider, name)

    return events.subscribe("_shares/+/+", on_event)


def _reset():
    """Forget every cache and pending publish. Meant for tests."""
    with _pub_lock:
        for key in list(_timers):
            _drop_pending(key)
        _published.clear()
        _last_ok.clear()
        _pending.clear()
        _share_names.clear()
    with _read_lock:
        _datasets.clear()
        _names.clear()

