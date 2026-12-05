"""V127: Russian keeps Django's month names and date wording, but numbers and form inputs stay
as in English. Templates put numbers into CSS (width: 33.3%) and data attributes, and
<input type="date"> only accepts ISO dates, so a decimal comma or 06.12.2026 would break them."""
from django.conf.locale.en.formats import (  # noqa: F401
    DATE_INPUT_FORMATS,
    DATETIME_INPUT_FORMATS,
    DECIMAL_SEPARATOR,
    NUMBER_GROUPING,
    THOUSAND_SEPARATOR,
    TIME_INPUT_FORMATS,
)
