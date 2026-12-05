from . import app_spec, setup

setup()

from django.core.asgi import get_asgi_application  # noqa: E402

try:
    from channels.routing import ProtocolTypeRouter
except ImportError:  # an image without the runtime extra's channels: HTTP only
    ProtocolTypeRouter = None

from .limits import ConcurrencyLimit  # noqa: E402

# Each HTTP request is a thread; the cap keeps a burst under the pids limit.
http = ConcurrencyLimit(get_asgi_application())

if ProtocolTypeRouter is None:
    application = http
else:
    from . import websocket

    application = ProtocolTypeRouter({
        "http": http,
        "websocket": websocket.application(app_spec()),
    })