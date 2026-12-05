"""V126–V127: translation helpers for the student cabinet.

* ``{{ notice.title|notice_text }}`` — older English notices in the active language.
* ``{{ assignment.get_assignment_type_display|tr }}`` — a label that comes from Python (model
  choices, calendar kinds, quest titles) translated when the catalogue has it, unchanged otherwise.
* ``{% mb_js_catalog %}`` — the strings our scripts write themselves, as ``window.MB_T``; scripts
  call ``window.mbT('Closed')`` and fall back to English.
"""
import json

from django import template
from django.utils.safestring import mark_safe
from django.utils.translation import get_language, gettext

from apps.base.i18n import localize_notice

register = template.Library()

# Strings written by static/assets/js/* on cabinet pages (V127).
JS_STRINGS = (
    "Closed", "Copied", "Copy",
    "Correct", "Not quite", "Correct answer: ", "Choose or type an answer first.",
    "Check failed", "Could not check this answer. Try again.",
    "Hidden", "Visible", "Drag to reorder, or use the arrows", "Move up", "Move down",
    "Your SAT exam date",
    "Memory Layers", "Animated Immersion", "Word Bounce", "Meaning Match",
    "Turn off", "Turn on notifications",
    "On iPhone, first add MakonBook to the Home Screen, then turn notifications on there.",
    "This browser cannot show notifications.",
    "Notifications are blocked for MakonBook in the browser settings.",
    "Notifications are on for this device.", "Notifications are off on this device.",
    "Could not turn notifications on. Try again.", "Notifications are not available here.",
    "FRIEND CHALLENGE", "REMATCH REQUEST",
    # the SAT goal dialog (goal-onboarding-v62.js); {name} parts are filled in by the script
    "Other university", "Choose your university", "Choose a date", "Student", "Step {n}", "Step {a} of {b}",
    "Target {score}, dream university {university}, and {days} days to prepare. Your first practice test will show your real starting score.",
    "Your SAT plan is ready", "Finish setup →", "Continue →", "Target score", "Dream university", "SAT exam date",
    "The SAT score you are working towards. Your dashboard progress is measured against it.",
    "Choose from the QS World University Rankings list, or enter a university that is not listed.",
    "Pick an official SAT date. Your countdown and weekly plan follow it.",
    "Enter your first and last name (at least 2 letters each).", "Saving…", "Could not save your name. Try again.",
    "Network error. Check your connection and try again.", "Choose a SAT score from 400 to 1600, in steps of 10.",
    "Choose a university from the catalogue.", "Enter the {field}.", "university name", "country", "SAT reference score",
    "Your target must be at least the university SAT reference ({sat}).", "Choose an official SAT administration date.",
    "Choose 15–360 study minutes and 1–7 days per week.", "Please save your name first.", "Please review this step.",
    "Whole world", "USA", "UK", "Europe", "Asia", "Oceania", "Americas", "Middle East & Central Asia", "Africa",
    "{a} of {b} shown", "My university is not listed", "Enter it manually",
    "No matching universities. Try another country or name.", "Average SAT (verified): ",
    "Map marker: approximate city location, not the exact campus", "{n} days to prepare", "provisional date", "provisional",
    "The next SAT dates have not been announced yet. You can save your plan now and add the date later.",
    "University globe: drag to rotate. Select a marker or choose a university from the list.",
    # homework hero label (student-homework-v554.js)
    "submitted", "to do",
    # the corner Mako (mascot-v70.js)
    "Hehe, that tickles!", "Ready for a quick practice set?", "Small steps, big score.", "Bilim — kuch! Knowledge is power.",
    "One more question? I believe in you.", "Water, a stretch, then one more module?", "Your future self says thanks.",
    "Mistakes are just answers in disguise.", "Focus mode: on. Snacks: later.", "Aww. I like studying with you.",
    "Best study buddy ever.", "You make this panda proud.", "Hey! Stop poking me!", "Okay, okay — too many pokes!",
    "Grr. I am a serious panda.", "…fine. Friends again?", "Hmph. Apology accepted.", "Let’s get back to studying.",
    "Psst… still there?", "I counted every pixel twice.", "Bamboo break is over, right?",
    "Zzz… wake me up for the next question…", "Just resting my eyes…", "Oh! I’m awake, I’m awake!", "Huh? Yes! Studying!",
    "Back already? Great!", "Welcome back!", "There you are! Shall we continue?", "Missed you. Let’s go!",
    "Ooh, dark mode. Very night-owl.", "Lights off — focus on.", "Bright and clear. Nice!", "Light mode — fresh start.",
    "Done! Nicely handled.", "Saved. You’re on a roll!", "That worked. 🎉", "Hmm, something went wrong. Let’s try again.",
    "Oops — check that once more?", "Uh-oh, the internet just left.", "We’re offline. I’ll wait here.", "We’re back online!",
    "Internet’s back. Phew!", "Bahor keldi! Spring is the best time to grow.", "Yoz! Stay cool, stay curious.",
    "Kuz — the season of harvest. Let’s harvest some points.", "Qish! Warm tea, warm brain.",
    "{holiday} {who}let’s make it a great day.", "Late study session{who}? Don’t forget to sleep — rest helps memory.",
    "Xayrli tong{who}! Fresh mind, fresh start.", "Assalomu alaykum{who}! Ready to learn something new?",
    "Xayrli kech{who}! A short session still counts.", "Show Mako the panda", "Mako the panda. Press to say hi.",
)


@register.filter
def notice_text(value):
    return localize_notice(value)


@register.filter
def tr(value):
    text = "" if value is None else str(value)
    return gettext(text) if text else ""  # gettext("") would return the catalogue header


@register.simple_tag
def mb_js_catalog():
    language = (get_language() or "en")[:2]
    catalog = {} if language == "en" else {s: gettext(s) for s in JS_STRINGS if gettext(s) != s}
    data = json.dumps(catalog, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return mark_safe(
        "<script>window.MB_T=" + data + ";window.mbT=function(s){return (window.MB_T&&window.MB_T[s])||s;};</script>"
    )
