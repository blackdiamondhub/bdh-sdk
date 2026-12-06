from django.conf import settings
from django.urls import include, path, re_path
from django.views.static import serve

from . import app_spec, views

_spec = app_spec()

urlpatterns = [
    path("_bdh/hook", views.hook, name="bdh_hook"),
    path("_bdh/events", views.events, name="bdh_events"),
    path("_bdh/appliances/decode", views.appliances_decode, name="bdh_appliances_decode"),
    path("_bdh/appliances/execute", views.appliances_execute, name="bdh_appliances_execute"),
    path("_bdh/appliances/translate", views.appliances_translate, name="bdh_appliances_translate"),
    path("_bdh/appliances/mapping", views.appliances_mapping, name="bdh_appliances_mapping"),
    path("_bdh/manifest", views.manifest, name="bdh_manifest"),
    path("_bdh/push/authorize", views.push_authorize, name="bdh_push_authorize"),
    path("hub_settings/app/<str:app_id>/", views.hub_settings_app, name="hub_settings_app"),
    path("hub/api/tts/", views.tts, name="hub_tts"),
    re_path(r"^media/(?P<path>.*)$", serve, {"document_root": settings.MEDIA_ROOT}),
]
if _spec.urls:
    urlpatterns.append(path(_spec.prefix, include(_spec.urls)))
