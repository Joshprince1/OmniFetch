from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import random
import re
import shutil
import threading
import time
from typing import Any, Optional
from urllib.parse import urlparse
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import yt_dlp

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("omnifetch")

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = STATIC_DIR / "index.html"
FAVICON_FILE = STATIC_DIR / "favicon.ico"
ICON_PNG_FILE = STATIC_DIR / "icon-192.png"
LOGO_SVG_FILE = STATIC_DIR / "logo.svg"

FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
    "<rect width='64' height='64' rx='16' fill='#0b0f19'/>"
    "<rect x='2' y='2' width='60' height='60' rx='14' fill='none' stroke='#3b82f6' stroke-width='3'/>"
    "<path d='M32 15v24m0 0-10-10m10 10 10-10M18 47h28' "
    "stroke='#3b82f6' stroke-width='4.5' stroke-linecap='round' stroke-linejoin='round' fill='none'/>"
    "</svg>"
)

LOGO_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 240 64' role='img' aria-label='OmniFetch Logo'>"
    "<rect x='4' y='6' width='52' height='52' rx='14' fill='#0b0f19' stroke='#3b82f6' stroke-width='3'/>"
    "<path d='M30 17v21m0 0-8-8m8 8 8-8M18 45h24' "
    "stroke='#3b82f6' stroke-width='4' stroke-linecap='round' stroke-linejoin='round' fill='none'/>"
    "<text x='68' y='41' fill='#f1f5f9' font-family='system-ui, -apple-system, Segoe UI, Roboto, sans-serif' "
    "font-size='28' font-weight='800' letter-spacing='-0.6'>Omni<tspan fill='#3b82f6'>Fetch</tspan></text>"
    "</svg>"
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

ALLOWED_BROWSERS = {"chrome", "edge", "firefox", "brave", "opera", "vivaldi", "chromium", "safari"}

TRANSIENT_MARKERS = (
    "timed out",
    "timeout",
    "temporary failure",
    "connection reset",
    "connection aborted",
    "10054",
    "502",
    "503",
    "504",
    "incomplete read",
)


@dataclass(frozen=True)
class RuntimeStatus:
    """Snapshot of required files, external binaries, and active auth cookies."""

    index_exists: bool
    index_bytes: int
    favicon_exists: bool
    logo_exists: bool
    ffmpeg_path: Optional[str]
    cookies_file_path: Optional[str]
    yt_dlp_version: str

    @property
    def ffmpeg_installed(self) -> bool:
        return self.ffmpeg_path is not None

    @property
    def cookies_file_active(self) -> bool:
        return self.cookies_file_path is not None


def get_cookie_file_candidates() -> list[Path]:
    """Build ordered cookie file candidates, honoring OMNIFETCH_COOKIE_FILE if set."""
    candidates: list[Path] = []
    env_cookie = os.environ.get("OMNIFETCH_COOKIE_FILE", "").strip()
    if env_cookie:
        candidates.append(Path(env_cookie))
    candidates.extend([
        Path("/etc/secrets/cookies.txt"),
        BASE_DIR / "cookies.txt",
    ])
    return candidates


def resolve_cookie_file() -> Optional[Path]:
    """Return the first existing, non-empty Netscape cookies.txt file."""
    for candidate in get_cookie_file_candidates():
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


DOWNLOAD_DIR.mkdir(exist_ok=True)
STATIC_DIR.mkdir(exist_ok=True)


def ensure_brand_assets() -> None:
    """Ensure static/logo.svg exists so /static/logo.svg and /logo.svg always resolve."""
    try:
        if not LOGO_SVG_FILE.exists() or LOGO_SVG_FILE.stat().st_size == 0:
            LOGO_SVG_FILE.write_text(LOGO_SVG, encoding="utf-8")
            logger.info("Generated brand logo SVG at '%s'.", LOGO_SVG_FILE)
    except OSError as exc:
        logger.warning("Could not write brand logo SVG '%s': %s", LOGO_SVG_FILE, exc)


def collect_runtime_status() -> RuntimeStatus:
    """Compute a fresh RuntimeStatus snapshot."""
    index_exists = INDEX_FILE.exists()
    index_bytes = INDEX_FILE.stat().st_size if index_exists else 0
    favicon_exists = (
        (FAVICON_FILE.is_file() and FAVICON_FILE.stat().st_size > 0)
        or (ICON_PNG_FILE.is_file() and ICON_PNG_FILE.stat().st_size > 0)
    )
    logo_exists = LOGO_SVG_FILE.is_file() and LOGO_SVG_FILE.stat().st_size > 0
    ffmpeg_path = shutil.which("ffmpeg")
    active_cookies = resolve_cookie_file()
    yt_dlp_version = getattr(getattr(yt_dlp, "version", None), "__version__", "unknown")
    return RuntimeStatus(
        index_exists=index_exists,
        index_bytes=index_bytes,
        favicon_exists=favicon_exists,
        logo_exists=logo_exists,
        ffmpeg_path=ffmpeg_path,
        cookies_file_path=str(active_cookies) if active_cookies is not None else None,
        yt_dlp_version=yt_dlp_version,
    )


def check_runtime_requirements() -> RuntimeStatus:
    """Validate required local files and external tools at startup."""
    ensure_brand_assets()

    if not INDEX_FILE.exists():
        logger.error(
            "Startup check failed: '%s' is missing. Create static/index.html to serve the web UI.",
            INDEX_FILE,
        )
    elif INDEX_FILE.stat().st_size == 0:
        logger.warning(
            "Startup check warning: '%s' exists but is empty (0 bytes).",
            INDEX_FILE,
        )
    else:
        logger.info("Startup check passed: found '%s'.", INDEX_FILE)

    status = collect_runtime_status()

    if not status.ffmpeg_installed:
        logger.warning(
            "FFmpeg not found on PATH. Video/audio merging, MP3 conversion, and clip trimming require FFmpeg."
        )
    else:
        logger.info("Startup check passed: FFmpeg detected at '%s'.", status.ffmpeg_path)

    if status.cookies_file_active:
        logger.info("Cookie fallback active using '%s'.", status.cookies_file_path)
    else:
        logger.info(
            "No cookies.txt found; using browser cookies (when selected) or anonymous access."
        )

    return status


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    app_instance.state.runtime = check_runtime_requirements()
    yield


app = FastAPI(title="OmniFetch", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# In-memory job tracker (guarded by jobs_lock for thread safety)
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()


def update_job(job_id: str, **fields: Any) -> None:
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(fields)


class InspectRequest(BaseModel):
    url: str
    browser: Optional[str] = None


class DownloadRequest(BaseModel):
    url: str
    mode: str = "video"               # "video" (MP4) or "audio" (MP3)
    quality: str = "best"             # "best", "1080", "720", "480", or "320", "192", "128"
    browser: Optional[str] = None
    start_time: Optional[str] = None  # e.g., "00:30", "01:15:00", or "90"
    end_time: Optional[str] = None    # e.g., "01:45", "01:16:30", or "135"


def validate_and_normalize_url(raw_url: str, empty_message: str) -> str:
    """Validate that the URL is a clean http(s) URL without control characters."""
    url = (raw_url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail=empty_message)
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        raise HTTPException(status_code=400, detail="URL contains invalid control characters.")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(
            status_code=400,
            detail="URL must start with http:// or https://.",
        )
    parsed = urlparse(url)
    if not parsed.netloc:
        raise HTTPException(status_code=400, detail="URL is missing a valid domain name.")
    return url


def parse_timestamp_to_seconds(raw: Optional[str], label: str) -> Optional[float]:
    """Parse MM:SS, HH:MM:SS, or numeric seconds into float seconds."""
    if raw is None:
        return None
    val = raw.strip()
    if not val:
        return None

    if re.fullmatch(r"\d+(\.\d+)?", val):
        sec = float(val)
        if sec < 0:
            raise ValueError(f"{label} cannot be negative.")
        return sec

    parts = val.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(
            f"Invalid {label} '{val}'. Use MM:SS, HH:MM:SS, or seconds (e.g., 00:30 or 90)."
        )

    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(
            f"Invalid {label} '{val}'. Use MM:SS, HH:MM:SS, or seconds (e.g., 00:30 or 90)."
        ) from exc

    if any(n < 0 for n in nums):
        raise ValueError(f"{label} cannot contain negative values.")

    if len(parts) == 2:
        minutes, seconds = nums
        if seconds >= 60:
            raise ValueError(f"Invalid {label} '{val}': seconds must be less than 60.")
        return minutes * 60.0 + seconds

    hours, minutes, seconds = nums
    if minutes >= 60 or seconds >= 60:
        raise ValueError(
            f"Invalid {label} '{val}': minutes and seconds must each be less than 60."
        )
    return hours * 3600.0 + minutes * 60.0 + seconds


def resolve_trim_range(start_raw: Optional[str], end_raw: Optional[str]) -> tuple[Optional[float], Optional[float]]:
    start_sec = parse_timestamp_to_seconds(start_raw, "Start time")
    end_sec = parse_timestamp_to_seconds(end_raw, "End time")

    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        raise ValueError("End time must be greater than start time.")

    return start_sec, end_sec


def resolve_safe_download_path(filename: str) -> Path:
    """Ensure filename stays strictly inside DOWNLOAD_DIR."""
    clean_name = os.path.basename(filename)
    if not clean_name or clean_name in {".", ".."}:
        raise HTTPException(status_code=400, detail="Invalid filename.")

    candidate = (DOWNLOAD_DIR / clean_name).resolve()
    download_root = DOWNLOAD_DIR.resolve()
    if candidate.parent != download_root:
        raise HTTPException(status_code=400, detail="Invalid file path.")
    return candidate


def format_friendly_error(raw_error: str, mode: str = "video", browser: Optional[str] = None) -> str:
    """Convert raw yt-dlp or FFmpeg errors into clearer user-facing messages."""
    msg = (raw_error or "").strip()
    lower = msg.lower()

    if "drm" in lower or "widevine" in lower or "fairplay" in lower or "encrypted" in lower:
        return (
            "This media appears to be protected by DRM encryption, which cannot be "
            "downloaded or converted by OmniFetch."
        )

    if any(k in lower for k in ("captcha", "verify you are human", "unusual traffic", "challenge")):
        return (
            "The target platform triggered a human verification / anti-bot challenge for this request. "
            "Export a fresh Netscape cookies.txt while logged in to a browser session and place it in "
            "/etc/secrets/cookies.txt (Render) or ./cookies.txt (local), or retry after a short pause."
        )

    if any(k in lower for k in ("could not copy chrome cookie database", "permission denied", "locked", "sqlite3.operationalerror")):
        return (
            "Could not read browser cookies because the browser profile or cookie database is locked or unavailable. "
            "Close Chrome/Edge completely, select Firefox, or place a valid cookies.txt file in /etc/secrets/cookies.txt (Render) or ./cookies.txt (local)."
        )

    if any(k in lower for k in ("login", "sign in", "private", "cookies", "authentication", "403", "forbidden", "bot")):
        has_cookie_file = resolve_cookie_file() is not None
        if browser and browser.lower() != "none":
            cookie_hint = (
                f"Make sure you are logged into the site in '{browser}' (closed if Chrome/Edge), "
                "try Firefox, or provide a fresh cookies.txt."
            )
        elif has_cookie_file:
            cookie_hint = (
                "Your cookies.txt session may have expired or lack access to this specific post/account—"
                "export a fresh cookies.txt while logged in and update it."
            )
        else:
            cookie_hint = (
                "Select a logged-in browser under 'Session Cookies (Auth)' or add cookies.txt "
                "(/etc/secrets/cookies.txt on Render or ./cookies.txt locally) and retry."
            )
        return f"Access to this post or video is restricted or requires authentication. {cookie_hint}"

    if any(k in lower for k in ("unsupported url", "not a valid url", "incomplete url", "no suitable info extractor")):
        return (
            "This link is not supported or is incomplete. Check that the URL includes "
            "https:// and points to a valid public or accessible post/video."
        )

    if any(k in lower for k in ("nameresolutionerror", "getaddrinfo failed", "failed to resolve", "timed out", "connection")):
        return (
            "Network error while reaching the site. Check your internet connection, "
            "DNS/VPN settings, or try again in a moment."
        )

    if "ffmpeg" in lower or "postprocessing" in lower:
        target = "MP3 audio conversion" if mode == "audio" else "merging/trimming video into MP4"
        return (
            f"FFmpeg failed during {target}. Confirm FFmpeg is installed and available "
            "in your terminal PATH, then restart Uvicorn."
        )

    if "requested format is not available" in lower:
        return (
            "The selected quality/format is not available for this link. Try 'Best Available' "
            "or another quality option."
        )

    first_line = msg.splitlines()[0] if msg else "Unknown extraction or download error."
    return f"OmniFetch could not process this link: {first_line}"


def is_transient_error(exc: Exception) -> bool:
    """Return True for bounded network/socket/5xx errors safe to retry."""
    text = str(exc).lower()
    return any(marker in text for marker in TRANSIENT_MARKERS)


def extract_with_retry(
    ydl: yt_dlp.YoutubeDL,
    url: str,
    *,
    download: bool,
    attempts: int = 3,
    job_id: Optional[str] = None,
) -> Any:
    """Wrap yt_dlp.extract_info with bounded backoff for transient failures."""
    for attempt in range(1, attempts + 1):
        try:
            return ydl.extract_info(url, download=download)
        except Exception as exc:
            if attempt >= attempts or not is_transient_error(exc):
                raise
            sleep_s = min(8.0, (2 ** (attempt - 1))) + random.uniform(0.1, 0.5)
            logger.warning(
                "Transient yt-dlp error on attempt %d/%d for %s: %s (retrying in %.2fs)",
                attempt,
                attempts,
                url,
                exc,
                sleep_s,
            )
            if job_id:
                update_job(job_id, status="downloading", speed=f"retry {attempt}/{attempts}")
            time.sleep(sleep_s)


def apply_platform_profile(opts: dict[str, Any], url: str) -> dict[str, Any]:
    """Tune headers and referer for Facebook, Threads, LinkedIn, YouTube, TikTok, and Instagram."""
    host = (urlparse(url).hostname or "").lower()
    headers: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-Dest": "document",
        "Upgrade-Insecure-Requests": "1",
    }

    if "facebook.com" in host or "fb.watch" in host or "fb.com" in host:
        headers["Referer"] = "https://www.facebook.com/"
    elif "threads.net" in host or "threads.com" in host:
        headers["Referer"] = "https://www.threads.net/"
    elif "linkedin.com" in host or "lnkd.in" in host:
        headers["Referer"] = "https://www.linkedin.com/"
    elif "youtube.com" in host or "youtu.be" in host:
        headers["Referer"] = "https://www.youtube.com/"
    elif "tiktok.com" in host:
        headers["Referer"] = "https://www.tiktok.com/"
    elif "instagram.com" in host:
        headers["Referer"] = "https://www.instagram.com/"

    opts["http_headers"] = headers
    return opts


def apply_ytdlp_auth(opts: dict[str, Any], browser: Optional[str] = None) -> dict[str, Any]:
    """Apply selected browser cookies, or fall back to cookies.txt when browser is none/unset."""
    selected = (browser or "").strip().lower()
    if selected and selected != "none":
        if selected not in ALLOWED_BROWSERS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported browser '{browser}'. Choose None or a supported browser.",
            )
        opts["cookiesfrombrowser"] = (selected,)
        return opts

    cookie_file = resolve_cookie_file()
    if cookie_file is not None:
        opts["cookiefile"] = str(cookie_file)

    return opts


def sanitize_filename(name: str, fallback: str = "download", max_len: int = 80) -> str:
    """Repair mojibake, strip ellipses/control chars, and keep a safe filename."""
    if not name:
        return fallback
    text = name
    if any(ch in text for ch in ("\u00c3", "\u00e2", "\u00f0", "\u00c2", "\ufffd")):
        try:
            repaired = text.encode("latin-1", errors="strict").decode("utf-8", errors="ignore")
            if repaired:
                text = repaired
        except UnicodeEncodeError:
            pass
    text = text.replace("?", " ").replace("...", " ")
    text = re.sub(r"[\x00-\x1f\x7f<>:\"/\\|?*]+", " ", text)
    text = text.encode("ascii", errors="ignore").decode("ascii")
    text = re.sub(r"[^A-Za-z0-9._\- ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ._-")
    if not text:
        text = fallback
    return text[:max_len].rstrip(" ._-") or fallback


def build_js_runtimes() -> dict[str, dict[str, str]]:
    """Build deterministic yt-dlp js_runtimes config across Windows and Render."""
    explicit_deno = os.getenv("DENO_PATH") or shutil.which("deno")
    if explicit_deno:
        return {"deno": {"path": explicit_deno}}
    return {"deno": {}}


def build_base_opts(url: str, browser: Optional[str] = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "js_runtimes": build_js_runtimes(),
        "extractor_retries": 4,
        "retries": 4,
        "fragment_retries": 4,
        "socket_timeout": 30,
    }
    apply_platform_profile(opts, url)
    return apply_ytdlp_auth(opts, browser=browser)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    if FAVICON_FILE.is_file() and FAVICON_FILE.stat().st_size > 0:
        return FileResponse(
            path=str(FAVICON_FILE),
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    if ICON_PNG_FILE.is_file() and ICON_PNG_FILE.stat().st_size > 0:
        return FileResponse(
            path=str(ICON_PNG_FILE),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    return Response(
        content=FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/logo.svg", include_in_schema=False)
def logo():
    if LOGO_SVG_FILE.is_file() and LOGO_SVG_FILE.stat().st_size > 0:
        return FileResponse(
            path=str(LOGO_SVG_FILE),
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    return Response(
        content=LOGO_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/health")
def health_check():
    status = collect_runtime_status()
    return {
        "status": "ok" if status.ffmpeg_installed else "degraded",
        "index_exists": status.index_exists,
        "index_bytes": status.index_bytes,
        "favicon_exists": status.favicon_exists,
        "logo_exists": status.logo_exists,
        "ffmpeg_installed": status.ffmpeg_installed,
        "ffmpeg_path": status.ffmpeg_path,
        "yt_dlp_version": status.yt_dlp_version,
        "cookies_file_active": status.cookies_file_active,
        "cookies_file_path": status.cookies_file_path,
    }


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    if not INDEX_FILE.exists():
        raise HTTPException(
            status_code=500,
            detail=(
                f"UI file not found at '{INDEX_FILE}'. Create static/index.html in the "
                "omnifetch folder and refresh."
            ),
        )
    if INDEX_FILE.stat().st_size == 0:
        raise HTTPException(
            status_code=500,
            detail=f"UI file '{INDEX_FILE}' is empty. Paste the HTML UI code into it and save.",
        )
    return INDEX_FILE.read_text(encoding="utf-8")


@app.post("/api/inspect")
def inspect_link(req: InspectRequest):
    url = validate_and_normalize_url(
        req.url,
        empty_message="Please paste a URL before clicking Preview.",
    )

    opts = build_base_opts(url, req.browser)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            raw_info = extract_with_retry(ydl, url, download=False, attempts=3)
            if not raw_info:
                raise ValueError("No media metadata was returned for this link.")
            info = ydl.sanitize_info(raw_info)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("Inspect failed for URL '%s': %s", url, e)
        raise HTTPException(
            status_code=400,
            detail=format_friendly_error(str(e), browser=req.browser),
        )

    return {
        "title": info.get("title", "Untitled Media"),
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "uploader": info.get("uploader") or info.get("channel") or "Unknown Creator",
        "platform": info.get("extractor_key", "Web"),
    }


def run_download_job(
    job_id: str,
    url: str,
    req: DownloadRequest,
    start_sec: Optional[float],
    end_sec: Optional[float],
):
    update_job(job_id, status="downloading")

    def progress_hook(d: dict):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            pct = round((downloaded / total) * 100, 1) if total else 0.0
            update_job(job_id, progress=pct, speed=d.get("_speed_str", "").strip())
        elif d["status"] == "finished":
            update_job(job_id, progress=99.0, status="converting")

    try:
        opts = build_base_opts(url, req.browser)
    except HTTPException as exc:
        update_job(job_id, status="error", error=str(exc.detail))
        return

    out_template = str(DOWNLOAD_DIR / f"%(title).80s_{job_id[:6]}.%(ext)s")
    opts["outtmpl"] = out_template
    opts["progress_hooks"] = [progress_hook]

    if start_sec is not None or end_sec is not None:
        def range_callback(info_dict, _ydl):
            duration = info_dict.get("duration")
            effective_start = start_sec if start_sec is not None else 0.0
            effective_end = (
                end_sec
                if end_sec is not None
                else (float(duration) if duration else 10**9)
            )
            if effective_end <= effective_start:
                raise ValueError("End time must be greater than start time.")
            return [{"start_time": effective_start, "end_time": effective_end}]

        opts["download_ranges"] = range_callback
        if req.mode != "audio":
            opts["force_keyframes_at_cuts"] = True

    if req.mode == "audio":
        bitrate = req.quality if req.quality in {"128", "192", "320"} else "192"
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": bitrate,
            }
        ]
    else:
        if req.quality in {"1080", "720", "480"}:
            opts["format"] = (
                f"bv*[height<={req.quality}]+ba/b[height<={req.quality}]/bv*+ba/b"
            )
        else:
            opts["format"] = "bv*+ba/b"
        opts["merge_output_format"] = "mp4"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = extract_with_retry(ydl, url, download=True, attempts=2, job_id=job_id)
            if not info:
                raise ValueError("Extractor returned empty media details during download.")

            prepared = Path(ydl.prepare_filename(info))
            final_ext = ".mp3" if req.mode == "audio" else ".mp4"
            final_file = prepared.with_suffix(final_ext)

            if not final_file.exists():
                matches = list(DOWNLOAD_DIR.glob(f"*_{job_id[:6]}*{final_ext}"))
                if not matches:
                    matches = list(DOWNLOAD_DIR.glob(f"*_{job_id[:6]}*"))
                if matches:
                    final_file = matches[0]

            if not final_file.exists():
                raise FileNotFoundError(
                    "Download finished, but the final MP4/MP3 file was not found in downloads/."
                )

            update_job(job_id, status="completed", progress=100.0, filename=final_file.name, file_path=str(final_file))
    except Exception as e:
        logger.warning("Download job %s failed: %s", job_id, e)
        update_job(
            job_id,
            status="error",
            error=format_friendly_error(str(e), mode=req.mode, browser=req.browser),
        )


@app.post("/api/download")
def start_download(req: DownloadRequest):
    url = validate_and_normalize_url(
        req.url,
        empty_message="Please enter a URL before downloading.",
    )
    if req.browser and req.browser.strip().lower() not in ({"none"} | ALLOWED_BROWSERS):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported browser '{req.browser}'. Choose None or a supported browser.",
        )

    try:
        start_sec, end_sec = resolve_trim_range(req.start_time, req.end_time)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    job_id = str(uuid.uuid4())
    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "status": "queued",
            "progress": 0.0,
            "speed": "",
            "filename": None,
            "error": None,
        }

    thread = threading.Thread(
        target=run_download_job,
        args=(job_id, url, req, start_sec, end_sec),
        daemon=True,
    )
    thread.start()
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"Download job '{job_id}' was not found.")
        return dict(job)


@app.get("/api/files")
def list_recent_files():
    files = []
    for entry in DOWNLOAD_DIR.iterdir():
        if not entry.is_file() or entry.name.startswith("."):
            continue
        stat = entry.stat()
        ext = entry.suffix.lower().lstrip(".")
        files.append({
            "filename": entry.name,
            "type": "MP3" if ext == "mp3" else (ext.upper() or "FILE"),
            "size_bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            "_mtime": stat.st_mtime,
        })

    files.sort(key=lambda item: item["_mtime"], reverse=True)
    for item in files:
        item.pop("_mtime", None)

    return {"files": files[:50]}


@app.delete("/api/files")
def clear_all_files():
    deleted_count = 0
    failed_files = []
    download_root = DOWNLOAD_DIR.resolve()

    for entry in DOWNLOAD_DIR.iterdir():
        if not entry.is_file() or entry.name.startswith("."):
            continue
        resolved = entry.resolve()
        if resolved.parent != download_root:
            continue
        try:
            resolved.unlink()
            deleted_count += 1
        except OSError as e:
            failed_files.append(f"{entry.name} ({str(e)})")

    if failed_files:
        raise HTTPException(
            status_code=500,
            detail=f"Deleted {deleted_count} file(s), but could not delete: {', '.join(failed_files)}",
        )

    return {"deleted_count": deleted_count}


@app.get("/api/download/{job_id}/file")
def download_job_file(job_id: str):
    """Serve a completed job's output file by job_id to avoid encoding/ellipsis bugs."""
    with jobs_lock:
        raw_job = jobs.get(job_id)
        job = dict(raw_job) if isinstance(raw_job, dict) else None

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") != "completed":
        raise HTTPException(status_code=409, detail="Job is not completed yet")

    raw_path = job.get("file_path") or job.get("filepath") or job.get("output_path") or job.get("path")
    if not raw_path and job.get("filename"):
        raw_path = str(resolve_safe_download_path(job["filename"]))
    if not raw_path:
        raise HTTPException(status_code=404, detail="Output file path missing")

    target = Path(raw_path).resolve()
    base_dir = Path(job.get("output_dir") or DOWNLOAD_DIR).resolve()
    if base_dir not in target.parents and target != base_dir:
        raise HTTPException(status_code=403, detail="Invalid file path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File no longer exists on disk")

    safe_name = sanitize_filename(
        job.get("filename") or target.stem,
        fallback=f"omnifetch_{job_id[:8]}",
    )
    ext = target.suffix.lower() or ".bin"
    download_name = safe_name if safe_name.lower().endswith(ext) else f"{safe_name}{ext}"

    media_types = {
        ".mp4": "video/mp4",
        ".webm": "video/webm",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
    }
    return FileResponse(
        path=str(target),
        media_type=media_types.get(ext, "application/octet-stream"),
        filename=download_name,
    )


@app.get("/api/file/{filename}")
def download_file(filename: str):
    file_path = resolve_safe_download_path(filename)
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(
            status_code=404,
            detail=f"File '{file_path.name}' no longer exists in the downloads folder.",
        )
    return FileResponse(
        path=str(file_path),
        filename=file_path.name,
        media_type="application/octet-stream",
    )


@app.delete("/api/file/{filename}")
def delete_file(filename: str):
    file_path = resolve_safe_download_path(filename)
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(
            status_code=404,
            detail=f"File '{file_path.name}' was not found in downloads/.",
        )
    try:
        file_path.unlink()
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=f"Could not delete '{file_path.name}': {str(e)}",
        )
    return {"deleted": True, "filename": file_path.name}