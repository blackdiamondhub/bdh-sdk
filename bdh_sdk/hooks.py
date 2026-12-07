"""Turns an app's hook results into the JSON the hub renders.

The hub used to call ``PluginSpec`` hooks in-process and convert the
dataclasses itself. An app in its own container runs its hooks here
instead, and the runtime returns the JSON over its signed ``/_bdh/hook``
endpoint. :func:`run` is the single entry point.

Image and card URLs are paths on the app's own origin; the hub rewrites
them before showing them.
"""
import inspect
import logging
import re
import time
from datetime import timezone
from importlib import import_module

from .plugins import (
    STATUS_LEVELS, STEPPER_MAX_ACTIONS, STEPPER_TEXT_MAX, INFO, Action, Card, Reading, Shortcut,
    Status, StatusRow, Stay, Stepper,
)
from .provides import (
    BACKGROUNDS, LIVE, MAX_SAVER_IMAGES, SAVER, SAVER_TEXT_MAX, SEASON, STATS, Background,
    SaverImage, SeasonHint, Stat,
)
from .settings import _django_settings

__all__ = ["HOOKS", "HookNotFound", "clean_action", "clean_stepper", "run"]

log = logging.getLogger(__name__)

# Fastest a status may ask the homepage to poll (Status.refresh).
MIN_REFRESH = 2

_SLUG = re.compile(r"[-a-zA-Z0-9_]+")

LEFT = "{left}"


def fmt_left(secs):
    """``4:05`` / ``1:02:03``, rounded up so ``0:00`` only shows once over."""
    secs = max(0, int(-(-secs // 1)))
    h, rest = divmod(secs, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def countdown(key, text, ends_at, now=None):
    """JSON for a ``text`` that may count down to ``ends_at``.

    Always has ``key`` with ``{left}`` filled in for now. With a countdown it
    also has ``<key>_tpl`` and ``ends_at`` so the screen can tick it itself.
    """
    if ends_at is None or LEFT not in text:
        return {key: text}
    now = time.time() if now is None else now
    return {key: text.replace(LEFT, fmt_left(ends_at - now)),
            f"{key}_tpl": text, "ends_at": float(ends_at)}


class HookNotFound(LookupError):
    """The app has no such hook."""


def _resolve(path):
    module_path, _, attr = path.rpartition(".")
    return getattr(import_module(module_path), attr)


def _takes_mode(fn):
    return _takes(fn, "mode")


def _takes(fn, name):
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _image_url(url):
    """``url`` if the screen's browser may load it as an image, else ""."""
    url = str(url or "")
    return url if re.match(r"(https?://|/(?!/))", url) else ""


def _action_dict(a):
    if not isinstance(a, Action):
        raise TypeError(f"status action is {type(a).__name__}")
    return {"id": a.id, "icon": a.icon, "label": a.label, "primary": a.primary,
            "disabled": getattr(a, "disabled", False)}


def clean_action(d):
    """The wire form of one action dict, or None when it breaks a rule.

    ``id`` must be a slug, ``icon`` and ``label`` strs, ``primary`` and
    ``disabled`` real bools when present (never coerced; a missing one is
    False). The hub checks the same rules on what it receives; both suites
    share one table of test vectors (``tests/test_status_wire.py``).
    """
    if not isinstance(d, dict):
        return None
    aid, icon, label = d.get("id"), d.get("icon", ""), d.get("label", "")
    primary, disabled = d.get("primary", False), d.get("disabled", False)
    if not isinstance(aid, str) or not _SLUG.fullmatch(aid):
        return None
    if not isinstance(icon, str) or not isinstance(label, str):
        return None
    if type(primary) is not bool or type(disabled) is not bool:
        return None
    out = {"id": aid, "icon": icon, "label": label, "primary": primary}
    if disabled:
        out["disabled"] = True  # left out when False, so old wire dicts are unchanged
    return out


def clean_stepper(d, row_action_ids):
    """The wire form of a row's stepper dict, or None when it breaks a rule.

    ``down`` and ``up`` must be valid actions with ids distinct from each
    other and from every regular action on the row (``row_action_ids``);
    ``text`` a str of at most :data:`STEPPER_TEXT_MAX` characters; ``icon``
    a str. The row may carry at most :data:`STEPPER_MAX_ACTIONS` regular
    actions. A stepper that fails is dropped; its row is kept.
    """
    if not isinstance(d, dict):
        return None
    ids = list(row_action_ids)
    if len(ids) > STEPPER_MAX_ACTIONS:
        return None
    down, up = clean_action(d.get("down")), clean_action(d.get("up"))
    text, icon = d.get("text"), d.get("icon", "")
    if down is None or up is None or down["id"] == up["id"]:
        return None
    if down["id"] in ids or up["id"] in ids:
        return None
    if not isinstance(text, str) or len(text) > STEPPER_TEXT_MAX or not isinstance(icon, str):
        return None
    return {"down": down, "up": up, "text": text, "icon": icon}


def _actions_value(actions, dropped=None):
    items = []
    for a in actions:
        item = clean_action(_action_dict(a))
        if item is None:
            log.warning("Skipping status action %r: invalid", getattr(a, "id", a))
            if dropped is not None:
                dropped.append(("action", getattr(a, "id", a)))
            continue
        items.append(item)
    return items


def _stepper_dict(s):
    if not isinstance(s, Stepper):
        return None
    try:
        return {"down": _action_dict(s.down), "up": _action_dict(s.up),
                "text": s.text, "icon": s.icon}
    except TypeError:
        return None


def readings_value(readings, what):
    items = []
    for r in readings:
        if not isinstance(r, Reading):
            raise TypeError(f"{what} reading is {type(r).__name__}")
        items.append({"label": r.label, "value": r.value, "unit": r.unit})
    return items


def status_value(result, dropped=None):
    """The wire dict for a status hook's result.

    Invalid rows, actions and steppers are logged and left out; when
    ``dropped`` is a list, each one left out is appended to it
    (``bdh_sdk.testing.status_wire`` uses this to fail loudly).
    """
    if result is None:
        return None
    if isinstance(result, str):
        result = Status(result)
    if not isinstance(result, Status):
        raise TypeError(f"status hook returned {type(result).__name__}")
    level = result.level if result.level in STATUS_LEVELS else INFO
    now = time.time()
    value = {**countdown("text", result.text, result.ends_at, now), "level": level}
    rows = []
    for row in result.rows:
        if not isinstance(row, StatusRow):
            raise TypeError(f"status row is {type(row).__name__}")
        if not isinstance(row.id, str) or not _SLUG.fullmatch(row.id):
            log.warning("Skipping status row with invalid id %r", row.id)
            if dropped is not None:
                dropped.append(("row", row.id))
            continue
        item = {
            "id": row.id,
            "title": row.title,
            **countdown("detail", row.detail, row.ends_at, now),
            "image": _image_url(row.image),
            "dimmed": bool(row.dimmed),
            "actions": _actions_value(row.actions, dropped),
        }
        raw = getattr(row, "stepper", None)
        if raw is not None:
            stepper = clean_stepper(_stepper_dict(raw), [a["id"] for a in item["actions"]])
            if stepper is None:
                log.warning("Skipping invalid stepper on status row %r", row.id)
                if dropped is not None:
                    dropped.append(("stepper", row.id))
            else:
                item["stepper"] = stepper
        rows.append(item)
    actions = _actions_value(result.actions, dropped)
    readings = readings_value(result.readings, "status")
    if rows:
        value["rows"] = rows
    if actions:
        value["actions"] = actions
    if readings:
        value["readings"] = readings
    if result.refresh:
        value["refresh"] = max(MIN_REFRESH, int(result.refresh))
    if getattr(result, "fresh", True) is not True:
        value["fresh"] = False
    return value


def shortcuts_value(result):
    items = []
    for sc in result or ():
        if not isinstance(sc, Shortcut):
            raise TypeError(f"shortcuts hook returned {type(sc).__name__}")
        if not _SLUG.fullmatch(sc.id):
            log.warning("Skipping shortcut with invalid id %r", sc.id)
            continue
        items.append({"id": sc.id, "title": sc.title, "icon": sc.icon,
                      "order": sc.order, "modes": sorted(sc.modes)})
    return items


def stay_value(result):
    if result is None:
        return None
    if not isinstance(result, Stay):
        raise TypeError(f"stay hook returned {type(result).__name__}")
    out = {"guest": result.guest, "arrival": result.arrival,
           "checkout": result.checkout, "admin": bool(result.admin)}
    if result.id:
        out["id"] = stay_id(result.id)
    return out


def stay_id(value):
    """A :class:`Stay` id checked for the hub: a non-empty string up to 64 characters."""
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise ValueError("Stay.id must be a string of 1 to 64 characters")
    return value


def card_value(result):
    if result is None:
        return None
    if not isinstance(result, Card):
        raise TypeError(f"card hook returned {type(result).__name__}")
    url = None
    if result.url_name and _django_settings() is None:
        # A headless app has no pages to link to.
        log.warning("Card links to URL name %r but the app has no URLs", result.url_name)
    elif result.url_name:
        from django.urls import NoReverseMatch, reverse
        try:
            url = reverse(result.url_name)
        except NoReverseMatch:
            log.warning("Card links to unknown URL name %r", result.url_name)
    return {
        "title": result.title,
        "detail": result.detail,
        "readings": readings_value(result.readings, "card"),
        "alerts": [str(a) for a in result.alerts],
        "url": url,
        "level": result.level if result.level in STATUS_LEVELS else INFO,
    }


def _iso(when):
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def stats_value(allowed, result):
    out = {}
    for stat in list(result or ()):
        if not isinstance(stat, Stat):
            raise TypeError(f"stats provider returned {type(stat).__name__}")
        if stat.key not in allowed:
            log.warning("Skipping undeclared stat %r", stat.key)
            continue
        if stat.key in out:
            continue
        item = {"label": stat.label, "order": stat.order}
        if stat.time is not None:
            item["time"] = _iso(stat.time)
        else:
            item["value"] = str(stat.value)
        out[stat.key] = item
    return out


def backgrounds_value(result):
    out, seen = [], set()
    for bg in list(result or ()):
        if not isinstance(bg, Background):
            raise TypeError(f"backgrounds provider returned {type(bg).__name__}")
        if bg.id in seen or not bg.image_url:
            continue
        seen.add(bg.id)
        out.append({"id": bg.id, "label": bg.label, "url": bg.image_url,
                    "refresh_seconds": bg.refresh_seconds, "live": bg.live})
    return out


def saver_value(sources, result):
    """Validated pictures for the declared ``sources`` (:class:`SaverSource`)."""
    kinds = {src.key: src.kind for src in sources}
    out, seen, counts = [], set(), {}
    for img in list(result or ()):
        if not isinstance(img, SaverImage):
            raise TypeError(f"saver provider returned {type(img).__name__}")
        kind = kinds.get(img.source)
        if kind is None:
            log.warning("Skipping saver image for undeclared source %r", img.source)
            continue
        if kind == LIVE and img.refresh_seconds is None:
            log.warning("Skipping live saver image %r without refresh_seconds", img.id)
            continue
        if (img.source, img.id) in seen or len(img.id) > SAVER_TEXT_MAX:
            continue
        if counts.get(img.source, 0) >= MAX_SAVER_IMAGES:
            continue
        seen.add((img.source, img.id))
        counts[img.source] = counts.get(img.source, 0) + 1
        item = {"source": img.source, "id": img.id, "url": img.image_url,
                "label": img.label[:SAVER_TEXT_MAX], "caption": img.caption[:SAVER_TEXT_MAX]}
        if kind == LIVE:
            item["refresh_seconds"] = img.refresh_seconds
        out.append(item)
    return out


def season_value(result):
    if result is None:
        return None
    if not isinstance(result, SeasonHint):
        raise TypeError(f"season provider returned {type(result).__name__}")
    value = {"season": result.season, "reason": result.reason}
    if result.opens_on is not None:
        value["opens_on"] = result.opens_on.isoformat()
    return value


def _message(result):
    return None if result is None else str(result)


HOOKS = ("status", "shortcuts", "stay", "card", "run_shortcut", "run_action",
         "provide", "setting_options", "tools", "run_tool", "occupancy", "occupancy_status")


def tools_value(result):
    from .tools import Tool, tool_dict

    items, seen = [], set()
    for tool in result or ():
        if not isinstance(tool, Tool):
            raise TypeError(f"tools hook returned {type(tool).__name__}")
        if tool.id in seen:
            log.warning("Skipping duplicate tool id %r", tool.id)
            continue
        seen.add(tool.id)
        items.append(tool_dict(tool))
    return items


def tool_result(result):
    """``result`` as JSON for the model; raises TypeError if it can't be.

    A :class:`bdh_sdk.tools.ToolResult` becomes its ``_bdh`` envelope (the
    hub takes it apart); a plain dict may not use that key.
    """
    import json

    from .tools import RESERVED, ToolResult

    if isinstance(result, ToolResult):
        return {RESERVED: {**result.as_dict()[RESERVED], "answer": tool_result(result.answer)}}
    if result is None or isinstance(result, str):
        return result
    if isinstance(result, dict) and RESERVED in result:
        raise TypeError(f"run_tool result key {RESERVED!r} is reserved: return a ToolResult")
    try:
        return json.loads(json.dumps(result))
    except (TypeError, ValueError):
        raise TypeError(f"run_tool returned {type(result).__name__}, not JSON") from None


def run(spec, hook, *, mode=None, shortcut_id=None, row_id="", action_id=None,
        capability=None, key=None, tool_id=None, args=None, state=None, request_id=None,
        arrival=None, prefs=None):
    """Run ``spec``'s ``hook`` and return its JSON-ready result.

    Raises :class:`HookNotFound` when the app doesn't have it; anything the
    app raises propagates.
    """
    if hook == "occupancy":
        from . import occupancy

        if not spec.occupancy:
            raise HookNotFound(hook)
        occupancy.check_request(state, request_id)
        fn = _resolve(spec.occupancy)
        fn(state, request_id, arrival=occupancy.parse_arrival(arrival))
        return None
    if hook == "occupancy_status":
        from . import occupancy

        if not spec.occupancy_status:
            raise HookNotFound(hook)
        return occupancy.status_value(_resolve(spec.occupancy_status)())
    if hook in ("status", "shortcuts", "stay", "card", "tools"):
        path = getattr(spec, hook)
        if not path:
            raise HookNotFound(hook)
        fn = _resolve(path)
        result = fn(mode=mode) if mode and _takes_mode(fn) else fn()
        return {"status": status_value, "shortcuts": shortcuts_value,
                "stay": stay_value, "card": card_value, "tools": tools_value}[hook](result)
    if hook == "run_tool":
        if not spec.run_tool:
            raise HookNotFound(hook)
        fn = _resolve(spec.run_tool)
        args = dict(args or {})
        kwargs = {}
        if _takes_mode(fn):
            kwargs["mode"] = mode
        # Household preferences only reach a hook that asks for them (bdh_sdk.prefs).
        if prefs is not None and _takes(fn, "prefs"):
            kwargs["prefs"] = prefs
        return tool_result(fn(tool_id, args, **kwargs))
    if hook == "run_shortcut":
        if not spec.run_shortcut:
            raise HookNotFound(hook)
        return _message(_resolve(spec.run_shortcut)(shortcut_id))
    if hook == "run_action":
        if not spec.run_action:
            raise HookNotFound(hook)
        fn = _resolve(spec.run_action)
        if _takes_mode(fn):
            return _message(fn(row_id, action_id, mode=mode))
        return _message(fn(row_id, action_id))
    if hook == "provide":
        path = spec.provides.get(capability)
        if not path:
            raise HookNotFound(f"provide:{capability}")
        result = _resolve(path)()
        if capability == STATS:
            return stats_value({k for k, _label in spec.stat_keys}, result)
        if capability == BACKGROUNDS:
            return backgrounds_value(result)
        if capability == SEASON:
            return season_value(result)
        if capability == SAVER:
            return saver_value(spec.saver_sources, result)
        raise HookNotFound(f"provide:{capability}")
    if hook == "setting_options":
        setting = next((s for s in spec.settings if s.key == key), None)
        if setting is None:
            raise HookNotFound(f"setting:{key}")
        return [[value, label] for value, label in setting.options]
    raise HookNotFound(hook)
