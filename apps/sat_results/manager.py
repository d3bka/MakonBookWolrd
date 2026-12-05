"""V130: what a manager can do with a result that needs attention.

Every action leaves the result consistent: issues it solves are removed, and the result is
complete as soon as no issue is left. A manager's numbers and teachers are marked
"manually edited", so a later photo of the same sitting never overwrites them.
"""
from __future__ import annotations

from datetime import date

from django.contrib.auth import get_user_model
from django.db import transaction

from .models import SatResult, SatResultPost
from .names import similarity
from .pipeline import SUBJECTS, _student_candidates, check_scores, confirm_official_date, process_post, resolve_teachers

STUDENT_ISSUES = (SatResult.ISSUE_STUDENT_NOT_FOUND, SatResult.ISSUE_STUDENT_AMBIGUOUS)
ISSUE_TEXT = {
    SatResult.ISSUE_STUDENT_NOT_FOUND: "Student not found in Hollihop or MakonBook",
    SatResult.ISSUE_STUDENT_AMBIGUOUS: "Several students have a similar name",
    SatResult.ISSUE_DATE_UNVERIFIED: "This date is not in the list of official SAT dates",
    SatResult.ISSUE_SCORES_INVALID: "The scores do not add up (200-800 per section, total = R&W + Math)",
    SatResult.ISSUE_CAPTION_TEACHER_UNKNOWN: "The teacher named in the caption was not found",
}


def _save_status(result, issues, *, manual=False):
    result.issues = sorted(set(issues))
    result.status = SatResult.STATUS_INCOMPLETE if result.issues else SatResult.STATUS_COMPLETE
    if manual:
        result.manually_edited = True
    result.save()
    return result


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
def assign_student(result, key):
    """Link the result to a student (or keep it by the printed name). Returns the row that holds it now."""
    issues = [i for i in result.issues if i not in STUDENT_ISSUES]
    if key == "keep_name":
        return _save_status(result, issues)
    client_id, user = _identity(key)
    existing = SatResult.objects.filter(identity_key=key, test_date=result.test_date).exclude(pk=result.pk).first()
    if existing is not None:  # this sitting is already there: merge into it instead of a duplicate
        SatResultPost.objects.filter(result=result).update(result=existing)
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
    return _save_status(result, issues)


def set_scores(result, reading_writing, math):
    rw, m, total, ok = check_scores({"reading_writing": reading_writing, "math": math})
    if not ok:
        raise ValueError("Each section is 200-800 in steps of 10.")
    result.reading_writing, result.math, result.total = rw, m, total
    return _save_status(result, [i for i in result.issues if i != SatResult.ISSUE_SCORES_INVALID], manual=True)


def set_teachers(result, *, math_teacher=None, english_teacher=None):
    for subject, teacher in (("math", math_teacher), ("english", english_teacher)):
        setattr(result, f"{subject}_teacher", teacher)
        setattr(result, f"{subject}_teacher_name", (teacher.get_full_name() or teacher.username) if teacher else "")
    return _save_status(result, [i for i in result.issues if i != SatResult.ISSUE_CAPTION_TEACHER_UNKNOWN], manual=True)


def confirm_date(result):
    confirm_official_date(result.test_date)
    result.refresh_from_db()
    return result


def accept_as_is(result):
    return _save_status(result, [], manual=True)


def discard(result):
    """Not a real result (a duplicate photo, someone else's report): drop it, keep the photos as ignored."""
    SatResultPost.objects.filter(result=result).update(result=None, status=SatResultPost.STATUS_IGNORED)
    result.delete()


def enter_post_manually(post, *, student_name, test_date, reading_writing, math):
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
    return post


def ignore_post(post):
    post.status = SatResultPost.STATUS_IGNORED
    post.save(update_fields=["status", "updated_at"])
    return post
