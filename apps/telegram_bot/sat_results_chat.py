"""V129: the private SAT results chat -> MakonBook. V134: one topic of a forum group.
V137: several topics (one per city), or every topic of the group.

The bot must be an admin of that group. SAT_RESULTS_TELEGRAM_TOPIC_ID in .env lists the topics'
links (in Telegram: right-click the topic → Copy link, e.g. https://t.me/c/1987654321/5), separated
by commas or spaces: each names both the group and the topic, so only score reports from those
topics are read. The group alone (-1001987654321, or https://t.me/c/1987654321) means every topic
of that group, so a new city's topic is read without changing .env.
For every photo, image file or PDF the bot downloads the file, stores it once per message and
queues the reading (apps.sat_results.tasks). An edited post (new caption or picture) is read again.
Messages in any other chat or topic never reach these handlers.
V138: the bot remembers every topic and its name (a city; "… DTM" topics hold university admissions,
whose photos and text cards are kept for their own reader). Managers can rename a city or mark a
topic "not read" on the Cities page.
"""
from __future__ import annotations

import io
import logging
import re

from aiogram import Bot, Dispatcher, types
from asgiref.sync import sync_to_async
from django.conf import settings

logger = logging.getLogger(__name__)

GENERAL_TOPIC = 1  # the "General" topic: its messages carry no thread id, its link ends with /1


def _parse_target(item):
    """One link → (chat_id, topic_id), (chat_id, None) for the whole group, or None.

    https://t.me/c/1987654321/5 (also a message link inside the topic, …/5/120),
    "-1001987654321/5", and for the whole group https://t.me/c/1987654321 or "-1001987654321"."""
    linked = "t.me/c/" in item
    if linked:
        item = item.split("t.me/c/", 1)[1]
    parts = [part for part in item.split("?", 1)[0].split("/") if part]
    if not parts or not parts[0].lstrip("-").isdigit():
        return None
    chat = parts[0]
    if not linked and not chat.startswith("-"):
        return None  # a bare number could be anything
    chat_id = int(chat) if chat.startswith("-") else int(f"-100{chat}")
    if len(parts) == 1:
        return chat_id, None
    return (chat_id, int(parts[1])) if parts[1].isdigit() else None


def results_topics():
    """{chat_id: frozenset of topic ids, or None for every topic} from SAT_RESULTS_TELEGRAM_TOPIC_ID."""
    value = str(getattr(settings, "SAT_RESULTS_TELEGRAM_TOPIC_ID", "") or "")
    targets = {}
    for item in re.split(r"[\s,;]+", value.strip()):
        if not item:
            continue
        target = _parse_target(item)
        if target is None:
            logger.warning("SAT results: %r is not a topic link (https://t.me/c/…/…) and is skipped.", item[:80])
            continue
        chat_id, topic = target
        if topic is None or targets.get(chat_id, set()) is None:
            targets[chat_id] = None  # the whole group
        else:
            targets.setdefault(chat_id, set()).add(topic)
    return {chat: (None if topics is None else frozenset(topics)) for chat, topics in targets.items()}


def message_topic(message) -> int:
    """The topic a group message belongs to (General when it is not in a topic)."""
    if getattr(message, "is_topic_message", None) and getattr(message, "message_thread_id", None):
        return int(message.message_thread_id)
    return GENERAL_TOPIC


def _picture(message: types.Message):
    """(file_id, file_unique_id, filename) of the photo, image document or PDF, else None."""
    if message.photo:
        best = message.photo[-1]
        return best.file_id, best.file_unique_id, "report.jpg"
    document = message.document
    if document and (document.mime_type or "").startswith("image/"):
        return document.file_id, document.file_unique_id, document.file_name or "report.jpg"
    if document and ((document.mime_type or "") == "application/pdf" or (document.file_name or "").lower().endswith(".pdf")):
        return document.file_id, document.file_unique_id, document.file_name or "report.pdf"
    return None


def topic_name(message) -> str:
    """V138: a topic's name, from the service message that created or renamed it (or the one a post replies to)."""
    for holder in (message, getattr(message, "reply_to_message", None)):
        if holder is None:
            continue
        for attribute in ("forum_topic_created", "forum_topic_edited"):
            name = getattr(getattr(holder, attribute, None), "name", None)
            if name:
                return str(name)
    return ""


def _topic_kind(chat_id, topic_id, name):
    """V138: remember the topic (and its name); what it holds: sat, dtm or skip."""
    from apps.sat_results.pipeline import remember_topic

    return remember_topic(chat_id, topic_id, name).effective_kind


def _store_and_queue(**kwargs):
    from apps.sat_results.models import SatResultPost
    from apps.sat_results.pipeline import receive_post
    from apps.sat_results.tasks import process_sat_result_post

    post, needs_processing = receive_post(**kwargs)
    if needs_processing and post.kind == SatResultPost.KIND_SAT:  # admissions (DTM) have their own reader
        process_sat_result_post.delay(post.pk)
    return post.pk


async def handle_results_post(message: types.Message, bot: Bot):
    topic_id = message_topic(message)
    kind = await sync_to_async(_topic_kind)(message.chat.id, topic_id, topic_name(message))
    if kind == "skip":
        return
    picture = _picture(message)
    text = message.caption or message.text or ""
    if picture is None and not (kind == "dtm" and text.strip()):
        return  # a DTM topic also keeps text-only admission cards
    image_bytes, filename, file_unique_id = None, "report.jpg", ""
    if picture is not None:
        file_id, file_unique_id, filename = picture
        buffer = io.BytesIO()
        try:
            await bot.download(file_id, destination=buffer)
        except Exception:  # noqa: BLE001 - one bad download must not stop the bot
            logger.exception("SAT results: could not download a photo from message %s", message.message_id)
            return
        image_bytes = buffer.getvalue()
    await sync_to_async(_store_and_queue)(
        chat_id=message.chat.id, message_id=message.message_id, image_bytes=image_bytes, filename=filename,
        caption=text, posted_at=message.date, file_unique_id=file_unique_id, topic_id=topic_id, kind=kind,
    )


def register(dp: Dispatcher):
    targets = results_topics()
    if not targets:
        return False

    def in_results_topic(message: types.Message) -> bool:
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        if chat_id not in targets:
            return False
        topics = targets[chat_id]
        return topics is None or message_topic(message) in topics

    for observer in (dp.message, dp.edited_message):
        observer.register(handle_results_post, in_results_topic)
    for chat_id, topics in targets.items():
        which = "every topic" if topics is None else "topics " + ", ".join(str(t) for t in sorted(topics))
        logger.info("SAT results: chat %s, %s connected.", chat_id, which)
    return True
