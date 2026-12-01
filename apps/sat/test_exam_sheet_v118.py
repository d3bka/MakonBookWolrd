"""V118: paper answers for Mid/Final — the teacher's sheet, scoring by the key, statuses and the journal."""
from datetime import timedelta

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.sat import term_exams as svc
from apps.sat.exam_models import ExamAnswerChange, ExamSeat, ExamSession
from apps.sat.models import Classroom, ClassroomMembership, Math_Question, Test


class SheetTests(TestCase):
    def setUp(self):
        self.teacher = User.objects.create_user("v118_teacher", password="x")
        self.teacher.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        self.other_teacher = User.objects.create_user("v118_other", password="x")
        self.other_teacher.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        self.mine = Classroom.objects.create(teacher=self.teacher, name="Mine")
        self.theirs = Classroom.objects.create(teacher=self.other_teacher, name="Theirs")
        self.aziz = self.kid("v118_aziz", self.mine)
        self.malika = self.kid("v118_malika", self.mine)
        self.bek = self.kid("v118_bek", self.theirs)
        test = Test.objects.create(name="MID-MATH", test_type=Test.TYPE_EXAM, is_available=False)
        for n, (answer, written) in enumerate([("A", False), ("C", False), ("2.5", True), ("D", False)], 1):
            Math_Question.objects.create(test=test, module="module_1", number=n, question=f"Q{n}", answer=answer, written=written)
        exam = svc.create_exam(kind="midterm", academic_year="2026/2027", classrooms=[self.mine, self.theirs])
        self.session = svc.create_session(exam, subject="math", test=test, starts_at=timezone.now() - timedelta(hours=2),
                                          duration_minutes=70)
        self.url = reverse("teacher_exam_sheet_root", args=[self.session.pk])

    def kid(self, username, classroom):
        user = User.objects.create_user(username, password="x", first_name=username.split("_")[1].title())
        ClassroomMembership.objects.create(classroom=classroom, user=user, role="student", status="approved")
        return user

    def seat(self, user):
        return ExamSeat.objects.get(session=self.session, student=user)

    def post(self, data, **extra):
        self.client.force_login(self.teacher)
        return self.client.post(self.url, data, follow=True, **extra)

    def test_scoring_by_the_key_with_written_answers(self):
        aziz = self.seat(self.aziz)
        self.post({f"a_{aziz.pk}_1": "a", f"a_{aziz.pk}_2": "B", f"a_{aziz.pk}_3": "5/2", f"s_{aziz.pk}": "pending",
                   f"s_{self.seat(self.malika).pk}": "pending"})
        aziz.refresh_from_db()
        self.assertEqual(aziz.answers, {"1": "A", "2": "B", "3": "5/2"})
        self.assertEqual((aziz.correct, aziz.total, float(aziz.percent)), (2, 4, 50.0))  # q4 skipped = wrong
        self.assertEqual(aziz.sat_score, 500)
        self.assertIsNotNone(aziz.entered_at)
        self.assertIsNone(self.seat(self.malika).entered_at)  # nothing typed: untouched
        self.assertFalse(ExamAnswerChange.objects.exists())  # the first entry is not a correction

    def test_corrections_and_status_changes_go_to_the_journal(self):
        aziz = self.seat(self.aziz)
        self.post({f"a_{aziz.pk}_1": "A", f"s_{aziz.pk}": "pending"})
        self.post({f"a_{aziz.pk}_1": "B", f"s_{aziz.pk}": "checked"})
        changes = {(c.field, c.old_value, c.new_value) for c in ExamAnswerChange.objects.filter(seat=aziz)}
        self.assertEqual(changes, {("1", "A", "B"), ("status", "pending", "checked")})
        aziz.refresh_from_db()
        self.assertEqual((aziz.status, aziz.checked_by), ("checked", self.teacher))

    def test_annulled_needs_a_reason_and_absent_has_no_score(self):
        aziz, malika = self.seat(self.aziz), self.seat(self.malika)
        response = self.post({f"a_{aziz.pk}_1": "A", f"s_{aziz.pk}": "annulled", f"r_{aziz.pk}": "",
                              f"s_{malika.pk}": "absent"})
        self.assertContains(response, "write why the work is annulled")
        aziz.refresh_from_db()
        malika.refresh_from_db()
        self.assertEqual(aziz.status, "pending")
        self.assertEqual((malika.status, malika.percent), ("absent", None))
        self.post({f"a_{aziz.pk}_1": "A", f"s_{aziz.pk}": "annulled", f"r_{aziz.pk}": "Used a phone"})
        aziz.refresh_from_db()
        self.assertEqual((aziz.status, aziz.status_reason, aziz.percent), ("annulled", "Used a phone", None))

    def test_mark_all_entered_as_checked(self):
        aziz = self.seat(self.aziz)
        self.post({f"a_{aziz.pk}_1": "A", f"s_{aziz.pk}": "pending"})
        response = self.post({"action": "check_entered"})
        self.assertContains(response, "1 student marked as checked.")
        self.assertEqual(self.seat(self.aziz).status, "checked")
        self.assertEqual(self.seat(self.malika).status, "pending")

    def test_teacher_sees_only_own_classes_and_cannot_touch_others(self):
        self.client.force_login(self.teacher)
        page = self.client.get(self.url)
        self.assertContains(page, "Aziz")
        self.assertNotContains(page, "Bek")
        bek = self.seat(self.bek)
        self.post({f"a_{bek.pk}_1": "A", f"s_{bek.pk}": "checked"})
        self.assertIsNone(self.seat(self.bek).entered_at)

    def test_room_teacher_sees_everyone_and_outsiders_are_refused(self):
        outsider = User.objects.create_user("v118_outsider", password="x")
        outsider.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        ExamSession.objects.filter(pk=self.session.pk).update(teacher=outsider)
        self.assertContains(self.client.get(self.url), "Bek")
        self.client.force_login(self.aziz)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_no_entry_before_the_start_or_after_publication(self):
        ExamSession.objects.filter(pk=self.session.pk).update(starts_at=timezone.now() + timedelta(hours=1))
        aziz = self.seat(self.aziz)
        self.assertContains(self.post({f"a_{aziz.pk}_1": "A", f"s_{aziz.pk}": "pending"}), "has not started yet")
        ExamSession.objects.filter(pk=self.session.pk).update(starts_at=timezone.now() - timedelta(hours=3),
                                                              published_at=timezone.now())
        self.assertContains(self.post({f"a_{aziz.pk}_1": "A", f"s_{aziz.pk}": "pending"}), "results are published")
        self.assertIsNone(self.seat(self.aziz).entered_at)

    def test_sheet_page_shows_the_key_and_marks(self):
        aziz = self.seat(self.aziz)
        self.post({f"a_{aziz.pk}_1": "A", f"a_{aziz.pk}_2": "B", f"s_{aziz.pk}": "pending"})
        page = self.client.get(self.url)
        self.assertContains(page, "Answer key")
        self.assertContains(page, 'class="sh118-cell ok"')
        self.assertContains(page, 'class="sh118-cell no"')
        self.assertContains(page, 'class="sh118-cell wide')  # written question 3
        self.assertEqual(page.context["summary"]["entered"], 1)
