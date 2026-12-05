"""V117: Mid-term / Final exams — sessions, seats and exam test variants."""
from __future__ import annotations

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from .exam_models import SUBJECT_ENGLISH, SUBJECT_MATH, ExamSeat, ExamSession, TermExam
from .models import (
    ClassroomMembership, English_Question, Math_Question, StudentPracticeTestAccess, Test, TestReview,
)

QUESTION_MODELS = {SUBJECT_ENGLISH: English_Question, SUBJECT_MATH: Math_Question}


class ExamError(ValueError):
    """A rule of the exam flow was broken; the message is shown to the manager."""


# ------------------------------------------------------------------ exam test variants

def exam_tests():
    """Tests of type Exam with how many questions each subject has."""
    return list(
        Test.objects.filter(test_type=Test.TYPE_EXAM)
        .annotate(english_count=Count("english_question", distinct=True), math_count=Count("math_question", distinct=True))
        .order_by("-created")
    )


def convertible_tests():
    """Tests that can become an exam variant: nobody attempted them and they are hidden from students."""
    attempted = TestReview.objects.filter(test__isnull=False).values_list("test_id", flat=True).distinct()
    return list(
        Test.objects.exclude(test_type=Test.TYPE_EXAM).filter(is_available=False).exclude(pk__in=attempted)
        .annotate(english_count=Count("english_question", distinct=True), math_count=Count("math_question", distinct=True))
        .filter(Q(english_count__gt=0) | Q(math_count__gt=0)).order_by("-created")[:200]
    )


@transaction.atomic
def mark_as_exam(test):
    """Make ``test`` an exam variant: hidden, out of Practice and out of every group."""
    if TestReview.objects.filter(test=test).exists():
        raise ExamError("Students already took this test, so its questions are not secret. Import a new variant.")
    if test.is_available:
        raise ExamError("Hide the test first (Published tests → Available off), then mark it as an exam.")
    test.test_type = Test.TYPE_EXAM
    test.is_available = False
    test.save(update_fields=["test_type", "is_available"])
    StudentPracticeTestAccess.objects.filter(test=test).delete()
    if hasattr(test, "groups"):
        test.groups.clear()
    return test


def questions_for(test, subject):
    """The subject's questions in paper order: module 1 then module 2, by number."""
    model = QUESTION_MODELS[subject]
    return list(model.objects.filter(test=test).order_by("module", "number", "pk"))


def question_count(test, subject):
    return QUESTION_MODELS[subject].objects.filter(test=test).count()


# ------------------------------------------------------------------ sessions and seats

def exam_students(exam):
    """[(student, classroom)] of every approved, active student in the exam's classes (first class wins)."""
    seen = {}
    for membership in ClassroomMembership.objects.filter(
        classroom__in=exam.classrooms.all(), role="student", status="approved", user__is_active=True,
    ).select_related("user", "classroom").order_by("classroom__name", "user__first_name", "user__last_name"):
        seen.setdefault(membership.user_id, (membership.user, membership.classroom))
    return list(seen.values())


def fill_main_seats(session):
    """Give every student of the exam's classes a seat in a main session. Returns how many were added."""
    if session.is_retake:
        return 0
    have = set(session.seats.values_list("student_id", flat=True))
    new = [ExamSeat(session=session, student=student, classroom=classroom)
           for student, classroom in exam_students(session.exam) if student.pk not in have]
    ExamSeat.objects.bulk_create(new, ignore_conflicts=True)
    return len(new)


def add_retake_students(session, student_ids):
    """Seats in a retake for these students of the exam (they keep their class). Returns how many were added."""
    if not session.is_retake:
        raise ExamError("Students are added by hand only to a retake.")
    classes = {student.pk: classroom for student, classroom in exam_students(session.exam)}
    wanted = [int(pk) for pk in student_ids if str(pk).isdecimal() and int(pk) in classes]
    have = set(session.seats.values_list("student_id", flat=True))
    new = [ExamSeat(session=session, student_id=pk, classroom=classes[pk]) for pk in wanted if pk not in have]
    ExamSeat.objects.bulk_create(new, ignore_conflicts=True)
    return len(new)


@transaction.atomic
def create_session(exam, *, subject, test, starts_at, duration_minutes, room="", teacher=None, is_retake=False,
                   mode=ExamSession.MODE_PAPER):
    if subject not in QUESTION_MODELS:
        raise ExamError("Choose Math or Reading and Writing.")
    if test.test_type != Test.TYPE_EXAM:
        raise ExamError("Only a test of type Exam can be used. Mark the test as an exam first.")
    if not question_count(test, subject):
        raise ExamError(f"{test.name} has no {dict(ExamSession._meta.get_field('subject').choices)[subject]} questions.")
    main = exam.sessions.filter(subject=subject, is_retake=False).first()
    if not is_retake and main:
        raise ExamError("This exam already has a main session for this subject. Add a retake instead.")
    if is_retake:
        if not main:
            raise ExamError("Add the main session for this subject first.")
        if main.test_id == test.pk:
            raise ExamError("A retake must use a different test variant, so nobody can pass the answers on.")
    used_elsewhere = ExamSession.objects.filter(test=test).exclude(exam=exam).exists()
    if used_elsewhere:
        raise ExamError(f"{test.name} was already used in another exam. Use a new variant.")
    session = ExamSession.objects.create(
        exam=exam, subject=subject, test=test, starts_at=starts_at, duration_minutes=duration_minutes,
        room=room.strip()[:120], teacher=teacher, is_retake=is_retake,
        mode=mode if mode in dict(ExamSession.MODE_CHOICES) else ExamSession.MODE_PAPER,
    )
    fill_main_seats(session)
    return session


def delete_session(session):
    if session.seats.exclude(answers={}).exists() or session.seats.exclude(status=ExamSeat.STATUS_PENDING).exists():
        raise ExamError("Answers are already entered for this session, so it cannot be deleted.")
    session.delete()


# ------------------------------------------------------------------ who sees what

def teacher_classroom_ids(user):
    from .views import _teacher_managed_classrooms

    return list(_teacher_managed_classrooms(user).values_list("pk", flat=True))


def sessions_for_teacher(user):
    class_ids = teacher_classroom_ids(user)
    return (
        ExamSession.objects.filter(Q(exam__classrooms__in=class_ids) | Q(teacher=user))
        .select_related("exam", "test", "teacher").distinct().order_by("-starts_at")
    )


def seats_for_student(user):
    return list(
        ExamSeat.objects.filter(student=user).select_related("session", "session__exam", "session__teacher")
        .order_by("session__starts_at")
    )


def student_result_state(seat, now=None):
    """What the student sees for a seat: upcoming, in_progress, waiting or published."""
    now = now or timezone.now()
    session = seat.session
    if session.is_published and seat.status == ExamSeat.STATUS_CHECKED:
        return "published"
    if now < session.starts_at:
        return "upcoming"
    if now < session.ends_at:
        return "in_progress"
    if seat.status in (ExamSeat.STATUS_ABSENT, ExamSeat.STATUS_LATE, ExamSeat.STATUS_MOVED):
        return "retake"
    return "waiting"


def staff_teachers():
    return list(User.objects.filter(is_active=True, groups__name="Teacher").distinct()
                .order_by("first_name", "last_name", "username"))


def create_exam(*, kind, academic_year, classrooms, title="", created_by=None):
    if kind not in dict(TermExam.KIND_CHOICES):
        raise ExamError("Choose Mid-term or Final.")
    if not classrooms:
        raise ExamError("Choose at least one class.")
    exam = TermExam.objects.create(kind=kind, academic_year=academic_year.strip()[:16], title=title.strip()[:160],
                                   created_by=created_by)
    exam.classrooms.set(classrooms)
    return exam


# ------------------------------------------------------------------ V118: paper answers and the teacher's check

ANSWER_MAX = 12
STATUS_NEEDS_REASON = {ExamSeat.STATUS_ANNULLED}
SCORED_STATUSES = {ExamSeat.STATUS_PENDING, ExamSeat.STATUS_CHECKED}


def _is_manager(user):
    from .roles import is_manager, is_platform_admin

    return is_manager(user) or is_platform_admin(user)


def can_open_session(user, session):
    if _is_manager(user) or session.teacher_id == user.pk:
        return True
    class_ids = set(teacher_classroom_ids(user))
    return session.exam.classrooms.filter(pk__in=class_ids).exists()


def seats_for_sheet(user, session):
    """Managers and the teacher in the room see every seat; a class teacher sees their classes."""
    seats = session.seats.select_related("student", "classroom", "checked_by")
    if _is_manager(user) or session.teacher_id == user.pk:
        return list(seats)
    return list(seats.filter(classroom_id__in=teacher_classroom_ids(user)))


def normalize_answer(value):
    text = " ".join(str(value or "").split()).strip()[:ANSWER_MAX]
    return text.upper() if len(text) == 1 and text.isalpha() else text


def approximate_sat(percent):
    """A straight line from 200 to 800, rounded to 10. Only a guide: the percentage is the real score."""
    if percent is None:
        return None
    return int(round((200 + 600 * float(percent) / 100) / 10.0) * 10)


def score(subject, questions, answers):
    """(correct, total, percent, per-question marks: [(number, given, right, ok)])."""
    from .mistakes import answer_is_correct, correct_answer_text

    marks, correct = [], 0
    for number, question in enumerate(questions, 1):
        given = answers.get(str(number), "")
        ok = bool(given) and answer_is_correct(subject, question, given)
        correct += ok
        marks.append((number, given, correct_answer_text(subject, question), ok))
    total = len(questions)
    percent = round(correct * 100 / total, 2) if total else None
    return correct, total, percent, marks


def apply_score(seat, questions):
    if seat.status in SCORED_STATUSES and seat.entered_at:
        correct, total, percent, _ = score(seat.session.subject, questions, seat.answers or {})
        seat.correct, seat.total, seat.percent, seat.sat_score = correct, total, percent, approximate_sat(percent)
    else:
        seat.correct = seat.total = seat.percent = seat.sat_score = None


@transaction.atomic
def save_sheet(session, user, posted, seats):
    """Save the answers and statuses the teacher typed for ``seats``.

    ``posted`` is the POST data: ``a_<seat>_<n>`` answers, ``s_<seat>`` status, ``r_<seat>`` reason.
    Changes to answers already entered, and every status change, go to the journal.
    Returns {"saved": seats changed, "errors": [messages]}.
    """
    from .exam_models import ExamAnswerChange

    if session.is_published:
        raise ExamError("The results are published. Corrections after publication come in the next version.")
    if timezone.now() < session.starts_at:
        raise ExamError("The exam has not started yet.")
    questions = questions_for(session.test, session.subject)
    valid_status = dict(ExamSeat.STATUS_CHOICES)
    saved, errors, journal = 0, [], []
    now = timezone.now()
    for seat in seats:
        prefix = f"a_{seat.pk}_"
        if f"s_{seat.pk}" not in posted:
            continue  # this row was not on the submitted page
        answers = {str(n): normalize_answer(posted.get(f"{prefix}{n}", "")) for n in range(1, len(questions) + 1)}
        answers = {k: v for k, v in answers.items() if v}
        status = posted.get(f"s_{seat.pk}", seat.status)
        reason = (posted.get(f"r_{seat.pk}", "") or "").strip()[:300]
        name = seat.student.get_full_name() or seat.student.username
        if status not in valid_status or status == ExamSeat.STATUS_MOVED:
            status = seat.status
        if status in STATUS_NEEDS_REASON and not reason:
            errors.append(f"{name}: write why the work is annulled.")
            status = seat.status
        old_answers = seat.answers or {}
        answers_changed = answers != old_answers
        status_changed = status != seat.status or (status in STATUS_NEEDS_REASON and reason != seat.status_reason)
        if not answers_changed and not status_changed:
            continue  # nothing typed for this student
        # A blank paper marked "Checked" counts as entered: every question skipped.
        if answers_changed and seat.entered_at:
            for n in sorted(set(old_answers) | set(answers), key=int):
                if old_answers.get(n, "") != answers.get(n, ""):
                    journal.append(ExamAnswerChange(seat=seat, changed_by=user, field=n,
                                                    old_value=old_answers.get(n, ""), new_value=answers.get(n, "")))
        if status_changed:
            journal.append(ExamAnswerChange(seat=seat, changed_by=user, field="status", old_value=seat.status,
                                            new_value=status, reason=reason))
        seat.answers = answers
        if not seat.entered_at:
            seat.entered_at, seat.entered_by = now, user
        seat.status = status
        seat.status_reason = reason if status in STATUS_NEEDS_REASON else ""
        if status == ExamSeat.STATUS_CHECKED:
            if status_changed or answers_changed:
                seat.checked_at, seat.checked_by = now, user
        else:
            seat.checked_at = seat.checked_by = None
        apply_score(seat, questions)
        seat.save()
        saved += 1
    ExamAnswerChange.objects.bulk_create(journal)
    return {"saved": saved, "errors": errors}


@transaction.atomic
def mark_entered_as_checked(session, user, seats):
    from .exam_models import ExamAnswerChange

    if session.is_published:
        raise ExamError("The results are published.")
    now, count = timezone.now(), 0
    for seat in seats:
        if seat.status == ExamSeat.STATUS_PENDING and seat.entered_at:
            ExamAnswerChange.objects.create(seat=seat, changed_by=user, field="status",
                                            old_value=seat.status, new_value=ExamSeat.STATUS_CHECKED)
            seat.status, seat.checked_at, seat.checked_by = ExamSeat.STATUS_CHECKED, now, user
            seat.save(update_fields=["status", "checked_at", "checked_by", "updated_at"])
            count += 1
    return count


def sheet_summary(seats):
    counts = {key: 0 for key, _ in ExamSeat.STATUS_CHOICES}
    for seat in seats:
        counts[seat.status] = counts.get(seat.status, 0) + 1
    scored = [float(s.percent) for s in seats if s.percent is not None and s.status == ExamSeat.STATUS_CHECKED]
    return {
        "counts": counts,
        "entered": sum(1 for s in seats if s.entered_at),
        "total": len(seats),
        "average": round(sum(scored) / len(scored), 1) if scored else None,
        "ready": all(s.status != ExamSeat.STATUS_PENDING for s in seats) and bool(seats),
    }


# ------------------------------------------------------------------ V119: publication, grades, results

def readiness(session):
    """(ready, reason): a session can be published when it is over and nobody is "Not checked yet"."""
    if session.is_published:
        return False, "Already published."
    if timezone.now() < session.ends_at:
        return False, "The exam is not over yet."
    total = session.seats.count()
    if not total:
        return False, "The session has no students."
    pending = session.seats.filter(status=ExamSeat.STATUS_PENDING).count()
    if pending:
        return False, f"{pending} student{'s are' if pending != 1 else ' is'} not checked yet."
    return True, ""


def _term_grade_for(seat):
    from apps.ratings.models import TermGrade

    exam = seat.session.exam
    return dict(student=seat.student, classroom=seat.classroom, academic_year=exam.academic_year,
                term=exam.kind, subject=seat.session.subject)


def write_grade(seat):
    """Checked seat → the Mid/Final grade for its subject. Any other status removes a grade this session wrote."""
    from apps.ratings.models import TermGrade

    key = _term_grade_for(seat)
    if seat.status == ExamSeat.STATUS_CHECKED and seat.percent is not None:
        TermGrade.objects.update_or_create(**key, defaults={
            "score": seat.percent, "maximum_score": 100, "awarded_at": timezone.localdate(),
        })
    elif seat.status in (ExamSeat.STATUS_ANNULLED,):
        TermGrade.objects.filter(**key).delete()


def result_url(seat):
    from django.urls import reverse

    return reverse("student_exam_result_root", args=[seat.pk])


def notify_result(seat, *, corrected=False):
    """A notice in the cabinet and an e-mail: "Results are out" (or "Your result was corrected")."""
    from django.conf import settings
    from django.core.mail import send_mail

    from apps.integrations.hollihop.normalization import email_is_valid
    from .models import MakonNotification

    session = seat.session
    what = f"{session.exam.get_kind_display()} · {session.get_subject_display()}"
    title = f"{'Result corrected' if corrected else 'Results are out'}: {what}"
    message = f"Your score: {seat.percent:.0f}% (about {seat.sat_score} on the SAT scale)."
    MakonNotification.objects.create(user=seat.student, type=MakonNotification.TYPE_ASSESSMENT, title=title[:180],
                                     message=message, url=result_url(seat))
    if email_is_valid(seat.student.email):
        from django.utils.translation import gettext

        from apps.base.i18n import localize_notice, override_for

        name = seat.student.first_name or seat.student.username
        with override_for(seat.student):  # V126: the e-mail in the student's language
            title, message = localize_notice(title), localize_notice(message)
            body = (gettext("Hello, %(name)s!") % {"name": name} + f"\n\n{title}.\n{message}\n\n"
                    + gettext("See which questions you got right:") + f" {settings.SITE_URL}{result_url(seat)}\n\nMakonBook")
        try:
            send_mail(f"MakonBook: {title}", body, None, [seat.student.email], fail_silently=False)
        except Exception:  # noqa: BLE001 - the notice in the cabinet is already there
            return False
        return True
    return False


@transaction.atomic
def publish(session, user=None):
    """Publish now. Returns {"grades": n, "emails": n}."""
    session = ExamSession.objects.select_for_update().get(pk=session.pk)
    ready, reason = readiness(session)
    if not ready:
        raise ExamError(reason)
    session.published_at, session.published_by = timezone.now(), user
    session.save(update_fields=["published_at", "published_by", "updated_at"])
    grades = emails = 0
    for seat in session.seats.select_related("student", "classroom", "session__exam"):
        if seat.status != ExamSeat.STATUS_CHECKED:
            continue
        write_grade(seat)
        grades += 1
        transaction.on_commit(lambda seat=seat: notify_result(seat))
        emails += 1
    return {"grades": grades, "notified": emails}


def schedule_publish(session, when):
    if session.is_published:
        raise ExamError("Already published.")
    if when <= timezone.now():
        raise ExamError("Choose a time in the future, or publish now.")
    session.publish_at = when
    session.save(update_fields=["publish_at", "updated_at"])


def publish_due(now=None):
    """Celery: publish sessions whose time has come and that are ready. Returns how many were published."""
    now = now or timezone.now()
    count = 0
    for session in ExamSession.objects.filter(published_at__isnull=True, publish_at__isnull=False, publish_at__lte=now):
        if readiness(session)[0]:
            publish(session)
            count += 1
    return count


@transaction.atomic
def correct_after_publication(seat, user, *, answers, status, reason, appeal=None):
    """A correction of a published result: needs a reason, goes to the journal, updates the grade, tells the student."""
    from .exam_models import ExamAnswerChange

    reason = (reason or "").strip()[:300]
    if not reason:
        raise ExamError("Write the reason for the correction.")
    if not seat.session.is_published:
        raise ExamError("Use the answer sheet: the results are not published yet.")
    if status not in dict(ExamSeat.STATUS_CHOICES) or status == ExamSeat.STATUS_MOVED:
        raise ExamError("Choose a status.")
    questions = questions_for(seat.session.test, seat.session.subject)
    clean = {str(n): normalize_answer(answers.get(str(n), "")) for n in range(1, len(questions) + 1)}
    clean = {k: v for k, v in clean.items() if v}
    old = seat.answers or {}
    journal = [ExamAnswerChange(seat=seat, changed_by=user, field=n, old_value=old.get(n, ""), new_value=clean.get(n, ""),
                                reason=reason)
               for n in sorted(set(old) | set(clean), key=int) if old.get(n, "") != clean.get(n, "")]
    if status != seat.status:
        journal.append(ExamAnswerChange(seat=seat, changed_by=user, field="status", old_value=seat.status,
                                        new_value=status, reason=reason))
    if not journal:
        raise ExamError("Nothing changed.")
    ExamAnswerChange.objects.bulk_create(journal)
    seat.answers, seat.status = clean, status
    seat.status_reason = reason if status == ExamSeat.STATUS_ANNULLED else ""
    seat.entered_at = seat.entered_at or timezone.now()
    seat.checked_at, seat.checked_by = (timezone.now(), user) if status == ExamSeat.STATUS_CHECKED else (None, None)
    apply_score(seat, questions)
    seat.save()
    write_grade(seat)
    if appeal is not None and appeal.seat_id == seat.pk and appeal.status == appeal.STATUS_OPEN:
        resolve_appeal(appeal, user, accepted=True, response=reason)  # V120: the correction answers the request
    if seat.status == ExamSeat.STATUS_CHECKED:
        transaction.on_commit(lambda: notify_result(seat, corrected=True))
    return seat


def student_grid(seat):
    """[(number, "right" | "wrong" | "skipped")] — never the questions or the right answers."""
    questions = questions_for(seat.session.test, seat.session.subject)
    _, _, _, marks = score(seat.session.subject, questions, seat.answers or {})
    return [(n, "right" if ok else ("skipped" if not given else "wrong")) for n, given, _, ok in marks]


# ------------------------------------------------------------------ V120: appeals

APPEAL_DAYS = 3


def appeal_deadline(seat):
    return seat.session.published_at + timezone.timedelta(days=APPEAL_DAYS) if seat.session.published_at else None


def can_appeal(seat, now=None):
    now = now or timezone.now()
    deadline = appeal_deadline(seat)
    return bool(seat.session.is_published and seat.status == ExamSeat.STATUS_CHECKED and deadline and now <= deadline
                and not seat.appeals.exists())


def _notify(user, title, message, url):
    from .models import MakonNotification

    if user is not None:
        MakonNotification.objects.create(user=user, type=MakonNotification.TYPE_ASSESSMENT, title=title[:180],
                                         message=message[:500], url=url)


def create_appeal(seat, reason):
    from django.urls import reverse

    from .exam_models import ExamAppeal

    reason = (reason or "").strip()[:1000]
    if not reason:
        raise ExamError("Write what you think was checked wrong.")
    if not can_appeal(seat):
        raise ExamError(f"A re-check can be requested once, within {APPEAL_DAYS} days of the results.")
    appeal = ExamAppeal.objects.create(seat=seat, reason=reason)
    name = seat.student.get_full_name() or seat.student.username
    what = f"{seat.session.exam.get_kind_display()} · {seat.session.get_subject_display()}"
    for teacher in {seat.classroom.teacher, seat.session.teacher} - {None}:
        _notify(teacher, f"Re-check requested: {name}", f"{what}: {reason[:200]}", reverse("teacher_exam_appeals_root"))
    return appeal


def appeals_for(user):
    from .exam_models import ExamAppeal

    qs = ExamAppeal.objects.select_related("seat", "seat__student", "seat__classroom", "seat__session",
                                           "seat__session__exam", "resolved_by")
    if _is_manager(user):
        return qs
    return qs.filter(Q(seat__classroom_id__in=teacher_classroom_ids(user)) | Q(seat__session__teacher=user)).distinct()


def resolve_appeal(appeal, user, *, accepted, response):
    from .exam_models import ExamAppeal

    response = (response or "").strip()[:1000]
    if not response:
        raise ExamError("Write the answer to the student.")
    if appeal.status != ExamAppeal.STATUS_OPEN:
        raise ExamError("This request is already answered.")
    appeal.status = ExamAppeal.STATUS_ACCEPTED if accepted else ExamAppeal.STATUS_REJECTED
    appeal.response, appeal.resolved_by, appeal.resolved_at = response, user, timezone.now()
    appeal.save(update_fields=["status", "response", "resolved_by", "resolved_at"])
    seat = appeal.seat
    what = f"{seat.session.exam.get_kind_display()} · {seat.session.get_subject_display()}"
    _notify(seat.student, f"Re-check answered: {what}",
            ("Your score was changed. " if accepted else "Your score stays the same. ") + response[:300], result_url(seat))
    return appeal


# ------------------------------------------------------------------ V120: e-mail for the results

EMAIL_CODE_MINUTES = 10
EMAIL_CODE_ATTEMPTS = 5


def email_state(user):
    """("verified" | "unverified" | "missing", email)."""
    from apps.integrations.hollihop.normalization import email_is_valid

    profile = getattr(user, "profile", None)
    if not email_is_valid(user.email):
        return "missing", ""
    if profile is not None and profile.email_verified_at:
        return "verified", user.email
    return "unverified", user.email


def _code_digest(user_pk, code):
    import hashlib

    digits = "".join(ch for ch in str(code) if ch.isdigit())
    return hashlib.sha256(f"{user_pk}:{digits}".encode()).hexdigest()


def send_email_code(request, email):
    """Validate ``email``, keep a code in the session and e-mail it. Raises ExamError."""
    import secrets

    from django.core.mail import send_mail

    from .event_registration import validate_registration_email

    try:
        email = validate_registration_email(email)
    except Exception as exc:  # noqa: BLE001 - the validator explains the problem
        messages = getattr(exc, "messages", None)
        raise ExamError((messages[0] if messages else str(exc)) or "Enter a real e-mail address.")
    if User.objects.filter(email__iexact=email, is_active=True).exclude(pk=request.user.pk).exists():
        raise ExamError("This e-mail belongs to another MakonBook account. Use your own e-mail.")
    code = f"{secrets.randbelow(10 ** 6):06d}"
    request.session["exam_email_code"] = {
        "email": email, "hash": _code_digest(request.user.pk, code),
        "expires": (timezone.now() + timezone.timedelta(minutes=EMAIL_CODE_MINUTES)).timestamp(), "attempts": 0,
    }
    send_mail("MakonBook: your e-mail code",
              f"Your MakonBook code: {code}\n\nIt works for {EMAIL_CODE_MINUTES} minutes. "
              "If you did not ask for it, ignore this e-mail.", None, [email], fail_silently=False)
    return email


def confirm_email_code(request, code):
    import hmac

    from apps.base.models import UserProfile

    pending = request.session.get("exam_email_code")
    if not pending or timezone.now().timestamp() > pending["expires"]:
        request.session.pop("exam_email_code", None)
        raise ExamError("The code expired. Send a new one.")
    if pending["attempts"] >= EMAIL_CODE_ATTEMPTS:
        request.session.pop("exam_email_code", None)
        raise ExamError("Too many wrong codes. Send a new one.")
    pending["attempts"] += 1
    request.session["exam_email_code"] = pending
    if not hmac.compare_digest(_code_digest(request.user.pk, code), pending["hash"]):
        raise ExamError(f"Wrong code. {EMAIL_CODE_ATTEMPTS - pending['attempts']} tries left.")
    user = request.user
    user.email = pending["email"]
    user.save(update_fields=["email"])
    UserProfile.objects.filter(user=user).update(email_verified_at=timezone.now())
    request.session.pop("exam_email_code", None)
    return user.email


def seats_without_email(seats):
    return [seat for seat in seats if email_state(seat.student)[0] == "missing"]


# ------------------------------------------------------------------ V120: reminders

def _remind(seat, when_text):
    from django.conf import settings
    from django.core.mail import send_mail
    from django.urls import reverse

    from apps.integrations.hollihop.normalization import email_is_valid

    session = seat.session
    start = timezone.localtime(session.starts_at)
    what = f"{session.exam.get_kind_display()} · {session.get_subject_display()}"
    room = f", {session.room}" if session.room else ""
    text = f"{what} {when_text}: {start:%d.%m at %H:%M}{room}, {session.duration_minutes} min."
    _notify(seat.student, f"Exam {when_text}: {what}", text, reverse("student_exams_root"))
    if email_is_valid(seat.student.email):
        from django.utils.translation import gettext

        from apps.base.i18n import localize_notice, override_for

        name = seat.student.first_name or seat.student.username
        with override_for(seat.student):  # V126: the e-mail in the student's language
            subject = localize_notice(f"Exam {when_text}: {what}")
            body = gettext("Hello, %(name)s!") % {"name": name} + f"\n\n{localize_notice(text)}\n\n"
        try:
            send_mail(f"MakonBook: {subject}",
                      body + f"{settings.SITE_URL}{reverse('student_exams_root')}\n\nMakonBook",
                      None, [seat.student.email])
        except Exception:  # noqa: BLE001 - the notice in the cabinet is there
            pass


def send_reminders(now=None):
    """Celery: the day before and an hour before every session, once per student. Returns (day, hour)."""
    now = now or timezone.now()
    day = hour = 0
    seats = ExamSeat.objects.filter(
        status=ExamSeat.STATUS_PENDING, session__starts_at__gt=now,
        session__starts_at__lte=now + timezone.timedelta(hours=24),
    ).select_related("student", "session", "session__exam")
    for seat in seats:
        left = seat.session.starts_at - now
        if left <= timezone.timedelta(minutes=70):
            if not seat.reminded_hour_at and ExamSeat.objects.filter(pk=seat.pk, reminded_hour_at__isnull=True).update(
                    reminded_hour_at=now, reminded_day_at=seat.reminded_day_at or now):
                _remind(seat, "in an hour")
                hour += 1
        elif not seat.reminded_day_at and ExamSeat.objects.filter(pk=seat.pk, reminded_day_at__isnull=True).update(
                reminded_day_at=now):
            same_day = timezone.localtime(seat.session.starts_at).date() == timezone.localdate(now)
            _remind(seat, "today" if same_day else "tomorrow")
            day += 1
    return day, hour
