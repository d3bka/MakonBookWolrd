"""V133: the Exam Coordinator role — Mid/Final belong to them; exam variants stay private."""
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from apps.sat.models import English_Question, Test, TestImportJob, TestImportReview
from apps.sat.roles import can_run_exams, is_exam_coordinator
from apps.sat.test_import_service import assign_reviewers


def user(username, *groups, **extra):
    account = User.objects.create_user(username, password="x", **extra)
    for name in groups:
        account.groups.add(Group.objects.get_or_create(name=name)[0])
    return account


class CoordinatorRoleTests(TestCase):
    def setUp(self):
        self.coordinator = user("v133_coord", "Exam Coordinator", first_name="Nodira")
        self.teacher = user("v133_teacher", "Teacher")
        self.manager = user("v133_manager", "Manager")
        self.support = user("v133_support", "Support Teacher")
        self.owner = user("v133_owner", is_superuser=True, is_staff=True)
        self.variant = Test.objects.create(name="FINAL-A", test_type=Test.TYPE_EXAM, is_available=False)
        English_Question.objects.create(test=self.variant, module="module_1", number=1, question="SECRET-Q", answer="A")
        self.practice = Test.objects.create(name="DAY 7", is_available=False)

    def test_the_group_exists_and_grants_the_role(self):
        self.assertTrue(Group.objects.filter(name="Exam Coordinator").exists())  # created by a migration
        self.assertTrue(is_exam_coordinator(self.coordinator))
        self.assertTrue(can_run_exams(self.owner))
        for other in (self.teacher, self.manager, self.support):
            self.assertFalse(can_run_exams(other))

    def test_the_coordinator_lands_in_the_exam_office_with_its_own_menu(self):
        self.client.force_login(self.coordinator)
        self.assertRedirects(self.client.get(reverse("student_dashboard_root")), reverse("manager_exams_root"))
        page = self.client.get(reverse("manager_exams_root"))
        self.assertEqual(page.context["staff_workspace_mode"], "exams")
        self.assertContains(page, "Exam office")
        self.assertContains(page, "Re-check requests")
        self.assertContains(page, "Exam variants (import)")
        self.assertNotContains(page, "Attendance insights")  # no manager or teacher menu

    def test_teachers_and_managers_get_results_not_the_exam_office(self):
        for account in (self.teacher, self.manager):
            self.client.force_login(account)
            page = self.client.get(reverse("teacher_exams_root"))
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, "Exam results")
            self.assertContains(page, 'data-nav-key="exam-results"')
            self.assertNotContains(page, 'href="/exams/"')  # no link to the exam office
            self.assertEqual(self.client.get(reverse("manager_exams_root")).status_code, 403)

    def test_nobody_else_opens_an_exam_variant(self):
        url = reverse("practice_test_start_root", args=[self.variant.pk])
        for account in (self.teacher, self.manager, self.support):
            self.client.force_login(account)
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_the_managers_test_library_hides_exam_variants(self):
        self.client.force_login(self.manager)
        page = self.client.get(reverse("manager_managed_test_list_root"))
        self.assertContains(page, "DAY 7")
        self.assertNotContains(page, "FINAL-A")
        edit = reverse("manager_managed_test_edit_root", args=[self.variant.pk])
        self.assertEqual(self.client.get(edit).status_code, 403)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("manager_managed_test_list_root")), "FINAL-A")


class ExamImportTests(TestCase):
    def setUp(self):
        self.coordinator = user("v133i_coord", "Exam Coordinator")
        self.manager = user("v133i_manager", "Manager")
        self.support = user("v133i_support", "Support Teacher")
        from apps.sat.models import SupportTeacherProfile

        SupportTeacherProfile.objects.get_or_create(user=self.support, defaults={"is_active": True})
        self.exam_job = TestImportJob.objects.create(name="FINAL-B", target_test_type=Test.TYPE_EXAM,
                                                     status=TestImportJob.STATUS_REVIEW_REQUIRED, created_by=self.coordinator)
        self.regular_job = TestImportJob.objects.create(name="DAY 61", status=TestImportJob.STATUS_REVIEW_REQUIRED,
                                                        created_by=self.manager)

    def test_lists_are_split(self):
        self.client.force_login(self.manager)
        page = self.client.get(reverse("manager_test_import_list_root"))
        self.assertContains(page, "DAY 61")
        self.assertNotContains(page, "FINAL-B")
        self.client.force_login(self.coordinator)
        page = self.client.get(reverse("manager_test_import_list_root"))
        self.assertContains(page, "FINAL-B")
        self.assertNotContains(page, "DAY 61")

    def test_only_the_coordinator_opens_an_exam_import(self):
        detail = reverse("manager_test_import_detail_root", args=[self.exam_job.pk])
        for other in (self.manager, self.support):
            self.client.force_login(other)
            self.assertEqual(self.client.get(detail).status_code, 403)
        self.client.force_login(self.coordinator)
        self.assertEqual(self.client.get(detail).status_code, 200)
        self.assertEqual(self.client.get(reverse("manager_test_import_detail_root", args=[self.regular_job.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("manager_test_import_publish_root", args=[self.regular_job.pk])).status_code, 403)

    def test_exam_imports_are_reviewed_by_the_coordinator_not_support_teachers(self):
        assign_reviewers(self.exam_job)
        self.assertEqual(list(TestImportReview.objects.filter(job=self.exam_job).values_list("reviewer", flat=True)),
                         [self.coordinator.pk])
        assign_reviewers(self.regular_job)
        self.assertIn(self.support.pk, TestImportReview.objects.filter(job=self.regular_job).values_list("reviewer", flat=True))
