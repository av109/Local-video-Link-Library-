"""
SQLite database setup, URL normalization, and data access helpers.
Uses Python's built-in sqlite3 module with proper indexes and foreign keys.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import re
import shutil
import sqlite3
from typing import Iterator, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from app.config import DATA_DIR, DB_PATH, THUMBS_DIR, ensure_directories

# Common tracking/analytics query parameters to strip when normalizing URLs
TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "si",
    "ref",
    "ref_src",
    "ref_url",
    "_ga",
    "yclid",
    "feature",
}


def normalize_url(raw_url: str) -> str:
    """
    Clean a video URL for consistent duplicate detection.
    - Trims whitespace and adds https:// if scheme is missing
    - Lowercases scheme and domain
    - Removes common tracking query parameters (utm_*, fbclid, si, etc.)
    - Strips trailing slash on non-root paths
    """
    cleaned = raw_url.strip()
    if not cleaned:
        return ""

    if not cleaned.lower().startswith(("http://", "https://")):
        if re.match(r"^[a-z][a-z0-9+.-]*://", cleaned, re.I) or cleaned.lower().startswith(("http:", "https:")):
            return ""
        cleaned = "https://" + cleaned

    try:
        parsed = urlparse(cleaned)
        if not parsed.hostname or any(char.isspace() for char in parsed.netloc):
            return ""
        # Accessing port also validates its syntax and range.
        _ = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()

    # Keep only non-tracking query parameters
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    query = urlencode(kept_params, doseq=True)

    path = parsed.path or ""
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    # Drop empty fragment; keep meaningful fragments if any
    fragment = parsed.fragment if parsed.fragment else ""

    return urlunparse((scheme, netloc, path, parsed.params, query, fragment))


def extract_site(url: str) -> str:
    """Return the clean domain name (without leading 'www.') from a URL."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if ":" in host:
        host = host.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def get_connection() -> sqlite3.Connection:
    """Open a SQLite connection configured with Row factory and foreign keys."""
    ensure_directories()
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    """Context manager that commits on success, rolls back on error, and closes."""
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def backup_database(reason: str = "auto") -> Optional[str]:
    """Create a timestamped backup copy of data/library.db before migrations or bulk edits."""
    if not DB_PATH.exists():
        return None
    backups_dir = DATA_DIR / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = backups_dir / f"library-{reason}-{stamp}.db"
    shutil.copy2(DB_PATH, dest)
    return str(dest)


def init_db() -> None:
    """Create all tables and indexes if they do not already exist, and run safe migrations."""
    with db_session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                site TEXT NOT NULL DEFAULT '',
                thumbnail_path TEXT NOT NULL DEFAULT '',
                duration TEXT NOT NULL DEFAULT '',
                rating INTEGER NOT NULL DEFAULT 0 CHECK (rating >= 0 AND rating <= 5),
                favorite INTEGER NOT NULL DEFAULT 0,
                watched INTEGER NOT NULL DEFAULT 0,
                watch_count INTEGER NOT NULL DEFAULT 0,
                notes TEXT NOT NULL DEFAULT '',
                date_added TEXT NOT NULL,
                last_watched TEXT DEFAULT NULL,
                deleted_at TEXT DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS performers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE
            );

            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE
            );

            CREATE TABLE IF NOT EXISTS video_performers (
                video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                performer_id INTEGER NOT NULL REFERENCES performers(id) ON DELETE CASCADE,
                PRIMARY KEY (video_id, performer_id)
            );

            CREATE TABLE IF NOT EXISTS video_tags (
                video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
                PRIMARY KEY (video_id, tag_id)
            );

            CREATE INDEX IF NOT EXISTS idx_videos_site ON videos(site);
            CREATE INDEX IF NOT EXISTS idx_videos_date_added ON videos(date_added DESC);
            CREATE INDEX IF NOT EXISTS idx_videos_rating ON videos(rating DESC);
            CREATE INDEX IF NOT EXISTS idx_videos_favorite ON videos(favorite);
            CREATE INDEX IF NOT EXISTS idx_videos_watched ON videos(watched);
            CREATE INDEX IF NOT EXISTS idx_video_performers_performer ON video_performers(performer_id);
            CREATE INDEX IF NOT EXISTS idx_video_tags_tag ON video_tags(tag_id);
            """
        )

        # Safe additive migrations for existing databases
        cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(videos)").fetchall()
        }
        new_cols = {
            "deleted_at": "TEXT DEFAULT NULL",
            "link_status": "TEXT NOT NULL DEFAULT 'unknown'",
            "last_checked": "TEXT DEFAULT NULL",
            "fail_count": "INTEGER NOT NULL DEFAULT 0",
            "local_path": "TEXT NOT NULL DEFAULT ''",
            "download_quality": "TEXT NOT NULL DEFAULT ''",
        }
        missing = [c for c in new_cols if c not in cols]
        if missing:
            backup_database("pre-migration")
            for col_name in missing:
                conn.execute(
                    f"ALTER TABLE videos ADD COLUMN {col_name} {new_cols[col_name]}"
                )

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS video_urls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                url TEXT NOT NULL UNIQUE,
                site TEXT NOT NULL DEFAULT '',
                is_primary INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS ignored_duplicates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id_a INTEGER NOT NULL,
                video_id_b INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(video_id_a, video_id_b)
            );

            CREATE INDEX IF NOT EXISTS idx_videos_deleted_at ON videos(deleted_at);
            CREATE INDEX IF NOT EXISTS idx_videos_link_status ON videos(link_status);
            CREATE INDEX IF NOT EXISTS idx_video_urls_video ON video_urls(video_id);

            INSERT OR IGNORE INTO video_urls (video_id, url, site, is_primary)
            SELECT id, url, site, 1 FROM videos;
            """
        )


def parse_comma_list(raw: str) -> list[str]:
    """Split a comma-separated string into unique, trimmed, non-empty items."""
    seen: set[str] = set()
    items: list[str] = []
    for part in raw.split(","):
        cleaned = " ".join(part.strip().split())
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            items.append(cleaned)
    return items


def _get_or_create_named_item(conn: sqlite3.Connection, table: str, name: str) -> int:
    """Insert or look up a performer/tag ID (case-insensitive)."""
    row = conn.execute(f"SELECT id FROM {table} WHERE name = ?", (name,)).fetchone()
    if row:
        return int(row["id"])
    cursor = conn.execute(f"INSERT INTO {table} (name) VALUES (?)", (name,))
    return int(cursor.lastrowid)


def get_video_by_url(conn: sqlite3.Connection, url: str) -> Optional[dict]:
    """Return a video row as a dict if the normalized URL exists in videos or video_urls."""
    normalized = normalize_url(url)
    if not normalized:
        return None
    row = conn.execute("SELECT * FROM videos WHERE url = ?", (normalized,)).fetchone()
    if row:
        return dict(row)
    alt = conn.execute(
        """
        SELECT v.* FROM videos v
        JOIN video_urls vu ON vu.video_id = v.id
        WHERE vu.url = ?
        """,
        (normalized,),
    ).fetchone()
    return dict(alt) if alt else None


def get_video_by_id(conn: sqlite3.Connection, video_id: int) -> Optional[dict]:
    """Return a single video with its performers and tags lists."""
    row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
    if not row:
        return None
    return _attach_relations(conn, [row])[0]


def create_video(
    conn: sqlite3.Connection,
    *,
    url: str,
    title: str,
    thumbnail_path: str = "",
    duration: str = "",
    rating: int = 0,
    notes: str = "",
    favorite: bool = False,
    performers: list[str] | None = None,
    tags: list[str] | None = None,
) -> int:
    """Insert a new video and link its performers and tags. Returns new video ID."""
    normalized_url = normalize_url(url)
    site = extract_site(normalized_url)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    clamped_rating = max(0, min(5, int(rating)))

    cursor = conn.execute(
        """
        INSERT INTO videos (
            url, title, site, thumbnail_path, duration,
            rating, favorite, watched, watch_count, notes, date_added
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
        """,
        (
            normalized_url,
            title.strip() or normalized_url,
            site,
            thumbnail_path,
            duration.strip(),
            clamped_rating,
            int(favorite),
            notes.strip(),
            now_iso,
        ),
    )
    video_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT OR IGNORE INTO video_urls (video_id, url, site, is_primary) VALUES (?, ?, ?, 1)",
        (video_id, normalized_url, site),
    )

    for performer_name in performers or []:
        pid = _get_or_create_named_item(conn, "performers", performer_name)
        conn.execute(
            "INSERT OR IGNORE INTO video_performers (video_id, performer_id) VALUES (?, ?)",
            (video_id, pid),
        )

    for tag_name in tags or []:
        tid = _get_or_create_named_item(conn, "tags", tag_name)
        conn.execute(
            "INSERT OR IGNORE INTO video_tags (video_id, tag_id) VALUES (?, ?)",
            (video_id, tid),
        )

    return video_id


class BookmarkExists(Exception):
    def __init__(self, video: dict):
        self.video = video
        super().__init__(video["title"])


def save_bookmark(
    *, url: str, title: str, thumbnail_path: str = "", duration: str = "",
    rating: int = 0, notes: str = "", performers: list[str] | None = None,
    tags: list[str] | None = None, favorite: bool = False,
    restore_trashed: bool = False,
) -> int:
    """Save after scraping. thumbnail_path, if supplied, is a newly created file."""
    try:
        with db_session() as conn:
            # Another request may have saved this URL while we fetched its thumbnail.
            conn.execute("BEGIN IMMEDIATE")
            existing = get_video_by_url(conn, url)
            if existing:
                if not (restore_trashed and existing["deleted_at"]):
                    raise BookmarkExists(existing)
                video_id = existing["id"]
                restore_videos(conn, [video_id])
                update_video(
                    conn, video_id, url=url, title=title,
                    thumbnail_path=thumbnail_path or existing["thumbnail_path"],
                    duration=duration or existing["duration"], rating=rating,
                    notes=notes, favorite=favorite, watched=bool(existing["watched"]),
                    performers=performers, tags=tags,
                )
                return video_id
            return create_video(
                conn, url=url, title=title, thumbnail_path=thumbnail_path,
                duration=duration, rating=rating, notes=notes, favorite=favorite,
                performers=performers, tags=tags,
            )
    except Exception:
        if thumbnail_path:
            (THUMBS_DIR / Path(thumbnail_path).name).unlink(missing_ok=True)
        raise


def search_performers(conn: sqlite3.Connection, prefix: str = "", limit: int = 12) -> list[str]:
    """Return performer names matching a search prefix for autocomplete."""
    q = f"%{prefix.strip()}%" if prefix.strip() else "%"
    rows = conn.execute(
        "SELECT name FROM performers WHERE name LIKE ? ORDER BY name COLLATE NOCASE LIMIT ?",
        (q, limit),
    ).fetchall()
    return [r["name"] for r in rows]


def search_tags(conn: sqlite3.Connection, prefix: str = "", limit: int = 12) -> list[str]:
    """Return tag names matching a search prefix for autocomplete."""
    q = f"%{prefix.strip()}%" if prefix.strip() else "%"
    rows = conn.execute(
        "SELECT name FROM tags WHERE name LIKE ? ORDER BY name COLLATE NOCASE LIMIT ?",
        (q, limit),
    ).fetchall()
    return [r["name"] for r in rows]


def _attach_relations(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict]:
    """Convert video rows to dicts and attach performers and tags (with id and name)."""
    if not rows:
        return []

    videos: list[dict] = []
    video_ids = [int(r["id"]) for r in rows]
    placeholders = ",".join("?" for _ in video_ids)

    perf_map: dict[int, list[dict]] = {vid: [] for vid in video_ids}
    for r in conn.execute(
        f"""
        SELECT vp.video_id, p.id, p.name
        FROM video_performers vp
        JOIN performers p ON p.id = vp.performer_id
        WHERE vp.video_id IN ({placeholders})
        ORDER BY p.name COLLATE NOCASE
        """,
        video_ids,
    ).fetchall():
        perf_map[int(r["video_id"])].append({"id": int(r["id"]), "name": r["name"]})

    tag_map: dict[int, list[dict]] = {vid: [] for vid in video_ids}
    for r in conn.execute(
        f"""
        SELECT vt.video_id, t.id, t.name
        FROM video_tags vt
        JOIN tags t ON t.id = vt.tag_id
        WHERE vt.video_id IN ({placeholders})
        ORDER BY t.name COLLATE NOCASE
        """,
        video_ids,
    ).fetchall():
        tag_map[int(r["video_id"])].append({"id": int(r["id"]), "name": r["name"]})

    sources_map: dict[int, list[dict]] = {vid: [] for vid in video_ids}
    for r in conn.execute(
        f"""
        SELECT id, video_id, url, site, is_primary
        FROM video_urls
        WHERE video_id IN ({placeholders})
        ORDER BY is_primary DESC, id ASC
        """,
        video_ids,
    ).fetchall():
        sources_map[int(r["video_id"])].append(
            {
                "id": int(r["id"]),
                "url": r["url"],
                "site": r["site"],
                "is_primary": int(r["is_primary"]),
            }
        )

    for row in rows:
        vid = int(row["id"])
        video = dict(row)
        video["performers"] = perf_map[vid]
        video["tags"] = tag_map[vid]
        video["sources"] = sources_map[vid] or [
            {"id": 0, "url": video["url"], "site": video["site"], "is_primary": 1}
        ]
        videos.append(video)
    return videos


def list_recent_videos(conn: sqlite3.Connection, limit: int = 24) -> list[dict]:
    """Return recently added non-deleted videos with performers and tags attached."""
    rows = conn.execute(
        "SELECT * FROM videos WHERE deleted_at IS NULL ORDER BY date_added DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return _attach_relations(conn, rows)


def _build_video_where(
    *,
    q: str = "",
    performer: str = "",
    tag: str = "",
    site: str = "",
    favorites_only: bool = False,
    watched_filter: str = "all",
    link_status: str = "",
) -> tuple[str, list[object]]:
    """Build parameterized WHERE clause for active (non-trashed) videos."""
    where_clauses: list[str] = ["v.deleted_at IS NULL"]
    params: list[object] = []

    if q.strip():
        like = f"%{q.strip()}%"
        where_clauses.append(
            """
            (
                v.title LIKE ?
                OR v.notes LIKE ?
                OR v.site LIKE ?
                OR EXISTS (
                    SELECT 1 FROM video_performers vp
                    JOIN performers p ON p.id = vp.performer_id
                    WHERE vp.video_id = v.id AND p.name LIKE ?
                )
                OR EXISTS (
                    SELECT 1 FROM video_tags vt
                    JOIN tags t ON t.id = vt.tag_id
                    WHERE vt.video_id = v.id AND t.name LIKE ?
                )
            )
            """
        )
        params.extend([like, like, like, like, like])

    if performer.strip():
        where_clauses.append(
            """
            EXISTS (
                SELECT 1 FROM video_performers vp
                JOIN performers p ON p.id = vp.performer_id
                WHERE vp.video_id = v.id AND p.name = ?
            )
            """
        )
        params.append(performer.strip())

    if tag.strip():
        where_clauses.append(
            """
            EXISTS (
                SELECT 1 FROM video_tags vt
                JOIN tags t ON t.id = vt.tag_id
                WHERE vt.video_id = v.id AND t.name = ?
            )
            """
        )
        params.append(tag.strip())

    if site.strip():
        where_clauses.append("v.site = ?")
        params.append(site.strip())

    if favorites_only:
        where_clauses.append("v.favorite = 1")

    if watched_filter == "watched":
        where_clauses.append("v.watched = 1")
    elif watched_filter == "unwatched":
        where_clauses.append("v.watched = 0")

    if link_status.strip():
        where_clauses.append("v.link_status = ?")
        params.append(link_status.strip())

    return f"WHERE {' AND '.join(where_clauses)}", params


def query_videos(
    conn: sqlite3.Connection,
    *,
    q: str = "",
    performer: str = "",
    tag: str = "",
    site: str = "",
    favorites_only: bool = False,
    watched_filter: str = "all",
    link_status: str = "",
    sort: str = "newest",
    page: int = 1,
    per_page: int = 24,
) -> dict:
    """Filter, sort, and paginate videos for the library grid."""
    where_sql, params = _build_video_where(
        q=q,
        performer=performer,
        tag=tag,
        site=site,
        favorites_only=favorites_only,
        watched_filter=watched_filter,
        link_status=link_status,
    )

    sort_map = {
        "newest": "v.date_added DESC, v.id DESC",
        "rating": "v.rating DESC, v.date_added DESC, v.id DESC",
        "most_watched": "v.watch_count DESC, v.last_watched DESC, v.id DESC",
        "random": "RANDOM()",
    }
    order_sql = sort_map.get(sort, sort_map["newest"])

    total = int(
        conn.execute(f"SELECT COUNT(*) FROM videos v {where_sql}", params).fetchone()[0]
    )
    total_pages = max(1, (total + per_page - 1) // per_page)
    current_page = max(1, min(page, total_pages))
    offset = (current_page - 1) * per_page

    rows = conn.execute(
        f"SELECT v.* FROM videos v {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
        [*params, per_page, offset],
    ).fetchall()

    return {
        "videos": _attach_relations(conn, rows),
        "total": total,
        "page": current_page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


def get_filtered_video_ids(
    conn: sqlite3.Connection,
    *,
    q: str = "",
    performer: str = "",
    tag: str = "",
    site: str = "",
    favorites_only: bool = False,
    watched_filter: str = "all",
) -> list[int]:
    """Return all active video IDs matching the current filter."""
    where_sql, params = _build_video_where(
        q=q,
        performer=performer,
        tag=tag,
        site=site,
        favorites_only=favorites_only,
        watched_filter=watched_filter,
    )
    rows = conn.execute(f"SELECT v.id FROM videos v {where_sql}", params).fetchall()
    return [int(r["id"]) for r in rows]


def get_filter_options(conn: sqlite3.Connection) -> dict:
    """Return lists of performers, tags, and sites for filter dropdowns."""
    performers = [
        r["name"]
        for r in conn.execute("SELECT name FROM performers ORDER BY name COLLATE NOCASE").fetchall()
    ]
    tags = [
        r["name"]
        for r in conn.execute("SELECT name FROM tags ORDER BY name COLLATE NOCASE").fetchall()
    ]
    sites = [
        r["site"]
        for r in conn.execute(
            "SELECT DISTINCT site FROM videos WHERE site != '' AND deleted_at IS NULL ORDER BY site COLLATE NOCASE"
        ).fetchall()
    ]
    return {"performers": performers, "tags": tags, "sites": sites}


def list_performers_with_counts(conn: sqlite3.Connection) -> list[dict]:
    """Return all performers with their active video counts."""
    rows = conn.execute(
        """
        SELECT p.id, p.name, COUNT(v.id) AS video_count
        FROM performers p
        LEFT JOIN video_performers vp ON vp.performer_id = p.id
        LEFT JOIN videos v ON v.id = vp.video_id AND v.deleted_at IS NULL
        GROUP BY p.id
        ORDER BY p.name COLLATE NOCASE
        """
    ).fetchall()
    return [dict(r) for r in rows]


def list_tags_with_counts(conn: sqlite3.Connection) -> list[dict]:
    """Return all tags with their active video counts."""
    rows = conn.execute(
        """
        SELECT t.id, t.name, COUNT(v.id) AS video_count
        FROM tags t
        LEFT JOIN video_tags vt ON vt.tag_id = t.id
        LEFT JOIN videos v ON v.id = vt.video_id AND v.deleted_at IS NULL
        GROUP BY t.id
        ORDER BY t.name COLLATE NOCASE
        """
    ).fetchall()
    return [dict(r) for r in rows]


def get_performer(conn: sqlite3.Connection, performer_id: int) -> Optional[dict]:
    row = conn.execute("SELECT id, name FROM performers WHERE id = ?", (performer_id,)).fetchone()
    return dict(row) if row else None


def get_tag(conn: sqlite3.Connection, tag_id: int) -> Optional[dict]:
    row = conn.execute("SELECT id, name FROM tags WHERE id = ?", (tag_id,)).fetchone()
    return dict(row) if row else None


def rename_named_item(
    conn: sqlite3.Connection, table: str, item_id: int, new_name: str
) -> tuple[bool, str]:
    """Rename a performer or tag. Returns (ok, message)."""
    cleaned = " ".join(new_name.strip().split())
    if not cleaned:
        return False, "Name cannot be empty."

    existing = conn.execute(
        f"SELECT id FROM {table} WHERE name = ? AND id != ?", (cleaned, item_id)
    ).fetchone()
    if existing:
        return False, f'"{cleaned}" already exists. Use Merge to combine them.'

    conn.execute(f"UPDATE {table} SET name = ? WHERE id = ?", (cleaned, item_id))
    return True, f'Renamed to "{cleaned}".'


def merge_named_items(
    conn: sqlite3.Connection,
    table: str,
    link_table: str,
    fk_col: str,
    source_id: int,
    target_id: int,
) -> tuple[bool, str]:
    """Merge source performer/tag into target, moving all video links."""
    if source_id == target_id:
        return False, "Source and target must be different."

    source = conn.execute(f"SELECT name FROM {table} WHERE id = ?", (source_id,)).fetchone()
    target = conn.execute(f"SELECT name FROM {table} WHERE id = ?", (target_id,)).fetchone()
    if not source or not target:
        return False, "Selected item not found."

    conn.execute(
        f"""
        INSERT OR IGNORE INTO {link_table} (video_id, {fk_col})
        SELECT video_id, ? FROM {link_table} WHERE {fk_col} = ?
        """,
        (target_id, source_id),
    )
    conn.execute(f"DELETE FROM {table} WHERE id = ?", (source_id,))
    return True, f'Merged "{source["name"]}" into "{target["name"]}".'


def delete_named_item(conn: sqlite3.Connection, table: str, item_id: int) -> None:
    """Delete a performer or tag (videos remain in the library)."""
    conn.execute(f"DELETE FROM {table} WHERE id = ?", (item_id,))


def record_watch(conn: sqlite3.Connection, video_id: int) -> Optional[str]:
    """Increment watch_count, mark watched=1, update last_watched, and return URL."""
    row = conn.execute("SELECT url FROM videos WHERE id = ?", (video_id,)).fetchone()
    if not row:
        return None
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """
        UPDATE videos
        SET watch_count = watch_count + 1,
            watched = 1,
            last_watched = ?
        WHERE id = ?
        """,
        (now_iso, video_id),
    )
    return str(row["url"])


def toggle_video_favorite(conn: sqlite3.Connection, video_id: int) -> Optional[dict]:
    """Flip favorite flag (0/1) and return updated video dict."""
    conn.execute(
        "UPDATE videos SET favorite = CASE WHEN favorite = 1 THEN 0 ELSE 1 END WHERE id = ?",
        (video_id,),
    )
    return get_video_by_id(conn, video_id)


def toggle_video_watched(conn: sqlite3.Connection, video_id: int) -> Optional[dict]:
    """Flip watched flag (0/1) and return updated video dict."""
    conn.execute(
        "UPDATE videos SET watched = CASE WHEN watched = 1 THEN 0 ELSE 1 END WHERE id = ?",
        (video_id,),
    )
    return get_video_by_id(conn, video_id)


def update_video(
    conn: sqlite3.Connection,
    video_id: int,
    *,
    url: str,
    title: str,
    thumbnail_path: str,
    duration: str = "",
    rating: int = 0,
    notes: str = "",
    favorite: bool = False,
    watched: bool = False,
    performers: list[str] | None = None,
    tags: list[str] | None = None,
) -> None:
    """Update an existing video and replace its performer/tag associations."""
    normalized_url = normalize_url(url)
    site = extract_site(normalized_url)
    clamped_rating = max(0, min(5, int(rating)))

    conn.execute(
        """
        UPDATE videos
        SET url = ?,
            title = ?,
            site = ?,
            thumbnail_path = ?,
            duration = ?,
            rating = ?,
            favorite = ?,
            watched = ?,
            notes = ?
        WHERE id = ?
        """,
        (
            normalized_url,
            title.strip() or normalized_url,
            site,
            thumbnail_path,
            duration.strip(),
            clamped_rating,
            1 if favorite else 0,
            1 if watched else 0,
            notes.strip(),
            video_id,
        ),
    )

    conn.execute("DELETE FROM video_performers WHERE video_id = ?", (video_id,))
    for performer_name in performers or []:
        pid = _get_or_create_named_item(conn, "performers", performer_name)
        conn.execute(
            "INSERT OR IGNORE INTO video_performers (video_id, performer_id) VALUES (?, ?)",
            (video_id, pid),
        )

    conn.execute("DELETE FROM video_tags WHERE video_id = ?", (video_id,))
    for tag_name in tags or []:
        tid = _get_or_create_named_item(conn, "tags", tag_name)
        conn.execute(
            "INSERT OR IGNORE INTO video_tags (video_id, tag_id) VALUES (?, ?)",
            (video_id, tid),
        )


def delete_video(conn: sqlite3.Connection, video_id: int) -> str:
    """Delete a video from the DB and return its thumbnail_path for cleanup."""
    row = conn.execute(
        "SELECT thumbnail_path FROM videos WHERE id = ?", (video_id,)
    ).fetchone()
    thumb = str(row["thumbnail_path"]) if row and row["thumbnail_path"] else ""
    conn.execute("DELETE FROM videos WHERE id = ?", (video_id,))
    return thumb


def export_all_videos(conn: sqlite3.Connection) -> list[dict]:
    """Return all non-deleted videos with performer and tag names for JSON/CSV export."""
    rows = conn.execute(
        "SELECT * FROM videos WHERE deleted_at IS NULL ORDER BY id ASC"
    ).fetchall()
    attached = _attach_relations(conn, rows)
    result: list[dict] = []
    for v in attached:
        v_copy = dict(v)
        v_copy["performers"] = [p["name"] for p in v["performers"]]
        v_copy["tags"] = [t["name"] for t in v["tags"]]
        result.append(v_copy)
    return result


# --- Soft Delete, Trash, and Bulk Edit ---


def soft_delete_videos(conn: sqlite3.Connection, video_ids: list[int]) -> int:
    """Move videos to Trash by setting deleted_at."""
    if not video_ids:
        return 0
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    placeholders = ",".join("?" for _ in video_ids)
    cur = conn.execute(
        f"UPDATE videos SET deleted_at = ? WHERE id IN ({placeholders}) AND deleted_at IS NULL",
        [now_iso, *video_ids],
    )
    return cur.rowcount


def restore_videos(conn: sqlite3.Connection, video_ids: list[int]) -> int:
    """Restore videos from Trash."""
    if not video_ids:
        return 0
    placeholders = ",".join("?" for _ in video_ids)
    cur = conn.execute(
        f"UPDATE videos SET deleted_at = NULL WHERE id IN ({placeholders})",
        video_ids,
    )
    return cur.rowcount


def permanently_delete_videos(conn: sqlite3.Connection, video_ids: list[int]) -> list[str]:
    """Permanently delete videos and return their thumbnail paths for file cleanup."""
    if not video_ids:
        return []
    placeholders = ",".join("?" for _ in video_ids)
    rows = conn.execute(
        f"SELECT thumbnail_path FROM videos WHERE id IN ({placeholders})",
        video_ids,
    ).fetchall()
    thumbs = [str(r["thumbnail_path"]) for r in rows if r["thumbnail_path"]]
    conn.execute(f"DELETE FROM videos WHERE id IN ({placeholders})", video_ids)
    return thumbs


def list_trash_videos(conn: sqlite3.Connection) -> list[dict]:
    """Return all soft-deleted videos ordered by deletion date descending."""
    rows = conn.execute(
        "SELECT * FROM videos WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC, id DESC"
    ).fetchall()
    return _attach_relations(conn, rows)


def purge_expired_trash(conn: sqlite3.Connection, retention_days: int = 30) -> list[str]:
    """Permanently delete trashed videos older than retention_days. Returns thumbnail paths."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(
        timespec="seconds"
    )
    rows = conn.execute(
        "SELECT id, thumbnail_path FROM videos WHERE deleted_at IS NOT NULL AND deleted_at < ?",
        (cutoff,),
    ).fetchall()
    if not rows:
        return []
    ids = [int(r["id"]) for r in rows]
    thumbs = [str(r["thumbnail_path"]) for r in rows if r["thumbnail_path"]]
    placeholders = ",".join("?" for _ in ids)
    conn.execute(f"DELETE FROM videos WHERE id IN ({placeholders})", ids)
    return thumbs


def empty_trash(conn: sqlite3.Connection) -> list[str]:
    """Permanently delete all videos currently in Trash. Returns thumbnail paths."""
    rows = conn.execute(
        "SELECT thumbnail_path FROM videos WHERE deleted_at IS NOT NULL"
    ).fetchall()
    thumbs = [str(r["thumbnail_path"]) for r in rows if r["thumbnail_path"]]
    conn.execute("DELETE FROM videos WHERE deleted_at IS NOT NULL")
    return thumbs


def bulk_update_videos(
    conn: sqlite3.Connection, video_ids: list[int], action: str, value: str = ""
) -> int:
    """Apply a bulk edit action to the given video IDs. Returns affected count."""
    if not video_ids:
        return 0
    placeholders = ",".join("?" for _ in video_ids)

    if action == "delete":
        return soft_delete_videos(conn, video_ids)
    if action == "favorite":
        return conn.execute(
            f"UPDATE videos SET favorite = 1 WHERE id IN ({placeholders})", video_ids
        ).rowcount
    if action == "unfavorite":
        return conn.execute(
            f"UPDATE videos SET favorite = 0 WHERE id IN ({placeholders})", video_ids
        ).rowcount
    if action == "watched":
        return conn.execute(
            f"UPDATE videos SET watched = 1 WHERE id IN ({placeholders})", video_ids
        ).rowcount
    if action == "unwatched":
        return conn.execute(
            f"UPDATE videos SET watched = 0 WHERE id IN ({placeholders})", video_ids
        ).rowcount

    if action == "add_tag":
        tags = parse_comma_list(value)
        for tag_name in tags:
            tid = _get_or_create_named_item(conn, "tags", tag_name)
            for vid in video_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO video_tags (video_id, tag_id) VALUES (?, ?)",
                    (vid, tid),
                )
        return len(video_ids)

    if action == "remove_tag":
        tags = parse_comma_list(value)
        for tag_name in tags:
            row = conn.execute(
                "SELECT id FROM tags WHERE name = ?", (tag_name,)
            ).fetchone()
            if row:
                tid = int(row["id"])
                conn.execute(
                    f"DELETE FROM video_tags WHERE tag_id = ? AND video_id IN ({placeholders})",
                    [tid, *video_ids],
                )
        return len(video_ids)

    if action == "add_performer":
        performers = parse_comma_list(value)
        for p_name in performers:
            pid = _get_or_create_named_item(conn, "performers", p_name)
            for vid in video_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO video_performers (video_id, performer_id) VALUES (?, ?)",
                    (vid, pid),
                )
        return len(video_ids)

    return 0


def import_video_records(conn: sqlite3.Connection, records: list[dict]) -> tuple[int, int]:
    """
    Import video dicts into the database, skipping duplicates by normalized URL.
    Returns (imported_count, skipped_count).
    """
    imported = 0
    skipped = 0
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for rec in records:
        if not isinstance(rec, dict):
            skipped += 1
            continue
        raw_url = str(rec.get("url") or "").strip()
        normalized = normalize_url(raw_url)
        if not normalized:
            skipped += 1
            continue

        if get_video_by_url(conn, normalized):
            skipped += 1
            continue

        title = str(rec.get("title") or "").strip() or normalized
        site = extract_site(normalized)
        thumb_path = str(rec.get("thumbnail_path") or "").strip()
        duration = str(rec.get("duration") or "").strip()
        try:
            rating = max(0, min(5, int(rec.get("rating") or 0)))
        except (TypeError, ValueError):
            rating = 0
        favorite = 1 if str(rec.get("favorite") or "").lower() in ("1", "true", "yes") else 0
        watched = 1 if str(rec.get("watched") or "").lower() in ("1", "true", "yes") else 0
        try:
            watch_count = max(0, int(rec.get("watch_count") or 0))
        except (TypeError, ValueError):
            watch_count = 0
        notes = str(rec.get("notes") or "").strip()
        date_added = str(rec.get("date_added") or "").strip() or now_iso
        last_watched = rec.get("last_watched") or None
        if last_watched == "":
            last_watched = None

        cursor = conn.execute(
            """
            INSERT INTO videos (
                url, title, site, thumbnail_path, duration,
                rating, favorite, watched, watch_count, notes, date_added, last_watched
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                normalized,
                title,
                site,
                thumb_path,
                duration,
                rating,
                favorite,
                watched,
                watch_count,
                notes,
                date_added,
                last_watched,
            ),
        )
        video_id = int(cursor.lastrowid)
        conn.execute(
            "INSERT OR IGNORE INTO video_urls (video_id, url, site, is_primary) VALUES (?, ?, ?, 1)",
            (video_id, normalized, site),
        )

        raw_perfs = rec.get("performers") or []
        if isinstance(raw_perfs, str):
            raw_perfs = parse_comma_list(raw_perfs)
        for p_name in raw_perfs:
            cleaned = " ".join(str(p_name).strip().split())
            if cleaned:
                pid = _get_or_create_named_item(conn, "performers", cleaned)
                conn.execute(
                    "INSERT OR IGNORE INTO video_performers (video_id, performer_id) VALUES (?, ?)",
                    (video_id, pid),
                )

        raw_tags = rec.get("tags") or []
        if isinstance(raw_tags, str):
            raw_tags = parse_comma_list(raw_tags)
        for t_name in raw_tags:
            cleaned = " ".join(str(t_name).strip().split())
            if cleaned:
                tid = _get_or_create_named_item(conn, "tags", cleaned)
                conn.execute(
                    "INSERT OR IGNORE INTO video_tags (video_id, tag_id) VALUES (?, ?)",
                    (video_id, tid),
                )

        imported += 1

    return imported, skipped
