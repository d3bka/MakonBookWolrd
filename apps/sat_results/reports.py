"""V131: searching SAT results and a student's history.

* Search by a student's name, or by a teacher's name. A teacher sees only their own subject:
  a Math teacher's rows show the Math score, an English teacher's rows show Reading & Writing,
  even when the two teachers share a student.
* Every row knows the student's previous sitting, so "first 1210, then +120 (R&W +50, Math +70)"
  is visible right in the list; the history page adds the superscore (best R&W + best Math).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from django.db.models import Q

from .models import SatResult
from .names import name_matches

SECTIONS = (("reading_writing", "R&W"), ("math", "Math"))


@dataclass
class Row:
    result: SatResult
    sitting: int = 1                 # 1 = the student's first SAT in MakonBook
    previous: SatResult | None = None
    subject: str = ""                # "math" / "english" when listing a teacher's results
    deltas: dict = field(default_factory=dict)

    @property
    def subject_score(self):
        if self.subject == "math":
            return self.result.math
        if self.subject == "english":
            return self.result.reading_writing
        return None

    @property
    def subject_delta(self):
        return self.deltas.get("math" if self.subject == "math" else "reading_writing") if self.subject else None


def _delta(new, old):
    return None if new is None or old is None else new - old


def _attach_history(rows):
    """Sitting number, previous sitting and the change per section for every row."""
    keys = {row.result.identity_key for row in rows}
    by_key = defaultdict(list)
    for result in SatResult.objects.filter(identity_key__in=keys).order_by("test_date", "pk"):
        by_key[result.identity_key].append(result)
    for row in rows:
        sittings = by_key[row.result.identity_key]
        index = next((i for i, item in enumerate(sittings) if item.pk == row.result.pk), 0)
        row.sitting = index + 1
        row.previous = sittings[index - 1] if index else None
        if row.previous:
            row.deltas = {
                "reading_writing": _delta(row.result.reading_writing, row.previous.reading_writing),
                "math": _delta(row.result.math, row.previous.math),
                "total": _delta(row.result.total, row.previous.total),
            }
    return rows


def teacher_names_matching(query):
    """Teacher names in the results that match the query, Latin or Cyrillic."""
    query = " ".join(str(query or "").split())
    if len(query) < 2:
        return []
    names = set(SatResult.objects.exclude(math_teacher_name="").values_list("math_teacher_name", flat=True).distinct())
    names |= set(SatResult.objects.exclude(english_teacher_name="").values_list("english_teacher_name", flat=True).distinct())
    return sorted(n for n in names if name_matches(query, n))


def search(*, query="", date_from=None, date_to=None, min_total=None, status="complete"):
    """(rows, mode, teachers). mode is "teacher" when the query is a teacher's name."""
    query = " ".join(str(query or "").split())
    results = SatResult.objects.select_related("student", "math_teacher", "english_teacher")
    if status in (SatResult.STATUS_COMPLETE, SatResult.STATUS_INCOMPLETE):
        results = results.filter(status=status)
    if date_from:
        results = results.filter(test_date__gte=date_from)
    if date_to:
        results = results.filter(test_date__lte=date_to)
    if min_total:
        results = results.filter(total__gte=min_total)
    results = results.order_by("-test_date", "student_name")

    teachers = teacher_names_matching(query)
    if teachers:
        rows = []
        for result in results.filter(Q(math_teacher_name__in=teachers) | Q(english_teacher_name__in=teachers)):
            if result.math_teacher_name in teachers:
                rows.append(Row(result=result, subject="math"))
            if result.english_teacher_name in teachers:
                rows.append(Row(result=result, subject="english"))
        return _attach_history(rows), "teacher", teachers
    if query:
        results = [
            r for r in results
            if name_matches(query, r.student_name)
            or (r.student is not None and name_matches(query, f"{r.student.first_name} {r.student.last_name}"))
        ]
    return _attach_history([Row(result=result) for result in results]), "student", []


def summary(rows, mode):
    """Numbers above the table."""
    results = list({row.result.pk: row.result for row in rows}.values())
    totals = [r.total for r in results if r.total]
    data = {
        "results": len(results),
        "students": len({r.identity_key for r in results}),
        "average_total": round(sum(totals) / len(totals)) if totals else None,
        "best_total": max(totals) if totals else None,
    }
    if mode == "teacher":
        scores = [row.subject_score for row in rows if row.subject_score]
        gains = [row.subject_delta for row in rows if row.subject_delta is not None]
        data["average_section"] = round(sum(scores) / len(scores)) if scores else None
        data["average_gain"] = round(sum(gains) / len(gains)) if gains else None
        data["retakes"] = len(gains)
    return data


def history(identity_key):
    """A student's sittings (oldest first) with changes, the superscore and the overall progress."""
    sittings = list(SatResult.objects.filter(identity_key=identity_key).order_by("test_date", "pk")
                    .select_related("student", "math_teacher", "english_teacher"))
    rows = _attach_history([Row(result=result) for result in sittings])
    best = {}
    for code, _label in SECTIONS:
        scored = [r for r in sittings if getattr(r, code)]
        if scored:
            top = max(scored, key=lambda r: (getattr(r, code), r.test_date))
            best[code] = {"score": getattr(top, code), "date": top.test_date}
    superscore = None
    if len(best) == 2:
        superscore = {"total": best["reading_writing"]["score"] + best["math"]["score"], **best}
    progress = None
    if len(sittings) > 1 and sittings[0].total and sittings[-1].total:
        first, last = sittings[0], sittings[-1]
        progress = {
            "total": last.total - first.total,
            "reading_writing": _delta(last.reading_writing, first.reading_writing),
            "math": _delta(last.math, first.math),
            "first": first, "last": last,
        }
    return {"rows": rows, "superscore": superscore, "progress": progress,
            "name": sittings[-1].student_name if sittings else "",
            "student": next((r.student for r in sittings if r.student), None)}


def parse_date(value):
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
