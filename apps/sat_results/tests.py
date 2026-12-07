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
        post, needs = receive_post(chat_id=-100, message_id=message_id, image_bytes=PNG, filename="r.png", caption=caption)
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
        self.assertEqual((psat.status, psat.result), ("unreadable", None))
        photo = self.run_post(self.post(3), {"is_score_report": False})
        self.assertEqual(photo.status, "unreadable")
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
        self.run_post(self.post(3), {"is_score_report": False})
        self.assertIn("SAT result to check: photo #3", self.notices())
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
