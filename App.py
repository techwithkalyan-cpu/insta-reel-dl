```python
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests
from flask import Flask, Response, jsonify, request, send_file, send_from_directory
from flask_cors import CORS

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", str(BASE_DIR / "downloads")))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

MAX_FILE_AGE_SECONDS = 30 * 60  # Auto-cleanup after 30 minutes to save hosting disk

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="")
CORS(app)

JOBS_LOCK = threading.Lock()
JOBS: Dict[str, Dict[str, Any]] = {}
EXECUTOR = ThreadPoolExecutor(max_workers=3)

INSTAGRAM_RE = re.compile(
    r"^https?://(www\.)?(instagram\.com|instagr\.am)/(([^/\s]+/)?(reel|reels|p|tv|share)/([A-Za-z0-9_-]+))/?",
    re.IGNORECASE,
)


def is_valid_instagram_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    return bool(INSTAGRAM_RE.match(url.strip()))


def normalize_url(url: str) -> str:
    clean = url.strip()
    if clean.lower().startswith("http"):
        clean = "https://" + clean.split("://", 1)[1]
    if "/share/" in clean.lower():
        try:
            resp = requests.get(
                clean,
                allow_redirects=True,
                timeout=15,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if resp.url and "instagram.com" in resp.url:
                clean = resp.url
        except Exception:
            pass
    return clean.split("?")[0].rstrip("/") + "/"


def check_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def get_cookies_file() -> Optional[str]:
    cookies_path = BASE_DIR / "cookies.txt"
    return str(cookies_path) if cookies_path.exists() else None


def safe_filename(name: str, fallback: str = "instagram_reel") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip())
    cleaned = cleaned.strip("._")[:60]
    return cleaned or fallback


def format_duration(seconds: Optional[float]) -> str:
    if not seconds:
        return "0:00"
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def cleanup_old_jobs() -> None:
    now = time.time()
    to_remove: List[str] = []
    with JOBS_LOCK:
        for jid, job in JOBS.items():
            if now - job.get("created_at", now) > MAX_FILE_AGE_SECONDS:
                to_remove.append(jid)
        for jid in to_remove:
            JOBS.pop(jid, None)
    for jid in to_remove:
        job_dir = DOWNLOAD_DIR / jid
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
    # Remove old batch zip files
    for zpath in DOWNLOAD_DIR.glob("reels_batch_*.zip"):
        try:
            if now - zpath.stat().st_mtime > MAX_FILE_AGE_SECONDS:
                zpath.unlink(missing_ok=True)
        except Exception:
            pass


def probe_video_dimensions(file_path: Path) -> Dict[str, Any]:
    if shutil.which("ffprobe") is None:
        return {"width": 0, "height": 0}
    try:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(file_path),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=20)
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if len(lines) >= 2:
            return {"width": int(lines[0]), "height": int(lines[1])}
    except Exception:
        pass
    return {"width": 0, "height": 0}


def get_ydl_base_opts() -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
    }
    cookies = get_cookies_file()
    if cookies:
        opts["cookiefile"] = cookies
    return opts


def fetch_reel_metadata(url: str) -> Dict[str, Any]:
    if yt_dlp is None:
        raise RuntimeError("yt-dlp install kaledu. Run: pip install -r requirements.txt")

    clean_url = normalize_url(url)
    opts = get_ydl_base_opts()
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(clean_url, download=False)

    best_w = info.get("width") or 0
    best_h = info.get("height") or 0
    for fmt in info.get("formats") or []:
        fh = fmt.get("height") or 0
        fw = fmt.get("width") or 0
        if fh * fw > best_h * best_w:
            best_h = fh
            best_w = fw

    duration_sec = info.get("duration") or 0
    uploader = info.get("uploader_id") or info.get("uploader") or info.get("channel") or "instagram"
    description = (info.get("description") or info.get("title") or "").strip()
    if len(description) > 220:
        description = description[:217] + "..."

    return {
        "url": clean_url,
        "id": info.get("id") or uuid.uuid4().hex[:10],
        "title": info.get("title") or f"Reel by @{uploader}",
        "caption": description or "Instagram Reel",
        "uploader": uploader.lstrip("@"),
        "duration": duration_sec,
        "duration_label": format_duration(duration_sec),
        "thumbnail": info.get("thumbnail") or "",
        "width": best_w,
        "height": best_h,
        "resolution_label": f"{best_w}×{best_h}" if best_w and best_h else "Best Available",
    }


def update_job(job_id: str, **kwargs: Any) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kwargs)
            JOBS[job_id]["updated_at"] = time.time()


def process_download_job(job_id: str, url: str, mode: str) -> None:
    cleanup_old_jobs()
    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        if yt_dlp is None:
            raise RuntimeError("yt-dlp install kaledu.")
        if mode == "mp3" and not check_ffmpeg():
            raise RuntimeError("MP3 audio extract cheyadaniki FFmpeg avasaram. Hosting lo Dockerfile use cheyandi leda Video mode select cheyandi.")

        update_job(job_id, status="fetching", progress=10, stage="Reel info fetch chestunnanu...")
        clean_url = normalize_url(url)

        def progress_hook(d: Dict[str, Any]) -> None:
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                if total > 0:
                    pct = int(15 + (downloaded / total) * 75)
                    update_job(
                        job_id,
                        status="downloading",
                        progress=min(pct, 92),
                        stage=f"Original quality download ({int((downloaded / total) * 100)}%)...",
                    )
                else:
                    update_job(job_id, status="downloading", progress=45, stage="Original quality download...")
            elif d.get("status") == "finished":
                update_job(job_id, status="processing", progress=94, stage="File ready chestunnanu...")

        ydl_opts = get_ydl_base_opts()
        ydl_opts["progress_hooks"] = [progress_hook]
        ydl_opts["outtmpl"] = str(job_dir / "source.%(ext)s")

        if mode == "mp3":
            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
        else:
            # Original highest quality without any re-encoding or upscaling
            if check_ffmpeg():
                ydl_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
                ydl_opts["merge_output_format"] = "mp4"
            else:
                # Works even without FFmpeg using single progressive MP4 stream
                ydl_opts["format"] = "best[ext=mp4]/best"

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=True)

        uploader = safe_filename(info.get("uploader_id") or info.get("uploader") or "reel")
        reel_id = safe_filename(info.get("id") or job_id[:8])

        if mode == "mp3":
            mp3_files = list(job_dir.glob("*.mp3"))
            if not mp3_files:
                raise RuntimeError("MP3 file generate kaledu.")
            src_file = mp3_files[0]
            final_name = f"{uploader}_{reel_id}_audio.mp3"
            final_path = job_dir / final_name
            src_file.rename(final_path)
            res_label = "MP3 Audio"
        else:
            candidates = [
                p for p in job_dir.glob("source.*")
                if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")
            ]
            if not candidates:
                raise RuntimeError("Video file download kaledu.")
            src_file = candidates[0]
            ext = src_file.suffix.lower()
            final_name = f"{uploader}_{reel_id}_original{ext}"
            final_path = job_dir / final_name
            shutil.move(str(src_file), str(final_path))
            dims = probe_video_dimensions(final_path)
            if dims["width"] and dims["height"]:
                res_label = f"{dims['width']}×{dims['height']} (Original)"
            else:
                w = info.get("width") or 0
                h = info.get("height") or 0
                res_label = f"{w}×{h} (Original)" if w and h else "Original Best Quality"

        size_mb = round(final_path.stat().st_size / (1024 * 1024), 2)
        update_job(
            job_id,
            status="ready",
            progress=100,
            stage="Download ready!",
            file_path=str(final_path),
            file_name=final_name,
            file_size_mb=size_mb,
            resolution=res_label,
            download_url=f"/api/file/{job_id}",
            uploader=uploader,
            title=info.get("title") or f"Reel by @{uploader}",
        )
    except Exception as exc:
        update_job(job_id, status="error", progress=0, stage="Error", error=str(exc))


@app.route("/")
def serve_index() -> Any:
    return send_from_directory(str(STATIC_DIR), "index.html")


@app.route("/api/health")
def api_health() -> Any:
    return jsonify(
        {
            "ok": True,
            "yt_dlp": yt_dlp is not None,
            "ffmpeg": check_ffmpeg(),
            "cookies_present": get_cookies_file() is not None,
        }
    )


@app.route("/api/thumbnail")
def api_thumbnail() -> Any:
    img_url = (request.args.get("url") or "").strip()
    parsed = urlparse(img_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return jsonify({"error": "Invalid thumbnail URL"}), 400
    try:
        resp = requests.get(img_url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        return Response(resp.content, content_type=resp.headers.get("Content-Type", "image/jpeg"))
    except Exception:
        return jsonify({"error": "Thumbnail load kaledu"}), 502


@app.route("/api/info", methods=["POST"])
def api_info() -> Any:
    data = request.get_json(silent=True) or {}
    urls = data.get("urls")
    if not urls and data.get("url"):
        urls = [data["url"]]
    if not urls or not isinstance(urls, list):
        return jsonify({"error": "Instagram Reel link ivvandi."}), 400

    results = []
    for raw_url in urls[:20]:
        if not is_valid_instagram_url(raw_url):
            results.append({"url": raw_url, "ok": False, "error": "Valid Instagram Reel link kadu."})
            continue
        try:
            meta = fetch_reel_metadata(raw_url)
            meta["ok"] = True
            if meta.get("thumbnail"):
                meta["thumbnail_proxy"] = f"/api/thumbnail?url={requests.utils.quote(meta['thumbnail'], safe='')}"
            results.append(meta)
        except Exception as exc:
            results.append({"url": raw_url, "ok": False, "error": str(exc)})

    return jsonify({"items": results})


@app.route("/api/download", methods=["POST"])
def api_download() -> Any:
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    mode = (data.get("mode") or "original").lower()
    if mode not in ("original", "mp3"):
        mode = "original"
    if not is_valid_instagram_url(url):
        return jsonify({"error": "Valid Instagram Reel link ivvandi."}), 400

    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {
            "job_id": job_id,
            "url": normalize_url(url),
            "mode": mode,
            "title": data.get("title") or "Instagram Reel",
            "uploader": data.get("uploader") or "",
            "status": "queued",
            "progress": 3,
            "stage": "Queue lo add ayindi...",
            "created_at": time.time(),
            "updated_at": time.time(),
        }

    EXECUTOR.submit(process_download_job, job_id, url, mode)
    return jsonify({"job_id": job_id, "status": "queued"})


@app.route("/api/batch", methods=["POST"])
def api_batch() -> Any:
    data = request.get_json(silent=True) or {}
    urls: List[str] = data.get("urls") or []
    mode = (data.get("mode") or "original").lower()
    if mode not in ("original", "mp3"):
        mode = "original"

    created = []
    for raw_url in urls[:20]:
        if not is_valid_instagram_url(raw_url):
            continue
        job_id = uuid.uuid4().hex
        with JOBS_LOCK:
            JOBS[job_id] = {
                "job_id": job_id,
                "url": normalize_url(raw_url),
                "mode": mode,
                "title": "Instagram Reel",
                "uploader": "",
                "status": "queued",
                "progress": 3,
                "stage": "Queue lo add ayindi...",
                "created_at": time.time(),
                "updated_at": time.time(),
            }
        EXECUTOR.submit(process_download_job, job_id, raw_url, mode)
        created.append(job_id)

    if not created:
        return jsonify({"error": "Valid Instagram Reel links em levu."}), 400
    return jsonify({"job_ids": created, "status": "queued"})


@app.route("/api/job/<job_id>")
def api_job_status(job_id: str) -> Any:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Job dorakaledu."}), 404
        return jsonify({k: v for k, v in job.items() if k != "file_path"})


@app.route("/api/file/<job_id>")
def api_file(job_id: str) -> Any:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job or job.get("status") != "ready" or not job.get("file_path"):
        return jsonify({"error": "File inka ready kaledu."}), 404
    file_path = Path(job["file_path"])
    if not file_path.exists():
        return jsonify({"error": "File server lo ledu."}), 404
    return send_file(file_path, as_attachment=True, download_name=job.get("file_name") or file_path.name)


@app.route("/api/batch-zip", methods=["POST"])
def api_batch_zip() -> Any:
    data = request.get_json(silent=True) or {}
    job_ids: List[str] = data.get("job_ids") or []
    ready_files: List[tuple[Path, str]] = []
    with JOBS_LOCK:
        for jid in job_ids:
            job = JOBS.get(jid)
            if job and job.get("status") == "ready" and job.get("file_path"):
                fp = Path(job["file_path"])
                if fp.exists():
                    ready_files.append((fp, job.get("file_name") or fp.name))

    if not ready_files:
        return jsonify({"error": "Zip cheyadaniki ready files levu."}), 400

    zip_path = DOWNLOAD_DIR / f"reels_batch_{uuid.uuid4().hex[:8]}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for fp, arcname in ready_files:
            zf.write(fp, arcname=arcname)

    return send_file(zip_path, as_attachment=True, download_name="instagram_reels.zip")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"ReelDL server starting at http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
```
