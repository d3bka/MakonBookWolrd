"""V121: server side of the MakonBook desktop exam app."""
import json
from datetime import timedelta

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.sat import exam_app as app
from apps.sat import term_exams as svc
from apps.sat.exam_models import ExamAppEvent, ExamSeat, ExamSession
from apps.sat.models import Classroom, ClassroomMembership, English_Question, Test

APP = {"HTTP_X_MAKONBOOK_APP": "MakonBookExam/0.1.0 (win32 10.0.22631)"}


class AppBase(TestCase):
    def setUp(self):
        cache.clear()
        self.teacher = User.objects.create_user("v121_teacher", password="x")
        self.teacher.groups.add(Group.objects.get_or_create(name="Teacher")[0])
        self.coordinator = User.objects.create_user("v121_coord", password="x")
        self.coordinator.groups.add(Group.objects.get_or_create(name="Exam Coordinator")[0])
        self.classroom = Classroom.objects.create(teacher=self.teacher, name="SAT A")
        self.kid = User.objects.create_user("v121_kid", password="secret-pass", first_name="Aziz", last_name="K")
        ClassroomMembership.objects.create(classroom=self.classroom, user=self.kid, role="student", status="approved")
        test = Test.objects.create(name="MID-EN", test_type=Test.TYPE_EXAM, is_available=False)
        for n in range(1, 6):
            English_Question.objects.create(test=test, module="module_1", number=n, question=f"<p>Question {n}</p>",
                                            a="x", b="y", c="z", d="w", answer="B", response_type="multiple_choice")
        exam = svc.create_exam(kind="midterm", academic_year="2026/2027", classrooms=[self.classroom])
        self.session = svc.create_session(exam, subject="english", test=test, starts_at=timezone.now() - timedelta(minutes=5),
                                          duration_minutes=60)

    def api(self, name, data=None, *, token=None, session=None, method="post", headers=APP):
        url = reverse(name, args=[session] if session else [])
        extra = dict(headers)
        if token:
            extra["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        if method == "get":
            return self.client.get(url, **extra)
        return self.client.post(url, json.dumps(data or {}), content_type="application/json", **extra)

    def token(self):
        return self.api("exam_app_api_login", {"username": "v121_kid", "password": "secret-pass"}).json()["token"]

    def opened(self):
        return app.open_session(ExamSession.objects.get(pk=self.session.pk))


class ApiTests(AppBase):
    def test_browser_without_the_app_is_refused(self):
        response = self.api("exam_app_api_login", {"username": "v121_kid", "password": "secret-pass"}, headers={})
        self.assertEqual(response.status_code, 403)
        self.assertIn("MakonBook app", response.json()["error"])
        self.assertEqual(self.api("exam_app_api_login", {"username": "v121_kid", "password": "wrong"}).status_code, 401)

    def test_full_exam_in_the_app(self):
        token = self.token()
        self.assertEqual(self.api("exam_app_api_sessions", token=token, method="get").json()["sessions"], [])  # not open yet
        session = self.opened()
        sessions = self.api("exam_app_api_sessions", token=token, method="get").json()["sessions"]
        self.assertEqual([s["title"] for s in sessions], ["Mid-term · Reading and Writing"])
        self.assertEqual(self.api("exam_app_api_join", {"code": "WRONG1"}, token=token, session=session.pk).status_code, 403)
        joined = self.api("exam_app_api_join", {"code": session.room_code.lower()}, token=token, session=session.pk).json()
        self.assertEqual(sorted(q["n"] for q in joined["questions"]), [1, 2, 3, 4, 5])
        self.assertEqual(joined["watermark"], "Aziz K · SAT A")
        self.assertNotIn("answer", json.dumps(joined["questions"]).lower().replace("answers", ""))  # no key sent
        saved = self.api("exam_app_api_answers", {"answers": {"1": "b", "2": "A", "3": "", "99": "C"}}, token=token, session=session.pk)
        self.assertEqual(saved.json()["saved"], 2)
        seat = ExamSeat.objects.get(session=session, student=self.kid)
        self.assertEqual(seat.answers, {"1": "B", "2": "A"})
        self.assertEqual((seat.correct, seat.total), (1, 5))
        self.assertTrue(seat.app_client.startswith("MakonBookExam/0.1.0"))
        self.api("exam_app_api_event", {"kind": "focus_lost", "detail": {"seconds": 4}}, token=token, session=session.pk)
        self.api("exam_app_api_finish", token=token, session=session.pk)
        seat.refresh_from_db()
        self.assertEqual(seat.app_violations, 1)
        self.assertIsNotNone(seat.app_finished_at)
        self.assertEqual(set(ExamAppEvent.objects.values_list("kind", flat=True)), {"joined", "focus_lost", "finished"})
        # Finished: the session is no longer offered and answers are refused
        self.assertEqual(self.api("exam_app_api_sessions", token=token, method="get").json()["sessions"], [])
        self.assertEqual(self.api("exam_app_api_answers", {"answers": {"3": "B"}}, token=token, session=session.pk).status_code, 404)

    def test_time_is_kept_by_the_server(self):
        session = self.opened()
        token = self.token()
        self.api("exam_app_api_join", {"code": session.room_code}, token=token, session=session.pk)
        ExamSession.objects.filter(pk=session.pk).update(starts_at=timezone.now() - timedelta(minutes=61))
        self.assertEqual(self.api("exam_app_api_answers", {"answers": {"1": "B"}}, token=token, session=session.pk).status_code, 200)  # grace
        ExamSession.objects.filter(pk=session.pk).update(starts_at=timezone.now() - timedelta(minutes=63))
        self.assertIn(self.api("exam_app_api_answers", {"answers": {"1": "C"}}, token=token, session=session.pk).status_code, (404, 409))
        self.assertEqual(ExamSeat.objects.get(student=self.kid).answers, {"1": "B"})

    def test_bad_or_old_tokens(self):
        self.assertEqual(self.api("exam_app_api_sessions", token="nonsense", method="get").status_code, 401)
        token = self.token()
        self.kid.set_password("new-password")
        self.kid.save()
        self.assertEqual(self.api("exam_app_api_sessions", token=token, method="get").status_code, 401)

    def test_someone_without_a_seat_cannot_join(self):
        other = User.objects.create_user("v121_other", password="pw-12345")
        session = self.opened()
        token = self.api("exam_app_api_login", {"username": "v121_other", "password": "pw-12345"}).json()["token"]
        self.assertEqual(self.api("exam_app_api_join", {"code": session.room_code}, token=token, session=session.pk).status_code, 404)
        self.assertFalse(ExamSeat.objects.filter(student=other).exists())

    def test_login_attempts_are_limited(self):
        for _ in range(app.LOGIN_ATTEMPTS):
            self.api("exam_app_api_login", {"username": "v121_kid", "password": "wrong"})
        self.assertEqual(self.api("exam_app_api_login", {"username": "v121_kid", "password": "secret-pass"}).status_code, 429)


class CoordinatorTests(AppBase):
    def test_open_live_and_close(self):
        self.client.force_login(self.coordinator)
        sheet = reverse("teacher_exam_sheet_root", args=[self.session.pk])
        self.assertContains(self.client.get(sheet), "Open the session")
        self.client.post(reverse("teacher_exam_app_control_root", args=[self.session.pk]), {"action": "open"})
        session = ExamSession.objects.get(pk=self.session.pk)
        self.assertEqual(len(session.room_code), 6)
        self.assertContains(self.client.get(sheet), session.room_code)
        live = self.client.get(reverse("teacher_exam_app_live_root", args=[session.pk])).json()
        self.assertEqual((live["counts"], live["open"]), ({"not_joined": 1}, True))

        token = self.token()
        self.client.logout()
        self.api("exam_app_api_join", {"code": session.room_code}, token=token, session=session.pk)
        self.client.force_login(self.coordinator)
        self.assertEqual(self.client.get(reverse("teacher_exam_app_live_root", args=[session.pk])).json()["counts"], {"writing": 1})

        self.client.post(reverse("teacher_exam_app_control_root", args=[session.pk]), {"action": "close"})
        self.assertIsNotNone(ExamSeat.objects.get(student=self.kid).app_finished_at)
        self.assertEqual(self.client.get(reverse("teacher_exam_app_live_root", args=[session.pk])).json()["counts"], {"finished": 1})
        self.assertEqual(ExamSeat.objects.get(student=self.kid).status, "checked")  # V133: closing finalizes the seats

    def test_closed_sessions_stay_closed_and_others_are_refused(self):
        app.close_session(ExamSession.objects.get(pk=self.session.pk))
        with self.assertRaises(svc.ExamError):
            app.open_session(ExamSession.objects.get(pk=self.session.pk))
        for other in (self.kid, self.teacher):  # V133: the class teacher no longer runs the room
            self.client.force_login(other)
            self.assertEqual(self.client.get(reverse("teacher_exam_app_live_root", args=[self.session.pk])).status_code, 403)

    def test_students_see_the_download_link_for_app_exams(self):
        ExamSession.objects.filter(pk=self.session.pk).update(starts_at=timezone.now() + timedelta(days=1))
        self.client.force_login(self.kid)
        page = self.client.get(reverse("student_exams_root"))
        self.assertContains(page, "Install the MakonBook Exam app")
        self.assertContains(page, "releases/latest")
