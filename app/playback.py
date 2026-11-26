"""Private, bounded playback derivatives and range streaming. Originals stay intact."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import imageio_ffmpeg
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from app.config import OUTPUT_DIR, settings
from app.gcs_util import parse_gcs_uri
from app.omni_client import _requests_session
from app.workspace import _bearer

VERSION = "v1"
MAX_SOURCE = 128 * 1024 * 1024
MAX_CACHE = 256 * 1024 * 1024
RANGE = re.compile(r"^bytes=(?:\d+-\d*|-\d+)$")
MEDIA_CACHE = "private, max-age=3600"
logger = logging.getLogger(__name__)
_http = threading.local()


def session():
    if not hasattr(_http, "session"):
        _http.session = _requests_session()
    return _http.session


def object_url(uri):
    bucket, name = parse_gcs_uri(uri)
    return f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(name, safe='')}"


def open_object(uri, *, byte_range=None):
    headers = {"Authorization": "Bearer " + _bearer(), "Accept-Encoding": "identity"}
    if byte_range:
        if not RANGE.fullmatch(byte_range):
            raise HTTPException(416, "A single byte range is required")
        headers["Range"] = byte_range
    return session().get(object_url(uri), params={"alt": "media"}, headers=headers,
                         stream=True, timeout=(8, 30))


def stream_object(uri, byte_range=None, *, mime="video/mp4"):
    """Open before returning headers; never wait for the whole video to download."""
    try:
        upstream = open_object(uri, byte_range=byte_range)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, "Video connection is temporarily unavailable") from exc
    if upstream.status_code not in {200, 206}:
        status = upstream.status_code
        content_range = upstream.headers.get("Content-Range")
        upstream.close()
        if status == 416:
            return StreamingResponse(iter(()), status_code=416,
                                     headers={"Content-Range": content_range or "bytes */0"})
        raise HTTPException(404 if status == 404 else 502, "Saved video is temporarily unavailable")
    headers = {"Accept-Ranges": "bytes", "Cache-Control": MEDIA_CACHE, "Vary": "Cookie"}
    for name in ["Content-Length", "Content-Range", "ETag", "Last-Modified"]:
        if upstream.headers.get(name):
            headers[name] = upstream.headers[name]

    def chunks():
        try:
            yield from upstream.iter_content(64 * 1024)
        finally:
            upstream.close()

    return StreamingResponse(chunks(), status_code=upstream.status_code, media_type=mime,
                             headers=headers, background=BackgroundTask(upstream.close))


class PlaybackAssets:
    def __init__(self, root=None):
        self.root = Path(root or OUTPUT_DIR / "playback")
        self.root.mkdir(parents=True, exist_ok=True)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="playback")
        self.lock = threading.RLock()
        self.states = {}
        self.futures = {}
        self.checked = {}

    @staticmethod
    def key(job):
        return hashlib.sha256((VERSION + ":" + (job.video_uri or job.video_path or job.id)).encode()).hexdigest()[:32]

    def directory(self, job):
        return self.root / self.key(job)

    def cloud_prefix(self, job):
        if settings.output_gcs_uri and job.video_uri and job.video_uri.startswith("gs://"):
            return settings.output_gcs_uri.rstrip("/") + "/playback/" + VERSION + "/" + self.key(job)
        return None

    def _trim(self):
        # A single producer owns temporary sources. Only completed inactive directories are evicted.
        paths = list(self.root.glob("*/*"))
        total = sum(p.stat().st_size for p in paths if p.is_file())
        with self.lock:
            active = {k for k, f in self.futures.items() if not f.done()}
        for directory in sorted(self.root.iterdir(), key=lambda p: p.stat().st_mtime):
            if total <= MAX_CACHE:
                break
            if not directory.is_dir() or directory.name in active:
                continue
            for path in directory.iterdir():
                total -= path.stat().st_size
                path.unlink(missing_ok=True)
            directory.rmdir()

    def _restore(self, job):
        directory = self.directory(job)
        local = directory / "manifest.json"
        if local.exists() and (directory / "preview.mp4").exists():
            return json.loads(local.read_text())
        prefix = self.cloud_prefix(job)
        if prefix:
            r = session().get(object_url(prefix + "/manifest.json"), params={"alt": "media"},
                              headers={"Authorization": "Bearer " + _bearer()}, timeout=(8, 12))
            if r.status_code == 404:
                return None
            r.raise_for_status()
            data = r.json()
            if data.get("version") == VERSION and data.get("key") == self.key(job):
                return data
        return None

    def status(self, job, *, prepare=True):
        key = self.key(job)
        with self.lock:
            state = self.states.get(key, {})
            future = self.futures.get(key)
            # Failed attempts cool down; opening another page never loops costly preparation.
            if prepare and not state.get("ready") and (not future or future.done()) and time.monotonic() >= state.get("retry_at", 0):
                if sum(not f.done() for f in self.futures.values()) < 3:
                    self.states[key] = {"state": "preparing"}
                    self.futures[key] = self.pool.submit(self._prepare, job)
                    state = self.states[key]
            if len(self.states) > 1000:
                for old in list(self.states):
                    if old != key and (old not in self.futures or self.futures[old].done()):
                        self.states.pop(old, None)
                        self.futures.pop(old, None)
                        if len(self.states) <= 800:
                            break
            return dict(state, key=key)

    def existing(self, job):
        """Discover persisted previews without waiting behind another video's encode."""
        key = self.key(job)
        with self.lock:
            if self.states.get(key, {}).get("ready"):
                return True
            if time.monotonic() < self.checked.get(key, 0):
                return False
            self.checked[key] = time.monotonic() + 60
            if len(self.checked) > 1000:
                self.checked.pop(next(iter(self.checked)))
        try:
            restored = self._restore(job)
        except Exception:
            return False
        if restored:
            with self.lock:
                self.states[key] = dict(restored, ready=True, state="ready")
            return True
        return False

    def ready(self, job):
        with self.lock:
            return self.states.get(self.key(job), {}).get("ready", False)

    def artifact(self, job, name):
        path = self.directory(job) / name
        if path.is_file():
            path.parent.touch()
            return path, None
        prefix = self.cloud_prefix(job)
        return None, prefix + "/" + name if prefix else None

    def _upload(self, path, uri, mime):
        bucket, name = parse_gcs_uri(uri)
        with path.open("rb") as data:
            r = session().post(f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o",
                               params={"uploadType": "media", "name": name}, data=data,
                               headers={"Authorization": "Bearer " + _bearer(), "Content-Type": mime}, timeout=(8, 90))
        r.raise_for_status()

    def _prepare(self, job):
        started = time.monotonic()
        key, directory = self.key(job), self.directory(job)
        directory.mkdir(parents=True, exist_ok=True)
        source = directory / "source.tmp.mp4"
        preview_tmp = directory / "preview.tmp.mp4"
        poster_tmp = directory / "poster.tmp.jpg"
        try:
            if job.duration_sec and job.duration_sec > 120:
                raise ValueError("Source too long for automatic preview")
            restored = self._restore(job)
            if restored:
                with self.lock:
                    self.states[key] = dict(restored, ready=True, state="ready")
                return
            if job.video_path and Path(job.video_path).is_file():
                input_path = Path(job.video_path)
                if input_path.stat().st_size > MAX_SOURCE:
                    raise ValueError("Source too large for automatic preview")
            elif job.video_uri and job.video_uri.startswith("gs://"):
                r = open_object(job.video_uri)
                try:
                    r.raise_for_status()
                    if int(r.headers.get("Content-Length", "0")) > MAX_SOURCE:
                        raise ValueError("Source too large for automatic preview")
                    count = 0
                    with source.open("wb") as out:
                        for chunk in r.iter_content(256 * 1024):
                            count += len(chunk)
                            if count > MAX_SOURCE:
                                raise ValueError("Source too large for automatic preview")
                            out.write(chunk)
                finally:
                    r.close()
                input_path = source
            else:
                raise ValueError("No supported source for preview")
            # The source remains the only input to downstream edits and downloads.
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            subprocess.run([ffmpeg, "-y", "-threads", "2", "-i", str(input_path),
                            "-map", "0:v:0", "-map", "0:a:0?", "-vf",
                            "scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                            "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "24",
                            "-maxrate", "2200k", "-bufsize", "4400k", "-pix_fmt", "yuv420p",
                            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(preview_tmp)],
                           check=True, capture_output=True, timeout=180)
            subprocess.run([ffmpeg, "-y", "-threads", "1", "-i", str(preview_tmp), "-frames:v", "1",
                            "-vf", "scale=480:-2", "-q:v", "4", str(poster_tmp)],
                           check=True, capture_output=True, timeout=20)
            manifest = {"version": VERSION, "key": key, "bytes": preview_tmp.stat().st_size}
            prefix = self.cloud_prefix(job)
            manifest_tmp = directory / "manifest.tmp.json"
            manifest_tmp.write_text(json.dumps(manifest))
            if prefix:
                # Publish the marker last, so partial uploads are never advertised as ready.
                self._upload(preview_tmp, prefix + "/preview.mp4", "video/mp4")
                self._upload(poster_tmp, prefix + "/poster.jpg", "image/jpeg")
                self._upload(manifest_tmp, prefix + "/manifest.json", "application/json")
            preview_tmp.replace(directory / "preview.mp4")
            poster_tmp.replace(directory / "poster.jpg")
            manifest_tmp.replace(directory / "manifest.json")
            with self.lock:
                self.states[key] = dict(manifest, ready=True, state="ready")
            logger.info("Playback preview prepared: bytes=%s elapsed=%.2fs", manifest["bytes"], time.monotonic() - started)
        except Exception as exc:
            # Derivative failure never changes the completed generation or removes the original.
            with self.lock:
                self.states[key] = {"state": "unavailable", "retry_at": time.monotonic() + 300}
            logger.warning("Playback preview unavailable: %s", type(exc).__name__)
        finally:
            for path in directory.glob("*.tmp.*"):
                path.unlink(missing_ok=True)
            self._trim()


playback_assets = PlaybackAssets()
