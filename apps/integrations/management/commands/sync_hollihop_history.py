"""V128: fill the Hollihop archive used for SAT results and print what came back."""
import json

from django.core.management.base import BaseCommand

from apps.integrations.hollihop.history import last_report, sync_history


class Command(BaseCommand):
    help = "Download past and current Hollihop groups, teachers by period and students with dates (read-only for Hollihop)."

    def add_arguments(self, parser):
        parser.add_argument("--report", action="store_true", help="Only print the report of the last run.")

    def handle(self, *args, **options):
        report = last_report() if options["report"] else sync_history()
        if not report:
            self.stdout.write("No run yet.")
            return
        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
        if report.get("groups") and not report.get("groups_with_discipline"):
            self.stdout.write(self.style.WARNING("No group came with a Discipline: subjects are guessed from group names."))
        if report.get("relations") and not report.get("relations_with_dates"):
            self.stdout.write(self.style.WARNING("No student relation came with dates: teachers on a date cannot be exact."))
