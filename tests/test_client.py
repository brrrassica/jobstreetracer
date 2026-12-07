from __future__ import annotations

import pytest

from jobstreetracer.client import JobStreetClient, JobStreetError
from jobstreetracer.models import Job, SearchPage


def make_job(job_id: str) -> Job:
    return Job(id=job_id, title=f"Job {job_id}")


def test_iter_search_respects_max_jobs_exactly() -> None:
    client = JobStreetClient(delay_seconds=0)
    pages = {
        1: SearchPage(jobs=[make_job("1"), make_job("2"), make_job("3")], total_count=9, page=1, page_size=3),
        2: SearchPage(jobs=[make_job("4"), make_job("5"), make_job("6")], total_count=9, page=2, page_size=3),
    }

    def fake_search(keywords, *, page=1, **kwargs):
        return pages[page]

    client.search = fake_search  # type: ignore[method-assign]
    jobs = [job for result in client.iter_search("x", max_pages=3, max_jobs=4) for job in result.jobs]
    assert [job.id for job in jobs] == ["1", "2", "3", "4"]


def test_iter_search_dedupes_across_pages() -> None:
    client = JobStreetClient(delay_seconds=0)
    pages = {
        1: SearchPage(jobs=[make_job("1"), make_job("2")], total_count=4, page=1, page_size=2),
        2: SearchPage(jobs=[make_job("2"), make_job("3")], total_count=4, page=2, page_size=2),
    }

    def fake_search(keywords, *, page=1, **kwargs):
        return pages[page]

    client.search = fake_search  # type: ignore[method-assign]
    jobs = [job for result in client.iter_search("x", max_pages=2) for job in result.jobs]
    assert [job.id for job in jobs] == ["1", "2", "3"]


def test_search_normalizes_sort_and_daterange() -> None:
    """The API silently ignores invalid sortmode/daterange values, so the
    client must normalize them to what /jobsearch/v5 actually supports."""
    from urllib.parse import parse_qs, urlparse

    client = JobStreetClient(delay_seconds=0)
    urls: list[str] = []

    class FakePage:
        def goto(self, url, **kwargs):
            urls.append(url)
            return type("R", (), {"status": 200})()

        def wait_for_timeout(self, ms):
            pass

        def title(self):
            return "Jobs"

        def evaluate(self, script):
            return {"jobs": [], "total": 0}

    client._ensure_browser = lambda: None  # type: ignore[method-assign]
    client._page = FakePage()  # type: ignore[assignment]

    client.search("IoT", sort="ListedDate", daterange=30)
    client.search("IoT", sort="Relevance", daterange=3)
    client.search("IoT", sort="garbage", daterange=5)
    client.search("IoT", sort=None, daterange=90)

    qs = [parse_qs(urlparse(u).query) for u in urls]
    assert qs[0]["sortmode"] == ["ListedDate"]
    assert qs[0]["daterange"] == ["31"]  # 30 unsupported -> widest valid
    assert qs[1]["sortmode"] == ["KeywordRelevance"]
    assert qs[1]["daterange"] == ["3"]
    assert qs[2]["sortmode"] == ["garbage"]  # unknown values pass through
    assert qs[2]["daterange"] == ["7"]
    assert "sortmode" not in qs[3]
    assert qs[3]["daterange"] == ["31"]


def test_normalize_daterange_helpers() -> None:
    from jobstreetracer.client import normalize_daterange, normalize_sort

    assert normalize_daterange(None) is None
    assert normalize_daterange(0) is None
    assert normalize_daterange(2) == 3
    assert normalize_daterange(1) == 1
    assert normalize_daterange(31) == 31
    assert normalize_daterange(100) == 31
    assert normalize_sort("Listed date") == "Listed date"  # unknown passthrough
    assert normalize_sort("") is None
    assert normalize_sort(None) is None


class _StubResponse:
    def __init__(self, status: int) -> None:
        self.status = status


def test_search_raises_when_final_attempt_fails() -> None:
    """A navigation error on the last retry must surface as an error instead
    of silently extracting results from a stale page."""
    client = JobStreetClient(delay_seconds=0, max_retries=2)

    class DeadPage:
        def goto(self, url: str, **kwargs):
            raise TimeoutError("navigation timed out")

        def wait_for_timeout(self, ms: int) -> None:
            pass

        def title(self) -> str:
            return ""

        def evaluate(self, script: str):
            return {"jobs": [], "total": 0}

    client._ensure_browser = lambda: None  # type: ignore[method-assign]
    client._page = DeadPage()  # type: ignore[assignment]

    with pytest.raises(JobStreetError):
        client.search("IoT")


def test_search_clears_stale_error_on_success() -> None:
    """A challenge on the first attempt must not poison a successful retry
    with a stale BlockedError."""
    client = JobStreetClient(delay_seconds=0, max_retries=3)
    attempts = {"n": 0}

    class FlakyPage:
        def goto(self, url: str, **kwargs):
            attempts["n"] += 1
            return _StubResponse(403 if attempts["n"] == 1 else 200)

        def wait_for_timeout(self, ms: int) -> None:
            pass

        def title(self) -> str:
            return "Just a moment..." if attempts["n"] == 1 else "Job Search"

        def evaluate(self, script: str):
            return {"jobs": [], "total": 0}

    client._ensure_browser = lambda: None  # type: ignore[method-assign]
    client._page = FlakyPage()  # type: ignore[assignment]
    client._handoff_for_captcha = lambda url: True  # type: ignore[method-assign]

    result = client.search("IoT")
    assert attempts["n"] == 2
    assert result.jobs == []


def test_handoff_guard_prevents_recursion() -> None:
    """Once a handoff is in progress/attempted, further handoff calls must
    bail out instead of recursing."""
    client = JobStreetClient(delay_seconds=0)
    client._handoff_active = True
    try:
        assert client._handoff_for_captcha("https://example.com/jobs") is False
    finally:
        client._handoff_active = False
