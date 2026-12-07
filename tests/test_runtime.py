"""bdh_sdk.runtime serving a tiny app, in a subprocess (Django can only be set up once)."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from importlib.util import find_spec
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEMO_INIT = '''
def status():
    return "all good"


def tools():
    from bdh_sdk.tools import Tool
    return [Tool("look", "Look", "Look around.", readonly=True)]


def run_tool(tool_id, args, prefs=None):
    from bdh_sdk.tools import ToolError
    if args.get("fail"):
        raise ToolError("the tub is offline")
    if args.get("crash"):
        raise RuntimeError("secret detail")
    if prefs is not None:
        return {"tool": tool_id, "args": args, "prefs": prefs}
    return {"tool": tool_id, "args": args}


OCC = []


def occupancy(state, request_id, arrival=None):
    from bdh_sdk.occupancy import OccupancyError
    if request_id == "no":
        raise OccupancyError("not set up")
    OCC.append([state, request_id, arrival.isoformat() if arrival else None])


def occupancy_status():
    from bdh_sdk.occupancy import OccupancyStatus
    state, request_id, _arrival = OCC[-1] if OCC else ("home", None, None)
    return OccupancyStatus(state, "working", request_id, "2 of 3 TVs cleared")
'''
DEMO_URLS = '''
from django.http import JsonResponse
from django.urls import path


def whoami(request):
    return JsonResponse({"user": request.user.username, "staff": request.user.is_staff,
                         "mode": request.bdh_mode, "cookie": request.COOKIES.get("x", "")})


urlpatterns = [path("", whoami, name="demo_home")]
'''
SCRIPT = '''
import json, os
from bdh_sdk import identity, plugins, runtime

spec = plugins.PluginSpec(
    id="demo", app="demoapp", urls="demoapp.urls", status="demoapp.status",
    tools="demoapp.tools", run_tool="demoapp.run_tool",
    occupancy="demoapp.occupancy", occupancy_status="demoapp.occupancy_status",
    occupancy_label="TV photos", lifecycle="always",
    tiles=(plugins.Tile(title="Demo", url_name="demo_home", icon="demo/icon.svg", section="more",
                              icon_on="demo/icon-on.svg"),),
    settings=(plugins.Setting(key="color", label="Colour", type="choice", choices=("red", "blue")),),
    permissions=("alerts",),
)
runtime.app_spec = lambda: spec
runtime.setup()

from django.test import Client

TOKEN = os.environ["BDH_APP_TOKEN"]
c = Client()
out = {}


def get(path, ident=None, **headers):
    h = identity.signed_headers(TOKEN, "GET", path, ident)
    h.update(headers)
    return c.get(path, headers=h)


def post(path, body, sign_body=True):
    raw = json.dumps(body).encode()
    h = identity.signed_headers(TOKEN, "POST", path, body=raw if sign_body else None)
    return c.post(path, raw, content_type="application/json", headers=h)


out["health"] = c.get("/_bdh/health").json()
out["unsigned"] = c.get("/demo/").status_code
out["visitor"] = get("/demo/", {"u": "sam", "staff": True, "mode": "admin"}, Cookie="x=1").json()
anon = get("/demo/")
out["anon"] = anon.json()
out["referrer_policy"] = anon.headers.get("Referrer-Policy")
out["manifest"] = c.get("/_bdh/manifest", headers=identity.signed_headers(TOKEN, "GET", "/_bdh/manifest", body=b"")).json()
out["manifest_unsigned"] = c.get("/_bdh/manifest").status_code
out["hook"] = post("/_bdh/hook", {"hook": "status"}).json()
out["hook_unsigned_body"] = post("/_bdh/hook", {"hook": "status"}, sign_body=False).status_code
out["hook_missing"] = post("/_bdh/hook", {"hook": "card"}).status_code
out["hook_bad"] = post("/_bdh/hook", {"nope": 1}).status_code
out["tools"] = post("/_bdh/hook", {"hook": "tools"}).json()
out["run_tool"] = post("/_bdh/hook", {"hook": "run_tool", "tool_id": "look", "args": {"x": 1}}).json()
out["run_tool_prefs"] = post("/_bdh/hook", {"hook": "run_tool", "tool_id": "look", "args": {},
                                            "prefs": [{"text": "no olives", "kind": "likes"}]}).json()
r = post("/_bdh/hook", {"hook": "run_tool", "tool_id": "look", "args": {"fail": 1}})
out["tool_error"] = [r.status_code, r.json()]
r = post("/_bdh/hook", {"hook": "run_tool", "tool_id": "look", "args": {"crash": 1}})
out["tool_crash"] = [r.status_code, r.json()]
r = post("/_bdh/hook", {"hook": "occupancy", "state": "preparing", "request_id": "op-7",
                         "arrival": "2026-12-20T16:00:00-07:00"})
out["occ"] = [r.status_code, r.json()]
out["occ_status"] = post("/_bdh/hook", {"hook": "occupancy_status"}).json()
r = post("/_bdh/hook", {"hook": "occupancy", "state": "asleep", "request_id": "op-8"})
out["occ_bad"] = r.status_code
r = post("/_bdh/hook", {"hook": "occupancy", "state": "away", "request_id": "no"})
out["occ_refused"] = [r.status_code, r.json()]
from bdh_sdk import events
got = []
events.subscribe("demo/+", lambda e: got.append(e.topic))
out["event"] = post("/_bdh/events", {"topic": "demo/ping", "data": {}}).json()
events.flush()
out["got"] = got
r = c.get("/demo/", headers=identity.signed_headers(TOKEN, "GET", "/_bdh/hook"))
out["wrong_path_sig"] = r.status_code
from bdh_sdk import is_admin, push


def internal_get(path, ident=None):
    return c.get(path, headers=identity.signed_headers(TOKEN, "GET", path, ident, body=b""))


out["push_off"] = internal_get("/_bdh/push/authorize").status_code
push.authorize(lambda request: ["demo/#", "other/#", "demo/x/+"] if is_admin(request) else [])
admin = {"u": "sam", "staff": True, "mode": "admin"}
out["push_admin"] = internal_get("/_bdh/push/authorize", admin).json()
out["push_anon"] = internal_get("/_bdh/push/authorize").json()
out["push_unsigned"] = c.get("/_bdh/push/authorize").status_code
# Signed like a page request (no body hash): a visitor can't ask for themselves.
out["push_proxied"] = get("/_bdh/push/authorize", admin).status_code
out["decode_not_connector"] = post("/_bdh/appliances/decode", {"appliance": {}, "snapshot": {}}).status_code
out["mapping_not_connector"] = internal_get("/_bdh/appliances/mapping").status_code
print("RESULT" + json.dumps(out))
'''

CONNECTOR_INIT = '''
from bdh_sdk import appliances as ap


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
CONNECTOR_SCRIPT = '''
import json, os
from bdh_sdk import identity, plugins, runtime

spec = plugins.PluginSpec(id="rheem", app="rheemapp", kind="connector",
                          appliance_types=("water_heater/1",), connector="rheemapp",
                          permissions=("appliances.report",), lifecycle="always")
runtime.app_spec = lambda: spec
runtime.setup()

from django.test import Client

TOKEN = os.environ["BDH_APP_TOKEN"]
c = Client()
out = {}
REF = {"key": "hpwh", "type": "water_heater/1", "name": "Water heater"}


def snap(state):
    return {"source": "esphome", "changed": ["upper"],
            "states": {"upper": {"state": state, "attributes": {}, "observed_at": 1764633600.0}}}


def decode(body, sign_body=True, raw=None):
    raw = raw if raw is not None else json.dumps(body).encode()
    h = identity.signed_headers(TOKEN, "POST", "/_bdh/appliances/decode", body=raw if sign_body else None)
    r = c.post("/_bdh/appliances/decode", raw, content_type="application/json", headers=h)
    return [r.status_code, r.json() if r.status_code != 403 else None]


out["ok"] = decode({"appliance": REF, "snapshot": snap("48.5")})
out["bad_ref"] = decode({"appliance": {**REF, "type": "fridge/1"}, "snapshot": snap("1")})
out["bad_snapshot"] = decode({"appliance": REF, "snapshot": {"source": "mqtt", "states": {}}})
out["bad_json"] = decode(None, raw=b"[1")
out["crash"] = decode({"appliance": REF, "snapshot": snap("crash")})
out["bad_values"] = decode({"appliance": REF, "snapshot": snap("bad")})
out["unsigned_body"] = decode({"appliance": REF, "snapshot": snap("1")}, sign_body=False)[0]
out["unsigned"] = c.post("/_bdh/appliances/decode", b"{}", content_type="application/json").status_code


def translate(control, value):
    raw = json.dumps({"appliance": REF, "control": control, "value": value, "snapshot": snap("1")}).encode()
    h = identity.signed_headers(TOKEN, "POST", "/_bdh/appliances/translate", body=raw)
    r = c.post("/_bdh/appliances/translate", raw, content_type="application/json", headers=h)
    return [r.status_code, r.json()]


out["tr_ok"] = translate("setpoint", 55)
out["tr_refused"] = translate("setpoint", 99)
out["tr_crash"] = translate("crash", 1)
out["tr_unsigned"] = c.post("/_bdh/appliances/translate", b"{}", content_type="application/json").status_code
h = identity.signed_headers(TOKEN, "GET", "/_bdh/appliances/mapping", body=b"")
out["mapping"] = c.get("/_bdh/appliances/mapping", headers=h).json()
out["mapping_unsigned"] = c.get("/_bdh/appliances/mapping").status_code
h = identity.signed_headers("wrong", "GET", "/_bdh/appliances/mapping", body=b"")
out["mapping_wrong_token"] = c.get("/_bdh/appliances/mapping", headers=h).status_code
h = identity.signed_headers(TOKEN, "GET", "/_bdh/manifest", body=b"")
m = c.get("/_bdh/manifest", headers=h).json()
out["manifest"] = [m["kind"], m["appliance_types"]]
print("RESULT" + json.dumps(out))
'''


def _run(tmp, package, files, script):
    pkg = Path(tmp, package)
    pkg.mkdir()
    for name, text in files.items():
        (pkg / name).write_text(text, encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
    env.update(BDH_APP_ID=package, BDH_APP_TOKEN="tok", BDH_DATA_DIR=tmp,
               PYTHONPATH=os.pathsep.join([tmp, str(ROOT)]))
    return subprocess.run([sys.executable, "-c", textwrap.dedent(script)], env=env,
                          capture_output=True, text=True, timeout=60)


@unittest.skipIf(find_spec("django") is None or find_spec("whitenoise") is None,
                 "runtime extra not installed")
class RuntimeTests(unittest.TestCase):
    def test_serves_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp, "demoapp")
            pkg.mkdir()
            (pkg / "__init__.py").write_text(DEMO_INIT)
            (pkg / "urls.py").write_text(DEMO_URLS)
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
            env.update(BDH_APP_ID="demo", BDH_APP_TOKEN="tok", BDH_DATA_DIR=tmp,
                       PYTHONPATH=os.pathsep.join([tmp, str(ROOT)]))
            proc = subprocess.run([sys.executable, "-c", textwrap.dedent(SCRIPT)], env=env,
                                  capture_output=True, text=True, timeout=60)
        line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULT")), None)
        self.assertIsNotNone(line, proc.stderr)
        out = json.loads(line[len("RESULT"):])
        self.assertEqual(out["health"], {"ok": True, "app": "demo"})
        self.assertEqual(out["unsigned"], 403)
        self.assertEqual(out["visitor"], {"user": "sam", "staff": True, "mode": "admin", "cookie": "1"})
        self.assertEqual(out["anon"], {"user": "", "staff": False, "mode": "guest", "cookie": ""})
        # Map tile servers (OSM) block requests with no Referer, so cross-origin
        # requests must still carry the app's origin.
        self.assertEqual(out["referrer_policy"], "strict-origin-when-cross-origin")
        m = out["manifest"]
        self.assertEqual(m["id"], "demo")
        self.assertEqual(m["permissions"], ["alerts"])
        self.assertEqual(m["hooks"], ["status", "tools", "run_tool", "occupancy", "occupancy_status"])
        self.assertEqual(m["occupancy_label"], "TV photos")
        self.assertEqual(m["tiles"][0]["url"], "/demo/")
        self.assertEqual(m["tiles"][0]["icon_on"], "demo/icon-on.svg")
        self.assertEqual(m["settings"][0]["choices"], [["red", "red"], ["blue", "blue"]])
        self.assertEqual(out["manifest_unsigned"], 403)
        self.assertEqual(out["hook"], {"result": {"text": "all good", "level": "info"}})
        self.assertEqual(out["hook_unsigned_body"], 403)
        self.assertEqual(out["hook_missing"], 404)
        self.assertEqual(out["hook_bad"], 400)
        self.assertEqual([t["id"] for t in out["tools"]["result"]], ["look"])
        self.assertEqual(out["run_tool"], {"result": {"tool": "look", "args": {"x": 1}}})
        self.assertEqual(out["run_tool_prefs"], {"result": {"tool": "look", "args": {},
                                                            "prefs": [{"text": "no olives", "kind": "likes"}]}})
        self.assertEqual(out["tool_error"], [422, {"error": "tool_error", "message": "the tub is offline"}])
        self.assertEqual(out["tool_crash"], [500, {"error": "hook failed"}])
        self.assertEqual(out["occ"], [200, {"result": None}])
        self.assertEqual(out["occ_status"]["result"]["state"], "preparing")
        self.assertEqual(out["occ_status"]["result"]["request_id"], "op-7")
        self.assertEqual(out["occ_status"]["result"]["phase"], "working")
        self.assertEqual(out["occ_bad"], 400)
        self.assertEqual(out["occ_refused"], [422, {"error": "refused", "message": "not set up"}])
        self.assertEqual(out["event"], {"ok": True})
        self.assertEqual(out["got"], ["demo/ping"])
        self.assertEqual(out["wrong_path_sig"], 403)
        self.assertEqual(out["push_off"], 404)
        self.assertEqual(out["push_admin"], {"patterns": ["demo/#", "demo/x/+"]})
        self.assertEqual(out["push_anon"], {"patterns": []})
        self.assertEqual(out["push_unsigned"], 403)
        self.assertEqual(out["push_proxied"], 403)
        self.assertEqual(out["decode_not_connector"], 404)
        self.assertEqual(out["mapping_not_connector"], 404)

    def test_serves_connector(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run(tmp, "rheemapp", {"__init__.py": CONNECTOR_INIT}, CONNECTOR_SCRIPT)
        line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULT")), None)
        self.assertIsNotNone(line, proc.stderr)
        out = json.loads(line[len("RESULT"):])
        status, decoded = out["ok"]
        self.assertEqual(status, 200)
        self.assertEqual(decoded["values"], {"upper_tank_temp": 48.5})
        self.assertEqual(decoded["observed_at"], 1764633600.0)
        self.assertEqual([s["code"] for s in decoded["signals"]], ["S131"])
        self.assertEqual(out["bad_ref"][0], 400)
        self.assertEqual(out["bad_snapshot"][0], 400)
        self.assertEqual(out["bad_json"][0], 400)
        self.assertEqual(out["crash"], [500, {"error": "decode failed"}])
        self.assertIn("secret detail", proc.stderr)  # the traceback is logged
        self.assertEqual(out["bad_values"], [500, {"error": "decode failed"}])
        self.assertEqual(out["unsigned_body"], 403)
        self.assertEqual(out["unsigned"], 403)
        self.assertEqual(out["tr_ok"], [200, {"commands": [{"kind": "climate", "role": "heater",
                                                            "target_c": 55.0}]}])
        self.assertEqual(out["tr_refused"], [200, {"refused": "invalid_value",
                                                   "message": "Not on the board's grid."}])
        self.assertEqual(out["tr_crash"], [500, {"error": "translate failed"}])
        self.assertEqual(out["tr_unsigned"], 403)
        self.assertEqual(out["mapping"]["roles"]["upper"]["match"], "upper_tank_temperature")
        self.assertEqual(out["mapping"]["freshness"], {"upper": 300})
        self.assertEqual(out["mapping_unsigned"], 403)
        self.assertEqual(out["mapping_wrong_token"], 403)
        self.assertEqual(out["manifest"], ["connector", ["water_heater/1"]])


if __name__ == "__main__":
    unittest.main()


class RuntimeTemplateLayoutTests(unittest.TestCase):
    """Runtime pages render inside the hub's iframe, already below the hub
    navbar, so they must not reserve space for it (top:62px, 100vh-62px,
    phone 118px) or scope rules under the hub's ``.navbar``."""

    def test_no_hub_navbar_offsets(self):
        import re

        import bdh_sdk.runtime as rt
        root = Path(rt.__file__).resolve().parent / "templates"
        self.assertTrue(root.is_dir())
        pattern = re.compile(r"top\s*:\s*(6[0-9]|118)px|100vh\s*-\s*(6[0-9]|118)px|\.navbar(?![-\w])")
        hits = []
        for path in root.glob("**/*.html"):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{path.relative_to(root)}:{n}: {line.strip()}")
        self.assertEqual(hits, [])
