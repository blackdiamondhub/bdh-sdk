"""Tools: things the hub's assistant can look up or do through an app.

An app declares :class:`Tool` objects with its ``PluginSpec.tools`` hook and
runs them with ``run_tool``. The hub lists them to an assistant (a language
model behind a voice app, say) and checks every call: the tool must be
offered in the session's mode, and its arguments must match ``params``
(:func:`validate_args`) before the app is called.

An app granted the ``tools`` permission can run an assistant session:
:func:`open_session` gets a short-lived token for one conversation,
:func:`list_tools` and :func:`call_tool` use it. The hub, not the app, picks
the session's mode and records every call as an ``assistant/<sid>/...``
event.

A tool may also put one of the app's pages on the screen the conversation is
happening at: return a :class:`ToolResult` with ``show`` (a popup over the
screen, like an alert) or ``open`` (the screen navigates to it). The hub
strips that from what the model sees, checks the session is a live voice
conversation bound to a screen, and answers ``shown``/``opened``.

``Tool(touch=True)`` marks a tool that needs a physical tap on a screen (a
purchase, say). While the hub's "Voice purchases/actions need a tap" setting
is on (the default) voice sessions can't run it: the hub answers
``{"ok": False, "needs_touch": True, ...}``, and the app's way in is another
tool that returns ``ToolResult(..., show="/confirm/<draft>/")``, a popup
whose Confirm button the user taps (an ordinary request to the app).

Nothing here imports Django.
"""
import hashlib
import json
import re
from dataclasses import dataclass, field

from .plugins import ADMIN_ONLY, ALL_MODES, normalize_modes, wire_modes

__all__ = [
    "InvalidArgs", "Tool", "ToolError", "ToolResult", "app_path", "call_tool", "check_params",
    "close_session", "list_tools", "open_session", "split_result", "tool_dict", "tool_name",
    "validate_args",
]

TOOL_ID_RE = re.compile(r"[a-z0-9]+(_[a-z0-9]+)*")
MAX_TOOL_ID = 40
PARAM_NAME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,39}")
# OpenAI's rule for function names.
NAME_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
SEP = "__"
MAX_TITLE = 60
MAX_DESCRIPTION = 300
MAX_PARAMS = 20
MAX_ENUM = 50
TYPES = ("string", "integer", "number", "boolean")
_PROP_KEYS = frozenset({"type", "description", "enum", "minimum", "maximum", "minLength", "maxLength"})
_SCHEMA_KEYS = frozenset({"type", "properties", "required", "additionalProperties"})

# Session kinds an app may open. "voice" sessions are never admin mode unless bound to a signed-in screen.
VOICE = "voice"
KINDS = frozenset({VOICE})
# BrokerError code for a token that is forged, expired or another app's:
# open a new session.
BAD_SESSION = "bad_session"
SESSION_SECONDS = 15 * 60
# The key a ToolResult is sent under; a plain dict result may not use it.
RESERVED = "_bdh"
PAGE_ACTIONS = ("show", "open")
MAX_APP_PATH = 512
# tools.call answers {"ok": False, "needs_touch": True} for a touch tool from voice.
NEEDS_TOUCH = "needs_touch"
TOUCH_ERROR = ("That needs a tap on the screen. Use the tool that shows the confirmation on the screen, "
               "then ask the user to tap Confirm there.")


class InvalidArgs(ValueError):
    """A tool call's arguments don't match the tool's ``params``."""


class ToolError(Exception):
    """Raise from ``run_tool`` with a message the assistant may pass on.

    Other exceptions are reported to the assistant as a bare failure.
    """


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_prop(name, prop):
    if not isinstance(name, str) or not PARAM_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid parameter name {name!r}")
    if not isinstance(prop, dict):
        raise ValueError(f"parameter {name!r} must be a dict")
    extra = set(prop) - _PROP_KEYS
    if extra:
        raise ValueError(f"parameter {name!r} has unsupported keys {sorted(extra)}")
    kind = prop.get("type")
    if kind not in TYPES:
        raise ValueError(f"parameter {name!r} type must be one of {list(TYPES)}")
    out = {"type": kind}
    if "description" in prop:
        if not isinstance(prop["description"], str):
            raise ValueError(f"parameter {name!r} description must be a string")
        out["description"] = prop["description"]
    if "enum" in prop:
        enum = prop["enum"]
        if not isinstance(enum, (list, tuple)) or not 0 < len(enum) <= MAX_ENUM:
            raise ValueError(f"parameter {name!r} enum must be a list of 1-{MAX_ENUM} values")
        for value in enum:
            try:
                _coerce(kind, value)
            except InvalidArgs:
                raise ValueError(f"parameter {name!r} enum value {value!r} isn't a {kind}") from None
        out["enum"] = list(enum)
    for key in ("minimum", "maximum"):
        if key in prop:
            if kind not in ("integer", "number") or not _is_number(prop[key]):
                raise ValueError(f"parameter {name!r} {key} needs a numeric type and value")
            out[key] = prop[key]
    for key in ("minLength", "maxLength"):
        if key in prop:
            value = prop[key]
            if kind != "string" or not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"parameter {name!r} {key} needs a string type and a count")
            out[key] = value
    return out


def check_params(params):
    """``params`` as a normalised JSON-schema object; raises ValueError.

    Only a flat object is supported: properties of type string, integer,
    number or boolean, with optional ``description``, ``enum``,
    ``minimum``/``maximum`` and ``minLength``/``maxLength``. Unknown
    arguments are refused (``additionalProperties`` is always false).
    """
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON-schema object (a dict)")
    extra = set(params) - _SCHEMA_KEYS
    if extra:
        raise ValueError(f"params has unsupported keys {sorted(extra)}")
    if params.get("type", "object") != "object":
        raise ValueError('params type must be "object"')
    if params.get("additionalProperties", False) is not False:
        raise ValueError("params additionalProperties must be false")
    props = params.get("properties") or {}
    if not isinstance(props, dict):
        raise ValueError("params properties must be a dict")
    if len(props) > MAX_PARAMS:
        raise ValueError(f"a tool takes at most {MAX_PARAMS} parameters")
    properties = {name: _check_prop(name, prop) for name, prop in props.items()}
    required = params.get("required") or []
    if (not isinstance(required, (list, tuple)) or len(set(required)) != len(required)
            or any(r not in properties for r in required)):
        raise ValueError("params required must list each declared parameter at most once")
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


@dataclass(frozen=True)
class Tool:
    """Something the assistant can look up or do through the app.

    ``id`` is lowercase letters, digits and single underscores (at most 40
    chars), unique within the app. ``description`` tells the model when to use
    the tool (at most 300 chars); ``params`` is a flat JSON-schema object
    (see :func:`check_params`). ``modes`` are the roles whose assistant
    sessions may use the tool: admin-only unless the app lists others, since
    guests don't sign in.
    ``readonly`` marks a pure lookup; ``confirm`` asks the assistant to
    confirm with the user before running it. ``touch`` marks a tool that
    needs a physical tap (a purchase): voice sessions can't run it while the
    hub's tap setting is on; it implies ``confirm``.
    """

    id: str
    title: str
    description: str
    params: dict = field(default_factory=dict, hash=False)
    modes: frozenset = ADMIN_ONLY
    confirm: bool = False
    readonly: bool = False
    touch: bool = False

    def __post_init__(self):
        if (not isinstance(self.id, str) or len(self.id) > MAX_TOOL_ID
                or not TOOL_ID_RE.fullmatch(self.id)):
            raise ValueError(f"invalid tool id {self.id!r}")
        if not isinstance(self.title, str) or not 0 < len(self.title.strip()) <= MAX_TITLE:
            raise ValueError(f"tool {self.id!r} title must be 1-{MAX_TITLE} chars")
        if not isinstance(self.description, str) or not 0 < len(self.description.strip()) <= MAX_DESCRIPTION:
            raise ValueError(f"tool {self.id!r} description must be 1-{MAX_DESCRIPTION} chars")
        try:
            params = check_params(self.params)
        except ValueError as exc:
            raise ValueError(f"tool {self.id!r}: {exc}") from None
        if isinstance(self.modes, str):
            raise ValueError(f"tool {self.id!r} modes must be a set of modes")
        modes = normalize_modes(self.modes)
        if not modes or not modes <= ALL_MODES:
            raise ValueError(f"tool {self.id!r} modes must be a non-empty subset of {sorted(ALL_MODES)}")
        object.__setattr__(self, "params", params)
        object.__setattr__(self, "modes", modes)
        object.__setattr__(self, "touch", bool(self.touch))
        object.__setattr__(self, "confirm", bool(self.confirm) or self.touch)
        object.__setattr__(self, "readonly", bool(self.readonly))
        if self.touch and self.readonly:
            raise ValueError(f"tool {self.id!r} can't be both readonly and touch")


def tool_dict(tool):
    """``tool`` as the JSON the runtime sends the hub."""
    out = {"id": tool.id, "title": tool.title, "description": tool.description,
           "params": tool.params, "modes": wire_modes(tool.modes), "confirm": tool.confirm,
           "readonly": tool.readonly}
    if tool.touch:
        # Only when set: hubs before 0.54 refuse tools with keys they don't know.
        out["touch"] = True
    return out


def app_path(value):
    """Whether ``value`` is a path inside an app a screen may be sent to.

    Like ``"/confirm/123/?size=l"``: it starts with ``/``, has no dot
    segments (raw or percent-encoded), encoded separators, ``//``,
    backslashes, whitespace, control or non-ASCII characters or fragment,
    is at most 512 characters, and its first segment doesn't start with
    ``_`` (the hub's own routes). The hub puts it under ``/apps/<app>/``.
    """
    from .alerts import _hub_path

    if not isinstance(value, str) or len(value) > MAX_APP_PATH or not _hub_path(value):
        return False
    return not value.split("?", 1)[0][1:].startswith("_")


@dataclass(frozen=True)
class ToolResult:
    """What ``run_tool`` returns to also put a page on the screen.

    ``answer`` is what the model gets (a short string, or a JSON-serialisable
    dict/list). ``show`` is an app path (:func:`app_path`) to pop up over the
    screen the conversation is at, served from the app's ``_bare`` view;
    ``open`` navigates that screen to the app path. At most one of them.

    The hub only acts on it for a live voice conversation bound to a screen,
    once per call, and tells the model whether it did (``shown``/``opened``
    next to ``result``). The page loads as the screen's own user, so the
    app's normal access checks apply.
    """

    answer: object = None
    show: str | None = None
    open: str | None = None

    def __post_init__(self):
        if self.show is not None and self.open is not None:
            raise ValueError("a ToolResult shows or opens one page, not both")
        for action in PAGE_ACTIONS:
            value = getattr(self, action)
            if value is not None and not app_path(value):
                raise ValueError(f"ToolResult {action} must be a path inside the app, like '/confirm/1/'")
        if isinstance(self.answer, ToolResult):
            raise ValueError("a ToolResult's answer can't be another ToolResult")
        if isinstance(self.answer, dict) and RESERVED in self.answer:
            raise ValueError(f"{RESERVED!r} is reserved")

    @property
    def page(self):
        """``("show"|"open", path)`` or None."""
        for action in PAGE_ACTIONS:
            if getattr(self, action) is not None:
                return action, getattr(self, action)
        return None

    def as_dict(self):
        """The JSON the runtime sends the hub."""
        out = {"answer": self.answer}
        if self.page:
            out[self.page[0]] = self.page[1]
        return {RESERVED: out}


def split_result(result):
    """``(answer, page)`` for a ``run_tool`` result as JSON; ``page`` is
    ``("show"|"open", path)`` or None. Raises ValueError for a malformed
    :class:`ToolResult` envelope.
    """
    if isinstance(result, ToolResult):
        return result.answer, result.page
    if not isinstance(result, dict) or RESERVED not in result:
        return result, None
    body = result[RESERVED]
    if len(result) != 1 or not isinstance(body, dict) or not set(body) <= {"answer", *PAGE_ACTIONS}:
        raise ValueError("malformed tool result envelope")
    kw = {k: body[k] for k in PAGE_ACTIONS if k in body}
    parsed = ToolResult(body.get("answer"), **kw)
    return parsed.answer, parsed.page


def _coerce(kind, value):
    if kind == "string" and isinstance(value, str):
        return value
    if kind == "boolean" and isinstance(value, bool):
        return value
    if kind == "integer" and _is_number(value):
        if isinstance(value, int):
            return value
        if value.is_integer():
            return int(value)
    if kind == "number" and _is_number(value):
        return value
    raise InvalidArgs(f"must be a{'n' if kind[0] in 'ai' else ''} {kind}")


def validate_args(tool, args):
    """The cleaned arguments for calling ``tool``; raises :class:`InvalidArgs`.

    ``tool`` is a :class:`Tool` or its ``params`` schema. ``None`` values
    count as absent. Integral floats become ints for integer parameters.
    """
    schema = tool.params if isinstance(tool, Tool) else check_params(tool)
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise InvalidArgs("arguments must be an object")
    props = schema["properties"]
    unknown = sorted(str(k) for k in args if k not in props)
    if unknown:
        raise InvalidArgs(f"unknown argument {unknown[0]!r}")
    cleaned = {}
    for name, value in args.items():
        if value is None:
            continue
        prop = props[name]
        try:
            value = _coerce(prop["type"], value)
        except InvalidArgs as exc:
            raise InvalidArgs(f"{name} {exc}") from None
        if "enum" in prop and value not in prop["enum"]:
            raise InvalidArgs(f"{name} must be one of {', '.join(map(str, prop['enum']))}")
        if "minimum" in prop and value < prop["minimum"]:
            raise InvalidArgs(f"{name} must be at least {prop['minimum']}")
        if "maximum" in prop and value > prop["maximum"]:
            raise InvalidArgs(f"{name} must be at most {prop['maximum']}")
        if "minLength" in prop and len(value) < prop["minLength"]:
            raise InvalidArgs(f"{name} must be at least {prop['minLength']} characters")
        if "maxLength" in prop and len(value) > prop["maxLength"]:
            raise InvalidArgs(f"{name} must be at most {prop['maxLength']} characters")
        cleaned[name] = value
    missing = [r for r in schema["required"] if r not in cleaned]
    if missing:
        raise InvalidArgs(f"missing required argument {missing[0]!r}")
    return cleaned


def tool_name(*parts):
    """A model-safe function name (``^[a-zA-Z0-9_-]{1,64}$``) for ``parts``.

    Parts are joined with ``__``. A name that needed characters replaced, or
    was too long, ends in a short hash of the parts so it stays unique.
    """
    raw = SEP.join(str(p) for p in parts)
    clean = re.sub(r"[^a-zA-Z0-9_-]", "_", raw)
    if clean == raw and NAME_RE.fullmatch(raw):
        return raw
    digest = hashlib.sha1(json.dumps([str(p) for p in parts]).encode()).hexdigest()[:8]
    return f"{clean[:55]}_{digest}"


def open_session(kind=VOICE, display=None, screen=None):
    """Start an assistant session and return its token (valid ~15 minutes).

    ``screen`` is the screen id the hub gave the page the conversation is
    happening at (the kiosk passes it on); with a valid one the session
    follows that screen's sign-in (admin mode for a signed-in admin) and
    tools may ``show``/``open`` pages on it. ``display`` is the screen's IP,
    recorded with every call. Needs the ``tools`` permission. Call
    :func:`close_session` when the conversation ends.
    """
    from . import rpc

    payload = {"kind": kind}
    if display:
        payload["display"] = str(display)
    if screen:
        payload["screen"] = str(screen)
    return rpc.client().call("tools.open", payload)["token"]


def close_session(token):
    """End the session: it can't be used again, and the screen it was bound
    to is told the conversation is over. Safe to call twice."""
    from . import rpc

    rpc.client().call("tools.close", {"token": token})


def list_tools(token):
    """The tools the session may use, as dicts.

    Each has ``name`` (the function name to give the model), ``title``,
    ``description``, ``parameters`` (JSON schema), ``readonly``,
    ``confirm`` and ``touch``. The list can change during a session (a stay starts, an
    app goes away), so ask again rather than caching it for long.
    """
    from . import rpc

    return list(rpc.client().call("tools.list", {"token": token}).get("tools") or [])


def call_tool(token, name, args=None, *, timeout=30.0):
    """Run tool ``name``: ``{"ok": True, "result": ...}`` or ``{"ok": False, "error": str}``.

    A tool that fails, isn't offered, or gets bad arguments answers
    ``ok: false`` with a short reason for the model (plus ``needs_touch``
    for a touch tool the hub won't run by voice); a bad or expired token
    raises :class:`bdh_sdk.rpc.BrokerError`. A tool that put a page on the
    screen adds ``shown: true`` or ``opened: true``.
    """
    from . import rpc

    return rpc.client().call("tools.call", {"token": token, "name": name, "args": args or {}},
                             timeout=timeout)
