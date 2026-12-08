"""Private, lease-fenced recovery checkpoints for Storyboard sub-operations.

Checkpoints live beside (but are never part of) the public VideoStep output. They are
promoted only when the complete Storyboard handler returns and the queue commits it.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import object_session
from sqlalchemy.orm.attributes import flag_modified

from app.models import PipelineJob, Video, VideoStep
from app.operations import log_operation_event

logger = logging.getLogger("shorts_studio.storyboard.checkpoint")
CHECKPOINTS_KEY = "_recovery_checkpoints"
CHECKPOINT_VERSION = 1


def stable_hash(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def checkpoint_identity(kind: str, inputs: Any) -> str:
    return stable_hash({"checkpoint_version": CHECKPOINT_VERSION, "kind": kind, "inputs": inputs})


def read_checkpoint(step: VideoStep | None, kind: str, identity: str) -> dict[str, Any] | None:
    output = getattr(step, "output", None)
    checkpoints = output.get(CHECKPOINTS_KEY) if isinstance(output, dict) else None
    item = checkpoints.get(kind) if isinstance(checkpoints, dict) else None
    if not isinstance(item, dict):
        log_operation_event("checkpoint_miss", operation=f"storyboard.{kind}", reason="not_found")
        return None
    if item.get("version") != CHECKPOINT_VERSION or item.get("identity") != identity:
        log_operation_event("checkpoint_invalidation", operation=f"storyboard.{kind}", reason="identity_or_version_changed")
        return None
    payload = item.get("payload")
    if not isinstance(payload, dict) or item.get("payload_hash") != stable_hash(payload):
        log_operation_event("checkpoint_invalidation", operation=f"storyboard.{kind}", reason="incomplete_or_corrupt")
        return None
    log_operation_event("checkpoint_hit", operation=f"storyboard.{kind}", identity=identity[:12])
    return payload


def save_checkpoint(
    *, video: Video, step: VideoStep | None, kind: str, identity: str,
    payload: dict[str, Any],
) -> bool:
    """Commit a private checkpoint only while this handler still owns its running lease."""
    try:
        session = object_session(step) if step is not None else None
    except Exception:
        session = None
    job_id = getattr(step, "_job_id", None) if step is not None else None
    lease_token = getattr(step, "_lease_token", None) if step is not None else None
    if session is None or not job_id or not lease_token:
        log_operation_event("checkpoint_miss", operation=f"storyboard.{kind}", reason="no_worker_lease")
        return False

    from app.db import acquire_video_publication_lock

    if not acquire_video_publication_lock(session, video.id):
        log_operation_event("checkpoint_rejected", operation=f"storyboard.{kind}", reason="video_lock_unavailable")
        return False
    job = session.scalar(
        select(PipelineJob).where(
            PipelineJob.id == job_id,
            PipelineJob.video_id == video.id,
            PipelineJob.step_name == "storyboard",
            PipelineJob.status == "running",
            PipelineJob.lease_token == lease_token,
            PipelineJob.lease_expires_at > datetime.now(timezone.utc),
        ).with_for_update()
    )
    if not job or step.status != "running":
        session.rollback()
        log_operation_event("checkpoint_rejected", operation=f"storyboard.{kind}", reason="lease_lost_or_step_superseded")
        return False

    newer = session.scalar(select(PipelineJob.id).where(
        PipelineJob.video_id == video.id,
        PipelineJob.step_name == "storyboard",
        PipelineJob.id != job.id,
        PipelineJob.status.in_(["queued", "running", "completed"]),
        PipelineJob.scheduled_at >= job.scheduled_at,
    ))
    if newer is not None:
        session.rollback()
        log_operation_event("checkpoint_rejected", operation=f"storyboard.{kind}", reason="newer_execution_exists")
        return False

    current = dict(step.output) if isinstance(step.output, dict) else {}
    checkpoints = dict(current.get(CHECKPOINTS_KEY) or {})
    checkpoints[kind] = {
        "version": CHECKPOINT_VERSION,
        "identity": identity,
        "payload_hash": stable_hash(payload),
        "payload": payload,
    }
    current[CHECKPOINTS_KEY] = checkpoints
    step.output = current
    flag_modified(step, "output")
    session.commit()
    log_operation_event("checkpoint_saved", operation=f"storyboard.{kind}", identity=identity[:12])
    return True


def strip_internal_checkpoints(output: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(output, dict) or CHECKPOINTS_KEY not in output:
        return output
    public = dict(output)
    public.pop(CHECKPOINTS_KEY, None)
    return public
