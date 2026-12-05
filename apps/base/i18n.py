"""V126: interface language — English (default), Russian and Uzbek (Latin).

* The language is the student's choice in Settings (UserProfile.language); nothing is guessed
  from the browser. Pages not translated yet simply stay in English.
* Notices created by older code are English f-strings ("New unit: Algebra 1"). They are
  translated when shown or pushed, by the patterns below, so old notices are translated too.
"""
from __future__ import annotations

import re
from contextlib import contextmanager

from django.utils import translation

LANGUAGES = (("en", "English"), ("ru", "Русский"), ("uz", "Oʻzbekcha"))
CODES = {code for code, _ in LANGUAGES}


def user_language(user):
    profile = getattr(user, "profile", None) if getattr(user, "is_authenticated", True) else None
    code = getattr(profile, "language", "") or ""
    return code if code in CODES else "en"


@contextmanager
def override_for(user):
    """Render text (notices, e-mails, pushes) in this user's language."""
    with translation.override(user_language(user)):
        yield


# (pattern, {"ru": template, "uz": template}); \1, \2 … are the dynamic parts.
NOTICE_PATTERNS = [
    (r"^New unit: (.+)$", {"ru": r"Новый юнит: \1", "uz": r"Yangi boʻlim: \1"}),
    (r"^Unit published: (.+)$", {"ru": r"Юнит опубликован: \1", "uz": r"Boʻlim eʼlon qilindi: \1"}),
    (r"^Unit updated: (.+)$", {"ru": r"Юнит обновлён: \1", "uz": r"Boʻlim yangilandi: \1"}),
    (r"^Material published: (.+)$", {"ru": r"Материал опубликован: \1", "uz": r"Material eʼlon qilindi: \1"}),
    (r"^New material: (.+)$", {"ru": r"Новый материал: \1", "uz": r"Yangi material: \1"}),
    (r"^Material updated: (.+)$", {"ru": r"Материал обновлён: \1", "uz": r"Material yangilandi: \1"}),
    (r"^New homework: (.+)$", {"ru": r"Новое ДЗ: \1", "uz": r"Yangi uy vazifasi: \1"}),
    (r"^Homework updated: (.+)$", {"ru": r"ДЗ обновлено: \1", "uz": r"Uy vazifasi yangilandi: \1"}),
    (r"^(.+): partly done$", {"ru": r"\1: сделано частично", "uz": r"\1: qisman bajarildi"}),
    (r"^(.+): not done$", {"ru": r"\1: не сделано", "uz": r"\1: bajarilmadi"}),
    (r"^(.+): done$", {"ru": r"\1: сделано", "uz": r"\1: bajarildi"}),
    (r"^AP access updated: (.+)$", {"ru": r"Доступ к AP обновлён: \1", "uz": r"AP ruxsati yangilandi: \1"}),
    (r"^Practice test access updated: (.+)$", {"ru": r"Доступ к тестам обновлён: \1", "uz": r"Testlarga ruxsat yangilandi: \1"}),
    (r"^Access updated: (.+)$", {"ru": r"Доступ обновлён: \1", "uz": r"Ruxsat yangilandi: \1"}),
    (r"^Removed from (.+)$", {"ru": r"Вы больше не в классе \1", "uz": r"Siz \1 sinfidan chiqarildingiz"}),
    (r"^You joined (.+)$", {"ru": r"Вы в классе \1", "uz": r"Siz \1 sinfiga qoʻshildingiz"}),
    (r"^Request update: (.+)$", {"ru": r"Ответ на заявку: \1", "uz": r"Soʻrovga javob: \1"}),
    (r"^Support lesson scheduled: (.+)$", {"ru": r"Занятие с ментором назначено: \1", "uz": r"Mentor darsi belgilandi: \1"}),
    (r"^Support booking cancelled by student$", {"ru": "Ученик отменил занятие", "uz": "Oʻquvchi darsni bekor qildi"}),
    (r"^New assessment: (.+)$", {"ru": r"Новая оценка: \1", "uz": r"Yangi baho: \1"}),
    (r"^Your teacher saved a new classroom assessment\. Mean: ([\d.]+)/10\.$",
     {"ru": r"Учитель поставил новую оценку. Средний балл: \1/10.", "uz": r"Oʻqituvchi yangi baho qoʻydi. Oʻrtacha: \1/10."}),
    (r"^(.+) challenged you to a duel$", {"ru": r"\1 вызывает вас на дуэль", "uz": r"\1 sizni duelga chaqirdi"}),
    (r"^Rematch challenge from (.+)$", {"ru": r"\1 предлагает реванш", "uz": r"\1 qayta oʻyinga chaqirdi"}),
    (r"^(.+): request for more attempts was rejected$",
     {"ru": r"\1: запрос дополнительных попыток отклонён", "uz": r"\1: qoʻshimcha urinish soʻrovi rad etildi"}),
    (r"^(.+): \+(\d+) attempts? from (.+)$", {"ru": r"\1: +\2 попыт. от \3", "uz": r"\1: \3 dan +\2 urinish"}),
    # Mid/Final exams (V117–V120)
    (r"^Results are out: (.+)$", {"ru": r"Результаты вышли: \1", "uz": r"Natijalar eʼlon qilindi: \1"}),
    (r"^Result corrected: (.+)$", {"ru": r"Результат исправлен: \1", "uz": r"Natija tuzatildi: \1"}),
    (r"^Your score: (\d+)% \(about (\d+) on the SAT scale\)\.$",
     {"ru": r"Ваш балл: \1% (примерно \2 по шкале SAT).", "uz": r"Ballingiz: \1% (SAT shkalasida taxminan \2)."}),
    (r"^Exam tomorrow: (.+)$", {"ru": r"Экзамен завтра: \1", "uz": r"Imtihon ertaga: \1"}),
    (r"^Exam today: (.+)$", {"ru": r"Экзамен сегодня: \1", "uz": r"Imtihon bugun: \1"}),
    (r"^Exam in an hour: (.+)$", {"ru": r"Экзамен через час: \1", "uz": r"Imtihon bir soatdan keyin: \1"}),
    (r"^(.+) tomorrow: (\d\d\.\d\d) at (\d\d:\d\d)(.*), (\d+) min\.$",
     {"ru": r"\1 завтра: \2 в \3\4, \5 мин.", "uz": r"\1 ertaga: \2, soat \3\4, \5 daqiqa."}),
    (r"^(.+) today: (\d\d\.\d\d) at (\d\d:\d\d)(.*), (\d+) min\.$",
     {"ru": r"\1 сегодня: \2 в \3\4, \5 мин.", "uz": r"\1 bugun: \2, soat \3\4, \5 daqiqa."}),
    (r"^(.+) in an hour: (\d\d\.\d\d) at (\d\d:\d\d)(.*), (\d+) min\.$",
     {"ru": r"\1 через час: \2 в \3\4, \5 мин.", "uz": r"\1 bir soatdan keyin: \2, soat \3\4, \5 daqiqa."}),
    (r"^Re-check answered: (.+)$", {"ru": r"Ответ на перепроверку: \1", "uz": r"Qayta tekshiruv javobi: \1"}),
    (r"^Your score was changed\. (.*)$", {"ru": r"Ваш балл изменён. \1", "uz": r"Ballingiz oʻzgartirildi. \1"}),
    (r"^Your score stays the same\. (.*)$", {"ru": r"Балл остаётся прежним. \1", "uz": r"Ball oʻzgarmadi. \1"}),
    # SAT results for managers (V130)
    (r"^SAT result to check: photo #(\d+)$", {"ru": r"Проверьте результат SAT: фото №\1", "uz": r"SAT natijasini tekshiring: \1-rasm"}),
    (r"^SAT result to check: (.+)$", {"ru": r"Проверьте результат SAT: \1", "uz": r"SAT natijasini tekshiring: \1"}),
    (r"^(\d+) SAT results are not finished$", {"ru": r"Незаконченных результатов SAT: \1", "uz": r"Tugallanmagan SAT natijalari: \1"}),
    (r"^Please finish or correct it\.$", {"ru": "Пожалуйста, закончите или исправьте.", "uz": "Iltimos, yakunlang yoki tuzating."}),
    (r"^Please finish or correct them\.$", {"ru": "Пожалуйста, закончите или исправьте их.", "uz": "Iltimos, ularni yakunlang yoki tuzating."}),
]
_COMPILED = [(re.compile(pattern), targets) for pattern, targets in NOTICE_PATTERNS]


def localize_notice(text, language=None):
    """A notice title or message in ``language`` (the active one by default)."""
    text = str(text or "")
    language = (language or translation.get_language() or "en")[:2]
    if language not in ("ru", "uz") or not text:
        return text
    for pattern, targets in _COMPILED:
        if pattern.match(text):
            return pattern.sub(targets[language], text)
    return text
