"""
Background Dead Link Checker.
- Max 3 concurrent checks, >= 1s delay per domain, 15s timeout, realistic User-Agent
- Careful classification: 403/429/503, timeouts, Cloudflare challenges -> blocked/error (NOT dead)
- 404/410, homepage redirects, or 'video removed' pages -> dead candidate
- Marks 'dead' only after 2 consecutive failed checks on different days
- Never auto-deletes anything
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import threading
import time
from urllib.parse import urlparse
import uuid

import requests

from app.config import load_config, save_config
from app.models import db_session, extract_site
from app.scraper import BROWSER_HEADERS

LINK_TIMEOUT = 15
_EXECUTOR = ThreadPoolExecutor(max_workers=3)
_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, "LinkCheckJob"] = {}
_ACTIVE_JOB_ID: str | None = None

_DOMAIN_LOCK = threading.Lock()
_DOMAIN_LOCKS: dict[str, threading.Lock] = {}
_DOMAIN_LAST_HIT: dict[str, float] = {}

DEAD_PHRASES = (
    "video not found",
    "video has been removed",
    "this video is no longer available",
    "this video has been deleted",
    "video was deleted",
    "404 not found",
    "page not found",
)

BLOCKED_PHRASES = (
    "cf-browser-verification",
    "/cdn-cgi/challenge-platform",
    "just a moment...",
    "attention required! | cloudflare",
    "verify you are human",
)


@dataclass
class LinkCheckJob:
    job_id: str
    video_ids: list[int]
    checked: int = 0
    ok_count: int = 0
    dead_count: int = 0
    blocked_count: int = 0
    error_count: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def total(self) -> int:
        return len(self.video_ids)

    @property
    def is_finished(self) -> bool:
        return self.checked >= self.total


def _wait_for_domain_slot(domain: str) -> None:
    with _DOMAIN_LOCK:
        lock = _DOMAIN_LOCKS.setdefault(domain, threading.Lock())
    with lock:
        now = time.monotonic()
        last = _DOMAIN_LAST_HIT.get(domain, 0.0)
        wait = 1.0 - (now - last)
        if wait > 0:
            time.sleep(wait)
        _DOMAIN_LAST_HIT[domain] = time.monotonic()


def classify_response(resp: requests.Response, original_url: str) -> tuple[str, str]:
    """Classify an HTTP response into ('ok' | 'dead_candidate' | 'blocked' | 'error', reason)."""
    code = resp.status_code
    if code in (404, 410):
        return "dead_candidate", f"HTTP {code}"
    if code in (403, 429, 503):
        return "blocked", f"HTTP {code}"
    if code >= 400:
        return "error", f"HTTP {code}"

    sample = (resp.text or "")[:32768].lower()
    if any(phrase in sample for phrase in BLOCKED_PHRASES):
        return "blocked", "Bot/Cloudflare challenge"

    orig_path = urlparse(original_url).path.strip("/")
    final_path = urlparse(resp.url).path.strip("/").lower()
    if orig_path and final_path in ("", "home", "index.html", "index.php"):
        return "dead_candidate", "Redirected to homepage"

    if any(phrase in sample for phrase in DEAD_PHRASES):
        return "dead_candidate", "Video removed / not found"

    return "ok", f"HTTP {code}"


def check_single_video(video_id: int) -> str:
    """Check one video's URL and update link_status, last_checked, fail_count in DB."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT url, fail_count, last_checked FROM videos WHERE id = ?",
            (video_id,),
        ).fetchone()
    if not row:
        return "error"

    url = str(row["url"])
    prev_fail_count = int(row["fail_count"] or 0)
    prev_last_checked = str(row["last_checked"] or "")

    domain = extract_site(url)
    if domain:
        _wait_for_domain_slot(domain)

    try:
        resp = requests.get(
            url,
            headers=BROWSER_HEADERS,
            timeout=LINK_TIMEOUT,
            allow_redirects=True,
        )
        kind, _reason = classify_response(resp, url)
    except requests.RequestException:
        kind = "error"

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    today = now_iso[:10]

    if kind == "ok":
        new_status = "ok"
        new_fail_count = 0
    elif kind in ("blocked", "error"):
        new_status = kind
        new_fail_count = prev_fail_count
    else:
        # dead_candidate: require 2 consecutive failed checks on DIFFERENT days
        prev_day = prev_last_checked[:10]
        if prev_fail_count == 0 or prev_day != today:
            new_fail_count = prev_fail_count + 1
        else:
            new_fail_count = prev_fail_count

        new_status = "dead" if new_fail_count >= 2 else "error"

    with db_session() as conn:
        conn.execute(
            """
            UPDATE videos
            SET link_status = ?, last_checked = ?, fail_count = ?
            WHERE id = ?
            """,
            (new_status, now_iso, new_fail_count, video_id),
        )
    return new_status


def _run_job(job: LinkCheckJob) -> None:
    def _worker(vid: int) -> None:
        status = check_single_video(vid)
        with job.lock:
            job.checked += 1
            if status == "ok":
                job.ok_count += 1
            elif status == "dead":
                job.dead_count += 1
            elif status == "blocked":
                job.blocked_count += 1
            else:
                job.error_count += 1

    futures = [_EXECUTOR.submit(_worker, vid) for vid in job.video_ids]
    for f in futures:
        try:
            f.result()
        except Exception:
            pass


def start_link_check(video_ids: list[int] | None = None) -> LinkCheckJob:
    """Start a background link-check job for the given IDs (or all active videos)."""
    global _ACTIVE_JOB_ID
    if video_ids is None:
        with db_session() as conn:
            rows = conn.execute(
                "SELECT id FROM videos WHERE deleted_at IS NULL ORDER BY id ASC"
            ).fetchall()
            video_ids = [int(r["id"]) for r in rows]

    job_id = uuid.uuid4().hex[:12]
    job = LinkCheckJob(job_id=job_id, video_ids=list(dict.fromkeys(video_ids)))
    with _JOBS_LOCK:
        _JOBS[job_id] = job
        _ACTIVE_JOB_ID = job_id

    if job.video_ids:
        threading.Thread(target=_run_job, args=(job,), daemon=True).start()
    return job


def get_link_check_job(job_id: str | None = None) -> LinkCheckJob | None:
    with _JOBS_LOCK:
        target_id = job_id or _ACTIVE_JOB_ID
        return _JOBS.get(target_id) if target_id else None


def maybe_run_scheduled_link_check() -> None:
    """Run an automatic link check on startup if weekly/monthly schedule is due."""
    cfg = load_config()
    schedule = cfg.get("link_check_schedule", "off")
    if schedule == "off":
        return

    last_str = cfg.get("last_scheduled_link_check", "")
    days_needed = 7 if schedule == "weekly" else 30
    due = True
    if last_str:
        try:
            last_dt = datetime.fromisoformat(last_str)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            due = (datetime.now(timezone.utc) - last_dt) >= timedelta(days=days_needed)
        except ValueError:
            due = True

    if due:
        save_config(
            {"last_scheduled_link_check": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        )
        start_link_check()
