"""V129: from a score-report photo to a checked SAT result.

    receive_post()  -> stores the photo once per Telegram message (re-posting changes nothing)
    process_post()  -> DeepSeek reads it, then: SAT only, scores 200-800 in steps of 10,
                       total = R&W + Math, the date is an official SAT date, the student is found
                       in Hollihop/MakonBook, the teachers come from Hollihop on that date
                       (the photo caption fills in what Hollihop cannot say).
A sitting is one row per student and test date, so a second photo of the same sitting
updates it instead of adding a duplicate.
"""
from __future__ import annotations

import logging
from datetime import date

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from apps.integrations.hollihop.history import teachers_on
from apps.integrations.models import HollihopStudyPeriod, HollihopTeacherPeriod
from apps.sat.models import OfficialSatDate

from .extraction import ExtractorBadAnswer, read_score_report
from .models import SatResult, SatResultPost
from .names import best_match, normalized, split_caption_names

SUBJECTS = ("math", "english")
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Receiving
# ---------------------------------------------------------------------------
def report_image(data, filename="report.jpg"):
    """V134: a PDF score report becomes a PNG of its first page (the page with the scores);
    pictures pass unchanged. Returns (bytes or None when the PDF cannot be opened, filename)."""
    if not data or b"%PDF-" not in data[:1024]:
        return data, filename
    import fitz  # PyMuPDF

    try:
        with fitz.open(stream=data, filetype="pdf") as document:
            if document.needs_pass or document.page_count == 0:
                return None, filename
            page = document[0]
            zoom = min(2.0, 2200 / max(page.rect.width, page.rect.height, 1))
            png = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False).tobytes("png")
    except Exception:  # noqa: BLE001 - a broken file is skipped, not fatal
        logger.warning("SAT results: could not open the PDF %s", filename)
        return None, filename
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return png, f"{stem or 'report'}.png"


def receive_post(*, chat_id, message_id, image_bytes=None, filename="report.jpg", caption="", posted_at=None,
                 file_unique_id="", source="telegram"):
    """Store (or update, for an edited message) one photo or PDF. Returns (post, needs_processing)."""
    image_bytes, filename = report_image(image_bytes, filename)
    with transaction.atomic():
        post, created = SatResultPost.objects.select_for_update().get_or_create(
            chat_id=chat_id, message_id=message_id,
            defaults={"caption": caption or "", "posted_at": posted_at or timezone.now(), "source": source,
                      "file_unique_id": file_unique_id or ""},
        )
        changed = created
        if not created and (caption or "") != post.caption:
            post.caption = caption or ""
            changed = True
        if image_bytes and (created or (file_unique_id and file_unique_id != post.file_unique_id) or not post.image):
            post.image.save(filename, ContentFile(image_bytes), save=False)
            post.file_unique_id = file_unique_id or post.file_unique_id
            post.extraction = {}
            changed = True
        if not post.image:
            post.status = SatResultPost.STATUS_IGNORED
        elif changed:
            post.status = SatResultPost.STATUS_PENDING
            post.attempts = 0
        post.save()
    return post, changed and bool(post.image)


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def _int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _section_ok(value):
    return value is not None and 200 <= value <= 800 and value % 10 == 0


def check_scores(data):
    """(reading_writing, math, total, ok)."""
    rw, math, total = _int(data.get("reading_writing")), _int(data.get("math")), _int(data.get("total"))
    ok = _section_ok(rw) and _section_ok(math)
    if ok and total is None:
        total = rw + math
    ok = ok and total == rw + math
    return rw, math, total, ok


def _date(value):
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def is_official_date(day):
    return OfficialSatDate.objects.filter(date=day).exists()


# ---------------------------------------------------------------------------
# Who is it, who taught them
# ---------------------------------------------------------------------------
def _student_candidates():
    """[(identity_key, name, client_id, user_id)]: Hollihop students (also former ones) and MakonBook students."""
    User = get_user_model()
    rows, seen_users = [], set()
    for client_id, name, user_id in HollihopStudyPeriod.objects.values_list("student_client_id", "student_name", "user_id").distinct():
        rows.append((f"c:{client_id}", name, client_id, user_id))
        if user_id:
            seen_users.add(user_id)
    users = (User.objects.filter(is_active=True).exclude(first_name="").exclude(last_name="")
             .exclude(groups__name__in=["Teacher", "Manager", "Admin", "Support Teacher"])
             .values_list("id", "first_name", "last_name", "profile__hollihop_client_id"))
    for user_id, first, last, client_id in users:
        key = f"c:{client_id}" if client_id else f"u:{user_id}"
        rows.append((key, f"{first} {last}", client_id, user_id))
    return rows


def find_student(name):
    """{"key", "client_id", "user", "issue"} for the name printed on the report."""
    User = get_user_model()
    rows = _student_candidates()
    key, _score, ambiguous = best_match(name, [(row[0], row[1]) for row in rows])
    if key is None:
        issue = SatResult.ISSUE_STUDENT_AMBIGUOUS if ambiguous else SatResult.ISSUE_STUDENT_NOT_FOUND
        return {"key": f"n:{normalized(name)}", "client_id": None, "user": None, "issue": issue}
    client_id = next((row[2] for row in rows if row[0] == key and row[2]), None)
    user_id = next((row[3] for row in rows if row[0] == key and row[3]), None)
    return {"key": key, "client_id": client_id, "user": User.objects.filter(pk=user_id).first() if user_id else None, "issue": ""}


def _teacher_subjects(*, hollihop_teacher_id=None, user=None):
    if not hollihop_teacher_id and user is None:
        return set()
    periods = HollihopTeacherPeriod.objects.select_related("group")
    periods = periods.filter(hollihop_teacher_id=hollihop_teacher_id) if hollihop_teacher_id else periods.filter(teacher=user)
    subjects = set()
    for period in periods:
        subject = period.group.effective_subject
        if subject == "both":
            subjects.update(SUBJECTS)
        elif subject in SUBJECTS:
            subjects.add(subject)
    return subjects


def _caption_teacher(name):
    """(user, display name, subjects) of a teacher named in the photo caption, or None."""
    User = get_user_model()
    candidates = []
    for teacher_id, teacher_name, user_id in HollihopTeacherPeriod.objects.values_list(
            "hollihop_teacher_id", "teacher_name", "teacher_id").distinct():
        if teacher_name:
            candidates.append((("h", teacher_id, user_id), teacher_name))
    for user_id, first, last in User.objects.filter(groups__name="Teacher").values_list("id", "first_name", "last_name"):
        candidates.append((("u", None, user_id), f"{first} {last}"))
    key, _score, _ambiguous = best_match(name, candidates)
    if key is None:
        return None
    _kind, teacher_id, user_id = key
    user = User.objects.filter(pk=user_id).first() if user_id else None
    display = (user.get_full_name() if user else "") or dict(candidates).get(key, name)
    return user, display, _teacher_subjects(hollihop_teacher_id=teacher_id, user=user)


def resolve_teachers(*, test_date, client_id=None, user=None, caption=""):
    """{"math": (user, name) | None, "english": ..., "issues": [...]}."""
    found = {subject: None for subject in SUBJECTS}
    if client_id is not None or user is not None:
        for subject, item in teachers_on(on_date=test_date, client_id=client_id, user=user).items():
            if item is not None:
                found[subject] = (item.teacher, item.display_name)
    issues = []
    for caption_name in split_caption_names(caption):
        match = _caption_teacher(caption_name)
        if match is None:
            issues.append(SatResult.ISSUE_CAPTION_TEACHER_UNKNOWN)
            continue
        teacher, display, subjects = match
        free = [s for s in SUBJECTS if found[s] is None]
        target = [s for s in free if s in subjects] or (free if len(free) == 1 and not subjects else [])
        for subject in target[:1]:
            found[subject] = (teacher, display)
    return {**found, "issues": sorted(set(issues))}


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------
def _unreadable(post, error, *, notify=True):
    post.status = SatResultPost.STATUS_UNREADABLE
    post.error = error[:300]
    post.processed_at = timezone.now()
    post.save(update_fields=["status", "error", "processed_at", "extraction", "attempts", "updated_at"])
    if notify:
        from .notify import notify_needs_manager

        notify_needs_manager(post)
    return post


def process_post(post, *, reuse_extraction=False):
    """Read the photo and create/update its SatResult. ExtractorUnavailable propagates (retry later)."""
    if not post.image:
        post.status = SatResultPost.STATUS_IGNORED
        post.save(update_fields=["status", "updated_at"])
        return post
    data = post.extraction if (reuse_extraction and post.extraction) else None
    notify = data is None  # a fresh reading; nightly re-checks and manual entries do not notify again
    if data is None:
        post.attempts += 1
        try:
            with post.image.open("rb") as handle:
                data = read_score_report(handle.read())
        except ExtractorBadAnswer as exc:
            post.extraction = {}
            return _unreadable(post, f"bad_answer: {exc}", notify=notify)
        post.extraction = data

    if data.get("is_score_report") is False:
        return _unreadable(post, "not_a_score_report", notify=notify)
    if str(data.get("test") or "SAT").strip().upper() != "SAT":
        return _unreadable(post, f"not_sat: {data.get('test')}", notify=notify)
    test_date = _date(data.get("test_date"))
    name = " ".join(str(data.get("student_name") or "").split())
    if test_date is None or not name:
        return _unreadable(post, "no_date_or_name", notify=notify)

    rw, math, total, scores_ok = check_scores(data)
    student = find_student(name)
    teachers = resolve_teachers(test_date=test_date, client_id=student["client_id"], user=student["user"], caption=post.caption)
    issues = list(teachers["issues"])
    if student["issue"]:
        issues.append(student["issue"])
    if not scores_ok:
        issues.append(SatResult.ISSUE_SCORES_INVALID)
    if not is_official_date(test_date):
        issues.append(SatResult.ISSUE_DATE_UNVERIFIED)

    with transaction.atomic():
        previous = post.result
        result, created = SatResult.objects.select_for_update().get_or_create(
            identity_key=student["key"], test_date=test_date, defaults={"student_name": name[:255]},
        )
        if created or not result.manually_edited:
            result.student_name = name[:255]
            result.student = student["user"]
            result.hollihop_client_id = student["client_id"]
            result.reading_writing, result.math, result.total = rw, math, total
            for subject in SUBJECTS:
                teacher = teachers[subject]
                setattr(result, f"{subject}_teacher", teacher[0] if teacher else None)
                setattr(result, f"{subject}_teacher_name", (teacher[1] if teacher else "")[:255])
            result.issues = sorted(set(issues))
            result.status = SatResult.STATUS_INCOMPLETE if result.issues else SatResult.STATUS_COMPLETE
            result.save()
        post.result = result
        post.status = SatResultPost.STATUS_DONE
        post.error = ""
        post.processed_at = timezone.now()
        post.save(update_fields=["result", "status", "error", "processed_at", "extraction", "attempts", "updated_at"])
        # The same photo read again now belongs to another sitting (e.g. the student was found later):
        # drop the old row if nothing else points at it.
        if previous and previous.pk != result.pk and not previous.manually_edited and not previous.posts.exists():
            previous.delete()
    if notify and result.status == SatResult.STATUS_INCOMPLETE:
        from .notify import notify_needs_manager

        notify_needs_manager(post)
    return post


def confirm_official_date(day, *, note="Confirmed from a score report"):
    """A manager confirms an SAT date once; every result waiting for it is checked again."""
    OfficialSatDate.objects.get_or_create(date=day, defaults={"is_confirmed": True, "note": note[:160]})
    changed = 0
    for result in SatResult.objects.filter(test_date=day, status=SatResult.STATUS_INCOMPLETE):
        if SatResult.ISSUE_DATE_UNVERIFIED in (result.issues or []):
            result.issues = [i for i in result.issues if i != SatResult.ISSUE_DATE_UNVERIFIED]
            result.status = SatResult.STATUS_INCOMPLETE if result.issues else SatResult.STATUS_COMPLETE
            result.save(update_fields=["issues", "status", "updated_at"])
            changed += 1
    return changed


def refresh_incomplete():
    """Re-check incomplete results from the stored reading (no new DeepSeek call), e.g. after Hollihop updates."""
    done = 0
    posts = SatResultPost.objects.filter(
        status=SatResultPost.STATUS_DONE, result__status=SatResult.STATUS_INCOMPLETE, result__manually_edited=False,
    ).select_related("result")
    for post in posts:
        process_post(post, reuse_extraction=True)
        done += 1
    return done
