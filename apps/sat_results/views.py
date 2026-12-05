"""V130: Manager -> SAT results -> To fix."""
from __future__ import annotations

from datetime import date

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render

from apps.sat.roles import is_manager, is_platform_admin

from . import manager as actions
from . import reports
from .models import SatResult, SatResultPost
from .notify import outstanding, outstanding_count


def _allowed(user):
    return is_manager(user) or is_platform_admin(user)


def _teachers():
    return get_user_model().objects.filter(groups__name="Teacher", is_active=True).distinct().order_by("first_name", "last_name")


def _date(value):
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


def _handle(request):
    data, action = request.POST, request.POST.get("action", "")
    if action.startswith("post_"):
        post = get_object_or_404(SatResultPost, pk=data.get("post"))
        if action == "post_enter":
            actions.enter_post_manually(post, student_name=data.get("student_name", ""), test_date=_date(data.get("test_date")),
                                        reading_writing=data.get("reading_writing"), math=data.get("math"))
            return "Saved."
        if action == "post_ignore":
            actions.ignore_post(post)
            return "The photo is set aside."
        raise ValueError("Unknown action.")
    result = get_object_or_404(SatResult, pk=data.get("result"))
    if action == "confirm_date":
        actions.confirm_date(result)
        return f"{result.test_date:%d.%m.%Y} is now an official SAT date."
    if action == "student":
        actions.assign_student(result, data.get("student", ""))
        return "Student saved."
    if action == "scores":
        actions.set_scores(result, data.get("reading_writing"), data.get("math"))
        return "Scores saved."
    if action == "teachers":
        teachers = {t.pk: t for t in _teachers()}

        def pick(name):
            value = str(data.get(name, ""))
            return teachers.get(int(value)) if value.isdigit() else None

        actions.set_teachers(result, math_teacher=pick("math_teacher"), english_teacher=pick("english_teacher"))
        return "Teachers saved."
    if action == "accept":
        actions.accept_as_is(result)
        return "Marked as complete."
    if action == "discard":
        actions.discard(result)
        return "Removed."
    raise ValueError("Unknown action.")


@login_required(login_url="/login/")
def manager_sat_results_fix(request):
    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    if request.method == "POST":
        try:
            messages.success(request, _handle(request))
        except ValueError as exc:
            messages.error(request, str(exc))
        return redirect("manager_sat_results_fix")
    results, posts = outstanding()
    results = list(results.select_related("student", "math_teacher", "english_teacher").prefetch_related("posts")[:100])
    for result in results:
        result.issue_text = [actions.ISSUE_TEXT.get(code, code) for code in result.issues]
        result.photo = next((p for p in result.posts.all() if p.image), None)
        if set(result.issues) & set(actions.STUDENT_ISSUES):
            result.suggestions = actions.student_suggestions(result)
    return render(request, "sat_results/manager_fix.html", {
        "results": results,
        "posts": list(posts[:100]),
        "to_fix": outstanding_count(),
        "teachers": _teachers(),
        "staff_workspace_active": "sat-results",
    })


@login_required(login_url="/login/")
def manager_sat_results(request):
    """V131: all SAT results, searchable by student or teacher, with the change from the previous sitting."""
    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "complete")
    min_total = request.GET.get("min_total", "")
    filters = {
        "query": query,
        "date_from": reports.parse_date(request.GET.get("from")),
        "date_to": reports.parse_date(request.GET.get("to")),
        "min_total": int(min_total) if min_total.isdigit() else None,
        "status": status,
    }
    rows, mode, teachers = reports.search(**filters)
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "sat_results/manager_results.html", {
        "page": page,
        "mode": mode,
        "teachers": teachers,
        "summary": reports.summary(rows, mode),
        "filters": filters,
        "min_total": min_total,
        "query_string": params.urlencode(),
        "to_fix": outstanding_count(),
        "staff_workspace_active": "sat-results",
    })


@login_required(login_url="/login/")
def manager_sat_results_student(request):
    """V131: one student's SAT sittings, the change between them and the superscore."""
    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    key = request.GET.get("key", "")
    data = reports.history(key)
    if not data["rows"]:
        return redirect("manager_sat_results")
    return render(request, "sat_results/manager_student.html", {**data, "staff_workspace_active": "sat-results"})


def _zip_has_export(upload):
    import posixpath
    import zipfile

    try:
        upload.seek(0)
        with zipfile.ZipFile(upload) as archive:
            return any(posixpath.basename(name) == "result.json" for name in archive.namelist())
    except zipfile.BadZipFile:
        return False
    finally:
        upload.seek(0)


@login_required(login_url="/login/")
def manager_sat_results_import(request):
    """V132: upload a ZIP of a Telegram Desktop export; the photos are read in the background."""
    from django.db import transaction

    from .models import SatResultImport
    from .tasks import import_sat_results_export

    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    if request.method == "POST":
        upload = request.FILES.get("export")
        if upload is None or not upload.name.lower().endswith(".zip") or not _zip_has_export(upload):
            messages.error(request, "Upload a ZIP of the exported chat folder (it must contain result.json).")
            return redirect("manager_sat_results_import")
        job = SatResultImport.objects.create(file=upload, original_name=upload.name[:255], uploaded_by=request.user)
        transaction.on_commit(lambda: import_sat_results_export.delay(job.pk))
        messages.success(request, "Uploaded. The photos are being read; results appear in a few minutes.")
        return redirect("manager_sat_results_import")
    return render(request, "sat_results/manager_import.html", {
        "imports": SatResultImport.objects.select_related("uploaded_by")[:20],
        "to_fix": outstanding_count(),
        "staff_workspace_active": "sat-results",
    })
