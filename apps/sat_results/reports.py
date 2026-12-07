"""V131: searching SAT results and a student's history. V138: precise filters, score buckets,
the teachers overview and Excel.

* Search by a student's name, or by a teacher's name. A teacher sees only their own subject:
  a Math teacher's rows show the Math score, an English teacher's rows show Reading & Writing,
  even when the two teachers share a student.
* Every row knows the student's previous sitting, so "first 1210, then +120 (R&W +50, Math +70)"
  is visible right in the list; the history page adds the superscore (best R&W + best Math).
* V138 filters: city (the topic), teacher (+ subject), SAT date or a period, section and total
  ranges, the gain since the previous SAT, first SAT / retake, each student's best only, results
  without a teacher; sorting. Buckets ("800", "780+", "1500+"…) count students by their best
  score among the rows shown, so "this teacher has 12 students with 780+" is one click away.
"""
from __future__ import annotations

import io
from collections import defaultdict
from dataclasses import dataclass, field, fields, replace
from datetime import date, timedelta

from django.db.models import Q

from .models import SatResult
from .names import name_matches

SECTIONS = (("reading_writing", "R&W"), ("math", "Math"))
SUBJECT_SECTION = {"math": "math", "english": "reading_writing"}

SECTION_BUCKETS = (("800", 800, 800), ("790", 790, 790), ("780+", 780, None), ("750+", 750, None),
                   ("700+", 700, None), ("650+", 650, None), ("600+", 600, None), ("<600", None, 590))
TOTAL_BUCKETS = (("1600", 1600, 1600), ("1550+", 1550, None), ("1500+", 1500, None), ("1450+", 1450, None),
                 ("1400+", 1400, None), ("1300+", 1300, None), ("1200+", 1200, None))
SORTS = {
    "new": "Newest SAT first",
    "old": "Oldest SAT first",
    "total": "Highest total",
    "math": "Highest Math",
    "rw": "Highest R&W",
    "gain": "Biggest gain",
    "name": "Name A–Z",
}
NO_CITY = "none"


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
        return self.deltas.get(SUBJECT_SECTION[self.subject]) if self.subject else None


def _int(value):
    value = str(value or "").strip()
    return int(value) if value.lstrip("-").isdigit() else None


def parse_date(value):
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


@dataclass
class Filters:
    query: str = ""
    status: str = "complete"         # complete | incomplete | all
    city: str = ""                   # a city label, or NO_CITY
    branch: str = ""                 # a branch (Hollihop office), or NO_CITY for "no branch"
    teacher: str = ""                # "u:<user id>" or "n:<name>" (see teacher_key)
    subject: str = ""                # math | english (with a teacher)
    sat: date | None = None          # one SAT date
    date_from: date | None = None
    date_to: date | None = None
    total_min: int | None = None
    total_max: int | None = None
    math_min: int | None = None
    math_max: int | None = None
    rw_min: int | None = None
    rw_max: int | None = None
    gain_min: int | None = None      # total change since the previous SAT (retakes only)
    sitting: str = ""                # first | retake
    best_only: bool = False          # each student's best total among the rows
    no_teacher: bool = False
    sort: str = "new"

    INT_FIELDS = ("total_min", "total_max", "math_min", "math_max", "rw_min", "rw_max", "gain_min")

    @classmethod
    def from_query(cls, get):
        status = get.get("status", "complete")
        return cls(
            query=" ".join(str(get.get("q", "")).split())[:120],
            status=status if status in ("complete", "incomplete", "all") else "complete",
            city=str(get.get("city", "")).strip()[:80],
            branch=str(get.get("branch", "")).strip()[:120],
            teacher=str(get.get("teacher", "")).strip()[:300],
            subject=get.get("subject", "") if get.get("subject") in SUBJECT_SECTION else "",
            sat=parse_date(get.get("sat")),
            date_from=parse_date(get.get("from")),
            date_to=parse_date(get.get("to")),
            **{name: _int(get.get(name)) for name in cls.INT_FIELDS},
            sitting=get.get("sitting", "") if get.get("sitting") in ("first", "retake") else "",
            best_only=get.get("best") == "1",
            no_teacher=get.get("no_teacher") == "1",
            sort=get.get("sort", "new") if get.get("sort") in SORTS else "new",
        )

    def narrowed(self):
        """Anything besides the defaults (for the "Clear" button)."""
        default = Filters()
        return any(getattr(self, f.name) != getattr(default, f.name) for f in fields(self))

    def advanced(self):
        """A filter from the "More filters" part is on (it then opens by itself)."""
        main = {"query", "city", "branch", "teacher", "subject", "sat"}
        default = Filters()
        return any(getattr(self, f.name) != getattr(default, f.name) for f in fields(self) if f.name not in main)


def sat_dates():
    return list(SatResult.objects.order_by("-test_date").values_list("test_date", flat=True).distinct())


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


# ---------------------------------------------------------------------------
# Teachers
# ---------------------------------------------------------------------------
def _linked_names():
    """{lower-case stored name: user id} so an old name-only result counts for the same teacher."""
    names = {}
    for subject in SUBJECT_SECTION:
        for user_id, name in (SatResult.objects.exclude(**{f"{subject}_teacher": None})
                              .values_list(f"{subject}_teacher_id", f"{subject}_teacher_name").distinct()):
            if name:
                names.setdefault(name.strip().lower(), user_id)
    return names


def teacher_key(result, subject, linked=None):
    """"u:<id>" for a teacher with a MakonBook account, else "n:<name>", or "" for no teacher."""
    user_id = getattr(result, f"{subject}_teacher_id")
    if user_id:
        return f"u:{user_id}"
    name = " ".join(str(getattr(result, f"{subject}_teacher_name") or "").split())
    if not name:
        return ""
    if linked and name.lower() in linked:
        return f"u:{linked[name.lower()]}"
    return f"n:{name}"


def teacher_options():
    """[{key, name, subjects}] of every teacher in the results, for the filter."""
    linked = _linked_names()
    found = {}
    for result in SatResult.objects.select_related("math_teacher", "english_teacher"):
        for subject in SUBJECT_SECTION:
            key = teacher_key(result, subject, linked)
            if not key:
                continue
            user = getattr(result, f"{subject}_teacher")
            name = (user.get_full_name() if user else "") or getattr(result, f"{subject}_teacher_name")
            item = found.setdefault(key, {"key": key, "name": name, "subjects": set()})
            item["subjects"].add(subject)
    return sorted(found.values(), key=lambda item: item["name"].lower())


def teacher_names_matching(query):
    """Teacher names in the results that match the query, Latin or Cyrillic."""
    query = " ".join(str(query or "").split())
    if len(query) < 2:
        return []
    names = set(SatResult.objects.exclude(math_teacher_name="").values_list("math_teacher_name", flat=True).distinct())
    names |= set(SatResult.objects.exclude(english_teacher_name="").values_list("english_teacher_name", flat=True).distinct())
    return sorted(n for n in names if name_matches(query, n))


def cities():
    """City labels that results have, plus the topics' labels (a new city with no results yet)."""
    from .models import SatResultTopic

    labels = set(SatResult.objects.exclude(city="").values_list("city", flat=True).distinct())
    labels |= {t.label for t in SatResultTopic.objects.all() if t.label and t.effective_kind == SatResultTopic.KIND_SAT}
    return sorted(labels, key=str.lower)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def branches():
    """V138: the branches results have (from the Hollihop groups, or typed by a manager)."""
    return sorted(set(SatResult.objects.exclude(branch="").values_list("branch", flat=True).distinct()), key=str.lower)


RANGES = (("total", "total"), ("math", "math"), ("rw", "reading_writing"))


def _in_ranges(result, filters):
    for name, column in RANGES:
        value = getattr(result, column)
        low, high = getattr(filters, f"{name}_min"), getattr(filters, f"{name}_max")
        if (low is not None or high is not None) and not in_bucket(value, low, high):
            return False
    return True


def _best_metric(filters, mode):
    """What "each student's best" compares: the teacher's subject, or the one section being filtered, or the total."""
    if mode == "teacher":
        return None
    math = filters.math_min is not None or filters.math_max is not None
    rw = filters.rw_min is not None or filters.rw_max is not None
    total = filters.total_min is not None or filters.total_max is not None
    if math and not rw and not total:
        return "math"
    if rw and not math and not total:
        return "reading_writing"
    return "total"


def _queryset(filters, *, ranges=True):
    results = SatResult.objects.select_related("student", "math_teacher", "english_teacher")
    if filters.status in (SatResult.STATUS_COMPLETE, SatResult.STATUS_INCOMPLETE):
        results = results.filter(status=filters.status)
    if filters.city == NO_CITY:
        results = results.filter(city="")
    elif filters.city:
        results = results.filter(city__iexact=filters.city)
    if filters.branch == NO_CITY:
        results = results.filter(branch="")
    elif filters.branch:
        results = results.filter(branch__iexact=filters.branch)
    if filters.sat:
        results = results.filter(test_date=filters.sat)
    if filters.date_from:
        results = results.filter(test_date__gte=filters.date_from)
    if filters.date_to:
        results = results.filter(test_date__lte=filters.date_to)
    for name, column in RANGES if ranges else ():
        low, high = getattr(filters, f"{name}_min"), getattr(filters, f"{name}_max")
        if low is not None:
            results = results.filter(**{f"{column}__gte": low})
        if high is not None:
            results = results.filter(**{f"{column}__lte": high})
    if filters.no_teacher:
        results = results.filter(math_teacher_name="", english_teacher_name="")
    return results.order_by("-test_date", "student_name")


def _sort_key(sort):
    def score(value):
        return -(value if value is not None else -1)

    if sort == "old":
        return lambda row: (row.result.test_date, row.result.student_name.lower())
    if sort == "total":
        return lambda row: (score(row.result.total), row.result.student_name.lower())
    if sort == "math":
        return lambda row: (score(row.result.math), row.result.student_name.lower())
    if sort == "rw":
        return lambda row: (score(row.result.reading_writing), row.result.student_name.lower())
    if sort == "gain":
        return lambda row: (score(row.subject_delta if row.subject else row.deltas.get("total")), row.result.student_name.lower())
    if sort == "name":
        return lambda row: (row.result.student_name.lower(), -row.result.test_date.toordinal())
    return lambda row: (-row.result.test_date.toordinal(), row.result.student_name.lower())


def _best_only(rows, metric="total"):
    """Each student's best row (per subject in a teacher's list): the highest score, the latest on a tie."""
    best = {}
    for row in rows:
        score = row.subject_score if row.subject else getattr(row.result, metric or "total")
        key = (row.result.identity_key, row.subject)
        mark = (score or 0, row.result.test_date)
        if key not in best or mark > best[key][0]:
            best[key] = (mark, row)
    keep = {id(item[1]) for item in best.values()}
    return [row for row in rows if id(row) in keep]


def search(filters=None, **kwargs):
    """(rows, mode, teachers). mode is "teacher" when a teacher is chosen or the query is a teacher's name.

    search(Filters(...)) or the V131 keywords: search(query=, date_from=, date_to=, min_total=, status=)."""
    if filters is None:
        if "min_total" in kwargs:
            kwargs["total_min"] = kwargs.pop("min_total")
        filters = Filters(**kwargs)
    # "Each student's best" picks the best sitting first and then checks the score ranges, so a chip
    # "780+ · 12" opens exactly those 12 students.
    results = _queryset(filters, ranges=not filters.best_only)

    teachers, rows = [], None
    if filters.teacher:
        linked = _linked_names()
        rows = []
        for result in results:
            for subject in SUBJECT_SECTION:
                if teacher_key(result, subject, linked) == filters.teacher:
                    rows.append(Row(result=result, subject=subject))
                    teachers.append(getattr(result, f"{subject}_teacher_name"))
        teachers = sorted(set(filter(None, teachers)))
    else:
        teachers = teacher_names_matching(filters.query)
        if teachers:
            rows = []
            for result in results.filter(Q(math_teacher_name__in=teachers) | Q(english_teacher_name__in=teachers)):
                if result.math_teacher_name in teachers:
                    rows.append(Row(result=result, subject="math"))
                if result.english_teacher_name in teachers:
                    rows.append(Row(result=result, subject="english"))
    if rows is not None:
        mode = "teacher"
        if filters.subject:
            rows = [row for row in rows if row.subject == filters.subject]
        if filters.teacher and filters.query:
            rows = [row for row in rows if _student_matches(filters.query, row.result)]
    else:
        mode = "student"
        if filters.query:
            results = [r for r in results if _student_matches(filters.query, r)]
        rows = [Row(result=result) for result in results]

    rows = _attach_history(rows)
    if filters.sitting == "first":
        rows = [row for row in rows if row.sitting == 1]
    elif filters.sitting == "retake":
        rows = [row for row in rows if row.sitting > 1]
    if filters.gain_min is not None:
        rows = [row for row in rows if row.deltas.get("total") is not None and row.deltas["total"] >= filters.gain_min]
    if filters.best_only:
        rows = [row for row in _best_only(rows, _best_metric(filters, mode)) if _in_ranges(row.result, filters)]
    rows.sort(key=_sort_key(filters.sort))
    return rows, mode, teachers


def _student_matches(query, result):
    return name_matches(query, result.student_name) or (
        result.student is not None and name_matches(query, f"{result.student.first_name} {result.student.last_name}"))


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------
def _average(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values)) if values else None


def in_bucket(score, low, high):
    return score is not None and (low is None or score >= low) and (high is None or score <= high)


def _bucket_counts(best_scores, buckets):
    """[{label, count, low, high}] — students whose best score is in the bucket."""
    return [{"label": label, "count": sum(1 for s in best_scores if in_bucket(s, low, high)), "low": low, "high": high}
            for label, low, high in buckets]


def _best_per_student(pairs):
    best = {}
    for key, score in pairs:
        if score is not None and score > best.get(key, -1):
            best[key] = score
    return list(best.values())


def summary(rows, mode):
    """Numbers above the table: averages, and buckets that count students by their best score."""
    results = list({row.result.pk: row.result for row in rows}.values())
    totals = [r.total for r in results if r.total]
    math_rows = [row.result for row in rows if row.subject in ("", "math")]
    rw_rows = [row.result for row in rows if row.subject in ("", "english")]
    total_gains = [row.deltas.get("total") for row in rows if not row.subject and row.deltas.get("total") is not None]
    data = {
        "results": len(results),
        "students": len({r.identity_key for r in results}),
        "average_total": _average(totals),
        "best_total": max(totals) if totals else None,
        "average_math": _average({r.pk: r.math for r in math_rows}.values()),
        "average_rw": _average({r.pk: r.reading_writing for r in rw_rows}.values()),
        "average_total_gain": _average(total_gains),
        "buckets": {
            "math": _bucket_counts(_best_per_student((r.identity_key, r.math) for r in math_rows), SECTION_BUCKETS),
            "rw": _bucket_counts(_best_per_student((r.identity_key, r.reading_writing) for r in rw_rows), SECTION_BUCKETS),
            "total": _bucket_counts(_best_per_student((r.identity_key, r.total) for r in results), TOTAL_BUCKETS),
        },
    }
    if mode == "teacher":
        scores = [row.subject_score for row in rows if row.subject_score]
        gains = [row.subject_delta for row in rows if row.subject_delta is not None]
        data["average_section"] = _average(scores)
        data["average_gain"] = _average(gains)
        data["retakes"] = len(gains)
        data["subjects"] = sorted({row.subject for row in rows})
    else:
        data["retakes"] = len(total_gains)
    return data


def teachers_overview(filters, sort="students"):
    """V138: one line per teacher and subject: results, students, average and best score in the subject,
    how many students reached 800 / 790 / 780+ …, and the average gain on a retake."""
    rows, _mode, _teachers = search(replace(filters, teacher="", query="", subject="", best_only=False))
    linked = _linked_names()
    names = {item["key"]: item["name"] for item in teacher_options()}
    groups = defaultdict(list)
    for row in rows:
        for subject in SUBJECT_SECTION:
            key = teacher_key(row.result, subject, linked)
            if key and (not filters.subject or filters.subject == subject):
                groups[(key, subject)].append(row)
    lines = []
    for (key, subject), items in groups.items():
        section = SUBJECT_SECTION[subject]
        scores = [getattr(row.result, section) for row in items]
        gains = [row.deltas.get(section) for row in items if row.deltas.get(section) is not None]
        best = _best_per_student((row.result.identity_key, getattr(row.result, section)) for row in items)
        buckets = _bucket_counts(best, SECTION_BUCKETS)
        lines.append({
            "key": key, "subject": subject,
            "name": names.get(key) or key.partition(":")[2],
            "results": len(items),
            "students": len({row.result.identity_key for row in items}),
            "average": _average(scores),
            "best": max((s for s in scores if s is not None), default=None),
            "average_total": _average(row.result.total for row in items),
            "buckets": buckets,
            "top": {b["label"]: b["count"] for b in buckets},
            "retakes": len(gains),
            "average_gain": _average(gains),
        })
    lines.sort(key=_overview_sort(sort))
    return lines


OVERVIEW_SORTS = {"students": "Most students", "results": "Most results", "average": "Highest average",
                  "gain": "Biggest average gain", "name": "Name A–Z", **{label: f"Most {label}" for label, _l, _h in SECTION_BUCKETS[:-1]}}


def _overview_sort(sort):
    if sort == "name":
        return lambda line: (line["name"].lower(), line["subject"])
    if sort in ("results", "students", "average"):
        return lambda line: (-(line[sort] or 0), line["name"].lower())
    if sort == "gain":
        return lambda line: (-(line["average_gain"] if line["average_gain"] is not None else -999), line["name"].lower())
    if sort in {label for label, _l, _h in SECTION_BUCKETS}:
        return lambda line: (-line["top"].get(sort, 0), -(line["average"] or 0), line["name"].lower())
    return lambda line: (-line["students"], line["name"].lower())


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


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------
def _fill_sheet(sheet, header, lines):
    from openpyxl.styles import Font, PatternFill

    sheet.append(header)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="7438DA")
    for line in lines:
        sheet.append([_cell(value) for value in line])
    for index, name in enumerate(header, start=1):
        width = max([len(str(name))] + [len(str(line[index - 1] or "")) for line in lines[:500]])
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = min(40, width + 2)
    sheet.freeze_panes = "A2"


def _sheet_title(title, used):
    """Excel sheet names: at most 31 characters, none of []:*?/\\, unique in the book."""
    clean = "".join(" " if ch in "[]:*?/\\" else ch for ch in str(title)).strip()[:31] or "Sheet"
    name, n = clean, 2
    while name.lower() in used:
        suffix = f" ({n})"
        name, n = clean[:31 - len(suffix)] + suffix, n + 1
    used.add(name.lower())
    return name


def _workbook_sheets(sheets):
    """sheets: [(title, header, lines)] -> .xlsx bytes, one sheet each."""
    from openpyxl import Workbook

    book = Workbook()
    used = set()
    for index, (title, header, lines) in enumerate(sheets):
        sheet = book.active if index == 0 else book.create_sheet()
        sheet.title = _sheet_title(title, used)
        _fill_sheet(sheet, header, lines)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _workbook(title, header, lines):
    return _workbook_sheets([(title, header, lines)])


def _cell(value):
    """Text that a spreadsheet would run as a formula is written as text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


RESULT_HEADER = ["Student", "Hollihop ID", "City", "Branch", "SAT date", "Sitting", "R&W", "R&W change", "Math",
                 "Math change", "Total", "Total change", "Math teacher", "English teacher", "Status", "Issues"]


def _result_lines(rows, mode):
    header = list(RESULT_HEADER)
    if mode == "teacher":
        header[6:6] = ["Subject", "Score in subject"]
    lines = []
    for row in rows:
        r = row.result
        line = [r.student_name, r.hollihop_client_id, r.city, r.branch, r.test_date, row.sitting,
                r.reading_writing, row.deltas.get("reading_writing"), r.math, row.deltas.get("math"),
                r.total, row.deltas.get("total"), r.math_teacher_name, r.english_teacher_name,
                r.get_status_display(), ", ".join(r.issues or [])]
        if mode == "teacher":
            line[6:6] = ["Math" if row.subject == "math" else "Reading & Writing", row.subject_score]
        lines.append(line)
    return header, lines


def export_results(rows, mode):
    header, lines = _result_lines(rows, mode)
    return _workbook("SAT results", header, lines)


def _teacher_line(line):
    labels = [label for label, _l, _h in SECTION_BUCKETS]
    return [line["name"], "Math" if line["subject"] == "math" else "Reading & Writing", line["results"],
            line["students"], line["average"], line["best"], line["average_total"],
            *[line["top"].get(label, 0) for label in labels], line["retakes"], line["average_gain"]]


TEACHER_HEADER = ["Teacher", "Subject", "Results", "Students", "Average", "Best", "Average total",
                  *[label for label, _l, _h in SECTION_BUCKETS], "Retakes", "Average gain"]


def export_teachers(lines, filters=None, *, details=False):
    """The overview; with details, also one sheet per teacher with every result in their subject
    (for one teacher, or the teachers a manager ticked)."""
    sheets = [("Teachers", TEACHER_HEADER, [_teacher_line(line) for line in lines])]
    if details:
        for line in lines:
            rows, mode, _teachers = search(replace(filters or Filters(), teacher=line["key"], subject=line["subject"],
                                                   query="", best_only=False))
            header, result_lines = _result_lines(rows, mode)
            subject = "Math" if line["subject"] == "math" else "R&W"
            sheets.append((f"{line['name']} {subject}", header, result_lines))
    return _workbook_sheets(sheets)


# ---------------------------------------------------------------------------
# V138: comparing cities, branches and teachers
# ---------------------------------------------------------------------------
COMPARE_BY = {"city": "City", "branch": "Branch", "teacher": "Teacher"}
COMPARE_SORTS = {"average": "Highest average total", "1500": "Most 1500+", "share": "Highest share of 1500+",
                 "students": "Most students", "name": "Name A–Z"}
COMPARE_TOTALS = (("1550+", 1550), ("1500+", 1500), ("1400+", 1400), ("1300+", 1300))


def compare(filters, by="city", sort="average"):
    """One line per city / branch / teacher: results, students, average total / Math / R&W, best,
    and how many students reached 1500+ (by their best total), with the share."""
    by = by if by in COMPARE_BY else "city"
    rows, _mode, _teachers = search(replace(filters, query="", teacher="", subject="", best_only=False))
    groups = defaultdict(dict)  # key -> {result pk: row}
    names = {}
    if by == "teacher":
        linked = _linked_names()
        teacher_names = {item["key"]: item["name"] for item in teacher_options()}
        for row in rows:
            for subject in SUBJECT_SECTION:
                key = teacher_key(row.result, subject, linked)
                if key:
                    groups[key][row.result.pk] = row
                    names[key] = teacher_names.get(key) or key.partition(":")[2]
    else:
        for row in rows:
            value = getattr(row.result, by) or ""
            key = value.lower() or NO_CITY
            groups[key][row.result.pk] = row
            names.setdefault(key, value or f"No {by}")
    lines = []
    for key, by_pk in groups.items():
        items = list(by_pk.values())
        results = [row.result for row in items]
        best = _best_per_student((r.identity_key, r.total) for r in results)
        students = len({r.identity_key for r in results})
        totals = {label: sum(1 for t in best if t >= low) for label, low in COMPARE_TOTALS}
        gains = [row.deltas.get("total") for row in items if row.deltas.get("total") is not None]
        lines.append({
            "key": key, "name": names[key], "results": len(results), "students": students,
            "average_total": _average(r.total for r in results),
            "average_math": _average(r.math for r in results),
            "average_rw": _average(r.reading_writing for r in results),
            "best": max((r.total for r in results if r.total), default=None),
            "totals": totals,
            "count_1500": totals["1500+"],
            "share_1500": round(100 * totals["1500+"] / students) if students else 0,
            "average_gain": _average(gains),
        })
    keys = {
        "average": lambda line: (-(line["average_total"] or 0), line["name"].lower()),
        "1500": lambda line: (-line["count_1500"], -(line["average_total"] or 0), line["name"].lower()),
        "share": lambda line: (-line["share_1500"], -line["count_1500"], line["name"].lower()),
        "students": lambda line: (-line["students"], line["name"].lower()),
        "name": lambda line: line["name"].lower(),
    }
    lines.sort(key=keys.get(sort, keys["average"]))
    return lines


def export_compare(lines, by):
    header = [COMPARE_BY.get(by, "City"), "Results", "Students", "Average total", "Average Math", "Average R&W", "Best",
              *[label for label, _low in COMPARE_TOTALS], "Share of 1500+ (%)", "Average gain on a retake"]
    rows = [[line["name"], line["results"], line["students"], line["average_total"], line["average_math"],
             line["average_rw"], line["best"], *[line["totals"][label] for label, _low in COMPARE_TOTALS],
             line["share_1500"], line["average_gain"]] for line in lines]
    return _workbook(f"By {by}", header, rows)


# ---------------------------------------------------------------------------
# V138: the wall — the best results of a month
# ---------------------------------------------------------------------------
def months():
    """[(first day of the month)] that have SAT results, newest first."""
    seen = []
    for day in sat_dates():
        first = day.replace(day=1)
        if first not in seen:
            seen.append(first)
    return seen


def month_end(first):
    nxt = first.replace(year=first.year + (first.month // 12), month=first.month % 12 + 1)
    return nxt - timedelta(days=1)


def wall_rows(filters, month, limit=12, by="total"):
    """Each student once (their best SAT of the month), complete results only, highest first."""
    metric = {"total": "total", "math": "math", "rw": "reading_writing"}.get(by, "total")
    sort = {"total": "total", "math": "math", "rw": "rw"}.get(by, "total")
    chosen = replace(filters, date_from=month, date_to=month_end(month), status=SatResult.STATUS_COMPLETE,
                     best_only=False, sort=sort, query="")
    rows, mode, _teachers = search(chosen)
    if mode == "teacher":
        rows = list({row.result.pk: row for row in rows}.values())
        for row in rows:
            row.subject = ""
    rows = _best_only(rows, metric)
    rows = [row for row in rows if getattr(row.result, metric)]
    rows.sort(key=lambda row: (-getattr(row.result, metric), -(row.result.total or 0), row.result.student_name.lower()))
    return rows[:limit]
