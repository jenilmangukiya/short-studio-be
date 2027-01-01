"""Comprehensive Phase 3G.2E regression & scalability tests.

Covers all Phase 3G.2E deliverables without live LLM calls, network requests,
or mutations to production audio library / database state:
1. Sidechain ducking tail preservation (real FFmpeg across multiple durations,
   repeated runs, trailing narration silence, music + ambience fade-outs,
   exact sample count preservation, and 0-sample sync).
2. Monotonic step revision numbering & unambiguous rollback across all 4
   affected lifecycle paths (`complete_job`, `update_step_content`,
   `rollback_step`, `request_audio_regeneration`).
3. Stale `job.error` clearing on successful retry completion in `complete_job`
   while preserving errors on retries and dead-letter failures.
4. Audio planner prompt context completeness (`build_audio_plan_prompt`):
   untruncated visual_description, environment time_of_day & persistent_props,
   secondary beat motion `[camera: ...]`, pre-VO and post-VO support, and
   exclusion of final_prompt / art palette / catalog metadata.
5. Multiple music section handling (single bed, multi-section custom_music,
   intentional overlap, omit_music, music_only, and non-stacking Video Bible
   promotion in both delegation and degraded fallback).
6. Real-catalog offline resolver regressions (non-mutating against the 94-asset
   local library) covering token normalization, primary-vs-environment scoring,
   contextual safety guards, explicit wildlife requests, and diverse scenarios.
7. 125-second rich soundtrack scalability stress test (real FFmpeg in isolated
   tmp_path) exercising >16 SFX on one bus (proving hierarchical chunking),
   sequential + overlapping music sections, overlapping ambience, quiet
   interval, repeated_events clip reuse, simultaneous SFX attenuation, exact
   sample counts on all 4 buses, and AAC 192k peak ceiling <= -1.0 dBTP.
"""

from __future__ import annotations

import copy
import math
import subprocess
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile as sf
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.audio.ai_planner import (
    AudioPlanningLLMOutput,
    build_audio_plan_prompt,
    get_available_sound_lines,
    load_audio_plan_prompt_template,
    plan_and_resolve_audio_for_storyboard,
)
from app.audio.catalog import (
    AudioLibraryCatalog,
    _normalize_token,
    split_positive_and_negated_terms,
)
from app.audio.inspector import compute_file_checksum, measure_stereo_audio
from app.audio.mixer import AudioMixConfig, AudioMixer
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioItem,
    ResolvedAudioPlan,
    ResolvedPlaybackPlan,
    build_effective_audio_intentions,
)
from app.audio.processor import (
    AudioProcessor,
    CANONICAL_SAMPLE_RATE,
    seconds_to_samples,
)
from app.steps.video_bible import load_prompt_template as load_video_bible_prompt_template
from app.audio.resolver import AudioResolver, check_contextual_suitability
from app.audio.timeline import (
    AudioTimelineResolver,
    AudioTimingContext,
    BeatTimingInterval,
    SceneTimingInterval,
)
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
)
from app.config import settings as app_settings
from app.db import Base
from app.llm.base import LLMError, LLMResult
from app.models import Channel, User, Video, VideoStep, VideoStepRevision
from app.pipeline import (
    LEGACY_EIGHT_STEPS,
    init_steps,
    record_revision,
    request_audio_regeneration,
    rollback_step,
    update_step_content,
)
from app.queue.engine import claim_next_job, complete_job, enqueue_step_job, fail_job


# ---------------------------------------------------------------------------
# Helpers: Synthetic Stereo Signals & Isolated Catalogs / DB
# ---------------------------------------------------------------------------


def _register_synth(
    catalog: AudioLibraryCatalog,
    *,
    asset_id: str,
    asset_type: str,
    rel_path: str,
    samples: np.ndarray,
    tags: list[str] | None = None,
    moods: list[str] | None = None,
    environments: list[str] | None = None,
    events: list[str] | None = None,
    loop_suitable: bool | None = None,
    sample_rate: int = CANONICAL_SAMPLE_RATE,
) -> AudioAsset:
    abs_path = catalog.library_dir / rel_path
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(abs_path, samples, sample_rate, subtype="FLOAT")
    dur = round(len(samples) / float(sample_rate), 4)
    ch = 1 if samples.ndim == 1 else int(samples.shape[1])
    meas = measure_stereo_audio(abs_path, target_sample_rate=sample_rate)
    asset = AudioAsset(
        id=asset_id,
        name=asset_id.replace("_", " ").title(),
        asset_type=asset_type,  # type: ignore[arg-type]
        description=f"Synthetic Phase 3G.2E asset {asset_id}",
        tags=tags or [asset_type],
        moods=moods or ["neutral"],
        environments=environments or [],
        events=events or [],
        technical=AudioTechnicalMetadata(
            path=rel_path,
            format="wav",
            duration_seconds=dur,
            sample_rate=sample_rate,
            channels=ch,
            file_size_bytes=abs_path.stat().st_size,
            checksum=compute_file_checksum(abs_path),
            loudness=AudioLoudness(
                integrated_lufs=meas.integrated_lufs,
                rms_dbfs=meas.rms_dbfs,
                sample_peak_dbfs=meas.sample_peak_dbfs,
                true_peak_dbtp=meas.true_peak_dbtp,
            ),
            loop_suitable=(
                loop_suitable
                if loop_suitable is not None
                else (asset_type in ("music", "ambience"))
            ),
            loop_verified=False,
        ),
        license=AudioLicense(
            acquisition_method="manual",
            source_provider="synthetic_test",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            attribution_required=False,
            verification_status="verified",
            verification_date="2026-12-03",
        ),
    )
    catalog.register_asset(asset, check_file_on_disk=True)
    return asset


def _make_tone_stereo(
    duration_s: float,
    freqs: tuple[float, ...],
    amp: float = 0.22,
    sr: int = CANONICAL_SAMPLE_RATE,
    seed: int = 0,
    noise_amp: float = 0.0,
) -> np.ndarray:
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    sig = np.zeros(n, dtype=np.float64)
    for i, f in enumerate(freqs):
        sig += (amp / max(1, len(freqs))) * np.sin(2.0 * math.pi * f * t + 0.37 * i)
    if noise_amp > 0.0:
        rng = np.random.default_rng(seed)
        sig += noise_amp * rng.standard_normal(n)
    sig = np.clip(sig, -0.95, 0.95).astype(np.float32)
    return np.column_stack([sig, sig])


def _make_transient_sfx(
    duration_s: float,
    freq: float,
    amp: float = 0.35,
    sr: int = CANONICAL_SAMPLE_RATE,
) -> np.ndarray:
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    env = np.exp(-t * (5.5 / max(duration_s, 0.1))) * np.minimum(1.0, t / 0.01)
    sig = (amp * env * np.sin(2.0 * math.pi * freq * t)).astype(np.float32)
    return np.column_stack([sig, sig])


def _make_resolved_item(
    *,
    intention_id: str,
    asset: AudioAsset,
    anchor: AudioTimingAnchor,
    behavior: str = "continuous",
    duration_mode: str = "match_anchor",
    prominence: str = "subtle",
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    repeat_anchors: list[AudioTimingAnchor] | None = None,
    loop_strategy: str | None = None,
) -> ResolvedAudioItem:
    rep_anchors = list(repeat_anchors or [])
    rep_count = len(rep_anchors) if rep_anchors else None
    resolved_loop = (
        loop_strategy
        if loop_strategy is not None
        else ("crossfade_loop" if behavior in ("continuous", "loop_or_extend") else "none")
    )
    xf_sec = 1.5 if resolved_loop == "crossfade_loop" else None
    return ResolvedAudioItem(
        intention=AudioIntention(
            intention_id=intention_id,
            asset_type=asset.asset_type,
            description=f"Test cue {intention_id}",
            anchor=anchor,
            playback=AudioPlaybackIntent(
                behavior=behavior,  # type: ignore[arg-type]
                duration_mode=duration_mode,  # type: ignore[arg-type]
                fade_in_seconds=fade_in,
                fade_out_seconds=fade_out,
                crossfade_seconds=xf_sec,
                repeat_count=rep_count,
                repeat_anchors=rep_anchors,
            ),
            prominence=prominence,  # type: ignore[arg-type]
        ),
        status="resolved",
        selected_asset_id=asset.id,
        selected_asset_path=asset.technical.path,
        selected_asset_checksum=asset.technical.checksum,
        selected_asset_duration_seconds=asset.technical.duration_seconds,
        playback_plan=ResolvedPlaybackPlan(
            behavior=behavior,  # type: ignore[arg-type]
            duration_mode=duration_mode,  # type: ignore[arg-type]
            loop_strategy=resolved_loop,  # type: ignore[arg-type]
            fade_in_seconds=fade_in,
            fade_out_seconds=fade_out,
            crossfade_seconds=xf_sec,
            prominence=prominence,  # type: ignore[arg-type]
            repeat_count=rep_count,
            repeat_anchors=rep_anchors,
        ),
    )


def _make_sqlite_db() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return Session(engine)


def _seed_video_with_storyboard(db: Session, *, require_approval: bool = True) -> tuple[Video, VideoStep]:
    user = User(email=f"test_{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
    db.add(user)
    db.flush()
    channel = Channel(
        user_id=user.id,
        name="Test Channel",
        settings={"require_approval": require_approval},
    )
    db.add(channel)
    db.flush()
    video = Video(
        channel_id=channel.id,
        topic="Antarctic Expedition",
        status="in_progress",
    )
    db.add(video)
    db.flush()
    init_steps(db, video, steps=LEGACY_EIGHT_STEPS)
    db.flush()
    step_by_name = {s.name: s for s in video.steps}

    # Seed prerequisite done steps
    step_by_name["creative_direction"].status = "done"
    step_by_name["creative_direction"].output = {"creative_direction": {"tone": "Bleak documentary"}}
    step_by_name["script"].status = "done"
    step_by_name["script"].output = {"script": {"narration": "Ice closed around the wooden hull."}}
    step_by_name["video_bible"].status = "done"
    step_by_name["video_bible"].output = {
        "video_bible": {
            "summary": "Antarctic ship trapped in sea ice.",
            "audio_direction": {
                "use_background_music": True,
                "music_cues": [
                    {
                        "section": "entire_video",
                        "description": "Minimal dark ambient drone",
                        "moods": ["tense", "dark"],
                        "energy": "low",
                        "musical_characteristics": ["dark", "ambient", "drone", "minimal"],
                    }
                ],
                "ambient_layers": [],
                "sound_design_preferences": "Sparse natural documentary restraint.",
            },
        }
    }

    sb_step = step_by_name["storyboard"]
    sb_step.status = "done"
    sb_step.output = {
        "storyboard": {
            "scenes": [
                {
                    "index": 1,
                    "narration": "Ice closed around the wooden hull.",
                    "visual_beats": [
                        {
                            "id": "beat_1_1",
                            "order": 1,
                            "visual_description": "Wide shot of a wooden ship locked in Antarctic ice.",
                            "narration_text": "Ice closed around the wooden hull.",
                            "est_seconds": 4.0,
                            "motion": {"movement": "slow_push_in", "intensity": "subtle"},
                        }
                    ],
                }
            ],
            "audio_intentions": [],
            "resolved_audio_plan": ResolvedAudioPlan(
                schema_version=2,
                intentional_silence=False,
                items=[],
            ).model_dump(mode="json"),
        },
        "meta": {"audio_plan_source": "canonical_ai_planner"},
    }
    record_revision(db, sb_step, sb_step.output)
    db.commit()
    db.refresh(video)
    db.refresh(sb_step)
    return video, sb_step


# ---------------------------------------------------------------------------
# 1. Sidechain Audio Tail Preservation (Real FFmpeg)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("duration_s", [8.0, 20.0])
def test_sidechain_ducking_preserves_exact_sample_count_and_fade_tail(
    tmp_path: Path, duration_s: float
) -> None:
    """Real FFmpeg regression: sidechaincompress must never truncate music/ambience tails."""
    sr = CANONICAL_SAMPLE_RATE
    total_samples = seconds_to_samples(duration_s, sr)
    cat = AudioLibraryCatalog(tmp_path / f"lib_{int(duration_s)}")

    mus = _register_synth(
        cat,
        asset_id="mus_tail",
        asset_type="music",
        rel_path="music/mus_tail.wav",
        samples=_make_tone_stereo(duration_s + 2.0, (110.0, 165.0), amp=0.20, sr=sr),
    )
    amb1 = _register_synth(
        cat,
        asset_id="amb_tail_a",
        asset_type="ambience",
        rel_path="ambience/amb_tail_a.wav",
        samples=_make_tone_stereo(duration_s + 2.0, (240.0,), amp=0.14, sr=sr, noise_amp=0.03, seed=11),
    )
    amb2 = _register_synth(
        cat,
        asset_id="amb_tail_b",
        asset_type="ambience",
        rel_path="ambience/amb_tail_b.wav",
        samples=_make_tone_stereo(duration_s + 2.0, (360.0,), amp=0.12, sr=sr, noise_amp=0.02, seed=22),
    )

    # Narration: speech up to (duration_s - 2.0s), then trailing narration silence
    nar = np.zeros((total_samples, 2), dtype=np.float32)
    speech_end = seconds_to_samples(duration_s - 2.0, sr)
    t = np.arange(speech_end, dtype=np.float64) / sr
    voice = (
        0.30 * np.sin(2.0 * math.pi * 210.0 * t) * (0.6 + 0.4 * np.sin(2.0 * math.pi * 2.5 * t))
    ).astype(np.float32)
    nar[:speech_end, 0] = voice
    nar[:speech_end, 1] = voice
    # Zero-latency sync pilot impulse inside trailing silence (1.5s before end)
    pilot_sample = total_samples - seconds_to_samples(1.5, sr)
    nar[pilot_sample, :] = 0.65
    nar_path = tmp_path / f"nar_{int(duration_s)}.wav"
    sf.write(nar_path, nar, sr, subtype="PCM_16")

    half = duration_s * 0.5
    ctx = AudioTimingContext(
        narration_duration_seconds=duration_s,
        output_video_duration_seconds=duration_s,
        scenes=[
            SceneTimingInterval(scene_index=1, start_time=0.0, end_time=half),
            SceneTimingInterval(scene_index=2, start_time=half, end_time=duration_s),
        ],
    )
    plan = ResolvedAudioPlan(
        schema_version=2,
        items=[
            _make_resolved_item(
                intention_id="mus_bed",
                asset=mus,
                anchor=AudioTimingAnchor(kind="entire_video"),
                behavior="continuous",
                duration_mode="match_anchor",
                prominence="subtle",
                fade_in=0.5,
                fade_out=2.0,
            ),
            _make_resolved_item(
                intention_id="amb_bed_1",
                asset=amb1,
                anchor=AudioTimingAnchor(kind="entire_video"),
                behavior="continuous",
                duration_mode="match_anchor",
                prominence="subtle",
                fade_in=0.4,
                fade_out=2.0,
            ),
            _make_resolved_item(
                intention_id="amb_bed_2",
                asset=amb2,
                anchor=AudioTimingAnchor(kind="scene_duration", scene_index=2),
                behavior="continuous",
                duration_mode="match_anchor",
                prominence="background",
                fade_in=0.3,
                fade_out=1.8,
            ),
        ],
    )
    timeline = AudioTimelineResolver(catalog=cat).resolve_timeline(plan, ctx)
    proc_res = AudioProcessor(catalog=cat).process_timeline(
        timeline, work_dir=tmp_path / f"proc_{int(duration_s)}"
    )

    mixer = AudioMixer(AudioMixConfig())
    # Repeat 3x to catch non-deterministic FFmpeg filtergraph threading truncation
    for run_idx in range(3):
        out_wav = tmp_path / f"mixed_{int(duration_s)}_run{run_idx}.wav"
        res = mixer.mix_soundtrack(
            narration_path=nar_path,
            processing_result=proc_res,
            output_path=out_wav,
        )
        assert res.status == "mixed"
        assert res.final_pcm_measurements is not None
        assert res.final_pcm_measurements.sample_count == total_samples

        bus_map = res.bus_measurements
        for bed_bus in ("music", "ambience"):
            assert bus_map[bed_bus].pre_duck_measurements is not None
            assert bus_map[bed_bus].post_duck_measurements is not None
            assert bus_map[bed_bus].pre_duck_measurements.sample_count == total_samples
            assert bus_map[bed_bus].post_duck_measurements.sample_count == total_samples

        # Verify fade-out tail (final 0.9s .. 0.15s) is genuinely present and non-silent,
        # and pilot impulse stayed at exact sample offset (0-sample sync drift).
        audio, out_sr = sf.read(out_wav, dtype="float32")
        assert out_sr == sr
        assert len(audio) == total_samples
        tail_slice = audio[
            total_samples - seconds_to_samples(0.9, sr) : total_samples - seconds_to_samples(0.15, sr)
        ]
        tail_rms = float(np.sqrt(np.mean(tail_slice**2)))
        assert tail_rms > 1e-4, f"Expected non-silent music/ambience fade-out tail, got rms={tail_rms}"

        win = np.abs(audio[pilot_sample - 40 : pilot_sample + 41, 0])
        assert int(np.argmax(win)) == 40


# ---------------------------------------------------------------------------
# 2. Revision Numbering & Unambiguous Rollback Across All 4 Lifecycle Paths
# ---------------------------------------------------------------------------


def test_record_revision_strictly_monotonic_across_all_lifecycle_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify unique monotonic revision numbering across complete_job, update_step_content,
    rollback_step, and request_audio_regeneration (re_resolve & update_intentions)."""
    db = _make_sqlite_db()
    cat = AudioLibraryCatalog(tmp_path / "rev_lib")
    _register_synth(
        cat,
        asset_id="mus_dark_drone",
        asset_type="music",
        rel_path="music/mus_dark_drone.wav",
        samples=_make_tone_stereo(4.0, (110.0,), amp=0.18),
        tags=["dark", "ambient", "drone", "minimal", "instrumental"],
        moods=["tense", "dark"],
    )
    monkeypatch.setattr(app_settings, "audio_library_dir", str(cat.library_dir))

    video, sb_step = _seed_video_with_storyboard(db, require_approval=False)
    assert [r.version for r in sb_step.revisions] == [1]

    # Path A: complete_job (audio-plan-only regeneration) -> v2
    sb_step.output = {
        **sb_step.output,
        "_pending_audio_plan_regeneration": {"requested_at": "2026-12-03T12:00:00Z"},
    }
    db.commit()
    job = enqueue_step_job(db, video.id, "storyboard", run_all=False)
    claimed = claim_next_job(db, worker_id="w-rev")
    assert claimed is not None
    _, lease = claimed
    v2_output = copy.deepcopy(sb_step.output)
    v2_output.pop("_pending_audio_plan_regeneration", None)
    v2_output["storyboard"]["audio_intentions"] = [
        AudioIntention(
            intention_id="mus_v2",
            asset_type="music",
            description="Dark ambient drone",
            identity_tags=["dark", "ambient", "drone"],
            moods=["tense"],
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            prominence="subtle",
        ).model_dump(mode="json")
    ]
    assert complete_job(db, job.id, lease, v2_output) is True

    # Path B: update_step_content (storyboard edit) -> v3
    updated_sb = copy.deepcopy(sb_step.output["storyboard"])
    updated_sb["scenes"][0]["visual_beats"][0]["motion"] = {"movement": "static", "intensity": "subtle"}
    update_step_content(db, video, "storyboard", {"storyboard": updated_sb})

    # Seed completed downstream steps so request_audio_regeneration can run cleanly
    step_by_name = {s.name: s for s in video.steps}
    step_by_name["images"].status = "done"
    step_by_name["images"].output = {"images": []}
    step_by_name["voiceover"].status = "done"
    step_by_name["voiceover"].output = {"voiceover": {"total_duration_seconds": 4.0}}
    step_by_name["render"].status = "done"
    step_by_name["render"].output = {"render": {"file": "dummy.mp4"}}
    db.commit()

    # Path C: request_audio_regeneration (mode="re_resolve") -> records pre/post snapshots
    fake_elig = MagicMock(eligible=True, reason="ok")
    with patch("app.steps.render.check_video_audio_remux_eligibility", return_value=fake_elig):
        job_c = request_audio_regeneration(db, video, mode="re_resolve")
        # Finish the enqueued render job before Path D
        claimed_c = claim_next_job(db, worker_id="w-rev-c")
        assert claimed_c is not None
        assert complete_job(db, job_c.id, claimed_c[1], {"render": {"file": "dummy_c.mp4"}}) is True

        # Path D: request_audio_regeneration (mode="update_intentions") -> records pre/post snapshots
        new_intent = AudioIntention(
            intention_id="mus_v5",
            asset_type="music",
            description="Minimal dark drone underscore",
            identity_tags=["dark", "ambient", "drone", "minimal"],
            moods=["dark"],
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            prominence="background",
        ).model_dump(mode="json")
        job_d = request_audio_regeneration(
            db,
            video,
            mode="update_intentions",
            audio_intentions=[new_intent],
        )
        claimed_d = claim_next_job(db, worker_id="w-rev-d")
        assert claimed_d is not None
        assert complete_job(db, job_d.id, claimed_d[1], {"render": {"file": "dummy_d.mp4"}}) is True

    # Inspect recorded revisions before rollback: must be strictly 1..N with ZERO duplicates!
    revs_before_rb = list(
        db.scalars(
            select(VideoStepRevision)
            .where(VideoStepRevision.step_id == sb_step.id)
            .order_by(VideoStepRevision.version.asc())
        ).all()
    )
    vers_before_rb = [r.version for r in revs_before_rb]
    assert vers_before_rb == list(range(1, len(vers_before_rb) + 1))
    assert len(vers_before_rb) >= 6

    # Find exact revision numbers for mus_v2 and mus_v5 (each must be unique!)
    v2_ver = next(
        r.version
        for r in revs_before_rb
        if (r.output.get("storyboard", {}).get("audio_intentions") or [{}])[0].get("intention_id") == "mus_v2"
    )
    v5_ver = next(
        r.version
        for r in revs_before_rb
        if (r.output.get("storyboard", {}).get("audio_intentions") or [{}])[0].get("intention_id") == "mus_v5"
    )
    assert v2_ver < v5_ver

    # Path E: rollback_step to v2_ver -> unambiguously restores mus_v2 and appends monotonic revisions
    rollback_step(db, video, "storyboard", v2_ver)
    db.refresh(sb_step)
    assert sb_step.output["storyboard"]["audio_intentions"][0]["intention_id"] == "mus_v2"

    # Rollback to v5_ver -> unambiguously restores mus_v5
    rollback_step(db, video, "storyboard", v5_ver)
    db.refresh(sb_step)
    assert sb_step.output["storyboard"]["audio_intentions"][0]["intention_id"] == "mus_v5"

    db_versions_after = list(
        db.scalars(
            select(VideoStepRevision.version)
            .where(VideoStepRevision.step_id == sb_step.id)
            .order_by(VideoStepRevision.version.asc())
        ).all()
    )
    assert db_versions_after == list(range(1, len(db_versions_after) + 1))
    assert len(set(db_versions_after)) == len(db_versions_after)
    assert len(db_versions_after) > len(vers_before_rb)


# ---------------------------------------------------------------------------
# 3. Stale Job Error Clearing on Retry Success
# ---------------------------------------------------------------------------


def test_complete_job_clears_stale_error_after_retry_but_preserves_on_failure() -> None:
    """Attempt 1 failure records job.error; Attempt 2 completion clears job.error=None."""
    db = _make_sqlite_db()
    video, _ = _seed_video_with_storyboard(db, require_approval=False)

    job = enqueue_step_job(db, video.id, "images", run_all=False, max_attempts=3)
    claimed1 = claim_next_job(db, worker_id="w-1")
    assert claimed1 is not None
    _, lease1 = claimed1
    assert fail_job(db, job.id, lease1, "Transient remux timeout on attempt 1", base_retry_delay_seconds=0) is True

    db.refresh(job)
    assert job.status == "queued"
    assert job.attempts == 1
    assert job.error == "Transient remux timeout on attempt 1"

    # Attempt 2 succeeds -> stale error must be cleared
    claimed2 = claim_next_job(db, worker_id="w-2")
    assert claimed2 is not None
    _, lease2 = claimed2
    assert complete_job(db, job.id, lease2, {"images": []}) is True

    db.refresh(job)
    assert job.status == "completed"
    assert job.attempts == 2
    assert job.error is None

    # Separate job that exhausts retries must preserve its terminal error
    job_dl = enqueue_step_job(db, video.id, "voiceover", run_all=False, max_attempts=1)
    claimed_dl = claim_next_job(db, worker_id="w-3")
    assert claimed_dl is not None
    _, lease_dl = claimed_dl
    assert fail_job(db, job_dl.id, lease_dl, "Permanent TTS failure", base_retry_delay_seconds=0) is True
    db.refresh(job_dl)
    assert job_dl.status == "dead_letter"
    assert job_dl.error == "Permanent TTS failure"


# ---------------------------------------------------------------------------
# 4. Planner Context Completeness (`build_audio_plan_prompt`)
# ---------------------------------------------------------------------------


def test_build_audio_plan_prompt_includes_full_context_and_excludes_visual_leakage() -> None:
    """Verify full visual_description (>180 chars), environment time_of_day & persistent_props,
    secondary beat motion, pre-VO and post-VO support, and zero final_prompt/palette leakage."""
    long_visual_desc = (
        "Close-up tracking shot along the frost-rimed oak deck of the ship as massive pressure ridges "
        "of Antarctic sea ice buckle upward against the port hull, snapping rigging taut while spindrift "
        "whips past a brass compass housing and lantern glowing faintly in the polar twilight — "
        "TAIL_MARKER_PAST_240_CHARS_PRESERVED_COMPLETELY."
    )
    assert len(long_visual_desc) > 240

    scenes = [
        {
            "index": 1,
            "est_seconds": 5.2,
            "narration": "The hull groaned as the pack ice tightened its grip.",
            "visual_beats": [
                {
                    "id": "beat_1_1",
                    "order": 1,
                    "visual_description": long_visual_desc,
                    "narration_text": "The hull groaned as the pack ice tightened its grip.",
                    "motion": {"movement": "push_in", "intensity": "dramatic"},
                    "final_prompt": "SECRET_FINAL_PROMPT_SHOULD_NOT_LEAK 8k cinematic teal orange",
                }
            ],
        }
    ]
    video_bible = {
        "summary": "Expedition trapped in Antarctic ice.",
        "visual_style": {"palette": "SECRET_COLOR_PALETTE_HEX_#112233"},
        "entities": {
            "environments": [
                {
                    "id": "env_deck",
                    "name": "Ship Deck in Pack Ice",
                    "spatial_layout": "Snow-covered wooden deck surrounded by jagged frozen sea.",
                    "time_of_day": "Antarctic winter dusk",
                    "persistent_props": ["frost-covered wooden hull", "taut frozen rigging", "brass lantern"],
                }
            ],
        },
        "audio_direction": {
            "use_background_music": True,
            "music_cues": [],
            "ambient_layers": [],
            "sound_design_preferences": "Natural documentary restraint.",
        },
    }

    pre_vo_prompt, pre_ver = build_audio_plan_prompt(
        topic="The Ship That Was Crushed by Ice",
        script_narration="The hull groaned as the pack ice tightened its grip.",
        scenes=scenes,
        video_bible_data=video_bible,
        creative_direction_data={"tone": "Bleak documentary"},
        voiceover_data=None,
    )
    post_vo_prompt, post_ver = build_audio_plan_prompt(
        topic="The Ship That Was Crushed by Ice",
        script_narration="The hull groaned as the pack ice tightened its grip.",
        scenes=scenes,
        video_bible_data=video_bible,
        creative_direction_data={"tone": "Bleak documentary"},
        voiceover_data={"voiceover": {"total_duration_seconds": 5.25, "items": [{"index": 1, "duration_seconds": 5.25}]}},
    )

    assert pre_ver.startswith("audio-plan-v7:")
    assert post_ver == pre_ver

    for label, prompt in [("pre_vo", pre_vo_prompt), ("post_vo", post_vo_prompt)]:
        assert "TAIL_MARKER_PAST_240_CHARS_PRESERVED_COMPLETELY" in prompt, label
        assert "time_of_day: Antarctic winter dusk" in prompt, label
        assert "persistent_props: frost-covered wooden hull, taut frozen rigging, brass lantern" in prompt, label
        assert "[camera: push_in, dramatic]" in prompt, label
        assert "SECRET_FINAL_PROMPT_SHOULD_NOT_LEAK" not in prompt, label
        assert "SECRET_COLOR_PALETTE_HEX" not in prompt, label
        assert "audio_library" not in prompt, label

    assert "5.25s" in post_vo_prompt
    assert "Authoritative Voiceover Duration" in post_vo_prompt
    assert "Estimated Pacing Context (Pre-Voiceover)" in pre_vo_prompt


def test_adaptive_sound_design_policy_is_aligned_in_video_bible_and_audio_planner() -> None:
    """Upstream and downstream prompts support flexible, sparse, still-image-aware audio plans."""
    audio_prompt, audio_version = load_audio_plan_prompt_template()
    bible_prompt, bible_version = load_video_bible_prompt_template()

    assert audio_version.startswith("audio-plan-v7:")
    assert bible_version.startswith("vb-rules-")
    for expected in (
        "Plan the Listening Experience First",
        "SFX-led",
        "Music-led",
        "Narration-led",
        "Narration-only is valid",
        "one coherent, narration-friendly music bed",
        "Ambience is optional",
        "physical effects and storytelling accents",
        "non-diegetic storytelling accent",
        "still illustrations with camera motion",
        "not only the setting",
        "should not omit a cue merely to stay sparse",
        "Do not invent character animation, UI animation, object movement, actions, or camera movements",
        "Do not add a whoosh to every cut",
        "0.5–3 seconds is often suitable, not a fixed limit",
        "never truncate an event",
        "meaningful story change",
        "geography, historical detail, or narrative prose",
    ):
        assert expected.lower() in audio_prompt.lower(), expected

    for expected in (
        "narration-led, SFX-led, music-led",
        "prefer one coherent, narration-friendly cue for `entire_video`",
        "Music is optional",
        "a setting does not automatically need a continuous hum or noise bed",
        "physical Foley or non-diegetic storytelling accents",
    ):
        assert expected.lower() in bible_prompt.lower(), expected

    # Remove the former instruction that privileged multiple section-specific cues.
    assert "always choose `'custom_music'` whenever" not in audio_prompt.lower()


def test_available_sounds_are_optional_deduplicated_and_versioned() -> None:
    base = {
        "topic": "A careful test",
        "script_narration": "A small sound marks the discovery.",
        "scenes": [],
        "video_bible_data": None,
        "creative_direction_data": None,
        "voiceover_data": None,
    }
    prompt, version = build_audio_plan_prompt(
        **base,
        available_sounds=["Soft Whoosh", "Button Click", "Soft Whoosh", "  "],
    )
    assert "### Available Sounds (id | type | name | tags | length)" in prompt
    assert "- Button Click\n- Soft Whoosh" in prompt
    assert prompt.count("Soft Whoosh") == 1
    assert "never invent one" in prompt
    assert "`unmatched_sound_opportunities`" in prompt.splitlines()[-1]
    assert version.startswith("audio-plan-v7:")
    assert ":sounds-" in version

    changed_prompt, changed_version = build_audio_plan_prompt(
        **base,
        available_sounds=["Soft Whoosh"],
    )
    assert changed_prompt != prompt
    assert changed_version != version


def test_available_sound_lines_use_only_eligible_sfx_and_ambience(tmp_path: Path) -> None:
    catalog = AudioLibraryCatalog(tmp_path / "eligible_sfx_titles")
    samples = _make_tone_stereo(0.5, (660.0,), amp=0.12)
    _register_synth(
        catalog,
        asset_id="sfx_eligible_whoosh",
        asset_type="sfx",
        rel_path="sfx/whoosh.wav",
        samples=samples,
    )
    _register_synth(
        catalog,
        asset_id="amb_eligible_wind",
        asset_type="ambience",
        rel_path="ambience/wind.wav",
        samples=_make_tone_stereo(0.5, (990.0,), amp=0.12),
    )
    _register_synth(
        catalog,
        asset_id="mus_not_an_sfx_title",
        asset_type="music",
        rel_path="music/music.wav",
        samples=_make_tone_stereo(0.5, (770.0,), amp=0.12),
    )
    _register_synth(
        catalog,
        asset_id="sfx_unverified_click",
        asset_type="sfx",
        rel_path="sfx/click.wav",
        samples=_make_tone_stereo(0.5, (880.0,), amp=0.12),
    )
    catalog.update_asset_metadata(
        "sfx_unverified_click",
        license_updates={"verification_status": "unverified"},
    )

    titles = get_available_sound_lines(catalog)
    assert [line.split(" | ")[:3] for line in titles] == [
        ["amb_eligible_wind", "ambience", "Amb Eligible Wind"],
        ["sfx_eligible_whoosh", "sfx", "Sfx Eligible Whoosh"],
    ]


def test_storyboard_audio_planner_sends_catalog_titles_to_its_llm(tmp_path: Path) -> None:
    catalog = AudioLibraryCatalog(tmp_path / "storyboard_sfx_title_prompt")
    samples = _make_tone_stereo(0.5, (500.0,), amp=0.12)
    _register_synth(
        catalog,
        asset_id="sfx_soft_whoosh",
        asset_type="sfx",
        rel_path="sfx/whoosh.wav",
        samples=samples,
    )
    llm = MagicMock()
    llm.provider_name = "mock"
    llm.model = "mock-model"
    llm.generate_structured.return_value = LLMResult(
        output=AudioPlanningLLMOutput(
            music_decision="omit_music",
            sound_design_decision="intentional_silence",
            audio_intentions=[],
        ),
        provider="mock",
        model="mock-model",
        input_tokens=1,
        output_tokens=1,
        latency_seconds=0.01,
    )

    result = plan_and_resolve_audio_for_storyboard(
        llm=llm,
        topic="A quiet discovery",
        script_narration="She opened the box and found a letter.",
        scenes=[],
        video_bible_data={"audio_direction": {"use_background_music": False}},
        creative_direction_data=None,
        voiceover_data=None,
        audio_catalog=catalog,
    )

    sent_prompt = llm.generate_structured.call_args.kwargs["prompt"]
    assert "Sfx Soft Whoosh" in sent_prompt
    assert "### Available Sounds (" in sent_prompt
    assert result.prompt_version.startswith("audio-plan-v7:")
    assert ":sounds-" in result.prompt_version


# ---------------------------------------------------------------------------
# 5. Multiple Music Section Handling & Non-Stacking Video Bible Promotion
# ---------------------------------------------------------------------------


def test_multiple_video_bible_music_cues_never_stack_onto_entire_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple section-specific Video Bible music_cues must promote AT MOST ONE bed
    in both normal delegation and degraded fallback, while omit_music & music_only stay clean."""
    cat = AudioLibraryCatalog(tmp_path / "music_promo_lib")
    _register_synth(
        cat,
        asset_id="mus_sparse_strings",
        asset_type="music",
        rel_path="music/mus_sparse_strings.wav",
        samples=_make_tone_stereo(4.0, (110.0,), amp=0.18),
        tags=["minimal", "strings", "sparse", "ambient", "instrumental"],
        moods=["mysterious", "tense", "somber"],
    )
    monkeypatch.setattr(app_settings, "audio_library_dir", str(cat.library_dir))

    audio_dir = {
        "use_background_music": True,
        "music_cues": [
            {
                "section": "opening",
                "description": "Minimal sparse strings",
                "moods": ["mysterious"],
                "energy": "low",
                "musical_characteristics": ["minimal", "strings"],
            },
            {
                "section": "climax",
                "description": "Heavy tense cinematic percussion",
                "moods": ["tense"],
                "energy": "high",
                "musical_characteristics": ["percussion", "tense"],
            },
            {
                "section": "resolution",
                "description": "Quiet reflective solo piano",
                "moods": ["reflective"],
                "energy": "low",
                "musical_characteristics": ["piano", "reflective"],
            },
        ],
    }

    # Case 1: Direct promotion selects AT MOST ONE bed (never stacks 3)
    eff_delegated, _ = build_effective_audio_intentions(
        storyboard_intentions=[],
        video_bible_audio_direction=audio_dir,
        allow_video_bible_music_promotion=True,
    )
    music_items = [i for i in eff_delegated if i.asset_type == "music"]
    assert len(music_items) == 1
    assert music_items[0].anchor.kind == "entire_video"
    assert "minimal sparse strings" in music_items[0].description.lower()

    # Case 2: Explicit `entire_video` cue later in list is preferred over section-specific opening cue
    audio_dir_with_overall = copy.deepcopy(audio_dir)
    audio_dir_with_overall["music_cues"].append(
        {
            "section": "entire_video",
            "description": "Cohesive dark ambient underscore",
            "moods": ["somber"],
            "energy": "low",
            "musical_characteristics": ["dark", "ambient", "drone"],
        }
    )
    eff_overall, _ = build_effective_audio_intentions(
        storyboard_intentions=[],
        video_bible_audio_direction=audio_dir_with_overall,
        allow_video_bible_music_promotion=True,
    )
    overall_music = [i for i in eff_overall if i.asset_type == "music"]
    assert len(overall_music) == 1
    assert "dark ambient" in overall_music[0].description.lower()

    # Case 3: Degraded fallback via canonical planner NEVER stacks multiple Video Bible music cues
    failing_llm = MagicMock()
    failing_llm.generate_structured.side_effect = LLMError("Simulated planner outage")
    scenes = [
        {
            "index": 1,
            "narration": "A ship entered the frozen sea.",
            "visual_beats": [
                {"id": "beat_1_1", "order": 1, "visual_description": "Ship in ice.", "narration_text": "A ship entered the frozen sea."}
            ],
        }
    ]
    res_fb = plan_and_resolve_audio_for_storyboard(
        llm=failing_llm,
        topic="Antarctic Expedition",
        script_narration="A ship entered the frozen sea.",
        scenes=scenes,
        video_bible_data={"audio_direction": audio_dir},
        creative_direction_data=None,
        voiceover_data=None,
        audio_catalog=cat,
    )
    assert res_fb.outcome == "degraded_fallback"
    fb_music = [i for i in res_fb.effective_intentions if i.asset_type == "music"]
    assert len(fb_music) == 1
    assert fb_music[0].anchor.kind == "entire_video"

    # Case 4: omit_music suppresses Video Bible music promotion cleanly
    eff_omit, _ = build_effective_audio_intentions(
        storyboard_intentions=[],
        video_bible_audio_direction=audio_dir,
        allow_video_bible_music_promotion=False,
    )
    assert [i for i in eff_omit if i.asset_type == "music"] == []

    # Case 5: music_only planner output delegates to single Video Bible bed with zero SFX/ambience
    music_only_llm = MagicMock()
    music_only_llm.provider_name = "mock"
    music_only_llm.model = "mock-model"
    music_only_llm.generate_structured.return_value = LLMResult(
        output=AudioPlanningLLMOutput(
            music_decision="use_video_bible_music",
            sound_design_decision="music_only",
            audio_intentions=[],
        ),
        provider="mock",
        model="mock-model",
        input_tokens=100,
        output_tokens=40,
        latency_seconds=0.1,
    )
    res_mo = plan_and_resolve_audio_for_storyboard(
        llm=music_only_llm,
        topic="Antarctic Expedition",
        script_narration="A ship entered the frozen sea.",
        scenes=scenes,
        video_bible_data={"audio_direction": audio_dir},
        creative_direction_data=None,
        voiceover_data=None,
        audio_catalog=cat,
    )
    assert res_mo.outcome == "music_only"
    assert [i.asset_type for i in res_mo.effective_intentions] == ["music"]


def test_custom_music_multi_section_timeline_and_mix(tmp_path: Path) -> None:
    """Multiple sequential `custom_music` `narrative_section` beds with intentional overlap
    resolve, process, and mix cleanly end-to-end."""
    sr = CANONICAL_SAMPLE_RATE
    duration_s = 12.0
    cat = AudioLibraryCatalog(tmp_path / "multi_music_lib")
    m1 = _register_synth(
        cat,
        asset_id="mus_opening",
        asset_type="music",
        rel_path="music/mus_opening.wav",
        samples=_make_tone_stereo(8.0, (110.0,), amp=0.18, sr=sr),
    )
    m2 = _register_synth(
        cat,
        asset_id="mus_climax",
        asset_type="music",
        rel_path="music/mus_climax.wav",
        samples=_make_tone_stereo(8.0, (165.0,), amp=0.18, sr=sr),
    )
    nar = _make_tone_stereo(duration_s, (220.0,), amp=0.25, sr=sr)
    nar_path = tmp_path / "nar_multi_music.wav"
    sf.write(nar_path, nar, sr, subtype="PCM_16")

    ctx = AudioTimingContext(
        narration_duration_seconds=duration_s,
        output_video_duration_seconds=duration_s,
        scenes=[
            SceneTimingInterval(scene_index=1, start_time=0.0, end_time=4.0),
            SceneTimingInterval(scene_index=2, start_time=4.0, end_time=8.0),
            SceneTimingInterval(scene_index=3, start_time=8.0, end_time=12.0),
        ],
    )
    # Section 1 spans scenes 1-2 (0..8s), Section 2 overlaps scenes 2-3 (4..12s) -> overlap attenuation tested!
    plan = ResolvedAudioPlan(
        schema_version=2,
        items=[
            _make_resolved_item(
                intention_id="mus_sec_1",
                asset=m1,
                anchor=AudioTimingAnchor(
                    kind="narrative_section",
                    scene_index=1,
                    end_scene_index=2,
                ),
                behavior="continuous",
                duration_mode="match_anchor",
                prominence="subtle",
                fade_in=0.4,
                fade_out=1.0,
            ),
            _make_resolved_item(
                intention_id="mus_sec_2",
                asset=m2,
                anchor=AudioTimingAnchor(
                    kind="narrative_section",
                    scene_index=2,
                    end_scene_index=3,
                ),
                behavior="continuous",
                duration_mode="match_anchor",
                prominence="moderate",
                fade_in=1.0,
                fade_out=1.0,
            ),
        ],
    )
    timeline = AudioTimelineResolver(catalog=cat).resolve_timeline(plan, ctx)
    assert len(timeline.placements) == 2
    assert timeline.placements[0].timeline_start_sec == pytest.approx(0.0)
    assert timeline.placements[0].timeline_end_sec == pytest.approx(8.0)
    assert timeline.placements[1].timeline_start_sec == pytest.approx(4.0)
    assert timeline.placements[1].timeline_end_sec == pytest.approx(12.0)

    proc = AudioProcessor(catalog=cat).process_timeline(timeline, work_dir=tmp_path / "proc_mm")
    mix = AudioMixer().mix_soundtrack(
        narration_path=nar_path,
        processing_result=proc,
        output_path=tmp_path / "mix_mm.wav",
    )
    assert mix.status == "mixed"
    assert len(mix.clip_gains) == 2
    assert all(gd.max_concurrent_on_bus == 2 and gd.overlap_attenuation_db < 0.0 for gd in mix.clip_gains)
    mus_bus = mix.bus_measurements["music"]
    assert mus_bus.post_duck_measurements is not None
    assert mus_bus.post_duck_measurements.sample_count == seconds_to_samples(duration_s, sr)


# ---------------------------------------------------------------------------
# 6. Token Normalization & Real-Catalog Offline Resolver Regressions
# ---------------------------------------------------------------------------


def test_catalog_token_normalization_targeted_improvements() -> None:
    pos, _ = split_positive_and_negated_terms(["ice beneath hull"])
    assert "beneath" not in pos
    assert _normalize_token("moving") == "move"
    assert _normalize_token("moved") == "move"
    assert _normalize_token("woods") == "woods"
    assert _normalize_token("wood") == "wood"
    assert _normalize_token("woods") != _normalize_token("wood")


def test_sfx_physical_material_mismatch_guard(tmp_path: Path) -> None:
    """Strict SFX resolution must not substitute wood breaking for ice fracture or glass shatter,
    while respecting explicit allow_creative_substitution=True."""
    cat = AudioLibraryCatalog(tmp_path / "mat_lib")
    _register_synth(
        cat,
        asset_id="sfx_wood_snap",
        asset_type="sfx",
        rel_path="sfx/sfx_wood_snap.wav",
        samples=_make_transient_sfx(0.4, 300.0, amp=0.35),
        tags=["wood", "wooden", "crack", "fracture", "breaking", "snap"],
        events=["wood_break", "structural_crack"],
        loop_suitable=False,
    )
    resolver = AudioResolver(cat)

    # Ice fracture must reject wood breaking when allow_creative_substitution=False
    ice_strict = resolver.resolve_plan(
        [
            AudioIntention(
                intention_id="ice_fracture_strict",
                asset_type="sfx",
                description="Sharp sea ice cracking and fracturing under pressure",
                identity_tags=["ice", "crack", "fracture"],
                events=["ice_crack"],
                anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
                allow_creative_substitution=False,
            )
        ]
    ).items[0]
    assert ice_strict.status == "unresolved_context_incompatible"
    assert ice_strict.selected_asset_id is None

    # Glass shatter must also reject wood breaking when allow_creative_substitution=False
    glass_strict = resolver.resolve_plan(
        [
            AudioIntention(
                intention_id="glass_shatter_strict",
                asset_type="sfx",
                description="Crisp glass windowpane cracking and breaking",
                identity_tags=["glass", "crack", "breaking"],
                events=["glass_break"],
                anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
                allow_creative_substitution=False,
            )
        ]
    ).items[0]
    assert glass_strict.status == "unresolved_context_incompatible"
    assert glass_strict.selected_asset_id is None

    # Explicit allow_creative_substitution=True permits deliberate creative substitution
    ice_sub = resolver.resolve_plan(
        [
            AudioIntention(
                intention_id="ice_fracture_sub",
                asset_type="sfx",
                description="Sharp cracking and fracturing under heavy pressure",
                identity_tags=["ice", "crack", "fracture"],
                events=["ice_crack"],
                anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
                allow_creative_substitution=True,
            )
        ]
    ).items[0]
    assert ice_sub.status == "resolved"
    assert ice_sub.selected_asset_id == "sfx_wood_snap"


def test_real_catalog_resolver_matching_and_contextual_safety() -> None:
    """Read-only offline validation against the actual local audio catalog."""
    lib_dir = Path(app_settings.audio_library_dir)
    if not (lib_dir / "catalog.json").exists():
        pytest.skip("Local audio library catalog not available")

    catalog = AudioLibraryCatalog(lib_dir)
    resolver = AudioResolver(catalog)

    def _resolve(intention: AudioIntention) -> ResolvedAudioItem:
        plan = resolver.resolve_plan([intention])
        assert len(plan.items) == 1
        return plan.items[0]

    # 1. Atomic neutral polar wind -> resolves to amb_wind_steady_synth
    r_polar_wind = _resolve(
        AudioIntention(
            intention_id="polar_wind",
            asset_type="ambience",
            description="Cold steady wind blowing across the Antarctic ice",
            identity_tags=["wind", "cold", "breeze"],
            environments=["polar", "antarctic", "ice", "outdoor"],
            events=["wind"],
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        )
    )
    assert r_polar_wind.status == "resolved"
    assert r_polar_wind.selected_asset_id == "amb_wind_steady_synth"

    # 2. Ice movement stays unresolved (wind must NOT satisfy it); ice fracture finds the real ice crack
    r_ice_move = _resolve(
        AudioIntention(
            intention_id="ice_move",
            asset_type="ambience",
            description="Low rumble of shifting pack ice moving around the ship",
            identity_tags=["ice", "grinding", "shifting", "pack_ice"],
            environments=["polar", "antarctic", "sea_ice"],
            events=["ice_shift", "grinding"],
            anchor=AudioTimingAnchor(kind="scene_duration", scene_index=2),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        )
    )
    assert r_ice_move.status == "unresolved_no_match"

    r_ice_crack = _resolve(
        AudioIntention(
            intention_id="ice_crack",
            asset_type="sfx",
            description="Loud sharp cracking of massive sea ice fracturing under pressure",
            identity_tags=["ice", "crack", "fracture", "crunch"],
            environments=["polar", "antarctic"],
            events=["ice_crack"],
            anchor=AudioTimingAnchor(kind="beat_start", scene_index=3, beat_id="beat_3_1"),
            playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
        )
    )
    assert r_ice_crack.status == "resolved"
    assert r_ice_crack.selected_asset_id == "sfx_pds_ice_crack"

    # 3. Compound Endurance wind+ice & rough-sea intentions stay honestly unresolved (0 false positives)
    r_compound_wind_ice = _resolve(
        AudioIntention(
            intention_id="compound_wind_ice",
            asset_type="ambience",
            description="Biting, relentless Antarctic wind mixed with the distant grinding and shifting of heavy sea ice.",
            identity_tags=["cold", "wind", "ice", "grinding", "shifting"],
            environments=["antarctic", "pack_ice", "polar_ocean", "outdoor"],
            events=["wind", "ice_shift"],
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        )
    )
    assert r_compound_wind_ice.status == "unresolved_no_match"

    # 4. Open outdoor dry-wind must never pull cavern, indoor window rain, woodland birds, motorboat, or voices
    r_open_storm_dry = _resolve(
        AudioIntention(
            intention_id="open_dry_gale",
            asset_type="ambience",
            description="Dry freezing wind howling across an open barren tundra plain",
            identity_tags=["wind", "dry", "howling"],
            environments=["tundra", "polar", "outdoor"],
            events=["wind"],
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        )
    )
    if r_open_storm_dry.status == "resolved":
        chosen = catalog.get(r_open_storm_dry.selected_asset_id)
        assert chosen is not None
        asset_blob = " ".join([chosen.id, chosen.name, chosen.description, *chosen.tags, *chosen.environments]).lower()
        for forbidden in ("rain", "window", "cavern", "cave", "bird", "crow", "forest", "motor", "voice"):
            assert forbidden not in asset_blob

    # 5. Explicitly requested birds on a polar/coastal scene MUST be respected!
    r_polar_birds = _resolve(
        AudioIntention(
            intention_id="polar_birds",
            asset_type="ambience",
            description="Gentle breeze with distant birds calling along an Arctic coast",
            identity_tags=["wind", "breeze", "birds", "birdsong"],
            environments=["polar", "arctic", "coastal", "outdoor"],
            events=["wind", "birds"],
            anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        )
    )
    assert r_polar_birds.status == "resolved"
    assert r_polar_birds.selected_asset_id == "amb_gentle_breeze_birdsong"

    # 6. Diverse unrelated production contexts stay cleanly matched (zero collateral regressions)
    diverse_cases = [
        (
            AudioIntention(
                intention_id="wood_creak",
                asset_type="sfx",
                description="Heavy wooden ship timbers creaking under strain",
                identity_tags=["wood", "creak", "timber", "strain"],
                environments=["wooden_ship"],
                events=["wood_creak"],
                anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="beat_1_1"),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
            ),
            "sfx_wood_tree_creak_heavy",
        ),
        (
            AudioIntention(
                intention_id="forest_amb",
                asset_type="ambience",
                description="Peaceful woodland forest ambience with gentle birdsong",
                identity_tags=["forest", "woodland", "birds", "nature"],
                environments=["forest", "woodland", "outdoor"],
                events=["birds"],
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            ),
            None,
        ),
        (
            AudioIntention(
                intention_id="indoor_room",
                asset_type="ambience",
                description="Quiet indoor room tone air hum",
                identity_tags=["room", "indoor", "quiet", "hum"],
                environments=["indoor", "room"],
                events=["room_tone"],
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            ),
            "unresolved",
        ),
        (
            AudioIntention(
                intention_id="urban_traffic",
                asset_type="ambience",
                description="Distant city street traffic ambience",
                identity_tags=["city", "traffic", "urban", "street"],
                environments=["city", "urban", "outdoor"],
                events=["traffic"],
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            ),
            None,
        ),
        (
            AudioIntention(
                intention_id="hist_machinery",
                asset_type="sfx",
                description="Vintage mechanical gears clicking inside a clockwork workshop",
                identity_tags=["clock", "tick", "mechanical", "gears"],
                environments=["workshop", "indoor"],
                events=["clock_tick"],
                anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
            ),
            None,
        ),
        (
            AudioIntention(
                intention_id="sci_switch",
                asset_type="sfx",
                description="Crisp tactile mechanical switch click",
                identity_tags=["switch", "click", "button", "tactile"],
                environments=["laboratory", "indoor"],
                events=["click"],
                anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="beat_1_1"),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
            ),
            None,
        ),
        (
            AudioIntention(
                intention_id="indoor_rain_window",
                asset_type="ambience",
                description="Steady rain pattering against an indoor glass window with distant thunder",
                identity_tags=["rain", "window", "thunder", "storm"],
                environments=["indoor", "room", "window"],
                events=["rain", "thunder"],
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            ),
            None,
        ),
        (
            AudioIntention(
                intention_id="ocean_beach",
                asset_type="ambience",
                description="Calm ocean waves washing gently onto a sandy beach shore",
                identity_tags=["ocean", "waves", "shore", "beach"],
                environments=["ocean", "beach", "coastal", "outdoor"],
                events=["waves"],
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            ),
            None,
        ),
        (
            AudioIntention(
                intention_id="cavern_drip",
                asset_type="ambience",
                description="Eerie echoing underground cavern ambience with dripping water",
                identity_tags=["cave", "cavern", "underground", "drip", "echo"],
                environments=["cave", "underground"],
                events=["water_drip"],
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            ),
            None,
        ),
    ]
    for intent, expected_id in diverse_cases:
        item = _resolve(intent)
        if expected_id == "unresolved":
            assert item.status in ("unresolved_no_match", "unresolved_context_incompatible")
            assert item.selected_asset_id is None
            continue
        assert item.status == "resolved", (
            f"Expected {intent.intention_id} to resolve, got {item.status} ({item.unresolved_reason})"
        )
        if expected_id is not None:
            assert item.selected_asset_id == expected_id
        selected = catalog.get(item.selected_asset_id)
        assert selected is not None
        assert not (selected.technical.usable_regions == [] and "multi-take" in " ".join(selected.technical.quality_notes or []).lower())


# ---------------------------------------------------------------------------
# 7. Rich 125-Second Soundtrack Scalability Stress Test (Real FFmpeg)
# ---------------------------------------------------------------------------


def test_rich_125s_soundtrack_scalability_chunking_and_aac_peak(tmp_path: Path) -> None:
    """Real-FFmpeg 125s rich soundtrack verification:
    - 3 music placements across narrative_section anchors (sequential sections separated by
      a 6s quiet interval in scene 5, plus an intentional transition overlap in scene 8 &
      final fade-out to 125.0s)
    - 3 ambience placements (2 overlapping layers + second-half fade-out)
    - 19 SFX placements on the SFX bus (> 16 -> proves hierarchical chunking!),
      including a 5-hit `repeated_events` cue (proves unique clip reuse) and
      3 simultaneous overlapping SFX (proves overlap attenuation)
    - Exact sample counts on all 4 buses + 0-sample narration sync + AAC <= -1.0 dBTP.
    """
    sr = CANONICAL_SAMPLE_RATE
    duration_s = 125.0
    total_samples = seconds_to_samples(duration_s, sr)
    cat = AudioLibraryCatalog(tmp_path / "scale_lib")

    mus_a = _register_synth(
        cat, asset_id="mus_sec_a", asset_type="music", rel_path="music/mus_a.wav",
        samples=_make_tone_stereo(20.0, (110.0, 165.0), amp=0.18, sr=sr),
    )
    mus_b = _register_synth(
        cat, asset_id="mus_sec_b", asset_type="music", rel_path="music/mus_b.wav",
        samples=_make_tone_stereo(20.0, (130.8, 196.0), amp=0.19, sr=sr),
    )
    mus_c = _register_synth(
        cat, asset_id="mus_sec_c", asset_type="music", rel_path="music/mus_c.wav",
        samples=_make_tone_stereo(20.0, (98.0, 146.8), amp=0.17, sr=sr),
    )
    amb_1 = _register_synth(
        cat, asset_id="amb_layer_1", asset_type="ambience", rel_path="ambience/amb_1.wav",
        samples=_make_tone_stereo(15.0, (240.0,), amp=0.12, sr=sr, noise_amp=0.03, seed=1),
    )
    amb_2 = _register_synth(
        cat, asset_id="amb_layer_2", asset_type="ambience", rel_path="ambience/amb_2.wav",
        samples=_make_tone_stereo(15.0, (320.0,), amp=0.11, sr=sr, noise_amp=0.02, seed=2),
    )
    sfx_rep = _register_synth(
        cat, asset_id="sfx_step_rep", asset_type="sfx", rel_path="sfx/sfx_rep.wav",
        samples=_make_transient_sfx(0.35, 520.0, amp=0.32, sr=sr), loop_suitable=False,
    )
    sfx_a = _register_synth(
        cat, asset_id="sfx_hit_a", asset_type="sfx", rel_path="sfx/sfx_a.wav",
        samples=_make_transient_sfx(0.8, 280.0, amp=0.36, sr=sr), loop_suitable=False,
    )
    sfx_b = _register_synth(
        cat, asset_id="sfx_hit_b", asset_type="sfx", rel_path="sfx/sfx_b.wav",
        samples=_make_transient_sfx(0.6, 440.0, amp=0.34, sr=sr), loop_suitable=False,
    )
    sfx_c = _register_synth(
        cat, asset_id="sfx_hit_c", asset_type="sfx", rel_path="sfx/sfx_c.wav",
        samples=_make_transient_sfx(1.1, 180.0, amp=0.38, sr=sr), loop_suitable=False,
    )

    # 125s synthetic narration with realistic speech cadence + pauses + quiet-interval sync pilot
    nar = np.zeros((total_samples, 2), dtype=np.float32)
    t_all = np.arange(total_samples, dtype=np.float64) / sr
    # Speech windows every ~6s (skipping quiet interval 54..60s), trailing 2.5s silence
    for seg_start in range(1, 120, 6):
        if 52 <= seg_start <= 60:
            continue
        s0 = seconds_to_samples(float(seg_start), sr)
        s1 = seconds_to_samples(min(float(seg_start) + 4.5, 122.5), sr)
        tt = t_all[s0:s1]
        v = (
            0.28 * np.sin(2.0 * math.pi * 195.0 * tt) * (0.65 + 0.35 * np.sin(2.0 * math.pi * 3.1 * tt))
        ).astype(np.float32)
        nar[s0:s1, 0] = v
        nar[s0:s1, 1] = v
    # Pilot impulse inside quiet interval (scene 5 is 50.0..60.0s; zero music/ambience/SFX there!)
    pilot_idx = seconds_to_samples(56.0, sr)
    nar[pilot_idx - 100 : pilot_idx + 101, :] = 0.0
    nar[pilot_idx, :] = 0.70
    nar_path = tmp_path / "nar_125s.wav"
    sf.write(nar_path, nar, sr, subtype="PCM_16")

    # 10 scenes covering 0..125s:
    # Scene 1..4 = 0..50s (12.5s each); Scene 5 = 50..60s (10s quiet interval);
    # Scene 6..10 = 60..125s (13.0s each).
    scene_bounds = [
        (1, 0.0, 12.5),
        (2, 12.5, 25.0),
        (3, 25.0, 37.5),
        (4, 37.5, 50.0),
        (5, 50.0, 60.0),   # Intentional quiet interval (no music, no ambience, no SFX)
        (6, 60.0, 73.0),
        (7, 73.0, 86.0),
        (8, 86.0, 99.0),
        (9, 99.0, 112.0),
        (10, 112.0, 125.0),
    ]
    scenes = [
        SceneTimingInterval(scene_index=idx, start_time=st, end_time=en)
        for idx, st, en in scene_bounds
    ]
    ctx = AudioTimingContext(
        narration_duration_seconds=duration_s,
        output_video_duration_seconds=duration_s,
        scenes=scenes,
    )

    items: list[ResolvedAudioItem] = [
        # 3 music sections: Scenes 1-4 (0..50s), quiet Scene 5 (50..60s),
        # Scenes 6-8 (60..99s), overlapping Scenes 8-10 (86..125s) with fade-out
        _make_resolved_item(
            intention_id="mus_1",
            asset=mus_a,
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=4),
            prominence="subtle",
            fade_in=1.0,
            fade_out=2.0,
        ),
        _make_resolved_item(
            intention_id="mus_2",
            asset=mus_b,
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=6, end_scene_index=8),
            prominence="moderate",
            fade_in=1.5,
            fade_out=2.0,
        ),
        _make_resolved_item(
            intention_id="mus_3",
            asset=mus_c,
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=8, end_scene_index=10),
            prominence="subtle",
            fade_in=2.0,
            fade_out=2.5,
        ),
        # 3 ambience placements (overlapping Scenes 2-4, quiet Scene 5, fade-out Scenes 6-10)
        _make_resolved_item(
            intention_id="amb_1a",
            asset=amb_1,
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=1, end_scene_index=4),
            prominence="subtle",
            fade_in=0.8,
            fade_out=1.5,
        ),
        _make_resolved_item(
            intention_id="amb_2a",
            asset=amb_2,
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=2, end_scene_index=4),
            prominence="background",
            fade_in=1.0,
            fade_out=1.5,
        ),
        _make_resolved_item(
            intention_id="amb_1b",
            asset=amb_1,
            anchor=AudioTimingAnchor(kind="narrative_section", scene_index=6, end_scene_index=10),
            prominence="subtle",
            fade_in=1.0,
            fade_out=2.5,
        ),
        # 1 repeated_events SFX intention -> 5 occurrences (proves unique clip reuse + 5 hits on SFX bus)
        _make_resolved_item(
            intention_id="sfx_repeated_5",
            asset=sfx_rep,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=2.0),
            behavior="repeated_events",
            duration_mode="natural",
            prominence="subtle",
            repeat_anchors=[
                AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=2.0),
                AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=4.0),
                AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=6.0),
                AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=8.0),
                AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=10.0),
            ],
        ),
        # 3 simultaneous overlapping SFX in Scene 4 (t = 40.0s..41.15s -> proves overlap attenuation)
        _make_resolved_item(
            intention_id="sfx_sim_1",
            asset=sfx_a,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=4, offset_seconds=2.5),
            behavior="one_shot",
            duration_mode="natural",
            prominence="moderate",
        ),
        _make_resolved_item(
            intention_id="sfx_sim_2",
            asset=sfx_b,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=4, offset_seconds=2.6),
            behavior="one_shot",
            duration_mode="natural",
            prominence="moderate",
        ),
        _make_resolved_item(
            intention_id="sfx_sim_3",
            asset=sfx_c,
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=4, offset_seconds=2.55),
            behavior="one_shot",
            duration_mode="natural",
            prominence="featured",
        ),
    ]

    # Add 11 distributed one-shot SFX hits across scenes -> total 5 + 3 + 11 = 19 SFX placements (> 16 chunk threshold!)
    sfx_assets = [sfx_a, sfx_b, sfx_c]
    sfx_placements_spec = [
        (2, 1.0),
        (2, 6.0),
        (3, 1.5),
        (3, 7.5),
        (4, 8.0),
        (6, 2.0),
        (7, 3.0),
        (8, 2.0),
        (8, 8.0),
        (9, 4.0),
        (10, 4.0),
    ]
    for idx, (sc_idx, off_s) in enumerate(sfx_placements_spec):
        asset = sfx_assets[idx % len(sfx_assets)]
        items.append(
            _make_resolved_item(
                intention_id=f"sfx_hit_{idx + 1}",
                asset=asset,
                anchor=AudioTimingAnchor(kind="scene_start", scene_index=sc_idx, offset_seconds=off_s),
                behavior="one_shot",
                duration_mode="natural",
                prominence="moderate" if idx % 2 == 0 else "subtle",
            )
        )

    plan = ResolvedAudioPlan(schema_version=2, items=items)
    timeline = AudioTimelineResolver(catalog=cat).resolve_timeline(plan, ctx)
    sfx_placements = [p for p in timeline.placements if p.asset_type == "sfx"]
    assert len(sfx_placements) == 19
    assert len(timeline.placements) == 25  # 3 music + 3 ambience + 19 sfx
    assert len(timeline.omitted_cues) == 0

    t_proc0 = time.perf_counter()
    proc_res = AudioProcessor(catalog=cat).process_timeline(timeline, work_dir=tmp_path / "proc_125s")
    proc_elapsed = time.perf_counter() - t_proc0

    assert len(proc_res.contributions) == 25
    assert len(proc_res.omissions) == 0
    unique_clips = {c.clip_rel_path for c in proc_res.contributions}
    assert len(unique_clips) < len(proc_res.contributions)

    # Spy on chunking & summing to PROVE hierarchical chunking (>16 SFX) executed
    mixer = AudioMixer(AudioMixConfig())
    chunk_calls: list[tuple[str, int]] = []
    sum_calls: list[int] = []
    orig_chunk = mixer._render_bus_chunk
    orig_sum = mixer._sum_bus_stems

    def _spy_chunk(*args, **kwargs):
        chunk_calls.append((kwargs["bus"], len(kwargs["contributions"])))
        return orig_chunk(*args, **kwargs)

    def _spy_sum(*args, **kwargs):
        sum_calls.append(len(kwargs["stems"]))
        return orig_sum(*args, **kwargs)

    out_wav = tmp_path / "master_125s.wav"
    t_mix0 = time.perf_counter()
    with patch.object(mixer, "_render_bus_chunk", side_effect=_spy_chunk), patch.object(
        mixer, "_sum_bus_stems", side_effect=_spy_sum
    ):
        mix_res = mixer.mix_soundtrack(
            narration_path=nar_path,
            processing_result=proc_res,
            output_path=out_wav,
            planned_count=len(items),
            resolved_count=len(items),
        )
    mix_elapsed = time.perf_counter() - t_mix0

    assert mix_res.status == "mixed"
    assert mix_res.final_pcm_measurements is not None
    assert mix_res.final_pcm_measurements.sample_count == total_samples
    assert mix_res.final_pcm_measurements.true_peak_dbtp <= -1.4

    # Verify hierarchical chunking actually executed on SFX bus (16 + 3 = 19)
    sfx_chunks = [count for bus, count in chunk_calls if bus == "sfx"]
    assert sfx_chunks == [16, 3], f"Expected SFX hierarchical chunking [16, 3], got {sfx_chunks}"
    assert 2 in sum_calls, f"Expected _sum_bus_stems for 2 SFX sub-stems, got {sum_calls}"

    # Verify exact sample counts on ALL 4 buses (including post-duck music & ambience!)
    bus_map = mix_res.bus_measurements
    assert bus_map["narration"].contribution_count == 1
    assert bus_map["music"].contribution_count == 3
    assert bus_map["ambience"].contribution_count == 3
    assert bus_map["sfx"].contribution_count == 19
    assert bus_map["sfx"].max_concurrent_layers == 3

    for bed in ("music", "ambience"):
        assert bus_map[bed].pre_duck_measurements is not None
        assert bus_map[bed].post_duck_measurements is not None
        assert bus_map[bed].pre_duck_measurements.sample_count == total_samples
        assert bus_map[bed].post_duck_measurements.sample_count == total_samples
    assert bus_map["sfx"].pre_duck_measurements is not None
    assert bus_map["sfx"].pre_duck_measurements.sample_count == total_samples

    # Verify overlap attenuation applied on simultaneous SFX and overlapping music/ambience
    sim_decisions = [g for g in mix_res.clip_gains if g.bus == "sfx" and g.max_concurrent_on_bus == 3]
    assert len(sim_decisions) == 3
    assert all(g.overlap_attenuation_db < -4.0 for g in sim_decisions)
    assert any(g.bus == "music" and g.overlap_attenuation_db < 0.0 for g in mix_res.clip_gains)
    assert any(g.bus == "ambience" and g.overlap_attenuation_db < 0.0 for g in mix_res.clip_gains)

    # Verify 0-sample narration sync at pilot impulse in quiet interval (t=56.0s)
    master_audio, out_sr = sf.read(out_wav, dtype="float32")
    assert out_sr == sr
    assert len(master_audio) == total_samples
    win = np.abs(master_audio[pilot_idx - 40 : pilot_idx + 41, 0])
    assert int(np.argmax(win)) == 40
    # Verify quiet interval background around t=54.0..54.5s is silent (no speech/music/ambience)
    quiet_rms = float(
        np.sqrt(np.mean(master_audio[seconds_to_samples(54.0, sr) : seconds_to_samples(54.5, sr)] ** 2))
    )
    assert quiet_rms < 1e-5
    # Verify final music+ambience fade-out tail (124.0..124.85s) is genuinely present
    tail_rms = float(
        np.sqrt(np.mean(master_audio[seconds_to_samples(124.0, sr) : seconds_to_samples(124.85, sr)] ** 2))
    )
    assert tail_rms > 1e-4

    # Verify 192 kbps AAC encoding + decoded 4x true peak <= -1.0 dBTP
    aac_path = tmp_path / "master_125s.m4a"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(out_wav),
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            str(aac_path),
        ],
        check=True,
    )
    decoded_wav = tmp_path / "master_125s_aac_decoded.wav"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(aac_path),
            "-c:a", "pcm_f32le", "-ar", "44100", "-ac", "2",
            str(decoded_wav),
        ],
        check=True,
    )
    aac_meas = measure_stereo_audio(decoded_wav, target_sample_rate=sr)
    assert aac_meas.true_peak_dbtp <= -1.0, f"AAC true peak exceeded -1.0 dBTP: {aac_meas.true_peak_dbtp}"

    print(
        f"\n[SCALABILITY_125S] planned={len(items)} resolved={len(items)} "
        f"placements={len(timeline.placements)} unique_clips={len(unique_clips)} "
        f"sfx_chunks={sfx_chunks} proc_s={proc_elapsed:.2f} mix_s={mix_elapsed:.2f} "
        f"pcm_lufs={mix_res.final_pcm_measurements.integrated_lufs:.2f} "
        f"pcm_tp={mix_res.final_pcm_measurements.true_peak_dbtp:.2f} "
        f"aac_tp={aac_meas.true_peak_dbtp:.2f}"
    )


def test_specific_appliance_ambience_does_not_substitute_for_generic_room_tone() -> None:
    lib_dir = Path(app_settings.audio_library_dir)
    if not (lib_dir / "catalog.json").exists():
        pytest.skip("Local audio library catalog not available")
    catalog = AudioLibraryCatalog(lib_dir)
    fridge = catalog.get("amb_indoor_fridge_room_hum")
    ventilation = catalog.get("amb_indoor_ventilation_hum")
    assert fridge is not None and ventilation is not None

    generic_shop_tone = AudioIntention(
        intention_id="generic_shop_room_tone",
        asset_type="ambience",
        description="Very quiet, still interior room tone.",
        identity_tags=["room tone", "interior"],
        environments=["shop interior"],
        events=["room tone"],
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        allow_creative_substitution=True,
    )
    for asset in (fridge, ventilation):
        suitable, reason = check_contextual_suitability(asset, generic_shop_tone)
        assert not suitable
        assert reason and "cannot substitute for generic room tone" in reason

    generic_result = AudioResolver(catalog).resolve_plan([generic_shop_tone]).items[0]
    assert generic_result.selected_asset_id not in {
        "amb_indoor_fridge_room_hum",
        "amb_indoor_ventilation_hum",
    }

    explicit_fridge = generic_shop_tone.model_copy(
        update={
            "intention_id": "explicit_fridge_hum",
            "description": "A quiet shop refrigerator compressor hum.",
            "identity_tags": ["refrigerator", "compressor", "hum"],
            "events": ["refrigerator hum"],
        }
    )
    explicit_vent = generic_shop_tone.model_copy(
        update={
            "intention_id": "explicit_ventilation_hum",
            "description": "Quiet kitchen ventilation hood hum.",
            "identity_tags": ["ventilation", "hood", "hum"],
            "events": ["ventilation hum"],
        }
    )
    assert check_contextual_suitability(fridge, explicit_fridge)[0]
    assert check_contextual_suitability(ventilation, explicit_vent)[0]


def test_bottle_handoff_does_not_match_cork_action_without_action_identity() -> None:
    lib_dir = Path(app_settings.audio_library_dir)
    if not (lib_dir / "catalog.json").exists():
        pytest.skip("Local audio library catalog not available")
    catalog = AudioLibraryCatalog(lib_dir)
    cork = catalog.get("sfx_oga_bottle_glass_cork")
    assert cork is not None

    bottle_handoff = AudioIntention(
        intention_id="bottle_handoff",
        asset_type="sfx",
        description="A small, soft glass-handling sound as Mara takes each bottle.",
        identity_tags=["glass", "bottle", "handling"],
        environments=["shop counter"],
        events=["bottle handoff", "bottle grasp"],
        anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="beat_1_1"),
        playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
        allow_creative_substitution=False,
    )
    suitable, reason = check_contextual_suitability(cork, bottle_handoff)
    assert not suitable
    assert reason == "SFX action mismatch: cork manipulation cannot stand in for bottle grasping or handoff."
    bottle_result = AudioResolver(catalog).resolve_plan([bottle_handoff]).items[0]
    assert bottle_result.selected_asset_id != "sfx_oga_bottle_glass_cork"

    # The source remains valid when the requested event actually is cork handling.
    explicit_cork = bottle_handoff.model_copy(
        update={
            "intention_id": "explicit_cork_handling",
            "description": "A short glass bottle cork handling sound.",
            "identity_tags": ["glass", "bottle", "cork"],
            "events": ["cork handling"],
        }
    )
    assert check_contextual_suitability(cork, explicit_cork)[0]
