"""V138: "the wall" — the best SAT results of a month as one picture for the website or Telegram.

1080 × 1350 (a portrait post), up to 10 results in one column or 20 in two. Fonts are the DejaVu
files already in the project (they have Cyrillic and Uzbek letters). Nothing is sent anywhere: the
manager downloads the PNG and posts it.
"""
from __future__ import annotations

import io
from pathlib import Path

from django.conf import settings

WIDTH, HEIGHT = 1080, 1350
FONTS = Path(settings.BASE_DIR) / "apps" / "sat" / "libs" / "certificate" / "ttf"
TOP, BOTTOM = (34, 14, 74), (116, 56, 218)     # the MakonBook purple, dark to light
GOLD, WHITE, SOFT = (250, 204, 21), (255, 255, 255), (221, 214, 254)

MONTHS = {
    "en": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"],
    "ru": ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
           "Ноябрь", "Декабрь"],
    "uz": ["Yanvar", "Fevral", "Mart", "Aprel", "May", "Iyun", "Iyul", "Avgust", "Sentabr", "Oktabr", "Noyabr",
           "Dekabr"],
}
TEXT = {
    "en": {"title": "SAT results", "students_1500": "{n} students scored 1500+", "math": "Math", "rw": "R&W",
           "total": "Total", "best_math": "Best Math scores", "best_rw": "Best Reading & Writing scores"},
    "ru": {"title": "Результаты SAT", "students_1500": "Учеников с 1500+: {n}", "math": "Math", "rw": "R&W",
           "total": "Total", "best_math": "Лучшие баллы по Math", "best_rw": "Лучшие баллы по Reading & Writing"},
    "uz": {"title": "SAT natijalari", "students_1500": "1500+ olgan o'quvchilar: {n}", "math": "Math", "rw": "R&W",
           "total": "Total", "best_math": "Eng yaxshi Math ballari", "best_rw": "Eng yaxshi Reading & Writing ballari"},
}
LANGUAGES = {"en": "English", "ru": "Русский", "uz": "O'zbek"}


def _font(size, bold=False):
    from PIL import ImageFont

    return ImageFont.truetype(str(FONTS / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")), size)


def _fit(draw, text, font, width):
    """The text, shortened with … when it is wider than width."""
    text = str(text or "")
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _fit_size(draw, text, sizes, width):
    """(font, text): the largest bold size that fits; the smallest one shortened with … if none does."""
    for size in sizes:
        font = _font(size, bold=True)
        if draw.textlength(str(text or ""), font=font) <= width:
            return font, str(text or "")
    font = _font(sizes[-1], bold=True)
    return font, _fit(draw, text, font, width)


def _background():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (WIDTH, HEIGHT), TOP)
    draw = ImageDraw.Draw(image)
    for y in range(HEIGHT):
        t = y / (HEIGHT - 1)
        draw.line([(0, y), (WIDTH, y)], fill=tuple(round(TOP[i] + (BOTTOM[i] - TOP[i]) * t) for i in range(3)))
    return image


def render(rows, *, month, subtitle="", language="en", by="total", count_1500=None):
    """PNG bytes. rows: reports.Row list, best first."""
    from PIL import ImageDraw

    language = language if language in TEXT else "en"
    words = TEXT[language]
    image = _background()
    draw = ImageDraw.Draw(image, "RGBA")

    draw.text((70, 64), "MakonBook", font=_font(34, bold=True), fill=GOLD)
    title = words["title"] if by == "total" else words["best_math" if by == "math" else "best_rw"]
    title_font = _font(64, bold=True)
    draw.text((70, 112), _fit(draw, title, title_font, WIDTH - 140), font=title_font, fill=WHITE)
    when = f"{MONTHS[language][month.month - 1]} {month.year}"
    line = f"{when} · {subtitle}" if subtitle else when
    draw.text((70, 196), _fit(draw, line, _font(34), WIDTH - 140), font=_font(34), fill=SOFT)

    two_columns = len(rows) > 10
    columns = 2 if two_columns else 1
    per_column = max(1, (len(rows) + columns - 1) // columns)
    gap, top, bottom = 14, 270, HEIGHT - 120
    card_h = min(140 if two_columns else 98, (bottom - top - gap * (per_column - 1)) // per_column)
    card_w = (WIDTH - 140 - (columns - 1) * 24) // columns
    big = _font(40 if two_columns else 44, bold=True)
    small = _font(20 if two_columns else 22)

    for index, row in enumerate(rows):
        column, place = divmod(index, per_column)
        x = 70 + column * (card_w + 24)
        y = top + place * (card_h + gap)
        draw.rounded_rectangle((x, y, x + card_w, y + card_h), radius=22, fill=(255, 255, 255, 34),
                               outline=(255, 255, 255, 60), width=2)
        circle = min(card_h - 28, 56 if two_columns else 70)
        cx, cy = x + 14, y + (card_h - circle) / 2
        draw.ellipse((cx, cy, cx + circle, cy + circle), fill=GOLD if index < 3 else (255, 255, 255, 70))
        draw.text((cx + circle / 2, cy + circle / 2), str(index + 1), font=_font(max(18, circle // 2), bold=True),
                  anchor="mm", fill=TOP if index < 3 else WHITE)

        r = row.result
        score_text = str({"math": r.math, "rw": r.reading_writing}.get(by, r.total) or "")
        if by == "total":
            details = f"{words['rw']} {r.reading_writing or '—'} · {words['math']} {r.math or '—'}"
        else:
            details = f"{words['total']} {r.total or '—'}"
        text_x = cx + circle + 16
        right = x + card_w - 18
        if two_columns:
            # Name over the whole card; the score and its sections below it.
            name_font, name = _fit_size(draw, r.student_name, (26, 24, 22, 20), right - text_x)
            draw.text((text_x, y + card_h / 2 - 8), name, font=name_font, anchor="ls", fill=WHITE)
            draw.text((text_x, y + card_h / 2 + 2), score_text, font=big, anchor="lt", fill=GOLD)
            details_x = text_x + draw.textlength(score_text, font=big) + 14
            draw.text((details_x, y + card_h / 2 + 16), _fit(draw, details, small, right - details_x), font=small,
                      anchor="lt", fill=SOFT)
        else:
            draw.text((right, y + card_h / 2), score_text, font=big, anchor="rm", fill=GOLD)
            text_w = right - draw.textlength(score_text, font=big) - 18 - text_x
            name_font, name = _fit_size(draw, r.student_name, (30, 28, 26, 24), text_w)
            draw.text((text_x, y + card_h / 2 - 4), name, font=name_font, anchor="ls", fill=WHITE)
            draw.text((text_x, y + card_h / 2 + 8), _fit(draw, details, small, text_w), font=small, anchor="lt",
                      fill=SOFT)

    if count_1500:
        footer_font = _font(32, bold=True)
        footer = words["students_1500"].format(n=count_1500)
        draw.text((WIDTH / 2, HEIGHT - 70), _fit(draw, footer, footer_font, WIDTH - 140), font=footer_font,
                  anchor="mm", fill=GOLD)
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()
