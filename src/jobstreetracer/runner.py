"""Orchestration: scrape configured searches, persist, notify."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .client import JobStreetClient
from .config import SearchConfig, load_config
from .models import Job, utc_now
from .notify import NotificationError, TelegramNotifier
from .store import JobStore

log = logging.getLogger(__name__)


@dataclass
class SearchOutcome:
    name: str
    scanned: int = 0
    available: int = 0
    new: int = 0
    seeded: int = 0
    enriched: int = 0
    errors: int = 0
    error: str = ""


@dataclass
class RunSummary:
    started_at: str
    searches: list[SearchOutcome] = field(default_factory=list)
    notified: int = 0
    snapshots: list[str] = field(default_factory=list)
    errors: int = 0

    @property
    def scanned(self) -> int:
        return sum(item.scanned for item in self.searches)

    @property
    def new_jobs(self) -> int:
        return sum(item.new for item in self.searches)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["scanned"] = self.scanned
        data["new_jobs"] = self.new_jobs
        return data


def write_snapshot(jobs: Iterable[Job], output_dir: Path, started_at: str) -> Path:
    runs_dir = output_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    suffix = f"{time.time_ns() % 1_000_000_000:09d}"
    path = runs_dir / f"{stamp}-{suffix}.jsonl"
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        for job in jobs:
            handle.write(json.dumps(job.to_dict(include_raw=False), ensure_ascii=False) + "\n")
            count += 1
    log.info("wrote %s (%s jobs)", path, count)
    return path


def _age_days(job: Job, now: datetime) -> float | None:
    """Job age in days from listing_date, falling back to posted_display."""
    raw = (job.listing_date or "").strip()
    if raw:
        try:
            listed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if listed.tzinfo is None:
                listed = listed.replace(tzinfo=timezone.utc)
            return (now - listed).total_seconds() / 86_400
        except (ValueError, TypeError):
            pass
    display = (job.posted_display or job.listing_date_display or "").strip().lower()
    match = re.match(r"(\d+)\+?\s*d", display)
    if match:
        return float(int(match.group(1)))
    match = re.match(r"(\d+)\+?\s*h", display)
    if match:
        return int(match.group(1)) / 24
    return None  # unknown age: keep rather than guess


def _split_top_level(text: str, op: str) -> list[str]:
    """Split text on a top-level boolean operator (outside parens)."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    lower = text.lower()
    op_lower = op.lower()
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0 and lower.startswith(op_lower, i):
            before = text[i - 1] if i > 0 else " "
            after = text[i + len(op)] if i + len(op) < len(text) else " "
            if not (before.isalnum() or before in "_-") and not (
                after.isalnum() or after in "_-"
            ):
                parts.append("".join(buf))
                buf = []
                i += len(op)
                continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _group_terms(group: str) -> tuple[list[str], list[str], bool]:
    """Return (positive_terms, negative_terms, has_or) for one query group."""
    cleaned = re.sub(r'["\']+', " ", group or "")
    cleaned = cleaned.replace("(", " ").replace(")", " ")
    raw = [t for t in re.split(r"\s+", cleaned.strip()) if t]
    positive: list[str] = []
    negative: list[str] = []
    negate_next = False
    has_or = False
    for token in raw:
        upper = token.upper()
        if upper == "NOT":
            negate_next = True
            continue
        if upper == "AND":
            negate_next = False
            continue
        if upper == "OR":
            has_or = True
            negate_next = False
            continue
        folded = token.casefold()
        if negate_next:
            negative.append(folded)
            negate_next = False
        else:
            positive.append(folded)
    return positive, negative, has_or


def _matches_keywords(job: Job, keywords: str) -> bool:
    """Loose client-side relevance filter for broad JobStreet search results."""
    text = (keywords or "").strip()
    if not text:
        return True
    haystack = " ".join(
        [
            job.title,
            job.company,
            job.location,
            job.teaser,
            job.description_text,
            job.classification,
            job.subclassification,
            job.work_types,
            job.work_arrangement,
        ]
    ).casefold()
    groups = _split_top_level(text, "AND")
    for group in groups:
        positives, negatives, has_or = _group_terms(group)
        if any(token in haystack for token in negatives):
            return False
        if not positives:
            continue
        if has_or:
            if not any(token in haystack for token in positives):
                return False
        else:
            if not all(token in haystack for token in positives):
                return False
    return True


def scrape_search(
    client: JobStreetClient,
    store: JobStore,
    search: SearchConfig,
    *,
    max_pages: int | None = None,
    enrich: bool | None = None,
    notify_first_run: bool | None = None,
    dry_run: bool = False,
) -> tuple[list[Job], SearchOutcome]:
    outcome = SearchOutcome(name=search.name)
    enrich = search.enrich if enrich is None else enrich
    pages = max_pages or search.max_pages
    now = datetime.now(timezone.utc)

    jobs_by_id: dict[str, Job] = {}
    try:
        for page in client.iter_search(
            search.keywords,
            where=search.where or None,
            page_size=search.page_size,
            sort=search.sort or None,
            daterange=search.daterange,
            worktype=search.worktype or None,
            max_pages=pages,
            max_jobs=search.max_jobs,
        ):
            outcome.available = page.total_count
            for job in page.jobs:
                job.search_name = search.name
                jobs_by_id[job.id] = job
    except Exception as exc:
        outcome.errors += 1
        outcome.error = str(exc)
        log.error("[%s] search failed: %s", search.name, exc)

    # The API matches keywords loosely and its daterange filter is only an
    # upper bound, so enforce the configured max age here: anything older
    # never enters the cache or the notifications.
    if search.daterange:
        stale_ids = {
            job.id
            for job in jobs_by_id.values()
            if (age := _age_days(job, now)) is not None and age > search.daterange
        }
        for job_id in stale_ids:
            log.debug("[%s] dropping %s: older than %sd", search.name, job_id, search.daterange)
            jobs_by_id.pop(job_id, None)

    # JobStreet keyword search can be broad; drop obvious non-matches.
    if search.keywords:
        irrelevant_ids = {
            job.id
            for job in jobs_by_id.values()
            if not _matches_keywords(job, search.keywords)
        }
        for job_id in irrelevant_ids:
            log.debug("[%s] dropping %s: does not match keywords %r", search.name, job_id, search.keywords)
            jobs_by_id.pop(job_id, None)

    jobs = list(jobs_by_id.values())
    outcome.scanned = len(jobs)
    if outcome.errors and not jobs:
        return [], outcome
    first_run = store.get_search_state(search.name) is None
    if dry_run:
        existing_ids: set[str] = set()
        ids = list(jobs_by_id)
        for start in range(0, len(ids), 900):
            chunk = ids[start : start + 900]
            placeholders = ",".join("?" for _ in chunk)
            rows = store.conn.execute(
                f"SELECT id FROM jobs WHERE id IN ({placeholders})", chunk
            ).fetchall()
            existing_ids.update(row["id"] for row in rows)
        new_jobs = [job for job in jobs if job.id not in existing_ids]
        for job in new_jobs:
            job.is_new = True
    else:
        new_jobs = store.upsert_jobs(jobs)
    outcome.new = len(new_jobs)
    new_ids = {job.id for job in new_jobs}
    log.info(
        "[%s] scanned=%s new=%s available=%s",
        search.name,
        outcome.scanned,
        outcome.new,
        outcome.available,
    )

    should_notify = (
        search.notify_on_first_run if notify_first_run is None else notify_first_run
    )
    if first_run and not should_notify:
        seeded_ids = [job.id for job in new_jobs]
        if not dry_run:
            store.mark_notified(seeded_ids)
        else:
            for job in new_jobs:
                job.is_new = False
        outcome.seeded = len(seeded_ids)
        log.info(
            "[%s] first run: seeded %s existing job(s) silently%s; "
            "future unseen jobs will be notified",
            search.name,
            outcome.seeded,
            " [dry-run]" if dry_run else "",
        )
    elif first_run:
        log.info(
            "[%s] first run: notifying %s existing job(s)",
            search.name,
            outcome.new,
        )
    if not dry_run:
        store.mark_search_run(search.name)

    if enrich and jobs:
        retry_ids = store.ids_missing_detail(jobs_by_id)
        targets = [job for job in jobs if job.id in new_ids or job.id in retry_ids]
        for job in targets:
            try:
                detail = client.get_detail(job)
                if not dry_run:
                    store.update_detail(detail)
                jobs_by_id[job.id] = detail
                outcome.enriched += 1
            except Exception as exc:
                outcome.errors += 1
                log.warning("[%s] detail failed for %s: %s", search.name, job.id, exc)
        if targets:
            log.info("[%s] enriched=%s", search.name, outcome.enriched)

    return list(jobs_by_id.values()), outcome


def run_once(
    config_path: str | Path | None = None,
    *,
    search_names: list[str] | None = None,
    max_pages: int | None = None,
    no_enrich: bool = False,
    no_notify: bool = False,
    dry_run: bool = False,
    notify_first_run: bool | None = None,
) -> RunSummary:
    config = load_config(config_path)
    selected = set(search_names or [])
    if selected - {item.name for item in config.searches}:
        missing = ", ".join(sorted(selected - {item.name for item in config.searches}))
        raise ValueError(f"unknown search name(s): {missing}")
    searches = [
        item
        for item in config.searches
        if item.enabled and (not selected or item.name in selected)
    ]
    if not searches:
        if not config.searches:
            log.warning(
                "no searches configured; add or edit searches in the PWA and "
                "hit refresh - they are synced into config.toml automatically"
            )
            return RunSummary(started_at=utc_now())
        raise ValueError("no enabled searches matched")

    store = JobStore(config.db_path)
    client = JobStreetClient(
        locale=config.locale,
        site_key=config.site_key,
        delay_seconds=config.delay_seconds,
        timeout=config.timeout_seconds,
    )
    notifier = TelegramNotifier(
        config.telegram_bot_token,
        config.telegram_chat_ids,
        topic_id=config.telegram_topic_id,
        dry_run=dry_run,
    )

    started_at = utc_now()
    summary = RunSummary(started_at=started_at)
    all_jobs: dict[str, Job] = {}

    try:
        for search in searches:
            log.info("searching: %s (%s)", search.name, search.keywords)
            jobs, outcome = scrape_search(
                client,
                store,
                search,
                max_pages=max_pages,
                enrich=False if no_enrich else None,
                notify_first_run=notify_first_run,
                dry_run=dry_run,
            )
            summary.searches.append(outcome)
            summary.errors += outcome.errors
            for job in jobs:
                previous = all_jobs.get(job.id)
                if previous and previous.is_new and not job.is_new:
                    job.is_new = True
                all_jobs[job.id] = job

        if all_jobs and summary.new_jobs > 0:
            if dry_run:
                log.info("dry-run; snapshot skipped")
            else:
                snapshot = write_snapshot(all_jobs.values(), config.output_dir, started_at)
                summary.snapshots.append(str(snapshot))
        elif all_jobs:
            log.info("no new jobs; snapshot skipped")

        if not dry_run and config.prune_after_days > 0:
            pruned = store.prune_stale(config.prune_after_days)
            if pruned:
                log.info("pruned %s listing(s) not seen in %sd", pruned, config.prune_after_days)

        if no_notify:
            log.info("notifications disabled (--no-notify); jobs stay pending")
        elif not notifier.configured and not dry_run:
            log.warning(
                "Telegram not configured; jobs stay pending. "
                "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (or TELEGRAM_CHAT_IDS) in .env"
            )
        else:
            if dry_run:
                # Mirror the real run's selection: read the stored backlog
                # from the store (same ORDER BY first_seen as the live path,
                # so jobs that fell off the feed stay in the preview) rather
                # than filtering the current scan, then append this scan's
                # unseen jobs - a real run stamps them first_seen=now, after
                # every backlog row - and cap at notify_max_jobs.
                backlog = store.get_unnotified(limit=config.notify_max_jobs)
                backlog_ids = {job.id for job in backlog}
                fresh = [
                    job
                    for job in all_jobs.values()
                    if job.is_new and job.id not in backlog_ids
                ]
                pending = (backlog + fresh)[: config.notify_max_jobs]
            else:
                pending = store.get_unnotified(limit=config.notify_max_jobs)
            if pending:
                try:
                    result = notifier.send_jobs(pending)
                except NotificationError as exc:
                    summary.errors += 1
                    if exc.sent_ids and not dry_run:
                        store.mark_notified(exc.sent_ids)
                    summary.notified += len(exc.sent_ids)
                    log.error("Telegram notification failed: %s", exc)
                else:
                    if not dry_run:
                        store.mark_notified(result.sent_ids)
                    summary.notified = len(result.sent_ids)
                    log.info(
                        "notified %s job(s) in %s message(s)",
                        len(result.sent_ids),
                        result.messages,
                    )
            else:
                log.info("no pending jobs to notify")

        if not dry_run:
            store.record_run(
                started_at=started_at,
                searches=len(summary.searches),
                scanned=summary.scanned,
                new_jobs=summary.new_jobs,
                notified=summary.notified,
                errors=summary.errors,
            )
    finally:
        client.close()
        store.close()

    return summary
