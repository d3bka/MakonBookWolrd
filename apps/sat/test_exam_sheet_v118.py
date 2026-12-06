"""V118 → V133: the session page of the Exam Coordinator — answers come from the app, scoring by the key,
closing finalizes the seats (checked / absent), statuses with a reason and the journal, nobody else gets in."""
from datetime import timedelta

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.sat import exam_app
from apps.sat import term_exams as svc
from apps.sat.exam_models import ExamAnswerChange, ExamSeat, ExamSession
from apps.sat.models import Classroom, ClassroomMembership, Math_Question, Test


def write(seat, answers):
    """What the MakonBook Exam app does: the student's answers arrive and are scored."""
    now = timezone.now()
    seat.answers = answers
    seat.app_started_at = seat.app_started_at or now
    seat.entered_at = seat.entered_at or now
    svc.apply_score(seat, svc.questions_for(seat.session.test, seat.session.subject))
    seat.save()


class SheetTests(TestCase):
    def setUp(self):
        self.coordinator = User.objects.create_user("v118_coord", password="x")
        self.coordinator.groups.add(Group.objects.get_or_create(name="Exam Coordinator")[0])
        self.teacher = User.objects.create_user("v118_teacher", password="x")
        self.teacher.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        self.manager = User.objects.create_user("v118_manager", password="x")
        self.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        self.mine = Classroom.objects.create(teacher=self.teacher, name="Mine")
        self.aziz = self.kid("v118_aziz", self.mine)
        self.malika = self.kid("v118_malika", self.mine)
        test = Test.objects.create(name="MID-MATH", test_type=Test.TYPE_EXAM, is_available=False)
        for n, (answer, written) in enumerate([("A", False), ("C", False), ("2.5", True), ("D", False)], 1):
            Math_Question.objects.create(test=test, module="module_1", number=n, question=f"Q{n}", answer=answer, written=written)
        exam = svc.create_exam(kind="midterm", academic_year="2026/2027", classrooms=[self.mine])
        self.session = svc.create_session(exam, subject="math", test=test, starts_at=timezone.now() - timedelta(hours=2),
                                          duration_minutes=70)
        self.url = reverse("teacher_exam_sheet_root", args=[self.session.pk])

    def kid(self, username, classroom):
        user = User.objects.create_user(username, password="x", first_name=username.split("_")[1].title())
        ClassroomMembership.objects.create(classroom=classroom, user=user, role="student", status="approved")
        return user

    def seat(self, user):
        return ExamSeat.objects.get(session=self.session, student=user)

    def test_scoring_by_the_key_with_written_answers(self):
        write(self.seat(self.aziz), {"1": "A", "2": "B", "3": "5/2"})
        aziz = self.seat(self.aziz)
        self.assertEqual((aziz.correct, aziz.total, float(aziz.percent)), (2, 4, 50.0))  # q4 skipped = wrong
        self.assertEqual(aziz.sat_score, 500)

    def test_closing_checks_who_wrote_and_marks_the_rest_absent(self):
        write(self.seat(self.aziz), {"1": "A"})
        exam_app.close_session(self.session)
        aziz, malika = self.seat(self.aziz), self.seat(self.malika)
        self.assertEqual((aziz.status, malika.status), ("checked", "absent"))
        self.assertEqual(malika.percent, None)
        self.assertTrue(svc.readiness(ExamSession.objects.get(pk=self.session.pk))[0])  # nothing left to type

    def test_sessions_close_by_themselves_after_the_time(self):
        write(self.seat(self.aziz), {"1": "A"})
        self.assertEqual(svc.close_due_sessions(), 1)  # started 2 h ago, 70 min long
        self.assertIsNotNone(ExamSession.objects.get(pk=self.session.pk).closed_at)
        self.assertEqual(self.seat(self.aziz).status, "checked")
        self.assertEqual(svc.close_due_sessions(), 0)
        ExamSession.objects.filter(pk=self.session.pk).update(closed_at=None, starts_at=timezone.now() - timedelta(minutes=75))
        self.assertEqual(svc.close_due_sessions(), 0)  # within the 10-minute grace

    def test_annulled_needs_a_reason_and_goes_to_the_journal(self):
        write(self.seat(self.aziz), {"1": "A"})
        self.client.force_login(self.coordinator)
        aziz = self.seat(self.aziz)
        response = self.client.post(self.url, {"seat": aziz.pk, "status": "annulled", "reason": ""}, follow=True)
        self.assertContains(response, "Write why the work is annulled")
        self.client.post(self.url, {"seat": aziz.pk, "status": "annulled", "reason": "Used a phone"})
        aziz.refresh_from_db()
        self.assertEqual((aziz.status, aziz.status_reason, aziz.percent), ("annulled", "Used a phone", None))
        change = ExamAnswerChange.objects.get(seat=aziz)
        self.assertEqual((change.field, change.new_value, change.changed_by), ("status", "annulled", self.coordinator))

    def test_only_the_coordinator_and_the_owner_open_the_session(self):
        for outsider in (self.teacher, self.manager, self.aziz):
            self.client.force_login(outsider)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.client.post(reverse("teacher_exam_app_control_root", args=[self.session.pk]),
                                              {"action": "open"}).status_code, 403)
        owner = User.objects.create_user("v118_owner", password="x", is_superuser=True)
        self.client.force_login(owner)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_page_shows_the_key_and_marks_but_no_answer_inputs(self):
        write(self.seat(self.aziz), {"1": "A", "2": "B"})
        self.client.force_login(self.coordinator)
        page = self.client.get(self.url)
        self.assertContains(page, "Answer key")
        self.assertContains(page, 'class="sh118-cell ok"')
        self.assertContains(page, 'class="sh118-cell no"')
        self.assertNotContains(page, 'name="a_')  # nobody types answers any more
        self.assertNotContains(page, "Save the sheet")
        self.assertEqual(page.context["summary"]["entered"], 1)

    def test_no_status_change_after_publication(self):
        write(self.seat(self.aziz), {"1": "A"})
        exam_app.close_session(self.session)
        svc.publish(ExamSession.objects.get(pk=self.session.pk), self.coordinator)
        self.client.force_login(self.coordinator)
        response = self.client.post(self.url, {"seat": self.seat(self.aziz).pk, "status": "annulled", "reason": "x"}, follow=True)
        self.assertContains(response, "use “Correct”")
        self.assertEqual(self.seat(self.aziz).status, "checked")
        ExamSession.objects.filter(pk=self.session.pk).update(closed_at=None)  # even if it was never closed
        with self.assertRaises(svc.ExamError):  # a published session never opens again
            exam_app.open_session(ExamSession.objects.get(pk=self.session.pk))
        self.assertNotContains(self.client.get(self.url), "Open the session")
