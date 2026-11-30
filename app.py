import os
import json
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Literal
from urllib.parse import urlparse

try:
    import yt_dlp
    from fastapi import FastAPI, HTTPException, Query
    from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
    from pydantic import BaseModel, Field
except ImportError as exc:
    sys.exit(f"Missing dependency: {exc}\nRun: pip install fastapi uvicorn 'yt-dlp[default]' pydantic")


# -------------------------------------------------------------
# CONFIGURATION
# -------------------------------------------------------------

APP_NAME = "harsha-downloader-api"
VERSION = "1.1.0"

# Vercel serverless functions have a read-only application directory.
# Use /tmp there; local/long-running deployments keep ./downloads by default.
_DEFAULT_DOWNLOAD_DIR = "/tmp/downloads" if os.getenv("VERCEL") == "1" else "./downloads"
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", _DEFAULT_DOWNLOAD_DIR)).resolve()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Auto-delete finished files after N seconds (default: 1 hour)
FILE_TTL_SECONDS = int(os.getenv("FILE_TTL_SECONDS", "3600"))

# Hard limit on concurrent active downloads
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "3"))

# Optional browser cookie extraction (chrome/firefox/edge/safari)
DEFAULT_COOKIES_FROM = os.getenv("COOKIES_FROM_BROWSER", "").strip()

# Optional HTTP/SOCKS proxy
DEFAULT_PROXY = os.getenv("PROXY", "").strip()

# Default audio codec and bitrate
DEFAULT_AUDIO_FORMAT = os.getenv("AUDIO_FORMAT", "mp3")
DEFAULT_AUDIO_QUALITY = os.getenv("AUDIO_QUALITY", "192")

# Domain restriction (empty string = unrestricted)
ALLOWED_DOMAINS = [
    d.strip().lower()
    for d in os.getenv("ALLOWED_DOMAINS", "").split(",")
    if d.strip()
]


# -------------------------------------------------------------
# PLATFORM REGISTRY & VALIDATION
# -------------------------------------------------------------

SUPPORTED_PLATFORMS = {
    "youtube.com": "YouTube",
    "youtu.be": "YouTube (short)",
    "instagram.com": "Instagram",
    "facebook.com": "Facebook",
    "fb.watch": "Facebook",
    "snapchat": "Snapchat (best-effort)",
    "twitter.com": "Twitter/X",
    "x.com": "Twitter/X",
    "tiktok.com": "TikTok",
    "vimeo.com": "Vimeo",
    "dailymotion.com": "Dailymotion",
    "twitch.tv": "Twitch",
    "reddit.com": "Reddit",
    "soundcloud.com": "SoundCloud",
    "linkedin.com": "LinkedIn",
    "pinterest.com": "Pinterest",
    "tumblr.com": "Tumblr",
    "vk.com": "VK",
    "bilibili.com": "Bilibili",
    "rumble.com": "Rumble",
    "streamable.com": "Streamable",
}


def validate_url(url: str) -> str:
    """Sanitizes and checks validity of incoming target URLs."""
    if not url or not isinstance(url, str):
        raise HTTPException(status_code=400, detail="URL is required")

    url = url.strip()
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only HTTP/HTTPS URLs are supported")
    if not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid URL hostname")

    host = parsed.netloc.lower().split(":")[0]
    host = host[4:] if host.startswith("www.") else host

    if ALLOWED_DOMAINS:
        allowed = any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)
        if not allowed:
            raise HTTPException(
                status_code=403,
                detail=f"Domain '{host}' not permitted. Allowed: {', '.join(ALLOWED_DOMAINS)}",
            )

    return url


def detect_platform(url: str) -> Optional[str]:
    host = urlparse(url).netloc.lower().split(":")[0]
    host = host[4:] if host.startswith("www.") else host
    if host in SUPPORTED_PLATFORMS:
        return SUPPORTED_PLATFORMS[host]
    for domain, name in SUPPORTED_PLATFORMS.items():
        if host.endswith("." + domain):
            return name
    return None


def safe_filename(name: str, fallback: str = "download") -> str:
    name = re.sub(r"[^\w\s.\-]", "", name, flags=re.UNICODE).strip()
    name = re.sub(r"\s+", " ", name)
    name = name[:120].strip(" .")
    return name or fallback


# -------------------------------------------------------------
# JOB STORE & BACKGROUND WORKERS
# -------------------------------------------------------------

JOBS: dict = {}
JOBS_LOCK = threading.Lock()
_ACTIVE = threading.Semaphore(MAX_CONCURRENT)


class Job:
    def __init__(self, job_id: str, url: str, mode: str, fmt: str):
        self.id = job_id
        self.url = url
        self.mode = mode
        self.format = fmt
        self.status = "queued"  # queued | downloading | completed | failed | expired
        self.progress = 0.0
        self.stage = "queued"
        self.filename: Optional[str] = None
        self.filepath: Optional[str] = None
        self.filesize: Optional[int] = None
        self.error: Optional[str] = None
        self.info: dict = {}
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.completed_at: Optional[str] = None
        self.expires_at: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "mode": self.mode,
            "format": self.format,
            "status": self.status,
            "progress": round(self.progress, 2),
            "stage": self.stage,
            "filename": self.filename,
            "filesize": self.filesize,
            "error": self.error,
            "platform": detect_platform(self.url),
            "title": self.info.get("title"),
            "uploader": self.info.get("uploader"),
            "duration": self.info.get("duration"),
            "thumbnail": self.info.get("thumbnail"),
            "created_at": self.created_at,
            "completed_at": self.completed_at,
            "expires_at": self.expires_at,
            "download_url": (
                f"/files/{self.id}/{self.filename}"
                if self.status == "completed" and self.filename
                else None
            ),
        }


def build_ydl_opts(
    mode: str,
    outtmpl: str,
    cookies_from: str = "",
    cookies_file: str = "",
    proxy: str = "",
    extra: Optional[dict] = None,
    hooks=None,
) -> dict:
    opts: dict = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "restrictfilenames": True,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "no_warnings": True,
        "quiet": True,
        "nocheckcertificate": True,
        "socket_timeout": 30,
        "ffmpeg_location": shutil.which("ffmpeg"),
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        },
    }

    if cookies_file:
        opts["cookiefile"] = cookies_file
    if cookies_from:
        opts["cookiesfrombrowser"] = (cookies_from,)
    if proxy:
        opts["proxy"] = proxy
    if hooks:
        opts["progress_hooks"] = hooks
    if extra:
        opts.update(extra)

    if mode == "audio":
        opts.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": opts.pop("_afmt", "mp3"),
                "preferredquality": DEFAULT_AUDIO_QUALITY,
            }],
        })
    else:
        opts.update({
            "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
            "merge_output_format": "mp4",
        })

    return opts


def extract_info(url: str, cookies_from: str = "", cookies_file: str = "", proxy: str = "") -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        },
    }
    if cookies_file:
        opts["cookiefile"] = cookies_file
    if cookies_from:
        opts["cookiesfrombrowser"] = (cookies_from,)
    if proxy:
        opts["proxy"] = proxy

    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def run_download(job: Job, cookies_from: str, cookies_file: str, proxy: str, extra: dict, quality: str = DEFAULT_AUDIO_QUALITY):
    job_dir = DOWNLOAD_DIR / job.id
    job_dir.mkdir(parents=True, exist_ok=True)

    def progress_hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            if total:
                job.progress = min(99.0, (done / total) * 100)
            job.stage = "downloading"
        elif d.get("status") == "finished":
            job.progress = 99.0
            job.stage = "finalising"

    try:
        with _ACTIVE:
            job.status = "downloading"
            job.stage = "starting"

            outtmpl = str(job_dir / "%(title).150s.%(ext)s")
            opts = build_ydl_opts(
                mode=job.mode,
                outtmpl=outtmpl,
                cookies_from=cookies_from,
                cookies_file=cookies_file,
                proxy=proxy,
                extra=extra,
                hooks=[progress_hook],
            )
            if job.mode == "audio":
                opts["postprocessors"][0]["preferredcodec"] = job.format
                opts["postprocessors"][0]["preferredquality"] = quality

            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(job.url, download=True)
                job.info = {
                    "title": info.get("title"),
                    "uploader": info.get("uploader") or info.get("channel"),
                    "duration": info.get("duration"),
                    "thumbnail": info.get("thumbnail"),
                    "extractor": info.get("extractor_key") or info.get("extractor"),
                }

            produced = sorted(
                [p for p in job_dir.iterdir() if p.is_file() and p.suffix.lower() != ".part"],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not produced:
                raise RuntimeError("Download completed but output artifact not found")

            final = produced[0]
            ext = final.suffix or (".mp3" if job.mode == "audio" else ".mp4")
            target = job_dir / f"{safe_filename(final.stem)}{ext}"
            if final != target:
                shutil.move(str(final), str(target))

            job.filename = target.name
            job.filepath = str(target)
            job.filesize = target.stat().st_size
            job.status = "completed"
            job.progress = 100.0
            job.stage = "done"
            job.completed_at = datetime.now(timezone.utc).isoformat()
            job.expires_at = datetime.fromtimestamp(
                time.time() + FILE_TTL_SECONDS, tz=timezone.utc
            ).isoformat()

    except Exception as exc:
        job.status = "failed"
        job.stage = "error"
        job.error = f"{type(exc).__name__}: {exc}"
        job.completed_at = datetime.now(timezone.utc).isoformat()


# -------------------------------------------------------------
# DISK RETENTION & CLEANUP LOOP
# -------------------------------------------------------------

def cleanup_loop():
    while True:
        time.sleep(60)
        if FILE_TTL_SECONDS <= 0:
            continue
        now = time.time()
        with JOBS_LOCK:
            stale = [
                j for j in JOBS.values()
                if j.status in ("completed", "failed") and j.filepath
                and os.path.exists(j.filepath)
                and os.path.getmtime(j.filepath) < now - FILE_TTL_SECONDS
            ]
        for j in stale:
            try:
                shutil.rmtree(DOWNLOAD_DIR / j.id, ignore_errors=True)
                j.status = "expired"
                j.filepath = None
            except Exception:
                pass


threading.Thread(target=cleanup_loop, daemon=True).start()


# -------------------------------------------------------------
# FASTAPI APPLICATION & CONTROLLERS
# -------------------------------------------------------------

app = FastAPI(
    title=APP_NAME,
    version=VERSION,
    description="Universal media download engine for social and video streaming platforms.",
)

# Add owner credits to every JSON response (binary video/audio responses stay untouched).
from starlette.responses import Response as StarletteResponse

@app.middleware("http")
async def add_owner_credits(request, call_next):
    response = await call_next(request)
    content_type = response.headers.get("content-type", "")
    if "application/json" not in content_type:
        return response

    body = b"".join([chunk async for chunk in response.body_iterator])
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            payload["credits"] = {
                "api": "presence 🔑",
                "Owner": "@invalidharsha",
                "telegram": "@HARSHA_CODES",
            }
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except Exception:
        return StarletteResponse(
            content=body,
            status_code=response.status_code,
            headers={k: v for k, v in response.headers.items() if k.lower() not in {"content-length", "content-encoding"}},
            media_type=content_type,
        )

    headers = {
        k: v for k, v in response.headers.items()
        if k.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
    }
    return StarletteResponse(
        content=encoded,
        status_code=response.status_code,
        headers=headers,
        media_type="application/json",
    )


class DownloadRequest(BaseModel):
    url: str = Field(..., description="Target media URL")
    mode: Literal["video", "audio"] = Field("video", description="video or audio")
    format: str = Field("mp3", description="Audio codec when mode=audio (mp3|m4a|opus|flac|wav)")
    quality: str = Field("192", description="Audio bitrate kbps (64|128|192|256|320)")
    cookies_from: str = Field("", description="Browser to pull cookies from: chrome|firefox|edge|safari")
    cookies_file: str = Field("", description="Path to Netscape cookies.txt")
    proxy: str = Field("", description="HTTP/SOCKS proxy URL")
    playlist: bool = Field(False, description="Download whole playlist if supported")
    wait: bool = Field(False, description="Block until finished (max 300s) and return file directly")


@app.get("/", tags=["meta"])
def root():
    return {
        "app": APP_NAME,
        "version": VERSION,
        "docs": "/docs",
        "supported": list(SUPPORTED_PLATFORMS.values()),
        "endpoints": {
            "POST /download": "Queue download job asynchronously",
            "GET  /status/{job_id}": "Poll current progress and download link",
            "GET  /files/{job_id}/{filename}": "Download binary artifact",
            "GET  /direct?url=": "Wait for processing and return the file directly",
            "GET  /info?url=": "Metadata inspection without downloading",
            "GET  /health": "Health and queue diagnostics",
        },
    }


@app.get("/health", tags=["meta"])
def health():
    with JOBS_LOCK:
        counts = {}
        for j in JOBS.values():
            counts[j.status] = counts.get(j.status, 0) + 1
    return {
        "status": "ok",
        "version": VERSION,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "download_dir": str(DOWNLOAD_DIR),
        "max_concurrent": MAX_CONCURRENT,
        "file_ttl_seconds": FILE_TTL_SECONDS,
        "jobs": counts,
    }


@app.get("/info", tags=["media"])
def get_info(url: str = Query(..., description="Media URL")):
    url = validate_url(url)
    cookies_from = DEFAULT_COOKIES_FROM
    proxy = DEFAULT_PROXY
    try:
        info = extract_info(url, cookies_from=cookies_from, proxy=proxy)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not extract info: {exc}")

    return {
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "extractor": info.get("extractor_key") or info.get("extractor"),
        "platform": detect_platform(url),
        "is_live": info.get("is_live"),
        "formats_available": len(info.get("formats") or []),
        "has_video": any(f.get("vcodec") not in (None, "none") for f in (info.get("formats") or [])),
        "has_audio": any(f.get("acodec") not in (None, "none") for f in (info.get("formats") or [])),
    }


@app.post("/download", tags=["media"])
def start_download(req: DownloadRequest):
    url = validate_url(req.url)

    if req.mode == "audio":
        allowed = {"mp3", "m4a", "opus", "flac", "wav"}
        if req.format not in allowed:
            raise HTTPException(status_code=400, detail=f"Audio format must be one of {sorted(allowed)}")
        allowed_qualities = {"64", "128", "192", "256", "320"}
        if req.quality not in allowed_qualities:
            raise HTTPException(status_code=400, detail=f"Audio quality must be one of {sorted(allowed_qualities)}")
    else:
        req.format = ""

    cookies_from = req.cookies_from or DEFAULT_COOKIES_FROM
    proxy = req.proxy or DEFAULT_PROXY

    job_id = uuid.uuid4().hex[:16]
    job = Job(job_id, url, req.mode, req.format or DEFAULT_AUDIO_FORMAT)
    with JOBS_LOCK:
        JOBS[job_id] = job

    extra = {}
    if req.playlist:
        extra["noplaylist"] = False

    thread = threading.Thread(
        target=run_download,
        args=(job, cookies_from, req.cookies_file, proxy, extra, req.quality),
        daemon=True,
    )
    thread.start()

    if req.wait:
        deadline = time.time() + 300
        while time.time() < deadline and job.status in ("queued", "downloading"):
            time.sleep(0.5)
        if job.status != "completed":
            raise HTTPException(status_code=500, detail=job.error or "Timed out")
        return JSONResponse(
            status_code=200,
            content={**job.to_dict(), "download_url": f"/files/{job.id}/{job.filename}"},
        )

    return {
        "job_id": job.id,
        "status": job.status,
        "platform": detect_platform(url),
        "poll": f"/status/{job.id}",
    }


@app.get("/status/{job_id}", tags=["media"])
def get_status(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.to_dict()


@app.get("/files/{job_id}/{filename}", tags=["media"])
def get_file(job_id: str, filename: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != "completed" or not job.filepath or not os.path.exists(job.filepath):
        raise HTTPException(status_code=404, detail="File not ready or expired")

    if filename != job.filename:
        raise HTTPException(status_code=403, detail="Filename mismatch")

    media_type = "audio/mpeg" if job.mode == "audio" else "video/mp4"
    return FileResponse(
        job.filepath,
        media_type=media_type,
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/direct", tags=["media"])
def direct_download(
    url: str = Query(..., min_length=8, max_length=4096),
    mode: Literal["video", "audio"] = Query("video"),
    fmt: str = Query("mp3"),
    timeout: int = Query(300, ge=10, le=600),
):
    """
    Browser-friendly endpoint:
    paste /direct?url=<encoded-media-url> into a browser and receive
    the resulting file as an attachment when processing finishes.
    For bots/apps, prefer POST /download + GET /status/{job_id}.
    """
    url = validate_url(url)

    if mode == "audio":
        allowed = {"mp3", "m4a", "opus", "flac", "wav"}
        if fmt not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"Audio format must be one of {sorted(allowed)}",
            )
        if not shutil.which("ffmpeg"):
            raise HTTPException(
                status_code=503,
                detail="FFmpeg is required for audio conversion but was not found",
            )

    job_id = uuid.uuid4().hex[:16]
    job = Job(job_id, url, mode, fmt if mode == "audio" else "")
    with JOBS_LOCK:
        JOBS[job_id] = job

    threading.Thread(
        target=run_download,
        args=(job, DEFAULT_COOKIES_FROM, "", DEFAULT_PROXY, {}, DEFAULT_AUDIO_QUALITY),
        daemon=True,
    ).start()

    deadline = time.time() + timeout
    while time.time() < deadline and job.status in ("queued", "downloading"):
        time.sleep(0.4)

    if job.status == "failed":
        raise HTTPException(status_code=422, detail=job.error or "Download failed")
    if job.status != "completed" or not job.filepath or not os.path.isfile(job.filepath):
        raise HTTPException(
            status_code=504,
            detail={
                "message": "Download is still processing or timed out",
                "job_id": job.id,
                "status_url": f"/status/{job.id}",
            },
        )

    media_type = "audio/mpeg" if job.mode == "audio" else "video/mp4"
    return FileResponse(
        job.filepath,
        media_type=media_type,
        filename=job.filename,
        headers={"Content-Disposition": f'attachment; filename="{job.filename}"'},
    )


# -------------------------------------------------------------
# SERVER RUNNER
# -------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    print(f"\n==========================================")
    print(f" {APP_NAME} v{VERSION} Initialized")
    print(f" Output Cache   : {DOWNLOAD_DIR}")
    print(f" FFmpeg Engine  : {'FOUND' if shutil.which('ffmpeg') else 'NOT FOUND (Required for audio)'}")
    print(f" Worker Limit   : {MAX_CONCURRENT} concurrent tasks")
    print(f" Interactive UI : http://localhost:8000/docs")
    print(f"==========================================\n")

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
