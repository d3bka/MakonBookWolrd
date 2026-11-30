"""V117.1: Hollihop students must have an active MakonBook account (Django admin → Users → Active).

A student imported from Hollihop is switched off only when Hollihop says they left
(HOLLIHOP_INACTIVE_STUDENT_STATUSES: "Ушел …", "Закончил обучение", "Отложил обучение" …).
This turns back on every Hollihop student account that was switched off for any other
reason. It never touches:
* staff (Teacher, Manager, Admin, Support Teacher, is_staff, is_superuser);
* accounts closed by a duplicate merge (they live on in the kept account).
"""
from django.conf import settings

STAFF_GROUPS = ("Teacher", "Manager", "Admin", "Support Teacher")


def _left(status):
    key = (status or "").strip().casefold()
    return bool(key) and (key in settings.HOLLIHOP_INACTIVE_STUDENT_STATUSES
                          or key.replace("ё", "е") in settings.HOLLIHOP_INACTIVE_STUDENT_STATUSES)


def students_to_reactivate(User, UserProfile, AccountMerge=None):
    """Users to switch back on. Model classes are passed in so a data migration can use them."""
    merged_away = set()
    if AccountMerge is not None:
        merged_away = set(AccountMerge.objects.exclude(removed_user=None).values_list("removed_user_id", flat=True))
    staff = set(User.objects.filter(groups__name__in=STAFF_GROUPS).values_list("pk", flat=True))
    rows = UserProfile.objects.filter(
        hollihop_client_id__isnull=False, user__is_active=False, user__is_staff=False, user__is_superuser=False,
    ).values_list("user_id", "hollihop_status")
    return [user_id for user_id, status in rows
            if user_id not in staff and user_id not in merged_away and not _left(status)]


def reactivate_students(User, UserProfile, AccountMerge=None, *, dry_run=False):
    ids = students_to_reactivate(User, UserProfile, AccountMerge)
    if ids and not dry_run:
        User.objects.filter(pk__in=ids).update(is_active=True)
    return len(ids)
