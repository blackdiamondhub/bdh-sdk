"""Secret-looking URL query values out of every log line an app container writes.

A credential in a URL's query (a signed screen id, a token, a signature) ends up
in logs as part of the URL: uvicorn logs every websocket handshake with its full
query string, even with its access log off. :func:`install` makes every log
record in the process go through :func:`redact` when it is created, and
:class:`RedactFilter` does the same on the runtime's handlers as a second layer.

The rule (the hub's MCP redaction and the BDH Display use the same one):

- a ``name=value`` pair after a URL separator (``?``, ``&`` or ``;``, or their
  percent-encoded forms ``%3F``, ``%26``, ``%3B``) with ``=`` or ``%3D``;
- whose name, percent-decoded and lower-cased, is one of :data:`EXACT` or
  contains one of :data:`CONTAINS`;
- has its value replaced by :data:`MARK` up to the next ``&``, ``;``, ``#``,
  whitespace, quote, ``<``, ``>``, backslash or ``%26``. The name and the other
  parameters stay, so the line is still useful.

Over-redaction (``keyboard=``, ``author=``) is accepted. Not covered: a bare
``name=value`` with no URL separator, ``print()`` and direct writes to
``sys.stdout``/``sys.stderr``.
"""
import logging
import re
import threading
from urllib.parse import unquote

__all__ = ["CONTAINS", "EXACT", "MARK", "RedactFilter", "install", "installed", "redact", "redact_record",
           "secret_name", "uvicorn_log_config"]

MARK = "[redacted]"
EXACT = frozenset({"screen", "sig", "code", "pin", "otp", "session", "ticket", "pwd", "jwt"})
CONTAINS = ("token", "key", "secret", "signature", "password", "passwd", "credential", "auth", "hmac")

_PAIR = re.compile(
    r"(?P<head>(?:[?&;]|%3[Ff]|%26|%3[Bb])"
    r"(?P<name>(?:(?!%3[DdFfBb]|%26)[A-Za-z0-9._~%+-])+)(?:=|%3[Dd]))"
    r"(?P<value>(?:(?!%26)[^&;#\s\"'<>\\])+)")


def secret_name(name):
    """Whether a query parameter called ``name`` carries a credential."""
    try:
        name = unquote(name)
    except Exception:  # noqa: BLE001 - a malformed escape: judge the raw name
        pass
    name = name.strip().lower()
    return name in EXACT or any(part in name for part in CONTAINS)


def redact(text):
    """``text`` with the value of every secret-looking query parameter replaced by :data:`MARK`."""
    if not isinstance(text, str) or ("=" not in text and "%3d" not in text.lower()):
        return text
    out, pos = [], 0
    while True:
        match = _PAIR.search(text, pos)
        if match is None:
            break
        if match.group("value") == MARK or not secret_name(match.group("name")):
            # Not a secret: only its head is consumed, so a pair nested in the value
            # (``next=%2Fcb%3Ftoken%3D...``) is still found.
            out.append(text[pos:match.end("head")])
            pos = match.end("head")
            continue
        out.append(text[pos:match.start()] + match.group("head") + MARK)
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)


def _arg(value):
    if isinstance(value, str):
        return redact(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 - leave what can't be shown; the format call fails the same way
        return value
    clean = redact(text)
    return value if clean == text else clean


def _format_exception(exc_info):
    return logging.Formatter().formatException(exc_info)


def redact_record(record):
    """Redact ``record`` in place: its args, its message, its exception and stack text.

    String args are redacted one by one, so formatters that read ``args`` (uvicorn's access
    formatter) keep working. If the formatted message still holds a secret (the name in the
    format string, the value in an arg), the record is flattened: ``msg`` becomes the redacted
    message and ``args`` empty.
    """
    try:
        msg = record.msg
        args = record.args
        if args:
            if isinstance(args, dict):
                record.args = {k: _arg(v) for k, v in args.items()}
            elif isinstance(args, tuple):
                record.args = tuple(_arg(v) for v in args)
        if isinstance(msg, str) and not record.args:
            record.msg = redact(msg)
        else:
            full = record.getMessage()
            clean = redact(full)
            if clean != full:
                record.msg, record.args = clean, ()
        if record.exc_info and not record.exc_text:
            record.exc_text = _format_exception(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
    except Exception:  # noqa: BLE001 - a bad log call must fail where logging reports it, not here
        pass
    return record


class RedactFilter(logging.Filter):
    """A handler filter that redacts each record (and never drops one)."""

    def filter(self, record):
        redact_record(record)
        return True


_lock = threading.Lock()


def install():
    """Redact every log record this process creates, from now on. Idempotent."""
    with _lock:
        current = logging.getLogRecordFactory()
        if getattr(current, "_bdh_redact", False):
            return
        previous = current

        def factory(*args, **kwargs):
            return redact_record(previous(*args, **kwargs))

        factory._bdh_redact = True
        logging.setLogRecordFactory(factory)


def installed():
    """Whether :func:`install` is in effect for new records."""
    return bool(getattr(logging.getLogRecordFactory(), "_bdh_redact", False))


def uvicorn_log_config():
    """uvicorn's own logging config with :class:`RedactFilter` on its handlers."""
    import copy

    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["bdh_redact"] = {"()": "bdh_sdk.logredact.RedactFilter"}
    for handler in config.get("handlers", {}).values():
        handler["filters"] = list(handler.get("filters") or ()) + ["bdh_redact"]
    return config
