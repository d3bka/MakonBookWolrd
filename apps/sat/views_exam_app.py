"""V121: JSON API for the MakonBook desktop exam app, and the teacher's live view of an app session."""
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import exam_app as app
from . import term_exams as svc
from .exam_models import ExamSession
from .roles import is_teacher


def _json(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _guard(view):
    """Only the app (header), with a valid token unless the view is the login."""
    def wrapped(request, *args, **kwargs):
        client = app.app_client(request)
        if not client:
            return JsonResponse({"error": "Open this exam in the MakonBook app."}, status=403)
        request.exam_app_client = client
        if view.__name__ != "api_login":
            header = request.META.get("HTTP_AUTHORIZATION", "")
            user = app.user_from_token(header[7:] if header.startswith("Bearer ") else "")
            if user is None:
                return JsonResponse({"error": "Sign in again."}, status=401)
            request.exam_app_user = user
        try:
            return view(request, *args, **kwargs)
        except app.AppError as exc:
            return JsonResponse({"error": str(exc)}, status=exc.status)
    wrapped.__name__ = view.__name__
    return csrf_exempt(wrapped)


@require_POST
@_guard
def api_login(request):
    data = _json(request)
    user = app.login(request, data.get("username", ""), data.get("password", ""))
    return JsonResponse({"token": app.make_token(user), "name": user.get_full_name() or user.username,
                         "server_time": timezone.now().isoformat()})


@require_GET
@_guard
def api_sessions(request):
    return JsonResponse({"sessions": [app.seat_summary(s) for s in app.open_seats(request.exam_app_user)],
                         "server_time": timezone.now().isoformat()})


@require_POST
@_guard
def api_join(request, session_id):
    data = _json(request)
    return JsonResponse(app.join(request.exam_app_user, session_id, data.get("code", ""), request.exam_app_client))


@require_POST
@_guard
def api_answers(request, session_id):
    return JsonResponse(app.save_answers(request.exam_app_user, session_id, _json(request).get("answers")))


@require_POST
@_guard
def api_event(request, session_id):
    data = _json(request)
    app.record_event(request.exam_app_user, session_id, data.get("kind"), data.get("detail"))
    return JsonResponse({"ok": True})


@require_POST
@_guard
def api_finish(request, session_id):
    app.finish(request.exam_app_user, session_id)
    return JsonResponse({"ok": True})


@require_GET
def api_time(request):
    return JsonResponse({"server_time": timezone.now().isoformat()})


# ------------------------------------------------------------------ the teacher

def _session_for_teacher(request, session_id):
    session = get_object_or_404(ExamSession.objects.select_related("exam"), pk=session_id)
    if not (is_teacher(request.user) or svc._is_manager(request.user)) or not svc.can_open_session(request.user, session):
        return None
    return session


@login_required(login_url="/login/")
@require_POST
def teacher_app_session_control(request, session_id):
    session = _session_for_teacher(request, session_id)
    if session is None:
        return HttpResponseForbidden("Only the teachers of this exam can open it.")
    try:
        if request.POST.get("action") == "close":
            app.close_session(session)
            messages.success(request, "Session closed. Every answer is saved; check the students as usual.")
        else:
            app.open_session(session)
            messages.success(request, f"Session open. Room code: {session.room_code}")
    except svc.ExamError as exc:
        messages.error(request, str(exc))
    return redirect("teacher_exam_sheet_root", session_id=session.pk)


@login_required(login_url="/login/")
@require_GET
def teacher_app_session_live(request, session_id):
    session = _session_for_teacher(request, session_id)
    if session is None:
        return JsonResponse({"error": "forbidden"}, status=403)
    seats = svc.seats_for_sheet(request.user, session)
    rows = app.live_rows(seats)
    counts = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    return JsonResponse({"rows": rows, "counts": counts, "open": session.is_open, "code": session.room_code,
                         "server_time": timezone.now().isoformat()})
