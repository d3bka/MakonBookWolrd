from django.db import migrations, models


class Migration(migrations.Migration):
    """V135: the Desmos calculator and the reference sheet of an exam variant in the MakonBook Exam app."""

    dependencies = [
        ("sat", "0092_exam_app_only_v133"),
    ]

    operations = [
        migrations.AddField(
            model_name="test",
            name="exam_calculator",
            field=models.BooleanField(db_default=True, default=True, verbose_name="Desmos calculator in the exam app"),
        ),
        migrations.AddField(
            model_name="test",
            name="exam_reference_sheet",
            field=models.BooleanField(db_default=True, default=True, verbose_name="Reference sheet in the exam app"),
        ),
    ]
