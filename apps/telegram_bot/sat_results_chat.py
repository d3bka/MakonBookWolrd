"""V129: the private SAT results chat -> MakonBook. V134: one topic of a forum group.

The bot must be an admin of that group. SAT_RESULTS_TELEGRAM_TOPIC_ID in .env is the topic's link
(in Telegram: right-click the topic → Copy link, e.g. https://t.me/c/1987654321/5): it names both
the group and the topic, so only score reports from that topic are read.
For every photo, image file or PDF the bot downloads the file, stores it once per message and
queues the reading (apps.sat_results.tasks). An edited post (new caption or picture) is read again.
Messages in any other chat or topic never reach these handlers.
"""
from __future__ import annotations

import io
import logging

from aiogram import Bot, Dispatcher, F, types
from asgiref.sync import sync_to_async
from django.conf import settings

logger = logging.getLogger(__name__)

GENERAL_TOPIC = 1  # the "General" topic: its messages carry no thread id, its link ends with /1


def results_topic():
    """(chat_id, topic_id) from SAT_RESULTS_TELEGRAM_TOPIC_ID, else None.

    Accepts the topic link https://t.me/c/1987654321/5 (also a message link inside the topic,
    …/5/120) or "-1001987654321/5"."""
    value = str(getattr(settings, "SAT_RESULTS_TELEGRAM_TOPIC_ID", "") or "").strip()
    if "t.me/c/" in value:
        value = value.split("t.me/c/", 1)[1]
    parts = [part for part in value.split("?", 1)[0].split("/") if part]
    if len(parts) < 2:
        return None
    chat, topic = parts[0], parts[1]
    if not chat.lstrip("-").isdigit() or not topic.isdigit():
        return None
    chat_id = int(chat) if chat.startswith("-") else int(f"-100{chat}")
    return chat_id, int(topic)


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


def _store_and_queue(**kwargs):
    from apps.sat_results.pipeline import receive_post
    from apps.sat_results.tasks import process_sat_result_post

    post, needs_processing = receive_post(**kwargs)
    if needs_processing:
        process_sat_result_post.delay(post.pk)
    return post.pk


async def handle_results_post(message: types.Message, bot: Bot):
    picture = _picture(message)
    if picture is None:
        return
    file_id, file_unique_id, filename = picture
    buffer = io.BytesIO()
    try:
        await bot.download(file_id, destination=buffer)
    except Exception:  # noqa: BLE001 - one bad download must not stop the bot
        logger.exception("SAT results: could not download a photo from message %s", message.message_id)
        return
    await sync_to_async(_store_and_queue)(
        chat_id=message.chat.id, message_id=message.message_id, image_bytes=buffer.getvalue(), filename=filename,
        caption=message.caption or "", posted_at=message.date, file_unique_id=file_unique_id,
    )


def register(dp: Dispatcher):
    target = results_topic()
    if target is None:
        return False
    chat_id, topic_id = target
    in_chat = F.chat.id == chat_id

    def in_topic(message: types.Message) -> bool:
        return message_topic(message) == topic_id

    for observer in (dp.message, dp.edited_message):
        observer.register(handle_results_post, in_chat, in_topic)
    logger.info("SAT results: chat %s, topic %s is connected.", chat_id, topic_id)
    return True
