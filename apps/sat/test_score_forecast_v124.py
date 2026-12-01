"""V124: SAT score forecast from practice tests."""
import uuid
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.sat import score_forecast as sf
from apps.sat.models import DreamUniversity, StudentGoalProfile, Test, TestReview


class ForecastTests(TestCase):
    def setUp(self):
        cache.clear()
        self.kid = User.objects.create_user("v124_kid", password="x", first_name="A", last_name="B")
        self.now = timezone.now()
        self.scores = {}

    def attempt(self, days_ago, english, math, name=None):
        test = Test.objects.create(name=name or f"DAY-{uuid.uuid4().hex[:6]}", is_available=True)
        review = TestReview.objects.create(test=test, user=self.kid, key=f"v124-{uuid.uuid4()}", attempt_id=uuid.uuid4(),
                                           score=(english or 0) + (math or 0))
        TestReview.objects.filter(pk=review.pk).update(created_at=self.now - timedelta(days=days_ago))
        self.scores[review.pk] = {k: v for k, v in (("english", english), ("math", math)) if v}
        return review

    def run_forecast(self):
        with mock.patch.object(sf, "_section_scores", side_effect=lambda review: self.scores[review.pk]):
            return sf.forecast(self.kid, now=self.now, use_cache=False)

    def goal(self, target=1400, weeks=8):
        StudentGoalProfile.objects.create(user=self.kid, dream_university=DreamUniversity.objects.create(name="U", country="US"),
                                          target_sat_score=target, exam_date=timezone.localdate(self.now) + timedelta(weeks=weeks))

    def test_rising_student(self):
        for days, eng, mat in [(60, 520, 500), (45, 540, 520), (30, 560, 540), (15, 570, 560), (2, 590, 580)]:
            self.attempt(days, eng, mat)
        self.goal(target=1400, weeks=8)
        f = self.run_forecast()
        self.assertTrue(f["ready"])
        self.assertEqual(f["current"], 580 + 570)          # weighted towards the newest
        self.assertGreater(f["forecast"], f["current"])
        self.assertLessEqual(f["forecast"] - f["current"], 2 * sf.MAX_GAIN)
        self.assertGreater(f["pace_per_week"], 0)
        self.assertLess(f["low"], f["forecast"])
        self.assertGreater(f["high"], f["forecast"])
        self.assertFalse(f["on_track"])
        self.assertGreater(f["needed_per_week"], 0)
        self.assertEqual(f["confidence"], "high")

    def test_one_lucky_test_does_not_promise_too_much(self):
        self.attempt(20, 400, 400)
        self.attempt(10, 420, 410)
        self.attempt(1, 700, 700)
        f = self.run_forecast()
        self.assertLessEqual(f["forecast"], 1600)
        self.assertLessEqual(f["sections"]["english"]["forecast"] - f["sections"]["english"]["now"], sf.MAX_GAIN)

    def test_one_section_only_is_not_ready(self):
        self.attempt(5, 600, None)
        f = self.run_forecast()
        self.assertFalse(f["ready"])
        self.assertIn("english", f["sections"])

    def test_on_track_and_no_trend_with_few_tests(self):
        self.attempt(3, 700, 690)
        self.goal(target=1300)
        f = self.run_forecast()
        self.assertEqual(f["pace_per_week"], 0)               # one test: no trend
        self.assertTrue(f["on_track"])
        self.assertEqual(f["confidence"], "low")

    def test_old_and_non_practice_attempts_are_ignored(self):
        self.attempt(200, 500, 500)                           # too old
        placement = self.attempt(3, 500, 500)
        Test.objects.filter(pk=placement.test_id).update(test_type=Test.TYPE_PLACEMENT)
        self.assertEqual(self.run_forecast()["tests_used"], 0)

    def test_progress_page_and_dashboard(self):
        self.attempt(10, 560, 540)
        self.attempt(2, 580, 560)
        self.goal()
        self.client.force_login(self.kid)
        with mock.patch.object(sf, "_section_scores", side_effect=lambda review: self.scores[review.pk]):
            page = self.client.get(reverse("student_progress_root"))
            self.assertContains(page, "Where your SAT score is heading")
            self.assertEqual(page.context["score_forecast"]["current"], 570 + 550)  # (560+2·580)/3, (540+2·560)/3
            self.assertContains(page, "~1120")
            home = self.client.get(reverse("student_dashboard_root"))
        self.assertContains(home, "Score forecast")

    def test_section_scores_fall_back_to_the_run_mode(self):
        test = Test.objects.create(name="RW-ONLY", is_available=True)
        review = TestReview.objects.create(test=test, user=self.kid, key="v124-rw", attempt_id=uuid.uuid4(), score=610,
                                           run_mode="rw_only")
        self.assertEqual(sf._section_scores(review), {"english": 610})

    def test_sections_follow_the_saved_score(self):
        test = Test.objects.create(name="FULL", is_available=True)
        review = TestReview.objects.create(test=test, user=self.kid, key="v124-full", attempt_id=uuid.uuid4(), score=1120)
        with mock.patch("apps.sat.views._calculate_attempt_score",
                        return_value={"sections": {"english": {"score": 380}, "math": {"score": 510}}}):
            sections = sf._section_scores(review)
        self.assertEqual(sum(sections.values()), 1120)
        self.assertEqual(sections, {"english": 478, "math": 642})
