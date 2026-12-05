"""V127: the student cabinet pages in Russian and Uzbek."""
import datetime
import re

from django import forms
from django.contrib.auth.models import User
from django.template import Context, Template
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from apps.base.models import UserProfile

PAGES = {
    "student_dashboard_root": {"ru": ["Продолжить обучение", "Мои курсы", "Сроки"], "uz": ["Oʻqishni davom ettirish", "Muddatlar"]},
    "student_mistakes_root": {"ru": ["Исправьте свои ошибки.", "Ошибок пока нет."], "uz": ["Xatolaringizni tuzating."]},
    "student_homework_root": {"ru": ["Ваши задания.", "Все классы"], "uz": ["Sizning topshiriqlaringiz."]},
    "student_calendar_root": {"ru": ["Ваша неделя одним взглядом.", "Добавить в телефон"], "uz": ["Haftangiz bir qarashda."]},
    "student_exams_root": {"ru": ["Промежуточные и итоговые экзамены.", "Скоро"], "uz": ["Oraliq va yakuniy imtihonlar."]},
    "student_progress_root": {"ru": ["Ваш учебный прогресс, а не рейтинг учителя.", "Ваш прогноз SAT"], "uz": ["SAT prognozingiz"]},
    "vocabulary_root": {"ru": ["Режимы занятий", "Слои памяти"], "uz": ["Mashgʻulot rejimlari"]},
}


class CabinetLanguageTests(TestCase):
    def setUp(self):
        self.kid = User.objects.create_user("v127_kid", password="x", first_name="Aziz", email="kid@example.com")
        self.client.force_login(self.kid)

    def use(self, code):
        UserProfile.objects.filter(user=self.kid).update(language=code)

    def test_cabinet_pages_in_russian_and_uzbek(self):
        for code in ("ru", "uz"):
            self.use(code)
            for name, expected in PAGES.items():
                page = self.client.get(reverse(name))
                self.assertEqual(page.status_code, 200, (code, name))
                for text in expected.get(code, []):
                    self.assertContains(page, text, msg_prefix=f"{code} {name}")

    def test_english_stays_english(self):
        page = self.client.get(reverse("student_mistakes_root"))
        self.assertContains(page, "Fix what you got wrong.")
        self.assertContains(self.client.get(reverse("student_dashboard_root")), "Welcome back, Aziz")
        self.assertContains(self.client.get(reverse("student_calendar_root")), "Your week at a glance.")

    def test_greeting_and_plurals(self):
        self.use("ru")
        page = self.client.get(reverse("student_dashboard_root")).content.decode()
        self.assertIn("С возвращением, Aziz", page)
        self.assertIn("дней подряд", page)  # 0 days in a row: the "many" form
        self.assertIn("<span>Пн</span>", page)

    def test_scripts_get_their_strings(self):
        self.use("uz")
        page = self.client.get(reverse("student_mistakes_root")).content.decode()
        self.assertIn('window.MB_T={', page)
        self.assertIn('"Closed": "Yopilgan"', page)
        self.use("")
        self.assertIn("window.MB_T={};", self.client.get(reverse("student_mistakes_root")).content.decode())

    def test_numbers_and_date_inputs_are_not_localized(self):
        class GoalForm(forms.Form):
            day = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))

        for code in ("ru", "uz"):
            with translation.override(code):
                html = Template("{{ x }}|{{ d|date:'j E' }}").render(Context({"x": 33.3, "d": datetime.date(2026, 12, 6)}))
                self.assertTrue(html.startswith("33.3|"), html)  # CSS widths and data attributes need a point
                self.assertIn('value="2026-12-06"', str(GoalForm(initial={"day": datetime.date(2026, 12, 6)})["day"]))
            self.assertIn("декабря" if code == "ru" else "Dekabr", html)

    def test_no_style_width_with_a_decimal_comma(self):
        self.use("ru")
        for name in PAGES:
            content = self.client.get(reverse(name)).content.decode()
            self.assertIsNone(re.search(r"width:\s*\d+,\d", content), name)
