"""V129: the private SAT results chat (a channel or a group) -> MakonBook.

The bot must be an admin of that chat; SAT_RESULTS_TELEGRAM_CHAT_ID in .env names it.
For every photo, image file or PDF (V134) the bot downloads the file, stores it once per message and
queues the reading (apps.sat_results.tasks). An edited post (new caption or picture) is read again.
Messages in any other chat never reach these handlers.
"""
from __future__ import annotations

import io
import logging

from aiogram import Bot, Dispatcher, F, types
from asgiref.sync import sync_to_async
from django.conf import settings

logger = logging.getLogger(__name__)


def results_chat_id():
    value = str(getattr(settings, "SAT_RESULTS_TELEGRAM_CHAT_ID", "") or "").strip()
    try:
        return int(value) if value else None
    except ValueError:
        return None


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
    chat_id = results_chat_id()
    if chat_id is None:
        return False
    in_chat = F.chat.id == chat_id
    for observer in (dp.channel_post, dp.edited_channel_post, dp.message, dp.edited_message):
        observer.register(handle_results_post, in_chat)
    logger.info("SAT results chat %s is connected.", chat_id)
    return True
