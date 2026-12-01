from celery import shared_task


@shared_task(name="apps.base.tasks.system_heartbeat", ignore_result=True)
def system_heartbeat():
    """V102: Beat schedules this every minute; running it proves Beat and the worker are alive."""
    from apps.base.system_health import beat

    beat("celery", worker=system_heartbeat.request.hostname or "")


@shared_task(name="apps.base.tasks.push_recent_notifications", ignore_result=True)
def push_recent_notifications():
    """V125: push new in-cabinet notices to the users' phones and browsers (every minute)."""
    from apps.base.push import push_recent_notifications as run

    return run()
