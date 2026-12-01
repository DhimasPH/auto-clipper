import functools
import threading
import re
import uuid
import traceback
import os
from backend.video_utils import download_youtube_video
from backend.ai_utils import process_with_openai, process_with_gemini, process_with_openai_compatible, OPENAI_COMPAT_PROVIDERS
from backend.crop_utils import crop_to_vertical
from backend import workspace
from backend.db import save_history, get_app_data_dir
from backend.errors import AppError, to_app_error
from backend.job_queue import JobQueue
from backend.logger import log_app, log_error
from backend.stage_timer import DEVICE_FIELDS, collect_timings, current_stage, report, set_context, stage

active_jobs = {}

# One heavy job at a time (AUTO_CLIPPER_MAX_HEAVY_JOBS). Every job thread is
# started through _start_job, never with threading.Thread directly.
job_queue = JobQueue()
_FINISHED = ("DONE", "ERROR", "CANCELLED", "AWAITING_MANUAL")
_create_lock = threading.RLock()


class ProjectNotFound(Exception):
    """The project to start from is not in history (the endpoint answers 404)."""


def _serialized(create_fn):
    """Make the "is anything running?" check and the job insert one atomic step."""
    @functools.wraps(create_fn)
    def wrapper(*args, **kwargs):
        with _create_lock:
            return create_fn(*args, **kwargs)
    return wrapper


def _start_job(job_id: str, run_fn, *args) -> None:
    """Queue a job run. It waits here while another job holds the heavy slot."""
    def on_wait(position):
        job = active_jobs.get(job_id)
        if job is not None and not job.get("cancelled"):
            job["progress"] = "Menunggu giliran. Proses lain masih berjalan."

    job_queue.submit(job_id, _run_queued, (job_id, run_fn, args), on_wait=on_wait)


def _run_queued(job_id: str, run_fn, args: tuple) -> None:
    """Runs on the job's thread once it holds the heavy slot."""
    job = active_jobs.get(job_id)
    if job is None or job.get("cancelled"):
        return  # cancelled while waiting: no work, and no preflight error on top
    from backend.preflight import blocking_error
    blocker = blocking_error()
    if blocker is None:
        run_fn(job_id, *args)
        return

    # Missing FFmpeg or a full disk: stop before any work starts.
    log_error(f"JOB {job_id} preflight", blocker, exc_info=False)
    _record_error(job, blocker)
    if job.get("type") == "rerender_clip":
        job["status"] = "ERROR"  # clip re-renders have no history row of their own
    else:
        _finalize_job(job_id, "ERROR", job.get("metadata") or dict(job.get("metadata_ref") or {}))


def _reject_if_still_processing(history_id: str) -> None:
    """Refuse a second Resume for a project that is already queued or running."""
    job = active_jobs.get(history_id)
    running_itself = job is not None and job.get("status") not in _FINISHED
    being_resumed = any(
        j.get("resumed_from") == history_id and j.get("status") not in _FINISHED
        for j in active_jobs.values()
    )
    if running_itself or being_resumed or job_queue.position(history_id) is not None:
        raise ValueError("Proyek ini masih diproses. Tunggu sampai selesai, tidak perlu menekan Lanjutkan lagi.")

# Fields that say which device really did the work; copied from the stage
# timings to the top of the job metadata so the UI can show them.
_DEVICE_FIELDS = DEVICE_FIELDS
_TRACKING_META_FIELDS = (
    "tracking_engine_requested",
    "tracking_engine_used",
    "tracking_fallback_reason",
)


def _sync_stage_metadata(job: dict, metadata: dict) -> None:
    """Copy active devices and face-tracking status from timings into metadata, clearing stale tracking keys."""
    if not isinstance(metadata, dict):
        return
    timings = job.get("timings")
    if not isinstance(timings, list):
        return
    for field in _TRACKING_META_FIELDS:
        metadata.pop(field, None)
    for entry in timings:
        if not isinstance(entry, dict):
            continue
        for field in _DEVICE_FIELDS:
            if entry.get(field):
                metadata[field] = entry[field]
        has_tracking = entry.get("stage") == "tracking" or any(entry.get(f) for f in _TRACKING_META_FIELDS)
        if has_tracking:
            for field in _TRACKING_META_FIELDS:
                if entry.get(field):
                    metadata[field] = entry[field]
                else:
                    metadata.pop(field, None)


def _with_timings(run_fn):
    """Collect the stage timings of one job run into job["timings"].

    The list is shared with job["metadata"] when the job has one, so timings
    reach history.db with every status save, not only at the end.
    """
    @functools.wraps(run_fn)
    def wrapper(job_id, *args, **kwargs):
        job = active_jobs[job_id]
        timings = job.setdefault("timings", [])
        if isinstance(job.get("metadata"), dict):
            job["metadata"]["timings"] = timings
        # The stages running now, for GET /jobs/{id} (spec 4.4). Never saved.
        live = job["_live"] = {}
        with collect_timings(timings, live):
            return run_fn(job_id, *args, **kwargs)
    return wrapper


def live_stage(job_id: str):
    """The stage an active job is running now (the ``current`` of its status), or None."""
    job = active_jobs.get(job_id)
    if not job or job.get("status") in _FINISHED:
        return None
    return current_stage(job.get("_live"))

def _get_clip_limit(max_clips: int, duration_seconds: float) -> int:
    if max_clips > 0:
        return max_clips
    minutes = duration_seconds / 60.0
    if minutes < 5:
        return 3
    elif minutes < 15:
        return 5
    elif minutes < 30:
        return 10
    else:
        return 15


def _record_error(job: dict, exc: Exception) -> None:
    """Keep the raw text in job["error"] (old UI) and add the structured form."""
    job["error"] = str(exc)
    job["error_info"] = to_app_error(exc).to_dict()


def get_temp_dir():
    return os.path.join(get_app_data_dir(), "temp_downloads")


def sanitize_title(title: str) -> str:
    if not title:
        return ""
    # Remove illegal filesystem characters and emojis (keep only word chars, spaces, and basic punctuation)
    sanitized = re.sub(r'[^\w\s\-\.,()[\]]', '', title).strip()
    # "." or ".." as a folder name is the output folder itself or its parent (T1.y), and Windows
    # drops trailing dots and spaces, so "..." and ". ." are the same folder too.
    if not sanitized.strip(". "):
        return "AutoClipper_Project"
    # "Wow..." would be a folder Windows cannot open by that name; the same name on every platform.
    return sanitized.rstrip(". ")

def check_title_uniqueness(title: str):
    safe_title = sanitize_title(title).lower()
    if not safe_title:
        return
        
    for job in active_jobs.values():
        if sanitize_title(job.get("title", "")).lower() == safe_title:
            from fastapi import HTTPException
            raise HTTPException(status_code=400, detail=f"Judul Proyek '{title}' sudah digunakan oleh proses yang sedang berjalan. Silakan gunakan judul yang berbeda.")
            
    from backend.db import get_all_history
    for row in get_all_history():
        meta = row.get("metadata", {})
        if meta and sanitize_title(meta.get("title", "")).lower() == safe_title:
            from fastapi import HTTPException
            raise HTTPException(status_code=400, detail=f"Judul Proyek '{title}' sudah digunakan di Riwayat. Silakan gunakan judul berbeda untuk mencegah konflik folder.")


REPICK_SUFFIX = "pilihan ulang"
_REPICK_SUFFIX_RE = re.compile(rf"\s*\({REPICK_SUFFIX}(?: \d+)?\)$")


def _title_in_use(title: str) -> bool:
    """Whether a running job or a history row already uses this project name (same rule as check_title_uniqueness)."""
    safe = sanitize_title(title).lower()
    if not safe:
        return False
    if any(sanitize_title(job.get("title", "")).lower() == safe for job in active_jobs.values()):
        return True
    try:
        from backend.db import get_all_history
        return any(sanitize_title((row.get("metadata") or {}).get("title", "")).lower() == safe for row in get_all_history())
    except Exception:
        return False


def repick_title(old_title: str) -> str:
    """A free name for moments picked again: its own project folder, so the old clips stay (SP4 spec 3).

    "Talk" -> "Talk (pilihan ulang)", then "Talk (pilihan ulang 2)", ... A re-pick of a re-pick
    does not stack the suffix.
    """
    base = _REPICK_SUFFIX_RE.sub("", (old_title or "").strip()) or "Proyek"
    title = f"{base} ({REPICK_SUFFIX})"
    n = 2
    while _title_in_use(title):
        title = f"{base} ({REPICK_SUFFIX} {n})"
        n += 1
    return title


def _project_folder_name(title: str, job_id: str = "") -> str:
    safe_title = sanitize_title(title)
    if not safe_title:
        safe_title = f"Project_{job_id}" if job_id else "Project_Untitled"
    return safe_title


def _usable_output_dir(output_dir: str) -> str:
    """The chosen output folder, or "" on Cloud: no request there may choose one, so one in history is old and untrusted."""
    if os.environ.get("AUTO_CLIPPER_CLOUD_MODE") or not isinstance(output_dir, str):
        return ""
    return output_dir.strip()


def project_library_dir(title: str, output_dir: str = "", job_id: str = "") -> str:
    """Where a project's finished files are kept: ``<output folder or app data/projects>/<title>``.

    Pure path arithmetic, nothing is created.
    """
    base_dir = _usable_output_dir(output_dir) or os.path.join(get_app_data_dir(), "projects")
    return os.path.join(base_dir, _project_folder_name(title, job_id))


# The app's own working folders in app data. A project folder that is, or holds, one of them would
# mix with them, and deleting the project from history would remove them.
_APP_WORK_FOLDERS = ("projects", "addons", "temp_downloads")
# Nor may a project sit inside these: removing or updating an add-on and clearing the downloads
# would take its clips with them. (Inside "projects" is where every project lives.)
_NO_PROJECTS_INSIDE = ("addons", "temp_downloads")


def refuse_protected_project_dir(output_dir: str, library_dir: str) -> None:
    """T1.y: a project never writes into a private app file or folder (``path_guard``), nor into one of the app's own folders."""
    from backend.path_guard import is_protected, is_within, private_folders
    for path in (_usable_output_dir(output_dir), library_dir):
        if path and is_protected(path):
            raise AppError("OUTPUT_DIR_REFUSED", technical=f"Refused a protected project folder: {path!r}")
    app_data = get_app_data_dir()
    uploads = workspace.uploads_dir()
    work_dir = workspace.get_work_dir()
    app_folders = [os.path.join(app_data, name) for name in _APP_WORK_FOLDERS] + [uploads] + private_folders()
    if work_dir:
        app_folders.extend(os.path.join(work_dir, name) for name in _APP_WORK_FOLDERS)
    for folder in app_folders:
        if is_within(folder, library_dir):
            raise AppError("OUTPUT_DIR_REFUSED", technical=f"Refused a project folder holding an app folder: {library_dir!r}")
    no_projects_inside = [os.path.join(app_data, name) for name in _NO_PROJECTS_INSIDE] + [uploads]
    if work_dir:
        no_projects_inside.extend(os.path.join(work_dir, name) for name in _NO_PROJECTS_INSIDE)
    for folder in no_projects_inside:
        if is_within(library_dir, folder):
            raise AppError("OUTPUT_DIR_REFUSED", technical=f"Refused a project folder inside an app folder: {library_dir!r}")


def get_project_workspace(title: str, output_dir: str = "", job_id: str = "") -> dict:
    safe_title = _project_folder_name(title, job_id)

    # library_dir is where the finished project is kept. With AUTO_CLIPPER_WORK_DIR
    # the job works on that faster disk instead and publishes its results.
    library_dir = project_library_dir(title, output_dir, job_id)
    refuse_protected_project_dir(output_dir, library_dir)
    project_dir = workspace.work_project_dir(safe_title) or library_dir
    source_dir = os.path.join(project_dir, "source")
    subtitles_dir = os.path.join(project_dir, "subtitles")
    clips_dir = os.path.join(project_dir, "clips")
    broll_dir = os.path.join(project_dir, "broll")

    os.makedirs(source_dir, exist_ok=True)
    os.makedirs(subtitles_dir, exist_ok=True)
    os.makedirs(clips_dir, exist_ok=True)
    os.makedirs(broll_dir, exist_ok=True)

    return {
        "project_dir": project_dir,
        "source_dir": source_dir,
        "subtitles_dir": subtitles_dir,
        "clips_dir": clips_dir,
        "broll_dir": broll_dir,
        "safe_title": safe_title,
        "library_dir": library_dir,
    }


def _publish(job: dict, metadata: dict, final: bool = False) -> list:
    """Copy finished clips and subtitles from the work dir to the library.

    Called after every clip, not only at the end, so history never points at a
    clip that disappears with the work disk and a resumed job finds its
    transcript and rendered clips in the library. Without AUTO_CLIPPER_WORK_DIR
    the files are already there and this does nothing. Never raises; returns
    the errors.
    """
    if not workspace.get_work_dir():
        return []
    try:
        ws = get_project_workspace(
            job.get("title") or metadata.get("title", ""),
            job.get("output_dir") or metadata.get("output_dir", ""),
            job.get("id", ""),
        )
        failures = workspace.publish(ws, job.get("clips", []), metadata, final=final,
                                     job_id=job.get("id", ""), url=job.get("url", ""))
        if final:
            warnings = workspace.library_warnings()
            if warnings:
                job["warnings"] = metadata["warnings"] = warnings
            else:
                job.pop("warnings", None)
                metadata.pop("warnings", None)
        return failures
    except Exception as e:
        log_error("jobs.publish", e)
        return [e]


def _publish_error(exc: Exception) -> AppError:
    """A full disk keeps its own message; anything else is 'copy to the library failed'."""
    err = to_app_error(exc)
    return err if err.code != "UNKNOWN" else AppError("PUBLISH_FAILED", technical=str(exc) or type(exc).__name__)


def _restore_source_video(job: dict, metadata: dict, url: str = "", project_id: str = "") -> str:
    """The source video path, bringing the file back when the work dir was wiped.

    Clips are published to the library but the source video is not, so in a new
    Colab session history still points at a source that is gone. A URL job
    downloads it again, an upload is copied again from the uploaded file, and
    when that file is gone too the user is asked to upload it again. A source
    that is still there is returned untouched, never fetched twice.

    Without AUTO_CLIPPER_WORK_DIR this only returns metadata["source_video"];
    each caller keeps its own "source not found" handling.
    """
    source = metadata.get("source_video")
    if (source and os.path.exists(source)) or not workspace.get_work_dir():
        return source

    url = url or job.get("url") or ""
    ws = get_project_workspace(
        job.get("title") or metadata.get("title", ""),
        job.get("output_dir") or metadata.get("output_dir", ""),
        project_id or job.get("id", ""),
    )
    target = os.path.join(ws["source_dir"], "source_video.mp4")
    if not os.path.exists(target):
        if url.startswith("local:"):
            upload = url[len("local:"):]
            if not upload or not os.path.exists(upload):
                raise AppError("UPLOAD_MISSING", technical=f"source video {source} and uploaded file {upload or '(none)'} no longer exist")
            import shutil
            job["progress"] = "Menyiapkan ulang video sumber..."
            log_app(f"[{job.get('id', '')}] Menyalin ulang video unggahan ke folder kerja...")
            with stage("download", source="local"):
                shutil.copy2(upload, target)
        elif url:
            previous_status = job.get("status")
            job["status"] = "DOWNLOADING"
            job["progress"] = "Mengunduh ulang video sumber..."
            log_app(f"[{job.get('id', '')}] Mengunduh ulang video sumber...")
            download_youtube_video(url, target, metadata.get("quality") or job.get("quality") or "best",
                                   is_cancelled=lambda: job.get("cancelled", False))
            if job.get("status") == "DOWNLOADING":
                job["status"] = previous_status
        else:
            return source

    metadata["source_video"] = metadata["source_path"] = target
    return target


@_serialized
def create_job(url: str, provider: str, api_key: str, aspect_ratio: str = "9:16", caption_style: str = "standard", burn_subs: bool = True, output_dir: str = "", quality: str = "best", title: str = "", enable_broll: bool = False, pexels_api_key: str = "", max_clips: int = 0, custom_base_url: str = "", custom_model_name: str = "", is_gaming_video: bool = False, whisper_model: str = "small", model: str = "", canvas_config: dict = None, subtitle_config: dict = None, tracking_mode: str = "auto", face_tracking_engine: str = "haar", enable_hook: bool = False) -> str:
    if not title or not title.strip():
        raise ValueError("Judul Proyek wajib diisi.")
    check_title_uniqueness(title)
    job_id = str(uuid.uuid4())
    # No API keys here: metadata goes to history.db (T0.18). The job keeps them below.
    metadata = {
        "provider": provider,
        "custom_base_url": custom_base_url,
        "custom_model_name": custom_model_name,
        "whisper_model": whisper_model or "small",
        "model": model,
        "mode": "ai",
        "aspect_ratio": aspect_ratio,
        "canvas_config": canvas_config,
        "subtitle_config": subtitle_config,
        "tracking_mode": tracking_mode,
        "face_tracking_engine": face_tracking_engine,
        "caption_style": caption_style,
        "burn_subs": burn_subs,
        "output_dir": output_dir,
        "quality": quality,
        "title": title,
        "enable_broll": enable_broll,
        "enable_hook": enable_hook,
        "max_clips": max_clips,
        "is_gaming_video": is_gaming_video,
        "raw_video": None,
        "source_video": None,
        "subtitle_path": None,
        "words_path": None,
        "highlights": []
    }
    active_jobs[job_id] = {
        "id": job_id,
        "url": url,
        "provider": provider,
        "api_key": api_key,
        "custom_base_url": custom_base_url,
        "custom_model_name": custom_model_name,
        "whisper_model": whisper_model or "small",
        "model": model,
        "mode": "ai",
        "aspect_ratio": aspect_ratio,
        "canvas_config": canvas_config,
        "subtitle_config": subtitle_config,
        "tracking_mode": tracking_mode,
        "face_tracking_engine": face_tracking_engine,
        "caption_style": caption_style,
        "burn_subs": burn_subs,
        "output_dir": output_dir,
        "quality": quality,
        "title": title,
        "enable_broll": enable_broll,
        "enable_hook": enable_hook,
        "pexels_api_key": pexels_api_key,
        "max_clips": max_clips,
        "is_gaming_video": is_gaming_video,
        "status": "PENDING",
        "progress": "",
        "cancelled": False,
        "clips": [],
        "failed": 0,
        "error": None,
        "metadata": metadata
    }
    try:
        save_history(job_id, url, "PENDING", [], metadata)
    except Exception as db_e:
        log_error("jobs.create_job_save_history", db_e)
    _start_job(job_id, _run_job)
    return job_id


@_serialized
def create_manual_job(url: str, clips: list, aspect_ratio: str = "9:16", caption_style: str = "standard",
                      burn_subs: bool = True, output_dir: str = "", quality: str = "best", title: str = "", is_gaming_video: bool = False, whisper_model: str = "small", canvas_config: dict = None, subtitle_config: dict = None, tracking_mode: str = "auto", face_tracking_engine: str = "haar", enable_hook: bool = False) -> str:
    """Manual clipper job: cut user-chosen ranges, no AI highlight selection.

    Reuses the existing crop + faster-whisper caption pipeline but bypasses any
    LLM provider entirely (see the Smart Manual Clipper design spec).
    """
    if not title or not title.strip():
        raise ValueError("Judul Proyek wajib diisi.")
    check_title_uniqueness(title)
    job_id = str(uuid.uuid4())
    metadata = {
        "provider": "manual",
        "whisper_model": whisper_model or "small",
        "mode": "manual",
        "manual_clips": clips or [],
        "aspect_ratio": aspect_ratio,
        "canvas_config": canvas_config,
        "subtitle_config": subtitle_config,
        "tracking_mode": tracking_mode,
        "face_tracking_engine": face_tracking_engine,
        "caption_style": caption_style,
        "burn_subs": burn_subs,
        "output_dir": output_dir,
        "quality": quality,
        "title": title,
        "enable_broll": False,
        "enable_hook": enable_hook,
        "max_clips": 0,
        "is_gaming_video": is_gaming_video,
        "raw_video": None,
        "source_video": None,
        "subtitle_path": None,
        "words_path": None,
        "highlights": []
    }
    active_jobs[job_id] = {
        "id": job_id,
        "url": url,
        "provider": "manual",
        "api_key": "",
        "whisper_model": whisper_model or "small",
        "mode": "manual",
        "manual_clips": clips or [],
        "aspect_ratio": aspect_ratio,
        "canvas_config": canvas_config,
        "subtitle_config": subtitle_config,
        "tracking_mode": tracking_mode,
        "face_tracking_engine": face_tracking_engine,
        "caption_style": caption_style,
        "burn_subs": burn_subs,
        "output_dir": output_dir,
        "quality": quality,
        "title": title,
        "enable_broll": False,
        "pexels_api_key": "",
        "max_clips": 0,
        "is_gaming_video": is_gaming_video,
        "status": "PENDING",
        "progress": "",
        "cancelled": False,
        "clips": [],
        "failed": 0,
        "error": None,
        "metadata": metadata
    }
    try:
        save_history(job_id, url, "PENDING", [], metadata)
    except Exception as db_e:
        log_error("jobs.create_manual_job_save_history", db_e)
    _start_job(job_id, _run_manual_job)
    return job_id


@_serialized
def create_rerender_job(history_id: str, aspect_ratio: str, burn_subs: bool, output_dir: str, max_clips: int = 0, canvas_config: dict = None, subtitle_config: dict = None, tracking_mode: str = "auto", face_tracking_engine: str = None, enable_hook: bool = False) -> str:
    from backend.db import get_history
    hist = get_history(history_id)
    if not hist or not hist.get("metadata") or not hist["metadata"].get("source_video"):
        raise ValueError("History tidak valid atau metadata tidak lengkap.")
        
    hist_meta = hist.get("metadata", {})
    run_meta = {k: v for k, v in hist_meta.items() if k not in _TRACKING_META_FIELDS}
    run_meta["timings"] = []
    job_id = str(uuid.uuid4())
    active_jobs[job_id] = {
        "id": job_id,
        "url": hist["url"],
        "mode": "rerender",
        "aspect_ratio": aspect_ratio,
        "canvas_config": canvas_config if canvas_config is not None else hist_meta.get("canvas_config"),
        "subtitle_config": subtitle_config if subtitle_config is not None else hist_meta.get("subtitle_config"),
        "tracking_mode": tracking_mode if tracking_mode else hist_meta.get("tracking_mode", "auto"),
        # None means the app did not choose: keep the engine the project was made with.
        "face_tracking_engine": face_tracking_engine or hist_meta.get("face_tracking_engine") or "haar",
        "burn_subs": burn_subs,
        "output_dir": output_dir or hist_meta.get("output_dir", ""),
        "title": hist_meta.get("title", ""),
        "max_clips": max_clips,
        "enable_hook": enable_hook,
        "is_gaming_video": hist_meta.get("is_gaming_video", False),
        "status": "PENDING",
        "progress": "",
        "cancelled": False,
        "clips": [],
        "failed": 0,
        "error": None,
        "metadata": run_meta,
        "original_clips": hist.get("result_clips", [])
    }
    try:
        save_history(job_id, hist["url"], "PENDING", [], run_meta)
    except Exception as db_e:
        log_error("jobs.create_rerender_job_save_history", db_e)
    _start_job(job_id, _run_rerender_job)
    return job_id

def get_job(job_id: str) -> dict:
    job = active_jobs.get(job_id)
    if not job:
        from backend.db import get_history
        hist = get_history(job_id)
        if hist:
            meta = hist.get("metadata", {}) or {}
            status = hist.get("status", "DONE")
            err_msg = meta.get("error") if isinstance(meta, dict) else None
            if status == "ERROR" and not err_msg:
                err_msg = "Proses terhenti karena backend Google Colab ter-restart (misal: OOM / restart session). Anda dapat melanjutkan (resume) proses ini."
            job = {
                "id": job_id,
                "url": hist.get("url", ""),
                "status": status,
                "progress": "Dimuat dari histori" if status != "ERROR" else (err_msg or "Terjadi kesalahan"),
                "clips": hist.get("result_clips", []),
                "metadata": meta,
                "error": err_msg,
                "error_info": meta.get("error_info") if isinstance(meta, dict) and status == "ERROR" else None,
                "failed": 0
            }
    return job

def is_any_job_running() -> bool:
    """Returns True if there is any job currently processing."""
    for job in active_jobs.values():
        if job.get("status") not in ["DONE", "ERROR", "CANCELLED", "AWAITING_MANUAL"]:
            return True
    return False

def _register_proc(job: dict, proc):
    """Stash the currently-running ffmpeg process so cancel can kill it."""
    job["_proc"] = proc

def cancel_job(job_id: str):
    if job_id in active_jobs:
        job = active_jobs[job_id]
        job["cancelled"] = True
        job["status"] = "CANCELLED"
        job["progress"] = "Proses dibatalkan oleh pengguna."
        job_queue.cancel(job_id)
        # Actually terminate the ffmpeg render in progress, otherwise the
        # current clip keeps rendering to completion before the flag is seen.
        proc = job.get("_proc")
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception as e:
                log_error("jobs.cancel_job", e)
        # Immediately record CANCELLED in DB (single-clip rerenders belong to parent_job_id, not their own history row)
        if job.get("type") != "rerender_clip":
            try:
                from backend.db import save_history
                save_history(job_id, job.get("url", ""), "CANCELLED", job.get("clips", []), job.get("metadata"))
            except Exception as e:
                log_error("jobs.cancel_job_db", e)

@_with_timings
def _run_job(job_id: str):
    import time
    job = active_jobs[job_id]
    job["start_time"] = time.time()
    
    try:
        if job["cancelled"]:
            _finalize_job(job_id, "CANCELLED")
            return
            
        metadata = job.get("metadata", {})
        job["metadata"] = metadata
        ws = get_project_workspace(job.get("title", ""), job.get("output_dir", ""), job_id)
        # 1. DOWNLOAD OR LOCAL FILE
        job["status"] = "DOWNLOADING"
        log_app(f"[{job_id}] " + str("DOWNLOADING"))
        try:
            from backend.db import save_history
            save_history(job_id, job["url"], "DOWNLOADING", job["clips"], metadata)
        except Exception as db_e:
            log_error("jobs.downloading_save_history", db_e)
        
        def is_cancelled():
            return job.get("cancelled", False)
            
        if job["url"].startswith("local:"):
            job["progress"] = "Mempersiapkan video lokal..."
            log_app(f"[{job_id}] " + str("Mempersiapkan video lokal..."))
            # output_path is copied into project workspace source folder
            local_src = job["url"].split("local:")[1]
            output_path = os.path.join(ws["source_dir"], "source_video.mp4")
            if os.path.abspath(local_src) != os.path.abspath(output_path):
                import shutil
                with stage("download", source="local"):
                    shutil.copy2(local_src, output_path)
        else:
            job["progress"] = "Mengunduh video..."
            log_app(f"[{job_id}] " + str("Mengunduh video..."))
            output_path = os.path.join(ws["source_dir"], "source_video.mp4")
            
            try:
                download_youtube_video(job["url"], output_path, job.get("quality", "best"), is_cancelled=is_cancelled)
            except Exception as e:
                if job.get("cancelled"):
                    _finalize_job(job_id, "CANCELLED")
                    return
                raise e

        # Remember the real source path so re-render/re-run works for BOTH
        # downloads and local uploads (was previously hardcoded in _finalize_job).
        job["source_path"] = output_path
        metadata["source_video"] = output_path
        metadata["source_path"] = output_path
        
        if job["cancelled"]:
            _finalize_job(job_id, "CANCELLED")
            return
            
        from backend.video_utils import get_video_duration
        dur_secs = get_video_duration(output_path)
        limit = _get_clip_limit(job.get("max_clips", 0), dur_secs)
            
        # 2. AI PROCESSING
        job["status"] = "TRANSCRIBING"
        log_app(f"[{job_id}] " + str("TRANSCRIBING"))
        job["progress"] = f"Menganalisis video dengan {job['provider']}..."
        log_app(f"[{job_id}] " + str(f"Menganalisis video dengan {job['provider']}..."))
        try:
            from backend.db import save_history
            save_history(job_id, job["url"], "TRANSCRIBING", job["clips"], metadata)
        except Exception as db_e:
            log_error("jobs.transcribing_save_history", db_e)

        is_karaoke = (job["caption_style"] == "karaoke")
        
        # Predict subtitle path early in subtitles folder so it's saved in metadata
        predicted_subtitle_path = os.path.join(ws["subtitles_dir"], "subtitles.words.json" if is_karaoke else "subtitles.srt")
        metadata["subtitle_path"] = predicted_subtitle_path

        try:
            if job["provider"] in ("manual_ai", "manual"):
                from backend.ai_utils import transcribe_with_faster_whisper, extract_audio, build_srt_from_segments
                import json
                
                if os.path.exists(predicted_subtitle_path) and os.path.getsize(predicted_subtitle_path) > 0:
                    job["progress"] = "Membaca subtitle yang sudah ada..."
                    log_app(f"[{job_id}] Membaca subtitle yang sudah ada: {predicted_subtitle_path}")
                    if predicted_subtitle_path.endswith(".json"):
                        with open(predicted_subtitle_path, "r", encoding="utf-8") as f:
                            transcript_data = json.load(f)
                        srt_segments = [{"start": s.get("start"), "end": s.get("end"), "text": s.get("text")} for s in transcript_data.get("segments", [])]
                        transcript_text = build_srt_from_segments(srt_segments)
                    else:
                        with open(predicted_subtitle_path, "r", encoding="utf-8") as f:
                            transcript_text = f.read()
                    subtitle_path = predicted_subtitle_path
                else:
                    audio_path = os.path.join(ws["source_dir"], "source_audio.mp3")
                    job["progress"] = "Mengekstrak audio..."
                    extract_audio(output_path, audio_path, register_proc=lambda p: _register_proc(job, p))
                    
                    job["progress"] = "Mentranskripsi audio (Lokal)..."
                    transcript = transcribe_with_faster_whisper(audio_path, karaoke=True, is_cancelled=is_cancelled, model_size=job.get("whisper_model", "small"))
                    
                    subtitle_path = os.path.join(ws["subtitles_dir"], "subtitles.words.json")
                    with open(subtitle_path, "w", encoding="utf-8") as f:
                        json.dump(transcript, f)
                    srt_segments = [{"start": s.get("start"), "end": s.get("end"), "text": s.get("text")} for s in transcript.get("segments", [])]
                    transcript_text = build_srt_from_segments(srt_segments)
                    
                from backend.ai_utils import generate_manual_prompt
                job["progress"] = "Membuat prompt manual..."
                manual_prompt = generate_manual_prompt(transcript_text, extra_prompt=metadata.get("extra_prompt", ""), limit=limit)
                
                metadata["manual_prompt"] = manual_prompt
                metadata["subtitle_path"] = subtitle_path
                job["status"] = "AWAITING_MANUAL"
                
                _finalize_job(job_id, "AWAITING_MANUAL", metadata)
                return
            elif job["provider"].startswith("gemini"):
                ai_result = process_with_gemini(output_path, job["api_key"], model_name=job.get("model"), limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p), whisper_model=job.get("whisper_model", "small"))
            elif job["provider"] == "custom" or job["provider"] in OPENAI_COMPAT_PROVIDERS:
                ai_result = process_with_openai_compatible(output_path, job["api_key"], job["provider"], karaoke=is_karaoke, limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p), custom_base_url=job.get("custom_base_url"), custom_model_name=job.get("custom_model_name"), whisper_model=job.get("whisper_model", "small"))
            else:
                ai_result = process_with_openai(output_path, job["api_key"], karaoke=is_karaoke, limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p))
        except Exception as ai_e:
            raise ai_e

        highlights = ai_result.get("highlights", [])
        subtitle_path = ai_result.get("subtitle_path")
        if subtitle_path and os.path.exists(subtitle_path):
            dest_sub = os.path.join(ws["subtitles_dir"], os.path.basename(subtitle_path))
            if os.path.abspath(subtitle_path) != os.path.abspath(dest_sub):
                import shutil
                shutil.move(subtitle_path, dest_sub)
                subtitle_path = dest_sub

        metadata["subtitle_path"] = subtitle_path or predicted_subtitle_path
        metadata["highlights"] = highlights

        if not highlights:
            raise ValueError("Tidak ada highlight yang ditemukan oleh AI.")
            
        if job["cancelled"]:
            _finalize_job(job_id, "CANCELLED")
            return
            
        _render_video_clips(job, job_id, metadata, output_path, subtitle_path, is_cancelled, limit)
    except Exception as e:
        if job.get("cancelled", False):
            log_app(f"[{job_id}] Job cancelled by user.")
            _finalize_job(job_id, "CANCELLED", locals().get('metadata', {}))
            return
        log_error(f"JOB {job_id}", e)
        _record_error(job, e)
        _finalize_job(job_id, "ERROR", locals().get('metadata', {}))

def _render_video_clips(job: dict, job_id: str, metadata: dict, output_path: str, subtitle_path: str, is_cancelled: callable, limit: int = 0):
    job["status"] = "CROPPING"
    log_app(f"[{job_id}] " + str("CROPPING"))
    _publish(job, metadata)  # the transcript, so a resumed job finds it
    try:
        from backend.db import save_history
        save_history(job_id, job.get("url", ""), "CROPPING", job.get("clips", []), metadata)
    except Exception as db_e:
        log_error("jobs.initial_cropping_save_history", db_e)
    
    ws = get_project_workspace(job.get("title", ""), job.get("output_dir", ""), job_id)
    try:
        from backend.crop_utils import to_seconds
        highlights = metadata.get("highlights", [])
        highlights.sort(key=lambda x: to_seconds(x.get("start_time", "00:00:00")))
    except Exception as e:
        log_error("jobs.sort_highlights", e)
        
    highlights = metadata.get("highlights", [])
    segments = highlights[:limit] if limit > 0 else highlights
    metadata["highlights"] = segments

    # Detect layout once for the whole video (gaming split-screen auto-detect).
    job_layout = None
    if job.get("aspect_ratio") == "9:16" and job.get("is_gaming_video"):
        try:
            from backend.crop_utils import detect_video_layout
            job_layout = detect_video_layout(output_path, should_cancel=is_cancelled)
        except Exception as e:
            log_error(f"Failed to detect video layout: {e}")
            job_layout = None

    rendered_count = len(job.get("clips", []))
    if job.get("enable_broll") and not job.get("pexels_api_key") and rendered_count < len(segments):
        # A resumed job only has the Pexels key the app sent: history keeps no keys.
        log_app(f"[{job_id}] B-roll dilewati: tidak ada kunci API Pexels untuk proses ini.")

    report(clips_total=len(segments))
    for i, seg in enumerate(segments):
        set_context(clip=i + 1)
        if is_cancelled():
            _finalize_job(job_id, "CANCELLED", metadata)
            return
            
        if i < rendered_count:
            job["progress"] = f"Melewati klip {i+1} dari {len(segments)} (sudah dirender)..."
            log_app(f"[{job_id}] " + str(job["progress"]))
            continue
        if is_cancelled():
            _finalize_job(job_id, "CANCELLED", metadata)
            return
            
        broll_path = None
        if job.get("enable_broll") and job.get("pexels_api_key"):
            job["progress"] = f"Mengunduh B-Roll untuk klip {i+1}..."
            log_app(f"[{job_id}] " + str(f"Mengunduh B-Roll untuk klip {i+1}..."))
            from backend.broll import download_pexels_broll
            query = seg.get("broll_query_en") or seg.get("description_en")
            if query:
                broll_out = os.path.join(ws["broll_dir"], f"broll_{job_id}_{i}.mp4")
                success = download_pexels_broll(query, job["pexels_api_key"], broll_out, is_cancelled=is_cancelled)
                if success:
                    broll_path = broll_out

        job["progress"] = f"Merender klip {i+1} dari {len(segments)}..."
        log_app(f"[{job_id}] " + str(f"Merender klip {i+1} dari {len(segments)}..."))
        
        clip_output = os.path.normpath(os.path.join(ws["clips_dir"], f"{ws['safe_title']}_clip_{i+1}.mp4"))
        
        try:
            if job.get("enable_hook") and "hook_start" in seg and "hook_end" in seg:
                import subprocess
                job["progress"] = f"Merender Hook klip {i+1}..."
                hook_output = os.path.normpath(os.path.join(ws["clips_dir"], f"{ws['safe_title']}_hook_{i+1}.mp4"))
                main_output = os.path.normpath(os.path.join(ws["clips_dir"], f"{ws['safe_title']}_main_{i+1}.mp4"))
                
                crop_to_vertical(
                    output_path, hook_output, seg["hook_start"], seg["hook_end"],
                    subtitle_path=subtitle_path if job.get("burn_subs", True) else None,
                    aspect_ratio=job["aspect_ratio"],
                    register_proc=lambda p: _register_proc(job, p),
                    should_cancel=is_cancelled,
                    broll_path=None,
                    layout=job_layout,
                    canvas_config=job.get("canvas_config"),
                    subtitle_config=job.get("subtitle_config"),
                    tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
                )
                
                crop_to_vertical(
                    output_path, main_output, seg["start_time"], seg["end_time"],
                    subtitle_path=subtitle_path if job.get("burn_subs", True) else None,
                    aspect_ratio=job["aspect_ratio"],
                    register_proc=lambda p: _register_proc(job, p),
                    should_cancel=is_cancelled,
                    broll_path=broll_path,
                    layout=job_layout,
                    canvas_config=job.get("canvas_config"),
                    subtitle_config=job.get("subtitle_config"),
                    tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
                )
                
                job["progress"] = f"Menggabungkan Hook untuk klip {i+1}..."
                transition_asset = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "glitch_transition.mp4")
                concat_cmd = [
                    "ffmpeg", "-y", "-i", hook_output, "-i", transition_asset, "-i", main_output, 
                    "-filter_complex", "[0:v]setsar=1[v0];[1:v]setsar=1,scale=1080:1920[v1];[2:v]setsar=1[v2];[v0][0:a][v1][1:a][v2][2:a]concat=n=3:v=1:a=1[v][a]", 
                    "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-c:a", "aac", clip_output
                ]
                with stage("hook_concat"):
                    subprocess.run(concat_cmd, check=True)
                if os.path.exists(hook_output): os.remove(hook_output)
                if os.path.exists(main_output): os.remove(main_output)
                result_path = clip_output
            else:
                result_path = crop_to_vertical(
                    output_path, clip_output, seg["start_time"], seg["end_time"],
                    subtitle_path=subtitle_path if job.get("burn_subs", True) else None,
                    aspect_ratio=job["aspect_ratio"],
                    register_proc=lambda p: _register_proc(job, p),
                    should_cancel=is_cancelled,
                    broll_path=broll_path,
                    layout=job_layout,
                    canvas_config=job.get("canvas_config"),
                    subtitle_config=job.get("subtitle_config"),
                    tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
                )

            # Append to clips
            job["clips"].append({
                "path": result_path,
                "description": seg.get("description", f"Highlight {i+1}"),
                "description_en": seg.get("description_en", seg.get("description", f"Highlight {i+1}")),
                "description_id": seg.get("description_id", seg.get("description", f"Sorotan {i+1}")),
                "start": seg["start_time"],
                "end": seg["end_time"],
                "subs": bool(subtitle_path),
                "social": seg.get("social", {}),
                "score": seg.get("score"),
                "v": 0
            })
            
            _sync_stage_metadata(job, metadata)
            _publish(job, metadata)
            try:
                from backend.db import save_history
                save_history(job_id, job.get("url", ""), "CROPPING", job["clips"], metadata)
            except Exception as db_e:
                log_error("save_history_in_loop", db_e)

            # Reclaim RAM between clips to prevent OOM
            import gc
            gc.collect()
        except Exception as e:
            if is_cancelled():
                _finalize_job(job_id, "CANCELLED", metadata)
                return
            log_error(f"JOB CROP {job_id}")
            job["failed"] = job.get("failed", 0) + 1
            log_error(f"Clip {i+1} failed", str(e))
            
    if is_cancelled():
        _finalize_job(job_id, "CANCELLED", metadata)
        return

    # Done
    if not job["clips"]:
         raise ValueError("Semua klip gagal dirender.")
         
    metadata["is_gaming_video"] = job.get("is_gaming_video", False)
    _finalize_job(job_id, "DONE", metadata)

@_with_timings
def _run_manual_job(job_id: str):
    import time
    job = active_jobs[job_id]
    job["start_time"] = time.time()
    metadata = job.get("metadata", {})
    job["metadata"] = metadata
    try:
        def is_cancelled():
            return job.get("cancelled", False)

        if is_cancelled():
            _finalize_job(job_id, "CANCELLED")
            return

        ws = get_project_workspace(job.get("title", ""), job.get("output_dir", ""), job_id)
        # 1. Resolve source (local upload or download).
        job["status"] = "DOWNLOADING"
        log_app(f"[{job_id}] " + str("DOWNLOADING"))
        try:
            from backend.db import save_history
            save_history(job_id, job["url"], "DOWNLOADING", job["clips"], metadata)
        except Exception as db_e:
            log_error("jobs.manual_downloading_save_history", db_e)

        if job["url"].startswith("local:"):
            job["progress"] = "Mempersiapkan video lokal..."
            log_app(f"[{job_id}] " + str("Mempersiapkan video lokal..."))
            local_src = job["url"].split("local:")[1]
            source_path = os.path.join(ws["source_dir"], "source_video.mp4")
            if os.path.abspath(local_src) != os.path.abspath(source_path):
                import shutil
                with stage("download", source="local"):
                    shutil.copy2(local_src, source_path)
        else:
            job["progress"] = "Mengunduh video..."
            log_app(f"[{job_id}] " + str("Mengunduh video..."))
            source_path = os.path.join(ws["source_dir"], "source_video.mp4")
            download_youtube_video(job["url"], source_path, job.get("quality", "best"), is_cancelled=is_cancelled)
        if not os.path.exists(source_path):
            raise ValueError("Video sumber tidak ditemukan.")
        job["source_path"] = source_path
        metadata["source_video"] = source_path
        metadata["source_path"] = source_path

        clips = job.get("manual_clips", [])
        if not clips:
            from backend.video_utils import get_video_duration
            from backend.crop_utils import _fmt_srt_ts
            dur_secs = get_video_duration(source_path)
            clips = [{"start": "00:00:00.000", "end": _fmt_srt_ts(dur_secs)}]

        # 2. Optional captions: transcribe the source once with faster-whisper
        #    (no LLM), then let crop_to_vertical shift subtitles per clip.
        subtitle_path = None
        if job.get("burn_subs", True):
            if is_cancelled():
                _finalize_job(job_id, "CANCELLED")
                return
            job["status"] = "TRANSCRIBING"
            log_app(f"[{job_id}] " + str("TRANSCRIBING"))
            job["progress"] = "Membuat subtitle otomatis..."
            log_app(f"[{job_id}] " + str("Membuat subtitle otomatis..."))
            try:
                from backend.db import save_history
                save_history(job_id, job["url"], "TRANSCRIBING", job["clips"], metadata)
            except Exception as db_e:
                log_error("jobs.manual_transcribing_save_history", db_e)

            from backend.ai_utils import transcribe_with_faster_whisper
            from backend.video_utils import extract_audio
            import json as _json
            audio_path = os.path.join(ws["source_dir"], "source_audio.mp3")
            extract_audio(source_path, audio_path, register_proc=lambda p: _register_proc(job, p))
            transcript_data = transcribe_with_faster_whisper(audio_path, karaoke=True, is_cancelled=is_cancelled, model_size=job.get("whisper_model", "small"))
            subtitle_path = os.path.join(ws["subtitles_dir"], "subtitles.words.json")
            with open(subtitle_path, "w", encoding="utf-8") as f:
                _json.dump(transcript_data, f)
            metadata["subtitle_path"] = subtitle_path

        # 3. Detect layout once (gaming split-screen auto-detect, 9:16 only).
        job_layout = None
        if job.get("aspect_ratio") == "9:16" and job.get("is_gaming_video"):
            try:
                from backend.crop_utils import detect_video_layout
                job_layout = detect_video_layout(source_path)
            except Exception as e:
                log_error(f"Failed to detect video layout (manual): {e}")
                job_layout = None

        # 4. Crop each user-selected range.
        job["status"] = "CROPPING"
        log_app(f"[{job_id}] " + str("CROPPING"))
        _publish(job, metadata)
        try:
            from backend.db import save_history
            save_history(job_id, job["url"], "CROPPING", job["clips"], metadata)
        except Exception as db_e:
            log_error("jobs.manual_cropping_save_history", db_e)
        
        rendered_count = len(job.get("clips", []))
        
        report(clips_total=len(clips))
        for i, clip in enumerate(clips):
            set_context(clip=i + 1)
            if is_cancelled():
                _finalize_job(job_id, "CANCELLED", metadata)
                return
            
            if i < rendered_count:
                job["progress"] = f"Melewati klip {i+1} dari {len(clips)} (sudah dirender)..."
                log_app(f"[{job_id}] " + str(job["progress"]))
                continue
            job["progress"] = f"Merender klip {i+1} dari {len(clips)}..."
            log_app(f"[{job_id}] " + str(f"Merender klip {i+1} dari {len(clips)}..."))
            start_t = clip.get("start")
            end_t = clip.get("end")

            clip_output = os.path.normpath(os.path.join(ws["clips_dir"], f"{ws['safe_title']}_clip_{i+1}.mp4"))

            try:
                result_path = crop_to_vertical(
                    source_path, clip_output, start_t, end_t,
                    subtitle_path=subtitle_path,
                    aspect_ratio=job["aspect_ratio"],
                    register_proc=lambda p: _register_proc(job, p),
                    should_cancel=is_cancelled,
                    layout=job_layout,
                    canvas_config=job.get("canvas_config"),
                    subtitle_config=job.get("subtitle_config"),
                    tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
                )
                job["clips"].append({
                    "path": result_path,
                    "description": f"Manual Clip {i+1}",
                    "description_en": f"Manual Clip {i+1}",
                    "description_id": f"Klip Manual {i+1}",
                    "start": start_t,
                    "end": end_t,
                    "subs": bool(subtitle_path),
                    "v": 0,
                })
                
                _sync_stage_metadata(job, metadata)
                _publish(job, metadata)
                try:
                    from backend.db import save_history
                    save_history(job_id, job.get("url", ""), "CROPPING", job["clips"], metadata)
                except Exception as db_e:
                    log_error("save_history_in_loop", db_e)

                # Reclaim RAM between clips to prevent OOM
                import gc
                gc.collect()
            except Exception as e:
                if is_cancelled():
                    _finalize_job(job_id, "CANCELLED", metadata)
                    return
                log_error(f"MANUAL JOB CROP {job_id}")
                job["failed"] = job.get("failed", 0) + 1
                log_error(f"Manual clip {i+1} failed", str(e))

        if is_cancelled():
            _finalize_job(job_id, "CANCELLED", metadata)
            return

        if not job["clips"]:
            raise ValueError("Semua klip gagal dirender.")

        metadata["manual_clips"] = clips
        _finalize_job(job_id, "DONE", metadata)

    except Exception as e:
        if job.get("cancelled", False):
            _finalize_job(job_id, "CANCELLED", metadata)
            return
        log_error(f"MANUAL JOB {job_id}", e)
        _record_error(job, e)
        _finalize_job(job_id, "ERROR", metadata)


@_with_timings
def _run_rerender_job(job_id: str):
    import time
    job = active_jobs[job_id]
    job["start_time"] = time.time()
    metadata = job["metadata"]
    try:
        if job["cancelled"]:
            _finalize_job(job_id, "CANCELLED", metadata)
            return
            
        output_path = _restore_source_video(job, metadata)
        if not os.path.exists(output_path):
            raise ValueError("Video sumber tidak ditemukan di memori lokal. Silakan proses dari awal.")
            
        subtitle_path = metadata.get("subtitle_path")
        highlights = metadata.get("highlights", [])
        
        job["status"] = "CROPPING"
        log_app(f"[{job_id}] " + str("CROPPING"))
        
        try:
            from backend.crop_utils import to_seconds
            highlights.sort(key=lambda x: to_seconds(x.get("start_time", "00:00:00")))
        except Exception as e:
            log_error("jobs.rerender_sort_highlights", e)
            
        from backend.video_utils import get_video_duration
        dur_secs = get_video_duration(output_path)
        limit = _get_clip_limit(job.get("max_clips", 0), dur_secs)
            
        segments = highlights[:limit]

        ws = get_project_workspace(job.get("title") or metadata.get("title", ""), job.get("output_dir") or metadata.get("output_dir", ""), job_id)

        job_layout = None
        if job.get("aspect_ratio") == "9:16" and job.get("is_gaming_video"):
            try:
                from backend.crop_utils import detect_video_layout
                job_layout = detect_video_layout(output_path)
            except Exception as e:
                log_error(f"Failed to detect video layout (rerender): {e}")
                job_layout = None

        rendered_count = len(job.get("clips", []))

        report(clips_total=len(segments))
        for i, seg in enumerate(segments):
            set_context(clip=i + 1)
            if job.get("cancelled", False):
                _finalize_job(job_id, "CANCELLED", metadata)
                return
                
            if i < rendered_count:
                job["progress"] = f"Melewati klip {i+1} dari {len(segments)} (sudah dirender)..."
                log_app(f"[{job_id}] " + str(job["progress"]))
                continue
                
            broll_path = None
            if job.get("enable_broll") and job.get("pexels_api_key"):
                job["progress"] = f"Mengunduh B-Roll untuk klip {i+1}..."
                log_app(f"[{job_id}] " + str(f"Mengunduh B-Roll untuk klip {i+1}..."))
                from backend.broll import download_pexels_broll
                query = seg.get("broll_query_en") or seg.get("description_en")
                if query:
                    broll_out = os.path.join(ws["broll_dir"], f"broll_{job_id}_{i}.mp4")
                    success = download_pexels_broll(query, job["pexels_api_key"], broll_out, is_cancelled=lambda: job.get("cancelled", False))
                    if success:
                        broll_path = broll_out

            job["progress"] = f"Merender klip {i+1} dari {len(segments)}..."
            log_app(f"[{job_id}] " + str(f"Merender klip {i+1} dari {len(segments)}..."))
            
            aspect_tag = job.get("aspect_ratio", "9:16").replace(":", "x")
            clip_output = os.path.normpath(os.path.join(ws["clips_dir"], f"{ws['safe_title']}_{aspect_tag}_clip_{i+1}.mp4"))
            
            # Use custom subtitle if available from a previous per-clip rerender
            clip_subtitle = subtitle_path
            original_clips = job.get("original_clips", [])
            if i < len(original_clips):
                custom_sub = original_clips[i].get("custom_subtitle_path")
                if custom_sub and os.path.exists(custom_sub):
                    clip_subtitle = custom_sub

            try:
                if job.get("enable_hook") and "hook_start" in seg and "hook_end" in seg:
                    import subprocess
                    job["progress"] = f"Merender Hook klip {i+1}..."
                    log_app(f"[{job_id}] " + str(job["progress"]))
                    hook_output = os.path.normpath(os.path.join(ws["clips_dir"], f"{ws['safe_title']}_hook_{i+1}.mp4"))
                    main_output = os.path.normpath(os.path.join(ws["clips_dir"], f"{ws['safe_title']}_main_{i+1}.mp4"))
                    
                    crop_to_vertical(
                        output_path, hook_output, seg["hook_start"], seg["hook_end"],
                        subtitle_path=clip_subtitle if job.get("burn_subs", True) else None,
                        aspect_ratio=job["aspect_ratio"],
                        register_proc=lambda p: _register_proc(job, p),
                        should_cancel=lambda: job.get("cancelled", False),
                        broll_path=None,
                        layout=job_layout,
                        canvas_config=job.get("canvas_config"),
                        subtitle_config=job.get("subtitle_config"),
                        tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
                    )
                    
                    crop_to_vertical(
                        output_path, main_output, seg["start_time"], seg["end_time"],
                        subtitle_path=clip_subtitle if job.get("burn_subs", True) else None,
                        aspect_ratio=job["aspect_ratio"],
                        register_proc=lambda p: _register_proc(job, p),
                        should_cancel=lambda: job.get("cancelled", False),
                        broll_path=broll_path,
                        layout=job_layout,
                        canvas_config=job.get("canvas_config"),
                        subtitle_config=job.get("subtitle_config"),
                        tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
                    )
                    
                    job["progress"] = f"Menggabungkan Hook untuk klip {i+1}..."
                    log_app(f"[{job_id}] " + str(job["progress"]))
                    transition_asset = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "glitch_transition.mp4")
                    concat_cmd = [
                        "ffmpeg", "-y", "-i", hook_output, "-i", transition_asset, "-i", main_output, 
                        "-filter_complex", "[0:v]setsar=1[v0];[1:v]setsar=1,scale=1080:1920[v1];[2:v]setsar=1[v2];[v0][0:a][v1][1:a][v2][2:a]concat=n=3:v=1:a=1[v][a]", 
                        "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-c:a", "aac", clip_output
                    ]
                    with stage("hook_concat"):
                        subprocess.run(concat_cmd, check=True)
                    if os.path.exists(hook_output): os.remove(hook_output)
                    if os.path.exists(main_output): os.remove(main_output)
                    result_path = clip_output
                else:
                    result_path = crop_to_vertical(
                        output_path, clip_output, seg["start_time"], seg["end_time"],
                        subtitle_path=clip_subtitle if job.get("burn_subs", True) else None,
                        aspect_ratio=job["aspect_ratio"],
                        register_proc=lambda p: _register_proc(job, p),
                        should_cancel=lambda: job.get("cancelled", False),
                        broll_path=broll_path,
                        layout=job_layout,
                        canvas_config=job.get("canvas_config"),
                        subtitle_config=job.get("subtitle_config"),
                        tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
                    )

                job["clips"].append({
                    "path": result_path,
                    "description": seg.get("description", f"Highlight {i+1}"),
                    "description_en": seg.get("description_en", seg.get("description", f"Highlight {i+1}")),
                    "description_id": seg.get("description_id", seg.get("description", f"Sorotan {i+1}")),
                    "start": seg["start_time"],
                    "end": seg["end_time"],
                    "subs": bool(subtitle_path),
                    "social": seg.get("social", {}),
                    "score": seg.get("score"),
                    "v": 0
                })
                
                _sync_stage_metadata(job, metadata)
                _publish(job, metadata)
                try:
                    from backend.db import save_history
                    save_history(job_id, job.get("url", ""), "CROPPING", job["clips"], metadata)
                except Exception as db_e:
                    log_error("save_history_in_loop", db_e)

                # Reclaim RAM between clips to prevent OOM
                import gc
                gc.collect()
            except Exception as e:
                if job.get("cancelled", False):
                    _finalize_job(job_id, "CANCELLED", metadata)
                    return
                log_error(f"JOB RERENDER CROP {job_id}")
                job["failed"] = job.get("failed", 0) + 1
                log_error(f"Clip {i+1} failed", str(e))
                
        if job.get("cancelled", False):
            _finalize_job(job_id, "CANCELLED", metadata)
            return

        if not job["clips"]:
             raise ValueError("Semua klip gagal dirender.")
             
        _finalize_job(job_id, "DONE", metadata)
        
    except Exception as e:
        if job.get("cancelled", False):
            _finalize_job(job_id, "CANCELLED", metadata)
            return
        log_error(f"JOB RERENDER {job_id}", e)
        _record_error(job, e)
        _finalize_job(job_id, "ERROR", metadata)

@_serialized
def create_rerun_ai_job(history_job_id: str, provider: str, api_key: str, aspect_ratio: str, burn_subs: bool, output_dir: str, extra_prompt: str, max_clips: int = 0, custom_base_url: str = "", custom_model_name: str = "", whisper_model: str = "small", model: str = "", canvas_config: dict = None, subtitle_config: dict = None, tracking_mode: str = "auto", face_tracking_engine: str = None, enable_hook: bool = False):
    from backend.db import get_history
    job_record = get_history(history_job_id)
    if not job_record:
        raise ValueError("History job not found")

    metadata = job_record.get("metadata", {})
    source_video = metadata.get("source_video")
    if not source_video or (not os.path.exists(source_video) and not workspace.get_work_dir()):
        raise AppError("RERUN_SOURCE_MISSING", technical=f"source video {source_video!r} is gone")

    # A new project with its own folder: the old clips are never overwritten (SP4 spec 3, ruling 5).
    title = repick_title(metadata.get("title", ""))
    metadata = {**{k: v for k, v in metadata.items() if k not in _TRACKING_META_FIELDS}, "title": title, "timings": []}
        
    new_job_id = str(uuid.uuid4())
    active_jobs[new_job_id] = {
        "id": new_job_id,
        "url": job_record.get("url", "local:"),
        "provider": provider,
        "api_key": api_key,
        "custom_base_url": custom_base_url,
        "custom_model_name": custom_model_name,
        "whisper_model": whisper_model or metadata.get("whisper_model", "small"),
        "model": model,
        "mode": "ai",
        "aspect_ratio": aspect_ratio,
        "canvas_config": canvas_config if canvas_config is not None else metadata.get("canvas_config"),
        "subtitle_config": subtitle_config if subtitle_config is not None else metadata.get("subtitle_config"),
        "tracking_mode": tracking_mode if tracking_mode else metadata.get("tracking_mode", "auto"),
        "face_tracking_engine": face_tracking_engine or metadata.get("face_tracking_engine") or "haar",
        "caption_style": job_record.get("caption_style", "standard"),
        "burn_subs": burn_subs,
        # The folder the run really writes to, so _finalize_job records it in history.
        "output_dir": output_dir or metadata.get("output_dir", ""),
        "quality": "best",
        "title": title,
        "max_clips": max_clips,
        "enable_hook": enable_hook,
        "status": "QUEUED",
        "progress": "Menyiapkan AI Koreksi...",
        "clips": [],
        "failed": 0,
        "error": None,
        "cancelled": False,
        "history_ref": history_job_id,
        "extra_prompt": extra_prompt,
        "metadata_ref": metadata
    }
    try:
        from backend.db import save_history
        save_history(new_job_id, job_record.get("url", "local:"), "QUEUED", [], metadata)
    except Exception as db_e:
        log_error("jobs.create_rerun_ai_job_save_history", db_e)
    
    _start_job(new_job_id, _run_rerun_ai_job, source_video, metadata)
    return new_job_id

@_with_timings
def _run_rerun_ai_job(job_id: str, source_video: str, old_metadata: dict):
    import time
    job = active_jobs[job_id]
    job["start_time"] = time.time()
    metadata = dict(old_metadata) # clone
    try:
        if job["cancelled"]: return

        source_video = _restore_source_video(job, metadata) or source_video

        ws = get_project_workspace(job.get("title") or old_metadata.get("title", ""), job.get("output_dir") or old_metadata.get("output_dir", ""), job_id)

        job["status"] = "TRANSCRIBING"
        log_app(f"[{job_id}] " + str("TRANSCRIBING"))
        job["progress"] = f"Menganalisis ulang dengan {job['provider']}..."
        log_app(f"[{job_id}] " + str(f"Menganalisis ulang dengan {job['provider']}..."))
        try:
            from backend.db import save_history
            save_history(job_id, job["url"], "TRANSCRIBING", job["clips"], metadata)
        except Exception as db_e:
            log_error("jobs.rerun_transcribing_save_history", db_e)
        
        is_karaoke = (job["caption_style"] == "karaoke")
        extra_prompt = job.get("extra_prompt", "")
        
        from backend.video_utils import get_video_duration
        dur_secs = get_video_duration(source_video)
        limit = _get_clip_limit(job.get("max_clips", 0), dur_secs)
        
        def is_cancelled():
            return job.get("cancelled", False)

        from backend.ai_utils import process_with_gemini, process_with_openai, process_with_openai_compatible, OPENAI_COMPAT_PROVIDERS
        if job["provider"].startswith("gemini"):
            ai_result = process_with_gemini(source_video, job["api_key"], extra_prompt=extra_prompt, model_name=job.get("model"), limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p), whisper_model=job.get("whisper_model", "small"))
        elif job["provider"] == "custom" or job["provider"] in OPENAI_COMPAT_PROVIDERS:
            ai_result = process_with_openai_compatible(source_video, job["api_key"], job["provider"], karaoke=is_karaoke, extra_prompt=extra_prompt, limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p), custom_base_url=job.get("custom_base_url"), custom_model_name=job.get("custom_model_name"), whisper_model=job.get("whisper_model", "small"))
        else:
            ai_result = process_with_openai(source_video, job["api_key"], karaoke=is_karaoke, extra_prompt=extra_prompt, limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p))
            
        highlights = ai_result.get("highlights", [])
        subtitle_path = ai_result.get("subtitle_path")
        if subtitle_path and os.path.exists(subtitle_path):
            dest_sub = os.path.join(ws["subtitles_dir"], os.path.basename(subtitle_path))
            if os.path.abspath(subtitle_path) != os.path.abspath(dest_sub):
                import shutil
                shutil.move(subtitle_path, dest_sub)
                subtitle_path = dest_sub

        metadata["subtitle_path"] = subtitle_path
        metadata["highlights"] = highlights
        
        if not highlights:
            raise ValueError("Tidak ada klip baru yang ditemukan AI dengan instruksi tersebut.")
            
        job["status"] = "CROPPING"
        log_app(f"[{job_id}] " + str("CROPPING"))
        _publish(job, metadata)
        try:
            from backend.db import save_history
            save_history(job_id, job["url"], "CROPPING", job["clips"], metadata)
        except Exception as db_e:
            log_error("jobs.rerun_cropping_save_history", db_e)
        
        try:
            from backend.crop_utils import to_seconds
            highlights.sort(key=lambda x: to_seconds(x.get("start_time", "00:00:00")))
        except Exception as e:
            log_error("jobs.rerun_sort_highlights", e)
            
        segments = highlights[:limit]

        job_layout = None
        if job.get("aspect_ratio") == "9:16" and job.get("is_gaming_video"):
            try:
                from backend.crop_utils import detect_video_layout
                job_layout = detect_video_layout(source_video)
            except Exception as e:
                log_error("jobs.rerun_detect_layout", e)
                job_layout = None

        rendered_count = len(job.get("clips", []))

        report(clips_total=len(segments))
        for i, seg in enumerate(segments):
            set_context(clip=i + 1)
            if job.get("cancelled", False):
                _finalize_job(job_id, "CANCELLED", metadata)
                return
            
            if i < rendered_count:
                job["progress"] = f"Melewati klip {i+1} dari {len(segments)} (sudah dirender)..."
                log_app(f"[{job_id}] " + str(job["progress"]))
                continue
            
            broll_path = None
            if job.get("enable_broll") and job.get("pexels_api_key"):
                job["progress"] = f"Mengunduh B-Roll untuk klip {i+1}..."
                log_app(f"[{job_id}] " + str(f"Mengunduh B-Roll untuk klip {i+1}..."))
                from backend.broll import download_pexels_broll
                query = seg.get("broll_query_en") or seg.get("description_en")
                if query:
                    broll_out = os.path.join(ws["broll_dir"], f"broll_{job_id}_{i}.mp4")
                    success = download_pexels_broll(query, job["pexels_api_key"], broll_out, is_cancelled=is_cancelled)
                    if success:
                        broll_path = broll_out
                        
            job["progress"] = f"Memotong klip {i+1} dari {len(segments)} (AI Koreksi)..."
            log_app(f"[{job_id}] " + str(f"Memotong klip {i+1} dari {len(segments)} (AI Koreksi)..."))
            try:
                clip_output = os.path.normpath(os.path.join(ws["clips_dir"], f"{ws['safe_title']}_clip_{i+1}.mp4"))

                result_path = crop_to_vertical(
                    source_video, clip_output, seg["start_time"], seg["end_time"],
                    subtitle_path=subtitle_path if job.get("burn_subs", True) else None,
                    aspect_ratio=job["aspect_ratio"],
                    register_proc=lambda p: _register_proc(job, p),
                    should_cancel=lambda: job.get("cancelled", False),
                    broll_path=broll_path,
                    layout=job_layout,
                    canvas_config=job.get("canvas_config"),
                    subtitle_config=job.get("subtitle_config"),
                    tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
                )
                
                job["clips"].append({
                    "path": result_path,
                    "description": seg.get("description", f"AI Corrected Highlight {i+1}"),
                    "description_en": seg.get("description_en", seg.get("description", f"AI Corrected Highlight {i+1}")),
                    "description_id": seg.get("description_id", seg.get("description", f"Sorotan Koreksi AI {i+1}")),
                    "start": seg["start_time"],
                    "end": seg["end_time"],
                    "subs": bool(subtitle_path),
                    "social": seg.get("social", {}),
                    "score": seg.get("score"),
                    "v": 0
                })
                
                _sync_stage_metadata(job, metadata)
                _publish(job, metadata)
                try:
                    from backend.db import save_history
                    save_history(job_id, job.get("url", ""), "CROPPING", job["clips"], metadata)
                except Exception as db_e:
                    log_error("save_history_in_loop", db_e)

                # Reclaim RAM between clips to prevent OOM
                import gc
                gc.collect()
            except Exception as e:
                if job.get("cancelled", False):
                    _finalize_job(job_id, "CANCELLED", metadata)
                    return
                log_error(f"JOB RERUN AI CROP {job_id}")
                job["failed"] = job.get("failed", 0) + 1
                log_error(f"Clip {i+1} failed", str(e))
                
        if job.get("cancelled", False):
            _finalize_job(job_id, "CANCELLED", metadata)
            return

        if not job["clips"]:
             raise ValueError("Semua klip gagal dirender pada AI Koreksi.")
             
        _finalize_job(job_id, "DONE", metadata)
        
    except Exception as e:
        if job.get("cancelled", False):
            _finalize_job(job_id, "CANCELLED", metadata)
            return
        log_error(f"JOB RERUN AI {job_id}", e)
        _record_error(job, e)
        _finalize_job(job_id, "ERROR", metadata)


# Stages that make clips (src/lib/createFlow.ts MAKE_STAGES). Task 6 drops earlier runs' rows of these.
_MAKE_STAGES = ("tracking", "render", "hook_concat", "publish")
# Old-project fields a re-pick must not carry: its result, its run report, its name.
_REPICK_DROPPED_FIELDS = (
    "highlights", "ai_job", "manual_prompt", "extra_prompt", "timings", "error", "error_info",
    "warnings", "duration_seconds", "title", "history_ref",
) + _TRACKING_META_FIELDS + tuple(_DEVICE_FIELDS)
_SRT_TIME = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{3})")


def _read_transcript(subtitle_path: str) -> tuple:
    """The transcript as SRT text for the AI prompt, and the video length it covers in seconds."""
    import json
    from backend.ai_utils import build_srt_from_segments
    with open(subtitle_path, "r", encoding="utf-8") as f:
        raw = f.read()
    if subtitle_path.endswith(".json"):
        segments = [
            {"start": s.get("start"), "end": s.get("end"), "text": s.get("text")}
            for s in json.loads(raw).get("segments", [])
        ]
        duration = max((float(s["end"] or 0) for s in segments), default=0.0)
        return build_srt_from_segments(segments), duration
    ends = [int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000 for *_, h, m, s, ms in _SRT_TIME.findall(raw)]
    return raw, max(ends, default=0.0)


def _source_can_return(source_video, url: str) -> bool:
    """Whether a later step can use the source video: still there, or _restore_source_video brings it back."""
    if source_video and os.path.exists(source_video):
        return True
    if not workspace.get_work_dir():
        return False
    if url.startswith("local:"):
        upload = url[len("local:"):]
        return bool(upload) and os.path.exists(upload)
    return bool(url)


@_serialized
def create_rerun_manual_job(history_job_id: str, extra_prompt: str = "", max_clips: int = 0, output_dir: str = "",
                            aspect_ratio: str = None, burn_subs: bool = None, canvas_config: dict = None,
                            subtitle_config: dict = None, tracking_mode: str = None, face_tracking_engine: str = None) -> dict:
    """Pick moments again without an API key (SP4 spec 4.4, ADR-016).

    A new project waiting at step 3 with a new AI prompt built from the old transcript, so nothing is
    downloaded or transcribed here. No thread (E.10 is about job threads): the prompt is ready at once
    and the pasted answer goes through resume_manual_job like any manual project. The old project is
    not changed. Returns {"job_id", "manual_prompt", "title"}.
    """
    from backend.db import get_history
    from backend.ai_utils import generate_manual_prompt
    _reject_if_still_processing(history_job_id)
    hist = get_history(history_job_id)
    if not hist:
        raise ProjectNotFound(history_job_id)
    old = hist.get("metadata") or {}
    url = hist.get("url") or ""

    subtitle_path = old.get("subtitle_path") or ""
    if not subtitle_path or not os.path.isfile(subtitle_path):
        raise AppError("RERUN_SOURCE_MISSING", technical=f"transcript {subtitle_path!r} is gone")
    if not _source_can_return(old.get("source_video"), url):
        raise AppError("RERUN_SOURCE_MISSING", technical=f"source video {old.get('source_video')!r} is gone and cannot come back")
    try:
        transcript_text, duration = _read_transcript(subtitle_path)
    except (OSError, ValueError) as e:
        raise AppError("RERUN_SOURCE_MISSING", technical=f"transcript {subtitle_path!r} unreadable: {e}") from e

    extra = (extra_prompt or "").strip()
    # The count exactly as sent, 0 = automatic (whole-wave ruling M2), like the API path.
    limit = _get_clip_limit(max_clips, duration)
    manual_prompt = generate_manual_prompt(transcript_text, extra_prompt=extra, limit=limit)
    title = repick_title(old.get("title") or "")

    metadata = {k: v for k, v in old.items() if k not in _REPICK_DROPPED_FIELDS}
    metadata.update({"manual_prompt": manual_prompt, "extra_prompt": extra, "history_ref": history_job_id, "timings": []})
    new_job_id = str(uuid.uuid4())
    active_jobs[new_job_id] = {
        "id": new_job_id,
        "url": url or "local:",
        "provider": "manual_ai",
        "api_key": "",
        "mode": "ai",
        "aspect_ratio": aspect_ratio or old.get("aspect_ratio", "9:16"),
        "canvas_config": canvas_config if canvas_config is not None else old.get("canvas_config"),
        "subtitle_config": subtitle_config if subtitle_config is not None else old.get("subtitle_config"),
        "tracking_mode": tracking_mode or old.get("tracking_mode") or "auto",
        "face_tracking_engine": face_tracking_engine or old.get("face_tracking_engine") or "haar",
        "caption_style": old.get("caption_style", "standard"),
        "burn_subs": old.get("burn_subs", True) if burn_subs is None else burn_subs,
        "output_dir": output_dir or old.get("output_dir", ""),
        "quality": old.get("quality", "best"),
        "whisper_model": old.get("whisper_model", "small"),
        "enable_broll": old.get("enable_broll", False),
        "enable_hook": old.get("enable_hook", False),
        "max_clips": max_clips,
        "is_gaming_video": old.get("is_gaming_video", False),
        "title": title,
        "status": "AWAITING_MANUAL",
        "progress": "",
        "clips": [],
        "failed": 0,
        "error": None,
        "cancelled": False,
        "history_ref": history_job_id,
        "timings": [],
        "metadata": metadata,
    }
    log_app(f"[{new_job_id}] Pilih ulang momen dari {history_job_id}: menunggu jawaban AI")
    _finalize_job(new_job_id, "AWAITING_MANUAL", metadata)
    return {"job_id": new_job_id, "manual_prompt": manual_prompt, "title": title}

@_serialized
def create_rerender_clip_job(job_id: str, clip_index: int, custom_words: list, aspect_ratio: str, caption_style: str, burn_subs: bool, canvas_config: dict = None, subtitle_config: dict = None, tracking_mode: str = "auto", face_tracking_engine: str = "haar"):
    import time
    new_job_id = f"rerender_clip_{job_id}_{clip_index}_{int(time.time())}"
    active_jobs[new_job_id] = {
        "id": new_job_id,
        "type": "rerender_clip",
        "url": f"clip-rerender:{job_id}",  # Required by _finalize_job / save_history
        "parent_job_id": job_id,
        "clip_index": clip_index,
        "custom_words": custom_words,
        "aspect_ratio": aspect_ratio,
        "caption_style": caption_style,
        "burn_subs": burn_subs,
        "canvas_config": canvas_config,
        "subtitle_config": subtitle_config,
        "tracking_mode": tracking_mode,
        "face_tracking_engine": face_tracking_engine,
        "status": "QUEUED",
        "progress": "Queued...",
        "clips": [],
        "cancelled": False,
        "failed": 0,
        "error": None
    }
    _start_job(new_job_id, _run_rerender_clip_job)
    return new_job_id

@_with_timings
def _run_rerender_clip_job(new_job_id: str):
    import time
    import json

    job = active_jobs[new_job_id]
    job["start_time"] = time.time()
    parent_job_id = job["parent_job_id"]
    clip_index = job["clip_index"]

    try:
        if job.get("cancelled", False):
            job["status"] = "CANCELLED"
            return
        job["status"] = "CROPPING"
        job["progress"] = "Preparing custom subtitle..."
        set_context(clip=clip_index + 1)

        # Inline import — consistent with resume_manual_job pattern
        from backend.db import get_history

        history_data = get_history(parent_job_id)
        if not history_data:
            raise ValueError(f"Parent job {parent_job_id} not found in history.")

        clips = history_data.get("result_clips", [])
        if clip_index < 0 or clip_index >= len(clips):
            raise ValueError(f"Clip index {clip_index} out of range (0-{len(clips)-1}).")

        target_clip = clips[clip_index]
        start_t = target_clip.get("start")
        end_t = target_clip.get("end")
        original_path = target_clip.get("path")

        metadata = history_data.get("metadata", {})
        source_path = _restore_source_video(job, metadata, url=history_data.get("url", ""), project_id=parent_job_id)

        if not source_path or not os.path.exists(source_path):
            raise ValueError(f"Source video not found: {source_path}")

        ws = get_project_workspace(
            metadata.get("title", parent_job_id),
            output_dir=metadata.get("output_dir", ""),  # FIX: use metadata output_dir
            job_id=parent_job_id
        )

        # Write custom words to a temporary json in proper workspace
        custom_subtitle_path = None
        if job["burn_subs"] and job["custom_words"]:
            os.makedirs(ws["subtitles_dir"], exist_ok=True)
            custom_subtitle_path = os.path.join(ws["subtitles_dir"], f"clip_{clip_index}_custom.words.json")
            with open(custom_subtitle_path, "w", encoding="utf-8") as f:
                json.dump({"words": job["custom_words"]}, f)

        # Layout detection (9:16 gaming split-screen)
        job_layout = None
        if job["aspect_ratio"] == "9:16" and metadata.get("is_gaming_video"):
            try:
                from backend.crop_utils import detect_video_layout
                job_layout = detect_video_layout(source_path)
            except Exception:
                job_layout = None

        # Render to TEMP file first, then atomic replace
        job["progress"] = "Re-rendering clip..."

        # With a work dir the clip is re-rendered there and then published over
        # the library copy; without one render_path is the original path.
        render_path = workspace.work_path(ws, original_path) if original_path else None
        if render_path:
            temp_output = render_path + ".tmp.mp4"
        else:
            temp_output = os.path.join(ws["clips_dir"], f"clip_{clip_index}_{uuid.uuid4().hex[:6]}.mp4")

        enable_hook = metadata.get("enable_hook", False)
        seg = metadata.get("highlights", [])[clip_index] if clip_index < len(metadata.get("highlights", [])) else {}
        if enable_hook and "hook_start" in seg and "hook_end" in seg:
            import subprocess
            job["progress"] = "Re-rendering hook..."
            hook_output = os.path.normpath(os.path.join(ws["clips_dir"], f"clip_{clip_index}_hook_{uuid.uuid4().hex[:6]}.mp4"))
            main_output = os.path.normpath(os.path.join(ws["clips_dir"], f"clip_{clip_index}_main_{uuid.uuid4().hex[:6]}.mp4"))
            
            crop_to_vertical(
                source_path, hook_output, seg["hook_start"], seg["hook_end"],
                subtitle_path=custom_subtitle_path,
                aspect_ratio=job["aspect_ratio"],
                register_proc=lambda p: _register_proc(job, p),
                should_cancel=lambda: job.get("cancelled", False),
                layout=job_layout,
                canvas_config=job.get("canvas_config"),
                subtitle_config=job.get("subtitle_config"),
                tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
            )
            
            crop_to_vertical(
                source_path, main_output, start_t, end_t,
                subtitle_path=custom_subtitle_path,
                aspect_ratio=job["aspect_ratio"],
                register_proc=lambda p: _register_proc(job, p),
                should_cancel=lambda: job.get("cancelled", False),
                layout=job_layout,
                canvas_config=job.get("canvas_config"),
                subtitle_config=job.get("subtitle_config"),
                tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
            )
            
            job["progress"] = "Menggabungkan Hook..."
            transition_asset = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "glitch_transition.mp4")
            concat_cmd = [
                "ffmpeg", "-y", "-i", hook_output, "-i", transition_asset, "-i", main_output, 
                "-filter_complex", "[0:v]setsar=1[v0];[1:v]setsar=1,scale=1080:1920[v1];[2:v]setsar=1[v2];[v0][0:a][v1][1:a][v2][2:a]concat=n=3:v=1:a=1[v][a]", 
                "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-c:a", "aac", temp_output
            ]
            with stage("hook_concat"):
                subprocess.run(concat_cmd, check=True)
            if os.path.exists(hook_output): os.remove(hook_output)
            if os.path.exists(main_output): os.remove(main_output)
            result_path = temp_output
        else:
            result_path = crop_to_vertical(
                source_path, temp_output, start_t, end_t,
                subtitle_path=custom_subtitle_path,
                aspect_ratio=job["aspect_ratio"],
                register_proc=lambda p: _register_proc(job, p),
                should_cancel=lambda: job.get("cancelled", False),
                layout=job_layout,
                canvas_config=job.get("canvas_config"),
                subtitle_config=job.get("subtitle_config"),
                tracking_mode=job.get("tracking_mode", "auto"),
                engine=job.get("face_tracking_engine", "haar")
            )

        if job.get("cancelled", False):
            job["status"] = "CANCELLED"
            if temp_output and os.path.exists(temp_output) and temp_output.endswith(".tmp.mp4"):
                try:
                    os.remove(temp_output)
                except Exception:
                    pass
            return

        # Atomic replace: move temp to final path
        final_path = render_path or result_path
        if result_path != final_path:
            os.replace(result_path, final_path)
            result_path = final_path

        # D.10: history must keep the edited subtitle, so it goes to the library with the clip.
        rendered = {"path": result_path, "custom_subtitle_path": custom_subtitle_path}
        failures = workspace.publish(ws, [rendered], {})
        if failures:
            raise _publish_error(failures[0])
        result_path, custom_subtitle_path = rendered["path"], rendered["custom_subtitle_path"]

        # FIX: Re-read history from DB to avoid race condition
        # (another rerender_clip thread might have saved in between)
        fresh_history = get_history(parent_job_id)
        if fresh_history:
            fresh_clips = fresh_history.get("result_clips", [])
            fresh_metadata = fresh_history.get("metadata", {})
            if isinstance(fresh_metadata, dict):
                _sync_stage_metadata(job, fresh_metadata)
                job.setdefault("metadata", {}).update(fresh_metadata)
            if clip_index < len(fresh_clips):
                fresh_clips[clip_index]["path"] = result_path
                fresh_clips[clip_index]["v"] = int(time.time())
                fresh_clips[clip_index]["subs"] = job["burn_subs"]
                if custom_subtitle_path:
                    fresh_clips[clip_index]["custom_subtitle_path"] = custom_subtitle_path
                save_history(parent_job_id, fresh_history["url"], fresh_history["status"], fresh_clips, fresh_metadata)
                if parent_job_id in active_jobs:
                    active_jobs[parent_job_id]["clips"] = fresh_clips
                    if isinstance(fresh_metadata, dict):
                        active_jobs[parent_job_id]["metadata"] = fresh_metadata
                job["clips"].append(fresh_clips[clip_index])
        else:
            _sync_stage_metadata(job, job.setdefault("metadata", {}))
            target_clip["path"] = result_path
            if custom_subtitle_path:
                target_clip["custom_subtitle_path"] = custom_subtitle_path
            job["clips"].append(target_clip)

        job["status"] = "DONE"
        job["progress"] = "Done"

    except Exception as e:
        if job.get("cancelled", False):
            job["status"] = "CANCELLED"
        else:
            log_error(f"RERENDER CLIP JOB {new_job_id}", e)
            _record_error(job, e)
            job["status"] = "ERROR"
        # Clean up temp file on error/cancel
        try:
            if 'temp_output' in dir() and temp_output and os.path.exists(temp_output) and temp_output.endswith(".tmp.mp4"):
                os.remove(temp_output)
        except Exception:
            pass

def _finalize_job(job_id: str, status: str, metadata: dict = None):
    import time
    job = active_jobs.get(job_id)
    if not job:
        return
    # If the job was cancelled by user, always enforce CANCELLED status
    if job.get("cancelled", False):
        status = "CANCELLED"

    if metadata is None:
        metadata = {}

    if status in _FINISHED:
        # Publish before the status changes, so the UI never sees DONE with
        # clips that are still only on the work disk.
        set_context()
        failures = _publish(job, metadata, final=(status == "DONE"))
        if failures and status == "DONE":
            # The clips are rendered but not in the library. Resume skips the
            # rendered clips and retries only the copy.
            _record_error(job, _publish_error(failures[0]))
            status = "ERROR"

    job["status"] = status
    log_app(f"[{job_id}] " + str(status))

    if "start_time" in job:
        metadata["duration_seconds"] = int(time.time() - job["start_time"])
    metadata["title"] = job.get("title", "")
    metadata["quality"] = job.get("quality", "best")
    # Use the REAL source path (download or local upload), not a hardcoded name.
    # Keep any source_video already carried over from a re-render/re-run job.
    if not metadata.get("source_video"):
        src = job.get("source_path")
        if src:
            metadata["source_video"] = src
    # Flag AI jobs so the UI can offer "AI Koreksi" (needs highlights to re-run).
    if metadata.get("highlights") and job.get("mode") == "ai":
        metadata["ai_job"] = True
        
    # API keys are not copied: history.db goes to Google Drive (T0.18).
    for key in ["provider", "custom_base_url", "custom_model_name", "model", "mode", "aspect_ratio", "caption_style", "burn_subs", "output_dir", "enable_broll", "enable_hook", "max_clips", "is_gaming_video", "whisper_model", "canvas_config", "subtitle_config", "tracking_mode", "face_tracking_engine"]:
        if key in job:
            metadata[key] = job[key]

    if status == "ERROR" and job.get("error"):
        metadata["error"] = job["error"]
        metadata["error_info"] = job.get("error_info")
    else:
        # A resumed job starts from the failed attempt's metadata.
        metadata.pop("error", None)
        metadata.pop("error_info", None)

    if "timings" in job:
        earlier = job.get("earlier_timings")
        metadata["timings"] = list(earlier) + job["timings"] if earlier else job["timings"]
        # Final metadata holds earlier prepare rows (which exclude _MAKE_STAGES) plus this run's
        # rows, so syncing from it preserves whisper_device while tracking still reflects only this run.
        _sync_stage_metadata({"timings": metadata["timings"]}, metadata)

    if status in ["DONE", "ERROR", "CANCELLED", "AWAITING_MANUAL"]:
        try:
            from backend.db import save_history
            save_history(job_id, job["url"], status, job["clips"], metadata)
        except Exception as e:
            log_error("jobs.save_history", e)


@_serialized
def resume_manual_job(history_id: str, json_payload: str, pexels_api_key: str = "") -> str:
    """Render the highlights the user pasted. ``pexels_api_key`` comes from the app: history keeps no keys."""
    _reject_if_still_processing(history_id)
    from backend.db import get_history
    hist = get_history(history_id)
    if not hist or not hist.get("metadata"):
        raise ValueError("Histori pekerjaan tidak valid.")
        
    hist_meta = hist["metadata"]
    if not hist_meta.get("source_video") or not hist_meta.get("subtitle_path"):
        raise ValueError("Video sumber atau subtitle tidak ditemukan.")

    job_id = history_id
    active_jobs[job_id] = {
        "id": job_id,
        "url": hist["url"],
        "provider": "manual_ai",
        "api_key": "",
        "mode": hist_meta.get("mode", "ai"),
        "aspect_ratio": hist_meta.get("aspect_ratio", "9:16"),
        "canvas_config": hist_meta.get("canvas_config"),
        "subtitle_config": hist_meta.get("subtitle_config"),
        "tracking_mode": hist_meta.get("tracking_mode") or "auto",
        "face_tracking_engine": hist_meta.get("face_tracking_engine") or "haar",
        "caption_style": hist_meta.get("caption_style", "standard"),
        "burn_subs": hist_meta.get("burn_subs", True),
        "output_dir": hist_meta.get("output_dir", ""),
        "title": hist_meta.get("title", ""),
        "quality": hist_meta.get("quality", "best"),
        "whisper_model": hist_meta.get("whisper_model", "small"),
        "enable_broll": hist_meta.get("enable_broll", False),
        "enable_hook": hist_meta.get("enable_hook", False),
        "pexels_api_key": pexels_api_key or "",
        "max_clips": hist_meta.get("max_clips", 0),
        "is_gaming_video": hist_meta.get("is_gaming_video", False),
        "status": "PENDING",
        "progress": "Melanjutkan perenderan...",
        "cancelled": False,
        "clips": hist.get("result_clips", []),
        "failed": 0,
        "error": None,
        "source_path": hist_meta["source_video"],
        # This run's rows only, so the progress screen never shows another run's facts (SP4 spec 4.6).
        "timings": [],
        # The prepare stages of the first run go back in front at the end, for Detail waktu (ruling 6).
        "earlier_timings": [
            row for row in (hist_meta.get("timings") or [])
            if isinstance(row, dict) and row.get("stage") not in _MAKE_STAGES
        ],
    }
    try:
        from backend.db import save_history
        save_history(job_id, hist["url"], "PENDING", hist.get("result_clips", []), hist_meta)
    except Exception as db_e:
        log_error("jobs.resume_manual_job_save_history", db_e)
    
    # Parse payload
    from backend.ai_utils import _parse_highlights
    parsed = _parse_highlights(json_payload)
    if not parsed:
        raise ValueError("Format JSON payload tidak valid atau kosong.")

    _start_job(job_id, _run_manual_resume_job, parsed)
    return job_id

@_with_timings
def _run_manual_resume_job(job_id: str, parsed_highlights: list):
    import time
    job = active_jobs[job_id]
    job["start_time"] = time.time()
    
    from backend.db import get_history
    hist = get_history(job_id)
    metadata = hist.get("metadata", {})
    job["metadata"] = metadata
    # Starts empty on a new run so the progress screen shows only this run's stages as they
    # finish; _finalize_job prepends any earlier prepare stages for Detail waktu.
    metadata["timings"] = job["timings"]
    try:
        def is_cancelled():
            return job.get("cancelled", False)

        if is_cancelled():
            _finalize_job(job_id, "CANCELLED", metadata)
            return

        ws = get_project_workspace(job.get("title", ""), job.get("output_dir", ""), job_id)
        source_path = _restore_source_video(job, metadata)
        subtitle_path = metadata.get("subtitle_path")
        output_path = source_path
        
        metadata["highlights"] = parsed_highlights
        
        # Manual paste: user explicitly chose these highlights, skip auto-limit
        limit = 0
        
        _render_video_clips(job, job_id, metadata, output_path, subtitle_path, is_cancelled, limit)
    except Exception as e:
        if job.get("cancelled", False):
            _finalize_job(job_id, "CANCELLED", metadata)
            return
        log_error(f"JOB RESUME {job_id}", e)
        _record_error(job, e)
        _finalize_job(job_id, "ERROR", metadata)

def _resume_needs_ai_key(provider: str, metadata: dict) -> bool:
    """Whether resuming still calls an AI service that needs a key.

    Stored highlights mean only rendering is left; the manual providers stop
    at a prompt for the user; a custom server may run without a key.
    """
    if metadata.get("highlights"):
        return False
    return provider not in ("manual_ai", "manual", "custom")


def _missing_key_error(provider: str) -> AppError:
    return AppError("AI_KEY_MISSING", technical=f"No API key was sent to resume with provider '{provider}'.")


@_serialized
def create_resume_job(history_id: str, api_key: str = None, fallback_provider: str = None, fallback_custom_base_url: str = None, fallback_custom_model_name: str = None, fallback_whisper_model: str = None, fallback_model: str = None, pexels_api_key: str = None) -> str:
    """Continue a failed job from what history kept.

    The API keys come from the app with the request: history does not store
    them (T0.18). Without ``pexels_api_key`` B-roll is skipped.
    """
    _reject_if_still_processing(history_id)
    from backend.db import get_history
    hist = get_history(history_id)
    if not hist:
        raise ValueError("Histori pekerjaan tidak ditemukan.")
    hist_meta = hist.get("metadata", {}) or {}
    run_meta = {k: v for k, v in hist_meta.items() if k not in _TRACKING_META_FIELDS}
    run_meta["timings"] = []
    source_video = hist_meta.get("source_video")
    if not source_video and not hist.get("url"):
        raise ValueError("Video sumber atau URL video tidak ditemukan di histori.")

    job_id = str(uuid.uuid4())
    
    hist_provider = hist_meta.get("provider")
    if fallback_provider:
        provider = fallback_provider
    elif hist_provider:
        provider = hist_provider
    else:
        provider = "manual"
    if not api_key and _resume_needs_ai_key(provider, hist_meta):
        raise _missing_key_error(provider)  # before a job exists that could only fail

    active_jobs[job_id] = {
        "id": job_id,
        "url": hist["url"],
        "provider": provider,
        "api_key": api_key or "",
        "custom_base_url": hist_meta.get("custom_base_url") or fallback_custom_base_url or "",
        "custom_model_name": hist_meta.get("custom_model_name") or fallback_custom_model_name or "",
        "whisper_model": hist_meta.get("whisper_model") or fallback_whisper_model or "small",
        "model": hist_meta.get("model") or fallback_model or "",
        "mode": hist_meta.get("mode", "ai"),
        "aspect_ratio": hist_meta.get("aspect_ratio", "9:16"),
        "canvas_config": hist_meta.get("canvas_config"),
        "subtitle_config": hist_meta.get("subtitle_config"),
        "tracking_mode": hist_meta.get("tracking_mode") or "auto",
        "face_tracking_engine": hist_meta.get("face_tracking_engine") or "haar",
        "caption_style": hist_meta.get("caption_style", "standard"),
        "burn_subs": hist_meta.get("burn_subs", True),
        "output_dir": hist_meta.get("output_dir", ""),
        "quality": hist_meta.get("quality", "best"),
        "title": hist_meta.get("title", ""),
        "enable_broll": hist_meta.get("enable_broll", False),
        "enable_hook": hist_meta.get("enable_hook", False),
        "pexels_api_key": pexels_api_key or "",
        "max_clips": hist_meta.get("max_clips", 0),
        "is_gaming_video": hist_meta.get("is_gaming_video", False),
        "status": "QUEUED",
        "resumed_from": history_id,
        "progress": "Melanjutkan pemrosesan...",
        "cancelled": False,
        "clips": hist.get("result_clips", []),
        "failed": 0,
        "error": None,
        "metadata": run_meta
    }
    try:
        from backend.db import save_history
        save_history(job_id, hist["url"], "QUEUED", hist.get("result_clips", []), run_meta)
    except Exception as db_e:
        log_error("jobs.create_resume_job_save_history", db_e)
    _start_job(job_id, _run_resume_job)
    return job_id

@_with_timings
def _run_resume_job(job_id: str):
    import time
    job = active_jobs[job_id]
    job["start_time"] = time.time()
    metadata = job["metadata"]
    try:
        if job["cancelled"]:
            _finalize_job(job_id, "CANCELLED", metadata)
            return

        def is_cancelled():
            return job.get("cancelled", False)

        source_video = _restore_source_video(job, metadata)
        if not source_video or not os.path.exists(source_video):
            if job.get("url") and not job["url"].startswith("local:"):
                ws = get_project_workspace(job.get("title", ""), job.get("output_dir", ""), job_id)
                output_path = os.path.join(ws["source_dir"], "source_video.mp4")
                job["status"] = "DOWNLOADING"
                job["progress"] = "Mengunduh ulang video sumber..."
                log_app(f"[{job_id}] Mengunduh ulang video sumber...")
                try:
                    from backend.db import save_history
                    save_history(job_id, job["url"], "DOWNLOADING", job["clips"], metadata)
                except Exception as db_e:
                    log_error("jobs.resume_downloading_save_history", db_e)
                download_youtube_video(job["url"], output_path, job.get("quality", "best"), is_cancelled=is_cancelled)
                source_video = output_path
                metadata["source_video"] = source_video
                metadata["source_path"] = source_video
            else:
                raise ValueError("Video lokal tidak ditemukan. Silakan proses dari awal.")

        ws = get_project_workspace(job.get("title", ""), job.get("output_dir", ""), job_id)
        subtitle_path = metadata.get("subtitle_path")
        has_subtitle = subtitle_path and os.path.exists(subtitle_path)

        def is_cancelled():
            return job.get("cancelled", False)

        from backend.video_utils import get_video_duration
        dur_secs = get_video_duration(source_video)
        limit = _get_clip_limit(job.get("max_clips", 0), dur_secs)

        highlights = []

        if metadata.get("highlights"):
            highlights = metadata["highlights"]
            log_app(f"[{job_id}] Menggunakan highlight yang tersimpan ({len(highlights)} klip), melanjutkan perenderan...")
        elif job["provider"] in ("manual_ai", "manual"):
            from backend.ai_utils import build_srt_from_segments, generate_manual_prompt
            import json

            # If manual prompt already exists and subtitle is present, resume directly into awaiting manual
            if metadata.get("manual_prompt") and has_subtitle:
                job["status"] = "AWAITING_MANUAL"
                _finalize_job(job_id, "AWAITING_MANUAL", metadata)
                return

            is_karaoke = (job.get("caption_style") == "karaoke")
            predicted_subtitle_path = subtitle_path or os.path.join(ws["subtitles_dir"], "subtitles.words.json" if is_karaoke else "subtitles.srt")

            if has_subtitle and os.path.getsize(subtitle_path) > 0:
                job["progress"] = "Membaca subtitle yang sudah ada..."
                log_app(f"[{job_id}] Membaca subtitle yang sudah ada: {subtitle_path}")
                if subtitle_path.endswith(".json"):
                    with open(subtitle_path, "r", encoding="utf-8") as f:
                        transcript_data = json.load(f)
                    srt_segments = [{"start": s.get("start"), "end": s.get("end"), "text": s.get("text")} for s in transcript_data.get("segments", [])]
                    transcript_text = build_srt_from_segments(srt_segments)
                else:
                    with open(subtitle_path, "r", encoding="utf-8") as f:
                        transcript_text = f.read()
            else:
                from backend.ai_utils import transcribe_with_faster_whisper, extract_audio
                audio_path = os.path.join(ws["source_dir"], "source_audio.mp3")
                job["status"] = "TRANSCRIBING"
                job["progress"] = "Mengekstrak audio..."
                extract_audio(source_video, audio_path, register_proc=lambda p: _register_proc(job, p))

                job["progress"] = "Mentranskripsi audio (Lokal)..."
                transcript = transcribe_with_faster_whisper(audio_path, karaoke=True, is_cancelled=is_cancelled, model_size=job.get("whisper_model", "small"))

                subtitle_path = os.path.join(ws["subtitles_dir"], "subtitles.words.json")
                with open(subtitle_path, "w", encoding="utf-8") as f:
                    json.dump(transcript, f)
                srt_segments = [{"start": s.get("start"), "end": s.get("end"), "text": s.get("text")} for s in transcript.get("segments", [])]
                transcript_text = build_srt_from_segments(srt_segments)
                metadata["subtitle_path"] = subtitle_path

            job["progress"] = "Membuat prompt manual..."
            manual_prompt = generate_manual_prompt(transcript_text, extra_prompt=metadata.get("extra_prompt", ""), limit=limit)
            metadata["manual_prompt"] = manual_prompt
            job["status"] = "AWAITING_MANUAL"

            _finalize_job(job_id, "AWAITING_MANUAL", metadata)
            return
        elif not job.get("api_key") and job["provider"] != "custom":
            raise _missing_key_error(job["provider"])
        elif has_subtitle:
            job["status"] = "TRANSCRIBING"
            log_app(f"[{job_id}] TRANSCRIBING (Resuming)")
            job["progress"] = f"Menganalisis ulang dengan {job['provider']} (Resume)..."

            with open(subtitle_path, "r", encoding="utf-8") as f:
                transcript_text = f.read()

            from backend.ai_utils import get_highlights, OPENAI_COMPAT_PROVIDERS
            if job["provider"].startswith("gemini"):
                from google import genai
                from google.genai import types
                from backend.ai_utils import _with_retry, _reset_genai_client, HIGHLIGHT_GUIDANCE, SOCIAL_PROMPT_TEMPLATE, _get_user_datetime_context, _parse_highlights
                api_key = job["api_key"]
                client_box = [genai.Client(api_key=api_key)]
                model_name = job.get("model")
                with stage("ai_analysis"):
                
                    video_file = _with_retry(
                        lambda: client_box[0].files.upload(file=source_video),
                        attempts=8,
                        is_cancelled=is_cancelled,
                        on_retry=lambda _e: _reset_genai_client(client_box, api_key),
                    )
                    while video_file.state.name == "PROCESSING":
                        if is_cancelled(): raise Exception("Cancelled by user")
                        time.sleep(2)
                        video_file = _with_retry(
                            lambda: client_box[0].files.get(name=video_file.name),
                            attempts=8,
                            is_cancelled=is_cancelled,
                            on_retry=lambda _e: _reset_genai_client(client_box, api_key),
                        )
                
                    prompt = (
                        "Watch this video and read the following accurate transcript. "
                        f"{HIGHLIGHT_GUIDANCE}\n\nFind up to {limit} of the best highlights.\n\n"
                        f"{SOCIAL_PROMPT_TEMPLATE.format(datetime_context=_get_user_datetime_context())}\n\n"
                        f"Transcript:\n{transcript_text}"
                    )
                    response = _with_retry(
                        lambda: client_box[0].models.generate_content(
                            model=model_name,
                            contents=[video_file, prompt],
                            config=types.GenerateContentConfig(response_mime_type="application/json")
                        ),
                        is_cancelled=is_cancelled,
                        on_retry=lambda _e: _reset_genai_client(client_box, api_key),
                    )
                    highlights = _parse_highlights(response.text)
            else:
                base_url = None
                model = "gpt-4o-mini"
                if job["provider"] == "custom":
                    base_url = job.get("custom_base_url")
                    model = job.get("custom_model_name")
                elif job["provider"] in OPENAI_COMPAT_PROVIDERS:
                    cfg = OPENAI_COMPAT_PROVIDERS[job["provider"]]
                    base_url = cfg["base_url"]
                    model = cfg["model"]
                
                effective_key = job["api_key"] or "-" if job["provider"] == "custom" else job["api_key"]
                highlights = get_highlights(transcript_text, effective_key, "", base_url=base_url, model=model, limit=limit)
        else:
            job["status"] = "TRANSCRIBING"
            log_app(f"[{job_id}] TRANSCRIBING (Resuming Extracting)")
            job["progress"] = f"Mengekstrak dan menganalisis dengan {job['provider']} (Resume)..."
            
            is_karaoke = (job.get("caption_style") == "karaoke")
            from backend.ai_utils import process_with_gemini, process_with_openai_compatible, process_with_openai, OPENAI_COMPAT_PROVIDERS

            base, _ = os.path.splitext(source_video)
            predicted_subtitle_path = base + (".words.json" if is_karaoke else ".srt")
            metadata["subtitle_path"] = predicted_subtitle_path

            if job["provider"].startswith("gemini"):
                ai_result = process_with_gemini(source_video, job["api_key"], model_name=job.get("model"), limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p), whisper_model=job.get("whisper_model", "small"))
            elif job["provider"] == "custom" or job["provider"] in OPENAI_COMPAT_PROVIDERS:
                ai_result = process_with_openai_compatible(source_video, job["api_key"], job["provider"], karaoke=is_karaoke, limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p), custom_base_url=job.get("custom_base_url"), custom_model_name=job.get("custom_model_name"), whisper_model=job.get("whisper_model", "small"))
            else:
                ai_result = process_with_openai(source_video, job["api_key"], karaoke=is_karaoke, limit=limit, is_cancelled=is_cancelled, register_proc=lambda p: _register_proc(job, p))
            
            highlights = ai_result.get("highlights", [])
            subtitle_path = ai_result.get("subtitle_path")
            metadata["subtitle_path"] = subtitle_path

        if not highlights:
            raise ValueError("Tidak ada highlight yang ditemukan oleh AI.")

        metadata["highlights"] = highlights
        
        _render_video_clips(job, job_id, metadata, source_video, subtitle_path, is_cancelled, limit)

    except Exception as e:
        if job.get("cancelled", False):
            _finalize_job(job_id, "CANCELLED", metadata)
            return
        log_error(f"JOB RESUME {job_id}", e)
        _record_error(job, e)
        _finalize_job(job_id, "ERROR", metadata)
