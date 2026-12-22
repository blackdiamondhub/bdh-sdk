"""The runtime's ``/_bdh/`` endpoints, without Django.

Each function takes the app's spec (and the parsed JSON body) and returns
``(status, payload)``. The Django views (:mod:`bdh_sdk.runtime.views`) and
the headless server (:mod:`bdh_sdk.runtime.headless`) both answer with them,
so the two serve the hub the same way. The caller has already checked the
hub's signature.
"""
import json
import logging

log = logging.getLogger(__name__)

HOOK_ARGS = ("mode", "shortcut_id", "row_id", "action_id", "capability", "key", "tool_id", "args",
             "state", "request_id", "arrival", "prefs")
FORBIDDEN = (403, {"error": "forbidden"})


def json_body(raw):
    """``raw`` (bytes) as a JSON object, or None."""
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def health(spec):
    return 200, {"ok": True, "app": spec.id}


def hook(spec, body, identity=None):
    """Run a PluginSpec hook for the hub: ``{"hook": ..., <args>}`` -> ``{"result": ...}``.

    ``identity`` is the signed ``X-BDH-Identity`` the caller has already
    verified. Only the ``account`` hooks get it (:func:`account_hook`).
    """
    from .. import hooks
    from ..occupancy import BadRequest, OccupancyError
    from ..tools import ToolError

    if body is None or not isinstance(body.get("hook"), str):
        return 400, {"error": "bad request"}
    if body["hook"] in ACCOUNT_HOOKS:
        return account_hook(spec, body, identity)
    kwargs = {k: body[k] for k in HOOK_ARGS if body.get(k) is not None}
    try:
        result = hooks.run(spec, body["hook"], **kwargs)
    except hooks.HookNotFound:
        return 404, {"error": "no such hook"}
    except ToolError as exc:
        return 422, {"error": "tool_error", "message": str(exc)[:300]}
    except OccupancyError as exc:
        return 422, {"error": "refused", "message": str(exc)[:300]}
    except BadRequest as exc:
        return 400, {"error": "bad request", "message": str(exc)[:300]}
    except Exception:
        log.exception("hook %s failed", body["hook"])
        return 500, {"error": "hook failed"}
    return 200, {"result": result}


ACCOUNT_HOOKS = ("account", "account_accept")
# A signed account_accept deadline is epoch milliseconds: 2001-09-09 up to 5138-11-16.
MIN_DEADLINE_MS = 10 ** 12
MAX_DEADLINE_MS = 10 ** 14


def account_hook(spec, body, identity):
    """The ``account`` / ``account_accept`` hooks: a connector's cloud sign-in.

    Refused (403) before the app is called unless ``identity`` is a signed
    admin with literal ``staff: true`` and a ``uid``. ``account_accept`` also
    needs a known ``action`` (``code`` only with ``mfa_verify``) and a finite
    epoch-ms ``deadline``, else 400. A deadline that has passed by the time
    the request runs here, after any queue, answers outcome ``stale`` with
    reason ``expired`` without calling the app. Nothing
    from the body (a code, a challenge) is ever logged, and a failure is
    logged by exception class only.
    """
    import math
    import time

    from .. import appliances as ap
    from ..hooks import _resolve
    from ..identity import signed_admin, user_for

    name = body["hook"]
    path = getattr(spec, name, None)
    if not path:
        return 404, {"error": "no such hook"}
    if not signed_admin(identity):
        return FORBIDDEN
    cred_rev = body.get("cred_rev")
    if not isinstance(cred_rev, str):
        return 400, {"error": "bad request"}
    user = user_for(identity)
    if name == "account":
        log.info("hook account")
        try:
            state = _resolve(path)(user, cred_rev)
            if not isinstance(state, ap.AccountState):
                raise TypeError("account must return an AccountState")
        except Exception as exc:
            log.warning("hook account failed: %s", type(exc).__name__)
            return 500, {"error": "hook failed"}
        return 200, {"result": state.to_dict()}
    action = body.get("action", "accept")
    if action not in ap.ACCOUNT_ACTIONS:
        return 400, {"error": "bad request"}
    code = body.get("code")
    if (code is not None) != (action == "mfa_verify") or (code is not None and not isinstance(code, str)):
        return 400, {"error": "bad request"}
    challenge = body.get("challenge")
    if not isinstance(challenge, str):
        return 400, {"error": "bad request"}
    deadline = body.get("deadline")
    # The deadline is epoch ms: anything else (a bool, NaN, infinity, seconds) is a bad request.
    # The range check runs before isfinite(): an int too big for a float makes isfinite() raise.
    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not MIN_DEADLINE_MS <= deadline < MAX_DEADLINE_MS or not math.isfinite(deadline)):
        return 400, {"error": "bad request"}
    log.info("hook account_accept action=%s", action)
    # Checked here, on the worker, after any queue: a tap that waited past its deadline isn't run.
    if deadline / 1000.0 <= time.time():
        return 200, {"result": {"outcome": "stale", "reason": "expired"}}
    try:
        result = _resolve(path)(challenge, user, cred_rev, deadline, action=action, code=code)
        if not isinstance(result, ap.AccountResult):
            raise TypeError("account_accept must return an AccountResult")
    except Exception as exc:
        log.warning("hook account_accept action=%s failed: %s", action, type(exc).__name__)
        return 500, {"outcome": "error"}
    return 200, {"result": result.to_dict()}


def push_authorize(spec, request):
    """What the visitor may hear on ``/_bdh/push``: ``{"patterns": [...]}``; 404 without push."""
    from .. import push

    try:
        patterns = push.patterns_for(request, spec.id)
    except Exception:
        log.exception("push authorize failed")
        return 500, {"error": "authorize failed"}
    if patterns is None:
        return 404, {"error": "push not used"}
    return 200, {"patterns": patterns}


def _no_url(name):
    return None


def _setting_extras(s):
    """Wire keys added after 0.65.0b2, only where used, so older rows stay byte-identical.

    A hub that predates ``text`` rejects the type and drops the row (it can't
    be shown or written); it never sees ``max_length`` on a ``str`` row.
    """
    from ..plugins import TEXT

    extras = {}
    if s.type == TEXT:
        extras["max_length"] = s.max_length
        extras["placeholder"] = s.placeholder
    if s.site_facts_note:
        extras["site_facts_note"] = True
    return extras


def describe(spec, url=_no_url):
    """What the hub needs to show this app without importing it.

    ``url(name)`` reverses a URL name (None when it doesn't); a headless app
    has no URLs.
    """
    setting_fields = ("key", "label", "type", "default", "help", "minimum", "maximum", "unit")
    return {
        **spec.manifest(),
        "tiles": [
            {"title": t.title, "url": url(t.url_name), "url_name": t.url_name, "icon": t.icon,
             "icon_on": t.icon_on, "section": t.section, "subtitle": t.subtitle, "order": t.order,
             "modes": sorted(t.modes)}
            for t in spec.tiles
        ],
        "hooks": [h for h in ("status", "shortcuts", "run_shortcut", "run_action", "stay", "card",
                              "tools", "run_tool", "occupancy", "occupancy_status", "account",
                              "account_accept")
                  if getattr(spec, h)],
        "settings": [
            {**{f: getattr(s, f) for f in setting_fields},
             "choices": [list(c) for c in s.options] if not s.choices_from else None,
             "dynamic_choices": bool(s.choices_from),
             **_setting_extras(s)}
            for s in spec.settings
        ],
        "settings_pages": [
            {"title": p.title, "url": url(p.url_name), "subtitle": p.subtitle, "icon": p.icon}
            for p in spec.settings_pages
        ],
        "stat_keys": [list(k) for k in spec.stat_keys],
        "saver_sources": [
            {"key": s.key, "title": s.title, "description": s.description, "kind": s.kind}
            for s in spec.saver_sources
        ],
        # Only for account-enabled plugins, so older manifests stay byte-identical.
        **({"account_settings": list(spec.account_settings)} if spec.account else {}),
    }


def events(body):
    """Events the hub broker relays to this app: ``{"topic", "data", "time"}``."""
    from .. import events as bus

    if body is None or not isinstance(body.get("topic"), str):
        return 400, {"error": "bad request"}
    try:
        bus.deliver(body["topic"], body.get("data"), body.get("time"))
    except ValueError:
        return 400, {"error": "bad topic"}
    return 200, {"ok": True}


def connector(spec):
    """The connector module of this app, or None when the app isn't a connector."""
    from importlib import import_module

    if not spec.connector:
        return None
    return import_module(spec.connector)


def appliances_execute(spec, body):
    """Run one signed hub command attempt (seam S4): ``{"seam", "appliance", "command", "fence"}``.

    Answers 200 with ``accepted``, ``refused`` or ``uncertain``. A 4xx means
    the handler didn't run.
    """
    from .. import appliances as ap
    from . import commands

    try:
        module = connector(spec)
    except Exception:
        log.exception("appliances connector failed to load")
        return 500, {"error": "execute failed"}
    if module is None:
        return 404, {"error": "not a connector"}
    if not callable(getattr(module, "execute", None)):
        return 404, {"error": "this connector takes no commands"}
    try:
        if body is None:
            raise ValueError("body must be a JSON object")
        if body.get("seam") != 1:
            raise ValueError("seam must be 1")
        appliance = ap.ApplianceRef.from_dict(body.get("appliance"))
        command = ap.Command.from_dict(body.get("command"))
        if appliance.key != command.key:
            raise ValueError("the command is for another appliance")
        if appliance.type not in spec.appliance_types and appliance.extends not in spec.appliance_types:
            raise ValueError(f"this connector doesn't serve {appliance.type!r}")
    except (TypeError, ValueError) as exc:
        return 400, {"error": "bad request", "message": str(exc)[:300]}
    fence = commands.check_fence(body.get("fence"))
    if fence is not None:
        return 200, fence
    return 200, commands.execute(module, appliance, command, body["fence"]["binding"])


def appliances_mapping(spec):
    """The connector's ``mapping()`` as a ``MappingSpec`` dict, for the hub's mapping page."""
    from .. import appliances as ap

    try:
        module = connector(spec)
        if module is None:
            return 404, {"error": "not a connector"}
        mapping = module.mapping()
        if not isinstance(mapping, ap.MappingSpec):
            raise TypeError(f"mapping() returned {type(mapping).__name__}, not a MappingSpec")
    except Exception:
        log.exception("appliances mapping failed")
        return 500, {"error": "mapping failed"}
    return 200, mapping.to_dict()


def appliances_decode(spec, body):
    """``{"appliance": ApplianceRef, "snapshot": Snapshot}`` -> the connector's ``Decoded`` dict."""
    from .. import appliances as ap

    try:
        module = connector(spec)
    except Exception:
        log.exception("appliances connector failed to load")
        return 500, {"error": "decode failed"}
    if module is None:
        return 404, {"error": "not a connector"}
    try:
        if body is None:
            raise ValueError("body must be a JSON object")
        appliance = ap.ApplianceRef.from_dict(body.get("appliance"))
        snapshot = ap.Snapshot.from_dict(body.get("snapshot"))
        if appliance.type not in spec.appliance_types:
            raise ValueError(f"this connector doesn't serve {appliance.type!r}")
    except (TypeError, ValueError) as exc:
        return 400, {"error": "bad request", "message": str(exc)[:300]}
    try:
        decoded = module.decode(appliance, snapshot)
        if not isinstance(decoded, ap.Decoded):
            raise TypeError(f"decode() returned {type(decoded).__name__}, not a Decoded")
        decoded.check(appliance.type)
    except Exception:
        log.exception("appliances decode of %s failed", appliance.key)
        return 500, {"error": "decode failed"}
    return 200, decoded.to_dict()


def appliances_translate(spec, body):
    """``{"appliance", "control", "value", "snapshot"}`` -> ``{"commands": [...]}`` or ``{"refused": reason}``.

    The connector's ``translate(appliance, control, value, snapshot)`` says
    which typed device commands (:class:`~bdh_sdk.appliances.ClimateCmd`,
    :class:`~bdh_sdk.appliances.SelectCmd`) set ``control`` to ``value``; the
    hub checks them against the approved mapping and sends them itself. It
    raises ``CommandError("invalid_value" | "not_ready", message)`` to refuse.
    It must not write anywhere: the hub owns the device link.
    """
    from .. import appliances as ap

    try:
        module = connector(spec)
    except Exception:
        log.exception("appliances connector failed to load")
        return 500, {"error": "translate failed"}
    if module is None:
        return 404, {"error": "not a connector"}
    if not callable(getattr(module, "translate", None)):
        return 404, {"error": "this connector takes no commands"}
    try:
        if body is None:
            raise ValueError("body must be a JSON object")
        appliance = ap.ApplianceRef.from_dict(body.get("appliance"))
        snapshot = ap.Snapshot.from_dict(body.get("snapshot"))
        control = body.get("control")
        if not isinstance(control, str) or not control:
            raise ValueError("control must be a name")
        if "value" not in body:
            raise ValueError("translate needs a value")
        if appliance.type not in spec.appliance_types and appliance.extends not in spec.appliance_types:
            raise ValueError(f"this connector doesn't serve {appliance.type!r}")
    except (TypeError, ValueError) as exc:
        return 400, {"error": "bad request", "message": str(exc)[:300]}
    try:
        return 200, ap.translation_to_dict(module.translate(appliance, control, body["value"], snapshot))
    except ap.CommandError as exc:
        if exc.reason in ap.TRANSLATE_REASONS:
            return 200, {"refused": exc.reason, "message": str(exc)[:300]}
        log.warning("appliances translate of %s.%s refused with %r, which translate can't use",
                    appliance.key, control, exc.reason)
        return 500, {"error": "translate failed"}
    except Exception:
        log.exception("appliances translate of %s.%s failed", appliance.key, control)
        return 500, {"error": "translate failed"}
