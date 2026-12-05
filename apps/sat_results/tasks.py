"""V129: background work for SAT results (Celery)."""
from __future__ import annotations

import logging

from celery import shared_task

from .extraction import ExtractorUnavailable

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 8


@shared_task(name="apps.sat_results.tasks.process_sat_result_post", soft_time_limit=180, time_limit=240)
def process_sat_result_post(post_id):
    from .models import SatResultPost
    from .pipeline import process_post

    post = SatResultPost.objects.filter(pk=post_id).first()
    if post is None:
        return {"status": "missing"}
    try:
        post = process_post(post)
    except ExtractorUnavailable as exc:
        post.status = SatResultPost.STATUS_RETRY
        post.error = str(exc)[:300]
        post.save(update_fields=["status", "error", "attempts", "updated_at"])
        if post.attempts < MAX_ATTEMPTS:
            process_sat_result_post.apply_async(args=[post_id], countdown=min(3600, 120 * 2 ** post.attempts))
        else:
            from .notify import notify_needs_manager

            notify_needs_manager(post)
        logger.warning("SAT result post %s: reader unavailable (%s)", post_id, type(exc).__name__)
        return {"status": "retry", "attempts": post.attempts}
    return {"status": post.status, "result": post.result_id}


@shared_task(name="apps.sat_results.tasks.send_sat_results_reminder", soft_time_limit=120, time_limit=180)
def send_sat_results_reminder():
    """Every day at 12:00: "N SAT results are not finished" to every manager, while N > 0."""
    from .notify import send_daily_reminder

    return {"outstanding": send_daily_reminder()}


@shared_task(name="apps.sat_results.tasks.refresh_incomplete_sat_results", soft_time_limit=1500, time_limit=1800)
def refresh_incomplete_sat_results():
    """After the nightly Hollihop history sync: try incomplete results again (students found later, etc.)."""
    from .pipeline import refresh_incomplete

    return {"rechecked": refresh_incomplete()}
