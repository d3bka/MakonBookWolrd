"""V125: web push — MakonBook notifications on phones and computers, without Telegram.

* The browser subscribes with the site's public VAPID key; the subscription is kept per device.
* Every in-cabinet notice (MakonNotification) is also pushed: a Celery task each minute sends
  the notices of the last 10 minutes that were not pushed yet. Bulk-created notices (a whole
  class) are covered too, which a post_save signal would miss.
* A device that is gone (the push service answers 404 / 410) is forgotten; other errors are
  retried next time and the device is dropped after 5 failures in a row.
"""
from __future__ import annotations

import base64
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import PushSubscription, WebPushKeys

logger = logging.getLogger(__name__)

RECENT_MINUTES = 10
MAX_FAILURES = 5


def keys():
    """The VAPID key pair, made on first use."""
    row = WebPushKeys.objects.order_by("pk").first()
    if row:
        return row
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid01

    vapid = Vapid01()
    vapid.generate_keys()
    raw = vapid.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    public = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    with transaction.atomic():
        row = WebPushKeys.objects.select_for_update().order_by("pk").first()
        if row is None:
            row = WebPushKeys.objects.create(private_pem=vapid.private_pem().decode(), public_key=public)
    return row


def subscribe(user, data, user_agent=""):
    """Save a browser PushSubscription JSON ({endpoint, keys: {p256dh, auth}}). Returns the row."""
    endpoint = str((data or {}).get("endpoint") or "")[:600]
    key_data = (data or {}).get("keys") or {}
    p256dh, auth = str(key_data.get("p256dh") or "")[:200], str(key_data.get("auth") or "")[:100]
    if not endpoint.startswith("https://") or not p256dh or not auth:
        raise ValueError("Bad subscription.")
    row, _ = PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={"user": user, "p256dh": p256dh, "auth": auth, "user_agent": (user_agent or "")[:300], "failures": 0},
    )
    return row


def unsubscribe(user, endpoint):
    return PushSubscription.objects.filter(user=user, endpoint=str(endpoint or "")[:600]).delete()[0]


def _contact():
    """The "sub" claim push services require: a plain mailto: address."""
    from email.utils import parseaddr

    address = parseaddr(getattr(settings, "DEFAULT_FROM_EMAIL", "") or "")[1]
    return f"mailto:{address if '@' in address else 'support@makonbook.uz'}"


def _send(subscription, payload, vapid):
    from pywebpush import WebPushException, webpush

    try:
        webpush(
            subscription_info={"endpoint": subscription.endpoint, "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth}},
            data=json.dumps(payload),
            vapid_private_key=vapid,
            vapid_claims={"sub": _contact()},
            ttl=24 * 3600,
            timeout=10,
        )
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (404, 410):
            subscription.delete()  # the device unsubscribed or the browser was reset
            return "gone"
        PushSubscription.objects.filter(pk=subscription.pk).update(failures=subscription.failures + 1)
        if subscription.failures + 1 >= MAX_FAILURES:
            subscription.delete()
        logger.warning("Web push failed with %s", status)
        return "failed"
    except Exception as exc:  # noqa: BLE001 - network trouble: try again next time
        logger.warning("Web push failed: %s", exc.__class__.__name__)
        return "failed"
    PushSubscription.objects.filter(pk=subscription.pk).update(last_success_at=timezone.now(), failures=0)
    return "sent"


def _vapid():
    # Vapid02 signs "Authorization: vapid t=…, k=…" (RFC 8292), which Apple's push service requires.
    from py_vapid import Vapid02

    return Vapid02.from_pem(keys().private_pem.encode())


def send_to_user(user, *, title, body="", url="/", tag=""):
    vapid = _vapid()
    results = [_send(sub, {"title": title, "body": body, "url": url or "/", "tag": tag}, vapid)
               for sub in PushSubscription.objects.filter(user=user)]
    return results.count("sent")


def push_recent_notifications(now=None):
    """Celery: push the in-cabinet notices of the last minutes. Returns how many devices got one."""
    from apps.sat.models import MakonNotification

    now = now or timezone.now()
    notices = list(
        MakonNotification.objects.select_related("user__profile").filter(
            pushed_at__isnull=True, created_at__gte=now - timedelta(minutes=RECENT_MINUTES),
            user__push_subscriptions__isnull=False,
        ).distinct().order_by("pk")[:500]
    )
    if not notices:
        return 0
    vapid = _vapid()
    sent = 0
    for notice in notices:
        # Claim it first, so two workers never push the same notice twice.
        if not MakonNotification.objects.filter(pk=notice.pk, pushed_at__isnull=True).update(pushed_at=now):
            continue
        from .i18n import localize_notice, user_language

        language = user_language(notice.user)
        payload = {"title": localize_notice(notice.title, language), "body": localize_notice(notice.message, language),
                   "url": notice.url or "/", "tag": f"n{notice.pk}"}
        for sub in PushSubscription.objects.filter(user_id=notice.user_id):
            sent += _send(sub, payload, vapid) == "sent"
    return sent
