"""V119: publishing Mid/Final results — grades per subject, notices, the student's result, corrections."""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.ratings.models import TermGrade
from apps.sat import term_exams as svc
from apps.sat.exam_models import ExamAnswerChange, ExamSeat, ExamSession
from apps.sat.models import Classroom, ClassroomMembership, MakonNotification, Math_Question, Test


class PublishBase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user("v119_manager", password="x")
        self.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        self.coordinator = User.objects.create_user("v119_coord", password="x")
        self.coordinator.groups.add(Group.objects.get_or_create(name="Exam Coordinator")[0])
        self.teacher = User.objects.create_user("v119_teacher", password="x")
        self.teacher.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        self.classroom = Classroom.objects.create(teacher=self.teacher, name="SAT A")
        self.aziz = self.kid("v119_aziz", "aziz@example.com")
        self.malika = self.kid("v119_malika", "")
        test = Test.objects.create(name="FINAL-MATH", test_type=Test.TYPE_EXAM, is_available=False)
        for n, answer in enumerate("ABCD", 1):
            Math_Question.objects.create(test=test, module="module_1", number=n, question=f"SECRET-QUESTION-{n}", answer=answer)
        self.exam = svc.create_exam(kind="final", academic_year="2026/2027", classrooms=[self.classroom])
        self.session = svc.create_session(self.exam, subject="math", test=test, starts_at=timezone.now() - timedelta(hours=3),
                                          duration_minutes=70)
        self.detail = reverse("manager_exam_detail_root", args=[self.exam.pk])

    def kid(self, username, email):
        user = User.objects.create_user(username, email=email, password="x", first_name=username.split("_")[1].title())
        ClassroomMembership.objects.create(classroom=self.classroom, user=user, role="student", status="approved")
        return user

    def seat(self, user):
        return ExamSeat.objects.get(session=self.session, student=user)

    def enter(self, aziz=("A", "B", "C", ""), malika_status="absent"):
        """V133: Aziz wrote in the app; the coordinator sets the statuses (nobody types answers)."""
        from apps.sat.test_exam_sheet_v118 import write

        write(self.seat(self.aziz), {str(n): v for n, v in enumerate(aziz, 1) if v})
        svc.set_status(self.seat(self.aziz), self.coordinator, "checked")
        if malika_status != "pending":
            svc.set_status(self.seat(self.malika), self.coordinator, malika_status)


class PublishTests(PublishBase):
    def test_cannot_publish_while_someone_is_not_checked(self):
        self.enter(malika_status="pending")
        ready, reason = svc.readiness(self.session)
        self.assertFalse(ready)
        self.assertEqual(reason, "1 student is not checked yet.")
        self.client.force_login(self.coordinator)
        page = self.client.post(self.detail, {"action": "publish_now", "session": self.session.pk}, follow=True)
        self.assertContains(page, "1 student is not checked yet.")
        self.assertIsNone(ExamSession.objects.get(pk=self.session.pk).published_at)

    def test_publish_writes_the_grade_per_subject_and_tells_the_student(self):
        self.enter()
        self.client.force_login(self.coordinator)
        with self.captureOnCommitCallbacks(execute=True):
            page = self.client.post(self.detail, {"action": "publish_now", "session": self.session.pk}, follow=True)
        self.assertContains(page, "Published: 1 grade written")
        grade = TermGrade.objects.get(student=self.aziz)
        self.assertEqual((grade.term, grade.subject, grade.academic_year, float(grade.score)), ("final", "math", "2026/2027", 75.0))
        self.assertFalse(TermGrade.objects.filter(student=self.malika).exists())  # absent: retake
        notice = MakonNotification.objects.get(user=self.aziz)
        self.assertEqual(notice.title, "Results are out: Final · Math")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Your score: 75%", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["aziz@example.com"])

    def test_scheduled_publication_waits_for_the_time_and_for_every_check(self):
        self.enter(malika_status="pending")
        svc.schedule_publish(self.session, timezone.now() + timedelta(hours=1))
        self.assertEqual(svc.publish_due(), 0)  # not time yet
        ExamSession.objects.filter(pk=self.session.pk).update(publish_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(svc.publish_due(), 0)  # Malika still not checked
        svc.set_status(self.seat(self.malika), self.coordinator, "absent")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(svc.publish_due(), 1)
        self.assertIsNotNone(ExamSession.objects.get(pk=self.session.pk).published_at)
        self.assertIn("apps.sat.tasks.publish_due_exam_sessions",
                      {e["task"] for e in settings.CELERY_BEAT_SCHEDULE.values()})


class ResultTests(PublishBase):
    def publish(self):
        self.enter()
        with self.captureOnCommitCallbacks(execute=True):
            svc.publish(self.session, self.coordinator)

    def test_student_sees_score_and_grid_but_never_the_questions(self):
        self.client.force_login(self.aziz)
        early = self.client.get(reverse("student_exam_result_root", args=[self.seat(self.aziz).pk]), follow=True)
        self.assertContains(early, "not published yet")
        self.publish()
        page = self.client.get(reverse("student_exam_result_root", args=[self.seat(self.aziz).pk]))
        self.assertContains(page, "75%")
        self.assertContains(page, "~650")
        self.assertEqual(page.context["grid"], [(1, "right"), (2, "right"), (3, "right"), (4, "skipped")])
        self.assertNotContains(page, "SECRET-QUESTION")  # no question text
        self.assertNotContains(page, "FINAL-MATH")  # no variant name
        self.assertContains(self.client.get(reverse("student_exams_root")), "75% · see the result")
        # Someone else's seat
        self.assertEqual(self.client.get(reverse("student_exam_result_root", args=[self.seat(self.malika).pk])).status_code, 404)

    def test_correction_after_publication(self):
        self.publish()
        mail.outbox.clear()
        url = reverse("exam_seat_correct_root", args=[self.seat(self.aziz).pk])
        self.client.force_login(self.coordinator)
        page = self.client.post(url, {"a_1": "A", "a_2": "B", "a_3": "C", "a_4": "D", "status": "checked", "reason": ""}, follow=True)
        self.assertContains(page, "Write the reason")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"a_1": "A", "a_2": "B", "a_3": "C", "a_4": "D", "status": "checked",
                                   "reason": "Question 4 has two right answers"})
        seat = self.seat(self.aziz)
        self.assertEqual(float(seat.percent), 100.0)
        self.assertEqual(float(TermGrade.objects.get(student=self.aziz).score), 100.0)
        change = ExamAnswerChange.objects.get(seat=seat, field="4")
        self.assertEqual((change.old_value, change.new_value, change.reason), ("", "D", "Question 4 has two right answers"))
        self.assertIn("Result corrected", mail.outbox[0].subject)
        # Annulled after publication removes the grade
        self.client.post(url, {"a_1": "A", "status": "annulled", "reason": "Copied from a phone"})
        self.assertFalse(TermGrade.objects.filter(student=self.aziz).exists())

    def test_sheet_is_read_only_after_publication_and_others_cannot_correct(self):
        self.publish()
        self.client.force_login(self.coordinator)
        page = self.client.get(reverse("teacher_exam_sheet_root", args=[self.session.pk]))
        self.assertContains(page, "The results are published.")
        self.assertContains(page, "Correct</a>")
        for other in (self.teacher, self.manager):  # V133: even the class teacher and the manager
            self.client.force_login(other)
            self.assertEqual(self.client.get(reverse("exam_seat_correct_root", args=[self.seat(self.aziz).pk])).status_code, 403)

    def test_teachers_and_managers_see_published_totals_only(self):
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse("teacher_exams_root")), "No results yet")
        self.publish()
        page = self.client.get(reverse("teacher_exams_root"))
        self.assertContains(page, "Aziz")
        self.assertContains(page, "75%")
        self.assertNotContains(page, "SECRET-QUESTION")
        self.assertNotContains(page, "Answer key")
        self.assertNotContains(page, "Malika")  # absent: no result
        other = User.objects.create_user("v119_other_teacher", password="x")
        other.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        self.client.force_login(other)
        self.assertNotContains(self.client.get(reverse("teacher_exams_root")), "Aziz")  # not their class
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("teacher_exams_root")), "Aziz")  # managers see every class

    def test_parent_sees_the_grade_only_after_publication(self):
        self.enter()
        self.assertFalse(TermGrade.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            svc.publish(self.session, self.coordinator)
        self.assertTrue(TermGrade.objects.filter(student=self.aziz, subject="math").exists())
