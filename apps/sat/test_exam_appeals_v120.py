"""V120: Mid/Final — re-check requests, e-mail confirmation for results, reminders."""
import re
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.base.models import UserProfile
from apps.ratings.models import TermGrade
from apps.sat import term_exams as svc
from apps.sat.exam_models import ExamAppeal, ExamSeat, ExamSession
from apps.sat.models import Classroom, ClassroomMembership, MakonNotification, Math_Question, Test


class Base(TestCase):
    def setUp(self):
        self.teacher = User.objects.create_user("v120_teacher", password="x")
        self.teacher.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        self.coordinator = User.objects.create_user("v120_coord", password="x")
        self.coordinator.groups.add(Group.objects.get_or_create(name="Exam Coordinator")[0])
        self.classroom = Classroom.objects.create(teacher=self.teacher, name="SAT A")
        self.aziz = User.objects.create_user("v120_aziz", email="aziz@example.com", password="x", first_name="Aziz")
        ClassroomMembership.objects.create(classroom=self.classroom, user=self.aziz, role="student", status="approved")
        test = Test.objects.create(name="MID-M", test_type=Test.TYPE_EXAM, is_available=False)
        for n, answer in enumerate("ABCD", 1):
            Math_Question.objects.create(test=test, module="module_1", number=n, question=f"Q{n}", answer=answer)
        self.exam = svc.create_exam(kind="midterm", academic_year="2026/2027", classrooms=[self.classroom])
        self.session = svc.create_session(self.exam, subject="math", test=test, starts_at=timezone.now() - timedelta(hours=3),
                                          duration_minutes=70)
        self.seat = ExamSeat.objects.get(session=self.session, student=self.aziz)

    def publish(self, answers="ABC"):
        from apps.sat.test_exam_sheet_v118 import write

        write(self.seat, {str(n): v for n, v in enumerate(answers, 1)})
        svc.set_status(ExamSeat.objects.get(pk=self.seat.pk), self.coordinator, "checked")
        with self.captureOnCommitCallbacks(execute=True):
            svc.publish(self.session)
        self.seat.refresh_from_db()


class AppealTests(Base):
    def test_request_reject_and_only_once(self):
        self.publish()
        url = reverse("student_exam_result_root", args=[self.seat.pk])
        self.client.force_login(self.aziz)
        self.assertContains(self.client.get(url), "Request a re-check")
        self.client.post(url, {"action": "appeal", "reason": "Question 4: I wrote D."})
        appeal = ExamAppeal.objects.get()
        # V133: the exam coordinator is told, not the class teacher.
        self.assertTrue(MakonNotification.objects.filter(user=self.coordinator, title__startswith="Re-check requested").exists())
        self.assertFalse(MakonNotification.objects.filter(user=self.teacher, title__startswith="Re-check requested").exists())
        page = self.client.post(url, {"action": "appeal", "reason": "again"}, follow=True)
        self.assertContains(page, "can be requested once")

        self.client.force_login(self.coordinator)
        appeals = reverse("teacher_exam_appeals_root")
        self.assertContains(self.client.get(appeals), "Question 4: I wrote D.")
        self.client.post(appeals, {"appeal": appeal.pk, "response": "The app saved B for question 4."})
        appeal.refresh_from_db()
        self.assertEqual(appeal.status, "rejected")
        self.client.force_login(self.aziz)
        self.assertContains(self.client.get(url), "Your score stays the same.")

    def test_correction_answers_the_request(self):
        self.publish()
        appeal = svc.create_appeal(self.seat, "Question 4 is D on my paper.")
        self.client.force_login(self.coordinator)
        url = reverse("exam_seat_correct_root", args=[self.seat.pk])
        self.assertContains(self.client.get(url, {"appeal": appeal.pk}), "Question 4 is D on my paper.")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"a_1": "A", "a_2": "B", "a_3": "C", "a_4": "D", "status": "checked",
                                   "reason": "D was on the paper", "appeal": appeal.pk})
        appeal.refresh_from_db()
        self.assertEqual((appeal.status, appeal.response), ("accepted", "D was on the paper"))
        self.assertEqual(float(TermGrade.objects.get(student=self.aziz).score), 100.0)

    def test_no_request_after_three_days(self):
        self.publish()
        ExamSession.objects.filter(pk=self.session.pk).update(published_at=timezone.now() - timedelta(days=3, minutes=1))
        self.seat.refresh_from_db()
        self.assertFalse(svc.can_appeal(self.seat))
        with self.assertRaises(svc.ExamError):
            svc.create_appeal(self.seat, "late")

    def test_teachers_do_not_see_the_requests(self):
        self.publish()
        svc.create_appeal(self.seat, "Question 4")
        self.assertFalse(svc.appeals_for(self.teacher).exists())  # V133: even the class teacher
        self.assertTrue(svc.appeals_for(self.coordinator).exists())
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(reverse("teacher_exam_appeals_root")).status_code, 403)


class EmailTests(Base):
    def test_code_confirms_the_email(self):
        self.aziz.email = ""
        self.aziz.save()
        url = reverse("student_exams_root")
        self.client.force_login(self.aziz)
        self.assertContains(self.client.get(url), "Add your e-mail to get exam results")
        self.client.post(url, {"action": "send_code", "email": "aziz.k@gmail.com"})
        code = re.search(r"code: (\d{6})", mail.outbox[0].body).group(1)
        page = self.client.post(url, {"action": "confirm_code", "code": "000000" if code != "000000" else "111111"}, follow=True)
        self.assertContains(page, "Wrong code")
        page = self.client.post(url, {"action": "confirm_code", "code": code}, follow=True)
        self.assertContains(page, "E-mail confirmed: aziz.k@gmail.com")
        self.aziz.refresh_from_db()
        self.assertEqual(self.aziz.email, "aziz.k@gmail.com")
        self.assertIsNotNone(UserProfile.objects.get(user=self.aziz).email_verified_at)
        self.assertNotContains(self.client.get(url), "get exam results")

    def test_someone_elses_email_is_refused(self):
        User.objects.create_user("v120_other", email="taken@gmail.com", password="x")
        self.client.force_login(self.aziz)
        page = self.client.post(reverse("student_exams_root"), {"action": "send_code", "email": "taken@gmail.com"}, follow=True)
        self.assertContains(page, "belongs to another MakonBook account")
        self.assertEqual(len(mail.outbox), 0)

    def test_sheet_lists_students_without_email(self):
        self.aziz.email = ""
        self.aziz.save()
        self.client.force_login(self.coordinator)
        page = self.client.get(reverse("teacher_exam_sheet_root", args=[self.session.pk]))
        self.assertContains(page, "No e-mail for the results (1)")


class ReminderTests(Base):
    def test_day_and_hour_reminders_once_each(self):
        ExamSession.objects.filter(pk=self.session.pk).update(starts_at=timezone.now() + timedelta(hours=20))
        self.assertEqual(svc.send_reminders(), (1, 0))
        self.assertEqual(svc.send_reminders(), (0, 0))
        ExamSession.objects.filter(pk=self.session.pk).update(starts_at=timezone.now() + timedelta(minutes=50))
        self.assertEqual(svc.send_reminders(), (0, 1))
        self.assertEqual(svc.send_reminders(), (0, 0))
        titles = list(MakonNotification.objects.filter(user=self.aziz).values_list("title", flat=True))
        self.assertEqual(len(titles), 2)
        self.assertTrue(any("in an hour" in t for t in titles))
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("apps.sat.tasks.send_exam_reminders", {e["task"] for e in settings.CELERY_BEAT_SCHEDULE.values()})

    def test_absent_or_far_away_sessions_get_nothing(self):
        ExamSession.objects.filter(pk=self.session.pk).update(starts_at=timezone.now() + timedelta(days=3))
        self.assertEqual(svc.send_reminders(), (0, 0))
