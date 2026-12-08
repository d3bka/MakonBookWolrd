"""V130: Manager -> SAT results -> To fix. V131: all results. V138: precise filters, teachers overview,
editing any result (with its change history), cities (the topics of the results group), Excel."""
from __future__ import annotations

from datetime import date

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count
from django.http import HttpResponse, HttpResponseForbidden, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.sat.roles import is_manager, is_platform_admin

from . import manager as actions
from . import reports
from .models import SatResult, SatResultPost, SatResultTopic
from .notify import outstanding, outstanding_count

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _allowed(user):
    return is_manager(user) or is_platform_admin(user)


def _teachers():
    return get_user_model().objects.filter(groups__name="Teacher", is_active=True).distinct().order_by("first_name", "last_name")


def _date(value):
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


def _page(request, tab, **context):
    return {"tab": tab, "to_fix": outstanding_count(), "staff_workspace_active": "sat-results", **context}


def _xlsx(content, name):
    response = HttpResponse(content, content_type=XLSX)
    response["Content-Disposition"] = f'attachment; filename="{name}-{timezone.localdate():%Y-%m-%d}.xlsx"'
    return response


def _with(get, **changes):
    """The current filters with some changed ("" or None removes one)."""
    params = get.copy()
    for name in ("page", "export"):
        params.pop(name, None)
    for name, value in changes.items():
        if value is None or value == "":
            params.pop(name, None)
        else:
            params[name] = str(value)
    encoded = params.urlencode()
    return f"?{encoded}" if encoded else "?"


def _back(request, default):
    target = str(request.POST.get("next") or request.GET.get("next") or "")
    return target if target.startswith("/manager/sat-results") and "//" not in target else default


def _pick_teacher(data, name, *, allow_keep=False):
    value = str(data.get(name, ""))
    if value == "keep":
        return actions.KEEP if allow_keep else None
    if not value.isdigit():
        return None
    return _teachers().filter(pk=int(value)).first()


def _handle(request):
    data, action, by = request.POST, request.POST.get("action", ""), request.user
    if action.startswith("post_"):
        post = get_object_or_404(SatResultPost, pk=data.get("post"))
        if action == "post_enter":
            actions.enter_post_manually(post, student_name=data.get("student_name", ""), test_date=_date(data.get("test_date")),
                                        reading_writing=data.get("reading_writing"), math=data.get("math"), by=by)
            return "Saved."
        if action == "post_ignore":
            actions.ignore_post(post, by=by)
            return "The photo is set aside."
        raise ValueError("Unknown action.")
    result = get_object_or_404(SatResult, pk=data.get("result"))
    if action == "confirm_date":
        actions.confirm_date(result, by=by)
        return f"{result.test_date:%d.%m.%Y} is now an official SAT date."
    if action == "student":
        actions.assign_student(result, data.get("student", ""), by=by)
        return "Student saved."
    if action == "scores":
        actions.set_scores(result, data.get("reading_writing"), data.get("math"), by=by)
        return "Scores saved."
    if action == "teachers":
        actions.set_teachers(result, math_teacher=_pick_teacher(data, "math_teacher"),
                             english_teacher=_pick_teacher(data, "english_teacher"), by=by)
        return "Teachers saved."
    if action == "no_teacher":
        actions.no_teacher(result, by=by)
        return "Saved: no MakonBook teacher for this SAT."
    if action == "accept":
        actions.accept_as_is(result, by=by)
        return "Marked as complete."
    if action == "discard":
        actions.discard(result, by=by)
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
    aside = SatResultPost.objects.filter(status=SatResultPost.STATUS_NOT_REPORT).order_by("-posted_at", "-id")
    return render(request, "sat_results/manager_fix.html", _page(
        request, "fix",
        results=results,
        posts=list(posts[:100]),
        aside=list(aside[:60]),
        aside_count=aside.count(),
        teachers=_teachers(),
    ))


def _bucket_links(request, filters, summary, mode):
    """Every bucket chip becomes a link that applies it (a second click removes it). The link shows each
    student's best sitting in that range, so the number on the chip is the number of students it opens."""
    names = {"math": ("math_min", "math_max"), "rw": ("rw_min", "rw_max"), "total": ("total_min", "total_max")}
    subjects = {"math": "math", "rw": "english"}
    clear = {"math_min": None, "math_max": None, "rw_min": None, "rw_max": None, "total_min": None, "total_max": None}
    for section, buckets in summary["buckets"].items():
        low_name, high_name = names[section]
        for bucket in buckets:
            active = getattr(filters, low_name) == bucket["low"] and getattr(filters, high_name) == bucket["high"]
            bucket["active"] = active
            if active:
                changes = dict(clear, best=None)
            else:
                changes = dict(clear, best="1", **{low_name: bucket["low"], high_name: bucket["high"]})
                if mode == "teacher" and section in subjects:
                    changes["subject"] = subjects[section]
            bucket["url"] = _with(request.GET, **changes)


@login_required(login_url="/login/")
def manager_sat_results(request):
    """V131: all SAT results, searchable by student or teacher, with the change from the previous sitting.
    V138: every filter of reports.Filters, buckets, sorting, Excel."""
    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    filters = reports.Filters.from_query(request.GET)
    rows, mode, teachers = reports.search(filters)
    if request.GET.get("export") == "xlsx":
        return _xlsx(reports.export_results(rows, mode), "sat-results")
    summary = reports.summary(rows, mode)
    _bucket_links(request, filters, summary, mode)
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    params.pop("export", None)
    subjects = summary.get("subjects", [])
    return render(request, "sat_results/manager_results.html", _page(
        request, "all",
        page=page,
        mode=mode,
        teachers=teachers,
        summary=summary,
        show_math=mode != "teacher" or "math" in subjects,
        show_rw=mode != "teacher" or "english" in subjects,
        filters=filters,
        teacher_options=reports.teacher_options(),
        cities=reports.cities(),
        branches=reports.branches(),
        sat_dates=reports.sat_dates(),
        sorts=reports.SORTS,
        no_city=reports.NO_CITY,
        query_string=params.urlencode(),
        export_url=_with(request.GET, export="xlsx"),
        next_url=request.get_full_path(),
    ))


@login_required(login_url="/login/")
def manager_sat_results_teachers(request):
    """V138: every teacher's SAT results — results, students, average, 800 / 790 / 780+ … holders, gain."""
    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    filters = reports.Filters.from_query(request.GET)
    order = request.GET.get("order", "students")
    order = order if order in reports.OVERVIEW_SORTS else "students"
    lines = reports.teachers_overview(filters, sort=order)
    if request.GET.get("export") == "xlsx":
        # V138: ?t=<key>|<subject> (one or several, ticked in the table): those teachers, each with a sheet of
        # their results; without t: the whole overview.
        chosen = set(request.GET.getlist("t"))
        if chosen:
            picked = [line for line in lines if f"{line['key']}|{line['subject']}" in chosen]
            name = "sat-teacher" if len(picked) == 1 else "sat-teachers-selected"
            return _xlsx(reports.export_teachers(picked, filters, details=True), name)
        return _xlsx(reports.export_teachers(lines), "sat-teachers")
    base = {name: request.GET.get(name, "") for name in ("city", "branch", "sat", "from", "to", "status", "sitting")}
    results_url = reverse("manager_sat_results")
    for line in lines:
        section = "math" if line["subject"] == "math" else "rw"
        line["url"] = results_url + _with(QueryDict(mutable=True), teacher=line["key"], subject=line["subject"], **base)
        line["pick"] = f"{line['key']}|{line['subject']}"
        line["excel_url"] = _with(request.GET, export="xlsx", t=line["pick"])
        for bucket in line["buckets"]:
            bucket["url"] = results_url + _with(
                QueryDict(mutable=True), teacher=line["key"], subject=line["subject"], best="1",
                **{f"{section}_min": bucket["low"], f"{section}_max": bucket["high"]}, **base)
    return render(request, "sat_results/manager_teachers.html", _page(
        request, "teachers",
        lines=lines,
        filters=filters,
        order=order,
        orders=reports.OVERVIEW_SORTS,
        bucket_labels=[label for label, _l, _h in reports.SECTION_BUCKETS],
        cities=reports.cities(),
        branches=reports.branches(),
        sat_dates=reports.sat_dates(),
        no_city=reports.NO_CITY,
        export_url=_with(request.GET, export="xlsx"),
        hidden=[(name, value) for name, value in request.GET.items() if name not in ("export", "t") and value],
    ))


@login_required(login_url="/login/")
def manager_sat_results_compare(request):
    """V138: cities, branches or teachers side by side — average total and how many students reached 1500+."""
    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    filters = reports.Filters.from_query(request.GET)
    by = request.GET.get("by", "city")
    by = by if by in reports.COMPARE_BY else "city"
    order = request.GET.get("order", "average")
    order = order if order in reports.COMPARE_SORTS else "average"
    lines = reports.compare(filters, by=by, sort=order)
    if request.GET.get("export") == "xlsx":
        return _xlsx(reports.export_compare(lines, by), f"sat-by-{by}")
    base = {name: request.GET.get(name, "") for name in ("city", "branch", "sat", "from", "to", "status", "sitting")}
    results_url = reverse("manager_sat_results")
    for line in lines:
        target = {"teacher": line["key"]} if by == "teacher" else {by: line["key"] if line["key"] == reports.NO_CITY else line["name"]}
        line["url"] = results_url + _with(QueryDict(mutable=True), **{**base, **target})
        line["url_1500"] = results_url + _with(QueryDict(mutable=True), **{**base, **target}, best="1", total_min=1500)
    return render(request, "sat_results/manager_compare.html", _page(
        request, "compare",
        lines=lines,
        by=by,
        bys=reports.COMPARE_BY,
        order=order,
        orders=reports.COMPARE_SORTS,
        filters=filters,
        cities=reports.cities(),
        branches=reports.branches(),
        sat_dates=reports.sat_dates(),
        no_city=reports.NO_CITY,
        totals=[label for label, _low in reports.COMPARE_TOTALS],
        export_url=_with(request.GET, export="xlsx"),
    ))


def _month(value, months):
    try:
        year, month = (int(part) for part in str(value or "").split("-")[:2])
        return date(year, month, 1)
    except (TypeError, ValueError):
        return months[0] if months else timezone.localdate().replace(day=1)


@login_required(login_url="/login/")
def manager_sat_results_wall(request):
    """V138: the best results of a month as a picture (PNG) for the website or Telegram."""
    from . import wall

    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    months = reports.months()
    month = _month(request.GET.get("month"), months)
    filters = reports.Filters.from_query(request.GET)
    by = request.GET.get("by", "total") if request.GET.get("by") in ("total", "math", "rw") else "total"
    limit = int(request.GET.get("limit")) if str(request.GET.get("limit", "")).isdigit() else 10
    limit = min(max(limit, 3), 20)
    language = request.GET.get("lang", "en") if request.GET.get("lang") in wall.LANGUAGES else "en"
    rows = reports.wall_rows(filters, month, limit=limit, by=by)
    every = reports.wall_rows(filters, month, limit=10_000, by="total")
    count_1500 = sum(1 for row in every if (row.result.total or 0) >= 1500)
    if request.GET.get("image"):
        teacher = next((t["name"] for t in reports.teacher_options() if t["key"] == filters.teacher), "")
        subtitle = " · ".join(part for part in (
            "" if filters.city == reports.NO_CITY else filters.city,
            "" if filters.branch == reports.NO_CITY else filters.branch, teacher) if part)
        png = wall.render(rows, month=month, subtitle=subtitle, language=language, by=by, count_1500=count_1500)
        response = HttpResponse(png, content_type="image/png")
        if request.GET.get("download"):
            response["Content-Disposition"] = f'attachment; filename="sat-results-{month:%Y-%m}.png"'
        return response
    return render(request, "sat_results/manager_wall.html", _page(
        request, "wall",
        rows=rows,
        month=month,
        months=months,
        filters=filters,
        by=by,
        limit=limit,
        language=language,
        languages=wall.LANGUAGES,
        count_1500=count_1500,
        cities=reports.cities(),
        branches=reports.branches(),
        teacher_options=reports.teacher_options(),
        no_city=reports.NO_CITY,
        image_url=_with(request.GET, image="1", month=f"{month:%Y-%m}"),
        download_url=_with(request.GET, image="1", download="1", month=f"{month:%Y-%m}"),
    ))


@login_required(login_url="/login/")
def manager_sat_results_student(request):
    """V131: one student's SAT sittings, the change between them and the superscore."""
    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    key = request.GET.get("key", "")
    data = reports.history(key)
    if not data["rows"]:
        return redirect("manager_sat_results")
    return render(request, "sat_results/manager_student.html", _page(request, "all", key=key, **data))


@login_required(login_url="/login/")
def manager_sat_results_edit(request, pk):
    """V138: change any result — student, name, date, scores, city, teachers — or remove it. Every change is logged."""
    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    result = get_object_or_404(SatResult.objects.select_related("student", "math_teacher", "english_teacher"), pk=pk)
    if request.method == "POST":
        action, data, by = request.POST.get("action", ""), request.POST, request.user
        try:
            if action == "save":
                result = actions.update_result(
                    result, by=by, student_name=data.get("student_name"), test_date=_date(data.get("test_date")),
                    reading_writing=data.get("reading_writing") or None, math=data.get("math") or None,
                    city=data.get("city", ""), branch=data.get("branch", ""),
                    math_teacher=_pick_teacher(data, "math_teacher", allow_keep=True),
                    english_teacher=_pick_teacher(data, "english_teacher", allow_keep=True),
                )
                messages.success(request, "Saved.")
            elif action == "student":
                result = actions.assign_student(result, data.get("student", ""), by=by)
                messages.success(request, "Student saved.")
            elif action == "no_teacher":
                actions.no_teacher(result, by=by)
                messages.success(request, "Saved: no MakonBook teacher for this SAT.")
            elif action == "confirm_date":
                actions.confirm_date(result, by=by)
                messages.success(request, f"{result.test_date:%d.%m.%Y} is now an official SAT date.")
            elif action == "delete":
                actions.discard(result, by=by)
                messages.success(request, "Removed. The photo is kept, set aside.")
                return redirect(_back(request, reverse("manager_sat_results")))
            else:
                raise ValueError("Unknown action.")
        except ValueError as exc:
            messages.error(request, str(exc))
        return redirect("manager_sat_results_edit", pk=result.pk)
    result.issue_text = [actions.ISSUE_TEXT.get(code, code) for code in result.issues]
    return render(request, "sat_results/manager_edit.html", _page(
        request, "all",
        r=result,
        posts=list(result.posts.order_by("-posted_at")),
        changes=list(result.changes.select_related("user")[:50]),
        suggestions=actions.student_suggestions(result),
        teachers=_teachers(),
        cities=reports.cities(),
        branches=reports.branches(),
        next_url=_back(request, ""),
    ))


@login_required(login_url="/login/")
def manager_sat_results_cities(request):
    """V138: the topics of the results group — the city each one gives its results, and what it holds."""
    from .pipeline import set_topic
    from .tasks import process_sat_result_post

    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    if request.method == "POST":
        topic = get_object_or_404(SatResultTopic, pk=request.POST.get("topic"))
        try:
            with transaction.atomic():
                ids = set_topic(topic, city=request.POST.get("city", ""), kind=request.POST.get("kind", ""))
                transaction.on_commit(lambda: [process_sat_result_post.delay(pk) for pk in ids])
            messages.success(request, "Saved." + (f" {len(ids)} post(s) will be read again." if ids else ""))
        except ValueError as exc:
            messages.error(request, str(exc))
        return redirect("manager_sat_results_cities")
    topics = list(SatResultTopic.objects.all())
    posts = {(row["chat_id"], row["topic_id"]): row["n"] for row in
             SatResultPost.objects.values("chat_id", "topic_id").annotate(n=Count("id"))}
    for topic in topics:
        topic.posts_count = posts.get((topic.chat_id, topic.topic_id), 0)
        topic.results_count = SatResult.objects.filter(
            pk__in=SatResultPost.objects.filter(chat_id=topic.chat_id, topic_id=topic.topic_id).values("result_id")).count()
    return render(request, "sat_results/manager_cities.html", _page(
        request, "cities",
        topics=topics,
        city_counts=list(SatResult.objects.exclude(city="").values("city").annotate(n=Count("id")).order_by("city")),
        without_city=SatResult.objects.filter(city="").count(),
        kinds=SatResultTopic.KIND_CHOICES,
    ))


NOT_AN_EXPORT = "Upload a ZIP of the exported chat folder (it must contain result.json)."


def _export_problem(upload):
    """What is wrong with an uploaded ZIP ("" if it looks like one chat's export); V138.1: a whole-account
    export is refused before it is stored, so private chats never reach the server."""
    import posixpath
    import zipfile

    from .importer import export_problem

    try:
        upload.seek(0)
        with zipfile.ZipFile(upload) as archive:
            names = [name for name in archive.namelist() if posixpath.basename(name) == "result.json"]
            if not names:
                return NOT_AN_EXPORT
            with archive.open(sorted(names, key=len)[0]) as result:
                return export_problem(result.read(4096))
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError):
        return NOT_AN_EXPORT
    finally:
        upload.seek(0)


@login_required(login_url="/login/")
def manager_sat_results_import(request):
    """V132: upload a ZIP of a Telegram Desktop export; the photos are read in the background."""
    from .models import SatResultImport
    from .tasks import import_sat_results_export, remove_import_file

    if not _allowed(request.user):
        return HttpResponseForbidden("Manager access required.")
    if request.method == "POST" and request.POST.get("action") == "delete_file":
        job_id = request.POST.get("job", "")
        job = get_object_or_404(SatResultImport, pk=int(job_id) if job_id.isdigit() else 0)
        if job.status == SatResultImport.STATUS_RUNNING:
            messages.error(request, "This import is still running; its file is deleted when it finishes.")
        elif remove_import_file(job):
            messages.success(request, f"The file {job.original_name} was deleted from the server.")
        else:
            messages.error(request, "There is no file to delete.")
        return redirect("manager_sat_results_import")
    if request.method == "POST":
        upload = request.FILES.get("export")
        problem = NOT_AN_EXPORT if upload is None or not upload.name.lower().endswith(".zip") else _export_problem(upload)
        if problem:
            messages.error(request, problem)
            return redirect("manager_sat_results_import")
        job = SatResultImport.objects.create(file=upload, original_name=upload.name[:255], uploaded_by=request.user)
        transaction.on_commit(lambda: import_sat_results_export.delay(job.pk))
        messages.success(request, "Uploaded. The photos are being read; results appear in a few minutes.")
        return redirect("manager_sat_results_import")
    return render(request, "sat_results/manager_import.html", _page(
        request, "import",
        imports=SatResultImport.objects.select_related("uploaded_by")[:20],
    ))
