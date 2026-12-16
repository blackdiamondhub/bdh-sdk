"""Secret-looking URL query values out of the log lines an app container writes.

A credential in a URL's query (a signed screen id, a token, a signature) ends up in
logs as part of the URL: uvicorn logs every websocket handshake with its full query
string, even with its access log off (bdh-app-voice#47).

Redaction happens on output only. :class:`RedactFormatter` wraps a handler's formatter
and redacts the text it produces. Records are never changed, so other handlers, filters
and formatters see them as they were. The runtime protects its own handlers: uvicorn's
(:func:`uvicorn_log_config`), the Django console handler, and the headless root handlers
(:func:`protect`). A handler an app adds itself is its own to protect.

The rule (the hub's MCP read side and the BDH Display port it; all three load
``bdh_sdk/testing/logredact_vectors.json``):

- **Parameter lists.** A list starts after a raw ``?`` (query) or ``#`` (fragment), or
  at a raw ``&`` or ``;`` directly followed by ``name=``. Pairs are split on raw ``&``
  and ``;`` only. A ``%26`` inside a value is part of the value. The list ends at
  whitespace, a quote, ``<``, ``>`` or a backslash. A ``#`` ends a query, and the
  fragment after it is scanned as its own list, so a query value never runs into it. A
  fragment that starts with a route (``#/callback?screen=...``: a leading ``/`` or ``!``
  and no ``=`` before the first ``?``) keeps the route up to that ``?``; the parameters
  follow it. Any other fragment (``#token=ab?cd``) is one parameter list.
- **Secret names.** A name is secret when, percent-decoded, it is one of :data:`EXACT`
  (case-insensitive), or one of its words is in :data:`WORDS`. Words are split on
  ``_ - . ~ +`` and camelCase. So ``api_key``, ``apiKey``, ``X-Amz-Signature`` and
  ``id-token`` are secret; ``keyboard``, ``author``, ``pinned`` and ``zip_code`` are not.
- **Redaction.** A secret pair's non-empty value becomes :data:`MARK` and the name
  stays. Repeated keys are each redacted. Redaction is idempotent.
- **Nested URLs.** A non-secret value holding a raw ``?`` or ``#`` (an unencoded
  redirect target) is scanned as its own text. Encoded nesting
  (``next=%2Fcb%3Ftoken%3D...``) is a separate scan over the whole line, with the
  encoded delimiters: ``%3F`` and ``%23`` start lists, ``%26`` and ``%3B`` split
  pairs, ``%3D`` splits name from value, and a value's start counts too. One level of
  encoding only.

Not covered: a value with no ``name=`` before it (a bare token in a message, a header
dump), names outside the list, doubly encoded nesting, handlers the runtime doesn't own,
``print()`` and direct writes to ``sys.stdout``/``sys.stderr``.
"""
import copy
import importlib
import logging
import re
from urllib.parse import unquote

__all__ = ["EXACT", "MARK", "WORDS", "RedactFormatter", "formatter", "protect", "redact", "secret_name",
           "uvicorn_log_config"]

MARK = "[redacted]"
# Whole names (case-insensitive, after percent-decoding).
EXACT = frozenset({
    "screen", "sig", "code", "pin", "otp", "session", "ticket", "pwd", "jwt", "token", "key", "secret",
    "signature", "password", "passwd", "passcode", "credential", "credentials", "auth", "hmac", "apikey",
    "accesstoken", "authtoken", "idtoken", "refreshtoken", "clientsecret", "privatekey", "sessionid",
    "jsessionid", "phpsessid",
})
# Words that make a compound name secret (``api_key``, ``X-Amz-Signature``, ``accessToken``).
WORDS = frozenset({
    "token", "key", "secret", "signature", "sig", "password", "passwd", "pwd", "passcode", "credential",
    "credentials", "auth", "hmac", "jwt", "otp", "apikey", "sessionid",
})

_NAME = re.compile(r"[A-Za-z0-9._~%+-]+\Z")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[_.~+-]+")
_RAW_AHEAD = re.compile(r"[A-Za-z0-9._~%+-]+=")
_ENC_AHEAD = re.compile(r"(?i)(?:(?!%3d|%3f|%26|%3b|%23)[A-Za-z0-9._~%+-])+%3d")
_STOPS = frozenset("\"'<>\\")

# (query start, fragment start, pair separators, name/value separator) per level
_RAW = (("?",), ("#",), ("&", ";"), "=")
_ENC = (("%3f",), ("%23",), ("%26", "%3b"), "%3d")
ROUTE_STARTS = ("/", "!")
ROUTE_STARTS_ENC = ("/", "!", "%2f", "%21")


def _decode(name):
    for _ in range(3):
        decoded = unquote(name)
        if decoded == name:
            break
        name = decoded
    return name


def secret_name(name):
    """Whether a query parameter called ``name`` carries a credential."""
    name = _decode(name).strip()
    if name.lower() in EXACT:
        return True
    return any(w.lower() in WORDS for w in _SPLIT.split(_CAMEL.sub("_", name)) if w)


def _stop(c):
    return c.isspace() or c in _STOPS


def _at(text, i, tokens, enc):
    for t in tokens:
        part = text[i:i + len(t)]
        if (part.lower() if enc else part) == t:
            return len(t)
    return 0


def _ahead(text, j, enc):
    return (_ENC_AHEAD if enc else _RAW_AHEAD).match(text, j) is not None


def _pair(pair, mark, enc, out):
    eq = _ENC[3] if enc else "="
    idx = pair.lower().find(eq) if enc else pair.find(eq)
    if idx <= 0:
        out.append(pair)
        return
    name, sep, value = pair[:idx], pair[idx:idx + len(eq)], pair[idx + len(eq):]
    if value and value != mark and _NAME.match(name) and secret_name(name):
        out.append(name + sep + mark)
    elif not enc and ("?" in value or "#" in value):
        out.append(name + sep + _scan(value, mark, False))  # an unencoded nested URL
    else:
        out.append(pair)


def _list(text, i, mark, enc, frag, out):
    """Scan one parameter list from ``i``; returns where it ended."""
    qstart, fstart, seps, eq = _ENC if enc else _RAW
    n = len(text)
    # A fragment is a route (#/callback?screen=...) only if it starts with / or ! and has no
    # = before its first ?; otherwise (#token=ab?cd) it is one parameter list.
    route = frag and _at(text, i, ROUTE_STARTS_ENC if enc else ROUTE_STARTS, enc) > 0
    while True:
        j = i
        while j < n:
            c = text[j]
            if _stop(c) or (enc and c in "&;#"):
                break
            if _at(text, j, seps, enc) or (not frag and _at(text, j, fstart, enc)):
                break
            if route and _at(text, j, (eq,), enc):
                route = False  # an assignment before the ?: a parameter list, not a route
            if route and _at(text, j, qstart, enc):
                break
            j += 1
        if route and j < n:
            q = _at(text, j, qstart, enc)
            if q:
                # keep the route and its ?; what follows is the parameter list
                out.append(text[i:j + q])
                i = j + q
                route = False
                continue
        route = False
        _pair(text[i:j], mark, enc, out)
        if j >= n or _stop(text[j]):
            return j
        k = _at(text, j, seps, enc)
        if k:
            out.append(text[j:j + k])
            i = j + k
            continue
        k = 0 if frag else _at(text, j, fstart, enc)
        if k:
            out.append(text[j:j + k])
            return _list(text, j + k, mark, enc, True, out)
        return j  # an encoded list ends at a raw delimiter


def _scan(text, mark, enc):
    qstart, fstart, seps, _ = _ENC if enc else _RAW
    out, i, n = [], 0, len(text)
    if enc and _ahead(text, 0, enc):
        i = _list(text, 0, mark, enc, False, out)
    while i < n:
        k = _at(text, i, qstart, enc)
        if k:
            out.append(text[i:i + k])
            i = _list(text, i + k, mark, enc, False, out)
            continue
        k = _at(text, i, fstart, enc)
        if k:
            out.append(text[i:i + k])
            i = _list(text, i + k, mark, enc, True, out)
            continue
        k = _at(text, i, seps, enc)
        if k and _ahead(text, i + k, enc):
            out.append(text[i:i + k])
            i = _list(text, i + k, mark, enc, False, out)
            continue
        if enc and text[i] == "=" and _ahead(text, i + 1, enc):
            # an encoded query as a raw value (``data=token%3D...``): the value's start counts
            out.append("=")
            i = _list(text, i + 1, mark, enc, False, out)
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def redact(text, mark=MARK):
    """``text`` with the value of every secret-looking query parameter replaced by ``mark``."""
    if not isinstance(text, str):
        return text
    lower = text.lower()
    has_enc = "%3d" in lower
    if "=" not in text and not has_enc:
        return text  # the cheap path: nothing query-like, nothing scanned
    if "=" in text:
        text = _scan(text, mark, False)
    if has_enc:
        text = _scan(text, mark, True)
    return text


class RedactFormatter(logging.Formatter):
    """Formats with ``inner`` and redacts the result. The record is not touched."""

    def __init__(self, inner=None):
        super().__init__()
        self.inner = inner if inner is not None else logging.Formatter()

    def format(self, record):
        return redact(self.inner.format(record))


def _resolve(dotted):
    module, _, attr = dotted.rpartition(".")
    return getattr(importlib.import_module(module), attr)


def formatter(inner="logging.Formatter", **kwargs):
    """A :class:`RedactFormatter` around ``inner(**kwargs)``, for ``dictConfig``'s ``"()"``."""
    cls = _resolve(inner) if isinstance(inner, str) else inner
    return RedactFormatter(cls(**kwargs))


def protect(handler):
    """Make ``handler`` write redacted text (idempotent). Returns the handler."""
    if not isinstance(handler.formatter, RedactFormatter):
        handler.setFormatter(RedactFormatter(handler.formatter))
    return handler


def uvicorn_log_config():
    """uvicorn's own logging config, each formatter wrapped in :class:`RedactFormatter`."""
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    for name, spec in list(config.get("formatters", {}).items()):
        spec = dict(spec)
        inner = spec.pop("()", None) or "logging.Formatter"
        if "format" in spec:  # dictConfig's plain-formatter key, as Formatter's argument
            spec["fmt"] = spec.pop("format")
        config["formatters"][name] = {"()": "bdh_sdk.logredact.formatter", "inner": inner, **spec}
    return config
