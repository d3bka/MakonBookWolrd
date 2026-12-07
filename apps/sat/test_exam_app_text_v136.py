"""V136: the exam app shows [[BLANK]], [[U]] and [[EM]] from imported questions as the website does."""
from django.test import SimpleTestCase

from apps.sat import exam_app as app
from apps.sat.models import English_Question
from apps.sat.test_exam_app_v121 import AppBase


class SourceMarkupTests(SimpleTestCase):
    def test_blank_underline_and_italic_become_html(self):
        out = app.source_markup_html("The [[BLANK]] grew, said [[U]]the old man[[/U]] in [[EM]]Walden[[/EM]].")
        self.assertIn('<span class="sat-inline-blank" aria-label="blank" style="display:inline-block;', out)
        self.assertIn("border-bottom:2px solid currentColor", out)  # a visible line even in apps 0.2.0 / 0.2.1
        self.assertIn('<u class="sat-source-underline">the old man</u>', out)
        self.assertIn('<em class="sat-source-emphasis">Walden</em>', out)
        self.assertNotIn("[[", out)

    def test_markers_are_read_like_the_website_reads_them(self):
        out = app.source_markup_html("a [[ blank ]] b c [[u]]d[[/ U]] [[Em]]e[[/em]]")
        self.assertEqual(out.count("sat-inline-blank"), 1)
        self.assertIn('<u class="sat-source-underline">d</u>', out)
        self.assertIn('<em class="sat-source-emphasis">e</em>', out)

    def test_text_with_markers_is_escaped_first(self):
        out = app.source_markup_html('[[BLANK]] <img src=x onerror="alert(1)"> & \\(x<2\\)')
        self.assertNotIn("<img", out)
        self.assertIn("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", out)
        self.assertIn("&amp;", out)
        self.assertIn("\\(x&lt;2\\)", out)  # KaTeX reads the text, so the maths still renders

    def test_text_without_markers_is_left_exactly_as_it_was(self):
        for value in ["<p>Question 1</p>", "\\(\\frac{1}{2}\\)", "[[NOTE]] stays", "", None]:
            self.assertEqual(app.source_markup_html(value), value or "")


class PayloadTests(AppBase):
    def test_the_app_gets_the_blank_as_a_line(self):
        English_Question.objects.filter(test=self.session.test, number=1).update(
            passage="Bees are [[BLANK]] for many crops; see [[EM]]Nature[[/EM]].",
            question="Which choice completes the text?",
            a="[[U]]essential[[/U]]", b="optional", c="harmful", d="rare")
        token = self.token()
        session = self.opened()
        joined = self.api("exam_app_api_join", {"code": session.room_code}, token=token, session=session.pk).json()
        q1 = next(q for q in joined["questions"] if "Bees" in (q["passage"] or ""))
        self.assertIn("sat-inline-blank", q1["passage"])
        self.assertIn('<em class="sat-source-emphasis">Nature</em>', q1["passage"])
        self.assertNotIn("[[", q1["passage"])
        self.assertEqual(q1["choices"][0]["html"], '<u class="sat-source-underline">essential</u>')
        self.assertEqual(q1["choices"][1]["html"], "optional")
        others = [q for q in joined["questions"] if q is not q1]
        self.assertTrue(all(q["question"].startswith("<p>Question ") for q in others))  # untouched
