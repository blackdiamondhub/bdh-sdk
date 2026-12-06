"""bdh_sdk.runtime serving a headless app (no Django), in a subprocess for a clean sys.modules."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.error
import urllib.request
from importlib.util import find_spec
from pathlib import Path

from bdh_sdk import identity

ROOT = Path(__file__).resolve().parents[1]

CONNECTOR = '''
from bdh_sdk import appliances as ap

STARTED = []


def start():
    STARTED.append(1)


def status():
    return "decoding"


def mapping():
    return ap.MappingSpec("esphome", "econet", {"upper": ap.Role("sensor", "upper_tank_temperature")},
                          freshness={"upper": 300})


def decode(appliance, snapshot):
    upper = snapshot.states["upper"]
    if upper.state == "crash":
        raise RuntimeError("secret detail")
    if upper.state == "bad":
        return ap.Decoded({"upper_tank_temp": "hot"})
    return ap.Decoded({"upper_tank_temp": float(upper.state)},
                      signals=[ap.Signal("S131", ap.MAINTENANCE, ap.MAINTENANCE, True, "Filter due.")],
                      observed_at=upper.observed_at)


def translate(appliance, control, value, snapshot):
    if control == "setpoint":
        if value == 99:
            raise ap.CommandError("invalid_value", "Not on the board's grid.")
        return [ap.ClimateCmd("heater", target_c=value)]
    if control == "crash":
        raise RuntimeError("secret detail")
    if control == "wrong_reason":
        raise ap.CommandError("not_granted", "not a translate reason")
    if control == "junk":
        return ["climate"]
    return [ap.SelectCmd("vacation", "Permanent" if value else "Off")]
'''
PLUGIN = '''
from bdh_sdk.plugins import PluginSpec

spec = PluginSpec(id="rheem", app="rheemapp", kind="connector", headless=True,
                  startup="rheemapp.start", status="rheemapp.status",
                  appliance_types=("water_heater/1",), connector="rheemapp",
                  permissions=("appliances.report",), lifecycle="always")
'''
SCRIPT = '''
import asyncio, json, os, sys
from bdh_sdk import identity, runtime
from bdh_sdk.runtime import headless

spec = runtime.app_spec()
headless.setup(spec)
import rheemapp

TOKEN = os.environ["BDH_APP_TOKEN"]
app = headless.application(spec)
out = {"started": rheemapp.STARTED}


def call(method, path, body=b"", headers=None):
    async def run():
        sent = []
        chunks = [body[:3], body[3:]] if body else [b""]

        async def receive():
            chunk = chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

        async def send(message):
            sent.append(message)

        p, _, q = path.partition("?")
        scope = {"type": "http", "method": method, "path": p, "raw_path": p.encode(),
                 "query_string": q.encode(),
                 "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
        await app(scope, receive, send)
        status = sent[0]["status"]
        data = sent[1]["body"]
        ctype = dict(sent[0]["headers"])[b"content-type"]
        return [status, json.loads(data) if ctype == b"application/json" and data else data.decode()]
    return asyncio.run(run())


def signed(method, path, body=None, token=TOKEN, ident=None):
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    sign = raw if path.startswith("/_bdh/") else None
    return call(method, path, raw, identity.signed_headers(token, method, path, ident, body=sign))


REF = {"key": "hpwh", "type": "water_heater/1", "name": "Water heater"}


def snap(state):
    return {"source": "esphome", "changed": ["upper"],
            "states": {"upper": {"state": state, "attributes": {}, "observed_at": 1764633600.0}}}


out["health"] = call("GET", "/_bdh/health")
out["health_head"] = call("HEAD", "/_bdh/health")[0]
out["unsigned"] = call("GET", "/_bdh/manifest")
out["wrong_token"] = signed("GET", "/_bdh/manifest", token="wrong")[0]
m = signed("GET", "/_bdh/manifest")
out["manifest"] = [m[0], m[1]["id"], m[1]["kind"], m[1]["appliance_types"], m[1]["hooks"], m[1]["tiles"]]
out["mapping"] = signed("GET", "/_bdh/appliances/mapping")
out["ok"] = signed("POST", "/_bdh/appliances/decode", {"appliance": REF, "snapshot": snap("48.5")})
out["bad_ref"] = signed("POST", "/_bdh/appliances/decode",
                        {"appliance": {**REF, "type": "fridge/1"}, "snapshot": snap("1")})[0]
out["bad_json"] = signed("POST", "/_bdh/appliances/decode", b"[1")[0]
out["crash"] = signed("POST", "/_bdh/appliances/decode", {"appliance": REF, "snapshot": snap("crash")})
out["bad_values"] = signed("POST", "/_bdh/appliances/decode", {"appliance": REF, "snapshot": snap("bad")})
for name, control, value in (("tr_ok", "setpoint", 55), ("tr_vac", "vacation", True),
                             ("tr_refused", "setpoint", 99), ("tr_crash", "crash", 1),
                             ("tr_wrong_reason", "wrong_reason", 1), ("tr_junk", "junk", 1)):
    out[name] = signed("POST", "/_bdh/appliances/translate",
                       {"appliance": REF, "control": control, "value": value, "snapshot": snap("1")})
out["tr_no_value"] = signed("POST", "/_bdh/appliances/translate",
                            {"appliance": REF, "control": "setpoint", "snapshot": snap("1")})[0]
out["tr_unsigned"] = call("POST", "/_bdh/appliances/translate", b"{}")[0]
raw = json.dumps({"appliance": REF, "snapshot": snap("1")}).encode()
h = identity.signed_headers(TOKEN, "POST", "/_bdh/appliances/decode")
out["unsigned_body"] = call("POST", "/_bdh/appliances/decode", raw, h)[0]
h = identity.signed_headers(TOKEN, "POST", "/_bdh/appliances/decode", body=raw)
out["tampered"] = call("POST", "/_bdh/appliances/decode", raw + b" ", h)[0]
h = identity.signed_headers(TOKEN, "GET", "/_bdh/appliances/mapping", body=b"")
out["first"] = call("GET", "/_bdh/appliances/mapping", b"", h)[0]
out["replay"] = call("GET", "/_bdh/appliances/mapping", b"", h)[0]
h = identity.signed_headers(TOKEN, "GET", "/_bdh/manifest", body=b"")
out["wrong_path_sig"] = call("GET", "/_bdh/appliances/mapping", b"", h)[0]
h = identity.signed_headers(TOKEN, "GET", "/_bdh/manifest?x=1", body=b"")
out["query_dropped"] = call("GET", "/_bdh/manifest", b"", h)[0]
out["query_signed"] = signed("GET", "/_bdh/manifest?x=1")[0]
out["hook"] = signed("POST", "/_bdh/hook", {"hook": "status"})
out["hook_missing"] = signed("POST", "/_bdh/hook", {"hook": "card"})[0]
out["hook_bad"] = signed("POST", "/_bdh/hook", {"nope": 1})[0]
from bdh_sdk import events
got = []
events.subscribe("rheem/+", lambda e: got.append(e.topic))
out["event"] = signed("POST", "/_bdh/events", {"topic": "rheem/ping", "data": {}})
events.flush()
out["got"] = got
out["push_off"] = signed("GET", "/_bdh/push/authorize")[0]
from bdh_sdk import is_admin, push
push.authorize(lambda request: ["rheem/#"] if is_admin(request) else [])
out["push_admin"] = signed("GET", "/_bdh/push/authorize", ident={"u": "sam", "staff": True, "mode": "admin"})
out["push_anon"] = signed("GET", "/_bdh/push/authorize")
out["wrong_method"] = signed("POST", "/_bdh/manifest", {})[0]
out["unknown"] = signed("GET", "/_bdh/nope")[0]
out["page"] = signed("GET", "/rheem/")[0]
out["page_unsigned"] = call("GET", "/rheem/")[0]
out["too_large"] = call("POST", "/_bdh/hook", b"x" * (headless.MAX_BODY + 1))[0]
out["django"] = sorted(m for m in sys.modules if m == "django" or m.startswith("django."))
print("RESULT" + json.dumps(out))
'''


def _install(tmp):
    pkg = Path(tmp, "rheemapp")
    pkg.mkdir()
    (pkg / "__init__.py").write_text(CONNECTOR, encoding="utf-8")
    (pkg / "plugin.py").write_text(PLUGIN, encoding="utf-8")
    dist = Path(tmp, "rheemapp-0.1.dist-info")
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: rheemapp\nVersion: 0.1\n")
    (dist / "entry_points.txt").write_text("[blackdiamondhub.plugins]\nrheem = rheemapp.plugin:spec\n")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
    env.update(BDH_APP_ID="rheem", BDH_APP_TOKEN="tok", BDH_DATA_DIR=tmp,
               PYTHONPATH=os.pathsep.join([tmp, str(ROOT)]))
    return env


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipIf(find_spec("uvicorn") is None, "runtime extra not installed")
class HeadlessRuntimeTests(unittest.TestCase):
    def test_serves_connector_without_django(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _install(tmp)
            proc = subprocess.run([sys.executable, "-c", textwrap.dedent(SCRIPT)], env=env,
                                  capture_output=True, text=True, timeout=60)
        line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULT")), None)
        self.assertIsNotNone(line, proc.stderr)
        out = json.loads(line[len("RESULT"):])
        self.assertEqual(out["django"], [])
        self.assertEqual(out["started"], [1])
        self.assertEqual(out["health"], [200, {"ok": True, "app": "rheem"}])
        self.assertEqual(out["health_head"], 200)
        self.assertEqual(out["unsigned"], [403, "not signed by the hub"])
        self.assertEqual(out["wrong_token"], 403)
        self.assertEqual(out["manifest"], [200, "rheem", "connector", ["water_heater/1"], ["status"], []])
        self.assertEqual(out["mapping"][0], 200)
        self.assertEqual(out["mapping"][1]["roles"]["upper"]["match"], "upper_tank_temperature")
        self.assertEqual(out["ok"][0], 200)
        self.assertEqual(out["ok"][1]["values"], {"upper_tank_temp": 48.5})
        self.assertEqual(len(out["ok"][1]["signals"]), 1)
        self.assertEqual(out["bad_ref"], 400)
        self.assertEqual(out["bad_json"], 400)
        self.assertEqual(out["crash"], [500, {"error": "decode failed"}])
        self.assertEqual(out["bad_values"], [500, {"error": "decode failed"}])
        # translate: typed commands, a connector's refusal, and nothing of a crash leaks.
        self.assertEqual(out["tr_ok"], [200, {"commands": [{"kind": "climate", "role": "heater",
                                                            "target_c": 55.0}]}])
        self.assertEqual(out["tr_vac"], [200, {"commands": [{"kind": "select", "role": "vacation",
                                                             "option": "Permanent"}]}])
        self.assertEqual(out["tr_refused"], [200, {"refused": "invalid_value",
                                                   "message": "Not on the board's grid."}])
        self.assertEqual(out["tr_crash"], [500, {"error": "translate failed"}])
        self.assertEqual(out["tr_wrong_reason"], [500, {"error": "translate failed"}])
        self.assertEqual(out["tr_junk"], [500, {"error": "translate failed"}])
        self.assertEqual(out["tr_no_value"], 400)
        self.assertEqual(out["tr_unsigned"], 403)
        # /_bdh/ requests must sign the body; a replayed or re-aimed signature fails.
        self.assertEqual(out["unsigned_body"], 403)
        self.assertEqual(out["tampered"], 403)
        self.assertEqual(out["first"], 200)
        self.assertEqual(out["replay"], 403)
        self.assertEqual(out["wrong_path_sig"], 403)
        self.assertEqual(out["query_dropped"], 403)
        self.assertEqual(out["query_signed"], 200)
        self.assertEqual(out["hook"], [200, {"result": {"text": "decoding", "level": "info"}}])
        self.assertEqual(out["hook_missing"], 404)
        self.assertEqual(out["hook_bad"], 400)
        self.assertEqual(out["event"], [200, {"ok": True}])
        self.assertEqual(out["got"], ["rheem/ping"])
        self.assertEqual(out["push_off"], 404)
        self.assertEqual(out["push_admin"], [200, {"patterns": ["rheem/#"]}])
        self.assertEqual(out["push_anon"], [200, {"patterns": []}])
        self.assertEqual(out["wrong_method"], 405)
        self.assertEqual(out["unknown"], 404)
        self.assertEqual(out["page"], 404)
        self.assertEqual(out["page_unsigned"], 403)
        self.assertEqual(out["too_large"], 413)

    def test_main_serves_over_http(self):
        port = _free_port()
        with tempfile.TemporaryDirectory() as tmp:
            env = _install(tmp)
            env.update(BDH_PORT=str(port), BDH_HOST="127.0.0.1")
            script = ("import sys, threading, os\n"
                      "from bdh_sdk import runtime\n"
                      "def check():\n"
                      "    import time; time.sleep(3)\n"
                      "    print('DJANGO', any(m.startswith('django') for m in sys.modules), flush=True)\n"
                      "threading.Thread(target=check, daemon=True).start()\n"
                      "runtime.main()\n")
            proc = subprocess.Popen([sys.executable, "-c", script], env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                health = None
                for _ in range(100):
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/_bdh/health", timeout=2) as r:
                            health = json.loads(r.read())
                        break
                    except OSError:
                        time.sleep(0.1)
                self.assertEqual(health, {"ok": True, "app": "rheem"})
                path = "/_bdh/appliances/mapping"
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                             headers=identity.signed_headers("tok", "GET", path, body=b""))
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(json.loads(r.read())["freshness"], {"upper": 300})
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
                self.assertEqual(cm.exception.code, 403)
                time.sleep(3.5)
            finally:
                proc.terminate()
                stdout, stderr = proc.communicate(timeout=10)
        self.assertIn("DJANGO False", stdout, stderr)
