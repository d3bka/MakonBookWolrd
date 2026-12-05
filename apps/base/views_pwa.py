"""V125: MakonBook as an app on the phone (PWA) and web push."""
import json

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET, require_POST

from . import push

THEME = "#7438da"
BACKGROUND = "#0f0d17"


@require_GET
@cache_control(max_age=3600, public=True)
def manifest(request):
    data = {
        "name": "MakonBook",
        "short_name": "MakonBook",
        "description": "SAT practice, homework, exams and progress by SATMakon.",
        "id": "/",
        "start_url": "/dashboard/?source=app",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        "theme_color": THEME,
        "background_color": BACKGROUND,
        "icons": [
            {"src": static("assets/img/pwa/icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": static("assets/img/pwa/icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": static("assets/img/pwa/maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "shortcuts": [
            {"name": "Homework", "url": "/homework/"},
            {"name": "Mistakes", "url": "/student/mistakes/"},
            {"name": "Calendar", "url": "/student/calendar/"},
        ],
    }
    return HttpResponse(json.dumps(data), content_type="application/manifest+json")


@require_GET
@cache_control(max_age=0, no_cache=True)
def service_worker(request):
    response = render(request, "pwa/sw.js", {"offline_url": "/offline/"}, content_type="application/javascript")
    response["Service-Worker-Allowed"] = "/"
    return response


@require_GET
def offline(request):
    return render(request, "pwa/offline.html")


@login_required(login_url="/login/")
@require_GET
def push_key(request):
    return JsonResponse({"key": push.keys().public_key,
                         "subscribed": request.user.push_subscriptions.exists()})


@login_required(login_url="/login/")
@require_POST
def push_subscribe(request):
    try:
        data = json.loads(request.body or b"{}")
        push.subscribe(request.user, data, request.META.get("HTTP_USER_AGENT", ""))
    except (ValueError, TypeError):
        return JsonResponse({"ok": False, "error": "Bad subscription."}, status=400)
    return JsonResponse({"ok": True})


@login_required(login_url="/login/")
@require_POST
def push_unsubscribe(request):
    try:
        endpoint = json.loads(request.body or b"{}").get("endpoint", "")
    except ValueError:
        endpoint = ""
    return JsonResponse({"ok": True, "removed": push.unsubscribe(request.user, endpoint)})


@login_required(login_url="/login/")
@require_POST
def push_test(request):
    from django.utils.translation import gettext

    from .i18n import override_for

    with override_for(request.user):
        title, body = gettext("MakonBook notifications are on"), gettext("New homework, results and reminders will appear here.")
    sent = push.send_to_user(request.user, title=title, body=body, url="/dashboard/")
    return JsonResponse({"ok": True, "sent": sent})
