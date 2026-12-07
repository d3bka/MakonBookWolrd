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

import hashlib
import logging
from datetime import date

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.integrations.hollihop.history import teachers_on
from apps.integrations.models import HollihopStudyPeriod, HollihopTeacherPeriod
from apps.sat.models import OfficialSatDate

from .extraction import ExtractorBadAnswer, read_score_report
from .models import SatResult, SatResultPost, SatResultTopic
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


def remember_topic(chat_id, topic_id, name=""):
    """V138: the topic row (created on first sight); a Telegram name updates it and the cities of its results."""
    if topic_id is None:
        return None
    topic, _created = SatResultTopic.objects.get_or_create(chat_id=chat_id, topic_id=topic_id)
    name = " ".join(str(name or "").split())[:128]
    if name and name != topic.name:
        old_label = topic.label
        topic.name = name
        topic.save(update_fields=["name", "updated_at"])
        relabel_city(topic, old_label)
    return topic


def relabel_city(topic, old_label):
    """After a topic is renamed (in Telegram or by a manager), its results follow — unless a manager set the city."""
    new_label = topic.label
    if new_label == old_label:
        return 0
    ids = SatResultPost.objects.filter(chat_id=topic.chat_id, topic_id=topic.topic_id).exclude(result=None).values("result_id")
    return SatResult.objects.filter(pk__in=ids, city=old_label).update(city=new_label)


def set_topic(topic, *, city=None, kind=None):
    """V138: a manager names the city of a topic or says what it holds. Returns the posts to read again.

    Results keep following the topic's label (unless a manager set their city by hand). When the kind
    changes, the topic's posts that were not turned into results are read again as that kind."""
    topic.refresh_from_db()  # the bot may have renamed it meanwhile
    old_label, old_kind = topic.label, topic.effective_kind
    if city is not None:
        topic.city = " ".join(str(city).split())[:80]
    if kind is not None:
        if kind not in ("", SatResultTopic.KIND_SAT, SatResultTopic.KIND_DTM, SatResultTopic.KIND_SKIP):
            raise ValueError("Unknown topic kind.")
        topic.kind = kind
    topic.save()
    relabel_city(topic, old_label)
    new_kind = topic.effective_kind
    if new_kind == old_kind or new_kind == SatResultTopic.KIND_SKIP:
        return []
    post_kind = SatResultPost.KIND_DTM if new_kind == SatResultTopic.KIND_DTM else SatResultPost.KIND_SAT
    posts = SatResultPost.objects.filter(chat_id=topic.chat_id, topic_id=topic.topic_id, result=None).exclude(
        status=SatResultPost.STATUS_IGNORED).exclude(kind=post_kind)
    ids = list(posts.values_list("pk", flat=True))
    SatResultPost.objects.filter(pk__in=ids).update(kind=post_kind, status=SatResultPost.STATUS_PENDING, attempts=0,
                                                    error="")
    return ids


def fill_cities(chat_id):
    """V138: results without a city get the city of the topic their photo was posted in."""
    filled = 0
    for topic in SatResultTopic.objects.filter(chat_id=chat_id):
        if topic.label and topic.effective_kind == SatResultTopic.KIND_SAT:
            ids = SatResultPost.objects.filter(chat_id=chat_id, topic_id=topic.topic_id).exclude(result=None).values("result_id")
            filled += SatResult.objects.filter(pk__in=ids, city="").update(city=topic.label)
    return filled


def topic_of(post):
    if post.topic_id is None:
        return None
    return SatResultTopic.objects.filter(chat_id=post.chat_id, topic_id=post.topic_id).first()


def receive_post(*, chat_id, message_id, image_bytes=None, filename="report.jpg", caption="", posted_at=None,
                 file_unique_id="", source="telegram", topic_id=None, kind=SatResultPost.KIND_SAT):
    """Store (or update, for an edited message) one photo or PDF. Returns (post, needs_processing).

    V138: the topic it came from and its kind; a university-admission (DTM) post may be text only."""
    image_bytes, filename = report_image(image_bytes, filename)
    with transaction.atomic():
        post, created = SatResultPost.objects.select_for_update().get_or_create(
            chat_id=chat_id, message_id=message_id,
            defaults={"caption": caption or "", "posted_at": posted_at or timezone.now(), "source": source,
                      "file_unique_id": file_unique_id or "", "topic_id": topic_id, "kind": kind},
        )
        changed = created
        if not created and (caption or "") != post.caption:
            post.caption = caption or ""
            changed = True
        if not created and topic_id is not None and post.topic_id != topic_id:
            post.topic_id = topic_id
        if image_bytes and (created or (file_unique_id and file_unique_id != post.file_unique_id) or not post.image):
            post.image.save(filename, ContentFile(image_bytes), save=False)
            post.file_unique_id = file_unique_id or post.file_unique_id
            post.content_hash = hashlib.sha256(image_bytes).hexdigest()
            post.extraction = {}
            changed = True
        readable = bool(post.image) or (post.kind == SatResultPost.KIND_DTM and post.caption.strip())
        if not readable:
            post.status = SatResultPost.STATUS_IGNORED
        elif changed:
            post.status = SatResultPost.STATUS_PENDING
            post.attempts = 0
        post.save()
    return post, changed and bool(readable)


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


def branch_on(*, test_date, client_id=None, user=None):
    """V138: the branch of the student's SAT group on that date (Math group first), or ""."""
    if client_id is None and user is None:
        return ""
    items = teachers_on(on_date=test_date, client_id=client_id, user=user)
    for subject in SUBJECTS:
        item = items.get(subject)
        if item is not None and item.group.office:
            return item.group.office
    return ""


def resolve_teachers(*, test_date, client_id=None, user=None, caption=""):
    """{"math": (user, name) | None, "english": ..., "issues": [...], "branch": "…"}."""
    found = {subject: None for subject in SUBJECTS}
    branch = ""
    if client_id is not None or user is not None:
        for subject, item in teachers_on(on_date=test_date, client_id=client_id, user=user).items():
            if item is not None:
                found[subject] = (item.teacher, item.display_name)
                branch = branch or item.group.office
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
    return {**found, "issues": sorted(set(issues)), "branch": branch}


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


def _set_aside(post, error):
    """V138: not an SAT score report (a meme, a PSAT, an IELTS…): kept quietly, nobody is notified."""
    post.status = SatResultPost.STATUS_NOT_REPORT
    post.error = error[:300]
    post.processed_at = timezone.now()
    post.save(update_fields=["status", "error", "processed_at", "extraction", "attempts", "updated_at"])
    return post


def _twin(post):
    """V138: the same picture posted again (same bytes or the same Telegram file) that was already read."""
    query = Q(pk__in=[])
    if post.content_hash:
        query |= Q(content_hash=post.content_hash)
    if post.file_unique_id:
        query |= Q(file_unique_id=post.file_unique_id)
    if not post.content_hash and not post.file_unique_id:
        return None
    return (SatResultPost.objects.filter(query).exclude(pk=post.pk).exclude(extraction={})
            .order_by("-processed_at", "-id").first())


BIG_GAIN, BIG_DROP = 300, 200


def sitting_issues(*, identity_key, test_date, total, student_found, teachers):
    """V138: the checks that need the student's other sittings or today's date."""
    issues = []
    if test_date > timezone.localdate():
        issues.append(SatResult.ISSUE_DATE_FUTURE)
    if student_found and teachers.get("math") is None and teachers.get("english") is None:
        issues.append(SatResult.ISSUE_TEACHER_MISSING)
    if total and not identity_key.startswith("n:"):
        before = (SatResult.objects.filter(identity_key=identity_key, test_date__lt=test_date).exclude(total=None)
                  .order_by("-test_date").values_list("total", flat=True).first())
        if before and (total - before > BIG_GAIN or before - total > BIG_DROP):
            issues.append(SatResult.ISSUE_BIG_CHANGE)
    return issues


def process_post(post, *, reuse_extraction=False):
    """Read the photo and create/update its SatResult. ExtractorUnavailable propagates (retry later)."""
    if post.kind == SatResultPost.KIND_DTM:
        return post  # university admissions are read by their own reader (V139)
    if not post.image:
        post.status = SatResultPost.STATUS_IGNORED
        post.save(update_fields=["status", "updated_at"])
        return post
    data = post.extraction if (reuse_extraction and post.extraction) else None
    notify = data is None  # a fresh reading; nightly re-checks and manual entries do not notify again
    if data is None:
        twin = _twin(post)
        if twin is not None:  # posted again: no second DeepSeek call, no second notice
            data, notify = dict(twin.extraction), False
            post.extraction = data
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
        return _set_aside(post, "not_a_score_report")
    if str(data.get("test") or "SAT").strip().upper() != "SAT":
        return _set_aside(post, f"not_sat: {data.get('test')}")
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
    issues += sitting_issues(identity_key=student["key"], test_date=test_date, total=total if scores_ok else None,
                             student_found=not student["issue"], teachers=teachers)
    topic = topic_of(post)
    city = topic.label if topic else ""

    with transaction.atomic():
        previous = post.result
        result, created = SatResult.objects.select_for_update().get_or_create(
            identity_key=student["key"], test_date=test_date, defaults={"student_name": name[:255]},
        )
        if (city and not result.city) or (teachers["branch"] and not result.branch):
            result.city = result.city or city
            result.branch = result.branch or teachers["branch"]
            if not created and result.manually_edited:
                result.save(update_fields=["city", "branch", "updated_at"])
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


def fill_branches():
    """V138: after the nightly Hollihop history sync — results without a branch get their group's branch."""
    filled = 0
    for result in SatResult.objects.filter(branch="").exclude(hollihop_client_id=None, student=None):
        branch = branch_on(test_date=result.test_date, client_id=result.hollihop_client_id, user=result.student)
        if branch:
            SatResult.objects.filter(pk=result.pk).update(branch=branch[:120])
            filled += 1
    return filled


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
