"""V117.1: Hollihop students are switched back on unless Hollihop says they left."""
from io import StringIO

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.base.models import AccountMerge, UserProfile
from apps.integrations.hollihop.student_activation import reactivate_students


def hollihop_student(username, status, client_id, *, active=False):
    user = User.objects.create_user(username, password="x", is_active=active)
    UserProfile.objects.filter(user=user).update(hollihop_client_id=client_id, hollihop_status=status, hollihop_created=True)
    return user


LEFT = {"ушел (старый ученик)", "ушел (после пробного урока)", "закончил обучение", "отложил обучение", "не занимается"}


@override_settings(HOLLIHOP_INACTIVE_STUDENT_STATUSES=LEFT)
class ReactivateTests(TestCase):
    def test_only_students_who_did_not_leave_are_switched_on(self):
        studying = hollihop_student("hstu_1", "Занимается", 1)
        blank = hollihop_student("hstu_2", "", 2)
        trial = hollihop_student("hstu_3", "[Нет]", 3)
        left = hollihop_student("hstu_4", "Ушел (старый ученик)", 4)
        finished = hollihop_student("hstu_5", "Закончил обучение", 5)
        paused = hollihop_student("hstu_6", "Отложил обучение", 6)
        teacher = hollihop_student("hstu_7", "Занимается", 7)
        teacher.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        merged = hollihop_student("hstu_8", "Занимается", 8)
        AccountMerge.objects.create(kept_user=studying, removed_user=merged, removed_username="hstu_8")
        manual = User.objects.create_user("not_hollihop", password="x", is_active=False)

        self.assertEqual(reactivate_students(User, UserProfile, AccountMerge, dry_run=True), 3)
        self.assertFalse(User.objects.get(pk=studying.pk).is_active)  # dry run changes nothing
        self.assertEqual(reactivate_students(User, UserProfile, AccountMerge), 3)
        active = set(User.objects.filter(is_active=True, username__startswith="hstu_").values_list("username", flat=True))
        self.assertEqual(active, {studying.username, blank.username, trial.username})
        for user in (left, finished, paused, teacher, merged, manual):
            self.assertFalse(User.objects.get(pk=user.pk).is_active, user.username)

    def test_command(self):
        hollihop_student("hstu_9", "Занимается", 9)
        call_command("reactivate_hollihop_students", stdout=StringIO())
        self.assertTrue(User.objects.get(username="hstu_9").is_active)

    def test_admin_shows_active_and_can_activate(self):
        admin = User.objects.create_superuser("v1171_admin", "a@example.com", "x")
        kid = hollihop_student("hstu_10", "Занимается", 10)
        self.client.force_login(admin)
        changelist = reverse("admin:base_userprofile_changelist")
        page = self.client.get(changelist, {"user__is_active__exact": "0"})
        self.assertContains(page, "hstu_10")
        profile = UserProfile.objects.get(user=kid)
        self.client.post(changelist, {"action": "activate_users", "_selected_action": [profile.pk]})
        self.assertTrue(User.objects.get(pk=kid.pk).is_active)
