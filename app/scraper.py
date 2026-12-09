"""
Metadata scraper and local thumbnail downloader.
Tries in order:
  (a) Open Graph / Twitter Card meta tags
  (b) JSON-LD VideoObject
  (c) <meta name="keywords">
  (d) yt-dlp extract_info(download=False) fallback

All network errors are caught gracefully so a failed fetch never crashes the app.
"""

import io
import json
import mimetypes
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin, urlparse
import uuid

from bs4 import BeautifulSoup
from PIL import Image, ImageOps
import requests
from yt_dlp import YoutubeDL

from app.config import THUMBS_DIR, ensure_directories
from app.sites import get_site_rule

REQUEST_TIMEOUT = 12
MAX_THUMB_BYTES = 10 * 1024 * 1024  # 10 MB safety limit

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}


def format_duration(raw: Any) -> str:
    """Convert seconds (int/float/str) or ISO 8601 duration (PT1H2M3S) into HH:MM:SS or MM:SS."""
    if raw is None or raw == "":
        return ""

    if isinstance(raw, (int, float)):
        total = int(round(raw))
        if total <= 0:
            return ""
        hours, rem = divmod(total, 3600)
        minutes, seconds = divmod(rem, 60)
        if hours > 0:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    text = str(raw).strip()
    if text.isdigit():
        return format_duration(int(text))

    # Parse ISO 8601 duration like PT12M34S or PT1H02M03S
    match = re.fullmatch(
        r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?",
        text,
        re.IGNORECASE,
    )
    if match and any(match.groups()):
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2) or 0)
        seconds = int(float(match.group(3) or 0))
        return format_duration(hours * 3600 + minutes * 60 + seconds)

    return text


def _dedupe_list(items: list[str]) -> list[str]:
    """Preserve order while removing case-insensitive duplicates and blanks."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        cleaned = " ".join(str(item).strip().split())
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def _meta_content(soup: BeautifulSoup, attr_name: str, attr_value: str) -> str:
    """Read the content attribute of a matching <meta> tag."""
    tag = soup.find("meta", attrs={attr_name: attr_value})
    if tag and tag.get("content"):
        return str(tag["content"]).strip()
    return ""


def _extract_names_from_ld(value: Any) -> list[str]:
    """Extract person/creator names from JSON-LD actor/creator/author fields."""
    names: list[str] = []
    if isinstance(value, str):
        names.append(value)
    elif isinstance(value, dict):
        if value.get("name"):
            names.append(str(value["name"]))
    elif isinstance(value, list):
        for item in value:
            names.extend(_extract_names_from_ld(item))
    return names


def _find_video_objects(data: Any) -> list[dict]:
    """Recursively find JSON-LD dicts with @type == VideoObject."""
    found: list[dict] = []
    if isinstance(data, dict):
        ld_type = data.get("@type", "")
        types = ld_type if isinstance(ld_type, list) else [ld_type]
        if any(str(t).lower() == "videoobject" for t in types):
            found.append(data)
        if "@graph" in data:
            found.extend(_find_video_objects(data["@graph"]))
    elif isinstance(data, list):
        for item in data:
            found.extend(_find_video_objects(item))
    return found


def _parse_html_metadata(html: str, page_url: str) -> dict:
    """Extract metadata from HTML using (a) OG/Twitter, (b) JSON-LD, (c) meta keywords."""
    soup = BeautifulSoup(html, "html.parser")
    title = ""
    thumbnail_url = ""
    duration = ""
    tags: list[str] = []
    performers: list[str] = []

    # (a) Open Graph & Twitter Card tags
    title = (
        _meta_content(soup, "property", "og:title")
        or _meta_content(soup, "name", "twitter:title")
    )
    raw_thumb = (
        _meta_content(soup, "property", "og:image")
        or _meta_content(soup, "property", "og:image:secure_url")
        or _meta_content(soup, "name", "twitter:image")
        or _meta_content(soup, "name", "twitter:image:src")
    )
    if raw_thumb:
        thumbnail_url = urljoin(page_url, raw_thumb)

    raw_dur = (
        _meta_content(soup, "property", "og:video:duration")
        or _meta_content(soup, "property", "video:duration")
    )
    if raw_dur:
        duration = format_duration(raw_dur)

    for tag in soup.find_all("meta", attrs={"property": re.compile(r"^(og:)?video:tag$")}):
        if tag.get("content"):
            tags.append(str(tag["content"]))

    # (b) JSON-LD VideoObject
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_json = script.string or script.get_text()
        if not raw_json or not raw_json.strip():
            continue
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            continue

        for vo in _find_video_objects(parsed):
            if not title and vo.get("name"):
                title = str(vo["name"]).strip()
            if not thumbnail_url and vo.get("thumbnailUrl"):
                thumb_val = vo["thumbnailUrl"]
                if isinstance(thumb_val, list) and thumb_val:
                    thumb_val = thumb_val[0]
                if isinstance(thumb_val, dict):
                    thumb_val = thumb_val.get("url") or thumb_val.get("contentUrl") or ""
                if thumb_val:
                    thumbnail_url = urljoin(page_url, str(thumb_val).strip())
            if not duration and vo.get("duration"):
                duration = format_duration(vo["duration"])
            if vo.get("keywords"):
                kw = vo["keywords"]
                if isinstance(kw, list):
                    tags.extend(str(k) for k in kw)
                else:
                    tags.extend(str(kw).split(","))
            for field in ("actor", "actors", "creator", "author"):
                if vo.get(field):
                    performers.extend(_extract_names_from_ld(vo[field]))

    # (c) <meta name="keywords"> and <title> fallback
    meta_keywords = _meta_content(soup, "name", "keywords")
    if meta_keywords:
        tags.extend(meta_keywords.split(","))

    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()

    # (d-pre) Custom per-site CSS selectors from app/sites.py
    site_rule = get_site_rule(page_url)
    if site_rule:
        for sel in site_rule.get("performers", []):
            for el in soup.select(sel):
                txt = el.get_text(" ", strip=True)
                if txt:
                    performers.append(txt)

        for sel in site_rule.get("tags", []):
            for el in soup.select(sel):
                txt = el.get_text(" ", strip=True)
                if txt:
                    tags.append(txt)

        if site_rule.get("title"):
            el = soup.select_one(site_rule["title"])
            if el and el.get_text(strip=True):
                title = el.get_text(" ", strip=True)

        if site_rule.get("duration"):
            el = soup.select_one(site_rule["duration"])
            if el and el.get_text(strip=True):
                duration = format_duration(el.get_text(strip=True))

        if site_rule.get("thumbnail"):
            el = soup.select_one(site_rule["thumbnail"])
            if el:
                src = el.get("src") or el.get("content") or ""
                if src:
                    thumbnail_url = urljoin(page_url, str(src).strip())

    return {
        "title": title,
        "thumbnail_url": thumbnail_url,
        "duration": duration,
        "tags": _dedupe_list(tags),
        "performers": _dedupe_list(performers),
    }


def _fetch_with_ytdlp(url: str) -> dict:
    """Fallback metadata extraction using yt-dlp without downloading the video."""
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": REQUEST_TIMEOUT,
        "http_headers": BROWSER_HEADERS,
    }
    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not isinstance(info, dict):
        return {}

    performers: list[str] = []
    for key in ("uploader", "channel", "creator", "artist"):
        val = info.get(key)
        if val and isinstance(val, str):
            performers.append(val)
    if isinstance(info.get("cast"), list):
        performers.extend(str(c) for c in info["cast"] if c)

    tags: list[str] = []
    if isinstance(info.get("tags"), list):
        tags.extend(str(t) for t in info["tags"] if t)
    if isinstance(info.get("categories"), list):
        tags.extend(str(c) for c in info["categories"] if c)

    return {
        "title": str(info.get("title") or "").strip(),
        "thumbnail_url": str(info.get("thumbnail") or "").strip(),
        "duration": format_duration(info.get("duration")),
        "tags": _dedupe_list(tags),
        "performers": _dedupe_list(performers),
    }


def fetch_metadata(url: str) -> dict:
    """
    Fetch video metadata for a URL without crashing on errors.
    Returns title, thumbnail_url, duration, tags, performers, source, and warning.
    """
    result = {
        "title": "",
        "thumbnail_url": "",
        "duration": "",
        "tags": [],
        "performers": [],
        "source": "",
        "warning": "",
    }

    html_error = ""
    try:
        resp = requests.get(
            url,
            headers=BROWSER_HEADERS,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
        resp.raise_for_status()
        html_data = _parse_html_metadata(resp.text, resp.url)
        result.update(html_data)
        if result["title"] or result["thumbnail_url"]:
            result["source"] = "page metadata"
    except Exception as exc:
        html_error = str(exc)

    # (d) Fallback to yt-dlp if key fields are still missing
    needs_fallback = not (result["title"] and result["thumbnail_url"])
    if needs_fallback:
        try:
            ydl_data = _fetch_with_ytdlp(url)
            if ydl_data:
                if not result["title"] and ydl_data.get("title"):
                    result["title"] = ydl_data["title"]
                if not result["thumbnail_url"] and ydl_data.get("thumbnail_url"):
                    result["thumbnail_url"] = ydl_data["thumbnail_url"]
                if not result["duration"] and ydl_data.get("duration"):
                    result["duration"] = ydl_data["duration"]
                result["tags"] = _dedupe_list(result["tags"] + ydl_data.get("tags", []))
                result["performers"] = _dedupe_list(
                    result["performers"] + ydl_data.get("performers", [])
                )
                result["source"] = (
                    "page metadata + yt-dlp" if result["source"] else "yt-dlp"
                )
        except Exception as exc:
            if html_error and not result["title"] and not result["thumbnail_url"]:
                result["warning"] = (
                    f"Could not auto-fetch metadata ({html_error}; yt-dlp: {exc}). "
                    "You can still fill in the details manually below."
                )
            elif not result["title"] and not result["thumbnail_url"]:
                result["warning"] = (
                    "No metadata found on this page. "
                    "You can still fill in the details manually below."
                )

    if not result["title"] and not result["thumbnail_url"] and not result["warning"]:
        result["warning"] = (
            "Could not extract title or thumbnail automatically. "
            "Fill in the fields manually below."
        )

    return result


def _guess_image_ext(url: str, content_type: str) -> str:
    """Pick a safe image extension from Content-Type or URL path."""
    if content_type:
        mime = content_type.split(";", 1)[0].strip().lower()
        ext = mimetypes.guess_extension(mime) or ""
        if ext == ".jpe":
            ext = ".jpg"
        if ext in ALLOWED_IMAGE_EXTS:
            return ext

    path_ext = Path(urlparse(url).path).suffix.lower()
    if path_ext in ALLOWED_IMAGE_EXTS:
        return path_ext
    return ".jpg"


def save_thumbnail_bytes(raw_bytes: bytes, fallback_ext: str = ".jpg") -> str:
    """
    Convert raw image bytes to WebP (max width 480px, quality 80) and save to data/thumbs/.
    Falls back to saving the original bytes only if Pillow conversion fails.
    """
    ensure_directories()
    if not raw_bytes or len(raw_bytes) > MAX_THUMB_BYTES:
        return ""

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                img = img.convert("RGBA")
            elif img.mode != "RGB":
                img = img.convert("RGB")

            max_width = 480
            if img.width > max_width:
                new_height = max(1, round(img.height * (max_width / img.width)))
                img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)

            filename = f"{uuid.uuid4().hex}.webp"
            dest = THUMBS_DIR / filename
            img.save(dest, format="WEBP", quality=80, method=4)
            if dest.exists() and dest.stat().st_size > 0:
                return filename
    except Exception:
        pass

    # Fallback: keep original format if WebP conversion failed
    ext = fallback_ext if fallback_ext in ALLOWED_IMAGE_EXTS else ".jpg"
    filename = f"{uuid.uuid4().hex}{ext}"
    dest = THUMBS_DIR / filename
    dest.write_bytes(raw_bytes)
    return filename


def convert_existing_thumbnail(filename: str) -> Optional[tuple[str, int]]:
    """
    Convert an existing non-WebP thumbnail in data/thumbs/ to WebP (max 480px, quality 80).
    Returns (new_filename, bytes_saved) on success, or None if skipped/failed.
    Removes the old file only after a successful WebP conversion.
    """
    safe_name = Path(filename).name
    if not safe_name or safe_name.lower().endswith(".webp"):
        return None

    src = THUMBS_DIR / safe_name
    if not src.exists() or not src.is_file():
        return None

    try:
        old_size = src.stat().st_size
        raw_bytes = src.read_bytes()
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                img = img.convert("RGBA")
            elif img.mode != "RGB":
                img = img.convert("RGB")

            max_width = 480
            if img.width > max_width:
                new_height = max(1, round(img.height * (max_width / img.width)))
                img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)

            new_filename = f"{uuid.uuid4().hex}.webp"
            dest = THUMBS_DIR / new_filename
            img.save(dest, format="WEBP", quality=80, method=4)
            if not dest.exists() or dest.stat().st_size == 0:
                dest.unlink(missing_ok=True)
                return None

            new_size = dest.stat().st_size
            src.unlink(missing_ok=True)
            return new_filename, old_size - new_size
    except Exception:
        return None


def download_thumbnail(image_url: str, referer_url: str = "") -> str:
    """
    Download a remote thumbnail image, convert to WebP, and save into data/thumbs/.
    Returns the saved filename (relative to data/thumbs/) or '' on failure.
    """
    image_url = image_url.strip()
    if not image_url:
        return ""

    ensure_directories()
    headers = dict(BROWSER_HEADERS)
    if referer_url:
        headers["Referer"] = referer_url

    try:
        resp = requests.get(
            image_url,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            stream=True,
            allow_redirects=True,
        )
        resp.raise_for_status()

        content_type = resp.headers.get("Content-Type", "")
        if content_type and not content_type.lower().startswith("image/"):
            # Some CDNs return application/octet-stream for images; allow if URL looks like an image
            if "octet-stream" not in content_type.lower():
                return ""

        chunks: list[bytes] = []
        total_bytes = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total_bytes += len(chunk)
            if total_bytes > MAX_THUMB_BYTES:
                return ""
            chunks.append(chunk)

        if not chunks:
            return ""

        ext = _guess_image_ext(image_url, content_type)
        return save_thumbnail_bytes(b"".join(chunks), fallback_ext=ext)
    except Exception:
        return ""


async def save_uploaded_thumbnail(upload_file: Any) -> str:
    """
    Save an uploaded thumbnail image file as WebP into data/thumbs/.
    Returns the saved filename (relative to data/thumbs/) or '' if empty/invalid.
    """
    if not upload_file or not getattr(upload_file, "filename", ""):
        return ""

    ensure_directories()
    raw_ext = Path(upload_file.filename).suffix.lower()
    ext = raw_ext if raw_ext in ALLOWED_IMAGE_EXTS else ".jpg"

    data = await upload_file.read()
    return save_thumbnail_bytes(data, fallback_ext=ext)
