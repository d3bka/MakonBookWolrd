"""V117.1: switch Hollihop students back on, except those Hollihop marks as left."""
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from apps.base.models import AccountMerge, UserProfile
from apps.integrations.hollihop.student_activation import reactivate_students


class Command(BaseCommand):
    help = "Turn on (is_active) every Hollihop student account whose Hollihop status is not a 'left' status."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only count, change nothing.")

    def handle(self, *args, **options):
        count = reactivate_students(User, UserProfile, AccountMerge, dry_run=options["dry_run"])
        verb = "Would reactivate" if options["dry_run"] else "Reactivated"
        self.stdout.write(self.style.SUCCESS(f"{verb} {count} Hollihop student account(s)."))
