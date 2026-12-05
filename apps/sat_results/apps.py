from django.apps import AppConfig


class SatResultsConfig(AppConfig):
    """V129: real SAT results collected from the private Telegram results chat."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.sat_results"
    verbose_name = "SAT results"
