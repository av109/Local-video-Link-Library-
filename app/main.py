"""
Main FastAPI application for the local-only Video Bookmark Library.
Binds strictly to 127.0.0.1 and stores all data locally in data/.
"""

from contextlib import asynccontextmanager
import base64
import csv
from datetime import date
import hashlib
import hmac
import io
import json
import mimetypes
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from typing import Optional
from urllib.parse import quote_plus
import zipfile

from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import uvicorn

from app.bulk import get_bulk_job, retry_bulk_item, start_bulk_job
from app.config import (
    DB_PATH,
    LOCAL_HOST,
    STATIC_DIR,
    TEMPLATES_DIR,
    THUMBS_DIR,
    ensure_directories,
    get_session_secret,
    load_config,
    save_config,
)
from app.downloader import (
    cancel_download_task,
    delete_local_video_file,
    format_bytes,
    get_disk_space_info,
    is_ffmpeg_installed,
    list_download_tasks,
    list_formats,
    retry_download_task,
    start_download,
)
from app.duplicates import (
    find_duplicate_pairs,
    find_likely_duplicates_for_candidate,
    ignore_duplicate_pair,
    merge_videos,
)
from app.link_checker import (
    get_link_check_job,
    maybe_run_scheduled_link_check,
    start_link_check,
)
from app.models import (
    backup_database,
    bulk_update_videos,
    create_video,
    db_session,
    delete_named_item,
    empty_trash,
    export_all_videos,
    get_filter_options,
    get_filtered_video_ids,
    get_performer,
    get_tag,
    get_video_by_id,
    get_video_by_url,
    import_video_records,
    init_db,
    list_performers_with_counts,
    list_tags_with_counts,
    list_trash_videos,
    merge_named_items,
    normalize_url,
    parse_comma_list,
    permanently_delete_videos,
    purge_expired_trash,
    query_videos,
    record_watch,
    rename_named_item,
    restore_videos,
    search_performers,
    search_tags,
    soft_delete_videos,
    toggle_video_favorite,
    toggle_video_watched,
    update_video,
)
from app.scraper import (
    convert_existing_thumbnail,
    download_thumbnail,
    fetch_metadata,
    save_thumbnail_bytes,
    save_uploaded_thumbnail,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize local folders, run safe migrations, purge expired trash, and run scheduled checks."""
    ensure_directories()
    init_db()
    cfg = load_config()
    with db_session() as conn:
        expired_thumbs = purge_expired_trash(
            conn, retention_days=int(cfg.get("trash_retention_days", 30))
        )
    for thumb in expired_thumbs:
        (THUMBS_DIR / Path(thumb).name).unlink(missing_ok=True)
    maybe_run_scheduled_link_check()
    yield


app = FastAPI(title="Local Video Library", lifespan=lifespan)

# Narrow CORS: only local origins and browser extensions (no wildcard)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?|chrome-extension://.*|moz-extension://.*)$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Token"],
)

# Ensure directories exist before mounting static/thumbs paths
ensure_directories()
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

SESSION_COOKIE_NAME = "vlib_session"


def _make_session_token(secret: str) -> str:
    """Create a simple HMAC-signed session token."""
    return hmac.new(secret.encode("utf-8"), b"unlocked", hashlib.sha256).hexdigest()


def _is_authenticated(request: Request) -> bool:
    """Return True if no lock is configured or the session cookie is valid."""
    cfg = load_config()
    pin = cfg["pin_or_password"]
    if not pin:
        return True
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    expected = _make_session_token(get_session_secret())
    return hmac.compare_digest(token, expected)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Enforce optional PIN/password lock for UI and X-API-Token for /api/*."""
    path = request.url.path
    if request.method == "OPTIONS":
        return await call_next(request)
    if path.startswith("/static/") or path == "/login":
        return await call_next(request)

    if path.startswith("/api/"):
        token = request.headers.get("X-API-Token", "").strip()
        expected_token = load_config().get("api_token", "")
        if token and expected_token and hmac.compare_digest(token, expected_token):
            return await call_next(request)
        if _is_authenticated(request) and path.startswith("/api/autocomplete/"):
            return await call_next(request)
        return JSONResponse({"detail": "Invalid or missing X-API-Token"}, status_code=401)

    if not _is_authenticated(request):
        return RedirectResponse(url="/login", status_code=303)

    return await call_next(request)


@app.get("/thumbs/{filename}")
async def serve_thumbnail(filename: str):
    """Serve locally cached thumbnails with long-lived immutable cache headers."""
    safe_name = Path(filename).name
    file_path = THUMBS_DIR / safe_name
    if not safe_name or not file_path.exists() or not file_path.is_file():
        return Response(status_code=404)
    return FileResponse(
        file_path,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Render PIN/password unlock page."""
    if _is_authenticated(request):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": ""},
    )


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, password: str = Form("")):
    """Verify PIN/password and set a local session cookie."""
    cfg = load_config()
    expected_pin = cfg["pin_or_password"]
    if not expected_pin or hmac.compare_digest(password, expected_pin):
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=_make_session_token(get_session_secret()),
            httponly=True,
            samesite="lax",
        )
        return response

    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": "Incorrect PIN or password."},
        status_code=401,
    )


@app.post("/logout")
async def logout():
    """Clear session cookie."""
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME)
    return response


@app.get("/", response_class=HTMLResponse)
async def home(
    request: Request,
    q: str = "",
    performer: str = "",
    tag: str = "",
    site: str = "",
    favorites: str = "",
    watched: str = "all",
    link_status: str = "",
    sort: str = "newest",
    page: int = Query(1, ge=1),
    added: Optional[str] = None,
):
    """Home page with filters, sorting, and HTMX pagination."""
    favorites_only = favorites in ("1", "true", "on")
    with db_session() as conn:
        result = query_videos(
            conn,
            q=q,
            performer=performer,
            tag=tag,
            site=site,
            favorites_only=favorites_only,
            watched_filter=watched,
            link_status=link_status,
            sort=sort,
            page=page,
            per_page=24,
        )
        filter_options = get_filter_options(conn)

    context = {
        "videos": result["videos"],
        "total": result["total"],
        "page": result["page"],
        "total_pages": result["total_pages"],
        "q": q,
        "performer": performer,
        "tag": tag,
        "site": site,
        "favorites_only": favorites_only,
        "watched": watched,
        "link_status": link_status,
        "sort": sort,
        "filter_options": filter_options,
        "added": added == "1",
        "has_lock": bool(load_config()["pin_or_password"]),
        "pagination_base": "/",
    }

    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") == "video-grid-section"
    ):
        return templates.TemplateResponse(
            request=request,
            name="partials/video_grid.html",
            context=context,
        )

    return templates.TemplateResponse(
        request=request,
        name="home.html",
        context=context,
    )


@app.get("/add", response_class=HTMLResponse)
async def add_page(
    request: Request,
    url: str = "",
    title: str = "",
    thumb: str = "",
    tags: str = "",
):
    """Render the Add Video page (optionally prefilled via query params)."""
    normalized = normalize_url(url) if url else ""
    duplicate_video = None
    if normalized:
        with db_session() as conn:
            duplicate_video = get_video_by_url(conn, normalized)

    cfg = load_config()
    return templates.TemplateResponse(
        request=request,
        name="add.html",
        context={
            "url": normalized or url,
            "title": title,
            "thumbnail_url": thumb,
            "duration": "",
            "performers_str": "",
            "tags_str": tags,
            "rating": 0,
            "notes": "",
            "source": "",
            "warning": "",
            "error": "",
            "duplicate_video": duplicate_video,
            "show_form": bool(url or title or thumb or tags),
            "has_lock": bool(cfg["pin_or_password"]),
        },
    )


@app.post("/add/fetch", response_class=HTMLResponse)
async def add_fetch(request: Request, url: str = Form("")):
    """HTMX endpoint: fetch metadata for a URL and return the prefilled form partial."""
    normalized = normalize_url(url)
    if not normalized:
        return templates.TemplateResponse(
            request=request,
            name="partials/add_form.html",
            context={
                "url": url,
                "title": "",
                "thumbnail_url": "",
                "duration": "",
                "performers_str": "",
                "tags_str": "",
                "rating": 0,
                "notes": "",
                "source": "",
                "warning": "",
                "error": "Please enter a valid video URL first.",
                "duplicate_video": None,
            },
        )

    with db_session() as conn:
        duplicate_video = get_video_by_url(conn, normalized)

    meta = await run_in_threadpool(fetch_metadata, normalized)
    with db_session() as conn:
        likely_duplicates = find_likely_duplicates_for_candidate(
            conn,
            title=meta["title"],
            duration=meta["duration"],
            performers=meta["performers"],
        )

    return templates.TemplateResponse(
        request=request,
        name="partials/add_form.html",
        context={
            "url": normalized,
            "title": meta["title"],
            "thumbnail_url": meta["thumbnail_url"],
            "duration": meta["duration"],
            "performers_str": ", ".join(meta["performers"]),
            "tags_str": ", ".join(meta["tags"]),
            "rating": 0,
            "notes": "",
            "source": meta["source"],
            "warning": meta["warning"],
            "error": "",
            "duplicate_video": duplicate_video,
            "likely_duplicates": likely_duplicates,
        },
    )


@app.post("/add", response_class=HTMLResponse)
async def add_save(
    request: Request,
    url: str = Form(""),
    title: str = Form(""),
    thumbnail_url: str = Form(""),
    thumbnail_file: Optional[UploadFile] = File(None),
    duration: str = Form(""),
    performers: str = Form(""),
    tags: str = Form(""),
    rating: int = Form(0),
    notes: str = Form(""),
):
    """Save a new video, download/save its thumbnail locally, and warn on duplicates."""
    normalized = normalize_url(url)
    cfg = load_config()

    def _render_error(err_msg: str, dup_video: Optional[dict] = None):
        return templates.TemplateResponse(
            request=request,
            name="add.html",
            context={
                "url": normalized or url,
                "title": title,
                "thumbnail_url": thumbnail_url,
                "duration": duration,
                "performers_str": performers,
                "tags_str": tags,
                "rating": rating,
                "notes": notes,
                "source": "",
                "warning": "",
                "error": err_msg,
                "duplicate_video": dup_video,
                "show_form": True,
                "has_lock": bool(cfg["pin_or_password"]),
            },
            status_code=400,
        )

    if not normalized:
        return _render_error("A valid video URL is required.")

    with db_session() as conn:
        existing = get_video_by_url(conn, normalized)
    if existing:
        if existing.get("deleted_at"):
            return _render_error(
                f'This video URL is currently in your Trash ("{existing["title"]}"). Restore it from Trash instead.',
                dup_video=existing,
            )
        return _render_error(
            f"This video URL is already in your library as \"{existing['title']}\".",
            dup_video=existing,
        )

    # Save uploaded image first; otherwise download thumbnail_url locally
    thumb_filename = ""
    if thumbnail_file and thumbnail_file.filename:
        thumb_filename = await save_uploaded_thumbnail(thumbnail_file)
    elif thumbnail_url.strip():
        thumb_filename = await run_in_threadpool(
            download_thumbnail, thumbnail_url.strip(), normalized
        )

    performer_list = parse_comma_list(performers)
    tag_list = parse_comma_list(tags)

    with db_session() as conn:
        create_video(
            conn,
            url=normalized,
            title=title or normalized,
            thumbnail_path=thumb_filename,
            duration=duration,
            rating=rating,
            notes=notes,
            performers=performer_list,
            tags=tag_list,
        )

    return RedirectResponse(url="/?added=1", status_code=303)


@app.get("/api/autocomplete/performers")
async def autocomplete_performers(q: str = Query("")):
    """Return matching performer names for comma-separated autocomplete."""
    with db_session() as conn:
        names = search_performers(conn, q)
    return JSONResponse(names)


@app.get("/api/autocomplete/tags")
async def autocomplete_tags(q: str = Query("")):
    """Return matching tag names for comma-separated autocomplete."""
    with db_session() as conn:
        names = search_tags(conn, q)
    return JSONResponse(names)


# --- Performers & Tags Index / Detail / Management ---


@app.get("/performers", response_class=HTMLResponse)
async def performers_index(request: Request, msg: str = "", err: str = ""):
    """List all performers with counts and rename/merge/delete controls."""
    with db_session() as conn:
        items = list_performers_with_counts(conn)
    return templates.TemplateResponse(
        request=request,
        name="taxonomy_index.html",
        context={
            "kind": "performers",
            "title": "Performers",
            "singular": "Performer",
            "items": items,
            "msg": msg,
            "err": err,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.get("/performers/{performer_id}", response_class=HTMLResponse)
async def performer_detail(
    request: Request, performer_id: int, page: int = Query(1, ge=1)
):
    """Show all videos for a single performer."""
    with db_session() as conn:
        item = get_performer(conn, performer_id)
        if not item:
            return RedirectResponse(url="/performers?err=Performer+not+found", status_code=303)
        result = query_videos(conn, performer=item["name"], page=page, per_page=24)

    context = {
        "kind": "performers",
        "item": item,
        "videos": result["videos"],
        "total": result["total"],
        "page": result["page"],
        "total_pages": result["total_pages"],
        "pagination_base": f"/performers/{performer_id}",
        "has_lock": bool(load_config()["pin_or_password"]),
    }
    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") == "video-grid-section"
    ):
        return templates.TemplateResponse(
            request=request, name="partials/video_grid.html", context=context
        )
    return templates.TemplateResponse(
        request=request, name="taxonomy_detail.html", context=context
    )


@app.post("/performers/{performer_id}/rename")
async def performer_rename(performer_id: int, new_name: str = Form("")):
    with db_session() as conn:
        ok, message = rename_named_item(conn, "performers", performer_id, new_name)
    param = "msg" if ok else "err"
    from urllib.parse import quote_plus
    return RedirectResponse(url=f"/performers?{param}={quote_plus(message)}", status_code=303)


@app.post("/performers/{performer_id}/merge")
async def performer_merge(performer_id: int, target_id: int = Form(...)):
    with db_session() as conn:
        ok, message = merge_named_items(
            conn, "performers", "video_performers", "performer_id", performer_id, target_id
        )
    param = "msg" if ok else "err"
    from urllib.parse import quote_plus
    return RedirectResponse(url=f"/performers?{param}={quote_plus(message)}", status_code=303)


@app.post("/performers/{performer_id}/delete")
async def performer_delete(performer_id: int):
    with db_session() as conn:
        delete_named_item(conn, "performers", performer_id)
    return RedirectResponse(url="/performers?msg=Performer+deleted.", status_code=303)


@app.get("/tags", response_class=HTMLResponse)
async def tags_index(request: Request, msg: str = "", err: str = ""):
    """List all tags with counts and rename/merge/delete controls."""
    with db_session() as conn:
        items = list_tags_with_counts(conn)
    return templates.TemplateResponse(
        request=request,
        name="taxonomy_index.html",
        context={
            "kind": "tags",
            "title": "Tags",
            "singular": "Tag",
            "items": items,
            "msg": msg,
            "err": err,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.get("/tags/{tag_id}", response_class=HTMLResponse)
async def tag_detail(request: Request, tag_id: int, page: int = Query(1, ge=1)):
    """Show all videos for a single tag."""
    with db_session() as conn:
        item = get_tag(conn, tag_id)
        if not item:
            return RedirectResponse(url="/tags?err=Tag+not+found", status_code=303)
        result = query_videos(conn, tag=item["name"], page=page, per_page=24)

    context = {
        "kind": "tags",
        "item": item,
        "videos": result["videos"],
        "total": result["total"],
        "page": result["page"],
        "total_pages": result["total_pages"],
        "pagination_base": f"/tags/{tag_id}",
        "has_lock": bool(load_config()["pin_or_password"]),
    }
    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") == "video-grid-section"
    ):
        return templates.TemplateResponse(
            request=request, name="partials/video_grid.html", context=context
        )
    return templates.TemplateResponse(
        request=request, name="taxonomy_detail.html", context=context
    )


@app.post("/tags/{tag_id}/rename")
async def tag_rename(tag_id: int, new_name: str = Form("")):
    with db_session() as conn:
        ok, message = rename_named_item(conn, "tags", tag_id, new_name)
    param = "msg" if ok else "err"
    from urllib.parse import quote_plus
    return RedirectResponse(url=f"/tags?{param}={quote_plus(message)}", status_code=303)


@app.post("/tags/{tag_id}/merge")
async def tag_merge(tag_id: int, target_id: int = Form(...)):
    with db_session() as conn:
        ok, message = merge_named_items(
            conn, "tags", "video_tags", "tag_id", tag_id, target_id
        )
    param = "msg" if ok else "err"
    from urllib.parse import quote_plus
    return RedirectResponse(url=f"/tags?{param}={quote_plus(message)}", status_code=303)


@app.post("/tags/{tag_id}/delete")
async def tag_delete(tag_id: int):
    with db_session() as conn:
        delete_named_item(conn, "tags", tag_id)
    return RedirectResponse(url="/tags?msg=Tag+deleted.", status_code=303)


# --- Phase 3: Watch Tracking, Toggles, Edit, Delete, Favorites & Watch Later ---


@app.get("/go/{video_id}")
async def go_to_video(video_id: int):
    """Increment watch_count, mark watched, update last_watched, and redirect to original URL."""
    with db_session() as conn:
        target_url = record_watch(conn, video_id)
    if not target_url:
        return RedirectResponse(url="/", status_code=303)
    return RedirectResponse(url=target_url, status_code=302)


@app.post("/videos/{video_id}/toggle-favorite", response_class=HTMLResponse)
async def video_toggle_favorite(request: Request, video_id: int):
    """Toggle favorite status and return updated video card for HTMX."""
    with db_session() as conn:
        video = toggle_video_favorite(conn, video_id)
    if not video:
        return HTMLResponse("", status_code=404)
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(
            request=request,
            name="partials/video_card.html",
            context={"video": video},
        )
    return RedirectResponse(url=request.headers.get("referer") or "/", status_code=303)


@app.post("/videos/{video_id}/toggle-watched", response_class=HTMLResponse)
async def video_toggle_watched(request: Request, video_id: int):
    """Toggle watched status and return updated video card for HTMX."""
    with db_session() as conn:
        video = toggle_video_watched(conn, video_id)
    if not video:
        return HTMLResponse("", status_code=404)
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(
            request=request,
            name="partials/video_card.html",
            context={"video": video},
        )
    return RedirectResponse(url=request.headers.get("referer") or "/", status_code=303)


@app.get("/videos/{video_id}/edit", response_class=HTMLResponse)
async def video_edit_page(request: Request, video_id: int):
    """Render the Edit Video page."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if not video:
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="edit_video.html",
        context={
            "video": video,
            "performers_str": ", ".join(p["name"] for p in video["performers"]),
            "tags_str": ", ".join(t["name"] for t in video["tags"]),
            "error": "",
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/videos/{video_id}/edit", response_class=HTMLResponse)
async def video_edit_save(
    request: Request,
    video_id: int,
    url: str = Form(""),
    title: str = Form(""),
    thumbnail_url: str = Form(""),
    thumbnail_file: Optional[UploadFile] = File(None),
    duration: str = Form(""),
    performers: str = Form(""),
    tags: str = Form(""),
    rating: int = Form(0),
    favorite: Optional[str] = Form(None),
    watched: Optional[str] = Form(None),
    notes: str = Form(""),
):
    """Save edits to an existing video."""
    with db_session() as conn:
        existing_video = get_video_by_id(conn, video_id)
    if not existing_video:
        return RedirectResponse(url="/", status_code=303)

    normalized = normalize_url(url)
    if not normalized:
        return templates.TemplateResponse(
            request=request,
            name="edit_video.html",
            context={
                "video": existing_video,
                "performers_str": performers,
                "tags_str": tags,
                "error": "A valid video URL is required.",
                "has_lock": bool(load_config()["pin_or_password"]),
            },
            status_code=400,
        )

    with db_session() as conn:
        dup = get_video_by_url(conn, normalized)
    if dup and int(dup["id"]) != video_id:
        return templates.TemplateResponse(
            request=request,
            name="edit_video.html",
            context={
                "video": existing_video,
                "performers_str": performers,
                "tags_str": tags,
                "error": f'Another video already uses this URL ("{dup["title"]}").',
                "has_lock": bool(load_config()["pin_or_password"]),
            },
            status_code=400,
        )

    old_thumb = existing_video.get("thumbnail_path") or ""
    new_thumb = old_thumb

    if thumbnail_file and thumbnail_file.filename:
        uploaded = await save_uploaded_thumbnail(thumbnail_file)
        if uploaded:
            new_thumb = uploaded
    elif thumbnail_url.strip():
        downloaded = await run_in_threadpool(
            download_thumbnail, thumbnail_url.strip(), normalized
        )
        if downloaded:
            new_thumb = downloaded

    if old_thumb and new_thumb != old_thumb:
        old_path = THUMBS_DIR / old_thumb
        if old_path.exists():
            old_path.unlink(missing_ok=True)

    with db_session() as conn:
        update_video(
            conn,
            video_id,
            url=normalized,
            title=title or normalized,
            thumbnail_path=new_thumb,
            duration=duration,
            rating=rating,
            notes=notes,
            favorite=bool(favorite),
            watched=bool(watched),
            performers=parse_comma_list(performers),
            tags=parse_comma_list(tags),
        )

    return RedirectResponse(url="/", status_code=303)


@app.post("/videos/{video_id}/delete", response_class=HTMLResponse)
async def video_delete(request: Request, video_id: int):
    """Soft-delete a video into Trash."""
    with db_session() as conn:
        soft_delete_videos(conn, [video_id])

    if request.headers.get("HX-Request") == "true":
        return HTMLResponse("")
    return RedirectResponse(url="/", status_code=303)


# --- Phase 2 (Update): Bulk Add, Bulk Edit/Remove, and Trash ---


@app.get("/bulk-add", response_class=HTMLResponse)
async def bulk_add_page(request: Request):
    """Render the Bulk Add page."""
    return templates.TemplateResponse(
        request=request,
        name="bulk_add.html",
        context={
            "urls": "",
            "performers": "",
            "tags": "",
            "error": "",
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/bulk-add", response_class=HTMLResponse)
async def bulk_add_submit(
    request: Request,
    urls: str = Form(""),
    performers: str = Form(""),
    tags: str = Form(""),
):
    """Start a background bulk-add job and redirect to its live progress page."""
    job = start_bulk_job(urls, performers, tags)
    if job.total == 0:
        return templates.TemplateResponse(
            request=request,
            name="bulk_add.html",
            context={
                "urls": urls,
                "performers": performers,
                "tags": tags,
                "error": "Please paste at least one valid URL (one per line).",
                "has_lock": bool(load_config()["pin_or_password"]),
            },
            status_code=400,
        )
    return RedirectResponse(url=f"/bulk-add/{job.job_id}", status_code=303)


@app.get("/bulk-add/{job_id}", response_class=HTMLResponse)
async def bulk_add_progress_page(request: Request, job_id: str):
    """Show the live progress page for a bulk-add job."""
    job = get_bulk_job(job_id)
    if not job:
        return RedirectResponse(url="/bulk-add", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="bulk_progress.html",
        context={
            "job": job,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.get("/bulk-add/{job_id}/status", response_class=HTMLResponse)
async def bulk_add_status(request: Request, job_id: str):
    """HTMX polling endpoint returning the bulk-add status partial."""
    job = get_bulk_job(job_id)
    if not job:
        return HTMLResponse('<div class="alert alert-error">Job not found.</div>')
    return templates.TemplateResponse(
        request=request,
        name="partials/bulk_status.html",
        context={"job": job},
    )


@app.post("/bulk-add/{job_id}/retry/{item_index}", response_class=HTMLResponse)
async def bulk_add_retry(request: Request, job_id: str, item_index: int):
    """Retry a failed item in a bulk-add job."""
    retry_bulk_item(job_id, item_index)
    job = get_bulk_job(job_id)
    if not job:
        return HTMLResponse('<div class="alert alert-error">Job not found.</div>')
    return templates.TemplateResponse(
        request=request,
        name="partials/bulk_status.html",
        context={"job": job},
    )


@app.post("/videos/bulk")
async def videos_bulk_action(
    request: Request,
    action: str = Form(...),
    value: str = Form(""),
    video_ids: list[int] = Form(default=[]),
    select_all_filter: str = Form(""),
    q: str = Form(""),
    performer: str = Form(""),
    tag: str = Form(""),
    site: str = Form(""),
    favorites: str = Form(""),
    watched: str = Form("all"),
    delete_local_file: str = Form(""),
    next_url: str = Form("/"),
):
    """Apply a bulk edit or soft-delete to selected videos (or all in current filter)."""
    with db_session() as conn:
        if select_all_filter == "1":
            target_ids = get_filtered_video_ids(
                conn,
                q=q,
                performer=performer,
                tag=tag,
                site=site,
                favorites_only=favorites in ("1", "true", "on"),
                watched_filter=watched,
            )
        else:
            target_ids = list(dict.fromkeys(video_ids))

        if action == "delete" and delete_local_file == "1" and target_ids:
            # Remove downloaded local video files if local_path column exists (Phase 5)
            cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(videos)").fetchall()
            }
            if "local_path" in cols:
                placeholders = ",".join("?" for _ in target_ids)
                rows = conn.execute(
                    f"SELECT local_path FROM videos WHERE id IN ({placeholders}) AND local_path != ''",
                    target_ids,
                ).fetchall()
                for row in rows:
                    lp = Path(str(row["local_path"]))
                    if lp.exists() and lp.is_file():
                        lp.unlink(missing_ok=True)
                conn.execute(
                    f"UPDATE videos SET local_path = '' WHERE id IN ({placeholders})",
                    target_ids,
                )

        bulk_update_videos(conn, target_ids, action, value)

    if action == "download":
        default_q = load_config().get("default_quality", "1080")
        batch_q = "1080" if default_q in ("best", "2160", "1440") else default_q
        for vid in target_ids:
            start_download(vid, quality=batch_q, remember_default=False)
        return RedirectResponse(url="/downloads", status_code=303)

    safe_next = next_url if next_url.startswith("/") else "/"
    return RedirectResponse(url=safe_next, status_code=303)


@app.get("/trash", response_class=HTMLResponse)
async def trash_page(request: Request, msg: str = ""):
    """Show soft-deleted videos with restore, purge, and empty trash options."""
    with db_session() as conn:
        expired_thumbs = purge_expired_trash(conn, retention_days=30)
        videos = list_trash_videos(conn)
    for thumb in expired_thumbs:
        (THUMBS_DIR / Path(thumb).name).unlink(missing_ok=True)

    return templates.TemplateResponse(
        request=request,
        name="trash.html",
        context={
            "videos": videos,
            "msg": msg,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/trash/{video_id}/restore")
async def trash_restore(video_id: int):
    """Restore a video from Trash back to the library."""
    with db_session() as conn:
        restore_videos(conn, [video_id])
    return RedirectResponse(url="/trash?msg=Video+restored.", status_code=303)


@app.post("/trash/{video_id}/purge")
async def trash_purge_one(video_id: int):
    """Permanently delete a single video and its thumbnail from Trash."""
    with db_session() as conn:
        thumbs = permanently_delete_videos(conn, [video_id])
    for thumb in thumbs:
        (THUMBS_DIR / Path(thumb).name).unlink(missing_ok=True)
    return RedirectResponse(url="/trash?msg=Video+permanently+deleted.", status_code=303)


@app.post("/trash/empty")
async def trash_empty():
    """Permanently delete all videos in Trash."""
    with db_session() as conn:
        thumbs = empty_trash(conn)
    for thumb in thumbs:
        (THUMBS_DIR / Path(thumb).name).unlink(missing_ok=True)
    return RedirectResponse(url="/trash?msg=Trash+emptied.", status_code=303)


@app.get("/favorites", response_class=HTMLResponse)
async def favorites_page(request: Request, page: int = Query(1, ge=1)):
    """Dedicated Favorites view."""
    with db_session() as conn:
        result = query_videos(conn, favorites_only=True, page=page, per_page=24)

    context = {
        "page_title": "Favorites",
        "page_subtitle": "Videos marked as favorites",
        "videos": result["videos"],
        "total": result["total"],
        "page": result["page"],
        "total_pages": result["total_pages"],
        "pagination_base": "/favorites",
        "has_lock": bool(load_config()["pin_or_password"]),
    }
    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") == "video-grid-section"
    ):
        return templates.TemplateResponse(
            request=request, name="partials/video_grid.html", context=context
        )
    return templates.TemplateResponse(
        request=request, name="collection_view.html", context=context
    )


# --- Phase 4: Bookmarklet & Backup / Export / Import ---


@app.get("/bookmarklet", response_class=HTMLResponse)
async def bookmarklet_page(request: Request):
    """Show the draggable browser bookmarklet."""
    cfg = load_config()
    base_url = f"http://localhost:{cfg['port']}"
    return templates.TemplateResponse(
        request=request,
        name="bookmarklet.html",
        context={
            "base_url": base_url,
            "has_lock": bool(cfg["pin_or_password"]),
        },
    )


@app.get("/backup", response_class=HTMLResponse)
async def backup_page(request: Request, msg: str = "", err: str = ""):
    """Show export/backup and import options."""
    with db_session() as conn:
        video_count = int(conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0])
        unoptimized_thumbs = int(
            conn.execute(
                "SELECT COUNT(*) FROM videos WHERE thumbnail_path != '' AND LOWER(thumbnail_path) NOT LIKE '%.webp'"
            ).fetchone()[0]
        )
    thumb_count = sum(1 for p in THUMBS_DIR.iterdir() if p.is_file()) if THUMBS_DIR.exists() else 0

    return templates.TemplateResponse(
        request=request,
        name="backup.html",
        context={
            "video_count": video_count,
            "thumb_count": thumb_count,
            "unoptimized_thumbs": unoptimized_thumbs,
            "msg": msg,
            "err": err,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/backup/optimize-thumbnails")
async def optimize_existing_thumbnails():
    """Convert all existing non-WebP thumbnails to WebP and update DB paths."""
    backup_database("pre-webp")
    converted = 0
    failed = 0
    bytes_saved = 0

    with db_session() as conn:
        rows = conn.execute(
            "SELECT id, thumbnail_path FROM videos WHERE thumbnail_path != '' AND LOWER(thumbnail_path) NOT LIKE '%.webp'"
        ).fetchall()
        for row in rows:
            res = convert_existing_thumbnail(str(row["thumbnail_path"]))
            if res:
                new_name, saved = res
                conn.execute(
                    "UPDATE videos SET thumbnail_path = ? WHERE id = ?",
                    (new_name, int(row["id"])),
                )
                converted += 1
                bytes_saved += saved
            else:
                failed += 1

    kb_saved = round(bytes_saved / 1024, 1)
    msg = f"Optimized {converted} thumbnail(s) to WebP (saved {kb_saved} KB)."
    if failed:
        msg += f" {failed} could not be converted and were kept as-is."
    return RedirectResponse(url=f"/backup?msg={quote_plus(msg)}", status_code=303)


@app.get("/backup/export.zip")
async def export_zip():
    """Download data/library.db and data/thumbs/ as a single zip archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if DB_PATH.exists():
            zf.write(DB_PATH, arcname="library.db")
        if THUMBS_DIR.exists():
            for thumb_file in THUMBS_DIR.iterdir():
                if thumb_file.is_file():
                    zf.write(thumb_file, arcname=f"thumbs/{thumb_file.name}")

    filename = f"video-library-backup-{date.today().isoformat()}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/backup/export.json")
async def export_json():
    """Export all videos and metadata as a JSON file."""
    with db_session() as conn:
        videos = export_all_videos(conn)
    payload = json.dumps({"videos": videos}, indent=2, ensure_ascii=False)
    filename = f"video-library-{date.today().isoformat()}.json"
    return Response(
        content=payload.encode("utf-8"),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/backup/export.csv")
async def export_csv():
    """Export all videos and metadata as a CSV file."""
    with db_session() as conn:
        videos = export_all_videos(conn)

    output = io.StringIO()
    fieldnames = [
        "url",
        "title",
        "site",
        "duration",
        "rating",
        "favorite",
        "watched",
        "watch_count",
        "performers",
        "tags",
        "notes",
        "date_added",
        "last_watched",
        "thumbnail_path",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for v in videos:
        writer.writerow(
            {
                "url": v["url"],
                "title": v["title"],
                "site": v["site"],
                "duration": v["duration"],
                "rating": v["rating"],
                "favorite": v["favorite"],
                "watched": v["watched"],
                "watch_count": v["watch_count"],
                "performers": ", ".join(v["performers"]),
                "tags": ", ".join(v["tags"]),
                "notes": v["notes"],
                "date_added": v["date_added"],
                "last_watched": v["last_watched"] or "",
                "thumbnail_path": v["thumbnail_path"],
            }
        )

    filename = f"video-library-{date.today().isoformat()}.csv"
    return Response(
        content=output.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/backup/import")
async def import_backup(file: UploadFile = File(...)):
    """Import videos from a JSON, CSV, or ZIP backup file."""
    if not file or not file.filename:
        return RedirectResponse(url="/backup?err=Please+choose+a+file+to+import.", status_code=303)

    filename = file.filename.lower()
    raw_bytes = await file.read()
    if not raw_bytes:
        return RedirectResponse(url="/backup?err=Uploaded+file+is+empty.", status_code=303)

    try:
        if filename.endswith(".json"):
            data = json.loads(raw_bytes.decode("utf-8"))
            records = data.get("videos", []) if isinstance(data, dict) else data
            if not isinstance(records, list):
                raise ValueError("JSON must be a list of videos or {\"videos\": [...]}.")
            with db_session() as conn:
                imported, skipped = import_video_records(conn, records)

        elif filename.endswith(".csv"):
            text = raw_bytes.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            records = list(reader)
            with db_session() as conn:
                imported, skipped = import_video_records(conn, records)

        elif filename.endswith(".zip"):
            ensure_directories()
            imported = 0
            skipped = 0
            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                # Copy any missing thumbnails safely (flatten to filename)
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    if member.filename.startswith("thumbs/"):
                        safe_name = Path(member.filename).name
                        if safe_name:
                            dest = THUMBS_DIR / safe_name
                            if not dest.exists():
                                dest.write_bytes(zf.read(member.filename))

                if "library.db" in zf.namelist():
                    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
                        tmp.write(zf.read("library.db"))
                        tmp_path = Path(tmp.name)
                    try:
                        src_conn = sqlite3.connect(tmp_path)
                        src_conn.row_factory = sqlite3.Row
                        records = export_all_videos(src_conn)
                        src_conn.close()
                    finally:
                        tmp_path.unlink(missing_ok=True)

                    with db_session() as conn:
                        imported, skipped = import_video_records(conn, records)
                else:
                    raise ValueError("Zip backup does not contain library.db.")
        else:
            return RedirectResponse(
                url="/backup?err=Unsupported+file+type.+Use+.json,+.csv,+or+.zip.",
                status_code=303,
            )

        msg = f"Imported {imported} video(s) ({skipped} duplicate/skipped)."
        return RedirectResponse(url=f"/backup?msg={quote_plus(msg)}", status_code=303)
    except Exception as exc:
        return RedirectResponse(
            url=f"/backup?err={quote_plus(f'Import failed: {exc}')}",
            status_code=303,
        )


# --- Phase 3 (Update): Duplicate Detection & Merge ---


@app.get("/duplicates", response_class=HTMLResponse)
async def duplicates_page(request: Request, msg: str = ""):
    """Scan library for likely duplicate pairs and show side-by-side comparison."""
    with db_session() as conn:
        pairs = find_duplicate_pairs(conn)
    return templates.TemplateResponse(
        request=request,
        name="duplicates.html",
        context={
            "pairs": pairs,
            "msg": msg,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/duplicates/merge")
async def duplicates_merge(keep_id: int = Form(...), drop_id: int = Form(...)):
    """Merge drop_id into keep_id, keeping alternate URL in video_urls."""
    with db_session() as conn:
        ok = merge_videos(conn, keep_id, drop_id)
    msg = "Videos merged! Alternate URL preserved." if ok else "Could not merge selected videos."
    return RedirectResponse(url=f"/duplicates?msg={quote_plus(msg)}", status_code=303)


@app.post("/duplicates/ignore")
async def duplicates_ignore(id_a: int = Form(...), id_b: int = Form(...)):
    """Mark a pair as 'Not a duplicate'."""
    with db_session() as conn:
        ignore_duplicate_pair(conn, id_a, id_b)
    return RedirectResponse(url="/duplicates?msg=Pair+marked+as+not+a+duplicate.", status_code=303)


# --- Phase 4 (Update): Dead Link Checker ---


@app.get("/dead-links", response_class=HTMLResponse)
async def dead_links_page(request: Request, page: int = Query(1, ge=1)):
    """Dead links view + background link checker controls."""
    with db_session() as conn:
        result = query_videos(conn, link_status="dead", page=page, per_page=24)
    job = get_link_check_job()
    return templates.TemplateResponse(
        request=request,
        name="dead_links.html",
        context={
            "videos": result["videos"],
            "total": result["total"],
            "page": result["page"],
            "total_pages": result["total_pages"],
            "pagination_base": "/dead-links",
            "job": job,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/links/check", response_class=HTMLResponse)
async def links_check_start(request: Request, video_ids: list[int] = Form(default=[])):
    """Start a background link check on all videos or selected video IDs."""
    job = start_link_check(video_ids if video_ids else None)
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(
            request=request,
            name="partials/link_check_status.html",
            context={"job": job},
        )
    return RedirectResponse(url="/dead-links", status_code=303)


@app.get("/links/status", response_class=HTMLResponse)
async def links_check_status(request: Request, job_id: str = ""):
    """HTMX polling endpoint for dead link check progress."""
    job = get_link_check_job(job_id or None)
    if not job:
        return HTMLResponse("")
    return templates.TemplateResponse(
        request=request,
        name="partials/link_check_status.html",
        context={"job": job},
    )


@app.post("/videos/{video_id}/mark-ok", response_class=HTMLResponse)
async def video_mark_ok(request: Request, video_id: int):
    """Reset a video's link_status to 'ok' (keep)."""
    with db_session() as conn:
        conn.execute(
            "UPDATE videos SET link_status = 'ok', fail_count = 0 WHERE id = ?",
            (video_id,),
        )
        video = get_video_by_id(conn, video_id)
    if request.headers.get("HX-Request") == "true" and video:
        return templates.TemplateResponse(
            request=request,
            name="partials/video_card.html",
            context={"video": video},
        )
    return RedirectResponse(url=request.headers.get("referer") or "/dead-links", status_code=303)


# --- Phase 5 (Update): Video Downloader & HTML5 Range Player ---


@app.get("/videos/{video_id}/formats", response_class=HTMLResponse)
async def video_formats_modal(request: Request, video_id: int):
    """Fetch yt-dlp formats and render the quality picker modal."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if not video:
        return HTMLResponse('<div class="alert alert-error">Video not found.</div>')

    info = await run_in_threadpool(list_formats, video["url"])
    cfg = load_config()
    return templates.TemplateResponse(
        request=request,
        name="partials/quality_modal.html",
        context={
            "video": video,
            "options": info["options"],
            "error": info["error"],
            "default_quality": cfg.get("default_quality", "best"),
            "has_ffmpeg": is_ffmpeg_installed(),
        },
    )


@app.post("/videos/{video_id}/download")
async def video_download_start(video_id: int, quality: str = Form("best")):
    """Queue a background download with the chosen quality."""
    start_download(video_id, quality=quality, remember_default=True)
    return RedirectResponse(url="/downloads", status_code=303)


@app.get("/downloads", response_class=HTMLResponse)
async def downloads_page(request: Request):
    """Downloads manager page with live progress, saved files, disk space, and ffmpeg check."""
    cfg = load_config()
    disk = get_disk_space_info(cfg["download_dir"])
    tasks = list_download_tasks()

    downloaded_videos: list[dict] = []
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, title, url, site, local_path, download_quality
            FROM videos
            WHERE deleted_at IS NULL AND local_path != ''
            ORDER BY id DESC
            """
        ).fetchall()
    for r in rows:
        item = dict(r)
        lp = Path(str(item["local_path"]))
        item["file_exists"] = lp.exists() and lp.is_file()
        item["file_size"] = format_bytes(lp.stat().st_size) if item["file_exists"] else ""
        item["file_name"] = lp.name
        downloaded_videos.append(item)

    return templates.TemplateResponse(
        request=request,
        name="downloads.html",
        context={
            "tasks": tasks,
            "downloaded_videos": downloaded_videos,
            "disk": disk,
            "download_dir": cfg["download_dir"],
            "has_ffmpeg": is_ffmpeg_installed(),
            "has_lock": bool(cfg["pin_or_password"]),
        },
    )


@app.get("/downloads/status", response_class=HTMLResponse)
async def downloads_status(request: Request):
    """HTMX polling endpoint for active download tasks."""
    tasks = list_download_tasks()
    return templates.TemplateResponse(
        request=request,
        name="partials/downloads_list.html",
        context={"tasks": tasks},
    )


@app.post("/downloads/{task_id}/cancel")
async def download_cancel(task_id: str):
    cancel_download_task(task_id)
    return RedirectResponse(url="/downloads", status_code=303)


@app.post("/downloads/{task_id}/retry")
async def download_retry(task_id: str):
    retry_download_task(task_id)
    return RedirectResponse(url="/downloads", status_code=303)


@app.post("/downloads/open-folder")
async def downloads_open_folder():
    """Open the configured downloads folder in Windows Explorer."""
    folder = Path(load_config()["download_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(folder))
    return RedirectResponse(url="/downloads", status_code=303)


@app.post("/videos/{video_id}/delete-local")
async def video_delete_local(request: Request, video_id: int):
    delete_local_video_file(video_id)
    return RedirectResponse(url=request.headers.get("referer") or "/downloads", status_code=303)


@app.post("/videos/{video_id}/open-local")
async def video_open_local_player(request: Request, video_id: int):
    """Open the downloaded local video file with Windows' default media player."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if video and video.get("local_path"):
        lp = Path(str(video["local_path"]))
        if lp.exists() and os.name == "nt":
            os.startfile(str(lp))
    return RedirectResponse(url=request.headers.get("referer") or f"/videos/{video_id}/play", status_code=303)


@app.get("/videos/{video_id}/play", response_class=HTMLResponse)
async def video_play_page(request: Request, video_id: int):
    """Play a locally downloaded video in the browser using HTML5 <video>."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if not video or not video.get("local_path"):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="player.html",
        context={
            "video": video,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.get("/videos/{video_id}/stream")
async def video_stream(request: Request, video_id: int):
    """Stream local video file with HTTP Range support for seeking."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if not video or not video.get("local_path"):
        raise HTTPException(status_code=404, detail="Local video not found")

    file_path = Path(str(video["local_path"]))
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File missing on disk")

    file_size = file_path.stat().st_size
    mime_type, _ = mimetypes.guess_type(str(file_path))
    content_type = mime_type or "video/mp4"
    range_header = request.headers.get("range")

    if not range_header:
        return FileResponse(file_path, media_type=content_type)

    # Parse Range: bytes=start-end
    try:
        unit, byte_range = range_header.split("=", 1)
        if unit.strip() != "bytes":
            raise ValueError()
        start_str, end_str = byte_range.split("-", 1)
        start = int(start_str) if start_str.strip() else 0
        end = int(end_str) if end_str.strip() else min(start + 1024 * 1024 - 1, file_size - 1)
        end = min(end, file_size - 1)
        if start > end or start >= file_size:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
    except ValueError:
        return FileResponse(file_path, media_type=content_type)

    chunk_len = end - start + 1

    def _iter_file():
        with file_path.open("rb") as f:
            f.seek(start)
            remaining = chunk_len
            while remaining > 0:
                data = f.read(min(65536, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(chunk_len),
    }
    return StreamingResponse(_iter_file(), status_code=206, media_type=content_type, headers=headers)


# --- Phase 6 (Update): Settings & Browser Extension API ---


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, msg: str = ""):
    """Render Settings page for download folder, quality, link schedule, trash retention, API token."""
    cfg = load_config()
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "cfg": cfg,
            "has_ffmpeg": is_ffmpeg_installed(),
            "msg": msg,
            "has_lock": bool(cfg["pin_or_password"]),
        },
    )


@app.post("/settings")
async def settings_save(
    download_dir: str = Form(""),
    default_quality: str = Form("best"),
    link_check_schedule: str = Form("off"),
    trash_retention_days: int = Form(30),
    regenerate_token: str = Form(""),
):
    """Save settings to config.json."""
    updates: dict = {
        "download_dir": download_dir.strip() or load_config()["download_dir"],
        "default_quality": default_quality,
        "link_check_schedule": link_check_schedule if link_check_schedule in ("off", "weekly", "monthly") else "off",
        "trash_retention_days": max(1, int(trash_retention_days)),
    }
    if regenerate_token == "1":
        updates["api_token"] = secrets.token_urlsafe(24)
    save_config(updates)
    return RedirectResponse(url="/settings?msg=Settings+saved.", status_code=303)


@app.get("/api/check-url")
async def api_check_url(url: str = Query(""), title: str = Query("")):
    """Check if URL is already in active library or looks like a duplicate (for extension)."""
    normalized = normalize_url(url)
    with db_session() as conn:
        found = get_video_by_url(conn, normalized) if normalized else None
        exact = found if (found and not found.get("deleted_at")) else None
        in_trash = found if (found and found.get("deleted_at")) else None
        likely = (
            find_likely_duplicates_for_candidate(conn, title=title)
            if (not exact and title.strip())
            else []
        )
    return JSONResponse(
        {
            "exact_match": {"id": exact["id"], "title": exact["title"]} if exact else None,
            "in_trash": {"id": in_trash["id"], "title": in_trash["title"]} if in_trash else None,
            "likely_matches": [
                {"id": m["video"]["id"], "title": m["video"]["title"], "score": m["score"]}
                for m in likely
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/add")
async def api_add_video(payload: dict = Body(...)):
    """Save a video from the browser extension (protected by X-API-Token)."""
    raw_url = str(payload.get("url") or "").strip()
    normalized = normalize_url(raw_url)
    if not normalized:
        raise HTTPException(status_code=400, detail="Valid URL is required.")

    with db_session() as conn:
        existing = get_video_by_url(conn, normalized)
        if existing and not existing.get("deleted_at"):
            raise HTTPException(
                status_code=409,
                detail=f'Already in library as "{existing["title"]}".',
            )

    thumb_url = str(payload.get("thumbnail_url") or "").strip()
    thumb_data_url = str(payload.get("thumbnail_data_url") or "").strip()
    duration = str(payload.get("duration") or "").strip()

    # Fallback to server-side metadata fetch if the page didn't expose a thumbnail
    if not thumb_url and not thumb_data_url:
        meta = await run_in_threadpool(fetch_metadata, normalized)
        if meta.get("thumbnail_url"):
            thumb_url = meta["thumbnail_url"]
        if not duration and meta.get("duration"):
            duration = meta["duration"]

    thumb_filename = ""
    if thumb_data_url.startswith("data:image/") and ";base64," in thumb_data_url:
        try:
            b64_part = thumb_data_url.split(";base64,", 1)[1]
            raw_img = base64.b64decode(b64_part)
            thumb_filename = await run_in_threadpool(save_thumbnail_bytes, raw_img, ".jpg")
        except Exception:
            thumb_filename = ""
    elif thumb_url:
        thumb_filename = await run_in_threadpool(download_thumbnail, thumb_url, normalized)

    performers = parse_comma_list(str(payload.get("performers") or ""))
    tags = parse_comma_list(str(payload.get("tags") or ""))
    title = str(payload.get("title") or "").strip() or normalized
    notes = str(payload.get("notes") or "").strip()
    try:
        rating = max(0, min(5, int(payload.get("rating") or 0)))
    except (TypeError, ValueError):
        rating = 0
    favorite = 1 if payload.get("favorite") else 0

    with db_session() as conn:
        if existing and existing.get("deleted_at"):
            # Restore trashed video and update its metadata
            vid = int(existing["id"])
            conn.execute("UPDATE videos SET deleted_at = NULL WHERE id = ?", (vid,))
            update_video(
                conn,
                vid,
                url=normalized,
                title=title,
                thumbnail_path=thumb_filename or str(existing.get("thumbnail_path") or ""),
                duration=duration or str(existing.get("duration") or ""),
                rating=rating,
                notes=notes,
                favorite=bool(favorite),
                watched=bool(existing.get("watched")),
                performers=performers,
                tags=tags,
            )
        else:
            vid = create_video(
                conn,
                url=normalized,
                title=title,
                thumbnail_path=thumb_filename,
                duration=duration,
                rating=rating,
                notes=notes,
                performers=performers,
                tags=tags,
            )
            if favorite:
                conn.execute("UPDATE videos SET favorite = 1 WHERE id = ?", (vid,))

    if payload.get("download"):
        start_download(vid, quality=load_config().get("default_quality", "best"), remember_default=False)

    return JSONResponse({"ok": True, "id": vid})


@app.post("/api/bulk-add")
async def api_bulk_add(payload: dict = Body(...)):
    """Queue multiple video URLs from the browser extension."""
    urls = payload.get("urls") or []
    if not isinstance(urls, list) or not urls:
        raise HTTPException(status_code=400, detail="No URLs provided.")
    job = start_bulk_job(
        "\n".join(str(u) for u in urls),
        str(payload.get("performers") or ""),
        str(payload.get("tags") or ""),
    )
    return JSONResponse({"ok": True, "total": job.total, "progress_url": f"/bulk-add/{job.job_id}"})


@app.get("/watch-later", response_class=HTMLResponse)
async def watch_later_page(request: Request, page: int = Query(1, ge=1)):
    """Dedicated Watch Later / Unwatched view."""
    with db_session() as conn:
        result = query_videos(conn, watched_filter="unwatched", page=page, per_page=24)

    context = {
        "page_title": "Watch Later",
        "page_subtitle": "Unwatched videos in your library",
        "videos": result["videos"],
        "total": result["total"],
        "page": result["page"],
        "total_pages": result["total_pages"],
        "pagination_base": "/watch-later",
        "has_lock": bool(load_config()["pin_or_password"]),
    }
    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") == "video-grid-section"
    ):
        return templates.TemplateResponse(
            request=request, name="partials/video_grid.html", context=context
        )
    return templates.TemplateResponse(
        request=request, name="collection_view.html", context=context
    )


# --- Phase 4: Bookmarklet & Backup / Export / Import ---


@app.get("/bookmarklet", response_class=HTMLResponse)
async def bookmarklet_page(request: Request):
    """Show the draggable browser bookmarklet."""
    cfg = load_config()
    base_url = f"http://localhost:{cfg['port']}"
    return templates.TemplateResponse(
        request=request,
        name="bookmarklet.html",
        context={
            "base_url": base_url,
            "has_lock": bool(cfg["pin_or_password"]),
        },
    )


@app.get("/backup", response_class=HTMLResponse)
async def backup_page(request: Request, msg: str = "", err: str = ""):
    """Show export/backup and import options."""
    with db_session() as conn:
        video_count = int(conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0])
        unoptimized_thumbs = int(
            conn.execute(
                "SELECT COUNT(*) FROM videos WHERE thumbnail_path != '' AND LOWER(thumbnail_path) NOT LIKE '%.webp'"
            ).fetchone()[0]
        )
    thumb_count = sum(1 for p in THUMBS_DIR.iterdir() if p.is_file()) if THUMBS_DIR.exists() else 0

    return templates.TemplateResponse(
        request=request,
        name="backup.html",
        context={
            "video_count": video_count,
            "thumb_count": thumb_count,
            "unoptimized_thumbs": unoptimized_thumbs,
            "msg": msg,
            "err": err,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/backup/optimize-thumbnails")
async def optimize_existing_thumbnails():
    """Convert all existing non-WebP thumbnails to WebP and update DB paths."""
    backup_database("pre-webp")
    converted = 0
    failed = 0
    bytes_saved = 0

    with db_session() as conn:
        rows = conn.execute(
            "SELECT id, thumbnail_path FROM videos WHERE thumbnail_path != '' AND LOWER(thumbnail_path) NOT LIKE '%.webp'"
        ).fetchall()
        for row in rows:
            res = convert_existing_thumbnail(str(row["thumbnail_path"]))
            if res:
                new_name, saved = res
                conn.execute(
                    "UPDATE videos SET thumbnail_path = ? WHERE id = ?",
                    (new_name, int(row["id"])),
                )
                converted += 1
                bytes_saved += saved
            else:
                failed += 1

    kb_saved = round(bytes_saved / 1024, 1)
    msg = f"Optimized {converted} thumbnail(s) to WebP (saved {kb_saved} KB)."
    if failed:
        msg += f" {failed} could not be converted and were kept as-is."
    return RedirectResponse(url=f"/backup?msg={quote_plus(msg)}", status_code=303)


@app.get("/backup/export.zip")
async def export_zip():
    """Download data/library.db and data/thumbs/ as a single zip archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if DB_PATH.exists():
            zf.write(DB_PATH, arcname="library.db")
        if THUMBS_DIR.exists():
            for thumb_file in THUMBS_DIR.iterdir():
                if thumb_file.is_file():
                    zf.write(thumb_file, arcname=f"thumbs/{thumb_file.name}")

    filename = f"video-library-backup-{date.today().isoformat()}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/backup/export.json")
async def export_json():
    """Export all videos and metadata as a JSON file."""
    with db_session() as conn:
        videos = export_all_videos(conn)
    payload = json.dumps({"videos": videos}, indent=2, ensure_ascii=False)
    filename = f"video-library-{date.today().isoformat()}.json"
    return Response(
        content=payload.encode("utf-8"),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/backup/export.csv")
async def export_csv():
    """Export all videos and metadata as a CSV file."""
    with db_session() as conn:
        videos = export_all_videos(conn)

    output = io.StringIO()
    fieldnames = [
        "url",
        "title",
        "site",
        "duration",
        "rating",
        "favorite",
        "watched",
        "watch_count",
        "performers",
        "tags",
        "notes",
        "date_added",
        "last_watched",
        "thumbnail_path",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for v in videos:
        writer.writerow(
            {
                "url": v["url"],
                "title": v["title"],
                "site": v["site"],
                "duration": v["duration"],
                "rating": v["rating"],
                "favorite": v["favorite"],
                "watched": v["watched"],
                "watch_count": v["watch_count"],
                "performers": ", ".join(v["performers"]),
                "tags": ", ".join(v["tags"]),
                "notes": v["notes"],
                "date_added": v["date_added"],
                "last_watched": v["last_watched"] or "",
                "thumbnail_path": v["thumbnail_path"],
            }
        )

    filename = f"video-library-{date.today().isoformat()}.csv"
    return Response(
        content=output.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/backup/import")
async def import_backup(file: UploadFile = File(...)):
    """Import videos from a JSON, CSV, or ZIP backup file."""
    if not file or not file.filename:
        return RedirectResponse(url="/backup?err=Please+choose+a+file+to+import.", status_code=303)

    filename = file.filename.lower()
    raw_bytes = await file.read()
    if not raw_bytes:
        return RedirectResponse(url="/backup?err=Uploaded+file+is+empty.", status_code=303)

    try:
        if filename.endswith(".json"):
            data = json.loads(raw_bytes.decode("utf-8"))
            records = data.get("videos", []) if isinstance(data, dict) else data
            if not isinstance(records, list):
                raise ValueError("JSON must be a list of videos or {\"videos\": [...]}.")
            with db_session() as conn:
                imported, skipped = import_video_records(conn, records)

        elif filename.endswith(".csv"):
            text = raw_bytes.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            records = list(reader)
            with db_session() as conn:
                imported, skipped = import_video_records(conn, records)

        elif filename.endswith(".zip"):
            ensure_directories()
            imported = 0
            skipped = 0
            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                # Copy any missing thumbnails safely (flatten to filename)
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    if member.filename.startswith("thumbs/"):
                        safe_name = Path(member.filename).name
                        if safe_name:
                            dest = THUMBS_DIR / safe_name
                            if not dest.exists():
                                dest.write_bytes(zf.read(member.filename))

                if "library.db" in zf.namelist():
                    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
                        tmp.write(zf.read("library.db"))
                        tmp_path = Path(tmp.name)
                    try:
                        src_conn = sqlite3.connect(tmp_path)
                        src_conn.row_factory = sqlite3.Row
                        records = export_all_videos(src_conn)
                        src_conn.close()
                    finally:
                        tmp_path.unlink(missing_ok=True)

                    with db_session() as conn:
                        imported, skipped = import_video_records(conn, records)
                else:
                    raise ValueError("Zip backup does not contain library.db.")
        else:
            return RedirectResponse(
                url="/backup?err=Unsupported+file+type.+Use+.json,+.csv,+or+.zip.",
                status_code=303,
            )

        msg = f"Imported {imported} video(s) ({skipped} duplicate/skipped)."
        return RedirectResponse(url=f"/backup?msg={quote_plus(msg)}", status_code=303)
    except Exception as exc:
        return RedirectResponse(
            url=f"/backup?err={quote_plus(f'Import failed: {exc}')}",
            status_code=303,
        )


# --- Phase 3 (Update): Duplicate Detection & Merge ---


@app.get("/duplicates", response_class=HTMLResponse)
async def duplicates_page(request: Request, msg: str = ""):
    """Scan library for likely duplicate pairs and show side-by-side comparison."""
    with db_session() as conn:
        pairs = find_duplicate_pairs(conn)
    return templates.TemplateResponse(
        request=request,
        name="duplicates.html",
        context={
            "pairs": pairs,
            "msg": msg,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/duplicates/merge")
async def duplicates_merge(keep_id: int = Form(...), drop_id: int = Form(...)):
    """Merge drop_id into keep_id, keeping alternate URL in video_urls."""
    with db_session() as conn:
        ok = merge_videos(conn, keep_id, drop_id)
    msg = "Videos merged! Alternate URL preserved." if ok else "Could not merge selected videos."
    return RedirectResponse(url=f"/duplicates?msg={quote_plus(msg)}", status_code=303)


@app.post("/duplicates/ignore")
async def duplicates_ignore(id_a: int = Form(...), id_b: int = Form(...)):
    """Mark a pair as 'Not a duplicate'."""
    with db_session() as conn:
        ignore_duplicate_pair(conn, id_a, id_b)
    return RedirectResponse(url="/duplicates?msg=Pair+marked+as+not+a+duplicate.", status_code=303)


# --- Phase 4 (Update): Dead Link Checker ---


@app.get("/dead-links", response_class=HTMLResponse)
async def dead_links_page(request: Request, page: int = Query(1, ge=1)):
    """Dead links view + background link checker controls."""
    with db_session() as conn:
        result = query_videos(conn, link_status="dead", page=page, per_page=24)
    job = get_link_check_job()
    return templates.TemplateResponse(
        request=request,
        name="dead_links.html",
        context={
            "videos": result["videos"],
            "total": result["total"],
            "page": result["page"],
            "total_pages": result["total_pages"],
            "pagination_base": "/dead-links",
            "job": job,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.post("/links/check", response_class=HTMLResponse)
async def links_check_start(request: Request, video_ids: list[int] = Form(default=[])):
    """Start a background link check on all videos or selected video IDs."""
    job = start_link_check(video_ids if video_ids else None)
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(
            request=request,
            name="partials/link_check_status.html",
            context={"job": job},
        )
    return RedirectResponse(url="/dead-links", status_code=303)


@app.get("/links/status", response_class=HTMLResponse)
async def links_check_status(request: Request, job_id: str = ""):
    """HTMX polling endpoint for dead link check progress."""
    job = get_link_check_job(job_id or None)
    if not job:
        return HTMLResponse("")
    return templates.TemplateResponse(
        request=request,
        name="partials/link_check_status.html",
        context={"job": job},
    )


@app.post("/videos/{video_id}/mark-ok", response_class=HTMLResponse)
async def video_mark_ok(request: Request, video_id: int):
    """Reset a video's link_status to 'ok' (keep)."""
    with db_session() as conn:
        conn.execute(
            "UPDATE videos SET link_status = 'ok', fail_count = 0 WHERE id = ?",
            (video_id,),
        )
        video = get_video_by_id(conn, video_id)
    if request.headers.get("HX-Request") == "true" and video:
        return templates.TemplateResponse(
            request=request,
            name="partials/video_card.html",
            context={"video": video},
        )
    return RedirectResponse(url=request.headers.get("referer") or "/dead-links", status_code=303)


# --- Phase 5 (Update): Video Downloader & HTML5 Range Player ---


@app.get("/videos/{video_id}/formats", response_class=HTMLResponse)
async def video_formats_modal(request: Request, video_id: int):
    """Fetch yt-dlp formats and render the quality picker modal."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if not video:
        return HTMLResponse('<div class="alert alert-error">Video not found.</div>')

    info = await run_in_threadpool(list_formats, video["url"])
    cfg = load_config()
    return templates.TemplateResponse(
        request=request,
        name="partials/quality_modal.html",
        context={
            "video": video,
            "options": info["options"],
            "error": info["error"],
            "default_quality": cfg.get("default_quality", "best"),
            "has_ffmpeg": is_ffmpeg_installed(),
        },
    )


@app.post("/videos/{video_id}/download")
async def video_download_start(video_id: int, quality: str = Form("best")):
    """Queue a background download with the chosen quality."""
    start_download(video_id, quality=quality, remember_default=True)
    return RedirectResponse(url="/downloads", status_code=303)


@app.get("/downloads", response_class=HTMLResponse)
async def downloads_page(request: Request):
    """Downloads manager page with live progress, saved files, disk space, and ffmpeg check."""
    cfg = load_config()
    disk = get_disk_space_info(cfg["download_dir"])
    tasks = list_download_tasks()

    downloaded_videos: list[dict] = []
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, title, url, site, local_path, download_quality
            FROM videos
            WHERE deleted_at IS NULL AND local_path != ''
            ORDER BY id DESC
            """
        ).fetchall()
    for r in rows:
        item = dict(r)
        lp = Path(str(item["local_path"]))
        item["file_exists"] = lp.exists() and lp.is_file()
        item["file_size"] = format_bytes(lp.stat().st_size) if item["file_exists"] else ""
        item["file_name"] = lp.name
        downloaded_videos.append(item)

    return templates.TemplateResponse(
        request=request,
        name="downloads.html",
        context={
            "tasks": tasks,
            "downloaded_videos": downloaded_videos,
            "disk": disk,
            "download_dir": cfg["download_dir"],
            "has_ffmpeg": is_ffmpeg_installed(),
            "has_lock": bool(cfg["pin_or_password"]),
        },
    )


@app.get("/downloads/status", response_class=HTMLResponse)
async def downloads_status(request: Request):
    """HTMX polling endpoint for active download tasks."""
    tasks = list_download_tasks()
    return templates.TemplateResponse(
        request=request,
        name="partials/downloads_list.html",
        context={"tasks": tasks},
    )


@app.post("/downloads/{task_id}/cancel")
async def download_cancel(task_id: str):
    cancel_download_task(task_id)
    return RedirectResponse(url="/downloads", status_code=303)


@app.post("/downloads/{task_id}/retry")
async def download_retry(task_id: str):
    retry_download_task(task_id)
    return RedirectResponse(url="/downloads", status_code=303)


@app.post("/downloads/open-folder")
async def downloads_open_folder():
    """Open the configured downloads folder in Windows Explorer."""
    folder = Path(load_config()["download_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(folder))
    return RedirectResponse(url="/downloads", status_code=303)


@app.post("/videos/{video_id}/delete-local")
async def video_delete_local(request: Request, video_id: int):
    delete_local_video_file(video_id)
    return RedirectResponse(url=request.headers.get("referer") or "/downloads", status_code=303)


@app.post("/videos/{video_id}/open-local")
async def video_open_local_player(request: Request, video_id: int):
    """Open the downloaded local video file with Windows' default media player."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if video and video.get("local_path"):
        lp = Path(str(video["local_path"]))
        if lp.exists() and os.name == "nt":
            os.startfile(str(lp))
    return RedirectResponse(url=request.headers.get("referer") or f"/videos/{video_id}/play", status_code=303)


@app.get("/videos/{video_id}/play", response_class=HTMLResponse)
async def video_play_page(request: Request, video_id: int):
    """Play a locally downloaded video in the browser using HTML5 <video>."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if not video or not video.get("local_path"):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="player.html",
        context={
            "video": video,
            "has_lock": bool(load_config()["pin_or_password"]),
        },
    )


@app.get("/videos/{video_id}/stream")
async def video_stream(request: Request, video_id: int):
    """Stream local video file with HTTP Range support for seeking."""
    with db_session() as conn:
        video = get_video_by_id(conn, video_id)
    if not video or not video.get("local_path"):
        raise HTTPException(status_code=404, detail="Local video not found")

    file_path = Path(str(video["local_path"]))
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File missing on disk")

    file_size = file_path.stat().st_size
    mime_type, _ = mimetypes.guess_type(str(file_path))
    content_type = mime_type or "video/mp4"
    range_header = request.headers.get("range")

    if not range_header:
        return FileResponse(file_path, media_type=content_type)

    # Parse Range: bytes=start-end
    try:
        unit, byte_range = range_header.split("=", 1)
        if unit.strip() != "bytes":
            raise ValueError()
        start_str, end_str = byte_range.split("-", 1)
        start = int(start_str) if start_str.strip() else 0
        end = int(end_str) if end_str.strip() else min(start + 1024 * 1024 - 1, file_size - 1)
        end = min(end, file_size - 1)
        if start > end or start >= file_size:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
    except ValueError:
        return FileResponse(file_path, media_type=content_type)

    chunk_len = end - start + 1

    def _iter_file():
        with file_path.open("rb") as f:
            f.seek(start)
            remaining = chunk_len
            while remaining > 0:
                data = f.read(min(65536, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(chunk_len),
    }
    return StreamingResponse(_iter_file(), status_code=206, media_type=content_type, headers=headers)


# --- Phase 6 (Update): Settings & Browser Extension API ---


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, msg: str = ""):
    """Render Settings page for download folder, quality, link schedule, trash retention, API token."""
    cfg = load_config()
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "cfg": cfg,
            "has_ffmpeg": is_ffmpeg_installed(),
            "msg": msg,
            "has_lock": bool(cfg["pin_or_password"]),
        },
    )


@app.post("/settings")
async def settings_save(
    download_dir: str = Form(""),
    default_quality: str = Form("best"),
    link_check_schedule: str = Form("off"),
    trash_retention_days: int = Form(30),
    regenerate_token: str = Form(""),
):
    """Save settings to config.json."""
    updates: dict = {
        "download_dir": download_dir.strip() or load_config()["download_dir"],
        "default_quality": default_quality,
        "link_check_schedule": link_check_schedule if link_check_schedule in ("off", "weekly", "monthly") else "off",
        "trash_retention_days": max(1, int(trash_retention_days)),
    }
    if regenerate_token == "1":
        updates["api_token"] = secrets.token_urlsafe(24)
    save_config(updates)
    return RedirectResponse(url="/settings?msg=Settings+saved.", status_code=303)


@app.get("/api/check-url")
async def api_check_url(url: str = Query(""), title: str = Query("")):
    """Check if URL is already in active library or looks like a duplicate (for extension)."""
    normalized = normalize_url(url)
    with db_session() as conn:
        found = get_video_by_url(conn, normalized) if normalized else None
        exact = found if (found and not found.get("deleted_at")) else None
        in_trash = found if (found and found.get("deleted_at")) else None
        likely = (
            find_likely_duplicates_for_candidate(conn, title=title)
            if (not exact and title.strip())
            else []
        )
    return JSONResponse(
        {
            "exact_match": {"id": exact["id"], "title": exact["title"]} if exact else None,
            "in_trash": {"id": in_trash["id"], "title": in_trash["title"]} if in_trash else None,
            "likely_matches": [
                {"id": m["video"]["id"], "title": m["video"]["title"], "score": m["score"]}
                for m in likely
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/add")
async def api_add_video(payload: dict = Body(...)):
    """Save a video from the browser extension (protected by X-API-Token)."""
    raw_url = str(payload.get("url") or "").strip()
    normalized = normalize_url(raw_url)
    if not normalized:
        raise HTTPException(status_code=400, detail="Valid URL is required.")

    with db_session() as conn:
        existing = get_video_by_url(conn, normalized)
        if existing and not existing.get("deleted_at"):
            raise HTTPException(
                status_code=409,
                detail=f'Already in library as "{existing["title"]}".',
            )

    thumb_url = str(payload.get("thumbnail_url") or "").strip()
    thumb_data_url = str(payload.get("thumbnail_data_url") or "").strip()
    duration = str(payload.get("duration") or "").strip()

    # Fallback to server-side metadata fetch if the page didn't expose a thumbnail
    if not thumb_url and not thumb_data_url:
        meta = await run_in_threadpool(fetch_metadata, normalized)
        if meta.get("thumbnail_url"):
            thumb_url = meta["thumbnail_url"]
        if not duration and meta.get("duration"):
            duration = meta["duration"]

    thumb_filename = ""
    if thumb_data_url.startswith("data:image/") and ";base64," in thumb_data_url:
        try:
            b64_part = thumb_data_url.split(";base64,", 1)[1]
            raw_img = base64.b64decode(b64_part)
            thumb_filename = await run_in_threadpool(save_thumbnail_bytes, raw_img, ".jpg")
        except Exception:
            thumb_filename = ""
    elif thumb_url:
        thumb_filename = await run_in_threadpool(download_thumbnail, thumb_url, normalized)

    performers = parse_comma_list(str(payload.get("performers") or ""))
    tags = parse_comma_list(str(payload.get("tags") or ""))
    title = str(payload.get("title") or "").strip() or normalized
    notes = str(payload.get("notes") or "").strip()
    try:
        rating = max(0, min(5, int(payload.get("rating") or 0)))
    except (TypeError, ValueError):
        rating = 0
    favorite = 1 if payload.get("favorite") else 0

    with db_session() as conn:
        if existing and existing.get("deleted_at"):
            # Restore trashed video and update its metadata
            vid = int(existing["id"])
            conn.execute("UPDATE videos SET deleted_at = NULL WHERE id = ?", (vid,))
            update_video(
                conn,
                vid,
                url=normalized,
                title=title,
                thumbnail_path=thumb_filename or str(existing.get("thumbnail_path") or ""),
                duration=duration or str(existing.get("duration") or ""),
                rating=rating,
                notes=notes,
                favorite=bool(favorite),
                watched=bool(existing.get("watched")),
                performers=performers,
                tags=tags,
            )
        else:
            vid = create_video(
                conn,
                url=normalized,
                title=title,
                thumbnail_path=thumb_filename,
                duration=duration,
                rating=rating,
                notes=notes,
                performers=performers,
                tags=tags,
            )
            if favorite:
                conn.execute("UPDATE videos SET favorite = 1 WHERE id = ?", (vid,))

    if payload.get("download"):
        start_download(vid, quality=load_config().get("default_quality", "best"), remember_default=False)

    return JSONResponse({"ok": True, "id": vid})


@app.post("/api/bulk-add")
async def api_bulk_add(payload: dict = Body(...)):
    """Queue multiple video URLs from the browser extension."""
    urls = payload.get("urls") or []
    if not isinstance(urls, list) or not urls:
        raise HTTPException(status_code=400, detail="No URLs provided.")
    job = start_bulk_job(
        "\n".join(str(u) for u in urls),
        str(payload.get("performers") or ""),
        str(payload.get("tags") or ""),
    )
    return JSONResponse({"ok": True, "total": job.total, "progress_url": f"/bulk-add/{job.job_id}"})


if __name__ == "__main__":
    cfg = load_config()
    uvicorn.run("app.main:app", host=LOCAL_HOST, port=cfg["port"], reload=False)
