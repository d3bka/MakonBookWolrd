"""V121: the server side of the MakonBook desktop exam app (Mid/Final written on a computer).

Flow:
  the Exam Coordinator opens the session → a room code appears on their screen
  student signs in in the app → sees the session → types the room code → gets the questions
  every answer is saved on the server at once (the app keeps an encrypted copy while offline)
  the server keeps the time: answers after the end (+2 minutes for a slow network) are refused
  student presses Finish, or the time runs out, or the coordinator closes the session
  (V133) the session closes by itself after the time: who wrote is checked, who never joined is absent;
  the coordinator publishes

Only requests from the app are served (header X-MakonBook-App). This keeps ordinary browsers
out; it is not cryptographic proof — the person in the room is still part of the protection.
"""
from __future__ import annotations

import html
import random
import re
import secrets

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from . import term_exams as svc
from .exam_models import ExamAppEvent, ExamSeat, ExamSession

APP_HEADER = "HTTP_X_MAKONBOOK_APP"
TOKEN_SALT = "makonbook-exam-app-v1"
TOKEN_HOURS = 12
SAVE_GRACE_SECONDS = 120
OFFLINE_AFTER_SECONDS = 60
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
LOGIN_ATTEMPTS = 8
CODE_ATTEMPTS = 10


class AppError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ the app and its user

def app_client(request):
    """The app's "name/version (os)" or "" for anything else."""
    value = (request.META.get(APP_HEADER) or "").strip()[:160]
    return value if value.startswith("MakonBookExam/") else ""


def make_token(user):
    return signing.dumps({"u": user.pk, "h": user.get_session_auth_hash()[:16]}, salt=TOKEN_SALT)


def user_from_token(token):
    try:
        data = signing.loads(token or "", salt=TOKEN_SALT, max_age=TOKEN_HOURS * 3600)
    except signing.BadSignature:
        return None
    user = get_user_model().objects.filter(pk=data.get("u"), is_active=True).first()
    if user is None or user.get_session_auth_hash()[:16] != data.get("h"):
        return None  # password changed: every app token is void
    return user


def _limit(key, limit, seconds=600):
    count = cache.get(key, 0)
    if count >= limit:
        raise AppError("Too many tries. Wait 10 minutes.", status=429)
    cache.set(key, count + 1, seconds)


def login(request, username, password):
    ip = (request.META.get("REMOTE_ADDR") or "")[:64]
    _limit(f"examapp:login:{ip}:{(username or '').strip().lower()[:80]}", LOGIN_ATTEMPTS)
    user = authenticate(request, username=(username or "").strip(), password=password or "")
    if user is None or not user.is_active:
        raise AppError("Wrong login or password.", status=401)
    return user


# ------------------------------------------------------------------ sessions the student can write

def open_seats(user, now=None):
    """Seats of app sessions the teacher opened and that have not ended."""
    now = now or timezone.now()
    seats = ExamSeat.objects.filter(
        student=user, session__mode=ExamSession.MODE_APP, session__opened_at__isnull=False,
        session__closed_at__isnull=True, status=ExamSeat.STATUS_PENDING, app_finished_at__isnull=True,
    ).select_related("session", "session__exam")
    return [seat for seat in seats if now <= seat.session.ends_at + timezone.timedelta(seconds=SAVE_GRACE_SECONDS)]


def seat_summary(seat):
    session = seat.session
    return {
        "session": session.pk,
        "title": f"{session.exam.get_kind_display()} · {session.get_subject_display()}" + (" (retake)" if session.is_retake else ""),
        "starts_at": session.starts_at.isoformat(),
        "ends_at": session.ends_at.isoformat(),
        "duration_minutes": session.duration_minutes,
        "room": session.room,
        "joined": bool(seat.app_started_at),
    }


def _seat_for(user, session_id):
    seat = next((s for s in open_seats(user) if s.session_id == int(session_id)), None)
    if seat is None:
        raise AppError("This exam is not open for you now.", status=404)
    return seat


def exam_tools(session):
    """V135: what the app offers — the Math part of a variant may give the calculator (MakonBook's own,
    built into the app, works offline) and the reference sheet."""
    math = session.subject == "math"
    return {"calculator": math and bool(session.test.exam_calculator),
            "reference": math and bool(session.test.exam_reference_sheet)}


# V136: imported (structured PDF) questions mark a blank, underlined and italic source text as
# [[BLANK]], [[U]]…[[/U]] and [[EM]]…[[/EM]]. The website turns them into HTML in the browser
# (static/assets/js/test-eng.js, fixContent); the app shows the server's HTML as it is, so the server
# does the same here: escape everything, then put back only these markers. The blank line carries its
# own style, so apps already installed (0.2.0, 0.2.1) show it without an update.
_SOURCE_MARKUP = re.compile(r"\[\[\s*(?:/?\s*(?:U|EM)|BLANK)\s*\]\]", re.I)
_BLANK_HTML = ('<span class="sat-inline-blank" aria-label="blank" style="display:inline-block;width:4.6em;'
               'min-width:64px;height:.9em;margin:0 .18em;vertical-align:baseline;'
               'border-bottom:2px solid currentColor;transform:translateY(-.08em)"></span>')
_MARKUP_HTML = (
    (re.compile(r"\[\[\s*U\s*\]\]", re.I), '<u class="sat-source-underline">'),
    (re.compile(r"\[\[\s*/\s*U\s*\]\]", re.I), "</u>"),
    (re.compile(r"\[\[\s*EM\s*\]\]", re.I), '<em class="sat-source-emphasis">'),
    (re.compile(r"\[\[\s*/\s*EM\s*\]\]", re.I), "</em>"),
    (re.compile(r"\[\[\s*BLANK\s*\]\]", re.I), _BLANK_HTML),
)


def source_markup_html(value):
    """Text with [[BLANK]] / [[U]] / [[EM]] markers → safe HTML, as the website shows it.
    Text without these markers is returned exactly as it was."""
    raw = str(value or "")
    if not _SOURCE_MARKUP.search(raw):
        return raw
    out = html.escape(raw, quote=True)
    for pattern, replacement in _MARKUP_HTML:
        out = pattern.sub(replacement, out)
    return out


def _question_payload(seat):
    from .rich_text import FORMAT_LEGACY, runner_question_fields

    session = seat.session
    questions = svc.questions_for(session.test, session.subject)
    items = []
    for number, question in enumerate(questions, 1):
        fields = runner_question_fields(question)
        if fields.get("format") == FORMAT_LEGACY:
            fields = {key: value if key == "format" else source_markup_html(value) for key, value in fields.items()}
        if session.subject == "english":
            kind = "choice" if getattr(question, "response_type", "multiple_choice") == "multiple_choice" else "written"
        else:
            kind = "written" if getattr(question, "written", False) else "choice"
        choices = []
        if kind == "choice":
            for letter in "abcd":
                image = getattr(question, f"image_{letter}", None)
                if fields.get(letter) or image:
                    choices.append({"letter": letter.upper(), "html": fields.get(letter, ""),
                                    "image": image.url if image else ""})
        image = question.image.url if getattr(question, "graph", False) and question.image else ""
        items.append({"n": number, "kind": kind, "passage": fields["passage"], "question": fields["question"],
                      "choices": choices, "image": image})
    random.Random(f"{seat.pk}:{session.pk}").shuffle(items)  # each student gets their own order
    return items


@transaction.atomic
def join(user, session_id, code, client):
    _limit(f"examapp:code:{user.pk}", CODE_ATTEMPTS)
    seat = _seat_for(user, session_id)
    session = seat.session
    if (code or "").strip().upper().replace(" ", "") != session.room_code:
        raise AppError("Wrong room code. Check the code on the board and try again.", status=403)
    now = timezone.now()
    if now < session.starts_at - timezone.timedelta(minutes=10):
        raise AppError("The exam has not started yet.", status=403)
    seat = ExamSeat.objects.select_for_update().get(pk=seat.pk)
    if not seat.app_started_at:
        seat.app_started_at = now
    seat.app_last_seen_at, seat.app_client = now, client
    seat.save(update_fields=["app_started_at", "app_last_seen_at", "app_client", "updated_at"])
    ExamAppEvent.objects.create(seat=seat, kind="joined", detail={"client": client})
    name = seat.student.get_full_name() or seat.student.username
    return {
        **seat_summary(seat),
        "server_time": now.isoformat(),
        "deadline": session.ends_at.isoformat(),
        "subject": session.subject,
        "student": name,
        "tools": exam_tools(session),
        "watermark": f"{name} · {seat.classroom.name}",
        "questions": _question_payload(seat),
        "answers": seat.answers or {},
    }


@transaction.atomic
def save_answers(user, session_id, answers):
    seat = ExamSeat.objects.select_for_update().get(pk=_seat_for(user, session_id).pk)
    if not seat.app_started_at:
        raise AppError("Type the room code first.", status=403)
    now = timezone.now()
    if now > seat.session.ends_at + timezone.timedelta(seconds=SAVE_GRACE_SECONDS):
        raise AppError("Time is up. Answers can no longer be changed.", status=409)
    if not isinstance(answers, dict):
        raise AppError("Bad answers.")
    total = svc.question_count(seat.session.test, seat.session.subject)
    merged = dict(seat.answers or {})
    for key, value in answers.items():
        if not str(key).isdigit() or not 1 <= int(key) <= total:
            continue
        value = svc.normalize_answer(value)
        if value:
            merged[str(int(key))] = value
        else:
            merged.pop(str(int(key)), None)
    seat.answers = merged
    seat.entered_at = seat.entered_at or now
    seat.entered_by = seat.entered_by or user
    seat.app_last_seen_at = now
    svc.apply_score(seat, svc.questions_for(seat.session.test, seat.session.subject))
    seat.save()
    return {"saved": len(merged), "server_time": now.isoformat()}


def record_event(user, session_id, kind, detail=None):
    seat = _seat_for(user, session_id)
    kind = str(kind or "")[:30]
    ExamAppEvent.objects.create(seat=seat, kind=kind, detail=detail if isinstance(detail, dict) else {})
    fields = {"app_last_seen_at": timezone.now()}
    if kind in ExamAppEvent.VIOLATIONS:
        from django.db.models import F

        fields["app_violations"] = F("app_violations") + 1
    ExamSeat.objects.filter(pk=seat.pk).update(**fields)


def finish(user, session_id):
    seat = _seat_for(user, session_id)
    now = timezone.now()
    ExamSeat.objects.filter(pk=seat.pk, app_finished_at__isnull=True).update(app_finished_at=now, app_last_seen_at=now)
    ExamAppEvent.objects.create(seat=seat, kind="finished")


# ------------------------------------------------------------------ the teacher in the room

def new_room_code():
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))


def open_session(session):
    if session.closed_at or session.published_at:
        raise svc.ExamError("This session is closed.")
    if not session.opened_at:
        session.opened_at, session.room_code = timezone.now(), new_room_code()
        session.save(update_fields=["opened_at", "room_code", "updated_at"])
    return session


def close_session(session, now=None):
    """Close the room: unfinished students stop, then (V133) the seats are finalized — no typing by anyone."""
    now = now or timezone.now()
    session.closed_at = now
    session.save(update_fields=["closed_at", "updated_at"])
    ExamSeat.objects.filter(session=session, app_started_at__isnull=False, app_finished_at__isnull=True).update(
        app_finished_at=now)
    svc.finalize_session(session, now=now)
    return session


def live_rows(seats, now=None):
    now = now or timezone.now()
    rows = []
    for seat in seats:
        if seat.app_finished_at:
            state = "finished"
        elif not seat.app_started_at:
            state = "not_joined"
        elif seat.app_last_seen_at and (now - seat.app_last_seen_at).total_seconds() > OFFLINE_AFTER_SECONDS:
            state = "offline"
        else:
            state = "writing"
        rows.append({"seat": seat.pk, "name": seat.student.get_full_name() or seat.student.username,
                     "state": state, "answered": len(seat.answers or {}), "violations": seat.app_violations})
    return rows
