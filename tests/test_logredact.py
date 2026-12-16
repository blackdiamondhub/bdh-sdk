"""bdh_sdk.logredact: secret-looking query values never reach a protected handler's output
(bdh-app-voice#47).

The vectors live in ``bdh_sdk/testing/logredact_vectors.json``, shared with the hub MCP's
read-side redaction and the BDH Display's LogRedact, and cover the class (any
credential-looking parameter name, in any URL spelling a log line can hold).
"""
import io
import json
import logging
import logging.config
import unittest
from importlib import resources

from bdh_sdk import logredact
from bdh_sdk.logredact import MARK, redact


def load_vectors():
    data = json.loads(resources.files("bdh_sdk.testing").joinpath("logredact_vectors.json").read_text("utf-8"))
    return data["fake"], data["cases"]


FAKE, CASES = load_vectors()


def fill(s, mark=MARK):
    return s.replace("{F}", FAKE).replace("{M}", mark)


class VectorTests(unittest.TestCase):
    def test_vectors(self):
        self.assertGreaterEqual(len(CASES), 30)
        for case in CASES:
            with self.subTest(case["name"]):
                got = redact(fill(case["in"]))
                self.assertEqual(got, fill(case["out"]))
                self.assertNotIn(FAKE, got)

    def test_idempotent(self):
        for case in CASES:
            with self.subTest(case["name"]):
                once = redact(fill(case["in"]))
                self.assertEqual(redact(once), once)

    def test_other_mark(self):
        for case in CASES:
            with self.subTest(case["name"]):
                self.assertEqual(redact(fill(case["in"], "«redacted»"), "«redacted»"), fill(case["out"], "«redacted»"))

    def test_names(self):
        for name in ("screen", "SIG", "token", "api_key", "apiKey", "X-Amz-Signature", "id-token", "oauth.token",
                     "client_secret", "%74oken", "api%5Fkey", "api%255Fkey", "sessionId"):
            self.assertTrue(logredact.secret_name(name), name)
        for name in ("keyboard", "author", "display", "pinned", "signal", "screens_page", "zip_code", "monkey",
                     "X-Amz-Date", "v", "next", "turkey", "authority"):
            self.assertFalse(logredact.secret_name(name), name)

    def test_cheap_path(self):
        line = "intent lights.on took 120 ms ? not a query"
        self.assertIs(redact(line), line)
        self.assertIs(redact(b"x?token=1"), b"x?token=1")  # not text: untouched


def _record(msg, *args, name="test_logredact"):
    return logging.LogRecord(name, logging.INFO, __file__, 1, msg, args or None, None)


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records, self.lines = [], []

    def emit(self, record):
        self.records.append(record)
        self.lines.append(self.format(record))


class OutputOnlyTests(unittest.TestCase):
    """Redaction is on the protected handler's output; records and other handlers are untouched."""

    def setUp(self):
        self.logger = logging.getLogger("test_logredact.routing")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        fmt = "%(levelname)s %(name)s: %(message)s"
        self.protected = logredact.protect(_Collect())
        self.protected.formatter.inner = logging.Formatter(fmt)
        self.plain = _Collect()
        self.plain.setFormatter(logging.Formatter(fmt))
        self.logger.addHandler(self.protected)
        self.logger.addHandler(self.plain)

    def tearDown(self):
        self.logger.removeHandler(self.protected)
        self.logger.removeHandler(self.plain)

    def test_one_record_two_handlers(self):
        url = f"/voice/api/listen?display=1&screen={FAKE}"
        self.logger.warning('%s - "WebSocket %s" %d', "10.0.0.1:5", url, 403)
        self.assertEqual(len(self.protected.records), 1)
        self.assertEqual(len(self.plain.records), 1)
        record = self.plain.records[0]
        self.assertIs(self.protected.records[0], record)  # one record, delivered to both
        self.assertEqual(record.levelno, logging.WARNING)
        self.assertEqual(record.msg, '%s - "WebSocket %s" %d')  # not rewritten
        self.assertEqual(record.args, ("10.0.0.1:5", url, 403))
        plain = self.plain.lines[0]
        self.assertEqual(plain, f'WARNING test_logredact.routing: 10.0.0.1:5 - "WebSocket {url}" 403')
        self.assertEqual(self.protected.lines[0], redact(plain))
        self.assertEqual(self.protected.lines[0],
                         f'WARNING test_logredact.routing: 10.0.0.1:5 - "WebSocket /voice/api/listen?display=1&screen={MARK}" 403')

    def test_record_stays_as_logged_for_later_handlers(self):
        self.logger.info("/x?token=%s&a=1", FAKE)
        self.assertNotIn(FAKE, self.protected.lines[0])
        self.assertIn(FAKE, self.plain.lines[0])  # the plain handler runs after the protected one
        self.assertEqual(self.plain.records[0].getMessage(), f"/x?token={FAKE}&a=1")

    def test_exception_text(self):
        try:
            raise ValueError(f"fetch /x?sig={FAKE} failed")
        except ValueError:
            self.logger.exception("failed")
        self.assertNotIn(FAKE, self.protected.lines[0])
        self.assertIn(f"sig={MARK}", self.protected.lines[0])
        self.assertIn(FAKE, self.plain.lines[0])

    def test_protect_idempotent(self):
        before = self.protected.formatter
        logredact.protect(self.protected)
        self.assertIs(self.protected.formatter, before)
        self.assertNotIsInstance(before.inner, logredact.RedactFormatter)

    def test_protect_without_formatter(self):
        handler = logredact.protect(_Collect())
        handler.handle(_record("/x?key=%s", FAKE))
        self.assertEqual(handler.lines, [f"/x?key={MARK}"])


class DictConfigTests(unittest.TestCase):
    def test_dictconfig_default_formatter(self):
        # The shape bdh_sdk.runtime.settings.LOGGING uses (that one is exercised for real in
        # test_runtime_logredact); the default inner Formatter writes %(message)s, as before.
        stream = io.StringIO()
        logging.config.dictConfig({
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"bdh_redact": {"()": "bdh_sdk.logredact.formatter"}},
            "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "bdh_redact", "stream": stream}},
            "loggers": {"test_logredact.django": {"handlers": ["console"], "level": "INFO", "propagate": False}},
        })
        logger = logging.getLogger("test_logredact.django")
        try:
            logger.info("request /x?sig=%s&v=1", FAKE)
        finally:
            logger.handlers.clear()
        self.assertEqual(stream.getvalue(), f"request /x?sig={MARK}&v=1\n")

    def test_uvicorn_log_config(self):
        try:
            from uvicorn.config import LOGGING_CONFIG
        except ImportError:
            self.skipTest("uvicorn not installed")
        config = logredact.uvicorn_log_config()
        for name, spec in config["formatters"].items():
            self.assertEqual(spec["()"], "bdh_sdk.logredact.formatter", name)
            self.assertEqual(spec["inner"], LOGGING_CONFIG["formatters"][name]["()"], name)
        self.assertNotIn("bdh_sdk", json.dumps(LOGGING_CONFIG))  # a copy; uvicorn's own untouched
        self.assertEqual(config["handlers"], LOGGING_CONFIG["handlers"])  # routing unchanged
        self.assertEqual(config["loggers"], LOGGING_CONFIG["loggers"])

    def test_uvicorn_access_formatter(self):
        try:
            import uvicorn.logging  # noqa: F401
        except ImportError:
            self.skipTest("uvicorn not installed")
        fmt = logredact.formatter("uvicorn.logging.AccessFormatter",
                                  fmt='%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
                                  use_colors=False)
        self.assertIsInstance(fmt, logredact.RedactFormatter)
        args = ("10.0.0.1:5", "GET", f"/x?token={FAKE}&a=1", "1.1", 200)
        record = _record('%s - "%s %s HTTP/%s" %d', *args, name="uvicorn.access")
        line = fmt.format(record)
        self.assertEqual(line, f'INFO:     10.0.0.1:5 - "GET /x?token={MARK}&a=1 HTTP/1.1" 200 OK')
        self.assertEqual(record.args, args)  # the record is not rewritten


if __name__ == "__main__":
    unittest.main()
