from __future__ import annotations

import pytest

from jobstreetracer.models import Job
from jobstreetracer.notify import NotificationError, TelegramNotifier, build_messages


def make_job(job_id: str, title: str = "Data Engineer") -> Job:
    return Job(
        id=job_id,
        title=title,
        company="Acme & Sons",
        location="Jakarta",
        salary="Rp 10.000.000",
        listing_date_display="4d ago",
        work_types="Full time",
        url=f"https://id.jobstreet.com/id/job/{job_id}",
    )


def test_build_messages_chunks_and_covers_all_jobs() -> None:
    jobs = [make_job(str(i), f"Job {i}") for i in range(80)]
    messages = build_messages(jobs, max_bytes=1200)
    assert len(messages) > 1
    from jobstreetracer.notify import _byte_size

    for text, _ in messages:
        # Post-parse bytes are what Telegram enforces, not escaped length.
        assert _byte_size(text) <= 1200
    ids = [job_id for _, job_ids in messages for job_id in job_ids]
    assert ids == [str(i) for i in range(80)]


def test_build_messages_escapes_html_and_links() -> None:
    job = make_job("1", title="<Data> & Engineer")
    job.company = "A < B"
    messages = build_messages([job])
    text, ids = messages[0]
    assert ids == ["1"]
    assert "&lt;Data&gt; &amp; Engineer" in text
    assert "A &lt; B" in text
    assert 'href="https://id.jobstreet.com/id/job/1"' in text


def test_build_messages_empty() -> None:
    assert build_messages([]) == []


def test_send_jobs_fans_out_to_every_chat(monkeypatch) -> None:
    notifier = TelegramNotifier("token", ["111", "222"])
    calls: list[str] = []

    def fake_send(text: str, *, chat_id: str, retry: bool = True) -> None:
        calls.append(chat_id)

    monkeypatch.setattr(notifier, "_send_message", fake_send)
    monkeypatch.setattr("jobstreetracer.notify.time.sleep", lambda _: None)

    result = notifier.send_jobs([make_job("1")])
    assert calls == ["111", "222"]
    assert result.sent_ids == ["1"]
    assert result.messages == 1


def test_send_jobs_partial_failure_reports_delivered_ids(monkeypatch) -> None:
    """A failing chat must not abort the remaining recipients; ids of messages
    delivered to at least one chat appear in sent_ids, and the aggregated
    error is raised only after every chat was attempted."""
    notifier = TelegramNotifier("token", ["111", "222"])
    delivered: list[str] = []

    def fake_send(text: str, *, chat_id: str, retry: bool = True) -> None:
        title = "Job A" if "Job A" in text else "Job B"
        delivered.append(f"{chat_id}:{title}")
        if chat_id == "222" and "Job A" in text:
            raise NotificationError("recipient blocked the bot")

    monkeypatch.setattr(notifier, "_send_message", fake_send)
    monkeypatch.setattr("jobstreetracer.notify.time.sleep", lambda _: None)

    # Force one message per job so msg1 (Job A) fails only on chat 222
    # after chat 111 already received it.
    import jobstreetracer.notify as notify_mod

    def split_messages(jobs, **kwargs):
        return [(f"<b>msg</b>\n<b>{job.title}</b>", [job.id]) for job in jobs]

    monkeypatch.setattr(notify_mod, "build_messages", split_messages)

    job1 = make_job("A", title="Job A")
    job2 = make_job("B", title="Job B")
    with pytest.raises(NotificationError) as exc_info:
        notifier.send_jobs([job1, job2])
    # Chat 222's failure no longer aborts chat 111's delivery of Job B, and
    # both chats still receive the second message.
    assert exc_info.value.sent_ids == ["A", "B"]
    assert "recipient blocked the bot" in str(exc_info.value)
    assert delivered == ["111:Job A", "222:Job A", "111:Job B", "222:Job B"]


def test_build_messages_truncation_produces_valid_html() -> None:
    """Truncated blocks must stay parseable Telegram HTML: no cut tag/entity."""
    from html.parser import HTMLParser

    class TagChecker(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=False)
            self.stack: list[str] = []

        def handle_starttag(self, tag, attrs):
            if tag not in ("br", "img"):
                self.stack.append(tag)

        def handle_endtag(self, tag):
            if self.stack and self.stack[-1] == tag:
                self.stack.pop()

    jobs = [make_job("1", "X" * 400), make_job("2", "Y" * 400)]
    messages = build_messages(jobs, max_bytes=300)
    for text, _ in messages:
        from jobstreetracer.notify import _byte_size

        assert _byte_size(text) <= 300
    for text, _ in messages:
        checker = TagChecker()
        checker.feed(text)
        assert checker.stack == [], f"unbalanced tags in {text!r}"
        # entity-safe: no dangling '&' fragment
        import re

        assert not re.search(r"&(?!amp;|lt;|gt;|quot;|#\d+;)", text)


def test_send_jobs_does_not_mark_on_partial_failure(monkeypatch) -> None:
    notifier = TelegramNotifier("token", ["111", "222"])

    def fake_send(text: str, *, chat_id: str, retry: bool = True) -> None:
        raise NotificationError("recipient blocked the bot")

    monkeypatch.setattr(notifier, "_send_message", fake_send)
    monkeypatch.setattr("jobstreetracer.notify.time.sleep", lambda _: None)

    with pytest.raises(NotificationError) as exc_info:
        notifier.send_jobs([make_job("1")])
    # Chat 111 may have received it before the failure on 222; over-marking
    # is preferred over re-sending duplicates, so the message's ids are
    # included regardless of which chat failed.
    assert exc_info.value.sent_ids == ["1"]


def test_build_messages_large_single_job_respects_max_chars() -> None:
    jobs = [make_job("1", "First"), make_job("2", "A" * 5000)]
    messages = build_messages(jobs, max_bytes=300)

    for text, _ in messages:
        assert len(text.encode("utf-8")) <= 300
    ids = [job_id for _, job_ids in messages for job_id in job_ids]
    assert ids == ["1", "2"]


def test_build_messages_budgets_post_parse_bytes() -> None:
    """Sizing must count UTF-8 bytes after entity parsing, not escaped chars."""
    from html import unescape

    from jobstreetracer.notify import _byte_size

    # &quot; shrinks on parse; an escaped-char budget overestimates size here.
    jobs = [
        make_job(str(i), title=f'&quot;Job {i}&quot; — café &amp; 더하기')
        for i in range(60)
    ]
    messages = build_messages(jobs, max_bytes=1000)
    assert len(messages) > 1
    for text, _ in messages:
        assert _byte_size(text) <= 1000
        assert len(text.encode("utf-8")) <= 2000
        # Entity parsing can only shrink escaped text; the real post-parse
        # size must fit the Telegram limit the budget targets.
        assert len(unescape(text).encode("utf-8")) == _byte_size(text)


def test_build_messages_truncation_fits_byte_budget() -> None:
    """A single oversized job is truncated to the post-parse byte budget."""
    from jobstreetracer.notify import _byte_size

    jobs = [make_job("1", "メ" * 3000)]  # 3 bytes per char when unescaped
    messages = build_messages(jobs, max_bytes=300)
    text, ids = messages[0]
    assert ids == ["1"]
    assert _byte_size(text) <= 300


def test_send_jobs_rejects_non_numeric_topic(monkeypatch) -> None:
    notifier = TelegramNotifier("token", ["111"], topic_id="general")
    with pytest.raises(NotificationError) as exc_info:
        notifier.send_jobs([make_job("1")])
    assert "must be a number" in str(exc_info.value)


def test_send_jobs_accepts_numeric_topic(monkeypatch) -> None:
    notifier = TelegramNotifier("token", ["111"], topic_id="42")

    def fake_send(text: str, *, chat_id: str, retry: bool = True) -> None:
        pass

    monkeypatch.setattr(notifier, "_send_message", fake_send)
    monkeypatch.setattr("jobstreetracer.notify.time.sleep", lambda _: None)
    result = notifier.send_jobs([make_job("1")])
    assert result.sent_ids == ["1"]

def test_build_messages_excludes_ids_when_nothing_fits(monkeypatch) -> None:
    """With a header that eats the whole byte budget, an unrenderable job must
    not be booked as delivered in a message it does not appear in."""
    from jobstreetracer.notify import build_messages

    header = "<b>" + "x" * 5000 + "</b>"
    jobs = [make_job("1", title="Tiny")]
    messages = build_messages(jobs, header=header, max_bytes=4000)
    all_ids = [job_id for _, ids in messages for job_id in ids]
    assert "1" not in all_ids
