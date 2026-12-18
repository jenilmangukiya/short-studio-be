from typing import Any
import hashlib
import json
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings
from .operations import ensure_active

_args = (
    {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
)
engine = create_engine(settings.database_url, pool_pre_ping=True, connect_args=_args)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    with SessionLocal() as db:
        yield db


def acquire_video_publication_lock(session, video_id):
    """Acquire an exclusive lock on the Video row to synchronize publication.

    In PostgreSQL, uses SELECT ... FOR UPDATE.
    In SQLite, issues an update on the row to escalate the transaction to a reserved/exclusive lock.
    """
    from sqlalchemy import select, text
    from .models import Video

    bind = session.get_bind()
    if bind and bind.dialect.name == "sqlite":
        session.execute(
            text("UPDATE videos SET updated_at = updated_at WHERE id = :vid"),
            {"vid": str(video_id)},
        )
    return session.scalar(
        select(Video)
        .where(Video.id == video_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _image_revision_fingerprint(video) -> str:
    images_step = next((step for step in (getattr(video, "steps", None) or []) if step.name == "images"), None)
    output = images_step.output if images_step and isinstance(images_step.output, dict) else {}
    items = ((output.get("images") or {}).get("items") or []) if isinstance(output.get("images"), dict) else []
    identity = sorted(
        (str(item.get("beat_id") or item.get("id") or item.get("index")), str(item.get("image_revision_id") or item.get("file") or ""))
        for item in items if isinstance(item, dict)
    )
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode("utf-8")).hexdigest()


def atomic_promote_file(
    temp_path,
    final_path,
    session,
    video_id,
    expected_hash: str | None,
    expected_style_id: str | None,
    step_name: str,
    expected_execution_id: str | None = None,
    _post_commit_hook: Any = None,
    expected_job_id: Any = None,
    expected_lease_token: Any = None,
    expected_image_revision_fingerprint: str | None = None,
) -> str:
    """Promote a generated file to an immutable generation path and update canonical destination.
    Guarantees that database commit failure leaves previous valid media intact and unlinks the uncommitted generation.
    Post-commit canonical file update is strictly conditional on this generation still being authoritative.
    Returns the authoritative promoted path string.
    """
    ensure_active()
    import os
    import shutil
    import uuid
    from pathlib import Path
    from sqlalchemy import select
    from .styles import canonical_snapshot_hash

    temp_p = Path(temp_path)
    final_p = Path(final_path)

    if step_name == "render":
        from .steps.render import PipelineError
    elif step_name in ("subtitles", "subtitle"):
        from .steps.subtitles import PipelineError
    else:
        from .pipeline import PipelineError

    if not temp_p.is_file() or temp_p.stat().st_size == 0:
        raise PipelineError(f"Temporary output file '{temp_p}' is empty or missing")

    video_dir = final_p.parent
    gen_dir = video_dir / "generations"
    gen_dir.mkdir(parents=True, exist_ok=True)

    hash8 = expected_hash[:8] if expected_hash else uuid.uuid4().hex[:8]
    gen_file = gen_dir / f"{step_name}_{hash8}_{uuid.uuid4().hex[:8]}.mp4"

    # 1. Stage into immutable generation path first (does NOT touch existing canonical file)
    shutil.move(str(temp_p), str(gen_file))

    # 2. Under exclusive Video row publication lock, verify staleness and commit to DB
    if session is not None:
        try:
            locked_vid = acquire_video_publication_lock(session, video_id)
            if locked_vid is not None:
                curr_hash = canonical_snapshot_hash(
                    getattr(locked_vid, "visual_style_snapshot", None)
                )
                curr_id = getattr(locked_vid, "visual_style_id", None)
                st = next(
                    (
                        s
                        for s in (locked_vid.steps or [])
                        if s.name in (step_name, "subtitle")
                    ),
                    None,
                )
                if (
                    (expected_hash and curr_hash != expected_hash)
                    or (expected_style_id and curr_id != expected_style_id)
                    or (st is not None and getattr(st, "status", None) == "stale")
                ):
                    gen_file.unlink(missing_ok=True)
                    session.rollback()
                    raise PipelineError(
                        f"{step_name.capitalize()} job was superseded by visual style change; output discarded"
                    )
                if step_name == "render" and expected_image_revision_fingerprint is not None and _image_revision_fingerprint(locked_vid) != expected_image_revision_fingerprint:
                    gen_file.unlink(missing_ok=True)
                    session.rollback()
                    raise PipelineError("Render job was superseded by an image revision change; output discarded")

                if expected_job_id is not None and expected_lease_token is not None:
                    from datetime import datetime, timezone
                    from .models import PipelineJob

                    active_job = session.scalar(
                        select(PipelineJob).where(
                            PipelineJob.id == expected_job_id,
                            PipelineJob.step_name == step_name,
                            PipelineJob.status == "running",
                            PipelineJob.lease_token == expected_lease_token,
                            PipelineJob.lease_expires_at > datetime.now(timezone.utc),
                        )
                    )
                    if active_job is None:
                        gen_file.unlink(missing_ok=True)
                        session.rollback()
                        raise PipelineError(
                            f"{step_name.capitalize()} job lease expired or was superseded; output discarded"
                        )

                if step_name == "render":
                    locked_vid.output_path = str(gen_file)
                    if st is not None:
                        rout = dict(st.output) if isinstance(st.output, dict) else {}
                        rout["video_path"] = str(gen_file)
                        if "render" in rout and isinstance(rout["render"], dict):
                            rout["render"]["video_path"] = str(gen_file)
                        rmeta = (
                            dict(rout.get("meta"))
                            if isinstance(rout.get("meta"), dict)
                            else {}
                        )
                        if expected_execution_id:
                            rmeta["execution_id"] = str(expected_execution_id)
                        rout["meta"] = rmeta
                        st.output = rout
                elif step_name in ("subtitles", "subtitle"):
                    if st is not None:
                        sout = dict(st.output) if isinstance(st.output, dict) else {}
                        sub_dict = (
                            dict(sout.get("subtitles"))
                            if isinstance(sout.get("subtitles"), dict)
                            else {}
                        )
                        sub_dict["captioned_video_path"] = str(gen_file)
                        sout["subtitles"] = sub_dict
                        sout["captioned_video_path"] = str(gen_file)
                        smeta = (
                            dict(sout.get("meta"))
                            if isinstance(sout.get("meta"), dict)
                            else {}
                        )
                        if expected_execution_id:
                            smeta["execution_id"] = str(expected_execution_id)
                        sout["meta"] = smeta
                        st.output = sout

            ensure_active()
            session.commit()
        except PipelineError:
            raise
        except Exception as exc:
            gen_file.unlink(missing_ok=True)
            session.rollback()
            raise PipelineError(
                f"Database commit failed during {step_name} promotion: {exc}"
            ) from exc

    # Optional test hook for deterministic interleaving between commit and canonical replacement
    if _post_commit_hook is not None:
        _post_commit_hook()

    # 3. Only after DB transaction commits successfully, update canonical convenience pointer atomically.
    # Verification: Ensure this generation is STILL the authoritative output before replacing final_p!
    if session is not None:
        try:
            check_vid = acquire_video_publication_lock(session, video_id)
            if check_vid is not None:
                curr_hash = canonical_snapshot_hash(
                    getattr(check_vid, "visual_style_snapshot", None)
                )
                curr_id = getattr(check_vid, "visual_style_id", None)
                st = next(
                    (
                        s
                        for s in (check_vid.steps or [])
                        if s.name in (step_name, "subtitle")
                    ),
                    None,
                )

                is_authoritative = True
                if (
                    (expected_hash and curr_hash != expected_hash)
                    or (expected_style_id and curr_id != expected_style_id)
                    or (st is not None and getattr(st, "status", None) == "stale")
                ):
                    is_authoritative = False

                # Step-specific generation identity check:
                if step_name == "render":
                    # For render, verify that the current authoritative video.output_path
                    # identifies the exact generation file being promoted!
                    if getattr(check_vid, "output_path", None) != str(gen_file):
                        is_authoritative = False
                elif step_name in ("subtitles", "subtitle"):
                    # For subtitles, verify the authoritative captioned output path in the current subtitle step output.
                    # Do not use video.output_path as a substitute; it identifies the rendered input video.
                    curr_captioned = None
                    if st is not None and isinstance(st.output, dict):
                        curr_captioned = st.output.get(
                            "captioned_video_path"
                        ) or st.output.get("subtitles", {}).get("captioned_video_path")
                    if curr_captioned != str(gen_file):
                        is_authoritative = False

                # Verify the step's current execution identity where available:
                if (
                    expected_execution_id
                    and st is not None
                    and isinstance(st.output, dict)
                ):
                    curr_exec = st.output.get("meta", {}).get("execution_id")
                    if curr_exec and curr_exec != str(expected_execution_id):
                        is_authoritative = False

                if not is_authoritative:
                    # Output was superseded or invalidated before canonical file replacement!
                    # Do NOT replace final_p. Return gen_file path.
                    return str(gen_file)
        except Exception:
            return str(gen_file)

    try:
        final_p.parent.mkdir(parents=True, exist_ok=True)
        tmp_canon = video_dir / f"tmp_canon_{uuid.uuid4().hex[:8]}.mp4"
        shutil.copyfile(str(gen_file), str(tmp_canon))
        os.replace(str(tmp_canon), str(final_p))
    except Exception:
        pass

    return str(final_p)


def atomic_promote_audio_remux(
    *,
    temp_uncaptioned_path: Path | str,
    final_uncaptioned_path: Path | str,
    temp_captioned_path: Path | str | None,
    final_captioned_path: Path | str | None,
    session: Any,
    video_id: Any,
    expected_hash: str | None,
    expected_style_id: str | None,
    expected_audio_plan_hash: str | None,
    expected_execution_id: str | None = None,
    expected_job_id: Any = None,
    expected_lease_token: Any = None,
    expected_image_revision_fingerprint: str | None = None,
) -> tuple[str, str | None]:
    """Atomically promote remuxed uncaptioned (and optional captioned) MP4 outputs under one DB lock.

    Guarantees:
    - Neither canonical MP4 is touched until DB fencing & commit succeed.
    - Rejects stale/superseded jobs if visual style, storyboard audio plan, step staleness,
      or worker lease token changed concurrently.
    - Updates both render and subtitles authoritative generation paths in the exact same DB transaction
      so uncaptioned and captioned outputs can never expose mismatched soundtrack generations.
    """
    ensure_active()
    import os
    import shutil
    import uuid
    from datetime import datetime, timezone
    from pathlib import Path
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified
    from .audio.remux import compute_audio_plan_identity_hash
    from .models import PipelineJob
    from .steps.render import PipelineError
    from .styles import canonical_snapshot_hash

    temp_u = Path(temp_uncaptioned_path)
    final_u = Path(final_uncaptioned_path)
    if not temp_u.is_file() or temp_u.stat().st_size == 0:
        raise PipelineError(f"Remuxed uncaptioned output '{temp_u}' is empty or missing")

    has_cap = temp_captioned_path is not None and final_captioned_path is not None
    temp_c = Path(temp_captioned_path) if has_cap else None
    final_c = Path(final_captioned_path) if has_cap else None
    if has_cap and (temp_c is None or not temp_c.is_file() or temp_c.stat().st_size == 0):
        raise PipelineError(f"Remuxed captioned output '{temp_c}' is empty or missing")

    video_dir = final_u.parent
    gen_dir = video_dir / "generations"
    gen_dir.mkdir(parents=True, exist_ok=True)

    tag = (expected_audio_plan_hash or uuid.uuid4().hex)[:8]
    uid = uuid.uuid4().hex[:8]
    gen_u = gen_dir / f"render_audio_{tag}_{uid}.mp4"
    gen_c = (gen_dir / f"subtitles_audio_{tag}_{uid}.mp4") if has_cap else None

    shutil.move(str(temp_u), str(gen_u))
    if has_cap and temp_c is not None and gen_c is not None:
        shutil.move(str(temp_c), str(gen_c))

    def _cleanup_gens() -> None:
        gen_u.unlink(missing_ok=True)
        if gen_c is not None:
            gen_c.unlink(missing_ok=True)

    if session is not None:
        try:
            locked_vid = acquire_video_publication_lock(session, video_id)
            if locked_vid is not None:
                curr_hash = canonical_snapshot_hash(getattr(locked_vid, "visual_style_snapshot", None))
                curr_id = getattr(locked_vid, "visual_style_id", None)
                render_st = next((s for s in (locked_vid.steps or []) if s.name == "render"), None)
                sub_st = next((s for s in (locked_vid.steps or []) if s.name in ("subtitles", "subtitle")), None)
                sb_st = next((s for s in (locked_vid.steps or []) if s.name == "storyboard"), None)

                curr_audio_hash = compute_audio_plan_identity_hash(
                    sb_st.output if (sb_st and isinstance(sb_st.output, dict)) else None
                )

                # Verify worker lease fencing if job context is attached
                lease_revoked = False
                if expected_job_id is not None and expected_lease_token is not None:
                    job_row = session.scalar(
                        select(PipelineJob).where(
                            PipelineJob.id == expected_job_id,
                            PipelineJob.step_name == "render",
                            PipelineJob.lease_token == expected_lease_token,
                            PipelineJob.status == "running",
                            PipelineJob.lease_expires_at > datetime.now(timezone.utc),
                        )
                    )
                    if job_row is None:
                        lease_revoked = True

                if (
                    lease_revoked
                    or (expected_hash and curr_hash != expected_hash)
                    or (expected_style_id and curr_id != expected_style_id)
                    or (expected_audio_plan_hash and curr_audio_hash != expected_audio_plan_hash)
                    or (render_st is not None and getattr(render_st, "status", None) == "stale")
                ):
                    _cleanup_gens()
                    session.rollback()
                    raise PipelineError(
                        "Audio regeneration job was superseded by a concurrent audio, motion, or visual change; output discarded"
                    )
                if expected_image_revision_fingerprint is not None and _image_revision_fingerprint(locked_vid) != expected_image_revision_fingerprint:
                    _cleanup_gens()
                    session.rollback()
                    raise PipelineError("Render job was superseded by an image revision change; output discarded")

                # Atomically update authoritative generation pointers for render AND subtitles
                locked_vid.output_path = str(gen_u)
                if render_st is not None:
                    rout = dict(render_st.output) if isinstance(render_st.output, dict) else {}
                    rout["video_path"] = str(gen_u)
                    if isinstance(rout.get("render"), dict):
                        r_inner = dict(rout["render"])
                        r_inner["video_path"] = str(gen_u)
                        rout["render"] = r_inner
                    rmeta = dict(rout.get("meta")) if isinstance(rout.get("meta"), dict) else {}
                    if expected_execution_id:
                        rmeta["execution_id"] = str(expected_execution_id)
                    if expected_audio_plan_hash:
                        rmeta["audio_plan_identity_hash"] = expected_audio_plan_hash
                    rout["meta"] = rmeta
                    render_st.output = rout
                    flag_modified(render_st, "output")

                if has_cap and gen_c is not None and sub_st is not None:
                    sout = dict(sub_st.output) if isinstance(sub_st.output, dict) else {}
                    sub_inner = dict(sout.get("subtitles")) if isinstance(sout.get("subtitles"), dict) else {}
                    sub_inner["captioned_video_path"] = str(gen_c)
                    try:
                        sub_inner["captioned_file"] = str(gen_c.relative_to(video_dir.parent))
                    except ValueError:
                        sub_inner["captioned_file"] = gen_c.name
                    if isinstance(sub_inner.get("visual_provenance"), dict):
                        vp = dict(sub_inner["visual_provenance"])
                        vp["captioned_video_path"] = str(gen_c)
                        from .audio.inspector import compute_file_checksum
                        vp["captioned_file_sha256"] = compute_file_checksum(gen_c)
                        sub_inner["visual_provenance"] = vp
                    sout["subtitles"] = sub_inner
                    sout["captioned_video_path"] = str(gen_c)
                    smeta = dict(sout.get("meta")) if isinstance(sout.get("meta"), dict) else {}
                    smeta["captioned_burned"] = True
                    smeta["audio_remuxed"] = True
                    if expected_audio_plan_hash:
                        smeta["audio_plan_identity_hash"] = expected_audio_plan_hash
                    sout["meta"] = smeta
                    sub_st.output = sout
                    flag_modified(sub_st, "output")
                    if sub_st.status in ("stale", "awaiting_approval"):
                        sub_st.status = "done"
                elif not has_cap and sub_st is not None and sub_st.status in ("done", "awaiting_approval"):
                    sub_st.status = "stale"
                    if isinstance(sub_st.output, dict):
                        sout = dict(sub_st.output)
                        sout["captioned_video_path"] = None
                        if isinstance(sout.get("subtitles"), dict):
                            sub_inner = dict(sout["subtitles"])
                            sub_inner["captioned_file"] = None
                            sub_inner["captioned_video_path"] = None
                            sout["subtitles"] = sub_inner
                        if isinstance(sout.get("meta"), dict):
                            smeta = dict(sout["meta"])
                            smeta["captioned_burned"] = False
                            sout["meta"] = smeta
                        sub_st.output = sout
                        flag_modified(sub_st, "output")

            ensure_active()
            session.commit()
        except PipelineError:
            raise
        except Exception as exc:
            _cleanup_gens()
            session.rollback()
            raise PipelineError(f"Database commit failed during audio remux promotion: {exc}") from exc

    # Update canonical convenience MP4 pointers atomically AFTER DB commit
    try:
        final_u.parent.mkdir(parents=True, exist_ok=True)
        tmp_cu = video_dir / f"tmp_canon_u_{uuid.uuid4().hex[:8]}.mp4"
        shutil.copyfile(str(gen_u), str(tmp_cu))
        os.replace(str(tmp_cu), str(final_u))
        if has_cap and gen_c is not None and final_c is not None:
            tmp_cc = video_dir / f"tmp_canon_c_{uuid.uuid4().hex[:8]}.mp4"
            shutil.copyfile(str(gen_c), str(tmp_cc))
            os.replace(str(tmp_cc), str(final_c))
    except Exception:
        pass

    return str(gen_u), (str(gen_c) if gen_c is not None else None)
