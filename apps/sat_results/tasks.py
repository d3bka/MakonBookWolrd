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
    from .pipeline import fill_branches, refresh_incomplete

    return {"rechecked": refresh_incomplete(), "branches_filled": fill_branches()}


def remove_import_file(job):
    """V138.1: delete an uploaded export from private storage (the counts and status stay)."""
    if not job.file:
        return False
    try:
        job.file.delete(save=False)
    except Exception:  # noqa: BLE001 - a storage hiccup must not fail the import; the manager can delete it later
        logger.exception("SAT results import %s: the uploaded file was not deleted", job.pk)
        return False
    type(job).objects.filter(pk=job.pk).update(file="")
    return True


@shared_task(name="apps.sat_results.tasks.import_sat_results_export", soft_time_limit=3300, time_limit=3600)
def import_sat_results_export(import_id):
    """V132: unpack an uploaded Telegram export and queue every new photo (spread out for DeepSeek)."""
    import os
    import tempfile

    from django.utils import timezone

    from .importer import ExportError, run_import
    from .models import SatResultImport

    job = SatResultImport.objects.filter(pk=import_id).first()
    if job is None or job.status in (SatResultImport.STATUS_RUNNING, SatResultImport.STATUS_DONE):
        return {"status": "skipped"}
    job.status = SatResultImport.STATUS_RUNNING
    job.save(update_fields=["status"])

    def progress(counts):
        SatResultImport.objects.filter(pk=job.pk).update(counts=dict(counts))

    handle, path = tempfile.mkstemp(suffix=".zip")
    try:
        with os.fdopen(handle, "wb") as out, job.file.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                out.write(chunk)
        job.counts = run_import(path, on_progress=progress)
        job.status = SatResultImport.STATUS_DONE
    except ExportError as exc:
        job.status, job.error = SatResultImport.STATUS_FAILED, str(exc)[:300]
    except Exception as exc:  # noqa: BLE001 - shown to the manager, details in the log
        logger.exception("SAT results import %s failed", import_id)
        job.status, job.error = SatResultImport.STATUS_FAILED, f"{type(exc).__name__}"[:300]
    finally:
        os.unlink(path)
    remove_import_file(job)  # V138.1: the upload may hold more than the results chat; never keep it
    job.finished_at = timezone.now()
    job.save(update_fields=["status", "counts", "error", "finished_at"])
    return {"status": job.status, **(job.counts or {})}
