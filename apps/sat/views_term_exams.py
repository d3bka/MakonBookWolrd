"""V117: Mid-term / Final exams — manager setup, teacher overview, the student's Exams page."""
import json
from datetime import datetime

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db.models import Count, Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from . import term_exams as svc
from .exam_models import SUBJECT_CHOICES, ExamSeat, ExamSession, TermExam, current_academic_year
from .models import Classroom, Test
from .roles import is_manager, is_platform_admin, is_teacher
from .student_workspace import should_use_student_workspace, student_workspace_context


def _manager(user):
    return is_manager(user) or is_platform_admin(user)


def _int(value):
    value = (value or "").strip()
    return int(value) if value.isdecimal() else None


def _session_rows(sessions):
    rows = []
    for session in sessions:
        counts = session.seats.aggregate(
            total=Count("pk"), entered=Count("pk", filter=~Q(answers={})),
            pending=Count("pk", filter=Q(status=ExamSeat.STATUS_PENDING)),
        )
        rows.append({"session": session, **counts})
    return rows


# ------------------------------------------------------------------ manager

@login_required(login_url="/login/")
def manager_exams(request):
    if not _manager(request.user):
        return HttpResponseForbidden("Manager access required.")
    classrooms = list(Classroom.objects.filter(is_active=True).select_related("teacher").order_by("name"))
    if request.method == "POST":
        try:
            exam = svc.create_exam(
                kind=request.POST.get("kind", ""), academic_year=request.POST.get("academic_year") or current_academic_year(),
                title=request.POST.get("title", ""),
                classrooms=[c for c in classrooms if str(c.pk) in request.POST.getlist("classrooms")],
                created_by=request.user,
            )
        except svc.ExamError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f"{exam.display_title} created. Now add a session for each subject.")
            return redirect("manager_exam_detail_root", exam_id=exam.pk)
    exams = TermExam.objects.prefetch_related("classrooms").annotate(
        session_count=Count("sessions", distinct=True),
    ).order_by("-created_at")[:100]
    return render(request, "sat/term_exams/manager_list.html", {
        "open_appeals": svc.appeals_for(request.user).filter(status="open").count(),
        "exams": exams,
        "classrooms": classrooms,
        "kinds": TermExam.KIND_CHOICES,
        "default_year": current_academic_year(),
    })


def _parse_start(request):
    try:
        day = datetime.strptime(request.POST.get("date", ""), "%Y-%m-%d").date()
        moment = datetime.strptime(request.POST.get("time", ""), "%H:%M").time()
    except ValueError:
        raise svc.ExamError("Enter the date and the time of the session.")
    return timezone.make_aware(datetime.combine(day, moment), timezone.get_current_timezone())


@login_required(login_url="/login/")
def manager_exam_detail(request, exam_id):
    if not _manager(request.user):
        return HttpResponseForbidden("Manager access required.")
    exam = get_object_or_404(TermExam.objects.prefetch_related("classrooms"), pk=exam_id)
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            if action == "add_session":
                test = Test.objects.filter(pk=request.POST.get("test", ""), test_type=Test.TYPE_EXAM).first()
                if test is None:
                    raise svc.ExamError("Choose an exam test variant.")
                duration = _int(request.POST.get("duration")) or 0
                if not 10 <= duration <= 300:
                    raise svc.ExamError("Duration must be 10–300 minutes.")
                teacher = User.objects.filter(pk=_int(request.POST.get("teacher")), is_active=True).first()
                session = svc.create_session(
                    exam, subject=request.POST.get("subject", ""), test=test, starts_at=_parse_start(request),
                    duration_minutes=duration, room=request.POST.get("room", ""), teacher=teacher,
                    is_retake=request.POST.get("is_retake") == "1",
                    mode=request.POST.get("mode", ExamSession.MODE_PAPER),
                )
                messages.success(request, f"Session added: {session.get_subject_display()}"
                                          f"{' retake' if session.is_retake else ''}, {session.seats.count()} students.")
            elif action == "delete_session":
                svc.delete_session(get_object_or_404(ExamSession, pk=_int(request.POST.get("session")), exam=exam))
                messages.success(request, "Session deleted.")
            elif action == "refresh_seats":
                session = get_object_or_404(ExamSession, pk=_int(request.POST.get("session")), exam=exam, is_retake=False)
                added = svc.fill_main_seats(session)
                messages.success(request, f"{added} new student{'s' if added != 1 else ''} added from the classes.")
            elif action == "add_retake_students":
                session = get_object_or_404(ExamSession, pk=_int(request.POST.get("session")), exam=exam, is_retake=True)
                added = svc.add_retake_students(session, request.POST.getlist("students"))
                messages.success(request, f"{added} student{'s' if added != 1 else ''} added to the retake.")
            elif action == "mark_exam_test":
                test = get_object_or_404(Test, pk=request.POST.get("test", ""))
                svc.mark_as_exam(test)
                messages.success(request, f"{test.name} is now an exam variant: hidden from students and out of Practice.")
            elif action == "publish_now":
                session = get_object_or_404(ExamSession, pk=_int(request.POST.get("session")), exam=exam)
                result = svc.publish(session, request.user)
                messages.success(request, f"Published: {result['grades']} grade{'s' if result['grades'] != 1 else ''} written, "
                                          "students got a notice and an e-mail.")
            elif action == "schedule_publish":
                session = get_object_or_404(ExamSession, pk=_int(request.POST.get("session")), exam=exam)
                when = _parse_start(request)
                svc.schedule_publish(session, when)
                messages.success(request, f"Results will be published on {timezone.localtime(when):%d.%m %H:%M}"
                                          " (once every student is checked).")
            elif action == "cancel_schedule":
                ExamSession.objects.filter(pk=_int(request.POST.get("session")), exam=exam, published_at__isnull=True).update(publish_at=None)
                messages.success(request, "Scheduled publication cancelled.")
            elif action == "update_classes":
                ids = request.POST.getlist("classrooms")
                classes = list(Classroom.objects.filter(pk__in=[i for i in ids if i.isdecimal()]))
                if not classes:
                    raise svc.ExamError("Choose at least one class.")
                exam.classrooms.set(classes)
                messages.success(request, "Classes updated. Use “Add new students” on a session to give them seats.")
        except svc.ExamError as exc:
            messages.error(request, str(exc))
        return redirect("manager_exam_detail_root", exam_id=exam.pk)

    sessions = list(exam.sessions.select_related("test", "teacher").order_by("subject", "is_retake", "starts_at"))
    students = svc.exam_students(exam)
    seated = {}
    for seat in ExamSeat.objects.filter(session__exam=exam).values("student_id", "session__subject", "status"):
        seated.setdefault((seat["student_id"], seat["session__subject"]), []).append(seat["status"])
    # Students marked absent or late in the main session come first and are pre-ticked.
    retake_candidates = {}
    for subject, _ in SUBJECT_CHOICES:
        rows = []
        for student, classroom in students:
            statuses = seated.get((student.pk, subject), [])
            missed = next((s for s in statuses if s in (ExamSeat.STATUS_ABSENT, ExamSeat.STATUS_LATE)), "")
            rows.append({"student": student, "classroom": classroom, "missed": missed})
        rows.sort(key=lambda r: (not r["missed"], (r["student"].get_full_name() or r["student"].username).casefold()))
        retake_candidates[subject] = rows
    tests = svc.exam_tests()
    used = dict(ExamSession.objects.exclude(exam=exam).values_list("test_id", "exam_id"))
    session_rows = _session_rows(sessions)
    for row in session_rows:
        row["retake_rows"] = retake_candidates.get(row["session"].subject, []) if row["session"].is_retake else []
        row["ready"], row["not_ready"] = svc.readiness(row["session"])
    return render(request, "sat/term_exams/manager_detail.html", {
        "exam": exam,
        "session_rows": session_rows,
        "students": students,
        "exam_tests": [t for t in tests if t.pk not in used],
        "convertible_tests": svc.convertible_tests(),
        "teachers": svc.staff_teachers(),
        "subjects": SUBJECT_CHOICES,
        "all_classrooms": Classroom.objects.filter(Q(is_active=True) | Q(term_exams=exam)).distinct().order_by("name"),
        "exam_classroom_ids": {c.pk for c in exam.classrooms.all()},
        "rooms": sorted({r for r in ExamSession.objects.exclude(room="").values_list("room", flat=True)}),
        "today": timezone.localdate(),
    })


# ------------------------------------------------------------------ teacher

@login_required(login_url="/login/")
def teacher_exams(request):
    if not (is_teacher(request.user) or _manager(request.user)):
        return HttpResponseForbidden("Teacher access required.")
    sessions = list(svc.sessions_for_teacher(request.user)[:100])
    return render(request, "sat/term_exams/teacher_list.html", {
        "open_appeals": svc.appeals_for(request.user).filter(status="open").count(),
        "session_rows": _session_rows(sessions),
        "now": timezone.now(),
    })


# ------------------------------------------------------------------ student

@login_required(login_url="/login/")
def student_exams(request):
    if not should_use_student_workspace(request.user):
        return redirect("student_dashboard_root")
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            if action == "send_code":
                email = svc.send_email_code(request, request.POST.get("email", ""))
                messages.success(request, f"We sent a 6-digit code to {email}. Enter it below.")
            elif action == "confirm_code":
                email = svc.confirm_email_code(request, request.POST.get("code", ""))
                messages.success(request, f"E-mail confirmed: {email}. Exam results will come there.")
        except svc.ExamError as exc:
            messages.error(request, str(exc))
        except Exception:  # noqa: BLE001 - the mail server did not take the message
            messages.error(request, "We could not send the e-mail right now. Try again in a few minutes.")
        return redirect("student_exams_root")
    now = timezone.now()
    upcoming, past = [], []
    for seat in svc.seats_for_student(request.user):
        seat.state = svc.student_result_state(seat, now)
        (upcoming if seat.state in ("upcoming", "in_progress") else past).append(seat)
    past.reverse()
    context = student_workspace_context(request.user, active="exams")
    state, email = svc.email_state(request.user)
    pending = request.session.get("exam_email_code") or {}
    context.update({"exam_app_url": settings.MAKONBOOK_EXAM_APP_URL,
                    "exam_needs_app": any(seat.session.is_app for seat in upcoming),
                    "exam_upcoming": upcoming, "exam_past": past, "email_state": state, "email_value": email,
                    "email_code_sent_to": pending.get("email", "")})
    return render(request, "sat/term_exams/student_exams.html", context)


# ------------------------------------------------------------------ V118: the answer sheet

@login_required(login_url="/login/")
def exam_sheet(request, session_id):
    session = get_object_or_404(ExamSession.objects.select_related("exam", "test", "teacher"), pk=session_id)
    if not (is_teacher(request.user) or _manager(request.user)) or not svc.can_open_session(request.user, session):
        return HttpResponseForbidden("Only the teachers of this exam's classes can open the sheet.")
    seats = svc.seats_for_sheet(request.user, session)
    class_filter = _int(request.GET.get("classroom") or request.POST.get("classroom_filter"))
    classes = sorted({seat.classroom for seat in seats}, key=lambda c: c.name.casefold())
    if class_filter:
        seats = [seat for seat in seats if seat.classroom_id == class_filter]
    back = request.path + (f"?classroom={class_filter}" if class_filter else "")

    if request.method == "POST":
        try:
            if request.POST.get("action") == "check_entered":
                count = svc.mark_entered_as_checked(session, request.user, seats)
                messages.success(request, f"{count} student{'s' if count != 1 else ''} marked as checked.")
            else:
                result = svc.save_sheet(session, request.user, request.POST, seats)
                for error in result["errors"]:
                    messages.error(request, error)
                messages.success(request, f"Saved: {result['saved']} student{'s' if result['saved'] != 1 else ''} changed.")
        except svc.ExamError as exc:
            messages.error(request, str(exc))
        return redirect(back)

    questions = svc.questions_for(session.test, session.subject)
    key = []
    for number, question in enumerate(questions, 1):
        _, _, right, _ = svc.score(session.subject, [question], {})[3][0]
        if session.subject == "english":
            is_choice = getattr(question, "response_type", "multiple_choice") == "multiple_choice"
        else:
            is_choice = not getattr(question, "written", False)
        key.append({"number": number, "answer": right, "choice": is_choice})
    rows = []
    for seat in seats:
        _, _, _, marks = svc.score(session.subject, questions, seat.answers or {})
        rows.append({
            "seat": seat,
            "cells": [{"number": n, "given": given, "ok": ok, "choice": key[n - 1]["choice"]} for n, given, _, ok in marks],
            "changes": seat.changes.count() if seat.entered_at else 0,
        })
    from .exam_models import ExamAnswerChange

    journal = list(ExamAnswerChange.objects.filter(seat__in=seats).select_related("seat__student", "changed_by")[:40])
    return render(request, "sat/term_exams/sheet.html", {
        "session": session,
        "rows": rows,
        "key": key,
        "key_choice_json": json.dumps([k["choice"] for k in key]),
        "classes": classes,
        "class_filter": class_filter,
        "statuses": [(k, v) for k, v in ExamSeat.STATUS_CHOICES if k != ExamSeat.STATUS_MOVED],
        "summary": svc.sheet_summary(seats),
        "without_email": svc.seats_without_email(seats),
        "journal": journal,
        "started": timezone.now() >= session.starts_at,
        "app_mode": session.is_app,
        "exam_app_url": settings.MAKONBOOK_EXAM_APP_URL,
        "can_manage": _manager(request.user),
    })


# ------------------------------------------------------------------ V119: results and corrections

@login_required(login_url="/login/")
def student_exam_result(request, seat_id):
    seat = get_object_or_404(ExamSeat.objects.select_related("session", "session__exam", "classroom", "student"),
                             pk=seat_id, student=request.user)
    if not (seat.session.is_published and seat.status == ExamSeat.STATUS_CHECKED):
        messages.info(request, "This result is not published yet.")
        return redirect("student_exams_root")
    if request.method == "POST" and request.POST.get("action") == "appeal":
        try:
            svc.create_appeal(seat, request.POST.get("reason", ""))
        except svc.ExamError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Re-check requested. Your teacher will answer here.")
        return redirect("student_exam_result_root", seat_id=seat.pk)
    context = student_workspace_context(request.user, active="exams")
    grid = svc.student_grid(seat)
    context.update({
        "seat": seat,
        "grid": grid,
        "grid_counts": {kind: sum(1 for _, k in grid if k == kind) for kind in ("right", "wrong", "skipped")},
        "appeal": seat.appeals.first(),
        "can_appeal": svc.can_appeal(seat),
        "appeal_deadline": svc.appeal_deadline(seat),
    })
    return render(request, "sat/term_exams/student_result.html", context)


@login_required(login_url="/login/")
def exam_seat_correct(request, seat_id):
    seat = get_object_or_404(ExamSeat.objects.select_related("session", "session__exam", "session__test", "student",
                                                             "classroom"), pk=seat_id)
    session = seat.session
    allowed = _manager(request.user) or (is_teacher(request.user) and svc.can_open_session(request.user, session) and (
        session.teacher_id == request.user.pk or seat.classroom_id in svc.teacher_classroom_ids(request.user)))
    if not allowed:
        return HttpResponseForbidden("Only this student's teacher or a manager can correct the result.")
    if not session.is_published:
        return redirect("teacher_exam_sheet_root", session_id=session.pk)
    questions = svc.questions_for(session.test, session.subject)
    if request.method == "POST":
        answers = {str(n): request.POST.get(f"a_{n}", "") for n in range(1, len(questions) + 1)}
        appeal = seat.appeals.filter(pk=_int(request.POST.get("appeal"))).first()
        try:
            svc.correct_after_publication(seat, request.user, answers=answers, status=request.POST.get("status", ""),
                                          reason=request.POST.get("reason", ""), appeal=appeal)
        except svc.ExamError as exc:
            messages.error(request, str(exc))
            return redirect("exam_seat_correct_root", seat_id=seat.pk)
        messages.success(request, "Result corrected. The grade is updated and the student was told.")
        return redirect("teacher_exam_sheet_root", session_id=session.pk)
    _, _, _, marks = svc.score(session.subject, questions, seat.answers or {})
    return render(request, "sat/term_exams/seat_correct.html", {
        "seat": seat,
        "session": session,
        "marks": marks,
        "statuses": [(k, v) for k, v in ExamSeat.STATUS_CHOICES if k != ExamSeat.STATUS_MOVED],
        "changes": seat.changes.select_related("changed_by")[:30],
        "appeal": seat.appeals.filter(pk=_int(request.GET.get("appeal")), status="open").first(),
    })


# ------------------------------------------------------------------ V120: re-check requests

@login_required(login_url="/login/")
def exam_appeals(request):
    if not (is_teacher(request.user) or _manager(request.user)):
        return HttpResponseForbidden("Teacher access required.")
    appeals = svc.appeals_for(request.user)
    if request.method == "POST":
        appeal = get_object_or_404(appeals, pk=_int(request.POST.get("appeal")))
        try:
            svc.resolve_appeal(appeal, request.user, accepted=False, response=request.POST.get("response", ""))
        except svc.ExamError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Answered: the score stays the same. The student was told.")
        return redirect("teacher_exam_appeals_root")
    from .exam_models import ExamAppeal

    return render(request, "sat/term_exams/appeals.html", {
        "open_appeals": list(appeals.filter(status=ExamAppeal.STATUS_OPEN).order_by("created_at")),
        "answered": list(appeals.exclude(status=ExamAppeal.STATUS_OPEN).order_by("-resolved_at")[:30]),
    })
