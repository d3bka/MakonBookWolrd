"""V132: old score reports from a Telegram Desktop export of the results chat.

Telegram Desktop -> chat -> ⋮ -> Export chat history, "Photos" on, format "Machine-readable JSON"
gives a folder with result.json and photos/. A ZIP of that folder (or the folder itself) goes
through the same pipeline as live posts:

* the message id keeps it idempotent: a photo the bot already received, or a second export
  covering the same days, is never stored twice;
* channels and supergroups are numbered without "-100" in the export; it is added back so the ids
  match what the bot sees;
* imported photos never notify managers one by one (the daily reminder still counts what is left).
"""
from __future__ import annotations

import json
import posixpath
import re
import zipfile
from datetime import datetime, timezone as dt_timezone
from pathlib import Path

from django.utils import timezone

from .models import SatResultPost
from .pipeline import receive_post

IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
REPORT_TYPES = IMAGE_TYPES | {"application/pdf"}  # V134: score reports sent as PDF files
_CHANNEL_TYPES = {"private_channel", "public_channel", "private_supergroup", "public_supergroup"}


class ExportError(ValueError):
    pass


# V138.1: Settings -> Export Telegram data gives the whole account (every private chat) in one
# result.json whose first key is one of these; a single chat's export starts with "name" or "id".
_ACCOUNT_KEYS = {"about", "personal_information", "profile_pictures", "contacts", "frequent_contacts",
                 "sessions", "web_sessions", "other_data", "chats", "left_chats", "stories"}
WHOLE_ACCOUNT = ("This is an export of the whole Telegram account (Settings → Export Telegram data) with every "
                 "private chat. Open the results group → ⋮ → Export chat history and upload only that.")
CUT_OFF = ("result.json is cut off: the export did not finish. Export again and zip the folder only after "
           "Telegram says the export is done.")


def export_problem(head):
    """V138.1: why the start of a result.json is not one chat's export, in plain words ("" if it is)."""
    match = re.match(rb'\s*\{\s*"([a-z_]+)"\s*:', head or b"")
    if match and match.group(1).decode() in _ACCOUNT_KEYS:
        return WHOLE_ACCOUNT
    return ""


class _Source:
    """result.json and the files next to it, from a folder or a ZIP."""

    def __init__(self, path):
        self.path = Path(path)
        self.zip = None
        if self.path.is_file() and zipfile.is_zipfile(self.path):
            self.zip = zipfile.ZipFile(self.path)
            names = [n for n in self.zip.namelist() if posixpath.basename(n) == "result.json"]
            if not names:
                raise ExportError("The ZIP has no result.json: export the chat as “Machine-readable JSON”.")
            self.root = posixpath.dirname(sorted(names, key=len)[0])
        elif self.path.is_dir():
            if not (self.path / "result.json").exists():
                raise ExportError("The folder has no result.json.")
            self.root = ""
        else:
            raise ExportError("Give a Telegram export folder or a ZIP of it.")

    def read(self, relative):
        relative = str(relative).replace("\\", "/").lstrip("/")
        if ".." in relative.split("/"):
            raise ExportError("Unsafe path in the export.")
        if self.zip is not None:
            name = posixpath.join(self.root, relative) if self.root else relative
            try:
                return self.zip.read(name)
            except KeyError:
                return None
        file = self.path / relative
        return file.read_bytes() if file.is_file() else None

    def close(self):
        if self.zip is not None:
            self.zip.close()


def _chat_id(data):
    raw = int(data.get("id") or 0)
    kind = str(data.get("type") or "")
    if raw > 0 and kind in _CHANNEL_TYPES:
        return int(f"-100{raw}")
    if raw > 0 and kind == "private_group":
        return -raw
    return raw


def _text(value):
    if isinstance(value, list):
        return "".join(part if isinstance(part, str) else str(part.get("text", "")) for part in value)
    return str(value or "")


def _posted_at(message):
    if message.get("date_unixtime"):
        return datetime.fromtimestamp(int(message["date_unixtime"]), tz=dt_timezone.utc)
    try:
        return timezone.make_aware(datetime.fromisoformat(message["date"]))
    except (KeyError, ValueError):
        return None


def _picture_path(message):
    if message.get("photo"):
        return message["photo"]
    if message.get("file") and str(message.get("mime_type", "")).lower() in REPORT_TYPES:
        return message["file"]
    return None


GENERAL_TOPIC = 1


class _Topics:
    """V138: which forum topic each exported message is in.

    A topic is born with a service message ("action": "topic_created", "title": …) whose id is the topic's
    id; a post in the topic replies to that message (or to a message that is in the topic). Anything
    else is in General (1). Names are remembered like the bot does, so results get their city."""

    def __init__(self, chat_id, dry_run):
        self.chat_id, self.dry_run = chat_id, dry_run
        self.of_message, self.kinds = {}, {}

    def see(self, message):
        message_id = int(message.get("id") or 0)
        action = str(message.get("action") or "")
        if message.get("type") == "service" and action == "topic_created":
            self.of_message[message_id] = message_id
            self.remember(message_id, message.get("title") or "")
            return message_id
        reply = message.get("reply_to_message_id")
        topic = self.of_message.get(int(reply), GENERAL_TOPIC) if reply else GENERAL_TOPIC
        self.of_message[message_id] = topic
        if message.get("type") == "service" and action in ("topic_edit", "topic_edited"):
            self.remember(topic, message.get("new_title") or message.get("title") or "")
        return topic

    def remember(self, topic_id, name):
        from .models import SatResultTopic, topic_kind
        from .pipeline import remember_topic

        if not self.dry_run:
            self.kinds[topic_id] = remember_topic(self.chat_id, topic_id, str(name or "")).effective_kind
            return
        known = SatResultTopic.objects.filter(chat_id=self.chat_id, topic_id=topic_id).first()  # a dry run writes nothing
        if known is not None and (known.kind or not name):
            self.kinds[topic_id] = known.kind or known.effective_kind
        else:
            self.kinds[topic_id] = topic_kind(name)

    def kind(self, topic_id):
        if topic_id not in self.kinds:
            self.remember(topic_id, "")
        return self.kinds[topic_id]


def run_import(path, *, dry_run=False, queue=True, interval=2, chat_id=None, on_progress=None):
    """Returns counts: photos, new, already, missing (photo not in the export), other (not a photo),
    V138: dtm (university-admission posts kept for their reader), skipped (topics marked "not read")."""
    from .tasks import process_sat_result_post

    source = _Source(path)
    try:
        raw = source.read("result.json")
        problem = export_problem(raw[:4096] if raw else b"")
        if problem:
            raise ExportError(problem)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError as exc:
            if raw and not raw.rstrip().endswith(b"}"):
                raise ExportError(CUT_OFF) from exc
            raise ExportError("result.json is not valid JSON.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            raise ExportError("result.json has no messages.")
        chat = chat_id or _chat_id(data)
        counts = {"chat_id": chat, "chat_name": str(data.get("name") or "")[:120], "photos": 0, "new": 0,
                  "already": 0, "missing": 0, "other": 0, "dtm": 0, "skipped": 0}
        known = set(SatResultPost.objects.filter(chat_id=chat).values_list("message_id", flat=True))
        topics = _Topics(chat, dry_run)
        queued = 0
        for message in data["messages"]:
            topic = topics.see(message)
            if message.get("type") != "message":
                continue
            relative = _picture_path(message)
            text = _text(message.get("text"))
            kind = topics.kind(topic)
            if kind == "skip":
                counts["skipped"] += 1
                continue
            if not relative and not (kind == SatResultPost.KIND_DTM and text.strip()):
                counts["other"] += 1
                continue
            counts["dtm" if kind == SatResultPost.KIND_DTM else "photos"] += 1
            if int(message["id"]) in known:
                counts["already"] += 1
                if not dry_run:  # posted before V138: now its topic (and so its city) is known
                    SatResultPost.objects.filter(chat_id=chat, message_id=int(message["id"]), topic_id=None).update(topic_id=topic)
                continue
            content = None
            if relative:
                content = None if str(relative).startswith("(File not included") else source.read(relative)
                if not content:
                    counts["missing"] += 1
                    continue
            counts["new"] += 1
            if dry_run:
                continue
            post, needs = receive_post(
                chat_id=chat, message_id=int(message["id"]), image_bytes=content,
                filename=posixpath.basename(str(relative or "card.txt")), caption=text,
                posted_at=_posted_at(message), source="export", topic_id=topic, kind=kind,
            )
            known.add(post.message_id)
            if kind == SatResultPost.KIND_DTM:
                continue  # kept for the admissions reader (V139), not read as an SAT report
            if needs and queue:
                process_sat_result_post.apply_async(args=[post.pk], countdown=queued * interval)
                queued += 1
            if on_progress and counts["new"] % 25 == 0:
                on_progress(counts)
        if not dry_run:
            from .pipeline import fill_cities

            counts["cities_filled"] = fill_cities(chat)
        return counts
    finally:
        source.close()
