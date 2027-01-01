"""Deleting a video or a channel removes all of its rows and files, and nothing of anything else."""
import shutil
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import video_deletion
from app.config import settings
from app.db import Base, get_db
from app.main import app
from app.models import Channel, PipelineJob, User, Video, VideoStep, VideoStepRevision
from app.pipeline import init_steps
from app.queue.engine import claim_next_job, enqueue_step_job
from app.queue.worker import QueueWorker
from app.security import create_access_token

VIDEO_FILES = [
    "final_video.mp4",
    "final_video_captioned.mp4",
    "subtitles.ass",
    "audio/narration_abc.wav",
    "audio/alignment_abc.json",
    "images/beat_1_1.png",
    "images/revisions/old.png",
    "generations/render_abc.mp4",
    "tmp_render/part.mp4",
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Temporary database and storage with two users, one channel and two videos."""
    storage = tmp_path / "storage"
    library = storage / "audio_library"
    (library / "music").mkdir(parents=True)
    (library / "catalog.json").write_text("{}")
    (library / "music" / "shared.mp3").write_bytes(b"shared")
    monkeypatch.setattr(settings, "storage_dir", str(storage))
    monkeypatch.setattr(settings, "audio_library_dir", str(library))

    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    make_session = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.queue.worker.SessionLocal", make_session)

    def session_per_request():
        with make_session() as session:
            yield session

    app.dependency_overrides[get_db] = session_per_request
    with make_session() as db:
        owner = User(email="owner@example.com", password_hash="x")
        stranger = User(email="stranger@example.com", password_hash="x")
        db.add_all([owner, stranger])
        db.flush()
        channel = Channel(user_id=owner.id, name="Mine")
        db.add(channel)
        db.flush()
        target, other = _add_video(db, channel, storage), _add_video(db, channel, storage)
        yield SimpleNamespace(
            db=db,
            storage=storage,
            owner=owner,
            stranger=stranger,
            channel_id=channel.id,
            target=target.id,
            other=other.id,
            folder=storage / str(target.id),
            client=TestClient(app, raise_server_exceptions=False),
        )
    app.dependency_overrides.clear()


def _add_video(db: Session, channel: Channel, storage) -> Video:
    video = Video(channel_id=channel.id, topic="A video to delete")
    db.add(video)
    db.flush()
    init_steps(db, video)
    db.refresh(video)
    for step in video.steps:
        db.add(VideoStepRevision(step_id=step.id, version=1, output={"old": True}))
    for status in ("completed", "dead_letter", "cancelled"):
        db.add(PipelineJob(video_id=video.id, step_name="render", status=status))
    db.commit()
    for name in VIDEO_FILES:
        path = storage / str(video.id) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")
    return video


def _delete(env, user=None, video_id=None):
    token = create_access_token(str((user or env.owner).id))
    return env.client.delete(
        f"/videos/{video_id or env.target}", headers={"Authorization": f"Bearer {token}"}
    )


def _row_counts(env, video_id) -> dict[str, int]:
    env.db.rollback()
    steps = select(VideoStep.id).where(VideoStep.video_id == video_id)

    def count(model, condition):
        return env.db.scalar(select(func.count()).select_from(model).where(condition))

    return {
        "videos": count(Video, Video.id == video_id),
        "steps": count(VideoStep, VideoStep.video_id == video_id),
        "revisions": count(VideoStepRevision, VideoStepRevision.step_id.in_(steps)),
        "jobs": count(PipelineJob, PipelineJob.video_id == video_id),
    }


def _files(folder) -> set[str]:
    return {str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()}


def _assert_gone(env):
    assert set(_row_counts(env, env.target).values()) == {0}
    assert not env.folder.exists()
    # Only the other video's revisions remain, so none were orphaned.
    assert env.db.scalar(select(func.count()).select_from(VideoStepRevision)) == _row_counts(env, env.other)["revisions"]


def _assert_untouched(env, video_id):
    counts = _row_counts(env, video_id)
    assert counts["videos"] == 1
    assert counts["steps"] > 0 and counts["revisions"] == counts["steps"]
    assert counts["jobs"] >= 3
    assert _files(env.storage / str(video_id)) == set(VIDEO_FILES)


def test_every_table_linked_to_a_video_is_covered():
    """Fails when a new table points at a video, so that deletion is reviewed for it."""
    linked = {"videos"}
    while True:
        more = {
            table.name
            for table in Base.metadata.sorted_tables
            if any(fk.column.table.name in linked for fk in table.foreign_keys)
        } | linked
        if more == linked:
            break
        linked = more
    assert linked == {"videos", "video_steps", "video_step_revisions", "pipeline_jobs"}


def test_delete_removes_all_rows_and_files_and_nothing_else(env):
    assert _delete(env).status_code == 204
    _assert_gone(env)
    _assert_untouched(env, env.other)
    assert env.db.get(Channel, env.channel_id) is not None
    assert _files(env.storage / "audio_library") == {"catalog.json", "music/shared.mp3"}
    assert _delete(env).status_code == 404


def test_delete_video_without_files(env):
    shutil.rmtree(env.folder)
    assert _delete(env).status_code == 204
    _assert_gone(env)


def test_only_the_owner_can_delete(env):
    assert _delete(env, user=env.stranger).status_code == 404
    assert env.client.delete(f"/videos/{env.target}").status_code == 401
    _assert_untouched(env, env.target)


def test_queued_job_is_removed_and_never_runs(env):
    enqueue_step_job(env.db, env.target, "creative")
    assert _delete(env).status_code == 204
    _assert_gone(env)
    assert claim_next_job(env.db, "worker") is None


def test_running_job_blocks_deletion_until_it_ends(env):
    enqueue_step_job(env.db, env.target, "creative")
    job, _ = claim_next_job(env.db, "worker")

    response = _delete(env)
    assert response.status_code == 409
    assert "Wait for it to finish" in response.json()["detail"]
    _assert_untouched(env, env.target)

    # The worker died: its lease ran out, so the video must not be stuck forever.
    env.db.get(PipelineJob, job.id).lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    env.db.commit()
    assert _delete(env).status_code == 204
    _assert_gone(env)


@pytest.mark.parametrize("handler_fails", [False, True])
def test_late_worker_cannot_bring_the_video_back(env, monkeypatch, handler_fails):
    """A stalled worker outlives its lease, the video is deleted, then the worker writes files."""
    enqueue_step_job(env.db, env.target, "creative")

    def late_handler(video, _previous, _step):
        job = env.db.scalar(
            select(PipelineJob).where(PipelineJob.video_id == env.target, PipelineJob.status == "running")
        )
        job.status, job.lease_expires_at = "cancelled", None
        env.db.commit()
        assert _delete(env).status_code == 204
        late_file = env.storage / str(video.id) / "images" / "late.png"
        late_file.parent.mkdir(parents=True)
        late_file.write_bytes(b"late")
        if handler_fails:
            raise RuntimeError("late failure")
        return {"creative": {}}

    monkeypatch.setitem(__import__("app.queue.worker", fromlist=["HANDLERS"]).HANDLERS, "creative", late_handler)
    assert QueueWorker(worker_id="late").run_once() is True
    _assert_gone(env)
    _assert_untouched(env, env.other)


def test_file_failure_keeps_the_video_so_delete_can_be_repeated(env, monkeypatch):
    real_rmtree = shutil.rmtree

    def half_delete(folder):
        (folder / "final_video.mp4").unlink()
        raise PermissionError("locked")

    monkeypatch.setattr(video_deletion.shutil, "rmtree", half_delete)
    response = _delete(env)
    assert response.status_code == 500
    assert response.json()["detail"] == "This video could not be fully deleted. Please try again."
    counts = _row_counts(env, env.target)
    assert counts["videos"] == 1 and counts["revisions"] == counts["steps"] > 0 and counts["jobs"] == 3

    monkeypatch.setattr(video_deletion.shutil, "rmtree", real_rmtree)
    assert _delete(env).status_code == 204
    _assert_gone(env)


def test_database_failure_before_files_keeps_everything(env):
    def fail_on_video_delete(_conn, _cursor, statement, *_args):
        if statement.startswith("DELETE FROM videos"):
            raise OperationalError(statement, {}, Exception("database down"))

    engine = env.db.get_bind()
    event.listen(engine, "before_cursor_execute", fail_on_video_delete)
    try:
        assert _delete(env).status_code == 500
    finally:
        event.remove(engine, "before_cursor_execute", fail_on_video_delete)
    _assert_untouched(env, env.target)


def test_commit_failure_keeps_the_video_so_delete_can_be_repeated(env):
    def fail(_session):
        raise OperationalError("COMMIT", {}, Exception("database down"))

    event.listen(Session, "before_commit", fail)
    try:
        assert _delete(env).status_code == 500
    finally:
        event.remove(Session, "before_commit", fail)
    assert _row_counts(env, env.target)["videos"] == 1

    assert _delete(env).status_code == 204
    _assert_gone(env)


def test_file_deletion_stays_inside_the_video_folder(env, tmp_path):
    for unsafe in ("../outside", "", ".", "audio_library", str(tmp_path)):
        with pytest.raises(ValueError):
            video_deletion.delete_video_files(unsafe)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")

    # A link inside the folder is removed without touching what it points to.
    (env.folder / "link").symlink_to(outside, target_is_directory=True)
    video_deletion.delete_video_files(env.target)
    assert not env.folder.exists()

    # The same when the whole folder is a link.
    env.folder.symlink_to(outside, target_is_directory=True)
    video_deletion.delete_video_files(env.target)
    assert not env.folder.is_symlink()
    assert (outside / "keep.txt").read_text() == "keep"
    assert _files(env.storage / str(env.other)) == set(VIDEO_FILES)


@pytest.fixture
def other_channel_video(env):
    channel = Channel(user_id=env.owner.id, name="Another channel")
    env.db.add(channel)
    env.db.flush()
    return _add_video(env.db, channel, env.storage).id


def _delete_channel(env, user=None):
    token = create_access_token(str((user or env.owner).id))
    return env.client.delete(f"/channels/{env.channel_id}", headers={"Authorization": f"Bearer {token}"})


def _assert_channel_gone(env):
    env.db.rollback()
    assert env.db.scalar(select(Channel.id).where(Channel.id == env.channel_id)) is None
    for video_id in (env.target, env.other):
        assert set(_row_counts(env, video_id).values()) == {0}
        assert not (env.storage / str(video_id)).exists()


def test_delete_channel_removes_all_its_videos_and_nothing_else(env, other_channel_video):
    enqueue_step_job(env.db, env.target, "creative")
    assert _delete_channel(env).status_code == 204
    _assert_channel_gone(env)
    _assert_untouched(env, other_channel_video)
    assert env.db.scalar(select(func.count()).select_from(VideoStepRevision)) == _row_counts(env, other_channel_video)["revisions"]
    assert _files(env.storage / "audio_library") == {"catalog.json", "music/shared.mp3"}


def test_only_the_owner_can_delete_a_channel(env):
    assert _delete_channel(env, user=env.stranger).status_code == 404
    _assert_untouched(env, env.target)


def test_one_busy_video_keeps_the_whole_channel(env):
    enqueue_step_job(env.db, env.other, "creative")
    claim_next_job(env.db, "worker")
    response = _delete_channel(env)
    assert response.status_code == 409
    assert "Wait for it to finish" in response.json()["detail"]
    _assert_untouched(env, env.target)
    _assert_untouched(env, env.other)


def test_channel_file_failure_can_be_repeated(env, monkeypatch):
    real_rmtree = shutil.rmtree

    def fail_on_target(folder):
        if folder == env.folder:
            raise PermissionError("locked")
        real_rmtree(folder)

    monkeypatch.setattr(video_deletion.shutil, "rmtree", fail_on_target)
    assert _delete_channel(env).status_code == 500
    for video_id in (env.target, env.other):
        assert _row_counts(env, video_id)["videos"] == 1

    monkeypatch.setattr(video_deletion.shutil, "rmtree", real_rmtree)
    assert _delete_channel(env).status_code == 204
    _assert_channel_gone(env)
