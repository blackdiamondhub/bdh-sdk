"""The runtime's own endpoints.

``/_bdh/`` paths are for the hub only: the identity middleware has already
checked the hub's signature over the method, path and body. The answers come
from :mod:`bdh_sdk.runtime.endpoints`, which the headless server uses too.
"""
import logging

from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import endpoints

log = logging.getLogger(__name__)


def _internal(request):
    return getattr(request, "bdh_internal", False)


def _answer(result):
    status, payload = result
    return JsonResponse(payload, status=status)


@csrf_exempt
@require_POST
def hook(request):
    """Run a PluginSpec hook for the hub: ``{"hook": ..., <args>}`` -> ``{"result": ...}``."""
    from . import app_spec

    if not _internal(request):
        return _answer(endpoints.FORBIDDEN)
    return _answer(endpoints.hook(app_spec(), endpoints.json_body(request.body),
                                  getattr(request, "bdh_identity", None)))


@require_GET
def push_authorize(request):
    """What the visitor may hear on ``/_bdh/push``: ``{"patterns": [...]}``.

    The hub asks when a page opens the socket and again now and then, signing
    the visitor's identity like any proxied request. 404 when the app doesn't
    use push.
    """
    from . import app_spec

    if not _internal(request):
        return _answer(endpoints.FORBIDDEN)
    return _answer(endpoints.push_authorize(app_spec(), request))


def _url(name):
    try:
        return reverse(name)
    except NoReverseMatch:
        log.warning("url %r does not reverse", name)
        return None


def describe(spec):
    """What the hub needs to show this app without importing it."""
    return endpoints.describe(spec, _url)


@require_GET
def manifest(request):
    """``describe()`` of this app, for the hub."""
    from . import app_spec

    if not _internal(request):
        return _answer(endpoints.FORBIDDEN)
    return JsonResponse(describe(app_spec()))


@csrf_exempt
@require_POST
def events(request):
    """Events the hub broker relays to this app: ``{"topic", "data", "time"}``."""
    if not _internal(request):
        return _answer(endpoints.FORBIDDEN)
    return _answer(endpoints.events(endpoints.json_body(request.body)))


@require_GET
def appliances_mapping(request):
    """The connector's ``mapping()`` as a ``MappingSpec`` dict, for the hub's mapping page."""
    from . import app_spec

    if not _internal(request):
        return _answer(endpoints.FORBIDDEN)
    return _answer(endpoints.appliances_mapping(app_spec()))


@csrf_exempt
@require_POST
def appliances_decode(request):
    """``{"appliance": ApplianceRef, "snapshot": Snapshot}`` -> the connector's ``Decoded`` dict."""
    from . import app_spec

    if not _internal(request):
        return _answer(endpoints.FORBIDDEN)
    return _answer(endpoints.appliances_decode(app_spec(), endpoints.json_body(request.body)))


@csrf_exempt
@require_POST
def appliances_translate(request):
    """``{"appliance", "control", "value", "snapshot"}`` -> the device commands the hub should send."""
    from . import app_spec

    if not _internal(request):
        return _answer(endpoints.FORBIDDEN)
    return _answer(endpoints.appliances_translate(app_spec(), endpoints.json_body(request.body)))


@csrf_exempt
async def appliances_execute(request):
    """One signed hub command attempt (seam S4), run off the request thread so pages stay responsive."""
    import asyncio

    from . import app_spec, commands

    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)
    if not _internal(request):
        return _answer(endpoints.FORBIDDEN)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(commands.EXECUTOR, endpoints.appliances_execute, app_spec(),
                                        endpoints.json_body(request.body))
    return _answer(result)


@require_GET
def tts(request):
    """``?text=`` spoken by Home Assistant (``chimes.js`` ``say()``)."""
    from .. import ha, speakers

    try:
        audio, content_type = speakers.tts_audio(
            request.GET.get("text", ""), voice=request.GET.get("voice") or None)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    except ha.HAError:
        log.warning("text-to-speech failed", exc_info=True)
        return JsonResponse({"ok": False, "error": "text-to-speech unavailable"}, status=502)
    response = HttpResponse(audio, content_type=content_type)
    response["Cache-Control"] = "private, max-age=86400"
    return response


@require_GET
def hub_settings_app(request, app_id):
    """Back to the hub's settings page for ``app_id``: the shell does the navigating."""
    return render(request, "bdh/navigate.html", {
        "target": {"name": "hub_settings_app", "args": [app_id]},
    })
