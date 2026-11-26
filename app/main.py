from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request, UploadFile, File
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, HttpUrl, model_validator

from app.audio_direction import AudioPreferences
from app.config import (
    ACTIVE_PROXY,
    IS_CLOUD_RUN,
    OUTPUT_DIR,
    ROOT_DIR,
    gcs_prefix_for_inputs,
    settings,
)
from app.gcs_util import sign_gcs_read_url, stage_images_to_gcs
from app import prompt_enhancer
from app.jobs import (
    JobStatus,
    TERMINAL,
    resume_job,
    job_store,
    reuse_images_from_job,
    reuse_videos_from_job,
    followup_chain_id,
    run_generation_job,
)
from app.model_catalog import (
    CATALOG,
    SEED_MAX,
    duration_bounds,
    normalize_labels,
    profile_for,
    resolve_model,
    upscale_targets,
)
from app.omni_client import OmniAPIError
from app import omni_client
from app.prompt_utils import (
    EXAMPLE_IMAGES,
    EXAMPLE_PROMPT,
    download_image_as_base64,
    examples_payload,
    extract_reference_urls,
)

from app.workspace import workspace_id, owner_for, TOKEN_PATTERN, ConflictError, default_store
from app.playback import playback_assets, stream_object, MEDIA_CACHE


@asynccontextmanager
async def lifespan(app):
    job_store.repository = default_store()
    async def flush():
        while True:
            await asyncio.sleep(2)
            failed = False
            for job in list(job_store._jobs.values()):
                try:
                    await job_store.save(job)
                except Exception:
                    # Paid generation continues; reads expose persistence health separately.
                    failed = True
            app.state.storage_error = failed
    app.state.storage_error = False
    task = asyncio.create_task(flush())
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    for job in list(job_store._jobs.values()):
        await job_store.save(job)


app = FastAPI(
    title="Omni Flash Video Lab",
    version=settings.app_version,
    lifespan=lifespan,
    docs_url="/api/openapi",
    redoc_url=None,
)

@app.middleware("http")
async def workspace_context(request: Request, call_next):
    token = request.cookies.get("omni_workspace", "")
    owner = owner_for(token) if TOKEN_PATTERN.fullmatch(token) else "local"
    if int(request.headers.get("content-length", "0") or 0) > 28 * 1024 * 1024:
        return JSONResponse({"detail": "Request exceeds 28 MB. Upload media files separately."}, status_code=413)
    if request.method in {"POST", "PATCH", "DELETE"} and not _same_site(request):
        return JSONResponse({"detail": "Cross-origin changes are not allowed"}, status_code=403)
    if job_store.repository and owner == "local" and request.url.path.startswith("/api/") and request.url.path not in {"/api/health", "/api/workspace", "/api/examples", "/api/example"}:
        return JSONResponse({"detail": "Open the workspace before using the API"}, status_code=401)
    handle = workspace_id.set(owner)
    try:
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            if "Cache-Control" not in response.headers:
                response.headers["Cache-Control"] = "private, no-store"
        else:
            # The page and its scripts are revalidated on every load (a cheap 304),
            # so a new deployment is what the next refresh shows.
            response.headers["Cache-Control"] = "no-cache"
        return response
    finally:
        workspace_id.reset(handle)


def _same_site(request: Request) -> bool:
    """A change must come from the page this service served.

    Behind a front end the page's host can arrive as X-Forwarded-Host, and a
    local tunnel (`gcloud run services proxy`) serves the page from loopback.
    """
    origin = request.headers.get("origin")
    if not origin:
        return True
    parsed = urlparse(origin)
    served_as = {request.headers.get("host", "").lower()}
    served_as.update(h.strip().lower() for h in request.headers.get("x-forwarded-host", "").split(",") if h.strip())
    return parsed.netloc.lower() in served_as or parsed.hostname in {"localhost", "127.0.0.1", "::1"}


@app.exception_handler(ConflictError)
async def conflict_handler(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


def workspace_response(request, token):
    response = JSONResponse({"workspace": owner_for(token)[:12], "storage": "cloud" if settings.output_gcs_uri else "local", "version": settings.app_version})
    # Cloud Run terminates TLS in front of the container and reports it in this header.
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    response.set_cookie("omni_workspace", token, httponly=True, secure=https, samesite="strict", max_age=31536000)
    return response


@app.get("/api/workspace")
async def open_workspace(request: Request):
    token = request.cookies.get("omni_workspace", "")
    if not TOKEN_PATTERN.fullmatch(token):
        token = secrets.token_hex(32)
    return workspace_response(request, token)


class RestoreWorkspace(BaseModel):
    recovery_key: str


@app.post("/api/workspace")
async def restore_workspace(body: RestoreWorkspace, request: Request):
    try:
        owner_for(body.recovery_key)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return workspace_response(request, body.recovery_key)


@app.get("/api/workspace/export")
async def export_workspace(request: Request):
    return JSONResponse({"format": "omni-workspace-v1", "recovery_key": request.cookies.get("omni_workspace"), "note": "Keep private. This key opens your workspace on this deployment; media remains in cloud storage."}, headers={"Content-Disposition": 'attachment; filename="omni-workspace-recovery.json"'})


STATIC_DIR = ROOT_DIR / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ReferenceImage(BaseModel):
    """A still the browser already read, or an http(s) URL the server downloads.

    Public image hosts often block browser fetches. Edit and generate send the
    URL in this JSON body instead of reading the file in the page.
    """

    mime_type: str = "image/png"
    data: str | None = None
    url: str | None = None
    uri: str | None = None

    @model_validator(mode="after")
    def one_source(self):
        has_data = bool(self.data and len(self.data) >= 8)
        has_url = bool(self.url and self.url.startswith(("http://", "https://")))
        has_uri = bool(self.uri and self.uri.startswith("gs://"))
        if sum([has_data, has_url, has_uri]) != 1:
            raise ValueError("reference image needs exactly one of base64 data, http(s) url or uploaded gs:// uri")
        return self


class GcsUploadTestRequest(BaseModel):
    reference_images: list[ReferenceImage] = Field(..., min_length=1)


class MediaRef(BaseModel):
    mime_type: str = "video/mp4"
    data: str | None = None
    uri: str | None = None


class GenerateRequest(BaseModel):
    prompt: str = Field(default="", max_length=30000)
    request_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{8,80}$")
    image_urls: list[HttpUrl] = Field(default_factory=list)
    # Browser-fetched images — preferred when server cannot reach OSS DNS.
    reference_images: list[ReferenceImage] = Field(default_factory=list)
    # Reference clips for reference_to_video. data is base64, or uri is gs://.
    reference_videos: list[MediaRef] = Field(default_factory=list)
    duration: int = Field(default=8, ge=3, le=15)
    resolution: str = Field(default="720p")
    aspect_ratio: str = Field(default="16:9")
    generate_audio: bool = True
    no_subtitles: bool = True
    no_bgm: bool = False
    audio_preferences: AudioPreferences | None = None
    # generate | continue | edit | extend | upscale
    mode: str = Field(default="generate")
    # Omni generate task: text_to_video | image_to_video | frames_to_video | reference_to_video
    generate_task: str | None = None
    enhance_prompt: bool = False
    # Empty uses OMNI_MODEL. A known id or any custom model id is accepted.
    model: str | None = None
    seed: int | None = Field(default=None, ge=0, le=SEED_MAX)
    labels: dict[str, str] = Field(default_factory=dict)
    # Omni 1.2: continue from the stored interaction instead of re-uploading.
    stateful: bool = True
    # For continue/edit/extend/upscale: gs://…mp4 from a prior job (or any GCS video)
    source_video_uri: str | None = None
    source_job_id: str | None = None
    # Generate again using GCS refs already uploaded for this job.
    reuse_job_id: str | None = None


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/docs")
async def docs_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict:
    default_id, _profile, _assumed = resolve_model(None)
    return {
        "ok": True,
        "version": settings.app_version,
        "storage_ok": not getattr(app.state, "storage_error", False),
        "project_configured": bool(settings.google_cloud_project),
        "model": default_id,
        "models": [profile.to_public() for profile in CATALOG.values()],
        "input_gcs_uri": settings.input_gcs_uri or None,
        "output_gcs_uri": settings.output_gcs_uri or None,
        "image_delivery": "gcs" if (settings.input_gcs_uri or settings.output_gcs_uri) else "base64",
        "active_proxy": ACTIVE_PROXY,
        "google_api_trust_env": settings.google_api_trust_env,
        "video_playback": settings.video_playback,
        "runtime": "cloud_run" if IS_CLOUD_RUN else "local",
        "prompt_enhance": settings.prompt_enhance,
        "prompt_enhance_model": settings.prompt_enhance_model,
        "docs": "/docs",
    }


@app.post("/api/assets")
async def upload_asset(file: UploadFile = File(...)):
    from app.gcs_util import upload_local_file_to_gcs, guess_ext
    allowed = {"image/png", "image/jpeg", "image/webp", "image/heic", "image/heif", "video/mp4", "video/webm", "video/quicktime", "video/mpeg"}
    if file.content_type not in allowed:
        raise HTTPException(400, "Unsupported media type. Use PNG, JPEG, WebP, HEIC or MP4/WebM/MOV.")
    prefix = gcs_prefix_for_inputs()
    if not prefix:
        raise HTTPException(503, "Configure input cloud storage before uploading media")
    asset_id = secrets.token_hex(16)
    ext = guess_ext(file.filename or "", file.content_type)
    path = OUTPUT_DIR / f"upload-{asset_id}{ext}"
    size = 0
    try:
        with path.open("wb") as stream:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 20 * 1024 * 1024:
                    raise HTTPException(413, "Demo upload limit: 20 MB per file")
                stream.write(chunk)
        if size == 0:
            raise HTTPException(400, "The uploaded file is empty")
        uri = prefix + f"workspaces/{workspace_id.get()}/{asset_id}{ext}"
        await asyncio.to_thread(upload_local_file_to_gcs, path, gcs_uri=uri, mime_type=file.content_type)
        return {"uri": uri, "mime_type": file.content_type, "name": file.filename, "bytes": size}
    finally:
        path.unlink(missing_ok=True)
        await file.close()


@app.get("/api/example")
async def example() -> dict:
    return {
        "prompt": EXAMPLE_PROMPT,
        "image_urls": EXAMPLE_IMAGES,
        "duration": 8,
        "resolution": "720p",
        "aspect_ratio": "16:9",
        "generate_audio": True,
        "no_subtitles": True,
        "no_bgm": True,
        "generate_task": "reference_to_video",
    }


@app.get("/api/examples")
async def examples() -> dict:
    return examples_payload()


@app.get("/api/fetch-image")
async def fetch_image(url: str = Query(..., min_length=8)) -> dict:
    """Same-origin helper: server downloads the image (proxy DNS ok) → base64."""
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "url must be http(s)")
    try:
        data_b64, mime = await download_image_as_base64(url)
    except Exception as exc:
        raise HTTPException(502, f"download failed: {exc}") from exc
    return {"mime_type": mime, "data": data_b64, "url": url}


@app.post("/api/test-gcs-upload")
async def test_gcs_upload(body: GcsUploadTestRequest) -> dict:
    """Step-1 only: browser reference_images → local disk → GCS (no Omni)."""
    if not gcs_prefix_for_inputs():
        raise HTTPException(400, "INPUT_GCS_URI / OUTPUT_GCS_URI not configured")

    job = await job_store.create()
    items = []
    for img in body.reference_images:
        if img.url:
            data_b64, mime = await download_image_as_base64(img.url)
            items.append({"mime_type": mime, "data": data_b64})
        else:
            items.append({"mime_type": img.mime_type, "data": img.data})
    try:
        staged = await asyncio.to_thread(
            stage_images_to_gcs,
            job_id=job.id,
            items=items,
        )
    except OmniAPIError as exc:
        job.touch(JobStatus.failed, str(exc))
        job.error = str(exc)
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:
        job.touch(JobStatus.failed, str(exc))
        job.error = str(exc)
        raise HTTPException(502, f"stage failed: {exc}") from exc

    job.meta = {
        "image_delivery": "browser_local_gcs",
        "local_refs": [s["local_path"] for s in staged],
        "gcs_refs": [s["uri"] for s in staged],
        "client_images": len(items),
        "test_only": True,
    }
    job.touch(
        JobStatus.completed,
        f"Staged {len(staged)} image(s) to local disk and GCS (no Omni call)",
    )
    return job.to_dict()


generation_admission = asyncio.Lock()


@app.post("/api/generate")
async def generate(body: GenerateRequest) -> dict:
    async with generation_admission:
        return await _generate(body)


async def _generate(body: GenerateRequest) -> dict:
    request_hash = hashlib.sha256(body.model_dump_json(exclude={"request_id"}).encode()).hexdigest()
    job_id = hashlib.sha256((workspace_id.get() + ":" + body.request_id).encode()).hexdigest()[:32] if body.request_id else None
    if job_id:
        existing = await job_store.get(job_id)
        if existing:
            if existing.request_hash != request_hash:
                raise ConflictError("Request identifier already used with different inputs")
            return existing.to_dict()
    jobs = await job_store.list()
    if sum(j.status not in TERMINAL for j in job_store._jobs.values()) >= settings.max_active_jobs:
        raise HTTPException(429, "Generation capacity is busy. Wait for a running task to finish.")
    if len(jobs) >= settings.max_workspace_jobs:
        raise HTTPException(429, "Workspace record limit reached. Export your records and contact the deployment owner.")
    if body.resolution not in {"360p", "720p", "1080p", "4k"}:
        raise HTTPException(400, "resolution must be one of 360p, 720p, 1080p, 4k")
    if body.aspect_ratio not in {"16:9", "9:16"}:
        raise HTTPException(400, "aspect_ratio must be 16:9 or 9:16")

    mode = (body.mode or "generate").strip().lower()
    if mode not in {"generate", "continue", "edit", "extend", "upscale"}:
        raise HTTPException(400, "mode must be generate|continue|edit|extend|upscale")

    model_id, profile, assumed = resolve_model(body.model)
    if body.seed is not None and not profile.supports_seed:
        raise HTTPException(400, f"{model_id} does not accept generation_config.seed")
    try:
        labels = normalize_labels(body.labels)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if labels and not profile.supports_labels:
        raise HTTPException(400, f"{model_id} does not accept labels")
    if mode == "upscale" and profile.upscale_max is None:
        raise HTTPException(
            400,
            f"{model_id} has no standalone upscale. Use gemini-omni-1.2-flash.",
        )

    generate_task = (body.generate_task or "").strip().lower() or None
    if generate_task and generate_task not in {
        "text_to_video",
        "image_to_video",
        "frames_to_video",
        "reference_to_video",
    }:
        raise HTTPException(
            400,
            "generate_task must be text_to_video|image_to_video|"
            "frames_to_video|reference_to_video",
        )

    if mode not in {"continue", "edit", "upscale"}:
        low, high = duration_bounds(profile, mode=mode, generate_task=generate_task)
        if not low <= body.duration <= high:
            raise HTTPException(
                400,
                f"duration must be {low}–{high}s for {model_id}"
                + (" first+last frames" if generate_task == "frames_to_video" else ""),
            )

    urls = [str(u) for u in body.image_urls]
    if mode == "generate" and generate_task != "text_to_video" and not urls:
        _, urls = extract_reference_urls(body.prompt)

    client_images = []
    for img in body.reference_images:
        entry = {"mime_type": img.mime_type}
        if img.data:
            entry["data"] = img.data
        if img.url:
            entry["url"] = img.url
        if img.uri:
            entry["uri"] = img.uri
        client_images.append(entry)
    client_videos = [
        {
            "mime_type": item.mime_type,
            "data": item.data,
            "uri": (item.uri or "").strip() or None,
        }
        for item in body.reference_videos
        if item.data or (item.uri or "").strip()
    ]
    if len(client_videos) > profile.reference_videos_max:
        raise HTTPException(
            400, f"at most {profile.reference_videos_max} reference videos"
        )
    if mode in {"continue", "edit", "extend"} and len(client_images) > profile.edit_reference_images_max:
        raise HTTPException(
            400,
            f"{model_id} accepts at most {profile.edit_reference_images_max} "
            f"reference images on {mode}",
        )

    reuse_images: list[dict[str, str]] = []
    reuse_videos: list[dict[str, str]] = []
    prompt_text = body.prompt.strip()
    generate_source_job_id = body.source_job_id

    reuse_id = (body.reuse_job_id or "").strip() or None
    if mode == "generate" and reuse_id:
        src = await job_store.get(reuse_id)
        if not src:
            raise HTTPException(404, f"reuse_job_id not found: {reuse_id}")
        inherited_kind = src.meta.get("generate_task") or src.meta.get("task")
        if inherited_kind in {
            "text_to_video",
            "image_to_video",
            "frames_to_video",
            "reference_to_video",
        }:
            generate_task = generate_task or inherited_kind
        if generate_task == "text_to_video":
            reuse_images = []
            reuse_videos = []
        else:
            reuse_images = reuse_images_from_job(src)
            reuse_videos = reuse_videos_from_job(src)
            if not reuse_images and not reuse_videos and generate_task != "text_to_video":
                raise HTTPException(400, "that job has no GCS images or videos to reuse")
        if not prompt_text:
            prompt_text = (src.meta.get("shot_list") or "").strip()
        if not prompt_text:
            raise HTTPException(400, "reuse needs a prompt or a stored shot_list")
        client_images = []
        client_videos = []
        urls = []
        generate_source_job_id = reuse_id

    if mode == "generate" and not prompt_text:
        raise HTTPException(400, "prompt is required")
    if mode == "upscale":
        # The live API rejects any text part on task=upscale.
        prompt_text = ""
    if mode in {"continue", "edit", "extend"} and not prompt_text:
        raise HTTPException(400, "prompt is required")

    if mode == "generate" and generate_task == "text_to_video":
        client_images = []
        client_videos = []
        urls = []
    if mode == "generate" and generate_task != "reference_to_video":
        client_videos = []

    if (
        mode == "generate"
        and generate_task in {"image_to_video", "frames_to_video", "reference_to_video"}
        and not reuse_id
        and not client_images
        and not urls
        and not client_videos
    ):
        if generate_task == "frames_to_video":
            need = "exactly two images"
        elif generate_task == "reference_to_video":
            need = "at least one image or reference video"
        else:
            need = "at least one image"
        raise HTTPException(
            400,
            f"{generate_task} needs {need} (upload, paste a URL, or Load example)",
        )

    for uri in [body.source_video_uri] + [x.get("uri") for x in client_images + client_videos]:
        if uri and "/workspaces/" in uri and f"/workspaces/{workspace_id.get()}/" not in uri:
            raise HTTPException(403, "This uploaded media belongs to another workspace")
    requested_source = (body.source_video_uri or "").strip() or None
    source_video = requested_source
    previous_interaction_id = None
    source_modes = {"continue", "edit", "extend", "upscale"}

    if body.source_job_id and mode in source_modes:
        src = await job_store.get(body.source_job_id)
        if not src:
            raise HTTPException(404, f"source_job_id not found: {body.source_job_id}")
        if src.status != JobStatus.completed or not src.video_uri:
            raise HTTPException(400, "Choose a completed source with a playable video")
        if not source_video:
            source_video = src.video_uri
        previous_interaction_id = followup_chain_id(
            mode=mode,
            stateful=body.stateful,
            supports_multiturn=profile.supports_multiturn,
            source_interaction_id=src.interaction_id,
            source_meta=src.meta,
            source_model=src.meta.get("model"),
            requested_model=model_id,
            requested_video_uri=requested_source,
            source_video_uri=src.video_uri,
        )
        if previous_interaction_id:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(src.created_at)).total_seconds()
            if age >= 6.5 * 86400:
                previous_interaction_id = None  # Stored interactions expire; use the durable clip.
        same_source = not requested_source or requested_source == src.video_uri
        limit = profile.edit_max if mode in {"edit", "continue"} else profile.upscale_max if mode == "upscale" else profile.extend_input_max
        if same_source and limit is not None and src.duration_sec is not None and src.duration_sec > limit + 0.05:
            raise HTTPException(400, f"This source is {src.duration_sec:g}s; {mode} accepts at most {limit:g}s on this model.")
        if mode == "upscale" and same_source:
            source_res = src.meta.get("output_resolution")
            allowed = upscale_targets(source_res)
            if allowed is not None and body.resolution not in allowed:
                legal = ", ".join(allowed) if allowed else "none"
                raise HTTPException(
                    400,
                    f"Cannot upscale a {source_res} clip to {body.resolution}. "
                    f"Official targets from {source_res}: {legal}.",
                )

    if mode in source_modes and not previous_interaction_id and not (
        source_video and source_video.startswith("gs://")
    ):
        raise HTTPException(
            400,
            f"{mode} needs source_video_uri (gs://…) or a completed source_job_id",
        )

    edit_images = client_images if mode in {"continue", "edit", "extend"} else []
    if mode == "upscale":
        edit_images = []
        client_videos = []

    image_count = len(reuse_images) or len(client_images) or len(urls)
    if mode == "generate":
        if generate_task == "frames_to_video" and image_count != 2:
            raise HTTPException(400, "First and last frame requires exactly two images")
        if generate_task == "image_to_video" and image_count != 1:
            raise HTTPException(400, "First frame requires exactly one image")
        if image_count > profile.reference_images_max:
            raise HTTPException(400, f"At most {profile.reference_images_max} reference images")
        low, high = duration_bounds(profile, mode=mode, generate_task=generate_task)
        if not low <= body.duration <= high:
            raise HTTPException(400, f"Duration must be {low}–{high}s for this operation")
    snapshot = body.model_dump(exclude={"request_id", "reference_images", "reference_videos"})
    snapshot["reference_images"] = [{"mime_type": x.mime_type, "url": x.url, "uri": x.uri, "uploaded": bool(x.data)} for x in body.reference_images]
    snapshot["reference_videos"] = [{"mime_type": x.mime_type, "uri": x.uri, "uploaded": bool(x.data)} for x in body.reference_videos]
    job = await job_store.create(job_id=job_id, request_hash=request_hash, request=snapshot)
    if not getattr(job, "_created_here", False):
        return job.to_dict()
    # The first response already says what this task is and what it derives from.
    job.mode = mode
    job.source_job_id = generate_source_job_id if mode == "generate" else body.source_job_id
    job.source_video_uri = source_video
    job_store.track(job,
        run_generation_job(
            job,
            prompt=prompt_text,
            image_urls=urls if mode == "generate" else [],
            client_images=client_images if mode == "generate" else edit_images,
            client_videos=client_videos if mode == "generate" else None,
            duration=body.duration,
            resolution=body.resolution,
            aspect_ratio=body.aspect_ratio,
            generate_audio=body.generate_audio,
            no_subtitles=body.no_subtitles,
            no_bgm=body.no_bgm,
            audio_preferences=body.audio_preferences,
            mode=mode,
            source_video_uri=source_video,
            source_job_id=generate_source_job_id if mode == "generate" else body.source_job_id,
            enhance_prompt=body.enhance_prompt,
            reuse_images=reuse_images if mode == "generate" else None,
            reuse_videos=reuse_videos if mode == "generate" else None,
            generate_task=generate_task if mode == "generate" else None,
            model=model_id,
            seed=body.seed,
            labels=labels or None,
            stateful=body.stateful,
            previous_interaction_id=previous_interaction_id,
            profile_assumed=assumed,
        )
    )
    return job.to_dict()


@app.get("/api/submissions/{request_id}")
async def find_submission(request_id: str) -> dict:
    """Did this submission start a task? Lets a reloaded page settle without sending again."""
    job = await job_store.get(hashlib.sha256((workspace_id.get() + ":" + request_id).encode()).hexdigest()[:32])
    if not job:
        raise HTTPException(404, "No task was started for this submission")
    return job.to_dict()


@app.get("/api/jobs")
async def list_jobs() -> dict:
    jobs = await job_store.list()
    records = []
    for job in jobs:
        raw = job.to_dict()
        raw.pop("request", None)
        raw.pop("events", None)
        raw.pop("thoughts", None)
        raw["shot_list"] = (raw.get("shot_list") or job.request.get("prompt") or "")[:300]
        raw["meta"] = {key: job.meta.get(key) for key in ["model", "output_resolution", "generate_task", "error_kind"]}
        records.append(raw)
    return {"jobs": records, "storage_ok": not getattr(app.state, "storage_error", False)}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str) -> dict:
    job = await job_store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job_store.repository:
        library, _ = await asyncio.to_thread(job_store.repository.read, f"{job.owner}/library/{job.id}.json")
        job.library = library or {}
    return job.to_dict()


class LibraryUpdate(BaseModel):
    version: int = Field(ge=0)
    title: str | None = Field(default=None, max_length=120)
    collection: str | None = Field(default=None, max_length=80)
    notes: str | None = Field(default=None, max_length=2000)
    favorite: bool | None = None
    archived: bool | None = None
    trashed: bool | None = None


@app.patch("/api/jobs/{job_id}")
async def update_work(job_id: str, body: LibraryUpdate):
    job = await job_store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    changes = body.model_dump(exclude={"version"}, exclude_none=True)
    if changes.get("trashed") and job.status not in TERMINAL:
        raise HTTPException(409, "Running tasks cannot be moved to trash. Wait for completion.")
    await job_store.update_library(job, changes, body.version)
    return job.to_dict()


@app.post("/api/jobs/{job_id}/recover")
async def recover_status(job_id: str):
    job = await job_store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.interaction_id:
        raise HTTPException(400, "No interaction ID was recorded. Automatic retry could duplicate a paid request.")
    if job.id not in job_store.running and job.status != JobStatus.completed:
        job_store.track(job, resume_job(job))
    return job.to_dict()


@app.get("/api/jobs/{job_id}/export")
async def export_record(job_id: str):
    job = await job_store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return JSONResponse(job.to_dict(), headers={"Content-Disposition": f'attachment; filename="omni-{job.id}.json"'})


@app.get("/api/jobs/{job_id}/assets/{kind}/{index}")
async def reference_asset(job_id: str, kind: str, index: int):
    job = await job_store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    items = job.meta.get("gcs_ref_items" if kind == "images" else "gcs_video_items") or []
    if kind not in {"images", "videos"} or not 0 <= index < len(items):
        raise HTTPException(404, "Reference not available")
    uri = items[index]["uri"]
    try:
        signed = await asyncio.to_thread(sign_gcs_read_url, uri)
    except Exception:
        # No signing identity (a local run on user credentials): hand the bytes over directly.
        from app.gcs_util import download_gcs_bytes
        try:
            data = await asyncio.to_thread(download_gcs_bytes, uri)
        except Exception as exc:
            raise HTTPException(502, "This reference is temporarily unavailable. It is still saved; reload to retry.") from exc
        return Response(data, media_type=items[index].get("mime_type") or "application/octet-stream")
    return RedirectResponse(signed, status_code=302)


@app.post("/api/jobs/{job_id}/fetch-video")
async def fetch_job_video(job_id: str) -> dict:
    """Re-download video from job.video_uri (useful after IncompleteRead)."""
    from app.gcs_util import download_gcs_bytes

    job = await job_store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.video_uri:
        raise HTTPException(400, "Job has no video_uri to fetch")

    out_path = Path(job.video_path) if job.video_path else (OUTPUT_DIR / f"{job_id}.mp4")

    try:
        if job.video_uri.startswith("gs://"):
            await asyncio.to_thread(
                download_gcs_bytes, job.video_uri, dest=out_path
            )
        else:
            data = await omni_client.download_gcs_or_http(job.video_uri)
            out_path.write_bytes(data)
    except Exception as exc:
        raise HTTPException(502, "Playback download failed; the generated result is preserved. Try again.") from exc

    job.video_path = str(out_path)
    job.error = None
    job.touch(JobStatus.completed, "Done (re-fetched)")
    return job.to_dict()


def _allowed_gcs_buckets() -> set[str]:
    buckets = set()
    for raw in (settings.input_gcs_uri, settings.output_gcs_uri):
        value = (raw or "").strip()
        if value.startswith("gs://"):
            buckets.add(value[5:].split("/", 1)[0])
    return buckets


@app.get("/api/video", response_model=None)
async def get_video_by_uri(uri: str = Query(..., description="gs:// object to play")):
    """Signed playback for a clip that is not a job output (e.g. a pasted source)."""
    if not uri.startswith("gs://"):
        raise HTTPException(400, "uri must be a gs:// object")
    known = set()
    for job in await job_store.list():
        known.update(x for x in [job.video_uri, job.source_video_uri] if x)
        known.update(x["uri"] for x in (job.meta.get("gcs_ref_items") or []) + (job.meta.get("gcs_video_items") or []))
    if uri not in known:
        raise HTTPException(404, "Media is not in this workspace")
    bucket = uri[5:].split("/", 1)[0]
    # Signing is done with the app's own credentials, so restrict it to the
    # buckets this demo owns rather than anything the caller names.
    if bucket not in _allowed_gcs_buckets():
        raise HTTPException(403, f"bucket not allowed: {bucket}")
    try:
        signed = await asyncio.to_thread(sign_gcs_read_url, uri)
    except Exception as exc:
        raise HTTPException(502, "Media playback is temporarily unavailable. The saved video is preserved; retry playback.") from exc
    return RedirectResponse(url=signed, status_code=302)


@app.get("/api/jobs/{job_id}/lineage")
async def get_job_lineage(job_id: str) -> dict:
    """Every clip derived from the same original generate, oldest first."""
    job = await job_store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")

    jobs = await job_store.list(limit=200)
    by_id = {j.id: j for j in jobs}
    by_uri = {j.video_uri: j for j in jobs if j.video_uri}

    def parent_of(j):
        if j.source_job_id and j.source_job_id in by_id:
            return by_id[j.source_job_id]
        if j.source_video_uri:
            return by_uri.get(j.source_video_uri)
        return None

    def root_of(j):
        seen = {j.id}
        while True:
            p = parent_of(j)
            if p is None or p.id in seen:
                return j
            seen.add(p.id)
            j = p

    root = root_of(job)
    family = [j for j in jobs if j.video_uri and root_of(j).id == root.id]
    family.sort(key=lambda j: j.created_at)

    clips = []
    for j in family:
        p = parent_of(j)
        clips.append(
            {
                "job_id": j.id,
                "mode": j.mode,
                "task": j.meta.get("api_task") or j.meta.get("task"),
                "generate_task": j.meta.get("generate_task"),
                "duration_sec": j.duration_sec,
                "video_url": f"/api/jobs/{j.id}/video",
                "video_uri": j.video_uri,
                "prompt": j.meta.get("final_prompt_preview"),
                "created_at": j.created_at,
                "parent_job_id": p.id if p else None,
                "is_current": j.id == job.id,
            }
        )

    # The original may predate this process (pasted gs:// URI with no job).
    orphan_source = None
    if not clips or (clips[0]["parent_job_id"] is None and root.source_video_uri):
        orphan_source = root.source_video_uri

    return {"root_job_id": root.id, "clips": clips, "external_source": orphan_source}


@app.get("/api/jobs/{job_id}/suggestions")
async def get_job_suggestions(job_id: str) -> dict:
    """Follow-up instructions grounded in the shot list that made this clip."""
    job = await job_store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job.status != JobStatus.completed or not job.video_uri:
        return {"suggestions": [], "reason": "job has no clip yet"}

    cached = job.meta.get("suggestions")
    if cached is not None:
        return {"suggestions": cached, "cached": True}

    # An edit instruction like "remove the cup" carries no scene description, so
    # walk back to the generate job whose prompt actually describes the footage.
    jobs = await job_store.list(limit=200)
    by_id = {j.id: j for j in jobs}
    scene_job, seen = job, {job.id}
    while scene_job.mode != "generate":
        parent = by_id.get(scene_job.source_job_id or "")
        if parent is None or parent.id in seen:
            break
        seen.add(parent.id)
        scene_job = parent

    scene_prompt = (
        scene_job.meta.get("prompt_original")
        or scene_job.meta.get("final_prompt_preview")
        or ""
    )
    if not scene_prompt:
        return {"suggestions": [], "reason": "no prompt to work from"}

    edit_limit = profile_for(job.meta.get("model")).edit_max
    allow_edit = job.duration_sec is None or job.duration_sec <= edit_limit + 0.05
    suggestions = await prompt_enhancer.suggest_followups(
        scene_prompt, allow_edit=allow_edit
    )
    job.meta["suggestions"] = suggestions
    return {"suggestions": suggestions, "cached": False, "allow_edit": allow_edit}


@app.get("/api/jobs/{job_id}/playback")
async def playback_info(job_id: str):
    job = await job_store.get(job_id)
    if not job or job.status != JobStatus.completed:
        raise HTTPException(404, "Video not ready")
    await asyncio.to_thread(playback_assets.existing, job)
    state = playback_assets.status(job)
    if state.get("ready") and not job.meta.get("playback_ready"):
        job.meta["playback_ready"] = True
        await job_store.save(job)
    key = playback_assets.key(job)
    scope = workspace_id.get()[:12]
    base = f"/api/jobs/{job.id}"
    return {"state": state.get("state", "queued"), "ready": bool(state.get("ready")),
            "preview_bytes": state.get("bytes"), "key": key,
            "smooth_url": f"{base}/video?quality=smooth&w={scope}&v={key}",
            "original_url": f"{base}/video?quality=original&w={scope}&v={key}",
            "direct_url": f"{base}/video",
            "poster_url": f"{base}/poster?w={scope}&v={key}" if state.get("ready") else None}


@app.get("/api/jobs/{job_id}/stream", response_model=None)
async def stream_job_video(job_id: str, request: Request, quality: str = Query("original", pattern="^(original|smooth)$")):
    job = await job_store.get(job_id)
    if not job or job.status != JobStatus.completed:
        raise HTTPException(404, "Video not ready")
    headers = {"Cache-Control": MEDIA_CACHE, "Vary": "Cookie"}
    if quality == "smooth" and (playback_assets.ready(job) or job.meta.get("playback_ready")):
        path, uri = playback_assets.artifact(job, "preview.mp4")
        if path:
            return FileResponse(path, media_type="video/mp4", headers=headers)
        if uri:
            return await asyncio.to_thread(stream_object, uri, request.headers.get("range"))
    if job.video_path and Path(job.video_path).is_file():
        return FileResponse(job.video_path, media_type="video/mp4", headers=headers)
    if job.video_uri and job.video_uri.startswith("gs://"):
        return await asyncio.to_thread(stream_object, job.video_uri, request.headers.get("range"))
    return await get_job_video(job_id)


@app.get("/api/jobs/{job_id}/poster", response_model=None)
async def job_poster(job_id: str):
    job = await job_store.get(job_id)
    if not job or job.status != JobStatus.completed:
        raise HTTPException(404, "Video not ready")
    path, uri = playback_assets.artifact(job, "poster.jpg")
    headers = {"Cache-Control": MEDIA_CACHE, "Vary": "Cookie"}
    if path:
        return FileResponse(path, media_type="image/jpeg", headers=headers)
    if uri and job.meta.get("playback_ready"):
        return await asyncio.to_thread(stream_object, uri, mime="image/jpeg")
    raise HTTPException(404, "Poster is not prepared yet")


@app.get("/api/jobs/{job_id}/video", response_model=None)
async def get_job_video(job_id: str, quality: str = Query("original", pattern="^(original|smooth)$")):
    """Serve local file, or 302 redirect to a short-lived GCS signed URL."""
    job = await job_store.get(job_id)
    if not job or job.status != JobStatus.completed:
        raise HTTPException(404, "Video not ready")

    if quality == "smooth" and (playback_assets.ready(job) or job.meta.get("playback_ready")):
        path, uri = playback_assets.artifact(job, "preview.mp4")
        if path:
            return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": MEDIA_CACHE, "Vary": "Cookie"})
        if uri:
            try:
                signed = await asyncio.to_thread(sign_gcs_read_url, uri)
                return RedirectResponse(signed, status_code=302)
            except Exception as exc:
                raise HTTPException(502, "Preview connection is temporarily unavailable; try original quality") from exc

    if job.video_path:
        path = Path(job.video_path)
        if path.exists():
            return FileResponse(
                path,
                media_type="video/mp4",
                filename=f"{job_id}.mp4",
            )

    if job.video_uri and job.video_uri.startswith("gs://"):
        try:
            signed = await asyncio.to_thread(sign_gcs_read_url, job.video_uri)
        except Exception as exc:
            raise HTTPException(502, "Media playback is temporarily unavailable. The saved video is preserved; retry playback.") from exc
        return RedirectResponse(url=signed, status_code=302)

    if job.video_uri and job.video_uri.startswith(("http://", "https://")):
        return RedirectResponse(url=job.video_uri, status_code=302)

    raise HTTPException(404, "Video file missing")


@app.get("/api/jobs/{job_id}/download", response_model=None)
async def download_job_video(job_id: str):
    job = await job_store.get(job_id)
    if not job or job.status != JobStatus.completed:
        raise HTTPException(404, "Video not ready")
    if job.video_path and Path(job.video_path).exists():
        return FileResponse(job.video_path, media_type="video/mp4", filename=f"omni-{job.id}.mp4")
    if job.video_uri and job.video_uri.startswith("gs://"):
        try:
            signed = await asyncio.to_thread(sign_gcs_read_url, job.video_uri, download=f"omni-{job.id}.mp4")
        except Exception as exc:
            raise HTTPException(502, "The download is temporarily unavailable. The saved video is preserved; try again.") from exc
        return RedirectResponse(signed, status_code=302)
    return await get_job_video(job_id)

