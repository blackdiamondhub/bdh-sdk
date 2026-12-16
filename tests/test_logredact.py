"""bdh_sdk.logredact: secret-looking query values never reach a log line (bdh-app-voice#47).

The vectors cover the class (any credential-looking parameter name, in any of the URL
spellings a log line can hold), not only the display's ``screen`` id.
"""
import io
import logging
import unittest

from bdh_sdk import logredact
from bdh_sdk.logredact import MARK, redact

FAKE = "Zm9vYmFyLmZha2UtdmFsdWU6ODAwMA"  # a fake value; never a real credential

# (input, expected) pairs. Shared with the hub MCP's copy of the rule and the display's
# LogRedact (their tests carry the same table).
VECTORS = [
    # the leak itself: the display's listen URL, as uvicorn logs it
    (f'"WebSocket /voice/api/listen?display=192.168.1.99&v=1.21&screen={FAKE}" [accepted]',
     f'"WebSocket /voice/api/listen?display=192.168.1.99&v=1.21&screen={MARK}" [accepted]'),
    (f"/x?screen={FAKE}", f"/x?screen={MARK}"),
    # exact names
    (f"/x?sig={FAKE}&code={FAKE}&pin=1234&otp=987654", f"/x?sig={MARK}&code={MARK}&pin={MARK}&otp={MARK}"),
    (f"/x?session={FAKE};ticket={FAKE}", f"/x?session={MARK};ticket={MARK}"),
    (f"/x?pwd={FAKE}&jwt={FAKE}", f"/x?pwd={MARK}&jwt={MARK}"),
    # names containing a secret word, any case
    (f"/x?token={FAKE}", f"/x?token={MARK}"),
    (f"/x?access_token={FAKE}&a=1", f"/x?access_token={MARK}&a=1"),
    (f"/x?api_key={FAKE}", f"/x?api_key={MARK}"),
    (f"/x?apiKey={FAKE}", f"/x?apiKey={MARK}"),
    (f"/x?X-Amz-Signature={FAKE}&X-Amz-Date=20261216", f"/x?X-Amz-Signature={MARK}&X-Amz-Date=20261216"),
    (f"/x?client_secret={FAKE}", f"/x?client_secret={MARK}"),
    (f"/x?Password={FAKE}", f"/x?Password={MARK}"),
    (f"/x?passwd={FAKE}", f"/x?passwd={MARK}"),
    (f"/x?credential={FAKE}", f"/x?credential={MARK}"),
    (f"/x?auth={FAKE}", f"/x?auth={MARK}"),
    (f"/x?hmac={FAKE}", f"/x?hmac={MARK}"),
    (f"/x?SCREEN={FAKE}", f"/x?SCREEN={MARK}"),
    # percent-encoded name
    (f"/x?%74oken={FAKE}", f"/x?%74oken={MARK}"),
    # nested in an encoded redirect target, value ends at %26
    (f"/login?next=%2Fcb%3Ftoken%3D{FAKE}%26x%3D1", f"/login?next=%2Fcb%3Ftoken%3D{MARK}%26x%3D1"),
    (f"/login?next=%2Fcb%3Fa%3D1%26sig%3D{FAKE}", f"/login?next=%2Fcb%3Fa%3D1%26sig%3D{MARK}"),
    (f"/login?next=%2fcb%3ftoken%3d{FAKE}", f"/login?next=%2fcb%3ftoken%3d{MARK}"),
    # value ends at #, whitespace, quotes, brackets
    (f"/x?token={FAKE}#frag", f"/x?token={MARK}#frag"),
    (f"GET /x?token={FAKE} HTTP/1.1", f"GET /x?token={MARK} HTTP/1.1"),
    (f"url='/x?token={FAKE}'", f"url='/x?token={MARK}'"),
    (f'<a href="/x?token={FAKE}">', f'<a href="/x?token={MARK}">'),
    # full URLs and several in one line
    (f"wss://h:9110/voice/api/listen?screen={FAKE} then https://h/x?key={FAKE}",
     f"wss://h:9110/voice/api/listen?screen={MARK} then https://h/x?key={MARK}"),
    # untouched: harmless names, empty values, no query
    ("/voice/api/listen?display=192.168.1.99&v=1.21", "/voice/api/listen?display=192.168.1.99&v=1.21"),
    ("/x?token=&a=1", "/x?token=&a=1"),
    ("/x?page=2&sort=name", "/x?page=2&sort=name"),
    ("token=abc without a separator", "token=abc without a separator"),
    ("plain text", "plain text"),
    ("", ""),
]


class RedactTextTests(unittest.TestCase):
    def test_vectors(self):
        for text, want in VECTORS:
            with self.subTest(text=text):
                self.assertEqual(redact(text), want)

    def test_idempotent(self):
        for text, _ in VECTORS:
            once = redact(text)
            self.assertEqual(redact(once), once)

    def test_names(self):
        for name in ("screen", "sig", "token", "id_token", "API_KEY", "x-amz-signature", "authorization",
                     "%73creen", "Client-Secret"):
            self.assertTrue(logredact.secret_name(name), name)
        for name in ("display", "v", "page", "screens_page", "signal", "sign", "pinned"):
            self.assertFalse(logredact.secret_name(name), name)

    def test_non_text(self):
        self.assertIsNone(redact(None))
        self.assertEqual(redact(b"?token=x"), b"?token=x")


def _record(msg, *args, exc_info=None, name="t"):
    return logging.LogRecord(name, logging.INFO, __file__, 1, msg, args or None, exc_info)


class RedactRecordTests(unittest.TestCase):
    def test_string_arg_keeps_tuple(self):
        # uvicorn's handshake line: '%s - "WebSocket %s" %s', client, path, status
        r = logredact.redact_record(_record('%s - "WebSocket %s" %s', "10.0.0.1:5", f"/l?screen={FAKE}", 403))
        self.assertIsInstance(r.args, tuple)
        self.assertEqual(len(r.args), 3)
        self.assertEqual(r.getMessage(), f'10.0.0.1:5 - "WebSocket /l?screen={MARK}" 403')

    def test_access_formatter_shape(self):
        # uvicorn's AccessFormatter unpacks a 5-tuple; it must still be one.
        args = ("1.2.3.4:5", "GET", f"/x?token={FAKE}", "1.1", 200)
        r = logredact.redact_record(_record('%s - "%s %s HTTP/%s" %d', *args))
        self.assertEqual(len(r.args), 5)
        self.assertEqual(r.args[2], f"/x?token={MARK}")
        self.assertEqual(r.args[4], 200)

    def test_name_in_format_string(self):
        # name in the format, value in an arg: flattened
        r = logredact.redact_record(_record("/x?token=%s&a=1", FAKE))
        self.assertEqual(r.getMessage(), f"/x?token={MARK}&a=1")
        self.assertEqual(r.args, ())

    def test_literal_message(self):
        r = logredact.redact_record(_record(f"opened /x?sig={FAKE}"))
        self.assertEqual(r.getMessage(), f"opened /x?sig={MARK}")

    def test_dict_args(self):
        r = logredact.redact_record(_record("%(u)s", {"u": f"/x?token={FAKE}"}))
        self.assertEqual(r.getMessage(), f"/x?token={MARK}")

    def test_object_arg(self):
        class URL:
            def __str__(self):
                return f"/x?screen={FAKE}"

        r = logredact.redact_record(_record("got %s", URL()))
        self.assertEqual(r.getMessage(), f"got /x?screen={MARK}")

    def test_non_string_msg(self):
        class Msg:
            def __str__(self):
                return f"/x?token={FAKE}"

        r = logredact.redact_record(_record(Msg()))
        self.assertNotIn(FAKE, r.getMessage())

    def test_exception_and_stack(self):
        try:
            raise ValueError(f"bad url /x?token={FAKE}")
        except ValueError:
            import sys

            r = _record("failed", exc_info=sys.exc_info())
        r.stack_info = f"Stack: /x?sig={FAKE}"
        logredact.redact_record(r)
        out = logging.Formatter().format(r)
        self.assertNotIn(FAKE, out)
        self.assertIn(f"token={MARK}", out)
        self.assertIn(f"sig={MARK}", out)

    def test_bad_call_untouched(self):
        # wrong arg count: logging reports it itself; redaction must not raise
        r = logredact.redact_record(_record("%s %s", "only one"))
        self.assertEqual(r.msg, "%s %s")


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.factory = logging.getLogRecordFactory()
        self.addCleanup(logging.setLogRecordFactory, self.factory)
        self.out = io.StringIO()
        self.logger = logging.getLogger("test_logredact.install")
        self.logger.propagate = False
        self.logger.setLevel(logging.DEBUG)
        self.handler = logging.StreamHandler(self.out)
        self.handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        self.logger.addHandler(self.handler)
        self.addCleanup(self.logger.removeHandler, self.handler)

    def test_install_covers_any_handler(self):
        logredact.install()
        self.assertTrue(logredact.installed())
        # a handler added after install, with no filter of its own
        late = io.StringIO()
        h = logging.StreamHandler(late)
        self.logger.addHandler(h)
        self.addCleanup(self.logger.removeHandler, h)
        self.logger.info("ws %s", f"/l?display=1&screen={FAKE}")
        self.logger.warning(f"literal /l?token={FAKE}")
        try:
            raise RuntimeError(f"/l?api_key={FAKE}")
        except RuntimeError:
            self.logger.exception("boom")
        for text in (self.out.getvalue(), late.getvalue()):
            self.assertNotIn(FAKE, text)
            self.assertIn(f"screen={MARK}", text)
            self.assertIn(f"api_key={MARK}", text)
            self.assertIn("display=1", text)

    def test_install_idempotent_and_chained(self):
        seen = []
        base = logging.getLogRecordFactory()

        def mine(*a, **kw):
            seen.append(1)
            return base(*a, **kw)

        logging.setLogRecordFactory(mine)
        logredact.install()
        installed = logging.getLogRecordFactory()
        logredact.install()
        self.assertIs(logging.getLogRecordFactory(), installed)
        self.logger.info("/x?token=%s", FAKE)
        self.assertEqual(seen, [1])  # the previous factory still runs, once
        self.assertNotIn(FAKE, self.out.getvalue())

    def test_filter_without_factory(self):
        # an app that replaced the factory still gets the handler filter
        logging.setLogRecordFactory(logging.LogRecord)
        self.handler.addFilter(logredact.RedactFilter())
        self.logger.info("ws %s", f"/l?screen={FAKE}")
        self.assertNotIn(FAKE, self.out.getvalue())
        self.assertIn(f"screen={MARK}", self.out.getvalue())

    def test_propagated_record(self):
        logredact.install()
        parent = logging.getLogger("test_logredact.parent")
        parent.propagate = False
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        parent.addHandler(h)
        self.addCleanup(parent.removeHandler, h)
        logging.getLogger("test_logredact.parent.child").error("/x?sig=%s", FAKE)
        self.assertNotIn(FAKE, buf.getvalue())


class UvicornConfigTests(unittest.TestCase):
    def test_every_handler_filtered(self):
        try:
            import uvicorn  # noqa: F401
        except ImportError:
            self.skipTest("uvicorn not installed")
        config = logredact.uvicorn_log_config()
        self.assertIn("bdh_redact", config["filters"])
        self.assertTrue(config["handlers"])
        for name, handler in config["handlers"].items():
            self.assertIn("bdh_redact", handler["filters"], name)
        from uvicorn.config import LOGGING_CONFIG

        self.assertNotIn("bdh_redact", str(LOGGING_CONFIG))  # a copy, uvicorn's own untouched


if __name__ == "__main__":
    unittest.main()
