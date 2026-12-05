"""V130: tell managers about SAT results that need them (cabinet notice + push on their devices).

* At once, when a photo from the Telegram chat ends up needing a manager.
* Every day at 12:00 (Tashkent), while anything is left: "N SAT results are not finished".
Notices are stored in English and shown in each manager's language (apps/base/i18n.py).
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.urls import reverse

from apps.sat.models import MakonNotification

from .models import SatResult, SatResultPost


def managers():
    return get_user_model().objects.filter(groups__name="Manager", is_active=True).distinct()


def to_fix_url():
    return reverse("manager_sat_results_fix")


def outstanding():
    """(incomplete results, photos that could not be read or are stuck) — what the reminder counts."""
    from .tasks import MAX_ATTEMPTS

    results = SatResult.objects.filter(status=SatResult.STATUS_INCOMPLETE)
    posts = SatResultPost.objects.filter(
        Q(status=SatResultPost.STATUS_UNREADABLE) | Q(status=SatResultPost.STATUS_RETRY, attempts__gte=MAX_ATTEMPTS)
    )
    return results, posts


def outstanding_count():
    results, posts = outstanding()
    return results.count() + posts.count()


def _send(title, message):
    url = to_fix_url()
    MakonNotification.objects.bulk_create([
        MakonNotification(user=user, type=MakonNotification.TYPE_ASSESSMENT, title=title[:180], message=message[:500], url=url)
        for user in managers()
    ])


def notify_needs_manager(post):
    """Right away, for a photo posted in the chat (not for a bulk import of old posts)."""
    if post.source != "telegram":
        return
    result = post.result
    who = result.student_name if result else f"photo #{post.message_id}"
    _send(f"SAT result to check: {who}", "Please finish or correct it.")


def send_daily_reminder():
    count = outstanding_count()
    if count:
        _send(f"{count} SAT results are not finished", "Please finish or correct them.")
    return count
