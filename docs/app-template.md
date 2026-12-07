# Hub app repo template

## Generate a runnable starter

With the SDK installed (or from its checkout):

```sh
python -m bdh_sdk.scaffold petkit ../bdh-app-petkit --title Petkit
```

The destination must not exist; the generator never merges into an existing
repo. App ids are permanent, lowercase Python package names (underscores,
not hyphens). The starter includes a harmless local example switch, a
shared HTTP/voice service, admin-only control by default, declarative hub
settings/secrets, homepage status, responsive UI, regression tests and
standard CI/beta-release workflows. It is included in the SDK wheel, not
downloaded from an independently drifting template repository.

Its README is the app's acceptance checklist: explicitly review permissions,
device discovery/capabilities, stale/offline states, uncertain actions,
voice confirmation, occupancy, optional platform features and the complete
release-to-catalog path. Run the generated tests before replacing the
example. SDK CI generates and tests both variants, so the starter is
maintained against the runtime rather than merely documented.

### Home / away is optional, not forgotten

Pass `--occupancy` to include the hub's home/away/preparing participation:

```sh
python -m bdh_sdk.scaffold example ../bdh-app-example --title Example --occupancy
```

This registers **both** hooks and a label, selects `lifecycle="always"`,
and adds replay/arrival tests. The example changes only its own local state.
For real devices, acknowledge durably, execute in a background worker,
supersede older work, recover after restart, and report actual completion
or partial failure. See [the occupancy contract](../README.md#home--away--preparing-occupancy).
Do not blindly apply it to every app: pet feeding should continue while
people are away, so Petkit intentionally omits the hooks.

### Voice and admin setup are part of the baseline

Every generated app offers a read-only status tool and an admin-only
confirmed action, routed through the **same operation** as the page. Guest
control is an explicit hub setting and is enforced on both paths. For
physical/irreversible operations, replace verbal-only confirmation with
the SDK's prepare-tool/single-use-draft/screen-confirmation pattern, and
test duplicate and uncertain delivery. Do not retry non-idempotent actions.
On the page, trigger such actions with a
[hold button](../README.md#hold-buttons) (`data-bdh-hold`), not a confirm
dialog, and show the real result (`ok`, `maybe` or `err`) on the button.

Accounts, tokens, region and device selection belong in the hub's admin
settings; the app's normal page is for daily use. The starter declares
`Setting`s rather than drawing a guest-accessible Settings tab. Optional
capabilities such as speakers, push, alerts, screensaver providers or
appliance integration require deliberate choices and minimal grants, not
blanket enabling.

### Connector + UI apps (`--connector`)

An app that talks to its own vendor devices (lights, a feeder) is a
connector that may also have pages:

```sh
python -m bdh_sdk.scaffold lamps ../bdh-app-lamps --title Lamps --connector          # with pages
python -m bdh_sdk.scaffold relay ../bdh-app-relay --title Relay --connector --no-ui  # headless
```

The starter serves `lights/1` from an in-memory example vendor and is split
in two, which `bdh_sdk.lint` enforces:

- `<id>/connector/`: no Django. `client.py` is the only vendor code,
  `worker.py` proposes devices (`ap.register`) and reports them once an
  admin connects them, `execute.py` carries out hub commands (read, refuse,
  `ap.preflight`, one write, report), `reads.py` turns vendor data into the
  contract's values.
- `<id>/ui/` (pages and the homepage tile): reads through `ap.client.state`
  and commands through `ap.client.command` with the page's ticket, the same
  path every other app uses. It may import only `connector.reads`; only
  `apps.py` may start the worker.

Its tests run the connector through the real signed execute endpoint against
`bdh_sdk.testing.FakeAppliances`, including a second attempt that must not
write again and a negative control that fails if `execute` skips
`ap.preflight`. Replace `ExampleLamps` with your vendor client and keep those
tests. Seam rules: [`appliance-seam.md`](appliance-seam.md).

With a pre-release SDK, the generated `ci.yml` pins `sdk_ref` to that
release; remove the pin once `v0` has it.

## Reference layout

Each hub app lives in its own repo under `blackdiamondhub` (e.g.
`bdh-app-wifi`) and is installed into the hub as an ordinary Python package.
The hub finds it through the `blackdiamondhub.plugins` entry point.

Below, `<id>` is the app's permanent plugin id, which is also its Python
package name (e.g. `wifi`).

## Layout

```
bdh-app-<id>/
├── pyproject.toml
├── README.md
├── <id>/
│   ├── __init__.py
│   ├── apps.py
│   ├── plugin.py              # spec = PluginSpec(...)  (no Django imports!)
│   ├── urls.py
│   ├── views.py
│   ├── models.py
│   ├── migrations/
│   │   └── __init__.py
│   ├── templates/<id>/...     # namespaced: templates/<id>/index.html
│   ├── static/<id>/...        # namespaced: static/<id>/hub/icon.svg
│   └── tests/
│       └── __init__.py
└── .github/workflows/ci.yml
```

Templates and static files are namespaced under the app id so they never
collide with the hub's or another app's files.

A headless app (a connector or background worker with no pages) sets
`headless=True` in its spec and keeps only `__init__.py`, `plugin.py` and its
own modules: no `apps.py`, `urls.py`, `views.py`, `models.py`, migrations or
templates. It runs without Django; see "Headless apps" in the SDK README.

Pages extend the hub's `base.html`. The hub navbar already shows the lodge
brand and centres the app's tile title, so pages must not render their own
brand header or a visible page title (use `<h1 class="visually-hidden">`).
Override the navbar title with `{% block navbar_title %}` only if the tile
title doesn't fit; put page controls such as unit toggles in
`{% block navbar_extras %}`.

## pyproject.toml

```toml
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "bdh-app-wifi"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
    "bdh-sdk>=0.1,<1",
]

[project.entry-points."blackdiamondhub.plugins"]
wifi = "wifi.plugin:spec"

[tool.setuptools.packages.find]
include = ["wifi", "wifi.*"]

[tool.setuptools.package-data]
# "**" matches nested directories, so templates/wifi/partials/x.html and
# static/wifi/hub/icon.svg are both included.
wifi = [
    "templates/**/*",
    "static/**/*",
    "migrations/*.py",
]
```

`packages.find` picks up `wifi.migrations` and `wifi.tests` as packages
(they have `__init__.py`); the `package-data` globs pull in the
non-Python files. Check a build with:

```
python -m build --wheel
python -m zipfile -l dist/bdh_app_wifi-0.1.0-py3-none-any.whl
```

`bdh-sdk` is not on PyPI. Install it from GitHub before installing the app,
e.g. `pip install "bdh-sdk @ git+https://github.com/blackdiamondhub/bdh-sdk@v0"`.

## `<id>/plugin.py`

```python
from bdh_sdk import ALL_MODES, PluginSpec, Tile

spec = PluginSpec(
    id="wifi",
    app="wifi",
    urls="wifi.urls",
    tiles=(
        Tile(
            title="Wi-Fi",
            url_name="wifi:index",
            icon="wifi/hub/icon.svg",
            section="lodge",
            modes=ALL_MODES,
        ),
    ),
    status="wifi.homepage.status",
)
```

This module is imported while the hub's settings are being built, so it
must not import Django models or views, `requests`, or the app's
`homepage` module, and must not start threads. Put hook code in other
modules and reference it by dotted path. CI checks this with
`bdh_sdk.testing.assert_plugin_importable("wifi.plugin")`.

Read configuration with `bdh_sdk.settings.app_setting`:

```python
from bdh_sdk.settings import app_setting

SSID = app_setting("wifi", "ssid", legacy=["WIFI_SSID"])
```

## `.github/workflows/ci.yml`

```yaml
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
