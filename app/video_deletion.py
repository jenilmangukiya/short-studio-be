"""Complete removal of videos: their database rows and everything in their storage folders."""
import logging
import os
import shutil
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .config import settings
from .db import acquire_video_publication_lock
from .models import Channel, PipelineJob, Video

logger = logging.getLogger("shorts_studio.video_deletion")


class VideoBusyError(Exception):
    """A worker is still producing output for this video."""


def delete_video_files(video_id: uuid.UUID | str) -> None:
    """Delete ``<storage>/<video_id>`` and nothing else. Raises OSError if anything is left."""
    # Parsing the id as a UUID keeps the path to one plain folder name directly under storage.
    folder = Path(settings.storage_dir).resolve() / str(uuid.UUID(str(video_id)))
    if folder.is_symlink():
        folder.unlink()  # never follow a link out of storage
        return
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        if os.path.lexists(folder):
            raise


def delete_video_completely(db: Session, video_id: uuid.UUID) -> None:
    """Delete a video's rows and files, or raise and leave the video listed so delete can be retried.

    The rows are flushed first and committed only after the files are gone. Any failure rolls the
    rows back, and repeating the delete finishes the job. The row locks are held throughout, so no
    worker can claim a job and no request can queue one in between.
    """
    try:
        video = _lock_idle_video(db, video_id)
        if video is not None:
            _delete_rows_then_files(db, video, [video_id])
    except Exception:
        db.rollback()
        raise


def delete_channel_completely(db: Session, channel_id: uuid.UUID) -> None:
    """Delete a channel with all of its videos, with the same guarantees as for one video.

    Every video is locked and checked before anything is removed, so one busy video keeps them all.
    """
    try:
        # Locking the channel stops new videos from being added to it meanwhile.
        channel = db.scalar(select(Channel).where(Channel.id == channel_id).with_for_update())
        if channel is None:
            return
        video_ids = db.scalars(select(Video.id).where(Video.channel_id == channel_id).order_by(Video.id)).all()
        for video_id in video_ids:
            _lock_idle_video(db, video_id)
        db.expire(channel, ["videos"])
        _delete_rows_then_files(db, channel, video_ids)
    except Exception:
        db.rollback()
        raise


def _lock_idle_video(db: Session, video_id: uuid.UUID) -> Video | None:
    """Lock a video and its jobs, in the queue's order, and refuse if a worker is busy with it."""
    video = acquire_video_publication_lock(db, video_id)
    jobs = db.scalars(
        select(PipelineJob)
        .where(PipelineJob.video_id == video_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if any(_has_live_worker(job) for job in jobs):
        raise VideoBusyError
    return video


def _delete_rows_then_files(db: Session, owner: Video | Channel, video_ids: Sequence[uuid.UUID]) -> None:
    db.execute(delete(PipelineJob).where(PipelineJob.video_id.in_(video_ids)))
    db.delete(owner)  # cascades to videos, steps and their revisions
    db.flush()
    for video_id in video_ids:
        delete_video_files(video_id)
    db.commit()


def _has_live_worker(job: PipelineJob) -> bool:
    """A running job whose lease ran out belongs to a dead worker and must not block deletion."""
    if job.status != "running" or job.lease_expires_at is None:
        return False
    expires_at = job.lease_expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > datetime.now(timezone.utc)


def remove_files_if_video_deleted(db: Session, video_id: uuid.UUID) -> None:
    """Worker cleanup: a cancelled or stalled job may write files after its video was deleted."""
    if db.scalar(select(Video.id).where(Video.id == video_id)) is not None:
        return
    try:
        delete_video_files(video_id)
    except OSError:
        logger.exception("Could not remove leftover files of deleted video %s", video_id)
