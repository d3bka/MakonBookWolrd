"""V129: read an SAT score report photo with DeepSeek (vision, OpenAI-compatible chat API).

Only the image goes to DeepSeek: no MakonBook names, phones or ids. The answer is a small JSON
object; it is never trusted as is — pipeline.py checks every number and the date.
"""
from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request

from django.conf import settings

PROMPT = (
    "This image should be an official College Board score report of the digital SAT "
    "(a screenshot, a PDF page or a photo of a screen). Read it and answer with JSON only:\n"
    '{"is_score_report": true|false, "test": "SAT" | "PSAT/NMSQT" | "PSAT 10" | "PSAT 8/9" | "other", '
    '"student_name": "as printed", "test_date": "YYYY-MM-DD", '
    '"reading_writing": number, "math": number, "total": number}\n'
    "Use null for anything you cannot read with certainty. Do not guess digits. "
    "Section scores are the two 200-800 numbers (Reading and Writing, Math); total is 400-1600."
)


class ExtractorUnavailable(Exception):
    """No key, network trouble or a provider outage: try again later."""


class ExtractorBadAnswer(Exception):
    """The provider answered, but not with the JSON we asked for."""


def _media_type(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/jpeg"


def _json_from_text(text):
    text = (text or "").strip()
    fenced = re.search(r"\{.*\}", text, re.S)
    if not fenced:
        raise ExtractorBadAnswer("no JSON in the answer")
    try:
        value = json.loads(fenced.group(0))
    except ValueError as exc:
        raise ExtractorBadAnswer("invalid JSON") from exc
    if not isinstance(value, dict):
        raise ExtractorBadAnswer("JSON is not an object")
    return value


def _post(url, body, api_key, timeout):
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            return {"_http_400": exc.read().decode("utf-8", errors="replace")[:500]}
        raise ExtractorUnavailable(f"DeepSeek HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ExtractorUnavailable(f"DeepSeek unreachable: {type(exc).__name__}") from exc


def read_score_report(image_bytes):
    """dict with the fields of PROMPT, straight from DeepSeek (not yet checked)."""
    api_key = getattr(settings, "DEEPSEEK_API_KEY", "")  # settings already read the environment
    if not api_key:
        raise ExtractorUnavailable("DEEPSEEK_API_KEY is not configured")
    if not image_bytes:
        raise ExtractorBadAnswer("empty image")
    base_url = str(getattr(settings, "DEEPSEEK_BASE_URL", "https://api.deepseek.com") or "https://api.deepseek.com").rstrip("/")
    model = getattr(settings, "SAT_RESULTS_DEEPSEEK_MODEL", "deepseek-flash") or "deepseek-flash"
    data_url = f"data:{_media_type(image_bytes)};base64,{base64.b64encode(image_bytes).decode('ascii')}"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": PROMPT},
        ]}],
        "response_format": {"type": "json_object"},
        "max_tokens": 400,
        "temperature": 0,
    }
    timeout = int(getattr(settings, "SAT_RESULTS_DEEPSEEK_TIMEOUT", 60) or 60)
    raw = _post(f"{base_url}/chat/completions", body, api_key, timeout)
    if "_http_400" in raw:  # some vision models reject response_format or temperature: ask plainly once
        body.pop("response_format", None)
        body.pop("temperature", None)
        raw = _post(f"{base_url}/chat/completions", body, api_key, timeout)
        if "_http_400" in raw:
            raise ExtractorBadAnswer(f"DeepSeek rejected the request: {raw['_http_400'][:200]}")
    choices = raw.get("choices") or []
    content = (choices[0].get("message") or {}).get("content") if choices else ""
    return _json_from_text(content if isinstance(content, str) else "")
