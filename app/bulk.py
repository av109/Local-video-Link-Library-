"""
Background queue for Bulk Add.
Processes up to 3 URLs concurrently while enforcing at least a 1-second delay
between requests to the same domain.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import threading
import time
import uuid

from app.models import (
    create_video,
    db_session,
    extract_site,
    get_video_by_url,
    normalize_url,
    parse_comma_list,
)
from app.scraper import _dedupe_list, download_thumbnail, fetch_metadata

_EXECUTOR = ThreadPoolExecutor(max_workers=3)
_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, "BulkJob"] = {}

# Per-domain rate limiter (at least 1.0s between requests to the same domain)
_DOMAIN_LOCK = threading.Lock()
_DOMAIN_LOCKS: dict[str, threading.Lock] = {}
_DOMAIN_LAST_HIT: dict[str, float] = {}


@dataclass
class BulkItem:
    index: int
    url: str
    status: str = "pending"  # pending | processing | done | failed | skipped
    title: str = ""
    error: str = ""
    video_id: int | None = None


@dataclass
class BulkJob:
    job_id: str
    performers: list[str]
    tags: list[str]
    items: list[BulkItem] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def done_count(self) -> int:
        return sum(1 for it in self.items if it.status == "done")

    @property
    def failed_count(self) -> int:
        return sum(1 for it in self.items if it.status == "failed")

    @property
    def skipped_count(self) -> int:
        return sum(1 for it in self.items if it.status == "skipped")

    @property
    def pending_count(self) -> int:
        return sum(1 for it in self.items if it.status in ("pending", "processing"))

    @property
    def is_finished(self) -> bool:
        return self.pending_count == 0


def _wait_for_domain_slot(domain: str) -> None:
    """Ensure at least 1 second between requests to the same domain."""
    with _DOMAIN_LOCK:
        lock = _DOMAIN_LOCKS.setdefault(domain, threading.Lock())
    with lock:
        now = time.monotonic()
        last = _DOMAIN_LAST_HIT.get(domain, 0.0)
        wait = 1.0 - (now - last)
        if wait > 0:
            time.sleep(wait)
        _DOMAIN_LAST_HIT[domain] = time.monotonic()


def _process_item(job: BulkJob, item: BulkItem) -> None:
    with job.lock:
        if item.status not in ("pending", "failed"):
            return
        item.status = "processing"
        item.error = ""

    try:
        domain = extract_site(item.url)
        if domain:
            _wait_for_domain_slot(domain)

        # Re-check duplicate right before scraping/saving
        with db_session() as conn:
            existing = get_video_by_url(conn, item.url)
        if existing:
            with job.lock:
                item.status = "skipped"
                item.title = existing["title"]
                item.error = "In Trash" if existing.get("deleted_at") else "Already in library"
            return

        meta = fetch_metadata(item.url)
        if not meta["title"] and not meta["thumbnail_url"] and meta["warning"]:
            with job.lock:
                item.status = "failed"
                item.error = meta["warning"]
            return

        thumb_filename = ""
        if meta["thumbnail_url"]:
            thumb_filename = download_thumbnail(meta["thumbnail_url"], item.url)

        combined_performers = _dedupe_list(job.performers + meta["performers"])
        combined_tags = _dedupe_list(job.tags + meta["tags"])
        final_title = meta["title"] or item.url

        with db_session() as conn:
            # Final race-condition guard
            if get_video_by_url(conn, item.url):
                with job.lock:
                    item.status = "skipped"
                    item.error = "Already in library"
                return
            vid = create_video(
                conn,
                url=item.url,
                title=final_title,
                thumbnail_path=thumb_filename,
                duration=meta["duration"],
                performers=combined_performers,
                tags=combined_tags,
            )

        with job.lock:
            item.status = "done"
            item.title = final_title
            item.video_id = vid
    except Exception as exc:
        with job.lock:
            item.status = "failed"
            item.error = str(exc) or "Unexpected error"


def start_bulk_job(raw_urls_text: str, performers_str: str = "", tags_str: str = "") -> BulkJob:
    """Parse pasted URLs, deduplicate, skip existing, and queue background fetching."""
    job_id = uuid.uuid4().hex[:12]
    job = BulkJob(
        job_id=job_id,
        performers=parse_comma_list(performers_str),
        tags=parse_comma_list(tags_str),
    )

    seen_urls: set[str] = set()
    items_to_queue: list[BulkItem] = []

    with db_session() as conn:
        for raw_line in raw_urls_text.splitlines():
            normalized = normalize_url(raw_line)
            if not normalized:
                continue
            if normalized in seen_urls:
                continue
            seen_urls.add(normalized)

            existing = get_video_by_url(conn, normalized)
            idx = len(job.items)
            if existing:
                reason = "In Trash" if existing.get("deleted_at") else "Already in library"
                job.items.append(
                    BulkItem(
                        index=idx,
                        url=normalized,
                        status="skipped",
                        title=existing["title"],
                        error=reason,
                    )
                )
            else:
                item = BulkItem(index=idx, url=normalized, status="pending")
                job.items.append(item)
                items_to_queue.append(item)

    with _JOBS_LOCK:
        _JOBS[job_id] = job

    for item in items_to_queue:
        _EXECUTOR.submit(_process_item, job, item)

    return job


def get_bulk_job(job_id: str) -> BulkJob | None:
    with _JOBS_LOCK:
        return _JOBS.get(job_id)


def retry_bulk_item(job_id: str, index: int) -> bool:
    """Re-queue a failed item in an existing bulk job."""
    job = get_bulk_job(job_id)
    if not job:
        return False
    with job.lock:
        if not (0 <= index < len(job.items)):
            return False
        item = job.items[index]
        if item.status != "failed":
            return False
        item.status = "pending"
        item.error = ""
    _EXECUTOR.submit(_process_item, job, item)
    return True
