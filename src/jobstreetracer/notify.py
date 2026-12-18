"""Telegram notifications."""

from __future__ import annotations

import html
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Iterable
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .config import parse_chat_ids
from .models import Job

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"
# Telegram applies its 4096 limit to the UTF-8 byte length *after* entity
# parsing; keep ~300 bytes of headroom for the post-parse size.
MAX_MESSAGE_BYTES = 3800


class _HttpResponse:
    def __init__(self, status_code: int, body: bytes):
        self.status_code = status_code
        self._body = body
        self.text = body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


def _http_request(
    method: str,
    url: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
    timeout: float = 30,
) -> _HttpResponse:
    if params:
        url = f"{url}?{urlencode(params)}"
    data = None
    headers = {"User-Agent": "jobstreetracer/0.1"}
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return _HttpResponse(resp.status, resp.read())
    except HTTPError as exc:
        return _HttpResponse(exc.code, exc.read())


class NotificationError(RuntimeError):
    def __init__(self, message: str, sent_ids: list[str] | None = None) -> None:
        super().__init__(message)
        self.sent_ids = sent_ids or []


@dataclass
class NotificationResult:
    sent_ids: list[str] = field(default_factory=list)
    messages: int = 0


def _job_block(job: Job) -> str:
    title = html.escape(job.title or "Untitled job")
    lines = [f"<b>{title}</b>"]
    if job.company:
        lines.append(f"🏢 {html.escape(job.company)}")
    if job.location:
        lines.append(f"📍 {html.escape(job.location)}")
    if job.salary:
        lines.append(f"💰 {html.escape(job.salary)}")
    meta = " · ".join(
        value
        for value in (job.listing_date_display or job.posted_display, job.work_types)
        if value
    )
    if meta:
        lines.append(f"🕒 {html.escape(meta)}")
    if job.url:
        lines.append(f'<a href="{html.escape(job.url, quote=True)}">Open job</a>')
    return "\n".join(lines)


def _plain_block(job: Job) -> str:
    """Markup-free fallback block (title + URL) safe to truncate anywhere."""
    lines = [html.escape(job.title or "Untitled job")]
    if job.url:
        lines.append(html.escape(job.url, quote=True))
    return "\n".join(lines)


def _byte_size(text: str) -> int:
    """Post-parse UTF-8 byte size, matching how Telegram counts message length."""
    return len(html.unescape(text).encode("utf-8"))


def _truncate_plain(text: str, limit: int) -> str:
    """Truncate escaped plain text to at most `limit` post-parse bytes."""
    if limit < 4:
        return ""
    if _byte_size(text) <= limit:
        return text
    # Escaped text never parses bigger, so binary-searching the escaped prefix
    # is conservative; reserve 3 bytes for the ellipsis.
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if _byte_size(text[:mid]) <= limit - 3:
            low = mid
        else:
            high = mid - 1
    cut = text[:low]
    ampersand = cut.rfind("&")
    if ampersand > cut.rfind(";"):
        cut = cut[:ampersand]
    return cut.rstrip() + "…"


def build_messages(
    jobs: Iterable[Job],
    *,
    header: str | None = None,
    max_bytes: int = MAX_MESSAGE_BYTES,
) -> list[tuple[str, list[str]]]:
    """Group jobs into Telegram-sized HTML messages.

    Sizing is measured in post-parse UTF-8 bytes (Telegram's own limit),
    not escaped character counts. Returns (message_text, job_ids) pairs so
    callers can mark only delivered jobs.
    """
    job_list = list(jobs)
    if not job_list:
        return []
    header = header or f"<b>JobStreetracer</b> · {len(job_list)} new job(s)"
    messages: list[tuple[str, list[str]]] = []
    current = header
    current_ids: list[str] = []

    for job in job_list:
        block = _job_block(job)
        separator = "\n\n" if current else ""
        if (
            _byte_size(current) + _byte_size(separator) + _byte_size(block) > max_bytes
            and current_ids
        ):
            messages.append((current, current_ids))
            current = "<b>JobStreetracer</b> · continued"
            current_ids = []
            separator = "\n\n"
        available = max_bytes - _byte_size(current) - _byte_size(separator)
        if _byte_size(block) > available:
            # Don't slice HTML: a cut inside a tag or entity makes the whole
            # message unparseable for Telegram. Emit a markup-free block
            # (title + URL) truncated safely instead.
            plain = _plain_block(job)
            plain_limit = available - (_byte_size(separator) if current else 0)
            block = _truncate_plain(plain, max(0, plain_limit))
            if not block:
                # The fallback itself has no room (oversized header/extreme
                # constraints). Flush the current message first so the job at
                # least gets a fresh message with only the small header; if it
                # still cannot render, the job id is excluded below so it is
                # not marked notified despite being absent from any message.
                if current_ids:
                    messages.append((current, current_ids))
                    current = "<b>JobStreetracer</b> · continued"
                    current_ids = []
                separator = "\n\n"
                available = max_bytes - _byte_size(current) - _byte_size(separator)
                block = _truncate_plain(_plain_block(job), max(0, available))
                if not block:
                    continue
        current += separator + block
        current_ids.append(job.id)

    if current_ids:
        messages.append((current, current_ids))
    return messages


class TelegramNotifier:
    def __init__(
        self,
        token: str = "",
        chat_ids: str | list[str] = "",
        *,
        topic_id: str = "",
        dry_run: bool = False,
        timeout: float = 20.0,
    ) -> None:
        self.token = token.strip()
        if isinstance(chat_ids, str):
            self.chat_ids = parse_chat_ids(chat_ids)
        else:
            self.chat_ids = [str(chat_id).strip() for chat_id in chat_ids if str(chat_id).strip()]
        self.topic_id = topic_id.strip()
        self.dry_run = dry_run
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_ids)

    def send_jobs(self, jobs: list[Job], *, header: str | None = None) -> NotificationResult:
        if not jobs:
            return NotificationResult()
        if self.dry_run:
            for message, _ in build_messages(jobs, header=header):
                print(message)
                print()
            return NotificationResult(
                sent_ids=[job.id for job in jobs], messages=1
            )
        if not self.configured:
            raise NotificationError(
                "Telegram is not configured: set TELEGRAM_BOT_TOKEN and "
                "TELEGRAM_CHAT_ID (or TELEGRAM_CHAT_IDS) in .env"
            )
        if self.topic_id and not self.topic_id.isdigit():
            # Validate before sending so a bad TELEGRAM_TOPIC_ID surfaces as a
            # clean NotificationError (recorded by the runner) instead of a raw
            # ValueError that aborts the run after scraping succeeded.
            raise NotificationError(
                f"TELEGRAM_TOPIC_ID must be a number, got {self.topic_id!r}"
            )

        result = NotificationResult()
        failures: list[str] = []
        for message, ids in build_messages(jobs, header=header):
            for chat_id in self.chat_ids:
                try:
                    self._send_message(message, chat_id=chat_id)
                except NotificationError as exc:
                    # Keep going so the remaining chats still receive the
                    # message; aggregate failures into one error afterwards.
                    failures.append(f"{chat_id}: {exc}")
            # Chats that did get this message must not receive duplicates on
            # the next run: record the message's ids as delivered so the
            # runner marks them notified. Over-marking beats re-sending.
            result.sent_ids.extend(ids)
            result.messages += 1
            time.sleep(0.4)
        if failures:
            raise NotificationError(
                "; ".join(failures), sent_ids=result.sent_ids
            )
        return result

    def _send_message(self, text: str, *, chat_id: str, retry: bool = True) -> None:
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if self.topic_id:
            payload["message_thread_id"] = int(self.topic_id)
        try:
            response = _http_request(
                "POST",
                f"{TELEGRAM_API}/bot{self.token}/sendMessage",
                json_body=payload,
                timeout=self.timeout,
            )
        except Exception as exc:
            raise NotificationError(
                f"Telegram request failed for chat {chat_id}: {exc}"
            ) from exc

        if response.status_code == 429 and retry:
            try:
                retry_after = int(response.json().get("parameters", {}).get("retry_after", 3))
            except Exception:
                retry_after = 3
            time.sleep(min(retry_after, 30))
            return self._send_message(text, chat_id=chat_id, retry=False)

        if response.status_code >= 400:
            description = response.text[:300]
            try:
                description = response.json().get("description", description)
            except Exception:
                pass
            raise NotificationError(
                f"Telegram rejected the message for chat {chat_id}: {description}"
            )

    def get_me(self) -> dict:
        response = _http_request(
            "GET",
            f"{TELEGRAM_API}/bot{self.token}/getMe",
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            raise NotificationError(f"getMe failed: HTTP {response.status_code}")
        return response.json().get("result", {})

    def get_chat(self, chat_id: str) -> dict:
        response = _http_request(
            "GET",
            f"{TELEGRAM_API}/bot{self.token}/getChat",
            params={"chat_id": chat_id},
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            description = response.text[:200]
            try:
                description = response.json().get("description", description)
            except Exception:
                pass
            raise NotificationError(
                f"getChat failed for {chat_id}: {description}"
            )
        return response.json().get("result", {})
