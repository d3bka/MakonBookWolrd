"""V129: SAT results from the Telegram results chat."""
import json
from datetime import date
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings

from apps.base.models import UserProfile
from apps.integrations.models import HollihopGroupHistory, HollihopStudyPeriod, HollihopTeacherPeriod
from apps.sat.models import OfficialSatDate

from . import extraction
from .extraction import ExtractorUnavailable
from .models import SatResult, SatResultPost
from .names import best_match, similarity, split_caption_names, tokens
from .pipeline import check_scores, confirm_official_date, process_post, receive_post, refresh_incomplete
from .tasks import process_sat_result_post

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def reading(name="Aziza Karimova", day="2026-03-14", rw=650, math=700, total=1350, test="SAT"):
    return {"is_score_report": True, "test": test, "student_name": name, "test_date": day,
            "reading_writing": rw, "math": math, "total": total}


class NameTests(TestCase):
    def test_names_match_across_scripts_order_and_spelling(self):
        self.assertEqual(tokens("Каримова Азиза"), {"karimova", "aziza"})
        self.assertGreaterEqual(similarity("Aziza Karimova", "Каримова Азиза"), 0.99)
        self.assertGreaterEqual(similarity("Jasur Rustamov", "Rustamov Jasur Ulug'bek o'g'li"), 0.99)
        self.assertGreaterEqual(similarity("Azizakhon Karimova", "Karimova Aziza"), 0.9)
        self.assertGreaterEqual(similarity("Khurshid Tursunov", "Xurshid Tursunov"), 0.99)

    def test_brother_and_sister_are_different_people(self):
        self.assertLess(similarity("Aziz Karimov", "Aziza Karimova"), 0.86)

    def test_one_matching_word_is_not_enough_and_ties_are_ambiguous(self):
        self.assertLess(similarity("Aziza Karimova", "Aziza Yusupova"), 0.6)
        key, _score, ambiguous = best_match("Aziza Karimova", [(1, "Karimova Aziza"), (2, "Aziza Karimova")])
        self.assertTrue(ambiguous)
        self.assertIsNone(key)

    def test_caption_names(self):
        self.assertEqual(split_caption_names("Aziz Karimov, Dilnoza Yusupova #1400"), ["Aziz Karimov", "Dilnoza Yusupova"])
        self.assertEqual(split_caption_names("Aziz Karimov va Dilnoza Yusupova"), ["Aziz Karimov", "Dilnoza Yusupova"])
        self.assertEqual(split_caption_names("Congrats!"), [])


class ScoreCheckTests(TestCase):
    def test_scores(self):
        self.assertEqual(check_scores(reading()), (650, 700, 1350, True))
        self.assertEqual(check_scores(reading(total=None))[2:], (1350, True))
        self.assertFalse(check_scores(reading(total=1340))[3])   # does not add up
        self.assertFalse(check_scores(reading(math=705))[3])     # not a step of 10
        self.assertFalse(check_scores(reading(rw=180))[3])       # below 200
        self.assertFalse(check_scores(reading(math=None))[3])


class Fixtures:
    """A student in a Hollihop Math group (teacher Bekzod), an English teacher without a group."""

    def setUp(self):
        OfficialSatDate.objects.get_or_create(date=date(2026, 3, 14))
        teacher_group, _ = Group.objects.get_or_create(name="Teacher")
        self.math_teacher = User.objects.create_user("bek", first_name="Bekzod", last_name="Olimov")
        self.math_teacher.groups.add(teacher_group)
        UserProfile.objects.filter(user=self.math_teacher).update(hollihop_teacher_id=12)
        self.english_teacher = User.objects.create_user("dil", first_name="Dilnoza", last_name="Yusupova")
        self.english_teacher.groups.add(teacher_group)
        self.student = User.objects.create_user("aziza", first_name="Азиза", last_name="Каримова")
        UserProfile.objects.filter(user=self.student).update(hollihop_client_id=5001)
        math = HollihopGroupHistory.objects.create(edunit_id=100, name="SAT Math 5", discipline="SAT Math", subject="math", is_sat=True)
        HollihopTeacherPeriod.objects.create(group=math, hollihop_teacher_id=12, teacher=self.math_teacher,
                                             teacher_name="Olimov Bekzod", begin=date(2025, 9, 1))
        HollihopStudyPeriod.objects.create(group=math, student_client_id=5001, student_name="Каримова Азиза",
                                           user=self.student, begin=date(2025, 9, 10))

    def post(self, message_id=1, caption=""):
        # Every photo has its own bytes (V138 reads the same picture only once).
        image = PNG + str(message_id).encode()
        post, needs = receive_post(chat_id=-100, message_id=message_id, image_bytes=image, filename="r.png", caption=caption)
        self.assertTrue(needs)
        return post

    def run_post(self, post, data):
        with mock.patch("apps.sat_results.pipeline.read_score_report", return_value=data):
            return process_post(post)


@override_settings(DEEPSEEK_API_KEY="test-key")
class PipelineTests(Fixtures, TestCase):

    def test_complete_result_with_teachers_from_hollihop_and_caption(self):
        post = self.run_post(self.post(caption="Dilnoza Yusupova"), reading())
        result = post.result
        self.assertEqual(post.status, "done")
        self.assertEqual((result.reading_writing, result.math, result.total), (650, 700, 1350))
        self.assertEqual(result.student, self.student)
        self.assertEqual(result.hollihop_client_id, 5001)
        self.assertEqual(result.math_teacher, self.math_teacher)        # Hollihop, on that date
        self.assertEqual(result.english_teacher, self.english_teacher)  # from the caption: no English group
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.issues, [])

    def test_same_message_twice_and_a_second_photo_of_the_same_sitting(self):
        self.run_post(self.post(1), reading())
        again, needs = receive_post(chat_id=-100, message_id=1, image_bytes=PNG, filename="r.png")
        self.assertFalse(needs)  # the same message: nothing new to read
        self.run_post(self.post(2), reading(rw=660, math=700, total=1360))
        self.assertEqual(SatResult.objects.count(), 1)
        self.assertEqual(SatResult.objects.get().total, 1360)
        self.assertEqual(SatResultPost.objects.count(), 2)
        # A second sitting is a separate row.
        OfficialSatDate.objects.get_or_create(date=date(2026, 5, 2))
        self.run_post(self.post(3), reading(day="2026-05-02", rw=700, math=740, total=1440))
        self.assertEqual(SatResult.objects.filter(student=self.student).count(), 2)

    def test_unknown_date_waits_for_one_manager_confirmation(self):
        self.run_post(self.post(1), reading(day="2025-11-08"))
        result = SatResult.objects.get()
        self.assertEqual((result.status, result.issues), ("incomplete", ["date_unverified"]))
        self.assertEqual(confirm_official_date(date(2025, 11, 8)), 1)
        result.refresh_from_db()
        self.assertEqual(result.status, "complete")

    def test_student_found_later_moves_the_result_without_a_duplicate(self):
        self.run_post(self.post(1), reading(name="Jasur Rustamov"))
        result = SatResult.objects.get()
        self.assertEqual(result.issues, ["student_not_found"])
        self.assertTrue(result.identity_key.startswith("n:"))
        # The nightly Hollihop history brings him in: the stored reading is checked again, no DeepSeek call.
        group = HollihopGroupHistory.objects.get(edunit_id=100)
        HollihopStudyPeriod.objects.create(group=group, student_client_id=5002, student_name="Rustamov Jasur",
                                           begin=date(2025, 9, 1), end=date(2026, 2, 28))
        with mock.patch("apps.sat_results.pipeline.read_score_report") as reader:
            self.assertEqual(refresh_incomplete(), 1)
            reader.assert_not_called()
        result = SatResult.objects.get()
        self.assertEqual((result.identity_key, result.status), ("c:5002", "complete"))
        self.assertEqual(result.math_teacher, self.math_teacher)  # course ended two weeks before the SAT

    def test_wrong_numbers_psat_and_other_pictures(self):
        self.run_post(self.post(1), reading(total=1340))
        self.assertEqual(SatResult.objects.get().issues, ["scores_invalid"])
        psat = self.run_post(self.post(2), reading(test="PSAT 10"))
        self.assertEqual((psat.status, psat.result), ("not_report", None))  # V138: set aside quietly
        photo = self.run_post(self.post(3), {"is_score_report": False})
        self.assertEqual(photo.status, "not_report")
        self.assertEqual(SatResult.objects.count(), 1)

    def test_manager_corrections_are_kept(self):
        self.run_post(self.post(1), reading())
        SatResult.objects.update(manually_edited=True, math=710, total=1360)
        self.run_post(self.post(2), reading())
        self.assertEqual(SatResult.objects.get().math, 710)

    def test_reader_outage_is_retried_later(self):
        post = self.post(1)
        with mock.patch("apps.sat_results.pipeline.read_score_report", side_effect=ExtractorUnavailable("down")), \
                mock.patch.object(process_sat_result_post, "apply_async") as again:
            self.assertEqual(process_sat_result_post(post.pk)["status"], "retry")
        post.refresh_from_db()
        self.assertEqual((post.status, post.attempts), ("retry", 1))
        again.assert_called_once()

    def test_unknown_caption_teacher_is_flagged(self):
        self.run_post(self.post(1, caption="Nodira Saidova"), reading())
        self.assertEqual(SatResult.objects.get().issues, ["caption_teacher_unknown"])


@override_settings(DEEPSEEK_API_KEY="test-key")
class ExtractionTests(TestCase):
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return json.dumps(self.payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def test_only_the_image_goes_out_and_json_comes_back(self):
        answer = {"choices": [{"message": {"content": "```json\n" + json.dumps(reading()) + "\n```"}}]}
        with mock.patch("urllib.request.urlopen", return_value=self.Response(answer)) as urlopen:
            data = extraction.read_score_report(PNG)
        self.assertEqual(data["total"], 1350)
        body = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(body["model"], "deepseek-flash")
        image = body["messages"][0]["content"][0]["image_url"]["url"]
        self.assertTrue(image.startswith("data:image/png;base64,"))

    @override_settings(DEEPSEEK_API_KEY="")
    def test_no_key_means_try_later(self):
        with mock.patch("urllib.request.urlopen") as urlopen, self.assertRaises(ExtractorUnavailable):
            extraction.read_score_report(PNG)
        urlopen.assert_not_called()

    def test_a_rejected_request_is_asked_again_plainly_once(self):
        def fake(request, timeout):
            raise extraction.urllib.error.HTTPError(request.full_url, 400, "bad", {}, __import__("io").BytesIO(b"no"))
        with mock.patch("urllib.request.urlopen", side_effect=fake) as urlopen, self.assertRaises(extraction.ExtractorBadAnswer):
            extraction.read_score_report(PNG)
        self.assertEqual(urlopen.call_count, 2)
        self.assertNotIn("response_format", json.loads(urlopen.call_args.args[0].data))


# ---------------------------------------------------------------------------
# V130: managers are told, reminded at 12:00 and can fix
# ---------------------------------------------------------------------------
from django.urls import reverse  # noqa: E402

from apps.base.i18n import localize_notice  # noqa: E402
from apps.sat.models import MakonNotification  # noqa: E402

from .notify import outstanding_count  # noqa: E402
from .tasks import send_sat_results_reminder  # noqa: E402


@override_settings(DEEPSEEK_API_KEY="test-key")
class ManagerFixTests(Fixtures, TestCase):
    def setUp(self):
        super().setUp()
        manager_group, _ = Group.objects.get_or_create(name="Manager")
        self.manager = User.objects.create_user("man", password="x")
        self.manager.groups.add(manager_group)
        self.client.force_login(self.manager)
        self.url = reverse("manager_sat_results_fix")

    def notices(self):
        return list(MakonNotification.objects.filter(user=self.manager).values_list("title", flat=True))

    def test_manager_is_told_at_once_and_reminded_at_noon(self):
        self.run_post(self.post(1), reading())  # complete: nobody is bothered
        self.assertEqual(self.notices(), [])
        self.run_post(self.post(2), reading(name="Jasur Rustamov"))
        self.assertEqual(self.notices(), ["SAT result to check: Jasur Rustamov"])
        with mock.patch("apps.sat_results.pipeline.read_score_report", side_effect=extraction.ExtractorBadAnswer("blurred")):
            process_post(self.post(3))
        self.assertIn("SAT result to check: photo #3", self.notices())
        self.run_post(self.post(4), {"is_score_report": False})  # V138: not a score report — set aside quietly
        self.assertEqual(len(self.notices()), 2)
        refresh_incomplete()  # the nightly re-check does not notify again
        self.assertEqual(len(self.notices()), 2)
        self.assertEqual(outstanding_count(), 2)
        self.assertEqual(send_sat_results_reminder(), {"outstanding": 2})
        self.assertIn("2 SAT results are not finished", self.notices())
        self.assertEqual(localize_notice("2 SAT results are not finished", "ru"), "Незаконченных результатов SAT: 2")
        self.assertEqual(localize_notice("Please finish or correct them.", "uz"), "Iltimos, ularni yakunlang yoki tuzating.")

    def test_no_reminder_when_everything_is_complete_and_no_notice_for_an_import(self):
        self.assertEqual(send_sat_results_reminder(), {"outstanding": 0})
        post, _ = receive_post(chat_id=-100, message_id=9, image_bytes=PNG, filename="r.png", source="export")
        self.run_post(post, reading(name="Jasur Rustamov"))
        self.assertEqual(self.notices(), [])

    def test_only_managers_open_the_page(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.manager)
        self.run_post(self.post(1), reading(name="Jasur Rustamov", day="2025-11-08"))
        page = self.client.get(self.url)
        self.assertContains(page, "Jasur Rustamov")
        self.assertContains(page, "Was there an SAT on 08.11.2025?")
        self.assertContains(page, "Not in Hollihop")

    def test_manager_fixes_a_result_step_by_step(self):
        self.run_post(self.post(1), reading(name="Aziza Karimovna", day="2025-11-08", total=1340))
        result = SatResult.objects.get()
        self.assertIn("date_unverified", result.issues)
        self.assertIn("scores_invalid", result.issues)
        self.client.post(self.url, {"result": result.pk, "action": "confirm_date"})
        self.client.post(self.url, {"result": result.pk, "action": "scores", "reading_writing": "650", "math": "690"})
        self.client.post(self.url, {"result": result.pk, "action": "student", "student": "c:5001"})
        self.client.post(self.url, {"result": result.pk, "action": "teachers", "math_teacher": str(self.math_teacher.pk),
                                    "english_teacher": str(self.english_teacher.pk)})
        result = SatResult.objects.get()
        self.assertEqual((result.status, result.issues, result.total), ("complete", [], 1340))
        self.assertEqual((result.student, result.identity_key, result.manually_edited), (self.student, "c:5001", True))
        self.assertEqual(result.english_teacher, self.english_teacher)
        self.assertTrue(OfficialSatDate.objects.filter(date=date(2025, 11, 8)).exists())

    def test_bad_scores_are_refused_and_linking_merges_into_an_existing_sitting(self):
        self.run_post(self.post(1), reading())                          # Aziza, 14 March, found
        self.run_post(self.post(2), reading(name="A. Karimova"))       # same sitting, name not found
        stray = SatResult.objects.get(identity_key__startswith="n:")
        page = self.client.post(self.url, {"result": stray.pk, "action": "scores", "reading_writing": "655", "math": "700"}, follow=True)
        self.assertContains(page, "200-800")
        self.client.post(self.url, {"result": stray.pk, "action": "student", "student": "c:5001"})
        self.assertEqual(SatResult.objects.count(), 1)
        self.assertEqual(SatResult.objects.get().posts.count(), 2)

    def test_unreadable_photo_entered_by_hand_or_set_aside(self):
        bad = self.run_post(self.post(1), {"is_score_report": False})
        self.client.post(self.url, {"post": bad.pk, "action": "post_enter", "student_name": "Aziza Karimova",
                                    "test_date": "2026-03-14", "reading_writing": "650", "math": "700"})
        bad.refresh_from_db()
        self.assertEqual((bad.status, bad.result.total, bad.result.manually_edited), ("done", 1350, True))
        other = self.run_post(self.post(2), {"is_score_report": False})
        self.client.post(self.url, {"post": other.pk, "action": "post_ignore"})
        other.refresh_from_db()
        self.assertEqual(other.status, "ignored")
        self.assertEqual(outstanding_count(), 0)

    def test_accept_and_discard(self):
        self.run_post(self.post(1, caption="Nodira Saidova"), reading())
        result = SatResult.objects.get()
        self.client.post(self.url, {"result": result.pk, "action": "accept"})
        self.assertEqual(SatResult.objects.get().status, "complete")
        self.run_post(self.post(2), reading(name="Jasur Rustamov"))
        stray = SatResult.objects.get(identity_key__startswith="n:")
        self.client.post(self.url, {"result": stray.pk, "action": "discard"})
        self.assertFalse(SatResult.objects.filter(pk=stray.pk).exists())
        self.assertEqual(SatResultPost.objects.get(message_id=2).status, "ignored")


# ---------------------------------------------------------------------------
# V131: search by student or teacher, history with changes and superscore
# ---------------------------------------------------------------------------
from .reports import history, search  # noqa: E402


class ResultsReportTests(TestCase):
    def setUp(self):
        manager_group, _ = Group.objects.get_or_create(name="Manager")
        self.manager = User.objects.create_user("man2", password="x")
        self.manager.groups.add(manager_group)
        self.client.force_login(self.manager)

        def add(key, name, day, rw, math, math_t, eng_t, status="complete"):
            return SatResult.objects.create(identity_key=key, student_name=name, test_date=day, reading_writing=rw,
                                            math=math, total=rw + math, math_teacher_name=math_t,
                                            english_teacher_name=eng_t, status=status)

        # Aziza: Math with Bekzod, English with Dilnoza; two sittings.
        add("c:1", "Aziza Karimova", date(2025, 11, 8), 590, 620, "Bekzod Olimov", "Dilnoza Yusupova")
        add("c:1", "Aziza Karimova", date(2026, 3, 14), 640, 690, "Bekzod Olimov", "Dilnoza Yusupova")
        add("c:1", "Aziza Karimova", date(2026, 5, 2), 660, 680, "Bekzod Olimov", "Dilnoza Yusupova")
        # Jasur: only Math with Bekzod.
        add("c:2", "Jasur Rustamov", date(2026, 3, 14), 600, 750, "Bekzod Olimov", "")
        add("n:x", "Unknown Person", date(2026, 3, 14), 500, 500, "", "", status="incomplete")

    def test_history_has_changes_progress_and_superscore(self):
        data = history("c:1")
        self.assertEqual([row.sitting for row in data["rows"]], [1, 2, 3])
        self.assertEqual(data["rows"][1].deltas, {"reading_writing": 50, "math": 70, "total": 120})
        self.assertEqual(data["rows"][2].deltas["math"], -10)
        self.assertEqual((data["progress"]["total"], data["progress"]["reading_writing"], data["progress"]["math"]), (130, 70, 60))
        self.assertEqual(data["superscore"]["total"], 660 + 690)  # best R&W in May + best Math in March

    def test_teacher_search_shows_only_their_subject(self):
        rows, mode, teachers = search(query="bekzod")
        self.assertEqual((mode, teachers), ("teacher", ["Bekzod Olimov"]))
        self.assertEqual({row.subject for row in rows}, {"math"})
        self.assertEqual(sorted(row.subject_score for row in rows), [620, 680, 690, 750])
        SatResult.objects.filter(english_teacher_name="Dilnoza Yusupova").update(english_teacher_name="Юсупова Дилноза")
        rows, mode, _ = search(query="Dilnoza")
        self.assertEqual({(row.subject, row.subject_score) for row in rows}, {("english", 590), ("english", 640), ("english", 660)})
        self.assertEqual(sorted(row.subject_delta for row in rows if row.subject_delta is not None), [20, 50])

    def test_student_search_filters_and_status(self):
        self.assertEqual(len(search(query="Каримова Азиза")[0]), 3)  # a Cyrillic query finds the Latin report name
        rows, mode, _ = search(query="karimova")
        self.assertEqual((mode, len(rows)), ("student", 3))
        self.assertEqual(len(search(query="karimova", date_from=date(2026, 1, 1))[0]), 2)
        self.assertEqual(len(search(min_total=1350)[0]), 1)  # Jasur 1350
        self.assertEqual(len(search()[0]), 4)                # complete only by default
        self.assertEqual(len(search(status="all")[0]), 5)

    def test_pages(self):
        url = reverse("manager_sat_results")
        page = self.client.get(url, {"q": "Bekzod"})
        self.assertContains(page, "each row shows the subject this teacher taught the student")
        self.assertContains(page, "+70")
        self.assertNotContains(page, "Unknown Person")
        page = self.client.get(reverse("manager_sat_results_student"), {"key": "c:1"})
        self.assertContains(page, "Superscore")
        self.assertContains(page, "1350")
        self.assertContains(page, "+130")
        self.assertRedirects(self.client.get(reverse("manager_sat_results_student"), {"key": "c:404"}), url)
        student = User.objects.create_user("kid3")
        self.client.force_login(student)
        self.assertEqual(self.client.get(url).status_code, 403)


# ---------------------------------------------------------------------------
# V132: old posts from a Telegram Desktop export
# ---------------------------------------------------------------------------
import tempfile  # noqa: E402
import zipfile  # noqa: E402
from pathlib import Path  # noqa: E402

from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402
from django.core.management import call_command  # noqa: E402

from .importer import ExportError, run_import  # noqa: E402
from .models import SatResultImport  # noqa: E402
from .tasks import import_sat_results_export  # noqa: E402


def make_export(folder, messages, *, chat_type="private_supergroup", chat_id=1987654321):
    folder = Path(folder)
    (folder / "photos").mkdir(parents=True, exist_ok=True)
    for message in messages:
        if message.get("photo", "").startswith("photos/"):
            (folder / message["photo"]).write_bytes(PNG)
    (folder / "result.json").write_text(json.dumps({"name": "SAT results", "type": chat_type, "id": chat_id,
                                                    "messages": messages}), encoding="utf-8")
    return folder


EXPORT = [
    {"id": 10, "type": "service", "action": "create_channel", "date": "2025-01-01T10:00:00"},
    {"id": 11, "type": "message", "date": "2025-04-01T10:00:00", "date_unixtime": "1743490800",
     "photo": "photos/photo_1@01-04-2025_10-00-00.jpg", "text": ["Bekzod Olimov ", {"type": "hashtag", "text": "#1400"}]},
    {"id": 12, "type": "message", "date": "2025-04-01T10:05:00", "text": "Congratulations!"},
    {"id": 13, "type": "message", "date": "2025-04-02T10:00:00", "photo": "(File not included. Change data exporting settings to download.)"},
    {"id": 14, "type": "message", "date": "2025-04-03T10:00:00", "file": "photos/scan.png", "mime_type": "image/png", "text": ""},
]


class ImportTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = make_export(Path(self.tmp.name) / "ChatExport_2026-12-06", EXPORT)
        (self.folder / "photos" / "scan.png").write_bytes(PNG)

    def zipped(self):
        path = Path(self.tmp.name) / "export.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for file in self.folder.rglob("*"):
                if file.is_file():
                    archive.write(file, Path("ChatExport_2026-12-06") / file.relative_to(self.folder))
        return path

    def test_dry_run_counts_and_real_import_is_idempotent(self):
        counts = run_import(self.folder, dry_run=True)
        self.assertEqual((counts["chat_id"], counts["photos"], counts["new"], counts["missing"], counts["other"]),
                         (-1001987654321, 3, 2, 1, 1))
        self.assertEqual(SatResultPost.objects.count(), 0)
        with mock.patch.object(process_sat_result_post, "apply_async") as queue:
            counts = run_import(self.zipped(), interval=3)
        self.assertEqual(counts["new"], 2)
        self.assertEqual([c.kwargs["countdown"] for c in queue.call_args_list], [0, 3])  # spread out for DeepSeek
        post = SatResultPost.objects.get(message_id=11)
        self.assertEqual((post.chat_id, post.source, post.caption), (-1001987654321, "export", "Bekzod Olimov #1400"))
        self.assertEqual(post.posted_at.year, 2025)
        # The same export again (or a post the bot already got): nothing new.
        with mock.patch.object(process_sat_result_post, "apply_async") as queue:
            counts = run_import(self.folder)
        self.assertEqual((counts["new"], counts["already"]), (0, 2))
        queue.assert_not_called()

    def test_bad_exports_are_refused(self):
        with self.assertRaises(ExportError):
            run_import(Path(self.tmp.name) / "nothing-here")
        bad = Path(self.tmp.name) / "bad.zip"
        with zipfile.ZipFile(bad, "w") as archive:
            archive.writestr("readme.txt", "hi")
        with self.assertRaises(ExportError):
            run_import(bad)

    def test_command(self):
        out = __import__("io").StringIO()
        call_command("import_sat_results_export", str(self.folder), "--dry-run", stdout=out)
        self.assertIn("Would import 2 photo(s)", out.getvalue())

    def test_manager_uploads_a_zip_and_the_task_imports_it(self):
        manager_group, _ = Group.objects.get_or_create(name="Manager")
        manager = User.objects.create_user("man3", password="x")
        manager.groups.add(manager_group)
        self.client.force_login(manager)
        url = reverse("manager_sat_results_import")
        page = self.client.post(url, {"export": SimpleUploadedFile("notes.zip", b"not a zip")}, follow=True)
        self.assertContains(page, "it must contain result.json")
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.client.post(url, {"export": SimpleUploadedFile("export.zip", self.zipped().read_bytes(), "application/zip")})
        job = SatResultImport.objects.get()
        self.assertEqual(len(callbacks), 1)
        with mock.patch.object(process_sat_result_post, "apply_async"):
            result = import_sat_results_export(job.pk)
        job.refresh_from_db()
        self.assertEqual((job.status, job.counts["new"], result["new"]), ("done", 2, 2))
        self.assertEqual(import_sat_results_export(job.pk), {"status": "skipped"})  # never twice
        self.assertContains(self.client.get(url), "SAT results")
        # Imported photos never notify managers one by one.
        with mock.patch("apps.sat_results.pipeline.read_score_report", return_value={"is_score_report": False}):
            process_post(SatResultPost.objects.get(message_id=11))
        self.assertFalse(MakonNotification.objects.filter(user=manager).exists())


# ---------------------------------------------------------------------------
# V134: score reports sent as PDF files
# ---------------------------------------------------------------------------
def make_pdf(text="Your Total Score 1350"):
    import fitz

    with fitz.open() as document:
        document.new_page().insert_text((72, 72), text)
        return document.tobytes()


class PdfReportTests(TestCase):
    def test_a_pdf_is_stored_as_a_picture_of_its_first_page(self):
        post, needs = receive_post(chat_id=-100, message_id=1, image_bytes=make_pdf(), filename="score report.pdf")
        self.assertTrue(needs)
        self.assertTrue(post.image.name.endswith(".png"))
        with post.image.open("rb") as stored:
            self.assertEqual(stored.read(8), b"\x89PNG\r\n\x1a\n")

    def test_a_broken_pdf_is_ignored(self):
        post, needs = receive_post(chat_id=-100, message_id=2, image_bytes=b"%PDF-1.7 broken", filename="x.pdf")
        self.assertFalse(needs)
        self.assertEqual(post.status, SatResultPost.STATUS_IGNORED)

    def test_the_bot_takes_pdf_documents(self):
        from types import SimpleNamespace

        from apps.telegram_bot.sat_results_chat import _picture

        pdf = SimpleNamespace(photo=None, document=SimpleNamespace(
            file_id="f", file_unique_id="u", file_name="report.pdf", mime_type="application/pdf"))
        self.assertEqual(_picture(pdf), ("f", "u", "report.pdf"))
        other = SimpleNamespace(photo=None, document=SimpleNamespace(
            file_id="f", file_unique_id="u", file_name="list.docx", mime_type="application/msword"))
        self.assertIsNone(_picture(other))

    def test_the_export_imports_pdf_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_export(Path(tmp) / "ChatExport", [
                {"id": 21, "type": "message", "date": "2025-05-01T10:00:00", "file": "files/score.pdf",
                 "mime_type": "application/pdf", "text": "Bekzod Olimov"},
                {"id": 22, "type": "message", "date": "2025-05-01T10:01:00", "file": "files/list.docx",
                 "mime_type": "application/msword", "text": ""},
            ])
            (folder / "files").mkdir()
            (folder / "files" / "score.pdf").write_bytes(make_pdf())
            with mock.patch.object(process_sat_result_post, "apply_async"):
                counts = run_import(folder)
        self.assertEqual((counts["photos"], counts["new"], counts["other"]), (1, 1, 1))
        self.assertTrue(SatResultPost.objects.get(message_id=21).image.name.endswith(".png"))


class ResultsTopicTests(TestCase):
    def test_the_topic_link_names_the_group_and_the_topic(self):
        from apps.telegram_bot.sat_results_chat import results_topics

        group = -1001987654321
        for value, expected in [
            ("https://t.me/c/1987654321/5", {group: frozenset({5})}),
            ("t.me/c/1987654321/5/120", {group: frozenset({5})}),  # a message link inside the topic
            ("-1001987654321/7", {group: frozenset({7})}),
            ("", {}), ("https://t.me/somegroup/5", {}), ("1987654321", {}), ("t.me/c/1987654321/abc", {}),
        ]:
            with self.settings(SAT_RESULTS_TELEGRAM_TOPIC_ID=value):
                self.assertEqual(results_topics(), expected, value)

    def test_one_topic_per_city_or_the_whole_group(self):
        from apps.telegram_bot.sat_results_chat import results_topics

        group = -1001987654321
        six = ("https://t.me/c/1987654321/5, https://t.me/c/1987654321/9\nhttps://t.me/c/1987654321/12 "
               "https://t.me/c/1987654321/15;https://t.me/c/1987654321/18 , https://t.me/c/1987654321/1")
        with self.settings(SAT_RESULTS_TELEGRAM_TOPIC_ID=six):
            self.assertEqual(results_topics(), {group: frozenset({1, 5, 9, 12, 15, 18})})
        for whole in ["-1001987654321", "https://t.me/c/1987654321", "https://t.me/c/1987654321/5 -1001987654321"]:
            with self.settings(SAT_RESULTS_TELEGRAM_TOPIC_ID=whole):
                self.assertEqual(results_topics(), {group: None}, whole)  # every topic, new cities too
        with self.settings(SAT_RESULTS_TELEGRAM_TOPIC_ID="https://t.me/c/1987654321/5 https://t.me/somegroup/5"):
            self.assertEqual(results_topics(), {group: frozenset({5})})  # a bad link is skipped, not fatal

    def test_the_bot_reads_only_the_listed_topics(self):
        import asyncio
        from types import SimpleNamespace

        from aiogram import Dispatcher

        from apps.telegram_bot import sat_results_chat as chat

        def post(chat_id, topic):
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), is_topic_message=topic is not None,
                                   message_thread_id=topic)

        def reads(value, message):
            with self.settings(SAT_RESULTS_TELEGRAM_TOPIC_ID=value):
                dp = Dispatcher()
                self.assertTrue(chat.register(dp))
            check = dp.message.handlers[0].filters[0].callback
            return asyncio.run(check(message)) if asyncio.iscoroutinefunction(check) else check(message)

        group = -1001987654321
        cities = "https://t.me/c/1987654321/5 https://t.me/c/1987654321/9"
        self.assertTrue(reads(cities, post(group, 5)))
        self.assertTrue(reads(cities, post(group, 9)))
        self.assertFalse(reads(cities, post(group, 7)))      # another topic
        self.assertFalse(reads(cities, post(group, None)))   # General
        self.assertFalse(reads(cities, post(-1005555, 5)))   # another group
        self.assertTrue(reads("-1001987654321", post(group, 77)))  # whole group: a new city's topic
        self.assertTrue(reads("-1001987654321", post(group, None)))
        self.assertFalse(reads("-1001987654321", post(-1005555, 5)))

    def test_only_the_chosen_topic_counts(self):
        from types import SimpleNamespace

        from apps.telegram_bot.sat_results_chat import message_topic

        self.assertEqual(message_topic(SimpleNamespace(is_topic_message=True, message_thread_id=5)), 5)
        self.assertEqual(message_topic(SimpleNamespace(is_topic_message=None, message_thread_id=None)), 1)  # General
        self.assertEqual(message_topic(SimpleNamespace(is_topic_message=False, message_thread_id=88)), 1)  # a reply thread

    def test_nothing_is_connected_without_the_setting(self):
        from aiogram import Dispatcher

        from apps.telegram_bot.sat_results_chat import register

        with self.settings(SAT_RESULTS_TELEGRAM_TOPIC_ID=""):
            self.assertFalse(register(Dispatcher()))
        with self.settings(SAT_RESULTS_TELEGRAM_TOPIC_ID="https://t.me/c/1987654321/5"):
            dp = Dispatcher()
            self.assertTrue(register(dp))
            self.assertEqual(len(dp.message.handlers), 1)


# ---------------------------------------------------------------------------
# V138: cities (topics), twins, new checks, editing with a log, filters, teachers overview, Excel
# ---------------------------------------------------------------------------
import io  # noqa: E402
from datetime import timedelta  # noqa: E402

from django.utils import timezone as dj_timezone  # noqa: E402

from . import manager as actions  # noqa: E402
from .models import SatResultChange, SatResultTopic, topic_city, topic_kind  # noqa: E402
from .pipeline import remember_topic, set_topic  # noqa: E402
from .reports import Filters, export_results, export_teachers, summary, teachers_overview  # noqa: E402


class TopicTests(TestCase):
    def test_names_give_the_city_and_the_kind(self):
        self.assertEqual(topic_city("Tashkent results"), "Tashkent")
        self.assertEqual(topic_city("Онлайн резалтс ДТМ"), "Онлайн")
        self.assertEqual(topic_city("Samarqand natijalar"), "Samarqand")
        self.assertEqual(topic_kind("Онлайн резалтс ДТМ"), "dtm")
        self.assertEqual(topic_kind("Online results DTM"), "dtm")
        self.assertEqual(topic_kind("Online results"), "sat")
        self.assertEqual(SatResultTopic(chat_id=-100, topic_id=1, name="General").label, "")
        self.assertEqual(SatResultTopic(chat_id=-100, topic_id=5, name="Namangan results", city="Наманган").label, "Наманган")

    def test_a_renamed_topic_moves_its_results_but_not_a_managers_city(self):
        topic = remember_topic(-100, 5, "Tashkent results")
        mine = SatResult.objects.create(identity_key="c:1", student_name="A", test_date=date(2026, 3, 14), city="Tashkent")
        hand = SatResult.objects.create(identity_key="c:2", student_name="B", test_date=date(2026, 3, 14), city="Chilonzor")
        for n, result in enumerate((mine, hand), start=1):
            SatResultPost.objects.create(chat_id=-100, message_id=n, topic_id=5, result=result, status="done")
        remember_topic(-100, 5, "Toshkent results")
        mine.refresh_from_db()
        hand.refresh_from_db()
        self.assertEqual((mine.city, hand.city), ("Toshkent", "Chilonzor"))
        set_topic(topic, city="Tashkent", kind="")
        mine.refresh_from_db()
        self.assertEqual(mine.city, "Tashkent")

    def test_marking_a_topic_dtm_reads_its_unfinished_posts_again_as_admissions(self):
        topic = remember_topic(-100, 9, "Online")  # the name says nothing about DTM yet
        SatResultPost.objects.create(chat_id=-100, message_id=1, topic_id=9, status="not_report")
        ids = set_topic(topic, kind="dtm")
        self.assertEqual(len(ids), 1)
        post = SatResultPost.objects.get(message_id=1)
        self.assertEqual((post.kind, post.status), ("dtm", "pending"))
        self.assertEqual(set_topic(topic, kind="skip"), [])
        with self.assertRaises(ValueError):
            set_topic(topic, kind="memes")


@override_settings(DEEPSEEK_API_KEY="test-key")
class V138PipelineTests(Fixtures, TestCase):
    def test_the_same_picture_twice_is_read_once_and_told_once(self):
        first, _ = receive_post(chat_id=-100, message_id=1, image_bytes=PNG + b"same", filename="r.png")
        self.run_post(first, reading(name="Jasur Rustamov"))
        second, _ = receive_post(chat_id=-100, message_id=2, image_bytes=PNG + b"same", filename="r.png")
        with mock.patch("apps.sat_results.pipeline.read_score_report") as reader, \
                mock.patch("apps.sat_results.notify.notify_needs_manager") as notify:
            process_post(second)
            reader.assert_not_called()
            notify.assert_not_called()
        second.refresh_from_db()
        self.assertEqual(second.result, SatResult.objects.get())

    def test_a_dtm_post_waits_for_its_own_reader(self):
        post, needs = receive_post(chat_id=-100, message_id=1, caption="TALABALIKKA TAVSIYA\n👤 QODIROVA M. X.",
                                   kind=SatResultPost.KIND_DTM, topic_id=7)
        self.assertTrue(needs)
        with mock.patch("apps.sat_results.pipeline.read_score_report") as reader:
            process_post(post)
            reader.assert_not_called()
        self.assertEqual(SatResultPost.objects.get().status, "pending")
        empty, needs = receive_post(chat_id=-100, message_id=2, caption="", kind=SatResultPost.KIND_DTM)
        self.assertFalse(needs)
        self.assertEqual(empty.status, "ignored")

    def test_the_result_gets_the_city_of_its_topic(self):
        remember_topic(-100, 5, "Tashkent results")
        post, _ = receive_post(chat_id=-100, message_id=1, image_bytes=PNG + b"t", filename="r.png", topic_id=5)
        self.assertEqual(self.run_post(post, reading()).result.city, "Tashkent")

    def test_a_known_student_without_any_teacher_needs_a_manager(self):
        group = HollihopGroupHistory.objects.create(edunit_id=200, name="Old group", discipline="SAT", subject="math", is_sat=True)
        HollihopStudyPeriod.objects.create(group=group, student_client_id=5009, student_name="Rustamov Jasur",
                                           begin=date(2024, 1, 1), end=date(2024, 6, 1))
        post = self.run_post(self.post(1), reading(name="Jasur Rustamov"))
        self.assertEqual(post.result.issues, ["teacher_missing"])
        actions.no_teacher(post.result)
        post.result.refresh_from_db()
        self.assertEqual(post.result.status, "complete")

    def test_a_future_date_and_a_jump_of_300_are_checked(self):
        future = dj_timezone.localdate() + timedelta(days=40)
        OfficialSatDate.objects.get_or_create(date=future)
        post = self.run_post(self.post(1), reading(day=future.isoformat()))
        self.assertIn("date_future", post.result.issues)
        OfficialSatDate.objects.get_or_create(date=date(2025, 11, 8))
        self.run_post(self.post(2), reading(day="2025-11-08", rw=400, math=500, total=900))
        post = self.run_post(self.post(3), reading())  # 1350 four months later: +450
        self.assertIn("big_change", post.result.issues)


class EditTests(Fixtures, TestCase):
    def setUp(self):
        super().setUp()
        manager_group, _ = Group.objects.get_or_create(name="Manager")
        self.manager = User.objects.create_user("man3", password="x", first_name="Malika", last_name="M")
        self.manager.groups.add(manager_group)
        self.client.force_login(self.manager)
        self.result = SatResult.objects.create(
            identity_key="c:5001", student_name="Aziza Karimova", test_date=date(2026, 3, 14), reading_writing=650,
            math=700, total=1350, math_teacher_name="Olimov Bekzod (Hollihop)", status="complete")

    def test_any_field_can_be_changed_and_each_change_is_kept(self):
        url = reverse("manager_sat_results_edit", args=[self.result.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(url, {"action": "save", "student_name": "Aziza Karimova", "test_date": "2026-03-14",
                                          "reading_writing": "660", "math": "700", "city": "Tashkent",
                                          "math_teacher": "keep", "english_teacher": str(self.english_teacher.pk)})
        self.assertEqual(response.status_code, 302)
        self.result.refresh_from_db()
        self.assertEqual((self.result.total, self.result.city), (1360, "Tashkent"))
        self.assertEqual(self.result.math_teacher_name, "Olimov Bekzod (Hollihop)")  # a name-only teacher is kept
        self.assertEqual(self.result.english_teacher, self.english_teacher)
        self.assertTrue(self.result.manually_edited)
        change = SatResultChange.objects.get()
        self.assertEqual((change.user, change.action), (self.manager, "edit"))
        self.assertEqual(change.before["total"], 1350)
        self.assertEqual(change.after["total"], 1360)
        self.assertNotIn("student_name", change.after)  # only what changed
        self.assertContains(self.client.get(url), "1350")

    def test_a_date_that_the_student_already_has_is_refused_and_bad_scores_too(self):
        SatResult.objects.create(identity_key="c:5001", student_name="Aziza Karimova", test_date=date(2026, 5, 2))
        with self.assertRaises(ValueError):
            actions.update_result(self.result, test_date=date(2026, 5, 2))
        with self.assertRaises(ValueError):
            actions.update_result(self.result, math="705")
        later = dj_timezone.localdate() + timedelta(days=30)
        actions.update_result(self.result, test_date=later)
        self.assertEqual(sorted(self.result.issues), ["date_future", "date_unverified"])

    def test_removing_keeps_the_photo_and_the_log(self):
        SatResultPost.objects.create(chat_id=-100, message_id=1, result=self.result, status="done")
        response = self.client.post(reverse("manager_sat_results_edit", args=[self.result.pk]), {"action": "delete"})
        self.assertRedirects(response, reverse("manager_sat_results"), fetch_redirect_response=False)
        self.assertFalse(SatResult.objects.exists())
        self.assertEqual(SatResultPost.objects.get().status, "ignored")
        change = SatResultChange.objects.get()
        self.assertEqual((change.action, change.student_name, change.result), ("delete", "Aziza Karimova", None))

    def test_only_managers_and_admins(self):
        self.client.force_login(self.student)
        for name, args in (("manager_sat_results_edit", [self.result.pk]), ("manager_sat_results_teachers", []),
                           ("manager_sat_results_cities", [])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403, name)


class FilterData:
    """Bekzod teaches Math to three students, Dilnoza English to two; cities Tashkent and Samarqand."""

    def setUp(self):
        manager_group, _ = Group.objects.get_or_create(name="Manager")
        self.manager = User.objects.create_user("man4", password="x")
        self.manager.groups.add(manager_group)
        self.client.force_login(self.manager)
        self.bekzod = User.objects.create_user("bek4", first_name="Bekzod", last_name="Olimov")

        def add(key, name, day, rw, math, city, english="", status="complete"):
            return SatResult.objects.create(
                identity_key=key, student_name=name, test_date=day, reading_writing=rw, math=math, total=rw + math,
                city=city, math_teacher=self.bekzod, math_teacher_name="Bekzod Olimov", english_teacher_name=english,
                status=status)

        add("c:1", "Aziza Karimova", date(2025, 11, 8), 600, 700, "Tashkent", "Dilnoza Yusupova")
        add("c:1", "Aziza Karimova", date(2026, 3, 14), 700, 790, "Tashkent", "Dilnoza Yusupova")
        add("c:2", "Jasur Rustamov", date(2026, 3, 14), 650, 800, "Samarqand")
        add("c:3", "Kamola Aliyeva", date(2026, 3, 14), 720, 780, "Tashkent", "Dilnoza Yusupova")
        add("c:3", "Kamola Aliyeva", date(2026, 5, 2), 730, 790, "Tashkent", "Dilnoza Yusupova")
        SatResult.objects.create(identity_key="n:x", student_name="Nobody", test_date=date(2026, 3, 14),
                                 reading_writing=500, math=500, total=1000, city="Samarqand", status="complete")

    def find(self, **query):
        from django.http import QueryDict

        params = QueryDict(mutable=True)
        params.update(query)
        return search(Filters.from_query(params))



class FilterTests(FilterData, TestCase):
    def test_city_teacher_subject_date_ranges_and_sitting(self):
        self.assertEqual(len(self.find(city="Tashkent")[0]), 4)
        self.assertEqual(len(self.find(city="tashkent", sat="2026-03-14")[0]), 2)
        rows, mode, _ = self.find(teacher=f"u:{self.bekzod.pk}")
        self.assertEqual((mode, len(rows), {r.subject for r in rows}), ("teacher", 5, {"math"}))
        rows, mode, _ = self.find(teacher="n:Dilnoza Yusupova", subject="english")
        self.assertEqual((len(rows), {r.subject_score for r in rows}), (4, {600, 700, 720, 730}))
        self.assertEqual(len(self.find(math_min="790")[0]), 3)
        self.assertEqual(len(self.find(total_min="1400", total_max="1460")[0]), 1)  # Jasur 1450
        self.assertEqual(len(self.find(sitting="retake")[0]), 2)
        self.assertEqual([r.deltas["total"] for r in self.find(gain_min="100")[0]], [190])
        self.assertEqual(len(self.find(no_teacher="1")[0]), 1)
        self.assertEqual([r.result.total for r in self.find(sort="total")[0]], [1520, 1500, 1490, 1450, 1300, 1000])
        self.assertEqual([r.result.total for r in self.find(best="1")[0]], [1520, 1490, 1450, 1000])  # each student once

    def test_a_chip_count_is_the_number_of_students_it_opens(self):
        rows, mode, _ = self.find(teacher=f"u:{self.bekzod.pk}")
        data = summary(rows, mode)
        math = {b["label"]: b["count"] for b in data["buckets"]["math"]}
        self.assertEqual((math["800"], math["790"], math["780+"], math["700+"]), (1, 2, 3, 3))  # by each student's best
        opened, _, _ = self.find(teacher=f"u:{self.bekzod.pk}", subject="math", best="1", math_min="790", math_max="790")
        self.assertEqual(len(opened), math["790"])
        opened, _, _ = self.find(teacher=f"u:{self.bekzod.pk}", subject="math", best="1", math_min="780")
        self.assertEqual(len(opened), math["780+"])

    def test_teachers_overview_and_excel(self):
        from openpyxl import load_workbook

        lines = {(line["name"], line["subject"]): line for line in teachers_overview(Filters())}
        bekzod = lines[("Bekzod Olimov", "math")]
        self.assertEqual((bekzod["results"], bekzod["students"], bekzod["best"]), (5, 3, 800))
        self.assertEqual((bekzod["top"]["800"], bekzod["top"]["780+"]), (1, 3))
        self.assertEqual((bekzod["retakes"], bekzod["average_gain"]), (2, 50))  # +90 and +10
        dilnoza = lines[("Dilnoza Yusupova", "english")]
        self.assertEqual((dilnoza["students"], dilnoza["average"]), (2, 688))
        samarqand = {line["name"] for line in teachers_overview(Filters(city="Samarqand"))}
        self.assertEqual(samarqand, {"Bekzod Olimov"})
        book = load_workbook(io.BytesIO(export_teachers(list(lines.values()))))
        self.assertEqual(book.active["A1"].value, "Teacher")
        rows, mode, _ = self.find()
        sheet = load_workbook(io.BytesIO(export_results(rows, mode))).active
        self.assertEqual(sheet.max_row, len(rows) + 1)

    def test_pages(self):
        url = reverse("manager_sat_results")
        response = self.client.get(url, {"city": "Tashkent", "teacher": f"u:{self.bekzod.pk}"})
        self.assertContains(response, "780+")
        self.assertContains(response, "Kamola Aliyeva")
        response = self.client.get(url, {"export": "xlsx"})
        self.assertTrue(response["Content-Type"].startswith("application/vnd.openxmlformats"))
        response = self.client.get(reverse("manager_sat_results_teachers"), {"order": "780+"})
        self.assertContains(response, "Bekzod Olimov")
        self.assertEqual(self.client.get(reverse("manager_sat_results_teachers"), {"export": "xlsx"}).status_code, 200)
        remember_topic(-100, 5, "Tashkent results")
        cities = reverse("manager_sat_results_cities")
        self.assertContains(self.client.get(cities), "Tashkent results")
        topic = SatResultTopic.objects.get()
        with mock.patch("apps.sat_results.tasks.process_sat_result_post.delay"):
            self.client.post(cities, {"topic": topic.pk, "city": "Toshkent", "kind": ""})
        self.assertEqual(SatResultTopic.objects.get().label, "Toshkent")
        SatResultPost.objects.create(chat_id=-100, message_id=50, status="not_report", error="not_sat: IELTS")
        SatResult.objects.filter(identity_key="n:x").update(status="incomplete", issues=["teacher_missing"])
        response = self.client.get(reverse("manager_sat_results_fix"))
        self.assertContains(response, "not SAT score reports")
        self.assertContains(response, "Yes — no teacher")
        self.assertContains(self.client.get(reverse("manager_sat_results_student"), {"key": "c:1"}), "Tashkent")
        self.assertEqual(self.client.get(reverse("manager_sat_results_import")).status_code, 200)


class BotTopicTests(TestCase):
    def message(self, **extra):
        from types import SimpleNamespace

        base = dict(chat=SimpleNamespace(id=-100), message_id=1, is_topic_message=True, message_thread_id=7,
                    photo=None, document=None, caption=None, text=None, date=dj_timezone.now(),
                    reply_to_message=None, forum_topic_created=None, forum_topic_edited=None)
        base.update(extra)
        return SimpleNamespace(**base)

    def handle(self, message):
        from apps.telegram_bot import sat_results_chat as chat

        def direct(function):
            async def call(*args, **kwargs):
                return function(*args, **kwargs)
            return call

        # The bot runs the database work through sync_to_async. Here it runs inline, and the coroutine is
        # stepped without an event loop, so it uses the test's own database connection and transaction.
        with mock.patch.object(chat, "sync_to_async", direct), \
                mock.patch("apps.sat_results.tasks.process_sat_result_post.delay") as queue:
            coroutine = chat.handle_results_post(message, bot=None)
            try:
                coroutine.send(None)
            except StopIteration:
                return queue
            coroutine.close()
            raise AssertionError("the handler waited for something real (a download?)")

    def test_topic_names_are_learned_and_dtm_text_cards_are_kept(self):
        from types import SimpleNamespace

        self.handle(self.message(forum_topic_created=SimpleNamespace(name="Онлайн резалтс ДТМ")))
        self.assertEqual(SatResultTopic.objects.get().effective_kind, "dtm")
        queue = self.handle(self.message(message_id=2, text="TALABALIKKA TAVSIYA\n👤 QODIROVA M. X."))
        post = SatResultPost.objects.get()
        self.assertEqual((post.kind, post.topic_id, post.status), ("dtm", 7, "pending"))
        queue.assert_not_called()  # admissions are not read as SAT reports

    def test_a_skipped_topic_and_plain_text_in_an_sat_topic_are_ignored(self):
        self.handle(self.message(message_thread_id=8, text="Congratulations!"))
        topic = SatResultTopic.objects.get(topic_id=8)
        self.assertEqual(SatResultPost.objects.count(), 0)
        set_topic(topic, kind="skip")
        self.handle(self.message(message_thread_id=8, message_id=3, text="TALABALIKKA TAVSIYA"))
        self.assertEqual(SatResultPost.objects.count(), 0)


class ImportTopicTests(TestCase):
    def test_the_export_knows_each_topic_and_keeps_dtm_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_export(Path(tmp) / "ChatExport", [
                {"id": 3, "type": "service", "action": "topic_created", "title": "Tashkent results", "date": "2025-01-01T10:00:00"},
                {"id": 4, "type": "service", "action": "topic_created", "title": "Онлайн резалтс ДТМ", "date": "2025-01-01T10:00:00"},
                {"id": 30, "type": "message", "date": "2025-05-01T10:00:00", "photo": "photos/a.jpg", "reply_to_message_id": 3, "text": ""},
                {"id": 31, "type": "message", "date": "2025-05-01T10:00:00", "photo": "photos/b.jpg", "text": ""},
                {"id": 32, "type": "message", "date": "2025-08-15T08:39:00", "reply_to_message_id": 4,
                 "text": "TALABALIKKA TAVSIYA | РЕКОМЕНДОВАН\n👤 QODIROVA M. X.\n🆔 7240083"},
                {"id": 33, "type": "message", "date": "2025-08-15T08:40:00", "reply_to_message_id": 32, "text": "Tabriklaymiz!"},
            ])
            (folder / "photos" / "b.jpg").write_bytes(PNG + b"b")
            with mock.patch.object(process_sat_result_post, "apply_async") as queue:
                counts = run_import(folder)
        self.assertEqual((counts["photos"], counts["dtm"], counts["new"]), (2, 2, 4))
        self.assertEqual(queue.call_count, 2)  # only the SAT photos are read
        posts = {p.message_id: p for p in SatResultPost.objects.all()}
        self.assertEqual((posts[30].topic_id, posts[31].topic_id, posts[32].topic_id, posts[33].topic_id), (3, 1, 4, 4))
        self.assertEqual((posts[32].kind, posts[30].kind), ("dtm", "sat"))
        self.assertEqual(SatResultTopic.objects.get(topic_id=3).label, "Tashkent")

    def test_an_export_gives_older_results_their_city(self):
        """Posts the bot got before V138 have no topic; one export of the group fills in their cities."""
        old = SatResult.objects.create(identity_key="c:1", student_name="A", test_date=date(2025, 5, 3))
        SatResultPost.objects.create(chat_id=-1001987654321, message_id=30, result=old, status="done")
        with tempfile.TemporaryDirectory() as tmp:
            folder = make_export(Path(tmp) / "ChatExport", [
                {"id": 3, "type": "service", "action": "topic_created", "title": "Samarqand results", "date": "2025-01-01T10:00:00"},
                {"id": 30, "type": "message", "date": "2025-05-01T10:00:00", "photo": "photos/a.jpg", "reply_to_message_id": 3, "text": ""},
            ])
            counts = run_import(folder)
        self.assertEqual((counts["already"], counts["cities_filled"]), (1, 1))
        old.refresh_from_db()
        self.assertEqual(old.city, "Samarqand")


class BranchCompareWallTests(FilterData, TestCase):
    """V138 (second part): branches from Hollihop, comparing cities / branches / teachers, the wall, Excel per teacher."""

    def setUp(self):
        super().setUp()
        SatResult.objects.filter(identity_key="c:1").update(branch="Chilonzor")
        SatResult.objects.filter(identity_key="c:3").update(branch="Novza")

    def test_the_branch_comes_from_the_hollihop_group(self):
        from apps.integrations.hollihop.history import _office

        self.assertEqual(_office({"OfficesAndCompanies": [{"Id": 1, "Name": "Novza"}, {"Id": 2, "Name": "Novza"}]}), "Novza")
        self.assertEqual(_office({"Office": {"Name": "Chilonzor"}}), "Chilonzor")
        self.assertEqual(_office({"OfficeOrCompanyName": "Yunusobod"}), "Yunusobod")
        self.assertEqual(_office({}), "")

        from .pipeline import fill_branches

        group = HollihopGroupHistory.objects.create(edunit_id=300, name="SAT Math", subject="math", is_sat=True, office="Novza")
        HollihopTeacherPeriod.objects.create(group=group, hollihop_teacher_id=12, teacher_name="Olimov Bekzod",
                                             begin=date(2025, 9, 1))
        HollihopStudyPeriod.objects.create(group=group, student_client_id=777, student_name="Rustamov Jasur",
                                           begin=date(2025, 9, 1))
        SatResult.objects.filter(identity_key="c:2").update(hollihop_client_id=777)
        self.assertEqual(fill_branches(), 1)
        self.assertEqual(SatResult.objects.get(identity_key="c:2").branch, "Novza")

    def test_branch_filter(self):
        self.assertEqual(len(self.find(branch="novza")[0]), 2)
        self.assertEqual(len(self.find(branch="none")[0]), 2)  # Jasur and Nobody

    def test_compare_cities_branches_and_teachers(self):
        from .reports import compare, export_compare

        cities = {line["name"]: line for line in compare(Filters(), by="city")}
        tashkent = cities["Tashkent"]
        # Aziza best 1490, Kamola best 1520: two students, one with 1500+.
        self.assertEqual((tashkent["students"], tashkent["count_1500"], tashkent["share_1500"]), (2, 1, 50))
        self.assertEqual(tashkent["average_total"], round((1300 + 1490 + 1500 + 1520) / 4))
        self.assertEqual(cities["Samarqand"]["count_1500"], 0)
        branches = {line["name"]: line["count_1500"] for line in compare(Filters(), by="branch")}
        self.assertEqual(branches, {"Novza": 1, "Chilonzor": 0, "No branch": 0})
        teachers = {line["name"]: line for line in compare(Filters(), by="teacher", sort="1500")}
        self.assertEqual(teachers["Bekzod Olimov"]["students"], 3)
        self.assertEqual(teachers["Dilnoza Yusupova"]["count_1500"], 1)
        response = self.client.get(reverse("manager_sat_results_compare"), {"by": "branch"})
        self.assertContains(response, "Novza")
        self.assertTrue(export_compare(list(cities.values()), "city").startswith(b"PK"))

    def test_the_wall_picture(self):
        from PIL import Image

        from .reports import wall_rows

        rows = wall_rows(Filters(), date(2026, 3, 1), limit=10)
        self.assertEqual([r.result.total for r in rows], [1500, 1490, 1450, 1000])  # each student once, best first
        self.assertEqual([r.result.math for r in wall_rows(Filters(), date(2026, 3, 1), by="math")][:2], [800, 790])
        url = reverse("manager_sat_results_wall")
        page = self.client.get(url, {"month": "2026-03", "city": "Tashkent"})
        self.assertContains(page, "Kamola Aliyeva")
        self.assertNotContains(page, "Jasur Rustamov")
        image = self.client.get(url, {"month": "2026-03", "image": "1", "lang": "ru", "download": "1"})
        self.assertEqual(image["Content-Type"], "image/png")
        self.assertIn("sat-results-2026-03.png", image["Content-Disposition"])
        picture = Image.open(io.BytesIO(image.content))
        self.assertEqual(picture.size, (1080, 1350))
        twenty = self.client.get(url, {"month": "2026-03", "image": "1", "limit": "20", "by": "rw"})
        self.assertEqual(twenty.status_code, 200)

    def test_excel_for_one_teacher_or_the_ticked_ones(self):
        from openpyxl import load_workbook

        url = reverse("manager_sat_results_teachers")
        one = self.client.get(url, {"export": "xlsx", "t": f"u:{self.bekzod.pk}|math"})
        book = load_workbook(io.BytesIO(one.content))
        self.assertEqual(book.sheetnames, ["Teachers", "Bekzod Olimov Math"])
        self.assertEqual(book["Bekzod Olimov Math"].max_row, 6)  # header + 5 results
        both = self.client.get(url, {"export": "xlsx", "t": [f"u:{self.bekzod.pk}|math", "n:Dilnoza Yusupova|english"]})
        book = load_workbook(io.BytesIO(both.content))
        self.assertEqual(len(book.sheetnames), 3)
        self.assertEqual(book["Teachers"].max_row, 3)
        page = self.client.get(url)
        self.assertContains(page, 'name="t"')


# ---------------------------------------------------------------------------
# V138.1: uploaded exports are never kept; a whole-account or unfinished export says so plainly
# ---------------------------------------------------------------------------
from .importer import CUT_OFF, WHOLE_ACCOUNT  # noqa: E402


class ImportFileTests(TestCase):
    zipped = ImportTests.zipped

    def setUp(self):
        ImportTests.setUp(self)
        manager_group, _ = Group.objects.get_or_create(name="Manager")
        self.manager = User.objects.create_user("man138", password="x")
        self.manager.groups.add(manager_group)
        self.client.force_login(self.manager)
        self.url = reverse("manager_sat_results_import")

    def zip_of(self, name, text):
        path = Path(self.tmp.name) / name
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("DataExport_2026-12-08/result.json", text)
        return path

    def upload(self, path):
        return self.client.post(self.url, {"export": SimpleUploadedFile(path.name, path.read_bytes(), "application/zip")},
                                follow=True)

    def test_the_uploaded_zip_is_deleted_after_the_import(self):
        with self.captureOnCommitCallbacks(execute=False):
            self.upload(self.zipped())
        job = SatResultImport.objects.get()
        name, storage = job.file.name, job.file.storage
        self.assertTrue(storage.exists(name))
        with mock.patch.object(process_sat_result_post, "apply_async"):
            import_sat_results_export(job.pk)
        job.refresh_from_db()
        self.assertEqual((job.status, job.file.name), ("done", ""))
        self.assertFalse(storage.exists(name))
        self.assertContains(self.client.get(self.url), "File deleted from the server")

    def test_a_failed_import_deletes_the_zip_too_and_says_why(self):
        path = self.zip_of("cut.zip", '{"name": "SAT results", "type": "private_supergroup", "id": 1, "messages": [{"id": 1')
        with self.captureOnCommitCallbacks(execute=False):
            self.upload(path)
        job = SatResultImport.objects.get()
        name, storage = job.file.name, job.file.storage
        import_sat_results_export(job.pk)
        job.refresh_from_db()
        self.assertEqual((job.status, job.error, job.file.name), ("failed", CUT_OFF, ""))
        self.assertFalse(storage.exists(name))

    def test_a_whole_account_export_is_refused_before_it_is_stored(self):
        account = json.dumps({"about": "Here is the data you requested.", "personal_information": {"first_name": "A"},
                              "chats": {"about": "", "list": []}})
        page = self.upload(self.zip_of("DataExport.zip", account))
        self.assertContains(page, "whole Telegram account")
        self.assertFalse(SatResultImport.objects.exists())
        # The same check in the importer (a folder given to the command, or an old upload).
        folder = Path(self.tmp.name) / "DataExport"
        folder.mkdir()
        (folder / "result.json").write_text(account, encoding="utf-8")
        with self.assertRaisesMessage(ExportError, WHOLE_ACCOUNT):
            run_import(folder, dry_run=True)
        # Cut off and whole-account at once (what happened on 08.12.2026): the account message wins.
        (folder / "result.json").write_text(account[:40], encoding="utf-8")
        with self.assertRaisesMessage(ExportError, WHOLE_ACCOUNT):
            run_import(folder, dry_run=True)

    def test_a_manager_deletes_an_old_file(self):
        job = SatResultImport.objects.create(file=SimpleUploadedFile("old.zip", b"PK old"), original_name="old.zip",
                                             status=SatResultImport.STATUS_FAILED, error="result.json is not valid JSON.")
        name, storage = job.file.name, job.file.storage
        self.assertContains(self.client.get(self.url), "Delete file")
        page = self.client.post(self.url, {"action": "delete_file", "job": job.pk}, follow=True)
        self.assertContains(page, "was deleted from the server")
        job.refresh_from_db()
        self.assertEqual(job.file.name, "")
        self.assertFalse(storage.exists(name))
        page = self.client.post(self.url, {"action": "delete_file", "job": job.pk}, follow=True)
        self.assertContains(page, "There is no file to delete")
        self.assertEqual(self.client.post(self.url, {"action": "delete_file", "job": "x"}).status_code, 404)
        running = SatResultImport.objects.create(file=SimpleUploadedFile("run.zip", b"PK run"), original_name="run.zip",
                                                 status=SatResultImport.STATUS_RUNNING)
        self.client.post(self.url, {"action": "delete_file", "job": running.pk})
        running.refresh_from_db()
        self.assertTrue(running.file)
        running.file.delete(save=False)
        self.client.force_login(User.objects.create_user("student138", password="x"))
        self.assertEqual(self.client.post(self.url, {"action": "delete_file", "job": job.pk}).status_code, 403)
