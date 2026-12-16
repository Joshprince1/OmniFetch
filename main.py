from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Optional
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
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

DOWNLOAD_DIR.mkdir(exist_ok=True)
STATIC_DIR.mkdir(exist_ok=True)


def check_runtime_requirements() -> None:
    """Validate required local files and external tools at startup."""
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

    if shutil.which("ffmpeg") is None:
        logger.warning(
            "FFmpeg not found on PATH. Video/audio merging, MP3 conversion, and clip trimming require FFmpeg."
        )
    else:
        logger.info("Startup check passed: FFmpeg detected on PATH.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    check_runtime_requirements()
    yield


app = FastAPI(title="OmniFetch", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# In-memory job tracker
jobs: dict[str, dict] = {}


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

    if any(k in lower for k in ("login", "sign in", "private", "cookies", "authentication", "403", "forbidden")):
        cookie_hint = (
            f"Make sure you are logged into the site in '{browser}' or try another browser."
            if browser and browser.lower() != "none"
            else "Select a logged-in browser under 'Session Cookies (Auth)' and retry."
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


def build_base_opts(browser: Optional[str] = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "extractor_retries": 3,
    }
    if browser and browser.lower() != "none":
        opts["cookiesfrombrowser"] = (browser.lower(),)
    return opts


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "index_exists": INDEX_FILE.exists(),
        "index_bytes": INDEX_FILE.stat().st_size if INDEX_FILE.exists() else 0,
        "ffmpeg_installed": shutil.which("ffmpeg") is not None,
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
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Please paste a URL before clicking Preview.")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(
            status_code=400,
            detail="URL must start with http:// or https://.",
        )

    opts = build_base_opts(req.browser)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            raw_info = ydl.extract_info(url, download=False)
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
    req: DownloadRequest,
    start_sec: Optional[float],
    end_sec: Optional[float],
):
    jobs[job_id]["status"] = "downloading"

    def progress_hook(d: dict):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            pct = round((downloaded / total) * 100, 1) if total else 0.0
            jobs[job_id]["progress"] = pct
            jobs[job_id]["speed"] = d.get("_speed_str", "").strip()
        elif d["status"] == "finished":
            jobs[job_id]["progress"] = 99.0
            jobs[job_id]["status"] = "converting"

    opts = build_base_opts(req.browser)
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
            info = ydl.extract_info(req.url.strip(), download=True)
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

            jobs[job_id]["status"] = "completed"
            jobs[job_id]["progress"] = 100.0
            jobs[job_id]["filename"] = final_file.name
    except Exception as e:
        logger.warning("Download job %s failed: %s", job_id, e)
        jobs[job_id]["status"] = "error"
        jobs[job_id]["error"] = format_friendly_error(
            str(e), mode=req.mode, browser=req.browser
        )


@app.post("/api/download")
def start_download(req: DownloadRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Please enter a URL before downloading.")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(
            status_code=400,
            detail="URL must start with http:// or https://.",
        )

    try:
        start_sec, end_sec = resolve_trim_range(req.start_time, req.end_time)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    job_id = str(uuid.uuid4())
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
        args=(job_id, req, start_sec, end_sec),
        daemon=True,
    )
    thread.start()
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Download job '{job_id}' was not found.")
    return job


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