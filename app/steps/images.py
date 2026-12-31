"""Images step implementation for Shorts Studio.

Generates vertical images for each scene in a storyboard sequentially,
utilizing prompt composition, content-addressable caching/reuse,
per-image persistence for safety, and detailed telemetry metadata.
"""

from __future__ import annotations

import hashlib
import shutil
import struct
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.orm import object_session

from app.config import settings
from app.operations import ensure_active, report_progress
from app.db import acquire_video_publication_lock
from app.images import (
    BaseImageProvider,
    ImageConfigError,
    ImageContentBlockedError,
    ImageError,
    ImageRateLimitError,
    get_image_provider,
)
from app.models import PipelineJob, Video, VideoStep
from app.steps.prompt_compose import compose_final_prompt, get_shared_place_id
from app.styles import (
    ReferenceMetadata,
    VisualStylePreset,
    canonical_snapshot_hash,
    get_style,
    resolve_visual_style_preset,
    select_scene_references,
)


class PipelineError(Exception):
    """Raised when preconditions or step executions fail."""


CLOSE_UP_SHOTS = {"close-up", "extreme-close-up", "macro"}


def _shows_whole_place(beat: dict[str, Any]) -> bool:
    """A close-up shows too little of a place to guide other shots of it."""
    shot_type = str(beat.get("shot_type") or "").strip().lower().replace("_", "-").replace(" ", "-")
    return shot_type not in CLOSE_UP_SHOTS and beat.get("visual_intent") != "detail_focus"


def _same_place_instruction(position: int) -> str:
    """Tell the image model to copy only the place from the reference image."""
    return (
        f" Reference image {position} shows this same place in another shot of this video. "
        "Keep the same walls, colors, trim, floor, windows and architecture. "
        "Light and shadow may change to suit this moment. "
        "Do not copy its people, objects, camera angle, composition or action."
    )


def hash_reference_images(reference_images: list[bytes] | None) -> str:
    """Return a deterministic 64-char hex SHA-256 hash of ordered reference image bytes.

    Produces '' if reference_images is empty or None.
    Preserves exact reference ordering and image byte contents.
    """
    if not reference_images:
        return ""
    hasher = hashlib.sha256()
    for img_bytes in reference_images:
        if isinstance(img_bytes, (bytes, bytearray)):
            item_hash = hashlib.sha256(img_bytes).hexdigest()
            hasher.update(f"{len(img_bytes)}:{item_hash};".encode("utf-8"))
    return hasher.hexdigest()


def _cached_png_is_usable(path: Path, storage_root: Path) -> bool:
    """Reject path escapes, truncated files, and PNG chunks with invalid CRCs on cache reuse."""
    try:
        root = storage_root.resolve()
        candidate = path.resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file() or candidate.stat().st_size < 57:
            return False
        with candidate.open("rb") as image:
            if image.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            saw_ihdr = saw_idat = saw_iend = False
            while True:
                header = image.read(8)
                if len(header) != 8:
                    return False
                length, kind = struct.unpack(">I4s", header)
                if length > 64 * 1024 * 1024:
                    return False
                chunk = image.read(length)
                crc_raw = image.read(4)
                if len(chunk) != length or len(crc_raw) != 4:
                    return False
                expected_crc = struct.unpack(">I", crc_raw)[0]
                if zlib.crc32(kind + chunk) & 0xFFFFFFFF != expected_crc:
                    return False
                if kind == b"IHDR":
                    if saw_ihdr or length != 13:
                        return False
                    width, height = struct.unpack(">II", chunk[:8])
                    if width <= 0 or height <= 0:
                        return False
                    saw_ihdr = True
                elif kind == b"IDAT":
                    saw_idat = True
                elif kind == b"IEND":
                    if length != 0:
                        return False
                    saw_iend = True
                    return saw_ihdr and saw_idat
    except (OSError, ValueError, struct.error):
        return False


def compute_image_cache_key(
    prompt: str,
    provider_name: str,
    model: str,
    size: str,
    quality: str,
    visual_style_id: str | None = None,
    visual_style_version: int | None = None,
    visual_style_snapshot: dict[str, Any] | None = None,
    reference_images: list[bytes] | None = None,
) -> str:
    """Compute the authoritative 64-char hex SHA-256 image cache key.

    Accounts for all 9 canonical dimensions:
    1. Composed prompt text
    2. Visual style ID
    3. Visual style version
    4. Stable canonical hash of frozen style snapshot
    5. Provider name
    6. Provider model
    7. Image size
    8. Image quality
    9. Content hash of ordered selected reference images
    """
    prompt_clean = prompt.strip() if prompt else ""
    snap_hash = canonical_snapshot_hash(visual_style_snapshot)
    ref_hash = hash_reference_images(reference_images)
    style_id_str = str(visual_style_id or "")
    style_ver_str = str(visual_style_version if visual_style_version is not None else "")
    prov_name_str = str(provider_name or "")
    model_str = str(model or "")
    size_str = str(size or "")
    qual_str = str(quality or "")

    payload = (
        f"prompt={prompt_clean}|"
        f"style_id={style_id_str}|"
        f"style_ver={style_ver_str}|"
        f"snap_hash={snap_hash}|"
        f"provider={prov_name_str}|"
        f"model={model_str}|"
        f"size={size_str}|"
        f"quality={qual_str}|"
        f"ref_hash={ref_hash}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_output_payload(
    items: list[dict[str, Any]],
    warnings: list[str],
    provider: BaseImageProvider,
    total_scenes: int,
    is_complete: bool = False,
    planned_est_cost: float | None = None,
    planned_unique_images: int | None = None,
    generation_attempts: int = 0,
    visual_style_id: str | None = None,
    visual_style_version: int | None = None,
    visual_style_snapshot_hash: str | None = None,
    execution_id: str | None = None,
    job_id: str | None = None,
    lease_token: str | None = None,
) -> dict[str, Any]:
    """Construct the standardized output payload for the images step."""
    generated_count = sum(1 for it in items if it.get("status") == "ok" and not it.get("reused"))
    reused_count = sum(1 for it in items if it.get("status") == "ok" and it.get("reused"))
    failed_count = sum(1 for it in items if it.get("status") == "failed")

    # Sum estimated cost for newly generated images if configured
    cost_sum = 0.0
    has_cost = False
    for it in items:
        if it.get("status") == "ok" and not it.get("reused") and it.get("est_cost_usd") is not None:
            cost_sum += float(it["est_cost_usd"])
            has_cost = True
    total_cost = round(cost_sum, 4) if has_cost else (round(planned_est_cost, 4) if planned_est_cost is not None else None)

    # Sum token metrics if returned by the provider
    has_tokens = False
    in_tokens_sum = 0
    out_tokens_sum = 0
    tot_tokens_sum = 0
    for it in items:
        if it.get("input_tokens") is not None:
            has_tokens = True
            in_tokens_sum += it.get("input_tokens") or 0
            out_tokens_sum += it.get("output_tokens") or 0
            tot_tokens_sum += it.get("total_tokens") or 0

    total_latency = round(sum(float(it.get("latency_seconds", 0.0)) for it in items), 4)

    payload: dict[str, Any] = {
        "images": {
            "items": [dict(it) for it in items],
            "complete": is_complete,
        },
        "warnings": list(warnings),
        "meta": {
            "provider": provider.provider_name,
            "model": provider.model,
            "task": "images",
            "images_total": planned_unique_images if planned_unique_images is not None else total_scenes,
            "images_generated": generated_count,
            "images_reused": reused_count,
            "images_failed": failed_count,
            "est_cost_usd": total_cost,
            "planned_est_cost_usd": round(planned_est_cost, 4) if planned_est_cost is not None else None,
            "planned_unique_images": planned_unique_images if planned_unique_images is not None else total_scenes,
            "generation_attempts": generation_attempts,
            "input_tokens": in_tokens_sum if has_tokens else None,
            "output_tokens": out_tokens_sum if has_tokens else None,
            "total_tokens": tot_tokens_sum if has_tokens else None,
            "latency_seconds": total_latency,
            "visual_style_id": visual_style_id,
            "visual_style_version": visual_style_version,
            "visual_style_snapshot_hash": visual_style_snapshot_hash,
            "execution_id": execution_id,
            "job_id": str(job_id) if job_id else None,
            "lease_token": str(lease_token) if lease_token else None,
        },
    }

    if provider.provider_name == "mock":
        payload["mock"] = True
        payload["meta"]["mock"] = True

    return payload


def _is_image_step_stale(
    step: VideoStep | None,
    initial_snapshot_hash: str | None = None,
    initial_style_id: str | None = None,
    execution_id: str | None = None,
    job_id: uuid.UUID | str | None = None,
    lease_token: uuid.UUID | str | None = None,
) -> bool:
    """Check if the image generation step has become stale or superseded concurrently."""
    if step is None:
        return False
    if getattr(step, "status", None) == "stale":
        return True

    if job_id is None and hasattr(step, "_job_id"):
        job_id = getattr(step, "_job_id")
    if lease_token is None and hasattr(step, "_lease_token"):
        lease_token = getattr(step, "_lease_token")

    sess = None
    try:
        sess = object_session(step)
    except Exception:
        sess = None

    if sess is not None:
        try:
            vid = sess.get(Video, step.video_id)
            if vid is not None:
                curr_hash = canonical_snapshot_hash(getattr(vid, "visual_style_snapshot", None))
                curr_id = getattr(vid, "visual_style_id", None)
                if (initial_snapshot_hash is not None and curr_hash != initial_snapshot_hash) or (
                    initial_style_id is not None and curr_id != initial_style_id
                ):
                    return True

            curr_step = sess.get(VideoStep, step.id) if hasattr(step, "id") else None
            if curr_step:
                try:
                    sess.refresh(curr_step)
                except Exception:
                    pass
                if isinstance(curr_step.output, dict):
                    curr_meta = curr_step.output.get("meta", {})
                    curr_exec = curr_meta.get("execution_id")
                    if execution_id is not None and curr_exec is not None and curr_exec != str(execution_id):
                        return True
                    curr_lease = curr_meta.get("lease_token")
                    if lease_token is not None and curr_lease is not None and str(curr_lease) != str(lease_token):
                        return True
                    curr_job_id = curr_meta.get("job_id")
                    if job_id is not None and curr_job_id is not None and str(curr_job_id) != str(job_id):
                        return True

            # If job_id is tracked, verify job is still running and lease has not been revoked
            if job_id is not None:
                parsed_id = uuid.UUID(str(job_id)) if isinstance(job_id, str) else job_id
                job = sess.get(PipelineJob, parsed_id)
                if job is not None:
                    if job.status != "running":
                        return True
                    if lease_token is not None and str(job.lease_token) != str(lease_token):
                        return True
                    now = datetime.now(timezone.utc)
                    if job.lease_expires_at is not None:
                        exp = job.lease_expires_at
                        if exp.tzinfo is None:
                            exp = exp.replace(tzinfo=timezone.utc)
                        if exp <= now:
                            return True
        except Exception:
            pass

    if isinstance(getattr(step, "output", None), dict):
        meta = step.output.get("meta", {})
        existing_hash = meta.get("visual_style_snapshot_hash")
        if existing_hash is not None and initial_snapshot_hash is not None and existing_hash != initial_snapshot_hash:
            return True
        existing_exec = meta.get("execution_id")
        if execution_id is not None and existing_exec is not None and existing_exec != str(execution_id):
            return True
        existing_lease = meta.get("lease_token")
        if lease_token is not None and existing_lease is not None and str(existing_lease) != str(lease_token):
            return True
        existing_job = meta.get("job_id")
        if job_id is not None and existing_job is not None and str(existing_job) != str(job_id):
            return True
    return False


def _promote_image_bytes(
    dest_path: Path,
    image_bytes: bytes,
    step: VideoStep | None,
    initial_snapshot_hash: str | None = None,
    initial_style_id: str | None = None,
    execution_id: str | None = None,
    job_id: uuid.UUID | str | None = None,
    lease_token: uuid.UUID | str | None = None,
    _pre_promote_hook: Any | None = None,
) -> bool:
    """Atomically write and promote generated image bytes under database publication lock."""
    ensure_active()
    if _is_image_step_stale(step, initial_snapshot_hash, initial_style_id, execution_id, job_id, lease_token):
        return False
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / f"tmp_{uuid.uuid4().hex[:8]}.png"
    tmp_path.write_bytes(image_bytes)

    if _pre_promote_hook is not None:
        _pre_promote_hook()

    sess = None
    try:
        sess = object_session(step) if step is not None else None
    except Exception:
        sess = None

    if sess is not None:
        try:
            # 1. Lock ordering: Acquire Video publication lock FIRST
            locked_vid = acquire_video_publication_lock(sess, step.video_id)
            if locked_vid is None:
                tmp_path.unlink(missing_ok=True)
                return False

            # 2. Check staleness and lease ownership while holding lock
            if _is_image_step_stale(step, initial_snapshot_hash, initial_style_id, execution_id, job_id, lease_token):
                tmp_path.unlink(missing_ok=True)
                return False

            # 3. Promote staged generation file atomically under lock
            import os
            ensure_active()
            os.replace(str(tmp_path), str(dest_path))
            return True
        except Exception:
            tmp_path.unlink(missing_ok=True)
            return False

    # Standalone/unattached execution without database session
    if _is_image_step_stale(step, initial_snapshot_hash, initial_style_id, execution_id, job_id, lease_token):
        tmp_path.unlink(missing_ok=True)
        return False
    import os
    os.replace(str(tmp_path), str(dest_path))
    return True


def _persist_partial(
    step: VideoStep | None,
    payload: dict[str, Any],
    initial_snapshot_hash: str | None = None,
    initial_style_id: str | None = None,
    execution_id: str | None = None,
    job_id: uuid.UUID | str | None = None,
    lease_token: uuid.UUID | str | None = None,
) -> None:
    """Save progress after each image without changing step status.
    Aborts save if step has been marked stale, visual style has changed, or execution superseded.
    """
    ensure_active()
    if step is None or _is_image_step_stale(step, initial_snapshot_hash, initial_style_id, execution_id, job_id, lease_token):
        return

    sess = None
    try:
        sess = object_session(step)
    except Exception:
        sess = None

    if sess is not None:
        try:
            locked_vid = acquire_video_publication_lock(sess, step.video_id)
            if locked_vid is None:
                return

            if _is_image_step_stale(step, initial_snapshot_hash, initial_style_id, execution_id, job_id, lease_token):
                return

            curr_step = next((s for s in (locked_vid.steps or []) if s.name == "images"), None)
            if curr_step is not None:
                curr_step.output = dict(payload)
            step.output = dict(payload)
            sess.commit()
            return
        except Exception:
            sess.rollback()
            return

    if getattr(step, "status", None) == "stale":
        return

    # Check unattached step output for style / execution mismatch
    if isinstance(getattr(step, "output", None), dict):
        meta = step.output.get("meta", {})
        existing_hash = meta.get("visual_style_snapshot_hash")
        if existing_hash is not None and initial_snapshot_hash is not None and existing_hash != initial_snapshot_hash:
            return
        existing_exec = meta.get("execution_id")
        if execution_id is not None and existing_exec is not None and existing_exec != str(execution_id):
            return
        existing_lease = meta.get("lease_token")
        if lease_token is not None and existing_lease is not None and str(existing_lease) != str(lease_token):
            return

    step.output = dict(payload)


def _claim_step_ownership(
    step: VideoStep | None,
    payload: dict[str, Any],
    initial_snapshot_hash: str | None = None,
    initial_style_id: str | None = None,
    execution_id: str | None = None,
    job_id: uuid.UUID | str | None = None,
    lease_token: uuid.UUID | str | None = None,
) -> bool:
    """Durably record this execution as the current owner of the image step before generation starts.
    Verifies that the step is not stale due to visual style change, validates queue lease ownership,
    establishes the new execution identity, and commits to the database under lock so concurrent or older
    executions are immediately invalidated.
    """
    if step is None:
        return False
    if getattr(step, "status", None) == "stale":
        return False

    if job_id is None and hasattr(step, "_job_id"):
        job_id = getattr(step, "_job_id")
    if lease_token is None and hasattr(step, "_lease_token"):
        lease_token = getattr(step, "_lease_token")

    sess = None
    try:
        sess = object_session(step)
    except Exception:
        sess = None

    if sess is not None:
        try:
            # 1. Consistent lock ordering: Acquire Video publication lock FIRST
            locked_vid = acquire_video_publication_lock(sess, step.video_id)
            if locked_vid is None:
                return False

            # Verify visual style hasn't changed
            curr_hash = canonical_snapshot_hash(getattr(locked_vid, "visual_style_snapshot", None))
            curr_id = getattr(locked_vid, "visual_style_id", None)
            if (initial_snapshot_hash is not None and curr_hash != initial_snapshot_hash) or (
                initial_style_id is not None and curr_id != initial_style_id
            ):
                return False

            curr_step = next((s for s in (locked_vid.steps or []) if s.name == "images"), None)
            if curr_step is None or getattr(curr_step, "status", None) == "stale":
                return False

            # 2. Acquire PipelineJob lock SECOND and validate lease
            parsed_job_id = None
            if job_id is not None:
                parsed_job_id = uuid.UUID(str(job_id)) if isinstance(job_id, str) else job_id

            if parsed_job_id is not None:
                job = sess.scalar(
                    select(PipelineJob)
                    .where(PipelineJob.id == parsed_job_id)
                    .with_for_update()
                )
                if not job:
                    return False
                if job.status != "running":
                    return False
                if lease_token is not None and str(job.lease_token) != str(lease_token):
                    return False
                now = datetime.now(timezone.utc)
                if job.lease_expires_at is not None:
                    lease_exp = job.lease_expires_at
                    if lease_exp.tzinfo is None:
                        lease_exp = lease_exp.replace(tzinfo=timezone.utc)
                    if lease_exp < now:
                        return False
                # Reject if a newer job exists
                newer_job = sess.scalar(
                    select(PipelineJob).where(
                        PipelineJob.video_id == step.video_id,
                        PipelineJob.step_name == "images",
                        PipelineJob.id != job.id,
                        PipelineJob.scheduled_at >= job.scheduled_at,
                        PipelineJob.status.in_(["queued", "running", "completed"]),
                    )
                )
                if newer_job is not None:
                    return False
            else:
                # If job_id not explicitly provided, check if there is an active running job
                active_job = sess.scalar(
                    select(PipelineJob).where(
                        PipelineJob.video_id == step.video_id,
                        PipelineJob.step_name == "images",
                        PipelineJob.status == "running",
                    ).with_for_update()
                )
                if active_job is not None and lease_token is not None:
                    if str(active_job.lease_token) != str(lease_token):
                        return False

            # Check if existing step.output already has a claim from a newer/different job or execution
            if isinstance(curr_step.output, dict):
                existing_meta = curr_step.output.get("meta", {})
                existing_job = existing_meta.get("job_id")
                existing_lease = existing_meta.get("lease_token")
                existing_exec = existing_meta.get("execution_id")

                if parsed_job_id is not None and existing_job is not None and str(existing_job) != str(parsed_job_id):
                    # Check if the existing job is newer or currently holding an active lease
                    existing_job_row = sess.get(PipelineJob, uuid.UUID(str(existing_job)))
                    if existing_job_row is not None and parsed_job_id is not None:
                        current_job_row = sess.get(PipelineJob, parsed_job_id)
                        if existing_job_row and current_job_row:
                            if existing_job_row.scheduled_at > current_job_row.scheduled_at:
                                return False
                            # If existing job is still running and its lease is still unexpired:
                            now = datetime.now(timezone.utc)
                            exp = existing_job_row.lease_expires_at
                            if exp and exp.tzinfo is None:
                                exp = exp.replace(tzinfo=timezone.utc)
                            if existing_job_row.status == "running" and exp and exp > now:
                                return False

                elif lease_token is not None and existing_lease is not None and str(existing_lease) != str(lease_token):
                    # For executions without job_id (e.g. manual/direct), reject if another lease was stamped
                    if parsed_job_id is None:
                        return False

            # Stamp metadata into payload
            payload_to_save = dict(payload)
            if "meta" not in payload_to_save or not isinstance(payload_to_save["meta"], dict):
                payload_to_save["meta"] = {}
            payload_meta = dict(payload_to_save["meta"])
            if execution_id:
                payload_meta["execution_id"] = str(execution_id)
            if job_id:
                payload_meta["job_id"] = str(job_id)
            if lease_token:
                payload_meta["lease_token"] = str(lease_token)
            payload_to_save["meta"] = payload_meta

            curr_step.output = payload_to_save
            step.output = payload_to_save
            sess.commit()
            return True
        except Exception:
            sess.rollback()
            return False

    # Standalone/unattached execution
    payload_to_save = dict(payload)
    if "meta" not in payload_to_save or not isinstance(payload_to_save["meta"], dict):
        payload_to_save["meta"] = {}
    payload_meta = dict(payload_to_save["meta"])
    if execution_id:
        payload_meta["execution_id"] = str(execution_id)
    if job_id:
        payload_meta["job_id"] = str(job_id)
    if lease_token:
        payload_meta["lease_token"] = str(lease_token)
    payload_to_save["meta"] = payload_meta
    step.output = payload_to_save
    return True



def generate_images_step(
    video: Video,
    prev: dict[str, Any],
    step: VideoStep | None,
    image_provider: BaseImageProvider | None = None,
) -> dict[str, Any]:
    """Execute the images step for a video.

    Args:
        video: Video ORM model instance.
        prev: Dictionary containing outputs of preceding pipeline steps.
        step: Current VideoStep instance (for progress persistence).
        image_provider: Optional provider override (e.g. for testing).
    """
    # 1. Validate storyboard input
    sb_outer = prev.get("storyboard")
    if not sb_outer or not isinstance(sb_outer, dict):
        raise PipelineError("Storyboard step must be completed before generating images")

    # Support both wrapped {"storyboard": {...}} and raw {...} formats
    sb = sb_outer.get("storyboard") if isinstance(sb_outer.get("storyboard"), dict) else sb_outer

    scenes = sb.get("scenes") if isinstance(sb, dict) else None
    if not scenes or not isinstance(scenes, list) or len(scenes) == 0:
        raise PipelineError("Storyboard step must be completed before generating images and contain scenes")

    # 2. Maximum scenes guard
    if len(scenes) > settings.image_max_per_video:
        raise PipelineError(
            f"Video contains {len(scenes)} scenes, exceeding the maximum allowed ({settings.image_max_per_video})"
        )

    # 3. Check for ignored user revision prompt on this step
    warnings: list[str] = []
    if step and step.user_prompt:
        warnings.append("Instructions are not used by the images step. Edit the storyboard prompt instead.")

    # 4. Resolve provider, size, quality
    provider = image_provider or get_image_provider()
    size = settings.openai_image_size or "1024x1536"
    quality = settings.openai_image_quality or "low"

    # 5. Extract style and anchor for prompt composition
    visual_style = sb.get("visual_style")
    subject_anchor = sb.get("subject_anchor")
    environment_anchor = sb.get("environment_anchor")
    video_topic = getattr(video, "topic", None)
    video_title = getattr(video, "title", None)

    # Detect whether this storyboard is connected to a Video Bible.
    is_connected_storyboard = bool(
        (isinstance(sb, dict) and sb.get("video_bible"))
        or (isinstance(prev, dict) and prev.get("video_bible"))
    )

    # Resolve active visual preset (fail-closed on invalid snapshot, unknown ID, or version mismatch)
    active_preset = resolve_visual_style_preset(
        snapshot=getattr(video, "visual_style_snapshot", None),
        style_id=getattr(video, "visual_style_id", None),
        style_version=getattr(video, "visual_style_version", None),
    )

    initial_style_id = active_preset.id if active_preset else getattr(video, "visual_style_id", None)
    initial_style_version = (
        active_preset.version if active_preset else getattr(video, "visual_style_version", None)
    )
    initial_snapshot_dict = getattr(video, "visual_style_snapshot", None) or (
        active_preset.model_dump() if active_preset else None
    )
    initial_snapshot_hash = canonical_snapshot_hash(initial_snapshot_dict)

    # 6. Prepare filesystem storage directory
    storage_root = Path(settings.storage_dir)
    images_dir = storage_root / str(video.id) / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    # Collect available reference assets from Video Bible and active preset
    available_references: list[ReferenceMetadata] = []
    vb_source = prev.get("video_bible") or (sb.get("video_bible") if isinstance(sb, dict) else None)
    if isinstance(vb_source, dict):
        raw_refs = vb_source.get("reference_assets") or []
        for r in raw_refs:
            try:
                available_references.append(ReferenceMetadata.normalize(r))
            except Exception:
                pass
    elif hasattr(vb_source, "reference_assets") and getattr(vb_source, "reference_assets"):
        for r in vb_source.reference_assets:
            try:
                available_references.append(ReferenceMetadata.normalize(r))
            except Exception:
                pass

    if active_preset and active_preset.assets:
        if active_preset.assets.style_benchmark:
            available_references.append(
                ReferenceMetadata(
                    entity_id="style_benchmark",
                    role="style",
                    asset_path=active_preset.assets.style_benchmark,
                    visual_style_id=active_preset.id,
                    style_version=active_preset.version,
                    description="Preset global style benchmark",
                )
            )
        if active_preset.assets.anatomy_reference:
            available_references.append(
                ReferenceMetadata(
                    entity_id="anatomy_benchmark",
                    role="style",
                    asset_path=active_preset.assets.anatomy_reference,
                    visual_style_id=active_preset.id,
                    style_version=active_preset.version,
                    description="Preset character anatomy turnaround",
                )
            )
        if active_preset.assets.environment_reference:
            available_references.append(
                ReferenceMetadata(
                    entity_id="environment_benchmark",
                    role="style",
                    asset_path=active_preset.assets.environment_reference,
                    visual_style_id=active_preset.id,
                    style_version=active_preset.version,
                    description="Preset environment perspective benchmark",
                )
            )

        if (
            active_preset.capabilities.supports_reference_images
            and active_preset.assets.style_benchmark
            and not (storage_root / active_preset.assets.style_benchmark).is_file()
        ):
            warnings.append(
                "This style's sample picture is missing, so the drawing style may change a little between images."
            )

    def _select_and_load_references(
        target_ctx: dict[str, Any],
        extra_references: list[ReferenceMetadata] | None = None,
    ) -> tuple[list[bytes], dict[str, Any] | None, list[str]]:
        if not active_preset or not active_preset.capabilities.supports_reference_images:
            return [], None, []
        sel_result = select_scene_references(
            scene=target_ctx,
            preset=active_preset,
            available_references=[*available_references, *(extra_references or [])],
            check_file_exists=True,
            storage_root=storage_root,
        )
        loaded_bytes: list[bytes] = []
        selected_paths: list[str] = []
        for sel in sel_result.selected_references:
            p = Path(sel.asset_path)
            if not p.is_absolute():
                p = storage_root / p
            if p.is_file():
                try:
                    loaded_bytes.append(p.read_bytes())
                    selected_paths.append(sel.asset_path)
                except Exception:
                    pass
        return loaded_bytes, sel_result.model_dump(), selected_paths

    # 7. Map previously generated items in this step for potential reuse
    existing_items = (
        step.output.get("images", {}).get("items", [])
        if step and isinstance(step.output, dict) and isinstance(step.output.get("images"), dict)
        else []
    )
    existing_by_scene: dict[int, dict[str, Any]] = {
        it["index"]: it for it in existing_items if isinstance(it, dict) and "index" in it
    }

    items: list[dict[str, Any]] = []

    # Beats that show the same place share one look: the first finished picture of a place
    # is shown to the image model for the other beats set there.
    can_share_places = bool(
        active_preset
        and active_preset.capabilities.supports_reference_images
        and provider.accepts_reference_images
    )
    bible = vb_source.get("video_bible", vb_source) if isinstance(vb_source, dict) else vb_source
    place_beats: dict[str, list[dict[str, Any]]] = {}
    place_by_beat: dict[str, str] = {}
    if can_share_places and bible:
        for sc in scenes:
            for b in sc.get("visual_beats") or []:
                if not isinstance(b, dict) or not b.get("id"):
                    continue
                place_id = get_shared_place_id({**sc, **b}, bible)
                if place_id:
                    place_by_beat[str(b["id"])] = place_id
                    if _shows_whole_place(b) and b.get("image_strategy", "new_image") == "new_image":
                        place_beats.setdefault(place_id, []).append(b)

    def _beat_cache_key(prompt: str, reference_images: list[bytes]) -> str:
        return compute_image_cache_key(
            prompt=prompt,
            provider_name=provider.provider_name,
            model=provider.model,
            size=size,
            quality=quality,
            visual_style_id=initial_style_id,
            visual_style_version=initial_style_version,
            visual_style_snapshot=initial_snapshot_dict,
            reference_images=reference_images,
        )

    def _find_place_reference(beat_id: str) -> ReferenceMetadata | None:
        """Find a finished picture of this beat's place: one from this run, else one kept from the last run."""
        place_id = place_by_beat.get(beat_id)
        if not place_id:
            return None
        candidates = [b for b in place_beats.get(place_id, []) if str(b["id"]) != beat_id]
        done = {it["beat_id"]: it for it in items if it.get("status") == "ok" and it.get("file")}
        source = next((done[str(b["id"])] for b in candidates if str(b["id"]) in done), None)
        if source is None:
            kept = {
                it.get("beat_id") or it.get("id"): it
                for it in existing_items
                if isinstance(it, dict) and it.get("status") == "ok" and it.get("file")
            }
            for b in candidates:
                item = kept.get(str(b["id"]))
                # Only a picture that this run will keep; an outdated one may show an old look.
                if (
                    item
                    and b.get("final_prompt")
                    and item.get("prompt_hash") == _beat_cache_key(b["final_prompt"], _select_and_load_references(b)[0])
                    and _cached_png_is_usable(storage_root / item["file"], storage_root)
                ):
                    source = item
                    break
        if source is None:
            return None
        return ReferenceMetadata(
            entity_id=place_id,
            role="style_specific",
            asset_path=source["file"],
            visual_style_id=active_preset.id,
            style_version=active_preset.version,
            description="Earlier picture of the same place in this video",
        )

    # 8. Pre-flight budget check: verify estimated cost against configurable budget
    script_step = prev.get("script")
    script_data = script_step.get("script") if isinstance(script_step, dict) else None
    script_narration = script_data.get("narration") if isinstance(script_data, dict) else None
    if script_narration:
        from app.steps.storyboard import validate_storyboard_narrative_and_beats
        validate_storyboard_narrative_and_beats(scenes, script_narration)

    unique_image_keys: set[str] = set()
    for sc in scenes:
        sc_idx = str(sc.get("index", ""))
        beats = sc.get("visual_beats") or []
        if not beats or not isinstance(beats, list):
            raise PipelineError(f"Scene {sc_idx} has missing or empty visual_beats array.")
        for b_idx, b in enumerate(beats, start=1):
            if not isinstance(b, dict):
                raise PipelineError(f"Scene {sc_idx} beat {b_idx} is malformed (expected dict).")
            b_id = str(b.get("id") or "").strip()
            if not b_id:
                raise PipelineError(f"Scene {sc_idx} beat {b_idx} is missing required 'id'.")
            b_strat = b.get("image_strategy", "new_image")
            b_source = b.get("source_image_id")
            if b_strat == "new_image" or not b_source:
                beat_key = b_id or f"beat_{sc_idx}_{b.get('order', 1)}"
                unique_image_keys.add(str(beat_key))
            else:
                unique_image_keys.add(str(b_source).strip())

    unit_cost = (
        provider.est_cost_usd
        if provider.est_cost_usd is not None
        else getattr(settings, "openai_image_est_cost_usd", None) or 0.04
    )
    planned_est_cost = round(len(unique_image_keys) * unit_cost, 4)

    # Hard safety ceiling check (initial generous limit: 50 unique images per video)
    max_unique_ceiling = getattr(settings, "image_max_unique_per_video", 50)
    if len(unique_image_keys) > max_unique_ceiling:
        raise PipelineError(
            f"Video requires {len(unique_image_keys)} unique images, exceeding the hard safety ceiling of {max_unique_ceiling} unique images per video."
        )

    # Informational cost guidance: ordinary monetary budget does not block generation
    channel = getattr(video, "channel", None)
    channel_settings = getattr(channel, "settings", {}) or {}
    budget_limit = channel_settings.get("image_budget_usd") if isinstance(channel_settings, dict) else None
    if budget_limit is None:
        budget_limit = getattr(settings, "image_budget_usd", 0.50)

    if budget_limit is not None and planned_est_cost > float(budget_limit):
        warnings.append(
            f"Estimated image generation cost (${planned_est_cost:.2f} for {len(unique_image_keys)} unique images) "
            f"exceeds standard budget guideline (${float(budget_limit):.2f}). Proceeding under safety ceiling ({max_unique_ceiling} unique images)."
        )

    # Generation attempts tracking against retry safety limit
    max_attempts = getattr(settings, "image_max_generation_attempts", 75)
    generation_attempts = 0
    progress_total = sum(
        len(scene.get("visual_beats") or [])
        for scene in scenes
        if isinstance(scene, dict)
    )

    execution_id = getattr(step, "_execution_id", None) or uuid.uuid4().hex[:12]
    if step is not None:
        setattr(step, "_execution_id", execution_id)
    job_id = getattr(step, "_job_id", None)
    lease_token = getattr(step, "_lease_token", None)

    def _make_payload(complete: bool = False) -> dict[str, Any]:
        return _build_output_payload(
            items=items,
            warnings=warnings,
            provider=provider,
            total_scenes=len(scenes),
            is_complete=complete,
            planned_est_cost=planned_est_cost,
            planned_unique_images=len(unique_image_keys),
            generation_attempts=generation_attempts,
            visual_style_id=initial_style_id,
            visual_style_version=initial_style_version,
            visual_style_snapshot_hash=initial_snapshot_hash,
            execution_id=execution_id,
            job_id=str(job_id) if job_id else None,
            lease_token=str(lease_token) if lease_token else None,
        )

    def _persist(complete: bool = False) -> None:
        if items and progress_total:
            report_progress(
                "images.process_beats",
                len(items),
                progress_total,
                label="image beats completed",
                force=complete,
            )
        _persist_partial(
            step=step,
            payload=_make_payload(complete=complete),
            initial_snapshot_hash=initial_snapshot_hash,
            initial_style_id=initial_style_id,
            execution_id=execution_id,
            job_id=job_id,
            lease_token=lease_token,
        )

    # Durably claim ownership before generation commences
    claimed = _claim_step_ownership(
        step=step,
        payload=_make_payload(complete=False),
        initial_snapshot_hash=initial_snapshot_hash,
        initial_style_id=initial_style_id,
        execution_id=execution_id,
        job_id=job_id,
        lease_token=lease_token,
    )
    if not claimed and step is not None:
        if getattr(step, "status", None) == "stale":
            raise PipelineError(f"Step '{step.name}' became stale due to concurrent visual style change.")
        raise PipelineError(f"Step '{step.name}' execution was superseded or lease expired.")

    # 9. Sequential generation loop across scenes and visual beats
    report_progress(
        "images.process_beats",
        0,
        progress_total,
        label="image beats completed",
        force=True,
    )
    for idx, scene in enumerate(scenes):
        scene_idx = int(scene.get("index", idx + 1))
        prev_scene = scenes[idx - 1] if idx > 0 else None
        next_scene = scenes[idx + 1] if idx + 1 < len(scenes) else None
        beats = scene.get("visual_beats") or []
        if not beats:
            raise PipelineError(f"Scene {scene_idx} has missing or empty visual_beats array.")

        for b_idx, beat in enumerate(beats, start=1):
            b_id = str(beat.get("id") or f"beat_{scene_idx}_{b_idx}")
            b_strat = beat.get("image_strategy", "new_image")
            b_source = beat.get("source_image_id") or (scene.get("source_image_id") if b_idx == 1 else None)

            # Check explicit cross-scene / cross-beat image reuse criteria
            if b_strat != "new_image" and b_source and str(b_source).strip() != str(scene_idx) and str(b_source).strip() != b_id:
                sid_str = str(b_source).strip()
                ref_item = next(
                    (
                        it for it in items
                        if (str(it.get("index")) == sid_str or str(it.get("id")) == sid_str or str(it.get("beat_id")) == sid_str)
                        and it.get("status") == "ok"
                        and it.get("file")
                    ),
                    None,
                )
                if ref_item:
                    items.append(
                        {
                            "index": scene_idx,
                            "id": b_id,
                            "beat_id": b_id,
                            "order": b_idx,
                            "status": "ok",
                            "file": ref_item["file"],
                            "prompt": ref_item["prompt"],
                            "prompt_hash": ref_item["prompt_hash"],
                            "reused": True,
                            "source_image_id": sid_str,
                            "model": ref_item.get("model", provider.model),
                            "size": ref_item.get("size", size),
                            "quality": ref_item.get("quality", quality),
                            "latency_seconds": 0.0,
                            "est_cost_usd": 0.0,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "total_tokens": 0,
                            "error": None,
                        }
                    )
                    _persist(complete=False)
                    continue
                else:
                    raise PipelineError(f"Explicitly referenced image '{sid_str}' for beat '{b_id}' was not found.")

            # Consume precomposed final_prompt: beat final_prompt -> scene final_prompt -> legacy fallback
            prompt_text = (
                beat.get("final_prompt")
                or (scene.get("final_prompt") if b_idx == 1 else None)
            )

            if not prompt_text or not str(prompt_text).strip():
                if is_connected_storyboard:
                    raise PipelineError(
                        f"Missing required final_prompt for beat '{b_id}' in connected storyboard."
                    )
                # Legacy fallback for older 6-step videos without precomposed prompts
                beat_ctx = {
                    **scene,
                    "image_prompt": beat.get("visual_description") or beat.get("image_prompt") or scene.get("image_prompt", ""),
                    "shot_type": beat.get("shot_type") or scene.get("shot_type"),
                    "camera_angle": beat.get("camera_angle") or scene.get("camera_angle"),
                    "focal_point": beat.get("focal_point") or scene.get("focal_point"),
                    "visual_technique": beat.get("visual_technique") or scene.get("visual_technique"),
                    "visual_intent": beat.get("visual_intent") or scene.get("visual_intent"),
                }
                prompt_text = compose_final_prompt(
                    scene=beat_ctx,
                    subject_anchor=subject_anchor,
                    visual_style=visual_style,
                    environment_anchor=environment_anchor,
                    video_topic=video_topic,
                    video_title=video_title,
                    prev_scene=prev_scene if b_idx == 1 else None,
                    next_scene=next_scene if b_idx == len(beats) else None,
                )

            # Select references for this beat BEFORE computing cache key
            ref_bytes, ref_diag, ref_paths = _select_and_load_references(beat)

            # Full SHA256 image cache key over all 9 canonical dimensions
            # The shared place picture is left out on purpose, so changing or editing one
            # picture never forces paid regeneration of the others set in the same place.
            full_hash = _beat_cache_key(prompt_text, ref_bytes)
            hash8 = full_hash[:8]

            gen_filename = f"scene_{scene_idx:02d}_beat_{b_idx:02d}_{hash8}_{execution_id[:8]}_{uuid.uuid4().hex[:8]}.png"
            gen_rel_path = f"{video.id}/images/generations/{gen_filename}"
            gen_abs_path = storage_root / gen_rel_path

            # Check SHA256 reuse for this beat: authoritative file must exist on disk
            prev_it = next(
                (
                    it
                    for it in existing_items
                    if (
                        it.get("id") == b_id
                        or it.get("beat_id") == b_id
                        or (b_idx == 1 and it.get("index") == scene_idx and it.get("order", 1) == 1)
                    )
                    and it.get("prompt_hash") == full_hash
                    and it.get("file")
                    and _cached_png_is_usable(storage_root / it["file"], storage_root)
                ),
                None,
            )

            if prev_it:
                items.append(
                    {
                        "index": scene_idx,
                        "id": b_id,
                        "beat_id": b_id,
                        "order": b_idx,
                        "status": "ok",
                        "file": prev_it["file"],
                        "prompt": prompt_text,
                        "prompt_hash": full_hash,
                        "reused": True,
                        "model": prev_it.get("model", provider.model),
                        "size": prev_it.get("size", size),
                        "quality": prev_it.get("quality", quality),
                        "latency_seconds": float(prev_it.get("latency_seconds", 0.0)),
                        "est_cost_usd": prev_it.get("est_cost_usd"),
                        "input_tokens": prev_it.get("input_tokens"),
                        "output_tokens": prev_it.get("output_tokens"),
                        "total_tokens": prev_it.get("total_tokens"),
                        "error": None,
                    }
                )
                _persist(complete=False)
            else:
                generation_attempts += 1
                if generation_attempts > max_attempts:
                    _persist(complete=False)
                    raise PipelineError(
                        f"Image generation exceeded maximum attempt safety limit ({max_attempts}). Aborted to prevent infinite loops."
                    )
                request_prompt = prompt_text
                place_reference = _find_place_reference(b_id)
                if place_reference:
                    ref_bytes, ref_diag, ref_paths = _select_and_load_references(
                        {**beat, "entity_bindings": beat.get("entity_bindings") or scene.get("entity_bindings")},
                        [place_reference],
                    )
                    if place_reference.asset_path in ref_paths:
                        position = ref_paths.index(place_reference.asset_path) + 1
                        request_prompt = prompt_text + _same_place_instruction(position)
                try:
                    result = provider.generate(
                        prompt=request_prompt,
                        size=size,
                        quality=quality,
                        reference_images=ref_bytes if ref_bytes else None,
                    )
                    promoted = _promote_image_bytes(
                        dest_path=gen_abs_path,
                        image_bytes=result.image_bytes,
                        step=step,
                        initial_snapshot_hash=initial_snapshot_hash,
                        initial_style_id=initial_style_id,
                        execution_id=execution_id,
                        job_id=job_id,
                        lease_token=lease_token,
                        _pre_promote_hook=getattr(step, "_pre_promote_hook", None),
                    )
                    if not promoted:
                        return _make_payload(complete=False)
                    items.append(
                        {
                            "index": scene_idx,
                            "id": b_id,
                            "beat_id": b_id,
                            "order": b_idx,
                            "status": "ok",
                            "file": gen_rel_path,
                            "prompt": prompt_text,
                            "prompt_hash": full_hash,
                            "reused": False,
                            "model": provider.model,
                            "size": size,
                            "quality": quality,
                            "latency_seconds": result.latency_seconds,
                            "est_cost_usd": result.est_cost_usd,
                            "input_tokens": result.input_tokens,
                            "output_tokens": result.output_tokens,
                            "total_tokens": result.total_tokens,
                            "reference_images": ref_paths,
                            "reference_selection": ref_diag,
                            "error": None,
                        }
                    )
                    _persist(complete=False)
                except ImageConfigError as exc:
                    _persist(complete=False)
                    raise PipelineError(str(exc)) from exc
                except ImageRateLimitError as exc:
                    _persist(complete=False)
                    raise PipelineError(f"Image generation rate limit exceeded: {exc}") from exc
                except ImageContentBlockedError as exc:
                    items.append(
                        {
                            "index": scene_idx,
                            "id": b_id,
                            "beat_id": b_id,
                            "order": b_idx,
                            "status": "failed",
                            "file": None,
                            "prompt": prompt_text,
                            "prompt_hash": full_hash,
                            "reused": False,
                            "model": provider.model,
                            "size": size,
                            "quality": quality,
                            "latency_seconds": 0.0,
                            "est_cost_usd": None,
                            "input_tokens": None,
                            "output_tokens": None,
                            "total_tokens": None,
                            "error": str(exc),
                        }
                    )
                    _persist(complete=False)
                except Exception as exc:
                    items.append(
                        {
                            "index": scene_idx,
                            "id": b_id,
                            "beat_id": b_id,
                            "order": b_idx,
                            "status": "failed",
                            "file": None,
                            "prompt": prompt_text,
                            "prompt_hash": full_hash,
                            "reused": False,
                            "model": provider.model,
                            "size": size,
                            "quality": quality,
                            "latency_seconds": 0.0,
                            "est_cost_usd": None,
                            "input_tokens": None,
                            "output_tokens": None,
                            "total_tokens": None,
                            "error": str(exc),
                        }
                    )
                    _persist(complete=False)

    # 9. Verify if any scene failed
    failed_scenes = [it["index"] for it in items if it.get("status") == "failed"]
    if failed_scenes:
        final_payload = _make_payload(complete=False)
        _persist(complete=False)
        scenes_str = ", ".join(str(s) for s in failed_scenes)
        raise PipelineError(f"Image generation failed for scenes: {scenes_str}")

    # Phase 4B Concurrency Protection: verify step did not become stale or visual style changed
    if step is not None:
        sess = None
        try:
            sess = object_session(step)
        except Exception:
            sess = None
        if sess is not None:
            try:
                vid = sess.get(Video, step.video_id)
                if vid is not None:
                    curr_h = canonical_snapshot_hash(getattr(vid, "visual_style_snapshot", None))
                    curr_i = getattr(vid, "visual_style_id", None)
                    if (
                        step.status == "stale"
                        or (initial_snapshot_hash and curr_h != initial_snapshot_hash)
                        or (initial_style_id and curr_i != initial_style_id)
                    ):
                        raise PipelineError(
                            f"Step '{step.name}' became stale due to concurrent visual style change."
                        )
            except PipelineError:
                raise
            except Exception:
                pass

    # 10. Complete output
    final_payload = _make_payload(complete=True)
    _persist(complete=True)
    return final_payload


def edit_single_image_step(
    video: Video,
    prev: dict[str, Any],
    step: VideoStep,
    request: dict[str, Any],
    image_provider: BaseImageProvider | None = None,
) -> dict[str, Any]:
    """Create an unpublished, reference-conditioned replacement for one beat."""
    from app.operations import ensure_active

    ensure_active()
    current = step.output if isinstance(step.output, dict) else {}
    block = current.get("images") if isinstance(current.get("images"), dict) else {}
    items = block.get("items") if isinstance(block.get("items"), list) else []
    beat_id = request.get("target_beat_id")
    item = next((it for it in items if it.get("beat_id") == beat_id or it.get("id") == beat_id), None)
    if not item or item.get("status") != "ok" or not item.get("file"):
        raise PipelineError("The selected generated image is no longer available")
    storage_root = Path(settings.storage_dir).resolve()
    source_path = (storage_root / str(item["file"])).resolve()
    if not source_path.is_relative_to(storage_root) or not source_path.is_relative_to(storage_root / str(video.id)) or not _cached_png_is_usable(source_path, storage_root):
        raise PipelineError("The source image path or PNG data is invalid")
    source_bytes = source_path.read_bytes()
    if hashlib.sha256(source_bytes).hexdigest() != request.get("source_content_sha256", hashlib.sha256(source_bytes).hexdigest()):
        raise PipelineError("The source image content changed before this edit started")
    live_revision = item.get("image_revision_id") or hashlib.sha256(source_bytes).hexdigest()
    if item.get("file") != request.get("source_file") or live_revision != request.get("expected_image_revision"):
        raise PipelineError("The selected image changed before this edit started")
    if canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None)) != request.get("visual_style_snapshot_hash"):
        raise PipelineError("Visual style changed before this edit started")
    original_prompt = str(item.get("prompt") or "").strip()
    if not original_prompt:
        raise PipelineError("The saved original resolved image prompt is missing")
    history = list(item.get("edit_history") or [])
    prior = [str(entry.get("feedback", "")).strip() for entry in history if isinstance(entry, dict)]
    prior = [value for value in prior if value][-5:]
    feedback = str(request.get("feedback") or "").strip()
    prompt = (
        "Edit the supplied current scene image. Preserve its composition, visual style, characters, setting, "
        "lighting, color palette, objects, and all other details unless the feedback explicitly requests a change. "
        "Apply only the requested change.\n\n"
        f"Original resolved image prompt (context to preserve):\n{original_prompt}\n\n"
        + ("Previous successful edit instructions (retain their effects):\n" + "\n".join(f"- {x}" for x in prior) + "\n\n" if prior else "")
        + f"New user feedback:\n{feedback}"
    )

    preset = resolve_visual_style_preset(
        snapshot=getattr(video, "visual_style_snapshot", None),
        style_id=getattr(video, "visual_style_id", None),
        style_version=getattr(video, "visual_style_version", None),
    )
    if not preset:
        raise PipelineError("The saved visual style is not compatible with image editing")

    # Gather optional style/entity refs with the same selector and capability gate as normal generation.
    storyboard_outer = prev.get("storyboard") or {}
    storyboard = storyboard_outer.get("storyboard") if isinstance(storyboard_outer, dict) and isinstance(storyboard_outer.get("storyboard"), dict) else storyboard_outer
    scenes = storyboard.get("scenes", []) if isinstance(storyboard, dict) else []
    scene = next((sc for sc in scenes if int(sc.get("index", -1)) == int(item.get("index", -2))), {})
    beat = next((b for b in scene.get("visual_beats", []) if b.get("id") == beat_id), {})
    optional_refs: list[bytes] = []
    if preset.capabilities.supports_reference_images:
        available: list[ReferenceMetadata] = []
        vb = prev.get("video_bible") or (storyboard.get("video_bible") if isinstance(storyboard, dict) else None)
        if isinstance(vb, dict):
            for raw in vb.get("reference_assets") or []:
                try:
                    available.append(ReferenceMetadata.normalize(raw))
                except Exception:
                    continue
        for role, asset in (("style", preset.assets.style_benchmark), ("style", preset.assets.anatomy_reference), ("style", preset.assets.environment_reference)):
            if asset:
                available.append(ReferenceMetadata(entity_id=f"preset_{len(available)}", role=role, asset_path=asset, visual_style_id=preset.id, style_version=preset.version))
        reference_budget = preset.capabilities.max_reference_budget or 0
        if reference_budget > 1:
            selected = select_scene_references(scene={**beat, "id": beat_id}, preset=preset, available_references=available, budget=reference_budget - 1, check_file_exists=True, storage_root=storage_root)
            for ref in selected.selected_references:
                ref_path = Path(ref.asset_path)
                if not ref_path.is_absolute():
                    ref_path = storage_root / ref_path
                try:
                    resolved = ref_path.resolve()
                    if resolved.is_relative_to(storage_root) and resolved.is_file():
                        optional_refs.append(resolved.read_bytes())
                except OSError:
                    continue

    # Source image is mandatory even when the preset disallows optional reference assets.
    provider = image_provider or get_image_provider(max_retries=0 if request.get("disable_retries") else None)
    result = provider.generate(prompt=prompt, size=settings.openai_image_size or item.get("size") or "1024x1536", quality=settings.openai_image_quality or item.get("quality") or "low", reference_images=[source_bytes, *optional_refs])
    ensure_active()
    if not isinstance(result.image_bytes, bytes) or not result.image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise PipelineError("Image provider returned invalid PNG data")

    generation_id = uuid.uuid4().hex
    rel_path = Path(str(video.id)) / "images" / "generations" / f"{generation_id}.png"
    absolute = (storage_root / rel_path).resolve()
    if not absolute.is_relative_to(storage_root):
        raise PipelineError("Generated image path escaped storage")
    absolute.parent.mkdir(parents=True, exist_ok=True)
    absolute.write_bytes(result.image_bytes)
    if not _cached_png_is_usable(absolute, storage_root):
        absolute.unlink(missing_ok=True)
        raise PipelineError("Generated image failed PNG validation")

    previous_revision = item.get("image_revision_id") or hashlib.sha256(source_bytes).hexdigest()
    previous = {key: value for key, value in item.items() if key != "revisions"}
    revisions = list(item.get("revisions") or [])
    revisions.append({**previous, "image_revision_id": previous_revision, "saved_at": datetime.now(timezone.utc).isoformat()})
    new_revision = str(uuid.uuid4())
    edit_history = history + [{"request_id": request.get("request_id"), "feedback": feedback, "prompt": prompt, "image_revision_id": new_revision}]
    updated = {**item, "file": rel_path.as_posix(), "image_revision_id": new_revision, "edit_request_hash": hashlib.sha256(prompt.encode()).hexdigest(), "revisions": revisions, "edit_history": edit_history, "status": "ok", "reused": False, "model": result.model, "size": result.size, "quality": result.quality, "latency_seconds": result.latency_seconds, "est_cost_usd": result.est_cost_usd, "input_tokens": result.input_tokens, "output_tokens": result.output_tokens, "total_tokens": result.total_tokens, "reused_dependents": request.get("reused_dependents", [])}
    return {"_image_edit_result": {"item": updated, "reused_dependents": [it.get("beat_id") or it.get("id") for it in items if it is not item and (it.get("source_image_id") in (item.get("id"), item.get("beat_id")))]}}
