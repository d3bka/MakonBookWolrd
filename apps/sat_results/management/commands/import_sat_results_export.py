"""V132: import old score reports from a Telegram Desktop export (folder or ZIP)."""
import json

from django.core.management.base import BaseCommand, CommandError

from apps.sat_results.importer import ExportError, run_import


class Command(BaseCommand):
    help = "Import SAT score report photos and PDFs from a Telegram Desktop export (result.json + photos/ + files/), once per message."

    def add_arguments(self, parser):
        parser.add_argument("path", help="Export folder or ZIP")
        parser.add_argument("--dry-run", action="store_true", help="Only count what would be imported.")
        parser.add_argument("--chat-id", type=int, help="Override the chat id (normally read from the export).")
        parser.add_argument("--interval", type=int, default=2, help="Seconds between DeepSeek readings (default 2).")

    def handle(self, *args, **options):
        try:
            counts = run_import(options["path"], dry_run=options["dry_run"], chat_id=options["chat_id"],
                                interval=options["interval"])
        except ExportError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(counts, ensure_ascii=False, indent=2))
        verb = "Would import" if options["dry_run"] else "Queued"
        self.stdout.write(self.style.SUCCESS(f"{verb} {counts['new']} photo(s); {counts['already']} already in MakonBook."))
