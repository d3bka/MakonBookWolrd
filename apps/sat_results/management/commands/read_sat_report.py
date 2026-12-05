"""V129: try the score-report reader on photos from disk. Saves nothing (good for checking accuracy)."""
import json
from pathlib import Path

from django.core.management.base import BaseCommand

from apps.sat_results.extraction import ExtractorBadAnswer, ExtractorUnavailable, read_score_report
from apps.sat_results.pipeline import _date, check_scores, find_student, is_official_date

IMAGES = {".jpg", ".jpeg", ".png", ".webp"}


class Command(BaseCommand):
    help = "Read SAT score report photos (files or folders) with DeepSeek and show what MakonBook would save."

    def add_arguments(self, parser):
        parser.add_argument("paths", nargs="+")

    def handle(self, *args, **options):
        files = []
        for raw in options["paths"]:
            path = Path(raw)
            files += sorted(p for p in path.iterdir() if p.suffix.lower() in IMAGES) if path.is_dir() else [path]
        ok = 0
        for path in files:
            try:
                data = read_score_report(path.read_bytes())
            except (ExtractorUnavailable, ExtractorBadAnswer) as exc:
                self.stdout.write(self.style.ERROR(f"{path.name}: {exc}"))
                continue
            rw, math, total, scores_ok = check_scores(data)
            day = _date(data.get("test_date"))
            student = find_student(data.get("student_name") or "")
            checks = {
                "scores": scores_ok, "official_date": bool(day and is_official_date(day)),
                "student": student["key"] if not student["issue"] else student["issue"],
            }
            ok += scores_ok and checks["official_date"] and not student["issue"]
            self.stdout.write(f"{path.name}: {json.dumps(data, ensure_ascii=False)}\n    checks: {checks}")
        self.stdout.write(self.style.SUCCESS(f"{ok} of {len(files)} would be complete right away."))
