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
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="")
CORS(app)

JOBS_LOCK = threading.Lock()
JOBS: Dict[str, Dict[str, Any]] = {}
EXECUTOR = ThreadPoolExecutor(max_workers=2)

INSTAGRAM_RE = re.compile(
    r"^https?://(www\.)?(instagram\.com|instagr\.am)/(reel|reels|p|tv)/([A-Za-z0-9_-]+)/?",
    re.IGNORECASE,
)


def is_valid_instagram_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    return bool(INSTAGRAM_RE.match(url.strip()))


def normalize_url(url: str) -> str:
    return url.strip().split("?")[0].rstrip("/") + "/"


def check_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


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


def probe_video_dimensions(file_path: Path) -> Dict[str, Any]:
    try:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,codec_name",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(file_path),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if len(lines) >= 2:
            return {
                "width": int(lines[0]),
                "height": int(lines[1]),
                "codec": lines[2] if len(lines) >= 3 else "unknown",
            }
    except Exception:
        pass
    return {"width": 0, "height": 0, "codec": "unknown"}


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

    width = info.get("width") or 0
    height = info.get("height") or 0
    formats = info.get("formats") or []
    best_h = height
    best_w = width
    for fmt in formats:
        fh = fmt.get("height") or 0
        fw = fmt.get("width") or 0
        if fh * fw > best_h * best_w:
            best_h = fh
            best_w = fw

    thumb = info.get("thumbnail") or ""
    duration_sec = info.get("duration") or 0
    uploader = info.get("uploader_id") or info.get("uploader") or info.get("channel") or "instagram"
    description = (info.get("description") or info.get("title") or "").strip()
    if len(description) > 220:
        description = description[:217] + "..."

    is_vertical = best_h >= best_w if (best_h and best_w) else True
    target_res = "2160×3840" if is_vertical else "3840×2160"

    return {
        "url": clean_url,
        "id": info.get("id") or uuid.uuid4().hex[:10],
        "title": info.get("title") or f"Reel by @{uploader}",
        "caption": description or "Instagram Reel",
        "uploader": uploader.lstrip("@"),
        "duration": duration_sec,
        "duration_label": format_duration(duration_sec),
        "thumbnail": thumb,
        "width": best_w,
        "height": best_h,
        "resolution_label": f"{best_w}×{best_h}" if best_w and best_h else "HD",
        "target_4k_label": target_res,
        "is_already_4k": max(best_w, best_h) >= 3840 or min(best_w, best_h) >= 2160,
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
    }


def update_job(job_id: str, **kwargs: Any) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kwargs)
            JOBS[job_id]["updated_at"] = time.time()


def upscale_to_4k(input_path: Path, output_path: Path, job_id: str) -> Dict[str, Any]:
    dims = probe_video_dimensions(input_path)
    width = dims["width"]
    height = dims["height"]

    # Maintain aspect ratio: vertical reels -> 2160x3840, horizontal -> 3840x2160
    if width and height:
        is_vertical = height >= width
    else:
        is_vertical = True

    if is_vertical:
        scale_filter = (
            "scale=2160:3840:force_original_aspect_ratio=decrease:flags=lanczos,"
            "pad=2160:3840:(ow-iw)/2:(oh-ih)/2:black,"
            "unsharp=5:5:0.4:5:5:0.0"
        )
        target_label = "2160×3840 (4K)"
    else:
        scale_filter = (
            "scale=3840:2160:force_original_aspect_ratio=decrease:flags=lanczos,"
            "pad=3840:2160:(ow-iw)/2:(oh-ih)/2:black,"
            "unsharp=5:5:0.4:5:5:0.0"
        )
        target_label = "3840×2160 (4K)"

    update_job(
        job_id,
        status="upscaling",
        progress=68,
        stage=f"FFmpeg tho 4K ({target_label}) upscale avutundi...",
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_path),
        "-vf",
        scale_filter,
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        str(output_path),
    ]

    process = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if process.returncode != 0 or not output_path.exists():
        raise RuntimeError("FFmpeg 4K upscale fail ayindi: " + (process.stderr[-300:] or "unknown error"))

    final_dims = probe_video_dimensions(output_path)
    return {
        "width": final_dims["width"] or (2160 if is_vertical else 3840),
        "height": final_dims["height"] or (3840 if is_vertical else 2160),
        "label": target_label,
    }


def process_download_job(job_id: str, url: str, mode: str) -> None:
    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        if yt_dlp is None:
            raise RuntimeError("yt-dlp install kaledu.")
        if mode in ("4k", "mp3") and not check_ffmpeg():
            raise RuntimeError("FFmpeg system lo dorakaledu. 4K upscale & MP3 kosam FFmpeg install cheyandi.")

        update_job(job_id, status="fetching", progress=8, stage="Reel info fetch chestunnanu...")
        clean_url = normalize_url(url)

        def progress_hook(d: Dict[str, Any]) -> None:
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                if total > 0:
                    pct = int(15 + (downloaded / total) * (48 if mode == "4k" else 78))
                    update_job(
                        job_id,
                        status="downloading",
                        progress=min(pct, 63 if mode == "4k" else 93),
                        stage=f"Original quality download ({int((downloaded / total) * 100)}%)...",
                    )
                else:
                    update_job(job_id, status="downloading", progress=35, stage="Original quality download...")
            elif d.get("status") == "finished":
                update_job(
                    job_id,
                    status="processing",
                    progress=64 if mode == "4k" else 94,
                    stage="Download complete, processing...",
                )

        ydl_opts = get_ydl_base_opts()
        ydl_opts["progress_hooks"] = [progress_hook]
        ydl_opts["outtmpl"] = str(job_dir / "source.%(ext)s")

        if mode == "mp3":
            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }
            ]
        else:
            ydl_opts["format"] = "bestvideo+bestaudio/best"
            ydl_opts["merge_output_format"] = "mp4"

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
            size_mb = round(final_path.stat().st_size / (1024 * 1024), 2)
            update_job(
                job_id,
                status="ready",
                progress=100,
                stage="MP3 audio ready!",
                file_path=str(final_path),
                file_name=final_name,
                file_size_mb=size_mb,
                resolution="320 kbps MP3",
                download_url=f"/api/file/{job_id}",
                uploader=uploader,
                title=info.get("title") or f"Reel by @{uploader}",
            )
            return

        # Video modes: "4k" or "original"
        mp4_candidates = [p for p in job_dir.glob("source.*") if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")]
        if not mp4_candidates:
            raise RuntimeError("Video file download kaledu.")
        source_video = mp4_candidates[0]
        src_dims = probe_video_dimensions(source_video)

        if mode == "4k":
            already_4k = max(src_dims["width"], src_dims["height"]) >= 3840 or min(src_dims["width"], src_dims["height"]) >= 2160
            if already_4k:
                final_name = f"{uploader}_{reel_id}_4K_native.mp4"
                final_path = job_dir / final_name
                shutil.move(str(source_video), str(final_path))
                res_label = f"{src_dims['width']}×{src_dims['height']} (Native 4K)"
            else:
                final_name = f"{uploader}_{reel_id}_4K.mp4"
                final_path = job_dir / final_name
                upscaled = upscale_to_4k(source_video, final_path, job_id)
                res_label = f"{upscaled['width']}×{upscaled['height']} (4K Upscaled)"
                try:
                    source_video.unlink(missing_ok=True)
                except Exception:
                    pass
        else:
            final_name = f"{uploader}_{reel_id}_original.mp4"
            final_path = job_dir / final_name
            shutil.move(str(source_video), str(final_path))
            res_label = (
                f"{src_dims['width']}×{src_dims['height']} (Original)"
                if src_dims["width"] and src_dims["height"]
                else "Original Best"
            )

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
        update_job(
            job_id,
            status="error",
            progress=0,
            stage="Error",
            error=str(exc),
        )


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
        resp = requests.get(
            img_url,
            timeout=15,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "image/jpeg")
        return Response(resp.content, content_type=content_type)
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
    mode = (data.get("mode") or "4k").lower()
    if mode not in ("4k", "original", "mp3"):
        mode = "4k"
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
            "progress": 2,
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
    mode = (data.get("mode") or "4k").lower()
    if mode not in ("4k", "original", "mp3"):
        mode = "4k"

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
                "progress": 2,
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

    return send_file(zip_path, as_attachment=True, download_name="instagram_reels_4k.zip")


if __name__ == "__main__":
    print("Reel4K server starting at http://127.0.0.1:5000")
    print(f"yt-dlp available: {yt_dlp is not None}")
    print(f"ffmpeg available: {check_ffmpeg()}")
    app.run(host="127.0.0.1", port=5000, debug=False)
