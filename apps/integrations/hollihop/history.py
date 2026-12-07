"""V128: Hollihop history for SAT results — who taught a student Math and English on a date.

The regular sync (sync.py) mirrors only the *current* groups and students. SAT results arrive
weeks after the exam and old results go back years, so this module keeps a separate archive:

* HollihopGroupHistory — every group (also finished ones) with its discipline -> subject;
* HollihopTeacherPeriod — who taught the group and when (GetEdUnits -> ScheduleItems);
* HollihopStudyPeriod — when each student was in the group (GetEdUnitStudents), kept after
  the student leaves.

It reads Hollihop only and never creates classrooms, accounts or memberships.
Field names follow Hollihop API 2.0; dates are read defensively (top-level BeginDate/EndDate,
else the StudyUnits list), and every run stores a coverage report (HollihopSyncState
cursor_state["sat_history"]) so a missing field shows up at once instead of silently.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.base.models import UserProfile
from apps.integrations.models import (
    HollihopGroupHistory,
    HollihopStudyPeriod,
    HollihopSyncState,
    HollihopTeacherPeriod,
)

from .normalization import safe_text

# SAT is often taken a few weeks after the course ends: a group that ended up to this many
# days before the exam still counts as the student's group for that exam.
LOOKBACK_DAYS = 180

_MATH = re.compile(r"math|матем|matem|алгеб|algebr", re.I)
_ENGLISH = re.compile(r"english|англ|ingliz|reading|writing|verbal|\br\s*&\s*w\b|\brw\b|\beng\b", re.I)
_SAT = re.compile(r"\bsat\b|\bсат\b", re.I)


def subject_for(discipline, name=""):
    """Guess the subject from the discipline (or the group name when the discipline is empty)."""
    text = (discipline or "").strip() or (name or "")
    math, english = bool(_MATH.search(text)), bool(_ENGLISH.search(text))
    if math and english:
        return HollihopGroupHistory.SUBJECT_BOTH
    if math:
        return HollihopGroupHistory.SUBJECT_MATH
    if english:
        return HollihopGroupHistory.SUBJECT_ENGLISH
    return ""


def _date(value):
    text = str(value or "").strip()[:10]
    return parse_date(text) if text else None


def _discipline(row):
    value = row.get("Discipline")
    if isinstance(value, dict):  # some tenants return {"Id": .., "Name": ..}
        value = value.get("Name")
    if not value and isinstance(row.get("Disciplines"), list) and row["Disciplines"]:
        first = row["Disciplines"][0]
        value = first.get("Name") if isinstance(first, dict) else first
    return safe_text(value, 255)


def _office(row):
    """V138: the group's branch. GetEdUnits gives OfficesAndCompanies: [{"Id": .., "Name": ..}]; other shapes
    (a dict, a plain name, OfficeOrCompanyName) are read too."""
    value = row.get("OfficesAndCompanies") or row.get("Offices") or row.get("Office") or row.get("OfficeOrCompanyName")
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, list):
        names = [str(item.get("Name") or "").strip() if isinstance(item, dict) else str(item).strip() for item in value]
        value = ", ".join(dict.fromkeys(n for n in names if n))
    return safe_text(value, 120)


def _relation_dates(row):
    """(begin, end, has_dates) of a GetEdUnitStudents row; end None means still studying."""
    begin, end = _date(row.get("BeginDate")), _date(row.get("EndDate"))
    if begin or end:
        return begin, end, True
    units = [u for u in (row.get("StudyUnits") or []) if isinstance(u, dict)]
    begins = [d for d in (_date(u.get("BeginDate")) for u in units) if d]
    ends = [_date(u.get("EndDate")) for u in units]
    if begins or any(ends):
        return (min(begins) if begins else None), (None if (not ends or None in ends) else max(ends)), True
    return None, None, False


def _teacher_name(row):
    parts = [safe_text(row.get(key), 150) for key in ("LastName", "FirstName", "MiddleName")]
    return " ".join(p for p in parts if p) or safe_text(row.get("Name"), 255)


def sync_history(*, client=None, now=None):
    """Download groups, their schedules and all student relations into the archive. Returns the report."""
    from apps.sat.models import Classroom

    from .sync import HollihopSyncEngine

    engine = HollihopSyncEngine(client=client)
    client = engine.client
    corporative = engine.corporative_filter
    now = now or timezone.now()

    # statuses=None: every group, finished ones included (the regular sync asks only for current ones).
    edunits = engine._filter_edunits_by_learning_type(
        client.get_ed_units(corporative=corporative, learning_types=engine.allowed_learning_types)
    )
    relations = client.get_ed_unit_students(corporative=corporative, query_days=False)
    teacher_names = {}
    for row in client.get_teachers():
        try:
            teacher_names[int(row["Id"])] = _teacher_name(row)
        except (KeyError, TypeError, ValueError):
            continue

    teacher_users = dict(
        UserProfile.objects.filter(hollihop_teacher_id__isnull=False).values_list("hollihop_teacher_id", "user_id")
    )
    student_users = dict(
        UserProfile.objects.filter(hollihop_client_id__isnull=False).values_list("hollihop_client_id", "user_id")
    )
    classrooms = dict(Classroom.objects.filter(hollihop_edunit_id__isnull=False).values_list("hollihop_edunit_id", "id"))

    report = {
        "at": now.isoformat(), "groups": 0, "groups_with_discipline": 0, "groups_by_subject": {},
        "disciplines": {}, "statuses": {}, "teacher_periods": 0, "relations": 0, "relations_with_dates": 0,
        "relations_skipped": 0, "students_linked": 0,
    }
    disciplines, statuses, subjects = Counter(), Counter(), Counter()
    groups = {g.edunit_id: g for g in HollihopGroupHistory.objects.all()}

    with transaction.atomic():
        for row in edunits:
            try:
                edunit_id = int(row.get("Id"))
            except (TypeError, ValueError):
                continue
            name = safe_text(row.get("Name"), 255)
            discipline = _discipline(row)
            status = safe_text(row.get("Status") or row.get("_status"), 40)
            disciplines[discipline or "(empty)"] += 1
            statuses[status or "(empty)"] += 1
            values = {
                "name": name, "discipline": discipline, "status": status, "subject": subject_for(discipline, name),
                "is_sat": bool(_SAT.search(f"{discipline} {name}")), "classroom_id": classrooms.get(edunit_id),
                "office": _office(row), "synced_at": now,
            }
            group = groups.get(edunit_id)
            if group is None:
                group = groups[edunit_id] = HollihopGroupHistory.objects.create(edunit_id=edunit_id, **values)
            else:
                for field, value in values.items():
                    setattr(group, field, value)
                group.save()
            subjects[group.effective_subject or "unknown"] += 1
            report["groups"] += 1
            report["groups_with_discipline"] += bool(discipline)
            report["groups_with_office"] = report.get("groups_with_office", 0) + bool(values["office"])

            periods, seen = [], set()
            for item in row.get("ScheduleItems") or []:
                begin, end = _date(item.get("BeginDate")), _date(item.get("EndDate"))
                for raw in item.get("TeacherIds") or []:
                    try:
                        teacher_id = int(raw)
                    except (TypeError, ValueError):
                        continue
                    if (teacher_id, begin, end) in seen:
                        continue
                    seen.add((teacher_id, begin, end))
                    periods.append(HollihopTeacherPeriod(
                        group=group, hollihop_teacher_id=teacher_id, teacher_id=teacher_users.get(teacher_id),
                        teacher_name=teacher_names.get(teacher_id, ""), begin=begin, end=end,
                    ))
            if periods:  # no schedule in this payload: keep what we knew
                group.teacher_periods.all().delete()
                HollihopTeacherPeriod.objects.bulk_create(periods)
                report["teacher_periods"] += len(periods)

        merged = {}
        for row in relations:
            try:
                edunit_id = int(row.get("EdUnitId"))
                client_id = int(row.get("StudentClientId"))
            except (TypeError, ValueError):
                report["relations_skipped"] += 1
                continue
            group = groups.get(edunit_id)
            if group is None:  # a group outside the allowed learning types
                report["relations_skipped"] += 1
                continue
            report["relations"] += 1
            begin, end, has_dates = _relation_dates(row)
            report["relations_with_dates"] += has_dates
            entry = merged.setdefault((group.id, client_id), {
                "group": group, "client_id": client_id, "name": safe_text(row.get("StudentName"), 255),
                "status": safe_text(row.get("Status"), 40), "begin": begin, "end": end, "open": end is None,
            })
            # A student who left and came back has several rows: keep the whole span.
            if begin and (entry["begin"] is None or begin < entry["begin"]):
                entry["begin"] = begin
            if end is None:
                entry["open"] = True
            elif entry["end"] is None or end > entry["end"]:
                entry["end"] = end

        existing = {(p.group_id, p.student_client_id): p for p in HollihopStudyPeriod.objects.all()}
        to_create, to_update = [], []
        for key, entry in merged.items():
            values = {
                "student_name": entry["name"], "status": entry["status"], "begin": entry["begin"],
                "end": None if entry["open"] else entry["end"], "user_id": student_users.get(entry["client_id"]),
                "synced_at": now,
            }
            report["students_linked"] += values["user_id"] is not None
            period = existing.get(key)
            if period is None:
                to_create.append(HollihopStudyPeriod(group=entry["group"], student_client_id=entry["client_id"], **values))
            else:
                for field, value in values.items():
                    setattr(period, field, value)
                to_update.append(period)
        HollihopStudyPeriod.objects.bulk_create(to_create, batch_size=500)
        HollihopStudyPeriod.objects.bulk_update(
            to_update, ["student_name", "status", "begin", "end", "user", "synced_at"], batch_size=500
        )

    report["disciplines"] = dict(disciplines.most_common(40))
    report["statuses"] = dict(statuses.most_common(20))
    report["groups_by_subject"] = dict(subjects)
    state, _ = HollihopSyncState.objects.get_or_create(provider="hollihop")
    cursor = dict(state.cursor_state or {})
    cursor["sat_history"] = report
    state.cursor_state = cursor
    state.save(update_fields=["cursor_state", "updated_at"])
    return report


def last_report():
    state = HollihopSyncState.objects.filter(provider="hollihop").only("cursor_state").first()
    return (state.cursor_state or {}).get("sat_history") if state else None


# ---------------------------------------------------------------------------
# Who taught whom
# ---------------------------------------------------------------------------
@dataclass
class SubjectTeacher:
    subject: str
    teacher: object | None          # MakonBook User, when the teacher has an account
    teacher_name: str
    hollihop_teacher_id: int | None
    group: HollihopGroupHistory
    exact: bool                     # the student was in the group on that very date

    @property
    def display_name(self):
        if self.teacher is not None:
            return self.teacher.get_full_name() or self.teacher.username
        return self.teacher_name


def _covers(begin, end, day):
    return (begin is None or begin <= day) and (end is None or day <= end)


def _teacher_period(group, day):
    periods = list(group.teacher_periods.select_related("teacher"))
    current = [p for p in periods if _covers(p.begin, p.end, day)]
    if current:
        return max(current, key=lambda p: p.begin or date.min)
    before = [p for p in periods if p.end and p.end < day]
    if before:
        return max(before, key=lambda p: p.end)
    after = [p for p in periods if p.begin and p.begin > day]
    if after:
        return min(after, key=lambda p: p.begin)
    return periods[0] if periods else None


def _pick_period(periods, day):
    """The group the student had on `day`, else the one that ended most recently within LOOKBACK_DAYS.
    SAT groups win over other groups of the same subject."""
    current = [p for p in periods if _covers(p.begin, p.end, day)]
    if current:
        return min(current, key=lambda p: (not p.group.is_sat, -(p.begin or date.min).toordinal())), True
    recent = [
        p for p in periods
        if p.end and p.end < day and (day - p.end).days <= LOOKBACK_DAYS and (p.begin is None or p.begin <= day)
    ]
    if recent:
        return min(recent, key=lambda p: (not p.group.is_sat, -p.end.toordinal())), False
    return None, False


def teachers_on(*, on_date, user=None, client_id=None):
    """{"math": SubjectTeacher | None, "english": SubjectTeacher | None} for a student on a date."""
    result = {HollihopGroupHistory.SUBJECT_MATH: None, HollihopGroupHistory.SUBJECT_ENGLISH: None}
    if client_id is None and user is not None:
        client_id = UserProfile.objects.filter(user=user).values_list("hollihop_client_id", flat=True).first()
    periods = HollihopStudyPeriod.objects.select_related("group__classroom__teacher")
    if client_id is not None:
        periods = periods.filter(student_client_id=client_id)
    elif user is not None:
        periods = periods.filter(user=user)
    else:
        return result
    periods = [p for p in periods if p.group.effective_subject not in ("", HollihopGroupHistory.SUBJECT_NONE)]
    for subject in result:
        mine = [p for p in periods if p.group.effective_subject in (subject, HollihopGroupHistory.SUBJECT_BOTH)]
        period, exact = _pick_period(mine, on_date)
        if period is None:
            continue
        found = _teacher_period(period.group, on_date if exact else period.end)
        if found is not None:
            result[subject] = SubjectTeacher(
                subject=subject, teacher=found.teacher, teacher_name=found.teacher_name,
                hollihop_teacher_id=found.hollihop_teacher_id, group=period.group, exact=exact,
            )
        elif period.group.classroom_id and period.group.classroom.teacher_id:
            teacher = period.group.classroom.teacher
            result[subject] = SubjectTeacher(
                subject=subject, teacher=teacher, teacher_name=teacher.get_full_name(), hollihop_teacher_id=None,
                group=period.group, exact=exact,
            )
    return result
