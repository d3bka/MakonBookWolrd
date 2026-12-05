"""V126: interface language — the student's choice of English, Russian or Uzbek."""
import json
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from apps.base import push
from apps.base.i18n import localize_notice
from apps.base.models import UserProfile
from apps.sat.models import MakonNotification


class LanguageTests(TestCase):
    def setUp(self):
        self.kid = User.objects.create_user("v126_kid", password="x", first_name="Aziz", last_name="K")
        self.client.force_login(self.kid)

    def choose(self, code):
        return self.client.post(reverse("settings_page"), {"action": "language", "language": code}, follow=True)

    def test_english_by_default_and_switching(self):
        page = self.client.get(reverse("student_dashboard_root"))
        self.assertContains(page, '<html lang="en"')
        self.assertContains(page, "<span>Mistakes</span>")
        page = self.choose("ru")
        self.assertContains(page, "Язык сохранён.")
        self.assertEqual(UserProfile.objects.get(user=self.kid).language, "ru")
        page = self.client.get(reverse("student_dashboard_root"))
        self.assertContains(page, '<html lang="ru"')
        self.assertContains(page, "<span>Ошибки</span>")
        self.assertContains(page, "<span>Домашние задания</span>")
        self.choose("uz")
        page = self.client.get(reverse("settings_page"))
        self.assertContains(page, "<span>Xatolar</span>")
        self.assertContains(page, "MakonBook telefoningizda")
        self.assertContains(page, '<option value="uz" selected>')
        self.choose("en")
        self.assertEqual(UserProfile.objects.get(user=self.kid).language, "")
        self.choose("fr")  # not offered: ignored
        self.assertEqual(UserProfile.objects.get(user=self.kid).language, "")

    def test_language_of_one_user_does_not_leak_to_the_next_request(self):
        self.choose("ru")
        other = User.objects.create_user("v126_other", password="x")
        self.client.force_login(other)
        self.assertContains(self.client.get(reverse("student_dashboard_root")), "<span>Mistakes</span>")

    def test_older_notices_are_translated_when_shown(self):
        self.assertEqual(localize_notice("New homework: DAY 12", "ru"), "Новое ДЗ: DAY 12")
        self.assertEqual(localize_notice("Words in context: not done", "uz"), "Words in context: bajarilmadi")
        self.assertEqual(localize_notice("Results are out: Mid-term · Math", "uz"), "Natijalar eʼlon qilindi: Mid-term · Math")
        self.assertEqual(localize_notice("Your score: 75% (about 650 on the SAT scale).", "ru"),
                         "Ваш балл: 75% (примерно 650 по шкале SAT).")
        self.assertEqual(localize_notice("Something new", "ru"), "Something new")
        self.assertEqual(localize_notice("New homework: DAY 12", "en"), "New homework: DAY 12")
        MakonNotification.objects.create(user=self.kid, type="homework", title="New homework: DAY 12", message="SAT A")
        self.choose("ru")
        self.assertContains(self.client.get(reverse("student_dashboard_root")), "Новое ДЗ: DAY 12")

    def test_push_is_sent_in_the_students_language(self):
        UserProfile.objects.filter(user=self.kid).update(language="uz")
        push.subscribe(self.kid, {"endpoint": "https://fcm.googleapis.com/x", "keys": {"p256dh": "a", "auth": "b"}})
        MakonNotification.objects.create(user=self.kid, type="homework", title="New homework: DAY 12")
        with mock.patch("pywebpush.webpush") as send:
            push.push_recent_notifications()
        self.assertEqual(json.loads(send.call_args.kwargs["data"])["title"], "Yangi uy vazifasi: DAY 12")
        with mock.patch("pywebpush.webpush") as send:
            self.client.post(reverse("push_test"))
        self.assertEqual(json.loads(send.call_args.kwargs["data"])["title"], "MakonBook bildirishnomalari yoqildi")
