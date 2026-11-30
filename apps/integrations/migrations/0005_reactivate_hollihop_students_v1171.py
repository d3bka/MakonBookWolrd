"""V117.1: switch Hollihop students back on (Django admin → Users → Active).

Only students whose Hollihop status says they left stay off. Runs once on deploy.
"""
from django.db import migrations


def reactivate(apps, schema_editor):
    from apps.integrations.hollihop.student_activation import reactivate_students

    User = apps.get_model("auth", "User")
    UserProfile = apps.get_model("base", "UserProfile")
    AccountMerge = apps.get_model("base", "AccountMerge")
    count = reactivate_students(User, UserProfile, AccountMerge)
    if count:
        print(f"\n  Reactivated {count} Hollihop student account(s).")


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0004_sync_lock_owner_v109"),
        ("base", "0051_missing_profiles_v106"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(reactivate, migrations.RunPython.noop)]
