"""V124: SAT score forecast from the student's practice tests.

* Level now, per section (Reading and Writing, Math): a weighted mean of the last three
  section scores (the newest counts most).
* Pace: the trend line of the section scores in the last 90 days (at least 3 scores over a
  week or more), damped and capped so one lucky test does not promise +200.
* Forecast at the exam date of the student's goal (or in 8 weeks), with a range that widens
  with fewer tests and a longer horizon. It is a guide, not a promise — the page says so.
"""
from __future__ import annotations

import math
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

SECTIONS = ("english", "math")
LOOKBACK_DAYS = 120
TREND_DAYS = 90
MAX_TESTS = 12
DEFAULT_HORIZON_DAYS = 56
DAMPING = 0.6
MAX_UP_PER_DAY = 2.5     # per section
MAX_DOWN_PER_DAY = 1.5
MAX_GAIN = 150           # per section over the horizon
MAX_LOSS = 60


def _round10(value):
    return int(round(value / 10.0) * 10)


def _section_scores(review):
    """{"english": score, "math": score} for one attempt (only the sections it had)."""
    from .views import _calculate_attempt_score

    result = None
    try:
        result = _calculate_attempt_score(review.user, review.test, review.attempt_id, classroom=review.classroom)
    except Exception:  # noqa: BLE001 - an odd old attempt must not break the page
        result = None
    sections = {}
    if result and result.get("sections"):
        for name in SECTIONS:
            part = result["sections"].get(name)
            if part and part.get("score"):
                sections[name] = int(part["score"])
    if len(sections) == 2 and review.score and sum(sections.values()) != review.score and 400 <= review.score <= 1600:
        # The saved score is what the student saw: split it in the same proportion as the sections.
        english = int(round(review.score * sections["english"] / sum(sections.values())))
        sections = {"english": english, "math": int(review.score) - english}
    if not sections and review.score:
        mode = getattr(review, "run_mode", "full_test") or "full_test"
        if mode in ("rw_only", "single_english_m1", "single_english_m2"):
            sections["english"] = int(review.score)
        elif mode in ("math_only", "single_math_m1", "single_math_m2"):
            sections["math"] = int(review.score)
    return sections


def _samples(user, now):
    from .models import Test, TestReview

    reviews = (
        TestReview.objects.filter(user=user, score__isnull=False, test__isnull=False, test__test_type=Test.TYPE_REGULAR,
                                  created_at__gte=now - timedelta(days=LOOKBACK_DAYS))
        .exclude(test_type__in=["makeup", "event", "placement"])
        .select_related("test", "classroom", "user").order_by("-created_at")[:MAX_TESTS]
    )
    samples = {name: [] for name in SECTIONS}
    used = 0
    for review in reversed(list(reviews)):
        sections = _section_scores(review)
        if sections:
            used += 1
        for name, score in sections.items():
            if 200 <= score <= 800:
                samples[name].append((review.created_at, score))
    return samples, used


def _level(points):
    recent = [score for _, score in points[-3:]]
    weights = list(range(1, len(recent) + 1))
    return sum(s * w for s, w in zip(recent, weights)) / sum(weights)


def _slope(points, now):
    """Points per day from the last TREND_DAYS, or 0 when there is not enough to tell."""
    window = [(when, score) for when, score in points if when >= now - timedelta(days=TREND_DAYS)]
    if len(window) < 3:
        return 0.0, None
    xs = [(when - window[0][0]).total_seconds() / 86400 for when, _ in window]
    if xs[-1] - xs[0] < 7:
        return 0.0, None
    ys = [score for _, score in window]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if not den:
        return 0.0, None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    residual = math.sqrt(sum((y - (my + slope * (x - mx))) ** 2 for x, y in zip(xs, ys)) / len(xs))
    return max(-MAX_DOWN_PER_DAY, min(MAX_UP_PER_DAY, slope * DAMPING)), residual


def forecast(user, now=None, use_cache=True):
    from .models import StudentGoalProfile, TestReview

    now = now or timezone.now()
    last = TestReview.objects.filter(user=user, score__isnull=False).order_by("-pk").values_list("pk", flat=True).first()
    goal = StudentGoalProfile.objects.filter(user=user).only("target_sat_score", "exam_date").first()
    key = f"sat:forecast:v1:{user.pk}:{last}:{getattr(goal, 'target_sat_score', '')}:{getattr(goal, 'exam_date', '')}:{now.date()}"
    if use_cache and (cached := cache.get(key)) is not None:
        return cached

    samples, used = _samples(user, now)
    today = timezone.localdate(now)
    exam_date = goal.exam_date if goal and goal.exam_date and goal.exam_date > today else None
    horizon = (exam_date - today).days if exam_date else DEFAULT_HORIZON_DAYS
    target = goal.target_sat_score if goal and goal.target_sat_score else None

    sections, spread = {}, []
    for name in SECTIONS:
        points = samples[name]
        if not points:
            continue
        level = _level(points)
        slope, residual = _slope(points, now)
        change = max(-MAX_LOSS, min(MAX_GAIN, slope * horizon))
        sections[name] = {
            "now": _round10(level),
            "forecast": _round10(min(800, max(200, level + change))),
            "pace_per_week": round(slope * 7),
            "tests": len(points),
        }
        spread.append(residual if residual is not None else 40.0)

    recent = sum(1 for points in samples.values() for when, _ in points if when >= now - timedelta(days=60))
    confidence = "high" if used >= 5 and recent >= 8 else "medium" if used >= 2 else "low"
    result = {
        "ready": len(sections) == 2,
        "sections": sections,
        "tests_used": used,
        "confidence": confidence,
        "exam_date": exam_date,
        "horizon_days": horizon,
        "target": target,
    }
    if result["ready"]:
        current = sections["english"]["now"] + sections["math"]["now"]
        projected = sections["english"]["forecast"] + sections["math"]["forecast"]
        width = max(30.0, math.sqrt(sum(s * s for s in spread)) + 10 * horizon / 30)
        if confidence == "low":
            width *= 1.5
        weeks = max(1.0, horizon / 7)
        pace = sections["english"]["pace_per_week"] + sections["math"]["pace_per_week"]
        result.update({
            "current": current,
            "forecast": projected,
            "low": max(400, _round10(projected - width)),
            "high": min(1600, _round10(projected + width)),
            "pace_per_week": pace,
            "weeks": round(weeks),
        })
        if target:
            gap = target - projected
            result["gap"] = gap
            result["on_track"] = gap <= 0
            result["needed_per_week"] = max(0, math.ceil((target - current) / weeks)) if target > current else 0
    if use_cache:
        cache.set(key, result, 30 * 60)
    return result
