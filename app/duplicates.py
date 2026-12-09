"""
Duplicate detection and video merging using rapidfuzz + duration/performer signals.
"""

from datetime import datetime, timezone
import re
import sqlite3
from typing import Optional

from rapidfuzz import fuzz

from app.models import _attach_relations, get_video_by_id

NOISE_WORDS = {
    "hd",
    "1080p",
    "720p",
    "480p",
    "360p",
    "4k",
    "uhd",
    "fhd",
    "full",
    "video",
    "videos",
    "official",
    "mp4",
    "watch",
    "free",
    "online",
}


def normalize_title_for_match(title: str, site: str = "") -> str:
    """Lowercase, strip punctuation, site name, and common filler words."""
    text = title.lower()
    if site:
        site_stem = site.lower().split(".", 1)[0]
        if len(site_stem) >= 3:
            text = re.sub(rf"\b{re.escape(site_stem)}\b", " ", text)
    text = re.sub(r"[^\w\s]", " ", text)
    tokens = [t for t in text.split() if t and t not in NOISE_WORDS]
    return " ".join(tokens)


def parse_duration_seconds(dur_str: str) -> Optional[int]:
    """Parse 'HH:MM:SS', 'MM:SS', or raw seconds string into integer seconds."""
    s = (dur_str or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    parts = s.split(":")
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return None


def score_pair(v1: dict, v2: dict) -> tuple[int, list[str]]:
    """
    Compute a 0-100 duplicate likelihood score and human-readable reasons.
    """
    t1 = normalize_title_for_match(v1.get("title", ""), v1.get("site", ""))
    t2 = normalize_title_for_match(v2.get("title", ""), v2.get("site", ""))
    if not t1 or not t2:
        return 0, []

    title_sim = int(round(fuzz.token_sort_ratio(t1, t2)))
    reasons: list[str] = []
    score = title_sim

    if title_sim >= 65:
        reasons.append(f"Title similarity ({title_sim}%)")

    d1 = parse_duration_seconds(v1.get("duration", ""))
    d2 = parse_duration_seconds(v2.get("duration", ""))
    if d1 is not None and d2 is not None and abs(d1 - d2) <= 3:
        score = min(100, score + 15)
        reasons.append("Duration within ±3s")

    p1 = {
        (p["name"] if isinstance(p, dict) else str(p)).casefold()
        for p in (v1.get("performers") or [])
    }
    p2 = {
        (p["name"] if isinstance(p, dict) else str(p)).casefold()
        for p in (v2.get("performers") or [])
    }
    overlap = p1 & p2
    if overlap:
        score = min(100, score + 15)
        reasons.append(f"Shared performer(s): {', '.join(sorted(overlap))}")

    return score, reasons


def find_duplicate_pairs(conn: sqlite3.Connection, threshold: int = 72) -> list[dict]:
    """Scan all active videos and return likely duplicate pairs not marked as ignored."""
    rows = conn.execute(
        "SELECT * FROM videos WHERE deleted_at IS NULL ORDER BY id ASC"
    ).fetchall()
    videos = _attach_relations(conn, rows)

    ignored = {
        (int(r["video_id_a"]), int(r["video_id_b"]))
        for r in conn.execute(
            "SELECT video_id_a, video_id_b FROM ignored_duplicates"
        ).fetchall()
    }

    pairs: list[dict] = []
    n = len(videos)
    for i in range(n):
        for j in range(i + 1, n):
            v1 = videos[i]
            v2 = videos[j]
            pair_key = (min(int(v1["id"]), int(v2["id"])), max(int(v1["id"]), int(v2["id"])))
            if pair_key in ignored:
                continue
            score, reasons = score_pair(v1, v2)
            if score >= threshold and reasons:
                pairs.append(
                    {
                        "v1": v1,
                        "v2": v2,
                        "score": score,
                        "reasons": reasons,
                    }
                )

    pairs.sort(key=lambda x: x["score"], reverse=True)
    return pairs


def find_likely_duplicates_for_candidate(
    conn: sqlite3.Connection,
    *,
    title: str,
    duration: str = "",
    performers: list[str] | None = None,
    threshold: int = 75,
    limit: int = 3,
) -> list[dict]:
    """Find existing active videos that look like a candidate being added."""
    if not title.strip():
        return []
    rows = conn.execute(
        "SELECT * FROM videos WHERE deleted_at IS NULL ORDER BY date_added DESC LIMIT 500"
    ).fetchall()
    videos = _attach_relations(conn, rows)
    candidate = {
        "title": title,
        "site": "",
        "duration": duration,
        "performers": performers or [],
    }
    matches: list[dict] = []
    for existing in videos:
        score, reasons = score_pair(candidate, existing)
        if score >= threshold:
            matches.append({"video": existing, "score": score, "reasons": reasons})
    matches.sort(key=lambda m: m["score"], reverse=True)
    return matches[:limit]


def ignore_duplicate_pair(conn: sqlite3.Connection, id_a: int, id_b: int) -> None:
    """Remember a pair as 'Not a duplicate' so it is never flagged again."""
    a, b = min(int(id_a), int(id_b)), max(int(id_a), int(id_b))
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        "INSERT OR IGNORE INTO ignored_duplicates (video_id_a, video_id_b, created_at) VALUES (?, ?, ?)",
        (a, b, now_iso),
    )


def merge_videos(conn: sqlite3.Connection, keep_id: int, drop_id: int) -> bool:
    """
    Merge drop_id into keep_id:
    - Combine tags, performers, and notes
    - Keep higher rating, highest watch_count, and OR of favorite/watched
    - Move drop_id's URLs into video_urls as alternates (is_primary=0)
    - Delete drop_id
    """
    if keep_id == drop_id:
        return False
    v_keep = get_video_by_id(conn, keep_id)
    v_drop = get_video_by_id(conn, drop_id)
    if not v_keep or not v_drop:
        return False

    new_rating = max(int(v_keep["rating"]), int(v_drop["rating"]))
    new_watch_count = max(int(v_keep["watch_count"]), int(v_drop["watch_count"]))
    new_watched = 1 if (v_keep["watched"] or v_drop["watched"]) else 0
    new_favorite = 1 if (v_keep["favorite"] or v_drop["favorite"]) else 0

    notes_keep = (v_keep["notes"] or "").strip()
    notes_drop = (v_drop["notes"] or "").strip()
    if notes_drop and notes_drop not in notes_keep:
        combined_notes = f"{notes_keep}\n\n{notes_drop}".strip() if notes_keep else notes_drop
    else:
        combined_notes = notes_keep

    new_thumb = v_keep["thumbnail_path"] or v_drop["thumbnail_path"]
    new_duration = v_keep["duration"] or v_drop["duration"]

    conn.execute(
        """
        UPDATE videos
        SET rating = ?, watch_count = ?, watched = ?, favorite = ?,
            notes = ?, thumbnail_path = ?, duration = ?
        WHERE id = ?
        """,
        (
            new_rating,
            new_watch_count,
            new_watched,
            new_favorite,
            combined_notes,
            new_thumb,
            new_duration,
            keep_id,
        ),
    )

    # Combine performers & tags
    conn.execute(
        """
        INSERT OR IGNORE INTO video_performers (video_id, performer_id)
        SELECT ?, performer_id FROM video_performers WHERE video_id = ?
        """,
        (keep_id, drop_id),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO video_tags (video_id, tag_id)
        SELECT ?, tag_id FROM video_tags WHERE video_id = ?
        """,
        (keep_id, drop_id),
    )

    # Move drop_id's URLs into video_urls as alternates
    conn.execute(
        "UPDATE video_urls SET video_id = ?, is_primary = 0 WHERE video_id = ?",
        (keep_id, drop_id),
    )
    conn.execute(
        "INSERT OR IGNORE INTO video_urls (video_id, url, site, is_primary) VALUES (?, ?, ?, 0)",
        (keep_id, v_drop["url"], v_drop["site"]),
    )

    conn.execute("DELETE FROM videos WHERE id = ?", (drop_id,))
    return True
