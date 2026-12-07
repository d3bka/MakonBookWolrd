"""V130: what a manager can do with a result that needs attention.

Every action leaves the result consistent: issues it solves are removed, and the result is
complete as soon as no issue is left. A manager's numbers and teachers are marked
"manually edited", so a later photo of the same sitting never overwrites them.
V138: any result can be edited (not only the ones to fix), and every change is written down
(SatResultChange: who, when, from what to what).
"""
from __future__ import annotations

from datetime import date

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import SatResult, SatResultChange, SatResultPost
from .names import similarity
from .pipeline import (
    SUBJECTS, _student_candidates, branch_on, check_scores, confirm_official_date, is_official_date, process_post,
    resolve_teachers,
)

STUDENT_ISSUES = (SatResult.ISSUE_STUDENT_NOT_FOUND, SatResult.ISSUE_STUDENT_AMBIGUOUS)
TEACHER_ISSUES = (SatResult.ISSUE_TEACHER_MISSING, SatResult.ISSUE_CAPTION_TEACHER_UNKNOWN)
ISSUE_TEXT = {
    SatResult.ISSUE_STUDENT_NOT_FOUND: "Student not found in Hollihop or MakonBook",
    SatResult.ISSUE_STUDENT_AMBIGUOUS: "Several students have a similar name",
    SatResult.ISSUE_DATE_UNVERIFIED: "This date is not in the list of official SAT dates",
    SatResult.ISSUE_SCORES_INVALID: "The scores do not add up (200-800 per section, total = R&W + Math)",
    SatResult.ISSUE_CAPTION_TEACHER_UNKNOWN: "The teacher named in the caption was not found",
    SatResult.ISSUE_TEACHER_MISSING: "No Math or English teacher found in Hollihop on the SAT date",
    SatResult.ISSUE_DATE_FUTURE: "The SAT date is in the future (probably misread)",
    SatResult.ISSUE_BIG_CHANGE: "A very big change from the previous SAT (+300 or −200): check the student and the scores",
}
SNAPSHOT_FIELDS = ("student_name", "test_date", "reading_writing", "math", "total", "math_teacher_name",
                   "english_teacher_name", "city", "branch", "status", "identity_key")


def snapshot(result):
    data = {}
    for name in SNAPSHOT_FIELDS:
        value = getattr(result, name)
        data[name] = value.isoformat() if isinstance(value, date) else value
    return data


def _log(result, by, action, before, *, deleted=False):
    after = {} if deleted else snapshot(result)
    if not deleted:
        changed = {k for k in after if before.get(k) != after.get(k)}
        if not changed and action not in ("accept", "no_teacher", "confirm_date"):
            return None
        before = {k: v for k, v in before.items() if k in changed} or before
        after = {k: v for k, v in after.items() if k in changed} or after
    return SatResultChange.objects.create(
        result=None if deleted else result, student_name=(before.get("student_name") or result.student_name)[:255],
        test_date=result.test_date, user=by if getattr(by, "is_authenticated", False) else None,
        action=action[:40], before=before, after=after,
    )


def _save_status(result, issues, *, manual=False):
    result.issues = sorted(set(issues))
    result.status = SatResult.STATUS_INCOMPLETE if result.issues else SatResult.STATUS_COMPLETE
    if manual:
        result.manually_edited = True
    result.save()
    return result


def _has_teacher(result):
    return bool(result.math_teacher_name or result.english_teacher_name)


def student_suggestions(result, limit=5):
    """[{key, name, score, client_id, user_id}] closest to the name on the report."""
    best = {}
    for key, name, client_id, user_id in _student_candidates():
        score = similarity(result.student_name, name)
        if score >= 0.5 and score > best.get(key, {}).get("score", 0):
            best[key] = {"key": key, "name": name, "score": round(score, 2), "client_id": client_id, "user_id": user_id}
    return sorted(best.values(), key=lambda item: item["score"], reverse=True)[:limit]


def _identity(key):
    """(client_id, user) for a "c:…" / "u:…" key."""
    User = get_user_model()
    kind, _, value = key.partition(":")
    if kind == "c" and value.isdigit():
        client_id = int(value)
        user = User.objects.filter(profile__hollihop_client_id=client_id).first()
        return client_id, user
    if kind == "u" and value.isdigit():
        return None, User.objects.filter(pk=int(value)).first()
    raise ValueError("unknown student key")


@transaction.atomic
def assign_student(result, key, *, by=None):
    """Link the result to a student (or keep it by the printed name). Returns the row that holds it now."""
    before = snapshot(result)
    issues = [i for i in result.issues if i not in STUDENT_ISSUES]
    if key == "keep_name":
        issues = [i for i in issues if i != SatResult.ISSUE_TEACHER_MISSING]
        _save_status(result, issues)
        _log(result, by, "student", before)
        return result
    client_id, user = _identity(key)
    existing = SatResult.objects.filter(identity_key=key, test_date=result.test_date).exclude(pk=result.pk).first()
    if existing is not None:  # this sitting is already there: merge into it instead of a duplicate
        SatResultPost.objects.filter(result=result).update(result=existing)
        _log(result, by, "merged", before, deleted=True)
        result.delete()
        return existing
    result.identity_key, result.hollihop_client_id, result.student = key, client_id, user
    if not result.manually_edited:
        caption = " ".join(result.posts.values_list("caption", flat=True))
        teachers = resolve_teachers(test_date=result.test_date, client_id=client_id, user=user, caption=caption)
        for subject in SUBJECTS:
            teacher = teachers[subject]
            setattr(result, f"{subject}_teacher", teacher[0] if teacher else None)
            setattr(result, f"{subject}_teacher_name", (teacher[1] if teacher else "")[:255])
    if not result.branch:
        result.branch = branch_on(test_date=result.test_date, client_id=client_id, user=user)[:120]
    issues = [i for i in issues if i != SatResult.ISSUE_TEACHER_MISSING]
    if not _has_teacher(result):
        issues.append(SatResult.ISSUE_TEACHER_MISSING)
    _save_status(result, issues)
    _log(result, by, "student", before)
    return result


def set_scores(result, reading_writing, math, *, by=None):
    rw, m, total, ok = check_scores({"reading_writing": reading_writing, "math": math})
    if not ok:
        raise ValueError("Each section is 200-800 in steps of 10.")
    before = snapshot(result)
    result.reading_writing, result.math, result.total = rw, m, total
    _save_status(result, [i for i in result.issues if i not in (SatResult.ISSUE_SCORES_INVALID, SatResult.ISSUE_BIG_CHANGE)],
                 manual=True)
    _log(result, by, "scores", before)
    return result


def _apply_teachers(result, math_teacher, english_teacher):
    for subject, teacher in (("math", math_teacher), ("english", english_teacher)):
        setattr(result, f"{subject}_teacher", teacher)
        setattr(result, f"{subject}_teacher_name", (teacher.get_full_name() or teacher.username)[:255] if teacher else "")


def set_teachers(result, *, math_teacher=None, english_teacher=None, by=None):
    before = snapshot(result)
    _apply_teachers(result, math_teacher, english_teacher)
    issues = [i for i in result.issues if i != SatResult.ISSUE_CAPTION_TEACHER_UNKNOWN]
    if _has_teacher(result):
        issues = [i for i in issues if i != SatResult.ISSUE_TEACHER_MISSING]
    _save_status(result, issues, manual=True)
    _log(result, by, "teachers", before)
    return result


def no_teacher(result, *, by=None):
    """V138: the student had no MakonBook teacher for this SAT (studied alone, left earlier): that is fine."""
    before = snapshot(result)
    _save_status(result, [i for i in result.issues if i not in TEACHER_ISSUES], manual=True)
    _log(result, by, "no_teacher", before)
    return result


def confirm_date(result, *, by=None):
    before = snapshot(result)
    confirm_official_date(result.test_date)
    result.refresh_from_db()
    _log(result, by, "confirm_date", before)
    return result


def accept_as_is(result, *, by=None):
    before = snapshot(result)
    _save_status(result, [], manual=True)
    _log(result, by, "accept", before)
    return result


def discard(result, *, by=None):
    """Not a real result (a duplicate photo, someone else's report): drop it, keep the photos as ignored."""
    before = snapshot(result)
    with transaction.atomic():
        SatResultPost.objects.filter(result=result).update(result=None, status=SatResultPost.STATUS_IGNORED)
        _log(result, by, "delete", before, deleted=True)
        result.delete()


KEEP = object()  # update_result: leave this teacher as it is (e.g. a Hollihop teacher without an account)


@transaction.atomic
def update_result(result, *, by=None, student_name=None, test_date=None, reading_writing=None, math=None, city=None,
                  branch=None, math_teacher=KEEP, english_teacher=KEEP):
    """V138: the edit page — any field of a result already in MakonBook, checked like a new one.

    Fields left None are kept; a teacher left KEEP is kept, None means "no teacher"."""
    before = snapshot(result)
    issues = set(result.issues or [])
    if student_name is not None:
        name = " ".join(str(student_name).split())
        if not name:
            raise ValueError("The name cannot be empty.")
        result.student_name = name[:255]
    if test_date is not None and test_date != result.test_date:
        if not isinstance(test_date, date):
            raise ValueError("A test date is needed.")
        if SatResult.objects.filter(identity_key=result.identity_key, test_date=test_date).exclude(pk=result.pk).exists():
            raise ValueError(f"This student already has an SAT on {test_date:%d.%m.%Y}: remove one of the two instead.")
        result.test_date = test_date
        issues.discard(SatResult.ISSUE_DATE_UNVERIFIED)
        issues.discard(SatResult.ISSUE_DATE_FUTURE)
        if not is_official_date(test_date):
            issues.add(SatResult.ISSUE_DATE_UNVERIFIED)
        if test_date > timezone.localdate():
            issues.add(SatResult.ISSUE_DATE_FUTURE)
    if reading_writing is not None or math is not None:
        rw, m, total, ok = check_scores({
            "reading_writing": result.reading_writing if reading_writing is None else reading_writing,
            "math": result.math if math is None else math,
        })
        if not ok:
            raise ValueError("Each section is 200-800 in steps of 10.")
        if (rw, m) != (result.reading_writing, result.math):
            result.reading_writing, result.math, result.total = rw, m, total
            issues.discard(SatResult.ISSUE_SCORES_INVALID)
            issues.discard(SatResult.ISSUE_BIG_CHANGE)  # the manager has looked at the numbers
    if city is not None:
        result.city = " ".join(str(city).split())[:80]
    if branch is not None:
        result.branch = " ".join(str(branch).split())[:120]
    if math_teacher is not KEEP or english_teacher is not KEEP:
        for subject, teacher in (("math", math_teacher), ("english", english_teacher)):
            if teacher is not KEEP:
                setattr(result, f"{subject}_teacher", teacher)
                setattr(result, f"{subject}_teacher_name",
                        (teacher.get_full_name() or teacher.username)[:255] if teacher else "")
        issues.discard(SatResult.ISSUE_CAPTION_TEACHER_UNKNOWN)
        if _has_teacher(result):
            issues.discard(SatResult.ISSUE_TEACHER_MISSING)
    _save_status(result, issues, manual=True)
    _log(result, by, "edit", before)
    return result


def enter_post_manually(post, *, student_name, test_date, reading_writing, math, by=None):
    """A photo the reader could not read: the manager types what is on it, then the normal checks run."""
    if not isinstance(test_date, date):
        raise ValueError("A test date is needed.")
    _rw, _m, _total, ok = check_scores({"reading_writing": reading_writing, "math": math})
    if not ok or not " ".join(str(student_name or "").split()):
        raise ValueError("A name and both section scores (200-800, steps of 10) are needed.")
    post.extraction = {
        "is_score_report": True, "test": "SAT", "student_name": student_name, "test_date": test_date.isoformat(),
        "reading_writing": int(reading_writing), "math": int(math), "total": int(reading_writing) + int(math),
        "entered_by_manager": True,
    }
    post.save(update_fields=["extraction", "updated_at"])
    process_post(post, reuse_extraction=True)
    post.refresh_from_db()
    if post.result:
        post.result.manually_edited = True
        post.result.save(update_fields=["manually_edited", "updated_at"])
        _log(post.result, by, "typed_in", {})
    return post


def ignore_post(post, *, by=None):
    post.status = SatResultPost.STATUS_IGNORED
    post.save(update_fields=["status", "updated_at"])
    return post
