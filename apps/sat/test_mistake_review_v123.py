"""V123: mistakes come back on their own — 1 day after a wrong answer, 3 days after the first right one;
two right in a row fix one, and a fixed mistake gets a last check after 7 days."""
import json
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.sat.mistakes import record_drill_answer
from apps.sat.models import English_Question, StudentMistake, Test, TestModule, TestReview


class ReviewScheduleTests(TestCase):
    def setUp(self):
        self.kid = User.objects.create_user("v123_kid", password="x")
        self.test = Test.objects.create(name="DAY3", is_available=True)
        self.q = English_Question.objects.create(test=self.test, module="module_1", number=1, question="Q",
                                                 a="a", b="b", c="c", d="d", answer="B", response_type="multiple_choice")
        self.t0 = timezone.now()

    def at(self, days, answer):
        with mock.patch("django.utils.timezone.now", return_value=self.t0 + timedelta(days=days)):
            return record_drill_answer(self.kid, "english", self.q, answer)

    def row(self):
        return StudentMistake.objects.get(user=self.kid, question_id=self.q.pk)

    def make_mistake(self):
        StudentMistake.objects.create(user=self.kid, section="english", question_id=self.q.pk, test=self.test,
                                      last_wrong_at=self.t0, due_at=self.t0 + timedelta(days=1))

    def test_the_whole_path_1_3_7(self):
        self.make_mistake()
        self.at(1, "B")                                       # day 1: right → back in 3 days
        row = self.row()
        self.assertEqual((row.status, row.right_streak), ("open", 1))
        self.assertEqual(row.due_at.date(), (self.t0 + timedelta(days=4)).date())
        self.at(2, "B")                                       # too early: does not count
        self.assertEqual(self.row().status, "open")
        self.at(4, "B")                                       # day 4: second right → fixed, last check in 7 days
        row = self.row()
        self.assertEqual((row.status, row.right_streak), ("fixed", 2))
        self.assertEqual(row.due_at.date(), (self.t0 + timedelta(days=11)).date())
        self.at(11, "B")                                      # last check passed: done for good
        self.assertIsNone(self.row().due_at)

    def test_a_wrong_answer_starts_again_tomorrow(self):
        self.make_mistake()
        self.at(1, "B")
        self.at(4, "A")                                       # wrong on the 3-day review
        row = self.row()
        self.assertEqual((row.status, row.right_streak, row.wrong_count), ("open", 0, 2))
        self.assertEqual(row.due_at.date(), (self.t0 + timedelta(days=5)).date())

    def test_failing_the_last_check_reopens(self):
        self.make_mistake()
        self.at(1, "B")
        self.at(4, "B")
        self.at(11, "C")
        self.assertEqual((self.row().status, self.row().right_streak), ("open", 0))

    def test_a_new_test_attempt_creates_a_mistake_due_tomorrow(self):
        attempt = uuid.uuid4()
        TestModule.objects.create(test=self.test, user=self.kid, section="english", module="m1", attempt_id=attempt,
                                  answers=json.dumps({"answers": [{"questionID": self.q.pk, "answer": "A"}]}))
        TestReview.objects.create(test=self.test, user=self.kid, key=f"v123-{attempt}", attempt_id=attempt, score=500)
        self.client.force_login(self.kid)
        page = self.client.get(reverse("student_mistakes_root"))
        row = self.row()
        self.assertGreater(row.due_at, timezone.now() + timedelta(hours=20))
        self.assertContains(page, "next review")
        self.assertEqual(page.context["mistake_due_count"], 0)


class ReviewPageTests(TestCase):
    def setUp(self):
        self.kid = User.objects.create_user("v123_kid2", password="x")
        test = Test.objects.create(name="DAY4", is_available=True)
        self.qs = [English_Question.objects.create(test=test, module="module_1", number=n, question=f"Q{n}",
                                                   a="a", b="b", answer="B", response_type="multiple_choice")
                   for n in range(1, 4)]
        now = timezone.now()
        for q, due in zip(self.qs, [now - timedelta(hours=2), now - timedelta(days=1), now + timedelta(days=2)]):
            StudentMistake.objects.create(user=self.kid, section="english", question_id=q.pk, test=test, due_at=due)
        self.client.force_login(self.kid)

    def test_review_for_today_and_the_badge(self):
        page = self.client.get(reverse("student_mistakes_root"))
        self.assertContains(page, "Review for today (2)")
        self.assertContains(page, "review today")
        self.assertEqual(page.context["student_mistakes_due_count"], 2)
        drill = self.client.get(reverse("student_mistakes_drill_root"), {"mode": "due"})
        self.assertEqual([r.question_id for r in drill.context["drill_rows"]], [self.qs[1].pk, self.qs[0].pk])  # oldest first

    def test_check_says_when_it_comes_back(self):
        result = self.client.post(reverse("student_mistake_check_root"),
                                  json.dumps({"section": "english", "question_id": self.qs[0].pk, "answer": "A"}),
                                  content_type="application/json").json()
        self.assertFalse(result["correct"])
        self.assertTrue(result["review"].startswith("It comes back tomorrow"))
        result = self.client.post(reverse("student_mistake_check_root"),
                                  json.dumps({"section": "english", "question_id": self.qs[1].pk, "answer": "B"}),
                                  content_type="application/json").json()
        self.assertTrue(result["review"].startswith("One more right answer on"))
