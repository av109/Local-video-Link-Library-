"""
Video downloader using yt-dlp (max 2 concurrent downloads) + ffmpeg merge support.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import threading
from typing import Optional
import uuid

from yt_dlp import YoutubeDL

from app.config import BASE_DIR, load_config, save_config
from app.models import db_session
from app.scraper import BROWSER_HEADERS

_EXECUTOR = ThreadPoolExecutor(max_workers=2)
_TASKS_LOCK = threading.Lock()
_TASKS: dict[str, "DownloadTask"] = {}

STANDARD_HEIGHTS = [2160, 1440, 1080, 720, 480, 360]


def find_ffmpeg() -> str | None:
    portable = shutil.which("ffmpeg", path=str(BASE_DIR / "tools" / "ffmpeg" / "bin"))
    return portable or shutil.which("ffmpeg")


def is_ffmpeg_installed() -> bool:
    return find_ffmpeg() is not None


def sanitize_filename(name: str, max_len: int = 120) -> str:
    """Strip Windows-illegal characters and limit filename length."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "video")
    cleaned = " ".join(cleaned.split()).strip(" .")
    if not cleaned:
        cleaned = "video"
    return cleaned[:max_len].rstrip(" .")


def format_bytes(num_bytes: int | float | None) -> str:
    """Format byte count into human-readable MB/GB string."""
    if not num_bytes or num_bytes <= 0:
        return ""
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def get_disk_space_info(folder: str) -> dict:
    """Return free/total GB and a low-space warning flag (< 5 GB free)."""
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(target)
    free_gb = round(usage.free / (1024**3), 2)
    total_gb = round(usage.total / (1024**3), 2)
    return {
        "free_gb": free_gb,
        "total_gb": total_gb,
        "low_space": free_gb < 5.0,
    }


def list_formats(url: str) -> dict:
    """
    Call yt-dlp extract_info(download=False) and return quality options
    deduplicated by resolution (2160p..360p, Audio only, Best available).
    """
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "http_headers": BROWSER_HEADERS,
    }
    try:
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        msg = str(exc)
        if "login" in msg.lower() or "sign in" in msg.lower() or "cookies" in msg.lower():
            friendly = "This site requires login/cookies and cannot be downloaded directly."
        elif "unsupported url" in msg.lower():
            friendly = "This website is not supported by yt-dlp."
        else:
            friendly = f"Could not fetch formats: {msg}"
        return {"title": "", "options": [], "error": friendly}

    if not isinstance(info, dict):
        return {"title": "", "options": [], "error": "No downloadable formats found."}

    formats = info.get("formats") or []
    best_by_height: dict[int, int] = {}
    audio_size = 0

    for fmt in formats:
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        height = fmt.get("height")

        if vcodec and vcodec != "none" and isinstance(height, int) and height > 0:
            # Map to closest standard bucket if exact or keep standard heights
            for std in STANDARD_HEIGHTS:
                if height >= std - 20 and height <= std + 20:
                    if size > best_by_height.get(std, -1):
                        best_by_height[std] = size
                    break
        elif (not vcodec or vcodec == "none") and acodec and acodec != "none":
            if size > audio_size:
                audio_size = size

    options = [{"value": "best", "label": "Best available", "size": ""}]
    for std in STANDARD_HEIGHTS:
        if std in best_by_height:
            sz = format_bytes(best_by_height[std])
            options.append(
                {
                    "value": str(std),
                    "label": f"{std}p" + (f" (~{sz})" if sz else ""),
                    "size": sz,
                }
            )
    if audio_size > 0 or formats:
        sz = format_bytes(audio_size)
        options.append(
            {
                "value": "audio",
                "label": "Audio only" + (f" (~{sz})" if sz else ""),
                "size": sz,
            }
        )

    return {
        "title": str(info.get("title") or ""),
        "options": options,
        "error": "",
    }


@dataclass
class DownloadTask:
    task_id: str
    video_id: int
    title: str
    url: str
    quality: str
    status: str = "queued"  # queued | downloading | done | error | cancelled
    progress_pct: float = 0.0
    speed: str = ""
    eta: str = ""
    error: str = ""
    local_path: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event)


class _DownloadCancelled(Exception):
    pass


def _build_format_spec(quality: str, has_ffmpeg: bool) -> str:
    if quality == "audio":
        return "bestaudio/best" if has_ffmpeg else "bestaudio"
    if quality == "best":
        return "bestvideo+bestaudio/best" if has_ffmpeg else "best"
    if quality.isdigit():
        h = int(quality)
        if has_ffmpeg:
            return f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
        return f"best[height<={h}]/best"
    return "bestvideo+bestaudio/best" if has_ffmpeg else "best"


def _run_download(task: DownloadTask) -> None:
    if task.cancel_event.is_set():
        task.status = "cancelled"
        return

    task.status = "downloading"
    final_path: Path | None = None

    def record_output(filename: str) -> None:
        nonlocal final_path
        final_path = Path(filename)

    def _progress_hook(d: dict) -> None:
        if task.cancel_event.is_set():
            raise _DownloadCancelled("Cancelled by user")
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            if total > 0:
                task.progress_pct = round(min(100.0, (downloaded / total) * 100.0), 1)
            spd = d.get("speed")
            task.speed = f"{format_bytes(spd)}/s" if spd else ""
            eta = d.get("eta")
            task.eta = f"{int(eta)}s" if eta is not None else ""
        elif status == "finished":
            task.progress_pct = 100.0

    try:
        cfg = load_config()
        download_dir = Path(cfg["download_dir"])
        download_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg = find_ffmpeg()

        safe_base = sanitize_filename(task.title, max_len=100)
        stem = f"{safe_base} [{task.video_id}]"
        if task.quality == "audio":
            stem += " (audio)"
        out_template = str(download_dir / stem).replace("%", "%%") + ".%(ext)s"

        ydl_opts: dict = {
            "format": _build_format_spec(task.quality, ffmpeg is not None),
            "outtmpl": out_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 20,
            "http_headers": BROWSER_HEADERS,
            "progress_hooks": [_progress_hook],
            "post_hooks": [record_output],
        }
        if ffmpeg:
            ydl_opts["ffmpeg_location"] = ffmpeg
            if task.quality == "audio":
                ydl_opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "best"}]
            else:
                ydl_opts["merge_output_format"] = "mp4"

        with YoutubeDL(ydl_opts) as ydl:
            ydl.extract_info(task.url, download=True)

        if final_path is None or not final_path.is_file():
            task.status = "error"
            task.error = "Download finished, but output file could not be located."
            return

        quality_label = (
            "Audio" if task.quality == "audio"
            else ("Best" if task.quality == "best" else f"{task.quality}p")
        )
        with db_session() as conn:
            conn.execute(
                "UPDATE videos SET local_path = ?, download_quality = ? WHERE id = ?",
                (str(final_path), quality_label, task.video_id),
            )

        task.local_path = str(final_path)
        task.progress_pct = 100.0
        task.status = "done"
    except _DownloadCancelled:
        task.status = "cancelled"
        task.error = "Cancelled"
    except Exception as exc:
        msg = str(exc)
        if "login" in msg.lower() or "sign in" in msg.lower() or "cookies" in msg.lower():
            task.error = "Site requires login/cookies."
        elif "unsupported url" in msg.lower():
            task.error = "Site is not supported by yt-dlp."
        else:
            task.error = msg or "Download failed."
        task.status = "error"


def start_download(video_id: int, quality: str = "", remember_default: bool = True) -> DownloadTask | None:
    """Queue a background download for a video."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT id, title, url FROM videos WHERE id = ? AND deleted_at IS NULL",
            (video_id,),
        ).fetchone()
    if not row:
        return None

    chosen = quality or load_config().get("default_quality", "best")
    if remember_default and chosen:
        save_config({"default_quality": chosen})

    task_id = uuid.uuid4().hex[:12]
    task = DownloadTask(
        task_id=task_id,
        video_id=int(row["id"]),
        title=str(row["title"]),
        url=str(row["url"]),
        quality=chosen,
    )
    with _TASKS_LOCK:
        _TASKS[task_id] = task

    _EXECUTOR.submit(_run_download, task)
    return task


def list_download_tasks() -> list[DownloadTask]:
    with _TASKS_LOCK:
        return list(reversed(list(_TASKS.values())))


def get_download_task(task_id: str) -> DownloadTask | None:
    with _TASKS_LOCK:
        return _TASKS.get(task_id)


def cancel_download_task(task_id: str) -> bool:
    task = get_download_task(task_id)
    if not task:
        return False
    task.cancel_event.set()
    if task.status == "queued":
        task.status = "cancelled"
    return True


def retry_download_task(task_id: str) -> DownloadTask | None:
    old = get_download_task(task_id)
    if not old:
        return None
    return start_download(old.video_id, quality=old.quality, remember_default=False)


def delete_local_video_file(video_id: int) -> bool:
    """Delete a downloaded local video file and clear local_path in DB."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT local_path FROM videos WHERE id = ?", (video_id,)
        ).fetchone()
        if not row or not row["local_path"]:
            return False
        lp = Path(str(row["local_path"]))
        if lp.exists() and lp.is_file():
            lp.unlink(missing_ok=True)
        conn.execute(
            "UPDATE videos SET local_path = '', download_quality = '' WHERE id = ?",
            (video_id,),
        )
    return True
