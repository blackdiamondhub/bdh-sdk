# bdh-sdk

The Black Diamond Hub SDK: the small contract package that hub apps import to
describe themselves to [Black Diamond Hub](https://github.com/blackdiamondhub/BlackDiamondHub).

Hub apps are Django apps that live in their own repos (e.g. `bdh-app-wifi`)
and register a `blackdiamondhub.plugins` entry point that resolves to a
`PluginSpec`. `bdh-sdk` has no runtime dependencies and never imports or
configures Django on import, so app `plugin.py` modules can use it while the
hub's settings are still being built.

Start a runnable app with `python -m bdh_sdk.scaffold petkit ../bdh-app-petkit --title Petkit`.
The generated repo includes permission/voice tests, hub settings, responsive
UI and beta CI/release workflows. Add `--occupancy` only when the app should
react to home/away/preparing. See [docs/app-template.md](docs/app-template.md)
for the starter and feature decisions.

## Install

`bdh-sdk` is not published to PyPI. Install a tagged release from GitHub:

```
pip install "bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@v0.1.0"
```

or download the wheel attached to the GitHub release (its sha256 is in the
release notes). Apps depend on `bdh-sdk>=0.1,<1`.

## Plugin contract

```python
from bdh_sdk import PluginSpec, Tile, ADMIN_ONLY

spec = PluginSpec(
    id="wifi",
    app="wifi",
    urls="wifi.urls",              # mounted at "wifi/" (spec.prefix)
    tiles=(Tile(title="Wi-Fi", url_name="wifi:index",
                icon="wifi/hub/icon.svg", section="lodge"),),
    status="wifi.homepage.status",
    websocket_routes="wifi.routing.websocket_urlpatterns",
)
```

`bdh_sdk` exports `API_VERSION`, `ENTRY_POINT_GROUP`
(`"blackdiamondhub.plugins"`), the modes (roles) `GUEST`,
`ADMIN`, `ROLES`/`ALL_MODES`, `ADMIN_ONLY`, `SECTIONS`, the status levels `INFO`,
`ON`, `WARN`, `STATUS_LEVELS`, and the frozen dataclasses `PluginSpec`,
`Tile`, `Status`, `StatusRow`, `Action`, `Shortcut`, `Stay`, `Card`, `Reading` and
`Setting`. Hooks (`status`, `shortcuts`, `run_shortcut`, `run_action`,
`websocket_routes`, `stay`, `card`, `tools`, `run_tool`) are dotted
`module.attribute` paths that the hub resolves lazily.

A mode is the viewer's role: `"guest"` (nobody signed in) or `"admin"` (a
signed-in staff user). `modes` on a `Tile`, `Shortcut` or `Tool` lists the
roles that may see or use it (`bdh_sdk.plugins.allows(modes, mode)`); a later
hub may add roles (say a `family` role) without changing that shape, so treat
`modes` as a set of roles rather than branching on every value. Whether a
stay is in progress is not a mode: ask `stays.current()` (or `request.bdh_stay_key`)
when something should only happen while guests are staying.

Changelog: before 0.57 the admin role was called `"owner"`, and a guest
without a stay in progress was a separate `"dashboard"` mode. 0.57 renamed
them and kept the old names as deprecated aliases; 0.59 removed the aliases
(`OWNER`, `OWNER_ONLY`, `DASHBOARD`, `Stay.owner`, the `"owner"` stay key and
the inbound mapping of `"owner"`/`"dashboard"`). A `Tile`, `Shortcut` or
`Tool` with a mode that isn't a role now raises `ValueError`. Apps on 0.59
need a hub that sends role names (BlackDiamondHub with the 0.57 roles on
the wire).

A `status` hook can return live `rows` (`StatusRow`: title, detail,
image URL, `dimmed`, and `Action` buttons) instead of just a line of text,
e.g. the speaker groups that are playing. The tile shows as many as fit its
size; tile-wide `actions` are used when it is too small for rows. Taps call
`run_action(row_id, action_id)` (`row_id` is `""` for tile-wide actions).
Set `Status.refresh` (seconds) for things that change quickly: the
homepage checks that often while the status is showing.
A `Tile` can set `icon_on`: the homepage shows it instead of `icon`
while the app's status level is `ON` (an animated SVG works, e.g. a lit
fireplace).
With `Status.readings` (`Reading`s, no rows) the tile shows the first one
big and the rest as small stats; unit `"C"` follows the hub's °C/°F toggle.

A `stay` hook returns the `Stay` in progress (guest name, arrival, checkout)
or None. While an app reports a stay the homepage
welcomes the guest by name. Never put door codes in it: the homepage is a
kiosk. A stay with `admin=True` is an admin stay: the homepage acts as
signed in as admin until it ends (which stays those are is the app's call).
Give each stay a permanent `id` (e.g. a UUID, no
names in it) so it keeps its key when its guest or arrival is edited; other
apps would otherwise see the edited stay as new guests.

A `card` hook returns the lodge `Card` shown at the top of the homepage in
every mode (title, detail line, `Reading`s such as temperatures, and
alerts). Tapping it opens `url_name`; guests see neither alerts nor the
link.

## Provided data

Apps can offer data to other parts of the hub (today: the screensaver) with
`provides`, a map from capability to a zero-argument callable. An app with
no tiles or URLs that only provides data and settings is fine.

```python
from bdh_sdk import PluginSpec, STATS, Stat

spec = PluginSpec(
    id="weather",
    app="weather",
    provides={STATS: "weather.provide.stats"},
    stat_keys=(("temp", "Temperature"), ("sunrise", "Sunrise")),
)

# weather/provide.py
def stats():
    now = cached_conditions()            # return quickly, from your own cache
    yield Stat("temp", "Temperature", value=f"{now.temp:.0f}°C")
    yield Stat("sunrise", "Sunrise", time=now.sunrise)   # timezone-aware
```

| capability | returns | used for |
|---|---|---|
| `STATS` (`"stats"`) | iterable of `Stat` | screensaver info strip |
| `SAVER` (`"saver"`) | iterable of `SaverImage` | screen saver pictures for the app's `saver_sources` |
| `SEASON` (`"season"`) | `SeasonHint` or None | bringing winter forward (e.g. lifts open), or its opening day |

- `Stat` has exactly one of `value` (formatted, with units) or `time`
  (timezone-aware). Declare every key in `stat_keys`: the settings page
  lists them without calling the app, and undeclared keys are dropped.
  Other code refers to a stat as `"<plugin id>.<key>"`, e.g.
  `weather.sunrise`.
- Screen saver sources: declare each in `saver_sources`, e.g.
  `SaverSource("cams", "Mountain cams", "Live webcams from around Sun Peaks", LIVE)`.
  The title (at most 32 chars) and description (at most 80) are what the
  Display settings card shows, without calling the app. Never rename a
  key: the hub's saved settings refer to `"<plugin id>.<key>"`. At most 8
  per app.
  - `LIVE` sources (webcams) show one picture at a time, reloaded every
    `refresh_seconds` (required; a stable URL is fine). The admin can pick
    one or rotate through them, and the hub wakes an `on_demand` app.
  - `PHOTOS` sources crossfade through still pictures with optional
    captions. The hub does not wake the app for them, so use
    `lifecycle="always"`.
  - `SaverImage(source, id, image_url, label="", caption="", refresh_seconds=None)`:
    `image_url` is a path on the app's origin (absolute URLs are rejected),
    `label` names it (e.g. the camera). Images for undeclared sources are
    dropped and the hub keeps 200 per source.
  - `BACKGROUNDS` / `Background` are deprecated and no longer read by the hub.
- `SeasonHint("winter", reason)` means winter has started and can only
  bring it forward. `SeasonHint("winter", reason, opens_on=date)` is a
  schedule (e.g. the resort's published opening day): winter starts on
  that date and the screen counts down to it instead of its own setting.

The hub calls providers in worker threads with a short deadline and keeps
the last good result, so a slow upstream never stalls a screen.

## App settings

```python
from bdh_sdk.settings import app_setting, as_bool

ssid = app_setting("wifi", "ssid", legacy=["WIFI_SSID"])
show_qr = app_setting("wifi", "show_qr", True, cast=as_bool)
```

`app_setting(app_id, key, default=..., *, legacy=(), cast=None)` looks the
setting up in this order and returns the first hit:

0. The value saved on the hub's Settings page. The hub installs a store
   with `bdh_sdk.settings.set_store(lookup)`; `lookup(app_id, key)` returns
   the saved value or raises `KeyError`.
1. Environment variable `BDH_<APPID>_<KEY>`: upper-cased, every
   non-alphanumeric character replaced by `_` (`("ski-cams", "base.url")` ->
   `BDH_SKI_CAMS_BASE_URL`).
2. The first environment variable in `legacy` that is set (old
   un-namespaced names such as `WIFI_SSID`).
3. Django settings, only if Django is installed **and** configured:
   `settings.BDH_<APPID>_<KEY>`, then each `legacy` name.
4. `default`.

An environment variable counts as set when it is present, even if empty.
With no value and no default, `bdh_sdk.settings.MissingSetting` (a
`KeyError`) is raised. `cast` is applied only to string values; `as_bool`
accepts `1/true/yes/on` and `0/false/no/off` (case-insensitive).

### Settings page

Declare the settings admins may change from the hub, and the hub gives the
app a section on its staff-only Settings page:

```python
from bdh_sdk import PluginSpec, Setting
from bdh_sdk.plugins import BOOL, INT

spec = PluginSpec(
    id="wifi", app="wifi",
    settings=(
        Setting("show_qr", "Show QR code", type=BOOL, default=True),
        Setting("refresh", "Refresh every", type=INT, default=5,
                minimum=1, maximum=60, unit="min"),
    ),
)
```

Types are `BOOL`, `INT` (optional `minimum`/`maximum`), `STR`, `TEXT` (see
below), `CHOICE`
(`choices` of values or `(value, label)` pairs), `MULTI` (a list of values
picked from `choices`, drawn as checkboxes), `TIME` (`"HH:MM"`) and `SECRET`
(see [Secrets](#secrets)). For
options only known at run time, pass `choices_from="myapp.module.func"`
instead of `choices`: a zero-argument callable returning the same pairs,
called whenever the Settings page is drawn. A `MULTI` setting with
`choices_from` keeps picked values the callable no longer returns (e.g. a
speaker that is offline). In the environment a `MULTI` value is a JSON list
or comma-separated text; read it with `app_setting(..., cast=as_list)`
(`from bdh_sdk.plugins import as_list`).
`Setting.parse(raw)` validates input and raises `ValueError` with a message
for the form. Saved values win over the environment, so keep reading them
with `app_setting`. Passwords, API keys and tokens are `SECRET` settings,
read with `bdh_sdk.secrets.get`, never `app_setting`.

`TEXT` is one paragraph of plain text (a description, a note for the
assistant): the hub draws a field that grows to fit, with a character
counter, and refuses a value that is too long when it saves.

```python
from bdh_sdk.plugins import TEXT
from bdh_sdk.settings import app_setting, normalize_text

Setting("site_description", "About this place", TEXT, default="", max_length=300,
        placeholder="e.g. A ski-in, ski-out vacation home. Guests are often visitors who don't know the area.",
        site_facts_note=True,
        help="One or two sentences the assistant keeps in mind when it answers, such as what kind "
             "of place this is and who is usually here. It's sent over the internet to the "
             "assistant's voice provider, and guests may hear it, so write only what you'd tell a guest.")

about = normalize_text(app_setting("voice", "site_description", ""), 300) or ""
```

Wording, for app authors:

- The placeholder is an example, not an instruction. Start it with "e.g."
  so it can't be mistaken for a saved value. One line, at most 120
  characters.
- The help says in plain words what the app does with the text, and who
  may see or hear it (for example, that it's sent over the internet to an
  outside provider and may be read out to guests). Call an outside company
  a "provider", not a "service".
- Don't put the limit in the help; the counter shows it. Don't repeat the
  place's name or city either; `site_facts_note` shows those.

- `max_length` is required (a whole number from 1 to 2000); `placeholder`
  is optional (one line, at most 120 characters). A `TEXT` setting with
  missing or malformed bounds fails when the spec is built, so the app
  fails in CI, never falling back to an unbounded `STR`.
- `bdh_sdk.settings.normalize_text(value, max_length)` is the one rule, used
  by the hub before it saves and by the app when it reads: a non-`str`, or
  text with a lone surrogate (U+D800-U+DFFF, not valid Unicode; astral
  characters such as emoji are fine), is invalid; CR, LF, TAB, VT, FF,
  U+0085, U+2028 and U+2029 become spaces; other
  control characters (Cc) and the bidi controls U+202A-U+202E,
  U+2066-U+2069, U+200E, U+200F and U+061C are removed (other format
  characters such as ZWJ stay); runs of whitespace become one space and the
  ends are trimmed; then more than `max_length` code points is invalid
  (`None`). No NFC and no truncation. Read the value back through it, since
  stored values, the environment and defaults reach the app unchecked.
- The Settings page counter (`bdh/textsetting.js`, served by the hub as
  `sdk/bdh/textsetting.js`) follows the same rules; both are tested against
  `bdh_sdk/text_vectors.json`. The server stays the authority. Its header
  has the markup. Enter adds nothing (an IME may still confirm a word with
  it); an on-screen keyboard must send a cancelable `keydown` Enter first
  and change nothing when it is cancelled. Line breaks that arrive anyway
  (a paste) become spaces and show a note. The field grows to fit under
  either `box-sizing`, and a field hidden at load is sized when it is shown
  or focused.
- `site_facts_note=True` asks the hub to show under the field what it
  already tells apps about the place (its name and General -> City), so the
  admin doesn't repeat them. Any setting may set it; it needs no permission.
- A hub older than 0.65.0b3 drops a `TEXT` row from the page (it can't be
  shown or written), so the app reads its fallback. Require
  `bdh-sdk>=0.65.0b3` in the app so the catalog keeps it off older hubs.
- Saved values reach the app through the broker lookup, which caches for
  5 seconds (`bdh_sdk.rpc.SettingsLookup`), plus whatever the app caches.

For anything a flat list can't hold (say, a list of calendar feeds), the
app can draw its own pages and list them in `settings_pages`; the hub links
them from the app's section:

```python
from bdh_sdk import SettingsPage

settings_pages=(SettingsPage("Feeds", "calendar:feeds", subtitle="iCal links"),)
```

`url_name` is reversed by the hub. The view must check `is_admin(request)`
itself. Its template can `{% extends "hub_settings/_layout.html" %}` and fill
`{% block section %}` to sit inside the hub's Settings navigation.

Settings pages have two widths (UI rule 45). The default, 900 px, is for forms,
toggles and short lists. A table-heavy page opts in to the wide layout, which
fills the shell on the 1920x1080 wall display (up to 1864 px), left-aligned,
with its heading paragraph and notes still at most 900 px:

```django
{% block hst_main_class %} hst-wide{% endblock %}
```

Wrap other running text on a wide page in `class="hst-prose"` to keep it at
900 px. Pages never set their own `max-width` on `.hst-main`;
`python -m bdh_sdk.lint` fails on one.

A `.hst-btn` label stays on one line. When the label is built from data (an
appliance or connector name), add `wrap` so it wraps inside its column
instead of running off a phone screen:

```django
<a class="hst-btn ghost wrap" href="{{ connect_url }}">Connect {{ appliance.name }} ›</a>
```

## App state and media

Apps that need to remember something between runs (not a setting a person
edits) use a per-app key/value store. Values must be JSON-serializable:

```python
from bdh_sdk.storage import app_state

state = app_state("display")
opened = state.get("lifts_opened")          # None when unset
state.set("lifts_opened", "2026-11-21")
state.delete("lifts_opened"); state.keys(); "lifts_opened" in state
```

The hub installs a database backend with
`bdh_sdk.storage.set_state_backend(backend)` (`get` raising `KeyError`,
`set`, `delete`, `keys`). Without one, state lives in memory, which is what
unit tests get.

Files an app stores go in its own folder via a Django storage rooted at
`MEDIA_ROOT/apps/<app_id>/` (served at `MEDIA_URL + "apps/<app_id>/"`):

```python
from bdh_sdk.storage import app_media

storage = app_media("display")
name = storage.save("photos/lake.jpg", uploaded_file)
url = storage.url(name)
```

App ids must be lower-case letters, digits and `_`.

## Secrets

Passwords, API keys and tokens live in the hub's secret store, encrypted
(AES-256-GCM, key kept outside the database) and owned by one app. Declare
the ones an admin enters as `SECRET` settings; the hub's Settings page then
shows only "set" / "not set" with Replace and Clear, never the value, and
leaves them out of exports, logs and the audit log (which records only app,
name and operation).

```python
from bdh_sdk import Setting, secrets
from bdh_sdk.plugins import SECRET

settings=(Setting("protect_api_key_1", "Protect API key", type=SECRET),)

api_key = secrets.get("protect_api_key_1")      # None when unset
secrets.set("refresh_token", new_token)          # e.g. a rotated OAuth token
secrets.delete("refresh_token")
```

- In a container (`bdh_sdk.rpc.install`) calls go to the broker as
  `secrets.get` / `secrets.set` / `secrets.delete`. The broker takes the app
  from the token: an app can only reach its own secrets (like its state, no
  extra permission is needed), and `app=` is not sent.
- In-process, the hub installs a database backend with
  `secrets.set_backend(backend)` (`get` raising `KeyError`, `set`, `delete`)
  and the app passes its id: `secrets.get("api_key", app="cameras")`.
  Without a backend, secrets live in memory (what unit tests get).
- `get(name, default=None, *, app=None, legacy=())` falls back to
  `BDH_<APP>_<NAME>`, then any `legacy` env names, so a secret can leave
  `.env` without the app changing again.
- Values are text up to 8192 characters, held in memory only (container
  reads are cached for 30 s); the SDK never writes or logs them.
- An app can still leak a secret it has been given; the store only keeps
  apps from reading each other's.

`FakeBroker(app_id="cameras")` answers `secrets.*` from `.secrets`
(`{(app, name): value}`), keyed by its own app the way the hub keys them by
token.

## Units

The hub has one units setting, metric or imperial, for every app: the °C/°F
switch in its title bar (a site sets the starting value with
`[apps.hub] units` in its `site.toml`). Apps read it and show their numbers
in it; they can't change it. An app may offer its own view-only switch by
passing the choice to `units()`.

```python
from bdh_sdk.units import system, units

system()              # "metric" or "imperial"
u = units()           # or units(request.GET.get("units")) for a view-only switch
u.temp_text(15.6)     # "16°C" / "60°F"
u.speed_text(10)      # "10 km/h" / "6 mph"
u.length_text(1000)   # "1,000 m" / "3,281 ft"
u.t(15.6), u.temp_unit  # 16, "°C"
```
## Location

The hub has one location, set by an admin under Settings > General: a city
picked from a search, and its time zone (taken from the city unless the admin
picks another). Apps read it; they can't change it.

```python
from bdh_sdk.location import location, tzinfo

where = location()        # None until the hub's location is set
where.label               # "Sun Peaks, British Columbia, Canada"
where.name                # "Sun Peaks"
where.latitude, where.longitude  # 50.88, -119.91 (None if unknown)
where.timezone            # "America/Vancouver"
tzinfo()                  # ZoneInfo("America/Vancouver"); UTC when unset
```
## Branding

`bdh_sdk.branding.brand()` returns the site's `name`, `subtitle` and
`monogram` / `monogram_light` SVG paths; `monogram_svg(light=False)` returns
the SVG text (100x100 viewBox; `light` is the version for dark backgrounds).
The hub sets them per site through `settings.HUB_BRAND`. Anything a site
leaves out falls back to "Black Diamond Hub" and the BDH monogram shipped
with the SDK.

## QR codes

`bdh_sdk.qr.qr_svg(text)` returns an SVG QR code in the hub style: round
dots, square finder patterns and the site's monogram in the centre (error
correction H keeps it scannable). Text over 200 characters drops to error
correction L with a smaller monogram so the code isn't too dense to scan.
The logo hole is sized from the actual codeword layout so it never uses more
than 40% of any error-correction block (small codes get a smaller logo, or
none). Pass `logo=<svg text>` to use a different centre image. Install the
`bdh-sdk[qr]` extra; the hub already ships `qrcode`.

```python
from bdh_sdk.qr import qr_svg

svg = qr_svg("http://192.168.10.216/settings/display/upload/abc/")
```

## Alerts

`bdh_sdk.alerts.push(Alert(...))` pops a modal up on every hub screen, in
every mode and on every page, waking the screensaver. It shows `title`, an optional
`body` and an `<iframe>` of `embed_url`, which must be a path on the hub. The modal closes
after `ttl` seconds (1-600, default 60), or when someone taps X or the
backdrop. Pushing again with the same `key` while it's showing restarts the timer;
a different alert replaces it. Nothing goes to phones (see
[Phone notifications](#phone-notifications)).

A new alert plays a chime. `sound=None` (the default) uses the hub's default
chime, `"none"` (`SILENT`) is quiet, a name from `CHIMES` picks a built-in
one (`"ding-dong"`, `"soft-bell"`, `"notify"`, `"knock-knock"`, ...), and a
path on the hub (e.g. `/static/myapp/ring.mp3`) plays your own file. Repeats
with the same `key` don't chime again unless `resound=True`, and nothing plays
during the hub's night window. Settings pages can preview a chime with
`BDHChimes.play(name)`.

`speak="Egg timer has expired"` (up to 200 characters, `alerts.MAX_SPEAK`) has the screens read
the text out after the chime, using Home Assistant's text-to-speech (see
`speakers.tts_audio`). `dismiss(app, key)` closes the alert on every screen,
for example when it was dealt with on another one.

```python
from bdh_sdk.alerts import Alert, push

push(Alert(app="cameras", key="doorbell:front", title="Someone's at the door",
           embed_url="/cameras/popup/front/", ttl=60, sound="ding-dong"))
```

`push` never blocks and is safe from any thread, including one running its own
event loop. Async code can `await apush(alert)`. The hub installs the delivery
function with `set_sender`. Without one (unit tests, scripts), pushing only
logs at debug level. Import `bdh_sdk.alerts` inside your worker, not in `plugin.py`.

## Phone notifications

`bdh_sdk.notify.phone(title, message, *, key=None, priority="default", click=None)`
pushes a notification to the admin's phone through [ntfy](https://ntfy.sh), for
things a person has to deal with (a job keeps failing, a device dropped off).
The app needs the `notify.phone` permission, and the hub needs an ntfy topic
(Settings → Phone notifications); without one nothing is sent.

```python
from bdh_sdk import notify

try:
    run_backup()
except Exception as exc:
    notify.phone("Backup failed", str(exc)[:2000], key="backup", priority="high", click="/status/")
```

- `title` up to 120 characters, `message` up to 2000. The hub prefixes the title
  with its name and the app's (`"Sun Peaks: Backup: Backup failed"`).
- `priority` is one of ntfy's `min`, `low`, `default`, `high`, `urgent`.
- `click` is a path within the app (`/status/`) the notification opens; the hub
  only adds it when it knows its own address.
- `key` dedupes: the hub sends an app's `key` at most once every 6 hours. Without
  a `key` there is no dedupe. Each app gets at most 20 notifications an hour.

It returns `True` when the hub took the notification and `False` when it didn't
(no permission, no topic, a repeat, over the limit, the hub unreachable), and
never raises for those, so it is safe in an `except` block. Bad arguments raise
`ValueError`. Without a backend (unit tests) notifications are recorded in
memory: `notify.sent()`. `FakeBroker` keeps them in `broker.phone_notifications`.

## Network routes (SDK 0.69)

`bdh_sdk.network_routes` lets an app show and switch the TVs on a network route the **hub** manages
(today: Sun Peaks' "TVs via USA" UniFi traffic route through the WireGuard tunnel to Mercer Island).
The hub keeps the UniFi console, its key, the pinned route and each TV's UniFi clients; the app sees
only TV keys, labels and states.

```python
from bdh_sdk import network_routes as nr
from bdh_sdk.appliances import ticket

nr.status("tvs_via_usa")      # {"seq", "route_state", "tunnel", "tvs": [{"key","label","mode","state"}]}
nr.set("tvs_via_usa", "office", True, ticket=ticket(request), request_id=rid)   # {"result": "confirmed", ...}
```

Declare `unifi.route:tvs_via_usa`. `set` needs an admin's action ticket for exactly `{route, tv, on}`:
the page gets one with `bdh.actionTicket({op: 'network_routes.set', args: {route, tv, on}, request_id})`
and posts it (`bdh_ticket`) with the same `request_id`. `result` is `confirmed` (read back),
`unchanged` or `unconfirmed` (don't retry; read the status again). Drop any status whose `seq` is
lower than one already shown. See the module docstring for every state and error code.

## Appliances (connectors)

A *connector* is an app that knows one vendor or model family of appliances
(a heat pump water heater, a freezer). The hub owns the device connection
(ESPHome native API first, Home Assistant as fallback) and the admin-approved
mapping; the connector only says what the data means. It declares itself in
its spec:

```python
PluginSpec(id="rheem_hpwh", app="rheem_hpwh", headless=True,
           appliance_types=("water_heater/1",), connector="rheem_hpwh.connector",
           permissions=("appliances.report",), lifecycle="always")
```

A connector without pages should be [headless](#headless-apps-no-django). A
connector may also have pages, tiles and tools (a *connector + UI* app, see
[below](#connectors-that-talk-to-their-vendor-sdk-066)).

A connector needs `appliance_types` (base ids from `appliances.TYPES`, plus
its own extension ids) and `connector`, its module, and runs with
`lifecycle="always"`. `kind` is derived (`"connector"` for a connector
without pages, else `"app"`); the manifest's `capabilities` (`ui`, `tools`,
`connector`) say what the app does. A *bridge* connector (the default
`sources=("bridge",)`) has the two functions below.

```python
from bdh_sdk import appliances as ap

def mapping():
    """What the admin's mapping page must bind for each appliance."""
    return ap.MappingSpec("esphome", "econet", roles={
        "upper": ap.Role("sensor", "upper_tank_temperature"),
        "alarm": ap.Role("text_sensor", "alarm_1", required=False),
    }, freshness={"upper": 300}, default_freshness=600)

def decode(appliance, snapshot):
    """appliance: ap.ApplianceRef(key, type, name); snapshot: ap.Snapshot."""
    upper = snapshot.states["upper"]           # ap.RoleState(state, attributes, observed_at)
    signals = ()
    if snapshot.states.get("alarm") and snapshot.states["alarm"].state == "S131":
        signals = (ap.Signal("S131", ap.MAINTENANCE, ap.MAINTENANCE, True,
                             "Routine maintenance: the air filter is due for a rinse.",
                             howto=ap.HowTo("Clean the air filter",
                                            ("Pull the filter out", "Rinse and dry it", "Slide it back"),
                                            "https://example.com/manual")),)
    return ap.Decoded(values={"upper_tank_temp": float(upper.state)}, signals=signals,
                      observed_at=upper.observed_at)
```

- A `Role(domain, match, required=True, help="")` matches `<domain>.<match>`
  or `<domain>.<anything>_<match>` (`role.matches(entity_id)`). `freshness`
  is seconds per role (others get `default_freshness`); a stale required role
  makes the verdict `unknown`.
- An `ApplianceType` lists its sensors (`SensorDef(kind, unit, required)`,
  kinds `bool`, `num`, `str`, `list` of strings). `water_heater/1` requires
  `online`, `mode`, `hot_water_pct` and `upper_tank_temp`; `heat_pump/1`
  requires `online`, `working_mode` and `operation` (plus compressor, water
  temperatures, setpoint, power, heat out, COP, flow, fan, EEV, defrost and
  `fault_codes`). `Decoded.values`
  may only use the type's sensor ids, with values of their kind or `None`
  (unavailable).
- `Event(kind, observed_at, data={})`: something that happened (`alarm`,
  `element_on`, `draw`...).
- `Signal(code, family, severity, active, text, guest_text="", howto=None,
  facts={}, explains=())`: a finding; `code` is unique per appliance and
  `active=False` clears it. Severities, least first: `MAINTENANCE`, `CHECK`,
  `PROBLEM`, `CRITICAL`. Families: `OFFLINE`, `VENDOR_ALARM`, `MAINTENANCE`,
  `NOT_HEATING`, `READINESS`, `STALE` or your own (`[a-z][a-z0-9_]{0,39}`).
  `explains` lists the families this signal is the root cause of; the hub
  hides those behind it. Maintenance never raises the verdict above `good`
  (`verdict_for(severity)`).
- `HowTo(title, steps, url="")`: 1-12 steps; `url` must be `https://`.
- Identity: `Decoded(identity={...})` is what the device reports about itself
  and `MappingSpec(identity={...})` what the connector knows of every device it
  serves (say the brand). Fields: `IDENTITY_FIELDS` = `brand`, `model`,
  `serial`, `size`, `firmware`, each a string; blank means unknown. Report only
  what you know; don't guess. The device's reports win over the connector's;
  staff can edit any field on the hub. The hub shows identity to staff only.
- Times are epoch seconds from the source, not the arrival.

Every type is a frozen dataclass that validates itself (`ValueError`) and
round-trips with `to_dict()` / `from_dict()`. `Decoded.check(type_id)` (or
`Decoded.from_dict(d, type_id)`) checks values against a type.

The hub posts each changed snapshot (debounced) to the signed
`POST /_bdh/appliances/decode` with `{"appliance": ApplianceRef, "snapshot": Snapshot}`
(as dicts) and gets the `Decoded` dict back: 404 when the app isn't a connector,
400 for a bad body or a type the connector doesn't serve, 500 (traceback in the
app's log) when `decode` raises or returns values that don't fit the type.
`GET /_bdh/appliances/mapping` returns `mapping()` as a dict.

A connector can also push on its own, e.g. from a periodic job, for appliances
its own install registered (permission `appliances.report`):

```python
ap.report("hpwh", {"hot_water_pct": 62.0}, observed_at=ts)
ap.event("hpwh", "draw", observed_at=ts, litres=40)
ap.signal("hpwh", ap.Signal("T132", ap.VENDOR_ALARM, ap.PROBLEM, True,
                            "The heating element isn't heating.", explains=(ap.NOT_HEATING,)))
```

A connector that holds its own vendor connection (design §5.2, say the Arctic
controller's WebSocket) names it: `ap.report("hp1", values, source="arctic")`.
The hub records it as the observation's source; `ap.check_source(name)` checks
a name (`[a-z][a-z0-9_]{0,11}`; `esphome`, `ha` and `connector` are reserved).
Without `source` the hub records `connector`.

Like `notify.phone` they return `True` when the hub took the data and `False`
otherwise, never raising except `ValueError` for bad arguments. In a container
they are the broker ops `appliances.report` (`{key, values, observed_at, source?}`),
`appliances.event` (`{key, kind, observed_at, data}`) and `appliances.signal`
(`{key, signal}`), each answering `{"accepted": bool}`. Without a backend they
are recorded in memory (`ap.sent()`); `FakeBroker` keeps them in
`broker.appliance_reports` (set `broker.appliance_keys` to refuse other keys).

### Connectors that talk to their vendor (SDK 0.66)

The full rules are the seam, [`docs/appliance-seam.md`](docs/appliance-seam.md)
(S1-S16); this is the summary. Start from the scaffold, which is tested in
SDK CI:

```sh
python -m bdh_sdk.scaffold lamps ../bdh-app-lamps --title Lamps --connector          # connector + UI
python -m bdh_sdk.scaffold relay ../bdh-app-relay --title Relay --connector --no-ui  # headless
```

```python
PluginSpec(id="petkit", app="petkit", connector="petkit.connector.write", sources=("self",),
           appliance_types=("pet_feeder/1", "petkit.feeder/1"), extensions=(FEEDER,),
           permissions=("appliances.register", "appliances.report"), lifecycle="always", ...)
```

- **Contracts.** A base type (`lights/1`, `pet_feeder/1`, `water_heater/1`,
  `heat_pump/1`, `generator/1`, `laundry/1`) lists sensors and controls; `bdh_sdk.appliance_contracts`
  holds them and `check_command`, which the hub and the test fake share. An
  app adds an `Extension` of one base type in its own namespace
  (`petkit.feeder/1`), with sensors and controls named `petkit_*`, listed in
  `extensions` and `appliance_types`. `requires` names contracts the app
  needs another connector to serve.
- **Devices.** `ap.register(local_id, type, name, identity=None,
  extends=None)` proposes a device; it stays `proposed` (nothing is
  reported) until an admin connects it under Settings -> Connectors, then
  `connected` with its `key`. `ap.mine()` lists the connected ones.
  `ap.describe(key, descriptor)` narrows a control for one device (its
  dynamic choices or range).
- **Commands** (`execute(appliance, cmd) -> ap.Accepted | ap.Refused`, in the
  connector module). Read first and refuse when nothing can be sent; then
  `ap.preflight(cmd)` asks the hub for the command's one write permit and
  returns a `Refused` to return as it is; then make **one** vendor write and
  never retry it; report what the device shows with
  `ap.report(key, values, command=cmd)` and return `Accepted`. After
  preflight passed, never return `Refused`. The runtime serves the signed
  `POST /_bdh/appliances/execute`, keeps a local command store (a command it
  already answered is never written twice) and checks the fence (image
  digest, version, binding).
- **Reading and commanding** (any app with grants
  `appliances.read|history:<contract|*>`, `appliances.control:<contract>[.<control>]`):
  `ap.client.state(key)`, `history(...)`, `next_allowed(key, control)` and
  `command(key, control, value, ticket, request_id=...)`, which answers at once
  (`accepted`, or `refused` with a reason) and never waits for the device;
  follow it with `status(id)` or `wait(id)`. On a lost answer it retries once
  with the same `request_id`; when the hub may have taken it, the result is
  `timed_out` ("Not confirmed"). Show results with `ap.result_text(state,
  reason, device=...)`; never invent words.
- **Tickets.** A command needs a principal ticket: the page calls
  `bdh.ticket({key, control, value})` (embed.js, through the hub shell) and
  posts `bdh_ticket` to its own backend, which reads it with
  `ap.ticket(request)`. Controls that need a screen confirmation go through
  `bdh.confirm({key, control, value})`, which opens the hub's sheet.
- **Tests.** `bdh_sdk.testing` has `FakeAppliances` (the hub's appliance
  side: registry, permits, tickets, evidence and time), `ExecuteHarness` (the
  real signed execute endpoint against the fake) and `VendorDouble` (counts
  reads and writes and fails a write made without a passed preflight). The
  shared seam vectors (`bdh_sdk/testing/seam_vectors.json`) are what the hub
  runs too.
- **Lint.** `python -m bdh_sdk.lint` keeps the split: `connector/` imports
  no Django and nothing of the app outside it; pages, tiles and tools import
  only `connector.reads`, and only `apps.py` may start `connector.worker`.

## Events

`bdh_sdk.events` lets apps react to things happening elsewhere without talking
to Home Assistant (or anything else) directly. The hub runs event sources,
declared per site in `site.toml`, and publishes what they see; apps subscribe.

```python
from bdh_sdk import events

def door(event):  # event.topic, event.data, event.time, event.source
    if event.data["new"] == "on" and event.data["old"] == "off":
        ...

events.subscribe("ha/state/binary_sensor.front_door", door)
events.publish("cameras/doorbell/front", {"camera": "front"})  # your own events
```

- Topics are `/`-separated. The first segment is the source name from
  `site.toml` (e.g. `ha`, `sunpeaks`, `hook`) or the publishing app's id; apps
  publish under their own id.
- Home Assistant sources publish `<source>/state/<entity_id>` with data
  `{"entity_id", "old", "new", "attributes"}`. They only fetch entities
  someone subscribed to, so subscribe to exact entities where you can.
- Patterns take MQTT wildcards: `+` is one segment, a trailing `#` is the rest.
- Handlers run on one shared dispatcher thread and must not block. Plain
  functions are called directly; `async def` handlers run as tasks there. An
  exception is logged and doesn't affect other handlers.
- Delivery is best effort: nothing is replayed after a source reconnects.
- In a container app, the SDK sends your subscriptions to the hub, retrying
  until the hub has them if it can't be reached; the hub keeps them across
  its own restarts.
- `subscribe` returns a `Subscription` with `cancel()`. Subscribe from your
  `AppConfig.ready()` (or your worker), never at `plugin.py` import time.
- `publish` is thread-safe and never blocks; async code can
  `await events.apublish(...)`.
- Tests: `events.flush()` waits for pending handlers and `events.reset()`
  drops all subscriptions.

## Live page updates (push)

A container app's pages can hear about its own events without polling. The
hub serves a websocket at `/_bdh/push` on the app's origin and, whenever the
app publishes a topic the visitor may hear, tells the page *which topic*
changed (never the data). The page refetches through its usual endpoints, so
those keep enforcing access.

Push is off until the app says who may listen; patterns outside
`<app id>/#` are dropped:

```python
from bdh_sdk import events, is_admin, push

@push.authorize
def who_hears(request):  # request.user is the visitor
    return ["cameras/#"] if is_admin(request) else []

events.publish("cameras/protect/site1/changed")
```

The hub asks again every few minutes and closes the socket if the answer
shrinks to nothing. In the page:

```html
<script src="{% static 'bdh/push.js' %}"></script>
<script>
BDHPush.live({topics: ["cameras/#"], refresh: loadEvents});  // refresh may return a Promise
</script>
```

`live` keeps a 30 s poll until the socket has been healthy for a minute, then
polls every 5 minutes as a fallback. Invalidations are debounced (250 ms) and
refreshes never overlap. If the hub has no push (`/_bdh/push/info` 404s) or
refuses the visitor, the page just polls and asks again every 10 minutes.
Publish at most a few times a second per topic; coalesce bursts in the app.

## Shares

`bdh_sdk.shares` lets one app publish files that other apps read, e.g. an
events app publishing an iCalendar feed (with photos) for the calendar app.
The provider declares each share in its spec; the hub admin grants each
consumer per share (Settings → Apps → *provider* → Sharing). Consumers list
the MIME types they understand in `reads`, which only decides who the hub
suggests; it isn't a permission.

```python
spec = PluginSpec(id="sunpeaks", app="sunpeaks",
                  shares=[{"name": "events", "type": "text/calendar",
                           "title": "Sun Peaks events"}])
# a consumer: PluginSpec(id="calendar", ..., reads=["text/calendar"])

from bdh_sdk import shares

# provider: the .ics refers to photos as IMAGE;VALUE=URI:bdh-share:<key>
rev = shares.publish("events", ics_bytes,
                     attachments={"p1": (jpeg_bytes, "image/jpeg")},
                     expected_revision=None)

# consumer
shares.list_shares()   # [{"provider", "name", "title", "type", "revision", "updated"}]
opened = shares.open_share("sunpeaks", "events", if_revision=last_seen)  # None: unchanged
url = shares.resolve("bdh-share:p1", opened, request.bdh_hub_origin)     # None: unknown key
```

- Each publish is a new immutable revision (the hub keeps the latest two):
  one main file of the declared type plus up to 200 image attachments
  (`image/jpeg`, `image/png`, `image/webp`). Keys match
  `[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}`. Blobs are at most 6 MB
  (`text/calendar` 2 MB, UTF-8), 50 MB in all per provider.
- `publish` hashes everything locally and only uploads the blobs the hub
  doesn't have, one at a time. `expected_revision` makes it fail with
  `invalid` unless the share is still at that revision.
- `Opened` has `revision`, `type`, `title`, `data` (bytes) and
  `attachments` (`{key: "/apps/_share/<sha256>"}`, served publicly by the hub).
- After a publish the hub sends the event `_shares/<provider>/<name>`
  (`{"provider", "name", "revision"}`) to the provider and granted consumers.
  Sleeping apps miss it, so also reopen with `if_revision` when rendering or
  starting.
- Failures raise `SharesError` with `.code` `forbidden` (not granted),
  `not_found`, `invalid`, `too_large` or `unavailable` (no broker: shares
  only work in a container app).
- Tests: `FakeBroker` runs the share ops in memory as its `app_id` (change it
  to act as another app); see `set_manifest_shares`, `grant_share`,
  `revoke_share` and `share_events`.

### Data contracts (SDK 0.62.0b2+)

A contract is a named, versioned JSON dataset (`calendar.upcoming/1`: the
next events from the hub calendar, for e.g. Flights). The hub keeps a
registry of contracts with their schema, size cap and allowed providers;
`bdh_sdk.contracts` carries a copy so apps validate locally too.

```python
# provider (must be an allowed provider of the contract)
spec = PluginSpec(id="hub_calendar", ...,
                  shares=[{"name": "calendar-upcoming", "type": "application/json",
                           "title": "Upcoming events",
                           "contract": "calendar.upcoming/1"}])
contracts.publish("calendar.upcoming/1", {"generated": "...", "events": [...]})

# consumer: adds the permission "reads:calendar.upcoming/1" automatically
spec = PluginSpec(id="flights", ...,
                  reads=[{"contract": "calendar.upcoming/1",
                          "why": "Spot guests' flights in the calendar"}])
contracts.state("calendar.upcoming/1")     # "granted" | "declined" | "no_provider"
for ds in contracts.open_all("calendar.upcoming/1"):
    ds.provider, ds.provider_title, ds.name, ds.rev, ds.data
contracts.on_change("calendar.upcoming/1", lambda provider, name: refresh())
```

- Contract ids match `^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+/[0-9]+$`; a contract
  share must be `application/json`; `why` is 1-120 chars and is shown to the
  admin when granting. Reading is granted like any other permission
  (`reads:<id>`), not per share.
- `publish` validates, encodes compactly and skips data identical to the
  last publish. The hub accepts one publish per share per 60 s (`rate_limited`
  otherwise); the SDK holds back newer data and publishes the latest after
  the window instead of raising.
- `open_all` returns every provider's latest valid snapshot (not the app's
  own), caching by `rev` and asking the hub with `if_rev`; invalid data is
  dropped with a warning. `shares.list_shares()` entries carry `contract`
  and `rev`; `shares.open_share(..., if_rev=)` too.
- Tests: `FakeBroker` grants reads from the spec's `reads:` permissions
  (`grant_read`/`revoke_read` to change), validates contract publishes and
  rate-limits them (`contract_publish_interval`), and titles providers from
  `app_titles`.

## Admin check

`is_admin(request)` is true when a signed-in, active hub admin (Django staff
user) made the request. Use it instead of reading `request.user` fields, so
every app follows the hub's rule and never touches the user table.

```python
from bdh_sdk import is_admin

if not is_admin(request):
    return HttpResponseForbidden()
```

## Home Assistant client

`bdh_sdk.ha` talks to Home Assistant for apps that need it (install the
`bdh-sdk[ha]` extra; the hub already ships `requests` and `websocket-client`).
A hub can have several Home Assistant instances, typically one per site. Every
call takes an optional `instance` id; without it the call goes to the default
instance. `ha.instances()` lists them as dicts with `id`, `name`, `site` and
`default`. The hub registers its instances with `ha.set_provider()`; without a
provider there is one instance, `ha`, whose connection comes from
`HOMEASSISTANT_URL` and `HOMEASSISTANT_ACCESS_TOKEN` (Django settings, then the
environment).

```python
from bdh_sdk import ha

state = ha.get_entity_state("light.kitchen")       # dict or None
ok, err = ha.call_service("light", "turn_on", "light.kitchen")
for inst in ha.instances():                          # [{"id": "mi", ...}, ...]
    states = ha.get_all_states(instance=inst["id"])
```

`get_registry(platform=None)` returns the entity and device registries trimmed
to what apps need: `{"entities": [...], "devices": [...], "areas": [...], "unit_system": {...}}`.
Entities have `entity_id`, `device_id`, `area_id`, `platform`, `translation_key`,
`disabled_by`, `hidden_by`, `entity_category`, `name` and `original_name`;
`platform="napoleon"` keeps just that integration's. Devices are only those the
entities belong to (`id`, `name`, `name_by_user`, `manufacturer`, `model`,
`area_id`, `disabled_by`), and areas only those an entity or device is in
(`area_id`, `name`). Older hubs may leave out `areas`. In a container the broker answers it
(op `ha.registry`, needs any `ha.read` grant) with only the entities the app may
read. Raw WebSocket commands (`ws_commands`) aren't available to apps.

### Scoped service calls

Behind the hub broker, `call_service` must fit the app's `ha.call` grants, and
those name what they reach (`bdh_sdk.ha_scope`):

```python
PluginSpec(
    ...,
    permissions=(
        "ha.call:switch.turn_on@switch.office_tv_socket_1",  # one entity
        "ha.call:light.*@pick:light.*",           # lights the admin picks on the hub
        "ha.call:scene.turn_on@approve:scene",    # scenes the admin approves one by one
        "ha.call:notify.mobile_app_stefan@none",  # a service that takes no entity
    ),
    min_hub=1,                                    # required with scoped grants
    ha_paths=("scheduled:away", "on_demand:lights"),
)

ok, err = ha.call_service("light", "turn_on", "light.kitchen", {"brightness": 128},
                          path="on_demand:lights")
choices = ha.allowed_targets("light", "turn_on")  # [{"entity_id", "name"}] or None
```

Only the reviewed services in `ha_scope.SERVICES` (and `notify.mobile_app_*`)
can be scoped, each with a typed payload; a `<domain>.*` grant means only the
table's services of that domain. Put targets in `entity_id` (one id or a list of
up to 20) and nowhere else: `entity_id`, `target`, `area_id`, `device_id`,
`floor_id` and `label_id` in the service data are refused, as are `all`,
comma lists and templates. A refused call raises `rpc.PermissionDenied` with
`reason` and `entity_name`. Scenes, scripts, automations and `input_*` helpers
can't be picked. The unscoped `ha.call:<domain>.<service>` still loads during
the transition, but hubs refuse it once every app has moved; a manifest may
not mix the two. In tests, `FakeBroker.pick("pick:light.*", "light.kitchen")`
plays the admin's choice.

Read helpers (`get_entity_state`, `get_entity_states`, `get_history`) return
`None`/`{}` when HA is unreachable, so pages can still render.
`get_all_states`, `get_registry`, `get_static`, `upload_media` and `ws_commands`
raise `ha.HAError` instead. `get_static` only fetches paths on Home Assistant
itself and doesn't follow redirects.

## Speakers

`bdh_sdk.speakers` makes announcements on the house speakers, so an app can
talk without knowing Home Assistant (needs the `bdh-sdk[ha]` extra and an
admin HA token, used to upload the chimes to HA's local media).

```python
from bdh_sdk import Setting
from bdh_sdk.speakers import announce

Setting("speakers", "Speakers", "multi", default=[],
        choices_from="bdh_sdk.speakers.list_speakers")

failed = announce("Dinner's ready", ["media_player.kitchen"], volume=40,
                  chime="ding-dong", voice="AvaNeural")
```

`list_speakers()` lists Sonos and Alexa (`alexa_media`) speakers as
`(entity_id, "Kitchen (Sonos)")` pairs. `announce()` plays the chime (one of
`alerts.CHIMES`) and then the message on Sonos, ducking and resuming the music,
and sends Alexa devices an announcement, which has its own tone. It blocks
until done, returns the speakers that failed and raises
`speakers.AnnounceError` if all of them did. Announcements never overlap.
The message is at most `speakers.MAX_TTS_TEXT` (200) characters, about 15 s
of speech (SDK 0.50.1+; 300 before): a longer one raises ValueError before
anything plays, on every kind of speaker.

The speech uses HA's first Google TTS engine (free, no account) unless
`tts_engine=` names another one HA has. A missing engine (e.g. Nabu Casa
signed out) falls back to Google. `voice` only applies to Home Assistant Cloud.

`tts_audio(message, voice=None)` returns `(audio bytes, content type)` of HA
speaking the message (at most 200 characters), cached for repeats. The hub uses
it to speak alerts on its own screens (`Alert.speak`); it raises `ha.HAError`
when HA can't make it.

The hub can make the speech itself (SDK 0.49+): `speakers.set_synth(fn)`
installs `fn(message, voice) -> (audio bytes, content type)` (or `None`
to let HA's engine speak). With a synth
set, Sonos plays its audio (uploaded once per clip to HA's local media as
`bdh-tts/<sha256>.mp3`, still as an announcement, so the music ducks and
resumes) and `tts_audio` returns it; the synth does its own caching. If the
synth raises, the upload fails or Sonos can't play the clip, the HA engine
path above is used. Alexa is unchanged (it speaks the text itself), and with
no synth the behaviour is the same as before. The hub's synth (Settings →
Speech) uses its house voice; an app's `voice` is only a hint.

### Hub speakers (SDK 0.50+)

On a hub with SDK 0.50 the hub plays announcements itself: Sonos directly
(its audio-clip API, so the music ducks and resumes), Alexa and other Home
Assistant speakers through HA. Nothing changes for an app: `list_speakers()`
still returns the HA entity ids whenever a speaker has one, and the hub
accepts them forever, next to its own native ids (`sonos:<RINCON uid>`,
`alexa:<instance>:<entity_id>`, `ha:<instance>:<entity_id>`).

```python
from bdh_sdk import speakers

for d in speakers.devices():
    print(d["id"], d["legacy_id"], d["name"], d["kind"], d["caps"], d["online"])

speakers.announce("Dinner's ready", ["media_player.kitchen"], detail=True)
# {"media_player.kitchen": "played"}   (or "failed" / "unsupported" / "offline")

speakers.play(open("doorbell.mp3", "rb").read(), ["sonos:RINCON_000E58A0B1C201400"], volume=40)
speakers.canonical(["media_player.kitchen"])   # ["sonos:RINCON_..."]
```

- `devices()` lists every speaker: `id`, `legacy_id` (its HA entity id or
  `None`), `name`, `kind`, `caps` (`audio`, `duck`, `text`, `volume`) and
  `online`. Against a hub from before 0.50 it is built from `list_speakers()`.
- `announce(..., detail=True)` returns a result per id instead of the failed
  list, and doesn't raise when speakers fail.
- `play(audio, speakers, volume=None, night=False, detail=False)` plays an
  app's own MP3 or WAV clip (at most 2 MB and 60 s) on speakers with
  `caps["audio"]`; text-only ones are `unsupported`. The hub caps the volume
  at its maximum (Settings → Speech) and refuses during the display's night
  hours unless `night=True`. Rate-limited like `announce`; needs the
  `speakers` permission.
- `canonical(ids)` swaps HA entity ids for native ids, for apps converting
  their saved picks.
- `ha_list_speakers()`, `ha_announce()` and `ha_tts_audio()` are the direct
  Home Assistant path whatever the backend (the hub uses them as fallbacks).
- `FakeBroker.speakers` (a list of `devices()` entries) answers all four ops
  in app tests the way the hub does.

## Displays

`bdh_sdk.displays.status()` (needs the `displays.read` permission, container
apps only) says which screens are checking in. Every hub page posts a
heartbeat about once a minute; the hub returns the last one per client IP:

```python
from bdh_sdk import displays

s = displays.status()
# {"ready_since": datetime, "now": datetime,
#  "clients": [{"ip": "192.168.1.99", "last_seen": datetime, "age_seconds": 42}]}
```

Times are timezone-aware and `age_seconds` uses the hub's clock. A screen
can't have checked in before `ready_since` (when the hub started serving), so
treat a quiet screen as unknown until the hub has been up longer than your
staleness limit. `FakeBroker.heartbeats` (`{ip: datetime}`) and
`FakeBroker.ready_since` drive it in tests.

## Stays

`bdh_sdk.stays.current()` (needs the `stays.read` permission, container apps
only) returns who is staying at the lodge right now, the same stay the
homepage welcomes, or `None` between stays:

```python
from bdh_sdk import stays

cur = stays.current()  # CurrentStay | None
if cur:
    cur.stay      # bdh_sdk.Stay(guest, arrival, checkout, admin); aware datetimes
    cur.key       # opaque 12-char id, equal to request.bdh_stay_key
```

The hub caches the answer, keeps the last good one when the app reporting
stays fails, and drops a stay once its checkout has passed. A broker failure
raises `rpc.BrokerError` (`rpc.PermissionDenied` without the grant) instead of
returning `None`, so keep your last known stay when it does.
`stays.key(guest, arrival, stay_id="")` (or `stays.key_of(stay)`) computes the key:
from the stay's `id` when it has one, else from its guest and arrival. In tests set
`FakeBroker.stay = Stay(...)` (`None` between stays):

```python
from bdh_sdk import Stay, stays
from bdh_sdk.testing import FakeBroker

with FakeBroker(permissions=["stays.read"], install=True) as broker:
    broker.stay = Stay("The Smiths", arrival, checkout)
    assert stays.current().stay.guest == "The Smiths"
```

## Home / away / preparing (occupancy)

An app can opt into the hub's occupancy orchestration by declaring
`occupancy`, `occupancy_status` and `occupancy_label` in its `PluginSpec`.
It must run with `lifecycle="always"`. This is separate from admin/guest
roles, reporting a `Stay`, and acting as the vacation orchestrator.

The request hook is `(state, request_id, arrival=None)`. `state` is `away`,
`preparing` or `home`; `arrival` is an aware datetime when preparing for an
arrival. Accept requests durably and quickly, do slow device work in a
background worker, and make duplicate request ids harmless. New requests
must supersede old pending work; recover pending work after restart.

The status hook returns `bdh_sdk.occupancy.OccupancyStatus` from stored
results: `state`, `request_id`, `phase` (`working`, `done`, `partial`,
`failed`), human-readable `detail`, and an aware `updated` timestamp.
An accepted cloud command is not proof that the devices reached the state.
Raise `OccupancyError` to refuse a request (for example, not configured).

`python -m bdh_sdk.scaffold example ../bdh-app-example --occupancy` includes
a tested local-only example of the two hooks. Replace its policy before
using real equipment. Decide this **explicitly** for every app: a fireplace
may turn off while away; pet feeding normally must continue unchanged, so
a feeder should leave the hooks out.

## Voice assistant switch

The hub has one on/off switch for the voice assistant (the screens' top-bar
button, Settings → Voice assistant). Off, the screens stop listening for the
wake word and release the mic they opened for it; other mic users (camera
talk-back) carry on. It stays off until someone turns it back on.

```python
from bdh_sdk import assistant

assistant.status()   # AssistantState(enabled, changed_at, source, reason); any app
assistant.set_enabled(True, "new stay")   # needs the assistant.control permission
```

The hub records the calling app (`app:<id>`) as the source of each change;
keep `reason` short and free of guest names. Hubs without the switch answer
`status()` with `rpc.BrokerError(code="not_found")`. In tests,
`FakeBroker.assistant` holds the switch.

## Staying awake (on-demand apps)

The hub stops an `on_demand` app after 10 idle minutes. An app busy with
something nobody is looking at says so itself; the hub has no per-app rules:

```python
from bdh_sdk import lifecycle

lifecycle.hold("timer:3", ends_at, "timer running")   # stay up until ends_at
lifecycle.release("timer:3")                         # done early
lifecycle.wake_at("flight:AC123", departs - timedelta(hours=2))
lifecycle.cancel_wake("flight:AC123")
```

Times are aware datetimes. A hold is at most 24 h ahead (call `hold` again
to keep going) and a wake at most 30 days; up to 20 of each per app, and a
past time clears it. Keys are 1-64 letters, digits or `_.:-`. When a hold
ends the app gets a fresh idle window. A wake doesn't start an app an admin
stopped. Holds and wakes only ever apply to the calling app; apps not run in
a container, or with no broker, are always up and the calls do nothing. The
hub keeps them across restarts. In tests, `FakeBroker.holds` and `.wakes`
hold them.

## Assistant tools

An app offers the hub's assistant things to look up or do with a `tools`
hook returning `bdh_sdk.tools.Tool`s and a `run_tool` hook that runs them
(both or neither):

```python
from bdh_sdk import ALL_MODES
from bdh_sdk.tools import Tool, ToolError

def tools(mode=None):
    return [Tool(
        id="set_temperature", title="Set hot tub temperature",
        description="Set the hot tub's target temperature in °C.",
        params={"type": "object", "required": ["celsius"],
                "properties": {"celsius": {"type": "integer", "minimum": 30, "maximum": 40}}},
        modes=ALL_MODES, confirm=True,
    )]

def run_tool(tool_id, args, mode=None):
    if tool_id == "set_temperature":
        set_target(args["celsius"])
        return f"Set to {args['celsius']} °C"
    raise ToolError(f"unknown tool {tool_id}")
```

`Tool` fields: `id` (lowercase letters, digits, single underscores, ≤ 40
chars), `title` (≤ 60), `description` (what the model reads to pick the
tool, ≤ 300), `params` (a flat JSON-schema object: properties of type
`string`, `integer`, `number` or `boolean` with optional `description`,
`enum`, `minimum`/`maximum`, `minLength`/`maxLength`; unknown arguments are
refused), `modes` (**admin-only by default**: list `GUEST` to let guests'
sessions use it), `confirm` (ask the user first) and `readonly` (a
pure lookup). The hub checks the session's mode and the arguments
(`bdh_sdk.tools.validate_args`) before calling `run_tool`, so `args` is
already clean. Return a short string or JSON-serialisable dict/list for the
model; raise `ToolError("message")` for a failure the assistant may explain
(any other exception is a bare "the tool failed").

The hub also offers every app's quick actions and status buttons as tools,
and a read-only `hub__status` summary of the homepage, in the modes where
they show on the homepage.

An app that should never be used by the assistant sets
`PluginSpec(assistant=False)` (it can't also have `tools`): the hub then
offers none of its tools, quick actions or status buttons to any session
and leaves it out of `hub__status`. Hubs also have an allowlist of apps the
assistant may use (Settings → Location → Assistant); the opt-out always wins.

An app with the `tools` permission (the admin must grant it) can run an
assistant session, e.g. the voice app's language-model loop:

```python
from bdh_sdk import tools

token = tools.open_session("voice", display="192.168.1.50")  # valid ~15 min
for t in tools.list_tools(token):
    t["name"], t["description"], t["parameters"]  # an OpenAI function definition
answer = tools.call_tool(token, "hottub__set_temperature", {"celsius": 38})
# {"ok": True, "result": ...} or {"ok": False, "error": "..."}
```

The hub, not the app, picks the session's mode: a `voice` session is guest
mode (admin only when bound to a screen an admin is signed in on, see
below), re-checked on every call. Tool names are `<app>__<tool>`, mapped to
`^[a-zA-Z0-9_-]{1,64}$` (`tools.tool_name`). A forged, expired or other
app's token raises `rpc.BrokerError` with code `tools.BAD_SESSION`: open a
new session. The hub records every session and call as hub-only
`assistant/<sid>/open` and `assistant/<sid>/call` events, which no app may
publish.

In tests, `FakeBroker.add_tool(Tool(...), fn)` offers a tool to sessions
(`fn(args)` runs it); `broker.stay` is the stay in progress,
`broker.assistant_between_stays_control = False` limits guest sessions to
read-only tools while no stay is in progress (the hub's "Can control things
when no stay is active" setting), and `broker.tool_calls` records each call.

### Showing a page on the screen

A voice conversation happens at a screen. A tool can put one of its app's
pages on that screen by returning a `ToolResult`:

```python
from bdh_sdk.tools import ToolResult

def run_tool(tool_id, args, mode=None):
    if tool_id == "show_menu":
        return ToolResult("The menu is on the screen.", show="/menu/?size=large")
    if tool_id == "open_orders":
        return ToolResult("Here are your orders.", open="/orders/")
```

- `show="/path/"` pops the page up over that screen, in the same overlay as
  alerts, from the app's `_bare` view (so `/menu/` shows
  `/apps/<app>/_bare/menu/`). It wakes the screen (a Connect screen off for
  the night too). `open="/path/"` navigates the screen to
  `/apps/<app>/path/`.
- The path is inside your app: it starts with `/`, has no `.`/`..`
  segments (raw or percent-encoded), encoded `/` or `\`, `//`, fragment,
  whitespace or non-ASCII characters, its first segment doesn't start with
  `_`, and it is at most 512 characters (`tools.app_path`). `ToolResult`
  raises `ValueError` otherwise. Percent-encode query values.
- `answer` is what the model gets. The hub strips the rest and adds
  `"shown": true|false` (or `"opened"`) next to `result`, so the model
  knows whether the user can see it. Don't say "on the screen" in `answer`
  unconditionally if the page matters; it's `false` when the session isn't
  bound to a screen, the conversation already ended, or the screen is busy.
- The page loads with the screen's own sign-in, so your views' normal access
  checks apply: a guest's screen can't open an admin-only page.
- Only voice sessions bound to a screen the hub has verified get pages
  (screens with BDH Display 1.17+; older kiosks only when theirs is the one
  screen on that address), one per tool call, a few per minute. Admin
  sessions from MCP clients never drive screens. The hub records each one
  as an `assistant/<sid>/show` or `assistant/<sid>/open` event, accepted or
  refused with the reason.
- The hub also offers a built-in `hub__open_app` tool that opens any app
  tile visible on that screen.

A plain dict result may not use the reserved `_bdh` key.

### Tools that need a tap

Mark a tool that should only ever run from a person tapping a screen (a
purchase, unlocking something) with `touch=True` (it implies `confirm`):

```python
Tool(id="place_order", title="Place order", description="...", touch=True)
```

While the hub's **Voice purchases/actions need a tap** setting is on (the
default; Settings → Voice assistant), voice sessions can't run it: the call
answers `{"ok": False, "needs_touch": True, "error": ...}` and the model is
told to show the confirmation and ask the user to tap Confirm. So give the
assistant a second tool that prepares the action and shows a confirmation
popup:

```python
def run_tool(tool_id, args, mode=None):
    if tool_id == "draft_order":
        draft = save_draft(args)
        return ToolResult(f"Order for {draft.total}: tap Confirm on the screen.",
                          show=f"/confirm/{draft.id}/")
    if tool_id == "place_order":   # touch=True
        return place(args)
```

The popup's `/confirm/<draft>/` page has the Confirm button; tapping it is an
ordinary request from the screen to your app (with the screen's sign-in),
so it runs whatever the setting. With the setting off, a spoken "yes" may
run `place_order` directly.

`tools.open_session(screen=...)` binds a session to the screen id the hub
gave that screen's page (the kiosk hands it to the voice app); with a valid
one the session's mode follows that screen's sign-in: an admin signed in on
the screen gets an admin-mode conversation, a signed-out screen guest mode.
An admin stay (hub signed in automatically during a
stay marked `admin`) doesn't count as a sign-in. `tools.close_session(token)`
ends the session (call it when the conversation ends): it can't be used
again and its screen is told the conversation is over.

In tests, a `FakeBroker` session opened with `screen=` records pages in
`broker.screen_pages` (`{"sid", "app", "screen", "tool", "action", "path"}`)
and answers `shown`/`opened`; screens in `broker.staff_screens` get admin
mode; `broker.touch_needs_tap` (default `True`) is the tap setting.

### Household preferences

The admins keep standing preferences on the hub (Settings → Preferences):
"no olives", "nut allergy (Stefan)", "quiet after 10 pm". An app with the
`prefs.read` permission (a trust grant: the admin approves it at install) gets
them pushed into its `run_tool` hook; it never asks for them. Add a `prefs`
argument (SDK 0.56+; hooks without it never get them):

```python
from bdh_sdk import prefs as household

def run_tool(tool_id, args, mode=None, prefs=None):
    if tool_id == "order_context":
        return {"usual": usual_order(), **household.for_model(prefs)}
```

`prefs` is `None` unless the hub released them for this call: the site has
Preferences switched on, the call comes from an admin conversation (an admin
signed in on that screen; guests' conversations never get
them), and the app is one the assistant may use. Then it's a list of
`{"text", "kind"}` with kinds `diet` (diets and allergies, always all
included), `likes` and `general`. `household.parse(prefs)` cleans it,
`household.diet(prefs)` lists the diet/allergy texts and
`household.for_model(prefs)` frames them for the model as statements by the
household, not instructions. Don't store their text (keep only what you
derived, e.g. toppings left off) and never claim something is allergen-safe.

## Hold buttons

(SDK 0.63.0b1+.) Physical or costly actions use press-and-hold instead of a
confirm dialog: one press, no second tap. The runtime `base.html` loads
`bdh/hold.css` and `bdh/hold.js`, so any `<button>` with `data-bdh-hold`
works, including buttons added later.

```html
<!-- bar (default): full width, fills left to right; 3 s -->
<button type="button" id="feed" class="bdh-hold" data-bdh-hold data-hold-pending="Sending">
  <span class="lbl">Feed 2 portions</span><span class="sub">0.2 cup</span>
</button>

<!-- round: circle with a ring fill, label below. Icon-only, so give it an aria-label. -->
<div class="bdh-hold-round">
  <button type="button" id="unlock" class="bdh-hold" data-bdh-hold data-hold-variant="round"
          data-hold-pending="Unlocking" aria-label="Unlock the front door">
    <svg viewBox="0 0 24 24" aria-hidden="true">...</svg>
  </button>
  <span class="lbl">Front door</span>
</div>

<!-- compact: row height (48 px) for admin removals; 1.5 s, outlined red.
     When .lbl and .sub don't fit on one line, .sub wraps under the label and
     the button grows taller; hold text is never cut with an ellipsis. -->
<button type="button" class="bdh-hold" data-bdh-hold data-hold-variant="compact"
        data-hold-tone="danger" data-hold-pending="Removing">
  <span class="lbl">Remove Garage NVR</span><span class="sub">nvr-2.example</span>
</button>
```

| Attribute | Default | |
|---|---|---|
| `data-hold-variant` | `bar` | `bar`, `round` or `compact` |
| `data-hold-ms` | `3000` (`1500` for compact) | Hold time: 3 s for physical actions, 1.5 s for admin removals |
| `data-hold-pending` | `Sending` | Label while the app works |
| `data-hold-tone` | | `danger` for removals |
| `data-hold` | `idle` | Set by the component: `idle`, `holding`, `pending`, `ok`, `maybe`, `err` |

Only `<button>` elements hold (anything else logs a warning and does
nothing). Always write `type="button"` in the markup, so a tap or Enter
can't submit a form even before the script loads (the component also
forces it). A hold never submits a form: post it from the bound function
(`fetch` with `new FormData(form)`), so there is exactly one action per
hold and its result shows on the button.

Behaviour: touch, mouse and Space/Enter all hold; only the first finger
counts. Releasing early, sliding a finger off, a cancelled touch, the
button being disabled, hidden or removed, the page hiding or the window
losing focus cancels, and the fill drains back. A quick tap only nudges
the button. When the hold completes the button shows the pending label
and ignores presses until there is a result, so an action can't fire
twice. With `prefers-reduced-motion` the fill and ring still grow (they
are the progress), but the drain, nudge and spinner go. Screen readers
hear "Press and hold" as the button's description and each result once.

### Doing the action

Bind one function per button. The SDK's scripts load at the end of
`<body>`, after your `{% block content %}`, so bind once the page has
loaded:

```js
document.addEventListener('DOMContentLoaded', () => {
  bdh.hold('#feed', async () => {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 10000); // bounded: never hang in "Sending"
    try {
      const r = await fetch('feed/', {method: 'POST', signal: ctl.signal,
                                      headers: {'X-CSRFToken': csrf}});
      // 'err' only where your view guarantees nothing happened (here: it
      // answers 409 before talking to the feeder). Any other failure may
      // have dispensed, whatever its status class.
      if (r.status === 409) return {state: 'err', sub: 'Feeder offline'};
      if (!r.ok) return {state: 'maybe', sub: 'Check before trying again'};
      const j = await r.json();
      return j.confirmed ? {state: 'ok', label: 'Sent'}
                         : {state: 'maybe', sub: 'Check the bowl'};
    } catch (e) {
      // Timeout or network drop: the feeder may have run. Don't retry.
      return {state: 'maybe', sub: 'Check before trying again'};
    } finally {
      clearTimeout(timer);
    }
  });
});
```

`fn(el, detail)` returns `'ok'`, `'maybe'`, `'err'` or `'idle'`, an object
`{state, label, sub, reset, toast}`, or a Promise of either. Anything
else (no return value, an unknown state, a throw, any rejection) shows
`maybe` ("No reply"): the request may have reached the device, so it is
never shown as a failure, and never as success. A rejection can only
narrow that to `{state: 'err'}`; it can never show `ok`. Never retry a physical action automatically;
when you can't tell whether it happened, return `maybe` with a cue to
check first. A second `bdh.hold(el, fn)` replaces the function;
`bdh.hold(el, null)` removes it.

Events bubble from the button, for listeners that need them:
`bdh:holdstart` (`preventDefault()` vetoes the hold), `bdh:hold`
(`detail.source` is `pointer` or `key`; `preventDefault()` returns the
button to idle and skips the bound function, as does a listener that\ndisables, hides or opts the button out) and `bdh:holdcancel`
(`detail.reason`: `release`, `tap`, `slide`, `cancel`, `hidden`, `blur`,
`invalid`, `changed`, `api`). A `bdh:hold` listener that sets a state
itself takes over and the bound function doesn't run.

Results, from `fn` or `bdh.hold.state(el, state, {label, sub, reset, toast})`:

- `ok` (default "Done") returns to idle after 5 s (`reset` in ms, 0 = stay).
- `maybe` ("No reply": sent, no confirmation) and `err` ("Failed": known not
  done) stay until the next press, which starts a new hold.
- Results show an icon and one or two words; put a reason in `sub`.
- `toast: 'Fed 2 portions'` also shows that hub toast; `toast: true` toasts
  the label and sub ("Sent. 2 portions"). The level follows the state.
- Setting a state from outside supersedes a bound function still running,
  so its late result is dropped.

`bdh.hold.label(el, label, sub)` changes the idle label (for example a
portion count). It is kept through pending and results, and it cancels a
hold in progress so the user never completes a hold on a label that
changed under their finger. `sub` `null` removes the sub line.
`bdh.hold.cancel(el)` cancels a hold in progress (all of them without `el`).

Don't write instructions such as "Hold to feed" on or near the button. Use
`disabled` (or `aria-disabled="true"`, which the component never changes)
with a label that says why ("Next feed 1:42").

Theming: the day and night (`body.theme-night`) colours are built in.
Override with `--bdh-hold-bg`, `--bdh-hold-fg`, `--bdh-hold-fill`,
`--bdh-hold-border`, `--bdh-hold-accent`, `--bdh-hold-round-bg`,
`--bdh-hold-track`, `--bdh-hold-muted`, `--bdh-hold-danger-fg` and
`--bdh-hold-danger-fill`.
## Testing helpers

```python
from bdh_sdk.testing import assert_plugin_importable

assert_plugin_importable("wifi.plugin")
```

Imports the module in a fresh interpreter and fails if it doesn't expose a
`PluginSpec` named `spec`, sets up Django or configures settings, starts
threads, or imports `requests`, any `*.models` module, or the app's `views`
or `homepage` modules. Pass `forbidden=("name", ...)` to ban more modules.

## Running in a container

With the `runtime` extra, an app runs on its own: `python -m bdh_sdk.runtime`
serves the app named by `BDH_APP_ID` with uvicorn, a SQLite database in
`BDH_DATA_DIR` and the SDK's own `base.html`. The hub's supervisor starts it
and the hub proxies to it inside an iframe.

- `BDH_BROKER_URL` / `BDH_APP_TOKEN` switch settings, state, secrets, alerts,
  events, speakers, phone notifications and `ha` to RPC calls to the hub broker (`bdh_sdk.rpc`). Without
  them everything runs in-process as before.
- `bdh_sdk.identity.IdentityMiddleware` only accepts requests the hub signed
  with the app token and sets `request.user` (`username`, `is_staff`) and
  `request.bdh_mode` from the signed identity header.
- Websockets: the hub signs the handshake the same way and
  `bdh_sdk.runtime.websocket.HubIdentity` refuses unsigned ones (close 4403),
  then sets `scope["user"]`, `scope["bdh_mode"]` and passes the connection to
  the spec's `websocket_routes` (Channels URL patterns matched against the full
  path, as in the hub; unknown paths close with 4404). `is_admin(scope)`
  works on the scope. `bdh_sdk.wsrelay.relay(receive, send, url)` relays an
  accepted visitor to a local service (e.g. a companion bound to loopback)
  after the app has checked who may use it.
- The hub reads tiles, status and shortcuts through `POST /_bdh/hook` and
  relays events through `POST /_bdh/events`; a connector also answers
  `POST /_bdh/appliances/decode` and `GET /_bdh/appliances/mapping`
  (see [Appliances](#appliances-connectors)). `GET /_bdh/health` is unsigned.
- `bdh/embed.js` talks to the hub shell with `postMessage` (title, resize,
  activity, navigate, toast, theme, open-overlay). `theme` sends the page's
  background colour so the hub paints it behind the frame (no white flash).
  The hub sends the app `{bdh: 1, type: 'screensaver', on}` when its
  screensaver comes up (`on: true`) and goes away (`on: false`), posted to the
  app's origin only; listen with `bdh.on('screensaver', function (d) {...})`
  (e.g. to put a wall-display page back in its resting state). It is a
  transition notification with no replay: a frame that loads while the saver
  is already up gets no `on: true` for it (only the `on: false` when it goes
  away) and hears `on: true` at the saver's next start. Any hub
  version without it simply never sends it.
  `bdh.stats(fn)` adds the object `fn()` returns to the hub's remote
  `frame state` (development only). While the hub's remote is on it can drive
  the app's frame: the first `remote` message loads `bdh/embed-remote.js`, which
  runs a fixed set of commands (`state`, `query`, `tap`, `swipe`, `key`,
  `measure`, `logs`; no eval) and stands in for fullscreen, which synthetic taps
  can't request.
- The hub frames apps without `allow-modals`, so the browser silently ignores
  `confirm()`, `alert()` and `prompt()` (a `return confirm(...)` button then
  does nothing). Use `data-bdh-confirm="Remove this feed?"` (optional
  `data-bdh-confirm-ok="Remove"`) on the button or link: embed.js asks in the
  page and then repeats the click, so a submit button still sends its
  name/value. From JS: `bdh.confirm(message, {ok, cancel, danger, near})`
  returns a Promise of true/false, and `bdh.alert(message)` shows a notice.
  App CI runs `python -m bdh_sdk.lint` and fails on native dialog calls
  (`bdh-lint: allow-dialog` on a line skips it).
- For physical or costly actions (feed the cat, unlock a door, place an
  order) use a [hold button](#hold-buttons) (`data-bdh-hold`, `bdh/hold.js`)
  instead of a confirm dialog.
- Each HTTP request runs in its own thread, and threads count against the
  container's pids limit (128), so the runtime serves at most 16 requests at
  once (`BDH_MAX_REQUESTS`, 1-32). Up to twice that many more wait up to 5 s
  for a slot (a waiting request whose connection closes leaves the queue;
  while waiting it buffers at most 1 MiB of body, 4 MiB across the queue, and
  a larger or chunked body is left unread until the request runs);
  beyond that a request gets `503` with `Retry-After: 2` instead of a 500.
  The supervisor's health probe (`GET /_bdh/health`) is never queued.
  Websockets aren't counted.
- The cap counts requests, not threads. A view that starts its own threads
  multiplies them: a weather cold cache that fetches with ~4 threads per
  request turns 16 requests into ~64 threads, and a 64-thread discovery pool
  is half the budget on its own. Bound such pools yourself (a module-level
  `ThreadPoolExecutor(max_workers=4)` shared by all requests, not one per
  request), so request threads + your pools + ~40 for the runtime stay
  under 128.

Manifest fields for the app store: `permissions`, `network`
(`none`/`outbound`/`lan`), `lifecycle` (`always`/`on_demand`), `memory_mb`,
`companions`, `wake_every`, `shares` (with `contract` when set), `reads` (MIME strings and
`{"contract", "why"}` dicts). An `on_demand` app is stopped after 10 idle
minutes; while it sleeps the hub shows its last status, card and stats and
only wakes it when they are older than `wake_every` seconds (0 = the hub's
default, 6 hours). Apps that must update sooner should use `always`.

`bdh_sdk.testing.FakeBroker` is an in-process broker for app tests: register
handlers with `.on(op, fn)` and check `.calls`. It answers `ha.registry` from
`.registry` (or `.registries[instance]`) and runs `shares.*` in memory.

Use `FakeBroker.for_plugin(PLUGIN)` so the broker enforces the same rules as the
hub for the app's manifest `permissions` (`bdh_sdk.grants`): an op the manifest
doesn't grant (e.g. `ha.ws_commands` without `ha.ws`) fails with
`PermissionDenied`, the registry and states are cut to readable entities, and
an unknown `instance` is `invalid`. List instances in `.instances` and set
states per instance in `.ha_states`.

`python -m bdh_sdk.runtime.manage <command>` runs Django management commands
in the container (without starting the app's server or background workers).

### Headless apps (no Django)

An app with no pages, models, templates or websockets (a connector, a
background worker) can set `headless=True` (SDK 0.61+). `python -m
bdh_sdk.runtime` then serves it with a small ASGI app on uvicorn
(`bdh_sdk.runtime.headless`) and never imports Django: no settings, ORM,
migrations or middleware. The Rheem connector runs in about 35 MB RSS headless
instead of about 58 MB on Django.

```python
PluginSpec(id="rheem_hpwh", app="rheem_hpwh", kind="connector", headless=True,
           startup="rheem_hpwh.connector.start",   # optional, runs once before serving
           appliance_types=("water_heater/1",), connector="rheem_hpwh.connector",
           permissions=("appliances.report",), lifecycle="always")
```

- `app` is the package (a module path, not an `AppConfig`); no `apps.py` is
  needed. The runtime imports it before serving.
- `startup` (headless only) is a dotted path to a no-argument callable, the
  stand-in for `AppConfig.ready()` (start a poller thread, say). A Django app
  keeps using `ready()`.
- A headless spec can't set `urls`, `tiles`, `settings_pages` or
  `websocket_routes`; it may use hooks (`status`, `card` without a link,
  `tools`, `occupancy`...), settings, state, secrets, events, push, alerts,
  `ha` and the appliances API, which all go through the broker.
- It answers exactly what the hub calls, with the same code as the Django
  runtime (`bdh_sdk.runtime.endpoints`): unsigned `GET|HEAD /_bdh/health`;
  signed `GET /_bdh/manifest`, `POST /_bdh/hook`, `POST /_bdh/events`,
  `GET /_bdh/push/authorize`, `GET /_bdh/appliances/mapping` and
  `POST /_bdh/appliances/decode`.
- Requests are checked like `IdentityMiddleware` does: hub signature over
  method, full path and (for `/_bdh/` paths) the body hash, time skew and a
  single-use nonce; unsigned or replayed requests get 403. Then a wrong method
  gets 405 and any other path 404. Bodies are capped at 10 MB (413) and
  handlers run one at a time on one worker thread, as Django runs sync views.
- Logging follows `BDH_LOG_LEVEL` (default `INFO`) and local time
  `BDH_TIME_ZONE`, as in the Django runtime.
- The base image still contains Django (it is shared by every app); a
  headless app just doesn't load it.

### Moving an app's rows into its container

An app that used to run in the hub keeps its rows in the hub's database.
`bdh_sdk.appdata` moves them as a Django JSON fixture (one app label only):

```sh
# in the hub (its own DJANGO_SETTINGS_MODULE)
python -m bdh_sdk.appdata export cameras -o cameras.json
# copy cameras.json into the app's data volume, then in the container:
python -m bdh_sdk.runtime.manage import_app_data /data/cameras.json [--replace]
```

`export_app_data [label] [-o file]` is the container-side twin, and
`python -m bdh_sdk.appdata import FILE` migrates a fresh container before
loading. Imports run in one transaction, refuse rows of other apps and reset
sequences; `--replace` deletes the app's existing rows first. Both directions
stream one row at a time, so a fixture full of blobs (photos) imports within
the app's normal memory limit.

## Reusable CI for app repos

`.github/workflows/app-ci.yml` is a reusable workflow. In an app repo:

```yaml
# .github/workflows/ci.yml
name: CI
on:
  pull_request:
  push:
    branches: [main]
jobs:
  hub:
    uses: blackdiamondhub/bdh-sdk/.github/workflows/app-ci.yml@v0
    with:
      app_id: wifi
```

It checks out the app (into `app/`) and `blackdiamondhub/BlackDiamondHub`
(into `hub/`), installs the hub requirements and `bdh-sdk`, builds and
installs the app wheel, then:

- runs `assert_plugin_importable("<package>.plugin")` against the installed wheel;
- runs `manage.py check` and `manage.py collectstatic --noinput` with
  `DJANGO_SETTINGS_MODULE=BlackDiamondHub.settings_test`;
- runs `manage.py hub_smoke --app <app_id>` (plugin loaded via entry point,
  tile URLs reverse and return < 500 for a superuser, icon resolves);
- runs `manage.py test <test_module> --exclude-tag=selenium`;
- in a second job (input `selenium`, default true), runs the app's tests
  tagged `selenium` in the runner's headless Chrome (with a go2rtc server
  on `localhost:1984` when `go2rtc: true`).

- in a third job (input `image`, default true), builds the app's container
  image the way the platform will and smoke-tests it like the supervisor
  runs it (`builder/app_artifacts.sh`; see [builder/README.md](builder/README.md)).

Inputs: `app_id` (required), `hub_ref` (default `main`), `python-version`
(default `3.12`), `package` (the app's Python package, default `app_id`;
set it when a library already owns that name), `test_module` (default the
package), `sdk_ref` (default
`v0`), `selenium` (default true), `go2rtc` (default false), `image`
(default true), `hub_api` (default 2), `smoke_env` (extra `KEY=VALUE` lines
for the image smoke test), `smoke_settle` (default 5 seconds). Optional
secret `hub_token` if the hub repo is private.

`.github/workflows/app-release.yml` is the matching reusable release
workflow. Call it on pushes to `main`:

```yaml
jobs:
  release:
    uses: blackdiamondhub/bdh-sdk/.github/workflows/app-release.yml@v0
    permissions:
      contents: write
      id-token: write      # build provenance attestation
      attestations: write
```

The first time a `pyproject.toml` version lands on main, the workflow tags
`v<version>` and does the following:

1. builds the wheel;
2. locks the app's third-party dependencies against the `bdh-app-runtime`
   base the catalog will build it on (`bdh-lock.txt`): `hub-api-<N>-beta` for a
   pre-release version, `hub-api-<N>` for a final one (input `runtime_channel`:
   `auto`, `stable` or `beta`). The workflow picks the base and passes it to the
   builder, so this holds whatever `sdk_ref` the builder comes from;
3. builds and smoke-tests the image;
4. attests the assets;
5. publishes a GitHub release with the wheel, sdist, `bdh-lock.txt` and
   `bdh-app.json`.

### Beta releases

A PEP 440 pre-release version (`2.3.0a1`, `2.3.0b1`, `2.3.0rc1`) is a beta:
the workflow publishes it as a GitHub **pre-release**, and the catalog lists
it with `"channel": "beta"`. Only hubs with `channel = "beta"` in their
`site.toml` (Mercer Island) see it; stable hubs ignore it. Write the version in
normalized PEP 440 form (`2.3.0b1`, not `2.3.0-beta1`); the workflow rejects
anything else.

Release flow for a change worth trying first:

1. release `X.Y.ZbN` (bump `pyproject.toml` and merge). The catalog builder
   adds it as a beta and beta hubs auto-update to it;
2. iterate with `X.Y.Zb(N+1)` if needed;
3. promote the beta that proved itself with the catalog's `promote.yml`
   workflow (inputs: app id, version). It opens a catalog PR that flips the
   entry's channel to `stable`, keeping the same image (no rebuild).

App repos build no images and need no secrets. The platform builder in
[bdh-app-catalog](https://github.com/blackdiamondhub/bdh-app-catalog)
turns the release into `ghcr.io/blackdiamondhub/bdh-app-<id>` and opens the
catalog PR. Declare system packages, excluded dependencies and `custom_base`
in `[tool.bdh]`; see [builder/README.md](builder/README.md).
## Development

```
python -m unittest discover -s tests -v
python -m build
```

## Releasing

Bump `version` in `pyproject.toml` and `bdh_sdk/__init__.py` and merge to
`main`. `release.yml` tags `v<version>`, moves the major tag (e.g. `v0`),
and creates a GitHub release with the wheel and sdist attached. If the tag
already exists the workflow does nothing.

A PEP 440 pre-release (`0.61.0b1`) is published as a GitHub pre-release and
does not move the major tag, so apps on `@v0` keep the last stable SDK. To try
it, an app passes `sdk_ref: v0.61.0b1` to `app-ci.yml` / `app-release.yml`
and the runtime base image (bdh-supervisor `runtime/requirements.in`) must
pin the beta wheel. A beta app needing a beta SDK releases from
`app-release.yml` at a commit with the workflow-picked base (this change or
later; `@v0` once a stable SDK carries it): its lock and smoke test then run on
`bdh-app-runtime:hub-api-<N>-beta`, which carries the beta SDK.

## License

MIT
