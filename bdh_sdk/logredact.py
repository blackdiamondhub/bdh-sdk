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
``bdh_sdk/testing/logredact_vectors.json``) is anchored on names, not on URL structure:
where a name sits (query, fragment, a route in a fragment, a nested redirect target, a
bare ``a=1&b=2`` string) doesn't matter.

- **Names.** A name is a run of ``A-Z a-z 0-9 . _ ~ + -`` and percent escapes other than
  ``%3D %3F %26 %23 %2F %3B``. It counts when it directly follows a boundary (the start of
  the text, whitespace, one of ``? & # ; / ! " ' ( , =``, or ``%3F %26 %23 %2F %3B`` in
  any case) and is directly followed by ``=`` or ``%3D``.
- **Secret names.** A name is secret when, percent-decoded, it is one of :data:`EXACT`
  (case-insensitive), or one of its words is in :data:`WORDS`. Words are split on
  ``_ - . ~ +`` and camelCase. So ``api_key``, ``apiKey``, ``X-Amz-Signature`` and
  ``id-token`` are secret; ``keyboard``, ``author``, ``pinned`` and ``zip_code`` are not.
- **Values.** After ``=`` a value runs to the first raw ``&``, ``#``, whitespace, ``"``,
  ``'``, ``<``, ``>`` or the end, so a ``%26``, ``;``, ``?``, ``/`` or backslash inside it
  is part of it. After ``%3D`` it also stops at ``%26`` and ``%23``. A secret name's
  non-empty value becomes :data:`MARK` and the name stays. Repeated keys are each
  redacted. Redaction is idempotent.
- A non-secret value is not skipped: the scan goes on inside it, so a nested redirect
  target (``next=%2Fcb%3Ftoken%3D...``) is covered, at one level of encoding.

Not covered: a value with no ``name=`` before it (a bare token in a message, a header
dump); names outside the list; a name after a character that is not a boundary
(``x:token=``); doubly encoded nesting (``%253D``); the part of a secret value after a raw
``'`` (the value ends at the quote); handlers the runtime doesn't own; ``print()`` and
direct writes to ``sys.stdout``/``sys.stderr``.
"""
import copy
import importlib
import logging
import re
from urllib.parse import unquote

__all__ = ["EXACT", "MARK", "WORDS", "RedactFormatter", "formatter", "mask", "protect", "redact", "secret_name",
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

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[_.~+-]+")
_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~+-")
_HEX = frozenset("0123456789ABCDEFabcdef")
_BOUNDARY = frozenset("?&#;/!\"'(,=")
_BOUNDARY_ENC = frozenset({"%3f", "%26", "%23", "%2f", "%3b"})
_NOT_NAME_ENC = _BOUNDARY_ENC | {"%3d"}
_VALUE_STOPS = frozenset("&#\"'<>")
_VALUE_STOPS_ENC = frozenset({"%26", "%23"})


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


def _boundary(text, i):
    if i == 0:
        return True
    c = text[i - 1]
    return c.isspace() or c in _BOUNDARY or (i >= 3 and text[i - 3:i].lower() in _BOUNDARY_ENC)


def _name_end(text, i):
    j, n = i, len(text)
    while j < n:
        c = text[j]
        if c in _NAME_CHARS:
            j += 1
        elif (c == "%" and j + 2 < n and text[j + 1] in _HEX and text[j + 2] in _HEX
              and text[j:j + 3].lower() not in _NOT_NAME_ENC):
            j += 3
        else:
            break
    return j


def _value_end(text, j, enc):
    n = len(text)
    while j < n:
        c = text[j]
        if c.isspace() or c in _VALUE_STOPS or (enc and c == "%" and text[j:j + 3].lower() in _VALUE_STOPS_ENC):
            break
        j += 1
    return j


def mask(text, mark=MARK):
    """``(text, n)``: ``text`` with ``n`` secret values replaced by ``mark``. No cheap path."""
    out, last, count, i, n = [], 0, 0, 0, len(text)
    while i < n:
        if not _boundary(text, i):
            i += 1
            continue
        j = _name_end(text, i)
        if j == i:
            i += 1
            continue
        if text.startswith("=", j):
            v, enc = j + 1, False
        elif text[j:j + 3].lower() == "%3d":
            v, enc = j + 3, True
        else:
            i = j
            continue
        if not secret_name(text[i:j]):
            i = v  # the scan goes on inside a non-secret value (a nested redirect target)
            continue
        e = _value_end(text, v, enc)
        if e > v and text[v:e] != mark:
            out.append(text[last:v])
            out.append(mark)
            last = e
            count += 1
        i = max(e, v)
    if not count:
        return text, 0
    out.append(text[last:])
    return "".join(out), count


def redact(text, mark=MARK):
    """``text`` with the value of every secret-looking parameter replaced by ``mark``."""
    if not isinstance(text, str):
        return text
    if "=" not in text and "%3d" not in text.lower():
        return text  # the cheap path: nothing query-like, nothing scanned
    return mask(text, mark)[0]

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
