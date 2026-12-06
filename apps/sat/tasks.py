import os
import subprocess
import boto3
from celery import shared_task
from django.conf import settings
from .models import BaseVideo as Video


@shared_task(soft_time_limit=60 * 60, time_limit=65 * 60)
def convert_video_to_hls(video_id):
    """Convert an uploaded MP4 video to HLS (.m3u8) and upload to Cloudflare R2."""
    video = Video.objects.get(id=video_id)
    video.conversion_status = "converting"
    video.save(update_fields=["conversion_status"])

    try:
        local_mp4_path = video.video_file.path
        local_hls_path = local_mp4_path.replace(".mp4", ".m3u8")

        ffmpeg_cmd = [
            "ffmpeg", "-i", local_mp4_path, "-codec:", "copy",
            "-start_number", "0", "-hls_time", "10", "-hls_list_size", "0",
            "-f", "hls", local_hls_path,
        ]
        # Bounded even if Celery limits are not enforced (e.g. solo pool on Windows).
        subprocess.run(ffmpeg_cmd, check=True, timeout=55 * 60)

        s3_client = boto3.client(
            "s3",
            endpoint_url=settings.AWS_S3_ENDPOINT_URL,
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        )
        s3_client.upload_file(
            local_hls_path,
            settings.AWS_STORAGE_BUCKET_NAME,
            f"videos/hls/{os.path.basename(local_hls_path)}",
        )
        for ts_file in os.listdir(os.path.dirname(local_hls_path)):
            if ts_file.endswith(".ts"):
                s3_client.upload_file(
                    os.path.join(os.path.dirname(local_hls_path), ts_file),
                    settings.AWS_STORAGE_BUCKET_NAME,
                    f"videos/hls/{ts_file}",
                )

        video.hls_url = (
            f"{settings.AWS_S3_ENDPOINT_URL}/{settings.AWS_STORAGE_BUCKET_NAME}/"
            f"videos/hls/{os.path.basename(local_hls_path)}"
        )
        video.conversion_status = "completed"
        video.save(update_fields=["hls_url", "conversion_status"])

        os.remove(local_mp4_path)
        os.remove(local_hls_path)
    except Exception:
        video.conversion_status = "failed"
        video.save(update_fields=["conversion_status"])
        raise


@shared_task(bind=True, soft_time_limit=180, time_limit=240, max_retries=6)
def regrade_written_answers(self, attempt_id):
    """V97: check written answers again when the AI was unavailable at submit time."""
    from django.db import transaction

    from .guest_views import apply_attempt_score, written_grading_pending
    from .models import GlobalEventAttempt

    with transaction.atomic():
        attempt = GlobalEventAttempt.objects.select_for_update().select_related("event", "event__test").filter(pk=attempt_id).first()
        if attempt is None or attempt.status != "submitted":
            return {"status": "skipped"}
        apply_attempt_score(attempt, submit=False)
        pending = written_grading_pending(attempt)
    if pending:
        raise self.retry(countdown=min(1800, 120 * (2 ** self.request.retries)))
    return {"status": "graded"}


@shared_task(name="apps.sat.tasks.publish_due_exam_sessions")
def publish_due_exam_sessions():
    """V119: publish Mid/Final results at the time the manager chose (once every student is checked)."""
    from .term_exams import publish_due

    return {"published": publish_due()}


@shared_task(name="apps.sat.tasks.close_due_exam_sessions")
def close_due_exam_sessions():
    """V133: Mid/Final sessions close by themselves when the time is over; seats are checked or absent."""
    from .term_exams import close_due_sessions

    return {"closed": close_due_sessions()}


@shared_task(name="apps.sat.tasks.send_exam_reminders")
def send_exam_reminders():
    """V120: Mid/Final reminders the day before and an hour before (cabinet and e-mail)."""
    from .term_exams import send_reminders

    day, hour = send_reminders()
    return {"day": day, "hour": hour}
