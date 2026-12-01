"""V125: MakonBook as a phone app (PWA) and web push notifications."""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.base import push
from apps.base.models import PushSubscription, WebPushKeys
from apps.sat.models import MakonNotification

SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "BPk3", "auth": "x1"}}


class PwaTests(TestCase):
    def test_manifest_service_worker_and_offline_page(self):
        manifest = self.client.get("/manifest.webmanifest")
        self.assertEqual(manifest["Content-Type"], "application/manifest+json")
        data = manifest.json()
        self.assertEqual((data["name"], data["display"], data["start_url"]), ("MakonBook", "standalone", "/dashboard/?source=app"))
        self.assertEqual({i["sizes"] for i in data["icons"]}, {"192x192", "512x512"})
        worker = self.client.get("/sw.js")
        self.assertEqual(worker["Content-Type"], "application/javascript")
        self.assertEqual(worker["Service-Worker-Allowed"], "/")
        self.assertContains(worker, 'addEventListener("push"')
        self.assertContains(self.client.get("/offline/"), "No internet")

    def test_pages_link_the_manifest_and_load_the_script_when_signed_in(self):
        kid = User.objects.create_user("v125_kid", password="x")
        self.client.force_login(kid)
        page = self.client.get(reverse("student_dashboard_root"))
        self.assertContains(page, 'rel="manifest" href="/manifest.webmanifest"')
        self.assertContains(page, "makon-pwa-v125.js")
        self.assertContains(page, "data-push-card")
        self.assertContains(self.client.get(reverse("settings_page")), "MakonBook on your phone")


class PushTests(TestCase):
    def setUp(self):
        self.kid = User.objects.create_user("v125_push", password="x")
        self.client.force_login(self.kid)

    def test_keys_are_made_once(self):
        first = push.keys()
        self.assertEqual(push.keys().pk, first.pk)
        self.assertEqual(WebPushKeys.objects.count(), 1)
        self.assertEqual(len(first.public_key), 87)  # 65-byte P-256 point in base64url
        self.assertEqual(self.client.get(reverse("push_key")).json(), {"key": first.public_key, "subscribed": False})

    def test_subscribe_and_unsubscribe(self):
        response = self.client.post(reverse("push_subscribe"), json.dumps(SUB), content_type="application/json",
                                    HTTP_USER_AGENT="Android Chrome")
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(PushSubscription.objects.get().user_agent, "Android Chrome")
        bad = self.client.post(reverse("push_subscribe"), json.dumps({"endpoint": "http://x"}), content_type="application/json")
        self.assertEqual(bad.status_code, 400)
        self.client.post(reverse("push_unsubscribe"), json.dumps({"endpoint": SUB["endpoint"]}), content_type="application/json")
        self.assertFalse(PushSubscription.objects.exists())

    def test_recent_notices_are_pushed_once_including_bulk_created(self):
        push.subscribe(self.kid, SUB)
        other = User.objects.create_user("v125_nosub", password="x")
        MakonNotification.objects.bulk_create([
            MakonNotification(user=self.kid, type="homework", title="New homework: DAY12", message="SAT A", url="/homework/"),
            MakonNotification(user=other, type="homework", title="New homework: DAY12"),
        ])
        old = MakonNotification.objects.create(user=self.kid, type="lesson", title="Old")
        MakonNotification.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(hours=1))
        with mock.patch("pywebpush.webpush") as send:
            self.assertEqual(push.push_recent_notifications(), 1)
            self.assertEqual(push.push_recent_notifications(), 0)  # never twice
        payload = json.loads(send.call_args.kwargs["data"])
        self.assertEqual((payload["title"], payload["url"]), ("New homework: DAY12", "/homework/"))
        self.assertEqual(send.call_args.kwargs["subscription_info"]["endpoint"], SUB["endpoint"])
        self.assertIsNone(MakonNotification.objects.get(user=other).pushed_at)  # no device: left alone
        self.assertIsNotNone(PushSubscription.objects.get().last_success_at)

    def test_a_gone_device_is_forgotten(self):
        from pywebpush import WebPushException

        push.subscribe(self.kid, SUB)
        MakonNotification.objects.create(user=self.kid, type="homework", title="Hi")
        gone = WebPushException("Gone", response=SimpleNamespace(status_code=410))
        with mock.patch("pywebpush.webpush", side_effect=gone):
            push.push_recent_notifications()
        self.assertFalse(PushSubscription.objects.exists())

    def test_test_push_from_settings(self):
        push.subscribe(self.kid, SUB)
        with mock.patch("pywebpush.webpush") as send:
            self.assertEqual(self.client.post(reverse("push_test")).json(), {"ok": True, "sent": 1})
        self.assertIn("notifications are on", json.loads(send.call_args.kwargs["data"])["title"])

    def test_contact_claim_is_a_plain_address(self):
        from django.test import override_settings

        with override_settings(DEFAULT_FROM_EMAIL="MakonBook <hello@makonbook.uz>"):
            self.assertEqual(push._contact(), "mailto:hello@makonbook.uz")
        with override_settings(DEFAULT_FROM_EMAIL="webmaster@localhost"):
            self.assertEqual(push._contact(), "mailto:webmaster@localhost")
        with override_settings(DEFAULT_FROM_EMAIL=""):
            self.assertEqual(push._contact(), "mailto:support@makonbook.uz")
