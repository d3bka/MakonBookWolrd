"""V128: Hollihop history — groups with their subject, teachers by period, students with dates."""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from apps.base.models import UserProfile
from apps.integrations.hollihop.history import last_report, subject_for, sync_history, teachers_on
from apps.integrations.hollihop.tasks import sync_hollihop_history
from apps.integrations.models import HollihopGroupHistory, HollihopStudyPeriod, HollihopTeacherPeriod
from apps.integrations.tests import FakeHollihopClient

SETTINGS = dict(HOLLIHOP_MODE="users", HOLLIHOP_ALLOWED_LEARNING_TYPES=("GROUP",))


def group(eid, name, discipline, schedule, *, status="Working", learning="GROUP"):
    return {"Id": eid, "Name": name, "Discipline": discipline, "LearningType": learning, "Corporative": False,
            "_status": status, "Status": status,
            "ScheduleItems": [{"BeginDate": b, "EndDate": e, "TeacherIds": ids} for b, e, ids in schedule]}


def relation(eid, cid, name, begin="", end="", status="Normal", **extra):
    return {"EdUnitId": eid, "StudentClientId": cid, "StudentName": name, "Status": status,
            "BeginDate": begin, "EndDate": end, "EdUnitCorporative": False, **extra}


@override_settings(**SETTINGS)
class HollihopHistoryTests(TestCase):
    def setUp(self):
        self.api = FakeHollihopClient()
        self.api.teachers = [
            {"Id": 11, "FirstName": "Aziz", "LastName": "Karimov"},
            {"Id": 12, "FirstName": "Bekzod", "LastName": "Olimov"},
            {"Id": 21, "FirstName": "Dilnoza", "LastName": "Yusupova"},
        ]
        self.api.edunits = [
            # Math: Aziz until the end of January, then Bekzod.
            group(100, "SAT Math 5", "SAT Math", [("2025-09-01", "2026-01-31", [11]), ("2026-02-01", "", [12])]),
            # English, finished in March: still in the archive.
            group(200, "SAT English 3", "SAT English", [("2025-09-01", "2026-03-15", [21])], status="Finished"),
            group(300, "IELTS evening", "IELTS", [("2025-09-01", "", [21])]),
            group(400, "Individual", "SAT Math", [("2025-09-01", "", [11])], learning="IV ONLINE"),
        ]
        self.api.relations = [
            relation(100, 5001, "Karimova Aziza", "2025-09-10", ""),
            relation(200, 5001, "Karimova Aziza", "2025-09-10", "2026-03-15", status="Stopped"),
            relation(300, 5001, "Karimova Aziza", "2025-09-10", ""),
            relation(400, 5001, "Karimova Aziza", "2025-09-10", ""),
            # A former student without a MakonBook account, dates only inside StudyUnits.
            relation(100, 5002, "Rustamov Jasur", StudyUnits=[{"BeginDate": "2025-01-10", "EndDate": "2025-05-20"}]),
        ]
        self.teacher_bek = User.objects.create_user("bek")
        UserProfile.objects.filter(user=self.teacher_bek).update(hollihop_teacher_id=12)
        self.student = User.objects.create_user("aziza")
        UserProfile.objects.filter(user=self.student).update(hollihop_client_id=5001)

    def test_subject_from_discipline_or_name(self):
        self.assertEqual(subject_for("SAT Math"), "math")
        self.assertEqual(subject_for("SAT English"), "english")
        self.assertEqual(subject_for("Математика"), "math")
        self.assertEqual(subject_for("Ingliz tili (SAT)"), "english")
        self.assertEqual(subject_for("SAT R&W"), "english")
        self.assertEqual(subject_for("Math + English"), "both")
        self.assertEqual(subject_for("IELTS"), "")
        self.assertEqual(subject_for("", "PRE SAT MATH"), "math")

    def test_archive_keeps_past_groups_teachers_and_dates(self):
        report = sync_history(client=self.api)
        self.assertEqual(set(HollihopGroupHistory.objects.values_list("edunit_id", flat=True)), {100, 200, 300})
        english = HollihopGroupHistory.objects.get(edunit_id=200)
        self.assertEqual((english.subject, english.status, english.is_sat), ("english", "Finished", True))
        self.assertEqual(HollihopGroupHistory.objects.get(edunit_id=300).subject, "")
        self.assertEqual(
            list(HollihopTeacherPeriod.objects.filter(group__edunit_id=100).values_list("teacher_name", "begin", "end")),
            [("Karimov Aziz", date(2025, 9, 1), date(2026, 1, 31)), ("Olimov Bekzod", date(2026, 2, 1), None)],
        )
        jasur = HollihopStudyPeriod.objects.get(student_client_id=5002)
        self.assertEqual((jasur.begin, jasur.end, jasur.user), (date(2025, 1, 10), date(2025, 5, 20), None))
        self.assertEqual(HollihopStudyPeriod.objects.get(student_client_id=5001, group__edunit_id=100).user, self.student)
        self.assertEqual(report["groups"], 3)
        self.assertEqual(report["groups_with_discipline"], 3)
        self.assertEqual(report["relations"], 4)  # the IV ONLINE group is not SAT group work
        self.assertEqual(report["relations_with_dates"], 4)
        self.assertEqual(report["disciplines"]["SAT Math"], 1)
        self.assertEqual(last_report()["groups"], 3)
        # A second run changes nothing and duplicates nothing.
        sync_history(client=self.api)
        self.assertEqual(HollihopStudyPeriod.objects.count(), 4)
        self.assertEqual(HollihopTeacherPeriod.objects.count(), 4)

    def test_teachers_on_the_exam_date(self):
        sync_history(client=self.api)
        # March 7: Bekzod teaches Math; English group still running with Dilnoza.
        found = teachers_on(on_date=date(2026, 3, 7), user=self.student)
        self.assertEqual(found["math"].teacher, self.teacher_bek)
        self.assertTrue(found["math"].exact)
        self.assertEqual(found["english"].teacher_name, "Yusupova Dilnoza")
        self.assertIsNone(found["english"].teacher)  # no MakonBook account: the Hollihop name is kept
        # December: Aziz taught Math then.
        self.assertEqual(teachers_on(on_date=date(2025, 12, 6), user=self.student)["math"].teacher_name, "Karimov Aziz")
        # May 2 (SAT after the English course ended in March): the last English teacher still counts.
        may = teachers_on(on_date=date(2026, 5, 2), user=self.student)["english"]
        self.assertEqual(may.teacher_name, "Yusupova Dilnoza")
        self.assertFalse(may.exact)
        # Far later than the look-back window: no English teacher.
        self.assertIsNone(teachers_on(on_date=date(2027, 3, 6), user=self.student)["english"])

    def test_former_student_without_account_and_manager_correction(self):
        sync_history(client=self.api)
        found = teachers_on(on_date=date(2025, 6, 7), client_id=5002)  # SAT two weeks after the course
        self.assertEqual(found["math"].teacher_name, "Karimov Aziz")
        self.assertIsNone(found["english"])
        # The manager marks the Math group as "not SAT": it no longer counts.
        HollihopGroupHistory.objects.filter(edunit_id=100).update(subject_override="none")
        self.assertIsNone(teachers_on(on_date=date(2025, 6, 7), client_id=5002)["math"])
        # ...and a fresh sync keeps the correction.
        sync_history(client=self.api)
        self.assertEqual(HollihopGroupHistory.objects.get(edunit_id=100).subject_override, "none")

    def test_task_does_nothing_while_hollihop_is_off(self):
        with override_settings(HOLLIHOP_ENABLED=False):
            self.assertEqual(sync_hollihop_history(), {"status": "disabled"})
