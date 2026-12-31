from __future__ import annotations

from jobstreetracer.config import SearchConfig
from jobstreetracer.models import Job, SearchPage
from jobstreetracer.runner import scrape_search
from jobstreetracer.store import JobStore


class FakeClient:
    def __init__(self, jobs: list[Job]) -> None:
        self.jobs = jobs

    def iter_search(self, keywords, **kwargs):
        yield SearchPage(
            jobs=list(self.jobs),
            total_count=len(self.jobs),
            page=1,
            page_size=30,
        )

    def get_detail(self, job: Job) -> Job:
        return job


def make_job(job_id: str) -> Job:
    return Job(
        id=job_id,
        title=f"Job {job_id}",
        company="Acme",
        url=f"https://id.jobstreet.com/id/job/{job_id}",
        listing_date="2026-11-05T00:00:00Z",
    )


def search(name: str = "test", **kwargs) -> SearchConfig:
    return SearchConfig(name=name, keywords="Job", enrich=False, **kwargs)


def test_first_run_seeds_silently_then_alerts_new_jobs(tmp_path) -> None:
    store = JobStore(tmp_path / "jobs.db")
    try:
        client = FakeClient([make_job("1"), make_job("2")])
        _, first = scrape_search(client, store, search())
        assert first.new == 2
        assert first.seeded == 2
        assert store.get_unnotified() == []
        assert store.get_search_state("test") is not None

        client.jobs = [make_job("1"), make_job("2"), make_job("3")]
        _, second = scrape_search(client, store, search())
        assert second.new == 1
        assert second.seeded == 0
        assert [job.id for job in store.get_unnotified()] == ["3"]
    finally:
        store.close()


def test_notify_first_run_keeps_backlog_pending(tmp_path) -> None:
    store = JobStore(tmp_path / "jobs.db")
    try:
        client = FakeClient([make_job("1"), make_job("2")])
        _, outcome = scrape_search(
            client, store, search(name="fresh"), notify_first_run=True
        )
        assert outcome.seeded == 0
        assert {job.id for job in store.get_unnotified()} == {"1", "2"}
    finally:
        store.close()


def test_dry_run_pending_includes_stored_unnotified_backlog(tmp_path) -> None:
    """Dry-run pending selection must mirror get_unnotified: stored jobs that
    were never notified (e.g. --no-notify runs, or jobs that fell off the
    feed) belong in the preview."""
    store = JobStore(tmp_path / "jobs.db")
    try:
        # Real run with notifications disabled leaves the job pending.
        client = FakeClient([make_job("1")])
        scrape_search(client, store, search(), notify_first_run=True)
        assert {job.id for job in store.get_unnotified()} == {"1"}

        # A pending job that fell off the feed: still stored and unnotified,
        # so a real run would notify it even though the next scan misses it.
        store.upsert_jobs([make_job("0")])
        store.conn.execute(
            "UPDATE jobs SET first_seen = '2026-01-01T00:00:00+00:00' WHERE id = '0'"
        )
        store.conn.commit()

        # Dry-run with job 1 re-scraped plus a new one: both stored backlog
        # jobs must be selected alongside the fresh one, backlog oldest
        # first (stored first_seen, not the scan's empty first_seen).
        client.jobs = [make_job("1"), make_job("2")]
        jobs, _ = scrape_search(client, store, search(), dry_run=True)

        assert store.unnotified_ids() == {"0", "1"}

        # Reproduce the run_once dry-run pending selection.
        all_jobs = {job.id: job for job in jobs}
        backlog = store.get_unnotified(limit=40)
        backlog_ids = {job.id for job in backlog}
        fresh = [
            job
            for job in all_jobs.values()
            if job.is_new and job.id not in backlog_ids
        ]
        pending = (backlog + fresh)[:40]
        assert [job.id for job in pending] == ["0", "1", "2"]
    finally:
        store.close()


def test_first_run_state_is_per_search(tmp_path) -> None:
    store = JobStore(tmp_path / "jobs.db")
    try:
        client = FakeClient([make_job("1")])
        scrape_search(client, store, search(name="one"))
        assert store.get_search_state("one") is not None
        assert store.get_search_state("two") is None

        client.jobs = [make_job("2")]
        _, outcome = scrape_search(client, store, search(name="two"))
        assert outcome.seeded == 1
        assert store.get_search_state("two") is not None
    finally:
        store.close()


def test_partial_pagination_failure_preserves_fetched_jobs(tmp_path) -> None:
    store = JobStore(tmp_path / "jobs.db")
    try:
        class PartialFailClient:
            def iter_search(self, *args, **kwargs):
                yield SearchPage(
                    jobs=[make_job("1")],
                    total_count=2,
                    page=1,
                    page_size=1,
                )
                raise RuntimeError("network down")

            def get_detail(self, job):
                return job

        jobs, outcome = scrape_search(PartialFailClient(), store, search())
        assert outcome.errors == 1
        assert outcome.scanned == 1
        assert {job.id for job in jobs} == {"1"}
        assert outcome.seeded == 1
        assert store.get_unnotified() == []
        assert store.get_search_state("test") is not None
    finally:
        store.close()


def test_pagination_failure_with_no_jobs_does_not_mark_state(tmp_path) -> None:
    store = JobStore(tmp_path / "jobs.db")
    try:
        class FailClient:
            def iter_search(self, *args, **kwargs):
                raise RuntimeError("boom")
                yield  # pragma: no cover

            def get_detail(self, job):
                return job

        jobs, outcome = scrape_search(FailClient(), store, search())
        assert jobs == []
        assert outcome.errors == 1
        assert outcome.scanned == 0
        assert store.get_search_state("test") is None
    finally:
        store.close()


def test_dry_run_first_run_does_not_seed_or_mark_state(tmp_path) -> None:
    store = JobStore(tmp_path / "jobs.db")
    try:
        client = FakeClient([make_job("1"), make_job("2")])
        jobs, outcome = scrape_search(client, store, search(), dry_run=True)
        assert outcome.new == 2
        assert outcome.seeded == 2
        assert [job.id for job in store.get_unnotified()] == []
        assert store.get_search_state("test") is None
        assert store.stats()["total_jobs"] == 0

        _, real = scrape_search(client, store, search())
        assert real.new == 2
        assert real.seeded == 2
        assert store.get_unnotified() == []
        assert store.get_search_state("test") is not None

        client.jobs = [make_job("1"), make_job("2"), make_job("3")]
        _, after = scrape_search(client, store, search())
        assert after.new == 1
        assert [job.id for job in store.get_unnotified()] == ["3"]
    finally:
        store.close()


def test_scrape_search_drops_listings_older_than_daterange(tmp_path) -> None:
    """The API matches loosely and returns stale listings; anything older than
    the configured daterange must never reach the cache."""
    from datetime import datetime, timedelta, timezone

    store = JobStore(tmp_path / "jobs.db")
    try:
        now = datetime.now(timezone.utc)
        fresh = make_job("fresh")
        fresh.listing_date = (now - timedelta(days=1)).isoformat()
        old = make_job("old")
        old.listing_date = (now - timedelta(days=21)).isoformat()
        ancient = make_job("ancient")
        ancient.listing_date = ""  # falls back to posted_display
        ancient.posted_display = "30d+ ago"
        unknown = make_job("unknown")
        unknown.listing_date = ""
        unknown.posted_display = ""  # unknown age: kept

        jobs, outcome = scrape_search(
            FakeClient([fresh, old, ancient, unknown]),
            store,
            search(daterange=3),
        )
        ids = {job.id for job in jobs}
        assert ids == {"fresh", "unknown"}
        assert outcome.errors == 0
        assert store.stats()["total_jobs"] == 2
    finally:
        store.close()


def test_scrape_search_records_error_message(tmp_path) -> None:
    class FailClient:
        def iter_search(self, *args, **kwargs):
            raise RuntimeError("HTTP 403 challenge")

        def get_detail(self, job):
            return job

    store = JobStore(tmp_path / "jobs.db")
    try:
        _, outcome = scrape_search(FailClient(), store, search())
        assert outcome.errors == 1
        assert "403" in outcome.error
    finally:
        store.close()


def test_run_once_with_no_searches_returns_empty_summary(tmp_path, monkeypatch) -> None:
    """Searches come only from the PWA; an empty config is a no-op, not a crash."""
    import json

    from jobstreetracer.runner import run_once

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[app]\noutput_dir = "out"\ndb_path = "jobs.db"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    summary = run_once(cfg)
    assert json.dumps(summary.to_dict())  # serializable
    assert summary.searches == []
    assert summary.scanned == 0


def test_age_days_handles_naive_listing_date() -> None:
    from datetime import datetime, timezone

    from jobstreetracer.runner import _age_days

    job = Job(id="1", title="J", listing_date="2026-12-01T10:00:00")
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    age = _age_days(job, now)
    assert age is not None
    assert 3 < age < 5

def test_matches_keywords_excludes_not_terms() -> None:
    from jobstreetracer.runner import _matches_keywords

    good = Job(id="1", title="Python developer", company="Acme")
    bad = Job(id="2", title="Python manager", company="Acme")
    assert _matches_keywords(good, "python NOT manager") is True
    assert _matches_keywords(bad, "python NOT manager") is False


def test_matches_keywords_handles_mixed_and_or_groups() -> None:
    from jobstreetracer.runner import _matches_keywords

    match = Job(id="1", title="Python Go developer", company="Acme")
    no_go = Job(id="2", title="Python developer", company="Acme")
    assert _matches_keywords(match, "python AND (go OR rust)") is True
    assert _matches_keywords(no_go, "python AND (go OR rust)") is False
