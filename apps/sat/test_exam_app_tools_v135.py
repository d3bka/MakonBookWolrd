"""V135: the Desmos calculator and the reference sheet of an exam variant in the MakonBook Exam app."""
import json
from datetime import timedelta

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.sat import exam_app as app
from apps.sat import term_exams as svc
from apps.sat.exam_models import ExamSession
from apps.sat.models import (Classroom, ClassroomMembership, English_Question, Math_Question, Test, TestImportJob,
                             TestImportQuestion, TestImportReview)

APP = {"HTTP_X_MAKONBOOK_APP": "MakonBookExam/0.2.0 (win32 10.0.22631)"}


def user(username, *groups, **extra):
    account = User.objects.create_user(username, password="x", **extra)
    for name in groups:
        account.groups.add(Group.objects.get_or_create(name=name)[0])
    return account


class PublishAsksAboutToolsTests(TestCase):
    def setUp(self):
        self.coordinator = user("v135_coord", "Exam Coordinator")
        self.client.force_login(self.coordinator)

    def job(self, name, section="math"):
        job = TestImportJob.objects.create(name=name, target_test_type=Test.TYPE_EXAM,
                                           status=TestImportJob.STATUS_READY_TO_PUBLISH, created_by=self.coordinator)
        TestImportQuestion.objects.create(job=job, section=section, module="module_1", number=1,
                                          question="2 + 2 = ?", a="3", b="4", c="5", d="6", answer="B", audit_verdict="ok")
        TestImportReview.objects.create(job=job, reviewer=self.coordinator, verdict=TestImportReview.VERDICT_APPROVED)
        job.refresh_review_status()
        self.assertEqual(job.status, TestImportJob.STATUS_READY_TO_PUBLISH)
        return job

    def test_the_import_page_asks_both_questions_before_publishing(self):
        job = self.job("FINAL-T1")
        page = self.client.get(reverse("manager_test_import_detail_root", args=[job.pk]))
        self.assertContains(page, "Tools in the MakonBook Exam app")
        self.assertContains(page, 'name="exam_calculator"')
        self.assertContains(page, 'name="exam_reference_sheet"')

    def test_publishing_without_answers_is_refused(self):
        job = self.job("FINAL-T2")
        response = self.client.post(reverse("manager_test_import_publish_root", args=[job.pk]), {"exam_calculator": "yes"})
        self.assertRedirects(response, reverse("manager_test_import_detail_root", args=[job.pk]) + "#exam-tools",
                             fetch_redirect_response=False)
        self.assertFalse(Test.objects.filter(name="FINAL-T2").exists())

    def test_the_answers_are_stored_on_the_variant(self):
        job = self.job("FINAL-T3")
        self.client.post(reverse("manager_test_import_publish_root", args=[job.pk]),
                         {"exam_calculator": "no", "exam_reference_sheet": "yes"})
        test = Test.objects.get(name="FINAL-T3")
        self.assertEqual(test.test_type, Test.TYPE_EXAM)
        self.assertEqual((test.exam_calculator, test.exam_reference_sheet), (False, True))
        # the import page now shows the variant's tools, and the coordinator can change them there
        page = self.client.get(reverse("manager_test_import_detail_root", args=[job.pk]))
        self.assertContains(page, "Published exam variant")
        back = reverse("manager_test_import_detail_root", args=[job.pk])
        response = self.client.post(reverse("manager_managed_test_exam_tools_root", args=[test.pk]),
                                    {"exam_calculator": "yes", "exam_reference_sheet": "yes", "next": back})
        self.assertRedirects(response, back, fetch_redirect_response=False)
        test.refresh_from_db()
        self.assertEqual((test.exam_calculator, test.exam_reference_sheet), (True, True))

    def test_a_reading_only_variant_is_not_asked(self):
        job = self.job("FINAL-T4", section="english")
        page = self.client.get(reverse("manager_test_import_detail_root", args=[job.pk]))
        self.assertNotContains(page, "Tools in the MakonBook Exam app")
        self.client.post(reverse("manager_test_import_publish_root", args=[job.pk]))
        self.assertTrue(Test.objects.filter(name="FINAL-T4").exists())


class VariantPageToolsTests(TestCase):
    def setUp(self):
        self.coordinator = user("v135v_coord", "Exam Coordinator")
        self.manager = user("v135v_manager", "Manager")
        self.variant = Test.objects.create(name="MID-TOOLS", test_type=Test.TYPE_EXAM, is_available=False)
        Math_Question.objects.create(test=self.variant, module="module_1", number=1, question="1 + 1", a="1", b="2",
                                     answer="B")
        self.url = reverse("manager_managed_test_exam_tools_root", args=[self.variant.pk])

    def test_the_owner_sees_them_on_the_variant_page(self):
        self.client.force_login(user("v135v_owner", is_superuser=True, is_staff=True))
        page = self.client.get(reverse("manager_managed_test_edit_root", args=[self.variant.pk]))
        self.assertContains(page, "Tools in the Math part")

    def test_the_coordinator_changes_the_tools(self):
        self.client.force_login(self.coordinator)
        response = self.client.post(self.url, {"exam_calculator": "no", "exam_reference_sheet": "no", "next": "https://evil.example/"})
        self.assertRedirects(response, reverse("manager_exams_root"), fetch_redirect_response=False)  # no open redirect
        self.variant.refresh_from_db()
        self.assertEqual((self.variant.exam_calculator, self.variant.exam_reference_sheet), (False, False))
        self.client.post(self.url, {"exam_calculator": "yes"})  # one unanswered: nothing changes
        self.variant.refresh_from_db()
        self.assertFalse(self.variant.exam_calculator)

    def test_nobody_else_changes_them(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.post(self.url, {"exam_calculator": "no", "exam_reference_sheet": "no"}).status_code, 403)
        self.variant.refresh_from_db()
        self.assertTrue(self.variant.exam_calculator)


@override_settings(DESMOS_API_KEY="test-key-135")
class AppPayloadTests(TestCase):
    def setUp(self):
        cache.clear()
        teacher = user("v135p_teacher", "Teacher")
        self.classroom = Classroom.objects.create(teacher=teacher, name="SAT B")
        self.kid = User.objects.create_user("v135p_kid", password="secret-pass", first_name="Aziz", last_name="K")
        ClassroomMembership.objects.create(classroom=self.classroom, user=self.kid, role="student", status="approved")
        self.variant = Test.objects.create(name="MID-APP", test_type=Test.TYPE_EXAM, is_available=False,
                                           exam_calculator=True, exam_reference_sheet=False)
        Math_Question.objects.create(test=self.variant, module="module_1", number=1, question="1 + 1", a="1", b="2",
                                     answer="B")
        English_Question.objects.create(test=self.variant, module="module_1", number=1, question="Pick B", a="x", b="y",
                                        answer="B", response_type="multiple_choice")
        self.exam = svc.create_exam(kind="final", academic_year="2026/2027", classrooms=[self.classroom])

    def joined(self, subject):
        session = svc.create_session(self.exam, subject=subject, test=self.variant,
                                     starts_at=timezone.now() - timedelta(minutes=5), duration_minutes=60)
        session = app.open_session(ExamSession.objects.get(pk=session.pk))
        token = self.client.post(reverse("exam_app_api_login"), json.dumps({"username": "v135p_kid", "password": "secret-pass"}),
                                 content_type="application/json", **APP).json()["token"]
        return self.client.post(reverse("exam_app_api_join", args=[session.pk]), json.dumps({"code": session.room_code}),
                                content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}", **APP).json()

    def test_the_session_room_shows_and_changes_the_tools(self):
        coordinator = user("v135p_coord", "Exam Coordinator")
        session = svc.create_session(self.exam, subject="math", test=self.variant,
                                     starts_at=timezone.now() + timedelta(days=1), duration_minutes=60)
        self.client.force_login(coordinator)
        page = self.client.get(reverse("teacher_exam_sheet_root", args=[session.pk]))
        self.assertContains(page, "Desmos calculator <strong>on</strong>, reference sheet <strong>off</strong>")
        self.assertContains(page, "Change the tools of variant MID-APP")

    def test_math_gets_the_variants_tools(self):
        data = self.joined("math")
        self.assertEqual(data["subject"], "math")
        self.assertEqual(data["student"], "Aziz K")
        self.assertEqual(data["tools"], {"calculator": True, "reference": False})
        self.assertEqual(data["desmos_src"], "https://www.desmos.com/api/v1.10/calculator.js?apiKey=test-key-135")

    def test_reading_and_writing_gets_no_math_tools(self):
        data = self.joined("english")
        self.assertEqual(data["tools"], {"calculator": False, "reference": False})
        self.assertEqual(data["desmos_src"], "")
