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


def run_import(path, *, dry_run=False, queue=True, interval=2, chat_id=None, on_progress=None):
    """Returns counts: photos, new, already, missing (photo not in the export), other (not a photo)."""
    from .tasks import process_sat_result_post

    source = _Source(path)
    try:
        raw = source.read("result.json")
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError as exc:
            raise ExportError("result.json is not valid JSON.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            raise ExportError("result.json has no messages.")
        chat = chat_id or _chat_id(data)
        counts = {"chat_id": chat, "chat_name": str(data.get("name") or "")[:120], "photos": 0, "new": 0,
                  "already": 0, "missing": 0, "other": 0}
        known = set(SatResultPost.objects.filter(chat_id=chat).values_list("message_id", flat=True))
        queued = 0
        for message in data["messages"]:
            if message.get("type") != "message":
                continue
            relative = _picture_path(message)
            if not relative:
                counts["other"] += 1
                continue
            counts["photos"] += 1
            if int(message["id"]) in known:
                counts["already"] += 1
                continue
            content = None if str(relative).startswith("(File not included") else source.read(relative)
            if not content:
                counts["missing"] += 1
                continue
            counts["new"] += 1
            if dry_run:
                continue
            post, needs = receive_post(
                chat_id=chat, message_id=int(message["id"]), image_bytes=content,
                filename=posixpath.basename(str(relative)), caption=_text(message.get("text")),
                posted_at=_posted_at(message), source="export",
            )
            known.add(post.message_id)
            if needs and queue:
                process_sat_result_post.apply_async(args=[post.pk], countdown=queued * interval)
                queued += 1
            if on_progress and counts["new"] % 25 == 0:
                on_progress(counts)
        return counts
    finally:
        source.close()
