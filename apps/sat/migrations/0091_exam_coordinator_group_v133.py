"""V133: the "Exam Coordinator" role (assigned in Django admin)."""
from django.db import migrations


def create_group(apps, schema_editor):
    apps.get_model("auth", "Group").objects.get_or_create(name="Exam Coordinator")


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("sat", "0090_notification_pushed_at_v125"),
    ]

    operations = [migrations.RunPython(create_group, migrations.RunPython.noop)]
