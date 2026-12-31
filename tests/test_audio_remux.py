"""Phase 3E regression tests: Audio-Only Regeneration and Lossless Video Stream Reuse.

Covers all Section 16 scenarios:
- Selective invalidation (storyboard audio_only, motion_and_audio_only, Video Bible audio_direction_only)
- Separate visual / narration / frame-allocation / subtitle / audio-plan dependency fingerprints
- Strict reuse eligibility (uncaptioned & captioned MP4s, legacy renders, changed images/motion/style/subtitles, missing/corrupt/modified files)
- Actual FFmpeg lossless `-c:v copy` remuxing of uncaptioned + captioned MP4s with bit-exact H.264 stream preservation and identical AAC audio streams
- Bounded 1-retry AAC true-peak overshoot guard (-1.0 dBTP ceiling)
- End-to-end `generate_render_step` fast-path remux (including consecutive remuxes) vs full-render fallback
- Explicit audio-only API (`POST /videos/{video_id}/audio/regenerate` & `request_audio_regeneration`) for Modes A (`remix`), B (`re_resolve`), C (`update_intentions`) -> HTTP 202 when eligible, HTTP 409 when ineligible
- Atomic dual-artifact publication (`atomic_promote_audio_remux`), lease fencing, concurrent storyboard audio edit staleness (`complete_job` & `atomic_promote_audio_remux`)
- Safe failure before publication, temp workspace cleanup, and narration-only compatibility
"""

from __future__ import annotations

import copy
import hashlib
import math
import subprocess
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum, measure_stereo_audio
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioPlan,
)
from app.audio.remux import (
    AAC_TRUE_PEAK_CEILING_DBTP,
    AudioRemuxService,
    build_render_visual_provenance,
    build_subtitle_visual_provenance,
    compute_audio_plan_identity_hash,
    compute_encoded_stream_hash,
    compute_visual_render_identities,
    evaluate_audio_remux_eligibility,
    probe_mp4_streams,
)
from app.audio.resolver import AudioResolver
from app.audio.timeline import BeatTimingInterval, SceneTimingInterval
from app.audio.types import AudioAsset, AudioLicense, AudioTechnicalMetadata
from app.config import settings
from app.db import Base, atomic_promote_audio_remux, get_db
from app.main import app
from app.models import Channel, PipelineJob, User, Video, VideoStep
from app.pipeline import (
    PipelineError,
    request_audio_regeneration,
    rollback_step,
    update_step_content,
)
from app.queue.engine import complete_job
from app.steps.render import PipelineError as RenderPipelineError
from app.steps.render import generate_render_step
from app.steps.subtitles import generate_subtitles_step
from app.steps.video_bible import classify_video_bible_changes
from app.styles import canonical_snapshot_hash, get_style_by_id


# ---------------------------------------------------------------------------
# Helpers — Fast Synthetic Media & Isolated DB Fixtures
# ---------------------------------------------------------------------------


def _write_wav(path: Path, duration: float = 2.0, freq: float = 260.0, amp: float = 0.25, sr: int = 44100) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    # Modulated speech-like envelope so loudness normalization has clean dynamics
    env = 0.5 + 0.5 * np.sin(2.0 * math.pi * 2.5 * t)
    sig = (amp * env * np.sin(2.0 * math.pi * freq * t)).astype(np.float32)
    stereo = np.stack([sig, sig], axis=1)
    sf.write(str(path), stereo, sr, subtype="PCM_16")
    return path


def _write_synthetic_image(path: Path, color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 480), color=color)
    img.save(str(path), format="PNG")
    return path


def _make_tiny_mp4(mp4_path: Path, wav_path: Path, color: str = "navy", duration: float = 2.0) -> Path:
    mp4_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c={color}:s=320x240:r=15:d={duration}",
        "-i", str(wav_path),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-shortest", "-movflags", "+faststart",
        str(mp4_path),
    ]
    subprocess.run(cmd, check=True, timeout=60)
    return mp4_path


def _make_isolated_catalog(root: Path) -> AudioLibraryCatalog:
    """Create a tiny isolated local audio library with 1 music, 1 ambience, 1 SFX."""
    lib_dir = root / "audio_lib"
    cat = AudioLibraryCatalog(lib_dir)

    mus_wav = _write_wav(lib_dir / "music" / "drone_dark.wav", duration=4.0, freq=110.0, amp=0.18)
    amb_wav = _write_wav(lib_dir / "ambience" / "wind_cold.wav", duration=4.0, freq=180.0, amp=0.12)
    sfx_wav = _write_wav(lib_dir / "sfx" / "boom_impact.wav", duration=0.8, freq=75.0, amp=0.45)

    for aid, atype, name, rel, path, tags, moods, envs, evs, loop_ok in [
        (
            "mus_test_drone",
            "music",
            "Dark Documentary Drone",
            "music/drone_dark.wav",
            mus_wav,
            ["dark", "tension", "documentary", "drone", "strings"],
            ["dark", "tense", "mysterious"],
            [],
            [],
            True,
        ),
        (
            "amb_test_wind",
            "ambience",
            "Cold Outdoor Wind",
            "ambience/wind_cold.wav",
            amb_wav,
            ["wind", "outdoor", "breeze", "weather"],
            ["eerie", "tense"],
            ["outdoor", "wind"],
            [],
            True,
        ),
        (
            "sfx_test_boom",
            "sfx",
            "Deep Impact Boom",
            "sfx/boom_impact.wav",
            sfx_wav,
            ["boom", "impact", "thunder", "rumble"],
            ["dramatic"],
            [],
            ["impact", "thunder", "boom"],
            False,
        ),
    ]:
        info = sf.info(str(path))
        asset = AudioAsset(
            id=aid,
            name=name,
            asset_type=atype,
            description=f"Test {name}",
            tags=tags,
            moods=moods,
            environments=envs,
            events=evs,
            energy="low" if atype != "sfx" else "high",
            eligible_for_production=True,
            technical=AudioTechnicalMetadata(
                path=rel,
                format="wav",
                duration_seconds=round(float(info.duration), 4),
                sample_rate=int(info.samplerate),
                channels=int(info.channels),
                file_size_bytes=path.stat().st_size,
                checksum=compute_file_checksum(path),
                loop_suitable=loop_ok,
                loop_verified=loop_ok,
            ),
            license=AudioLicense(
                source_provider="test_fixture",
                license_id="CC0-1.0",
                commercial_use_allowed=True,
                attribution_required=False,
                verification_status="verified",
            ),
        )
        cat.register_asset(asset)
    return cat


@pytest.fixture()
def db_session():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(bind=eng)
    with SessionLocal() as sess:
        yield sess


def _make_sample_intentions(offset: float = 0.4) -> list[dict[str, Any]]:
    return [
        AudioIntention(
            intention_id="mus_main",
            asset_type="music",
            description="dark tension documentary drone underscore",
            identity_tags=["dark", "tension", "documentary", "drone"],
            moods=["dark", "tense"],
            energy="low",
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
            prominence="background",
            allow_creative_substitution=True,
        ).model_dump(),
        AudioIntention(
            intention_id="amb_wind",
            asset_type="ambience",
            description="cold wind blowing outdoors",
            identity_tags=["wind", "outdoor", "weather"],
            moods=["eerie"],
            environments=["outdoor", "wind"],
            anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
            playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor", allow_looping=True),
            prominence="subtle",
        ).model_dump(),
        AudioIntention(
            intention_id="sfx_hit",
            asset_type="sfx",
            description="deep impact boom thunder",
            identity_tags=["boom", "impact", "thunder"],
            moods=["dramatic"],
            events=["impact", "boom"],
            anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=offset),
            playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
            prominence="moderate",
        ).model_dump(),
    ]


def _seed_full_video_in_db(
    db,
    storage_root: Path,
    catalog: AudioLibraryCatalog,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[User, Video, dict[str, VideoStep]]:
    """Seed a completed 8-step video with a real rendered MP4 and real captioned MP4."""
    monkeypatch.setattr(settings, "storage_dir", str(storage_root))
    monkeypatch.setattr(settings, "audio_library_dir", str(catalog.library_dir))
    monkeypatch.setattr(settings, "render_width", 320)
    monkeypatch.setattr(settings, "render_height", 480)
    monkeypatch.setattr(settings, "render_fps", 15)

    preset = get_style_by_id("stylized_2d_narrative")
    snap = preset.model_dump()

    user = User(id=uuid.uuid4(), email=f"u_{uuid.uuid4().hex[:6]}@test.local", password_hash="x")
    channel = Channel(id=uuid.uuid4(), user_id=user.id, name="TestChannel")
    video = Video(
        id=uuid.uuid4(),
        channel_id=channel.id,
        topic="Test Historical Event",
        status="completed",
        visual_style_id=preset.id,
        visual_style_version=preset.version,
        visual_style_snapshot=snap,
    )
    db.add_all([user, channel, video])
    db.flush()

    vid_dir = storage_root / str(video.id)
    img1 = _write_synthetic_image(vid_dir / "images" / "scene_1.png", (30, 50, 90))
    narr_wav = _write_wav(vid_dir / "audio" / "narration.wav", duration=2.0, freq=280.0, amp=0.25)

    intentions_raw = _make_sample_intentions(offset=0.4)
    plan = AudioResolver(catalog).resolve_plan(
        [AudioIntention.model_validate(i) for i in intentions_raw],
        global_constraints=["historical_19th_century"],
    )

    scene_obj = {
        "index": 1,
        "narration": "A quiet harbor suddenly shook beneath the cold wind.",
        "visual_prompt": "Harbor at dusk",
        "shot_type": "medium",
        "visual_beats": [
            {
                "id": "s1_b1",
                "order": 1,
                "start_word_index": 0,
                "end_word_index": 8,
                "start_time": 0.0,
                "end_time": 2.0,
                "duration_seconds": 2.0,
                "narration_excerpt": "A quiet harbor suddenly shook beneath the cold wind.",
                "visual_prompt": "Harbor at dusk",
                "shot_type": "medium",
                "focal_point": "center",
                "motion": {"movement": "static", "intensity": "subtle"},
            }
        ],
    }
    vb_out = {
        "video_bible": {
            "characters": [],
            "environments": [{"name": "Harbor", "description": "Cold pier"}],
            "objects": [],
            "audio_direction": {
                "voice_identifier": "am_adam",
                "default_speech_speed": 1.0,
                "use_background_music": True,
                "ambience_approach": "Subtle cold wind",
                "sound_design_preferences": "Restrained impact",
                "context_constraints": ["historical_19th_century"],
                "music_cues": [{"section": "entire_video", "description": "Dark tension"}],
            },
        }
    }
    sb_out = {
        "storyboard": {
            "scenes": [scene_obj],
            "audio_intentions": intentions_raw,
            "resolved_audio_plan": plan.model_dump(),
        }
    }
    img_out = {
        "images": {
            "items": [
                {
                    "index": 1,
                    "status": "ok",
                    "file": f"{video.id}/images/scene_1.png",
                }
            ]
        }
    }
    monkeypatch.setattr(settings, "subtitles_provider", "mock")
    from app.steps.subtitles import _compute_alignment_hash
    from app.subtitles import get_subtitle_provider

    sub_prov = get_subtitle_provider()
    seeded_align_hash = _compute_alignment_hash(
        sorted_scenes=[{"index": 1, "narration": scene_obj["narration"]}],
        narration_script=scene_obj["narration"],
        continuous_audio_abs=narr_wav,
        audio_hash=None,
        provider=sub_prov,
    )
    vo_out = {
        "audio_file": f"{video.id}/audio/narration.wav",
        "narration_script": scene_obj["narration"],
        "alignment_hash": seeded_align_hash,
        "voiceover": {
            "audio_file": f"{video.id}/audio/narration.wav",
            "narration_script": scene_obj["narration"],
            "timing_type": "aligned",
            "alignment_hash": seeded_align_hash,
            "items": [
                {
                    "index": 1,
                    "status": "ok",
                    "timing_type": "aligned",
                    "narration": scene_obj["narration"],
                    "start_time": 0.0,
                    "end_time": 2.0,
                    "duration_seconds": 2.0,
                    "visual_beats": [
                        {
                            "id": "s1_b1",
                            "order": 1,
                            "start_time": 0.0,
                            "end_time": 2.0,
                            "duration_seconds": 2.0,
                        }
                    ],
                }
            ],
        },
        "meta": {"provider": "mock"},
    }

    steps_map: dict[str, VideoStep] = {}
    for pos, (name, out) in enumerate([
        ("creative_direction", {"creative_direction": {"thesis": "Test"}}),
        ("script", {"script": {"narration": scene_obj["narration"], "scenes": [{"index": 1, "narration": scene_obj["narration"]}]}}),
        ("video_bible", vb_out),
        ("storyboard", sb_out),
        ("images", img_out),
        ("voiceover", vo_out),
        ("render", None),
        ("subtitles", None),
    ]):
        st = VideoStep(
            video_id=video.id,
            name=name,
            position=pos,
            status="done" if out is not None else "pending",
            output=out,
        )
        db.add(st)
        steps_map[name] = st
    db.commit()
    db.refresh(video)

    # Run real full render once to populate canonical visual_provenance
    prev = {k: steps_map[k].output for k in ("storyboard", "images", "voiceover")}
    render_out = generate_render_step(
        video=video,
        prev=prev,
        step=steps_map["render"],
        audio_catalog=catalog,
    )
    steps_map["render"].output = render_out
    steps_map["render"].status = "done"
    video.output_path = render_out["video_path"]
    db.commit()

    # Run real subtitles step to burn ASS & populate subtitles visual_provenance
    prev_sub = {**prev, "script": steps_map["script"].output, "render": render_out}
    monkeypatch.setattr(settings, "subtitles_provider", "mock")
    sub_out = generate_subtitles_step(
        video=video,
        prev=prev_sub,
        step=steps_map["subtitles"],
    )
    steps_map["subtitles"].output = sub_out
    steps_map["subtitles"].status = "done"
    video.status = "completed"
    db.commit()
    db.refresh(video)
    return user, video, steps_map


# ---------------------------------------------------------------------------
# 1. Selective Invalidation Tests (Storyboard & Video Bible)
# ---------------------------------------------------------------------------


def test_candidate_diagnostics_do_not_change_audio_plan_identity():
    storyboard = {
        "audio_intentions": [{"intention_id": "sfx_test"}],
        "resolved_audio_plan": {
            "items": [{
                "intention": {"intention_id": "sfx_test"},
                "status": "unresolved_no_match",
                "candidate_diagnostics": [],
            }],
        },
    }
    traced = copy.deepcopy(storyboard)
    traced["resolved_audio_plan"]["items"][0]["candidate_diagnostics"] = [
        {"asset_id": "sfx_candidate", "status": "rejected_relevance", "lexical_overlap_terms": ["click"]}
    ]
    assert compute_audio_plan_identity_hash(storyboard) == compute_audio_plan_identity_hash(traced)


def test_video_bible_audio_direction_only_classification_and_invalidation(db_session, tmp_path, monkeypatch):
    catalog = _make_isolated_catalog(tmp_path)
    _, video, steps = _seed_full_video_in_db(db_session, tmp_path / "storage", catalog, monkeypatch)

    orig_vb = copy.deepcopy(steps["video_bible"].output)
    edited_vb = copy.deepcopy(orig_vb)
    edited_vb["video_bible"]["audio_direction"]["ambience_approach"] = "Complete silence outdoors"

    assert classify_video_bible_changes(orig_vb, orig_vb) == "no_op"
    assert classify_video_bible_changes(orig_vb, edited_vb) == "audio_direction_only"

    edited_env_vb = copy.deepcopy(orig_vb)
    edited_env_vb["video_bible"]["environments"][0]["description"] = "Sunny tropical beach"
    assert classify_video_bible_changes(orig_vb, edited_env_vb) == "non_audio"

    # Apply audio_direction-only edit -> creative_direction, script, images, voiceover stay DONE!
    update_step_content(db_session, video, "video_bible", edited_vb, "Change audio direction")
    db_session.refresh(video)
    st_by_name = {s.name: s for s in video.steps}

    assert st_by_name["creative_direction"].status == "done"
    assert st_by_name["script"].status == "done"
    assert st_by_name["images"].status == "done"
    assert st_by_name["voiceover"].status == "done"
    assert st_by_name["storyboard"].status == "stale"
    assert st_by_name["storyboard"].output.get("meta", {}).get("audio_direction_stale") is True
    assert st_by_name["render"].status == "stale"
    assert st_by_name["subtitles"].status == "stale"

    # Rollback video_bible to version 1 -> also preserves script/images/voiceover!
    rollback_step(db_session, video, "video_bible", 1)
    db_session.refresh(video)
    st_by_name = {s.name: s for s in video.steps}
    assert st_by_name["script"].status == "done"
    assert st_by_name["images"].status == "done"
    assert st_by_name["voiceover"].status == "done"
    assert st_by_name["storyboard"].status == "stale"


def test_storyboard_audio_only_vs_motion_and_audio_invalidation(db_session, tmp_path, monkeypatch):
    catalog = _make_isolated_catalog(tmp_path)
    _, video, steps = _seed_full_video_in_db(db_session, tmp_path / "storage", catalog, monkeypatch)

    # 1. Audio-only edit preserves images, voiceover, AND subtitles visual_provenance!
    sb_audio_edit = copy.deepcopy(steps["storyboard"].output)
    sb_audio_edit["storyboard"]["audio_intentions"][2]["anchor"]["offset_seconds"] = 0.8
    update_step_content(db_session, video, "storyboard", sb_audio_edit, "Shift SFX hit")
    db_session.refresh(video)
    st_by_name = {s.name: s for s in video.steps}

    assert st_by_name["images"].status == "done"
    assert st_by_name["voiceover"].status == "done"
    assert st_by_name["render"].status == "stale"
    assert st_by_name["subtitles"].status == "stale"
    assert isinstance(st_by_name["subtitles"].output["subtitles"].get("visual_provenance"), dict)

    # 2. Combined motion + audio edit clears subtitles visual_provenance (cannot reuse stale visual stream!)
    sb_combo = copy.deepcopy(st_by_name["storyboard"].output)
    sb_combo["storyboard"]["scenes"][0]["visual_beats"][0]["motion"]["movement"] = "push_in"
    sb_combo["storyboard"]["audio_intentions"][2]["anchor"]["offset_seconds"] = 1.0
    update_step_content(db_session, video, "storyboard", sb_combo, "Change motion + audio")
    db_session.refresh(video)
    st_by_name = {s.name: s for s in video.steps}

    assert st_by_name["images"].status == "done"
    assert st_by_name["voiceover"].status == "done"
    assert st_by_name["subtitles"].output["subtitles"].get("visual_provenance") is None


# ---------------------------------------------------------------------------
# 2. Dependency Identity & Strict Eligibility Evaluation Tests
# ---------------------------------------------------------------------------


def test_dependency_identities_and_eligibility_rejections(tmp_path):
    narr = _write_wav(tmp_path / "narr.wav", duration=2.0)
    uncap = _make_tiny_mp4(tmp_path / "uncap.mp4", narr, color="navy", duration=2.0)
    cap = _make_tiny_mp4(tmp_path / "cap.mp4", narr, color="darkred", duration=2.0)
    ass = tmp_path / "subtitles.ass"
    ass.write_text("[Script Info]\nTitle: Test\n", encoding="utf-8")

    scenes = [SceneTimingInterval(scene_index=1, start_time=0.0, end_time=2.0)]
    beats = [BeatTimingInterval(beat_id="b1", scene_index=1, order=1, start_time=0.0, end_time=2.0)]
    descs = [{
        "scene_index": 1, "beat_id": "b1", "order": 1,
        "image_file": "img1.png", "image_sha256": "a" * 64,
        "shot_type": "medium", "focal_point": "center",
        "motion": {"movement": "static", "intensity": "subtle"},
        "start_frame": 0, "frames": 30,
    }]

    base_ids = compute_visual_render_identities(
        visual_style_id="cinematic_documentary",
        visual_style_snapshot_hash="snap1",
        target_width=320, target_height=240, target_fps=15, motion_scale=1.0,
        beat_visual_descriptors=descs,
        narration_rel_path="audio/narr.wav",
        narration_file_sha256=compute_file_checksum(narr),
        narration_duration_seconds=2.0,
        alignment_hash="align1",
        scene_intervals=scenes, beat_intervals=beats,
        total_frames=30, expected_video_duration_seconds=2.0,
    )
    prov_u = build_render_visual_provenance(
        mp4_path=uncap, identities=base_ids,
        scene_intervals=scenes, beat_intervals=beats,
        target_fps=15, expected_video_duration_seconds=2.0,
    )
    prov_c = build_subtitle_visual_provenance(
        captioned_mp4_path=cap,
        visual_render_identity_hash=base_ids["visual_render_identity_hash"],
        subtitle_style="clean_cinematic",
        alignment_hash="align1",
        ass_abs_path=ass,
    )
    prev_ren = {"render": {"visual_provenance": prov_u}}
    prev_sub = {"ass_path": str(ass), "subtitles": {"style": "clean_cinematic", "visual_provenance": prov_c}}

    # Baseline: both uncaptioned & captioned eligible
    ok = evaluate_audio_remux_eligibility(
        previous_render_output=prev_ren, previous_subtitles_output=prev_sub,
        current_identities=base_ids, current_alignment_hash="align1", storage_root=tmp_path,
    )
    assert ok.eligible is True
    assert ok.captioned_eligible is True

    # Legacy render lacking visual_provenance -> rejected
    legacy = evaluate_audio_remux_eligibility(
        previous_render_output={"render": {"video_path": str(uncap)}},
        previous_subtitles_output=prev_sub,
        current_identities=base_ids, current_alignment_hash="align1", storage_root=tmp_path,
    )
    assert legacy.eligible is False
    assert "visual_provenance" in legacy.reason

    # Changed image SHA-256 -> rejected
    descs_img = copy.deepcopy(descs)
    descs_img[0]["image_sha256"] = "b" * 64
    ids_img = compute_visual_render_identities(
        visual_style_id="cinematic_documentary", visual_style_snapshot_hash="snap1",
        target_width=320, target_height=240, target_fps=15, motion_scale=1.0,
        beat_visual_descriptors=descs_img,
        narration_rel_path="audio/narr.wav", narration_file_sha256=compute_file_checksum(narr),
        narration_duration_seconds=2.0, alignment_hash="align1",
        scene_intervals=scenes, beat_intervals=beats,
        total_frames=30, expected_video_duration_seconds=2.0,
    )
    rej_img = evaluate_audio_remux_eligibility(
        previous_render_output=prev_ren, previous_subtitles_output=prev_sub,
        current_identities=ids_img, current_alignment_hash="align1", storage_root=tmp_path,
    )
    assert rej_img.eligible is False
    assert "visual content" in rej_img.reason

    # Changed subtitle style -> uncaptioned STILL eligible, captioned REJECTED!
    prev_sub_style = copy.deepcopy(prev_sub)
    prev_sub_style["subtitles"]["style"] = "bold_pop"
    res_style = evaluate_audio_remux_eligibility(
        previous_render_output=prev_ren, previous_subtitles_output=prev_sub_style,
        current_identities=base_ids, current_alignment_hash="align1", storage_root=tmp_path,
    )
    assert res_style.eligible is True
    assert res_style.captioned_eligible is False
    assert res_style.captioned_reason == "subtitle_style_or_timing_changed"

    # Modified ASS file -> captioned REJECTED!
    ass.write_text("[Script Info]\nTitle: Modified\n", encoding="utf-8")
    res_ass = evaluate_audio_remux_eligibility(
        previous_render_output=prev_ren, previous_subtitles_output=prev_sub,
        current_identities=base_ids, current_alignment_hash="align1", storage_root=tmp_path,
    )
    assert res_ass.eligible is True
    assert res_ass.captioned_eligible is False

    # Missing / corrupt uncaptioned MP4 -> rejected!
    uncap.write_bytes(b"not_an_mp4")
    res_corrupt = evaluate_audio_remux_eligibility(
        previous_render_output=prev_ren, previous_subtitles_output=prev_sub,
        current_identities=base_ids, current_alignment_hash="align1", storage_root=tmp_path,
    )
    assert res_corrupt.eligible is False
    assert "SHA-256 mismatch" in res_corrupt.reason


# ---------------------------------------------------------------------------
# 3. Actual FFmpeg Lossless Stream-Copy Remux & AAC Peak Guard Tests
# ---------------------------------------------------------------------------


def test_ffmpeg_lossless_dual_remux_h264_and_aac_cryptographic_identity(tmp_path):
    catalog = _make_isolated_catalog(tmp_path)
    narr = _write_wav(tmp_path / "narr.wav", duration=2.0, freq=260.0, amp=0.25)
    uncap_src = _make_tiny_mp4(tmp_path / "src_uncap.mp4", narr, color="navy", duration=2.0)
    cap_src = _make_tiny_mp4(tmp_path / "src_cap.mp4", narr, color="darkgreen", duration=2.0)
    ass = tmp_path / "subtitles.ass"
    ass.write_text("[Script Info]\nTitle: Test\n", encoding="utf-8")

    scenes = [SceneTimingInterval(scene_index=1, start_time=0.0, end_time=2.0)]
    beats = [BeatTimingInterval(beat_id="b1", scene_index=1, order=1, start_time=0.0, end_time=2.0)]
    descs = [{
        "scene_index": 1, "beat_id": "b1", "order": 1,
        "image_file": "img1.png", "image_sha256": "a" * 64,
        "shot_type": "medium", "focal_point": "center",
        "motion": {"movement": "static", "intensity": "subtle"},
        "start_frame": 0, "frames": 30,
    }]
    ids = compute_visual_render_identities(
        visual_style_id="cinematic_documentary", visual_style_snapshot_hash="snap1",
        target_width=320, target_height=240, target_fps=15, motion_scale=1.0,
        beat_visual_descriptors=descs,
        narration_rel_path="narr.wav", narration_file_sha256=compute_file_checksum(narr),
        narration_duration_seconds=2.0, alignment_hash=None,
        scene_intervals=scenes, beat_intervals=beats,
        total_frames=30, expected_video_duration_seconds=2.0,
    )
    prov_u = build_render_visual_provenance(
        mp4_path=uncap_src, identities=ids, scene_intervals=scenes, beat_intervals=beats,
        target_fps=15, expected_video_duration_seconds=2.0,
    )
    prov_c = build_subtitle_visual_provenance(
        captioned_mp4_path=cap_src,
        visual_render_identity_hash=ids["visual_render_identity_hash"],
        subtitle_style="clean_cinematic",
        alignment_hash=None,
        ass_abs_path=ass,
    )
    elig = evaluate_audio_remux_eligibility(
        previous_render_output={"render": {"visual_provenance": prov_u}},
        previous_subtitles_output={"ass_path": str(ass), "subtitles": {"style": "clean_cinematic", "visual_provenance": prov_c}},
        current_identities=ids, current_alignment_hash=None, storage_root=tmp_path,
    )
    assert elig.eligible and elig.captioned_eligible

    plan = AudioResolver(catalog).resolve_plan(
        [AudioIntention.model_validate(i) for i in _make_sample_intentions()]
    )
    out_u = tmp_path / "out_uncap.mp4"
    out_c = tmp_path / "out_cap.mp4"

    before_tmp = set(Path(tempfile.gettempdir()).glob("shorts_audio_remux_*"))
    svc = AudioRemuxService(catalog=catalog)
    res = svc.remux_audio_only(
        eligibility=elig,
        resolved_audio_plan=plan,
        audio_plan_identity_hash="plan_hash_v1",
        narration_wav_path=narr,
        narration_duration_seconds=2.0,
        alignment=None,
        output_uncaptioned_path=out_u,
        output_captioned_path=out_c,
        regeneration_mode="remix",
    )
    after_tmp = set(Path(tempfile.gettempdir()).glob("shorts_audio_remux_*"))
    assert after_tmp == before_tmp  # Temp workspace cleanly removed!

    # Bit-exact H.264 video packet preservation on BOTH outputs!
    assert res.video_stream_preserved is True
    assert res.reused_captioned is True
    assert res.captioned_video_stream_preserved is True
    assert res.captioned_audio_stream_identical is True
    assert compute_encoded_stream_hash(out_u, stream_kind="video") == compute_encoded_stream_hash(uncap_src, stream_kind="video")
    assert compute_encoded_stream_hash(out_c, stream_kind="video") == compute_encoded_stream_hash(cap_src, stream_kind="video")

    # Identical single-encoded AAC stream in BOTH outputs, distinct from original audio!
    aac_u = compute_encoded_stream_hash(out_u, stream_kind="audio")
    aac_c = compute_encoded_stream_hash(out_c, stream_kind="audio")
    assert aac_u == aac_c == res.encoded_audio_stream_hash
    assert aac_u != compute_encoded_stream_hash(uncap_src, stream_kind="audio")

    # Frame count, geometry, pix_fmt preserved
    p_src = probe_mp4_streams(uncap_src)
    p_out = probe_mp4_streams(out_u)
    assert p_out.frame_count == p_src.frame_count
    assert (p_out.width, p_out.height, p_out.fps, p_out.pix_fmt) == (p_src.width, p_src.height, p_src.fps, p_src.pix_fmt)

    # Decoded AAC true peak stays safely <= -1.0 dBTP!
    dec_wav = tmp_path / "dec.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(out_u), "-vn", "-c:a", "pcm_s16le", str(dec_wav)], check=True)
    m = measure_stereo_audio(dec_wav)
    assert m.true_peak_dbtp <= AAC_TRUE_PEAK_CEILING_DBTP + 0.05


def test_aac_overshoot_bounded_single_retry_guard(tmp_path):
    """Master WAV with peak slightly above -1.0 dBTP after AAC encoding triggers bounded 1-retry trim <= -1.0 dBTP."""
    sr = 44100
    t = np.arange(sr * 2, dtype=np.float32) / float(sr)
    # Peak at -0.5 dBFS -> AAC decode exceeds -1.0 dBTP ceiling by ~0.5 dB -> 1 bounded retry pulls it to ~-1.5 dBTP
    sig = (0.94 * np.sin(2.0 * math.pi * 440.0 * t)).astype(np.float32)
    hot_wav = tmp_path / "hot.wav"
    sf.write(str(hot_wav), np.stack([sig, sig], axis=1), sr, subtype="PCM_16")

    svc = AudioRemuxService()
    aac_out = tmp_path / "master.m4a"
    meas, corr_db, attempts, warnings = svc._encode_aac_with_overshoot_guard(
        input_wav=hot_wav,
        output_m4a=aac_out,
        target_duration_seconds=2.0,
        is_mixed=True,
    )
    assert attempts == 2
    assert -3.0 <= corr_db < 0.0
    assert meas.true_peak_dbtp is not None
    assert meas.true_peak_dbtp <= AAC_TRUE_PEAK_CEILING_DBTP + 0.05


# ---------------------------------------------------------------------------
# 4. End-to-End `generate_render_step` Fast Path, Consecutive Remux & Fallback
# ---------------------------------------------------------------------------


def test_generate_render_step_fast_path_consecutive_remux_and_full_fallback(db_session, tmp_path, monkeypatch):
    catalog = _make_isolated_catalog(tmp_path)
    _, video, steps = _seed_full_video_in_db(db_session, tmp_path / "storage", catalog, monkeypatch)

    orig_uncap_vhash = compute_encoded_stream_hash(Path(steps["render"].output["video_path"]), stream_kind="video")
    orig_cap_vhash = compute_encoded_stream_hash(Path(steps["subtitles"].output["captioned_video_path"]), stream_kind="video")

    # 1. Audio-only edit -> `generate_render_step` MUST take `audio_only_remux` fast path without libx264!
    sb_edit = copy.deepcopy(steps["storyboard"].output)
    sb_edit["storyboard"]["audio_intentions"][2]["anchor"]["offset_seconds"] = 0.75
    update_step_content(db_session, video, "storyboard", sb_edit, "Audio-only tweak")
    db_session.refresh(video)

    # Guard against libx264 visual encoding, TTS, or image generation!
    real_run = subprocess.run

    def _forbid_libx264(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "libx264" in cmd:
            raise AssertionError(f"Unexpected libx264 visual re-encode during audio-only remux: {cmd}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _forbid_libx264)

    prev = {s.name: s.output for s in video.steps if s.name in ("storyboard", "images", "voiceover")}
    render_st = next(s for s in video.steps if s.name == "render")
    render_st.status = "running"
    db_session.commit()
    remux_out = generate_render_step(video=video, prev=prev, step=render_st, audio_catalog=catalog)
    render_st.output = remux_out
    render_st.status = "done"
    db_session.commit()
    db_session.refresh(video)

    assert remux_out["render"]["render_execution_mode"] == "audio_only_remux"
    assert remux_out["render"]["audio_remux"]["video_stream_preserved"] is True
    assert remux_out["render"]["audio_remux"]["reused_captioned"] is True
    assert remux_out["render"]["audio_remux"]["captioned_audio_stream_identical"] is True

    sub_st = next(s for s in video.steps if s.name == "subtitles")
    assert sub_st.status == "done"
    new_u_path = Path(remux_out["video_path"])
    new_c_path = Path(sub_st.output["captioned_video_path"])
    assert compute_encoded_stream_hash(new_u_path, stream_kind="video") == orig_uncap_vhash
    assert compute_encoded_stream_hash(new_c_path, stream_kind="video") == orig_cap_vhash
    assert compute_encoded_stream_hash(new_u_path, stream_kind="audio") == compute_encoded_stream_hash(new_c_path, stream_kind="audio")

    # 2. Consecutive SECOND audio-only remux right after the first also succeeds!
    sb_edit2 = copy.deepcopy(steps["storyboard"].output)
    sb_edit2["storyboard"]["audio_intentions"][2]["anchor"]["offset_seconds"] = 1.0
    update_step_content(db_session, video, "storyboard", sb_edit2, "Second audio tweak")
    db_session.refresh(video)

    prev2 = {s.name: s.output for s in video.steps if s.name in ("storyboard", "images", "voiceover")}
    render_st = next(s for s in video.steps if s.name == "render")
    render_st.status = "running"
    db_session.commit()
    remux_out2 = generate_render_step(video=video, prev=prev2, step=render_st, audio_catalog=catalog)
    render_st.output = remux_out2
    render_st.status = "done"
    db_session.commit()
    assert remux_out2["render"]["render_execution_mode"] == "audio_only_remux"
    assert remux_out2["render"]["audio_remux"]["reused_captioned"] is True

    # 3. Change an image byte -> normal `generate_render_step` MUST fall back cleanly to `full_render`!
    monkeypatch.setattr(subprocess, "run", real_run)
    img_path = (tmp_path / "storage" / str(video.id) / "images" / "scene_1.png")
    _write_synthetic_image(img_path, (200, 30, 30))
    render_st = next(s for s in video.steps if s.name == "render")
    render_st.status = "running"
    db_session.commit()
    full_out = generate_render_step(video=video, prev=prev2, step=render_st, audio_catalog=catalog)
    assert full_out["render"]["render_execution_mode"] == "full_render"
    assert "visual content" in (full_out["render"].get("remux_fallback_reason") or "")


@pytest.mark.parametrize("timing_saved", [True, False])
def test_sound_edit_works_on_video_with_older_word_timing(db_session, tmp_path, monkeypatch, timing_saved):
    """After ALIGNMENT_CONFIG_VERSION changes, a sound-only edit on an older video must still finish."""
    catalog = _make_isolated_catalog(tmp_path)
    with monkeypatch.context() as older:
        older.setattr("app.subtitles.alignment.ALIGNMENT_CONFIG_VERSION", "v2_caption_grouping")
        _, video, steps = _seed_full_video_in_db(db_session, tmp_path / "storage", catalog, monkeypatch)

    if not timing_saved:
        vo = copy.deepcopy(steps["voiceover"].output)
        for part in (vo, vo["voiceover"], vo["voiceover"]["items"][0]):
            part.pop("alignment_hash", None)
            part.pop("timing_type", None)
        steps["voiceover"].output = vo
        db_session.commit()

    sb_edit = copy.deepcopy(steps["storyboard"].output)
    sb_edit["storyboard"]["audio_intentions"][2]["anchor"]["offset_seconds"] = 0.75
    update_step_content(db_session, video, "storyboard", sb_edit, "Audio-only tweak")
    db_session.refresh(video)
    prev = {s.name: s.output for s in video.steps if s.name in ("storyboard", "images", "voiceover")}
    render_st = next(s for s in video.steps if s.name == "render")
    render_st.status = "running"
    db_session.commit()
    out = generate_render_step(video=video, prev=prev, step=render_st, audio_catalog=catalog)
    assert Path(out["video_path"]).is_file()
    # Saved timing keeps the fast path. Without it the timing is found again and the video re-renders.
    expected_mode = "audio_only_remux" if timing_saved else "full_render"
    assert out["render"]["render_execution_mode"] == expected_mode


# ---------------------------------------------------------------------------
# 5. Explicit Audio-Only API (`POST /videos/{id}/audio/regenerate`) — Modes A/B/C & HTTP 409
# ---------------------------------------------------------------------------


def test_audio_regenerate_api_modes_and_ineligible_409(db_session, tmp_path, monkeypatch):
    catalog = _make_isolated_catalog(tmp_path)
    user, video, steps = _seed_full_video_in_db(db_session, tmp_path / "storage", catalog, monkeypatch)

    from app.deps import current_user

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: user
    try:
        client = TestClient(app)

        # Mode A (remix) -> HTTP 202, enqueues render job with _pending_audio_regeneration
        resp = client.post(f"/videos/{video.id}/audio/regenerate", json={"mode": "remix"})
        assert resp.status_code == 202, resp.text
        jobs = db_session.scalars(select(PipelineJob).where(PipelineJob.video_id == video.id)).all()
        assert len(jobs) == 1
        assert jobs[0].step_name == "render"
        assert jobs[0].run_all is False
        db_session.refresh(video)
        render_st = next(s for s in video.steps if s.name == "render")
        assert render_st.output["_pending_audio_regeneration"]["mode"] == "remix"
        assert render_st.output["_pending_audio_regeneration"]["strict_audio_only"] is True

        # Cancel job so we can test Mode C (`update_intentions`)
        jobs[0].status = "cancelled"
        render_st.status = "done"
        db_session.commit()

        # Mode C (`update_intentions`) -> deterministically reuses unchanged music & ambience, resolves updated SFX
        new_intents = _make_sample_intentions(offset=0.9)
        resp_c = client.post(
            f"/videos/{video.id}/audio/regenerate",
            json={"mode": "update_intentions", "audio_intentions": new_intents},
        )
        assert resp_c.status_code == 202, resp_c.text
        db_session.refresh(video)
        sb_st = next(s for s in video.steps if s.name == "storyboard")
        items_by_id = {it["intention"]["intention_id"]: it for it in sb_st.output["storyboard"]["resolved_audio_plan"]["items"]}
        assert items_by_id["mus_main"]["reused_previous_selection"] is True
        assert items_by_id["amb_wind"]["reused_previous_selection"] is True
        assert items_by_id["sfx_hit"]["intention"]["anchor"]["offset_seconds"] == 0.9

        # Cancel job, simulate legacy video lacking visual_provenance -> HTTP 409, NO job enqueued!
        for j in db_session.scalars(select(PipelineJob).where(PipelineJob.video_id == video.id)).all():
            j.status = "cancelled"
        render_st = next(s for s in video.steps if s.name == "render")
        legacy_out = copy.deepcopy(render_st.output)
        legacy_out["render"].pop("visual_provenance", None)
        render_st.output = legacy_out
        render_st.status = "done"
        db_session.commit()

        resp_409 = client.post(f"/videos/{video.id}/audio/regenerate", json={"mode": "re_resolve"})
        assert resp_409.status_code == 409
        assert "visual_provenance" in resp_409.json()["detail"]
        active = db_session.scalars(
            select(PipelineJob).where(PipelineJob.video_id == video.id, PipelineJob.status.in_(["queued", "running"]))
        ).all()
        assert active == []
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 6. Atomic Dual-Artifact Publication, Lease Fencing, Stale Rejection & Narration-Only
# ---------------------------------------------------------------------------


def test_atomic_promote_fencing_stale_rejection_and_missing_caption_staleness(db_session, tmp_path, monkeypatch):
    catalog = _make_isolated_catalog(tmp_path)
    _, video, steps = _seed_full_video_in_db(db_session, tmp_path / "storage", catalog, monkeypatch)

    orig_u = Path(steps["render"].output["video_path"])
    orig_c = Path(steps["subtitles"].output["captioned_video_path"])
    orig_u_sha = compute_file_checksum(orig_u)
    orig_c_sha = compute_file_checksum(orig_c)

    plan_hash = compute_audio_plan_identity_hash(steps["storyboard"].output)
    snap_hash = canonical_snapshot_hash(video.visual_style_snapshot)

    lease_tok = uuid.uuid4()
    job = PipelineJob(
        id=uuid.uuid4(),
        video_id=video.id,
        step_name="render",
        status="running",
        lease_token=lease_tok,
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    steps["render"].status = "running"
    db_session.add(job)
    db_session.commit()

    # 1. Revoked worker lease token -> atomic_promote_audio_remux rejects & preserves previous MP4s!
    tmp_u = tmp_path / "stage_u.mp4"
    tmp_c = tmp_path / "stage_c.mp4"
    tmp_u.write_bytes(orig_u.read_bytes())
    tmp_c.write_bytes(orig_c.read_bytes())

    with pytest.raises(RenderPipelineError, match="superseded"):
        atomic_promote_audio_remux(
            temp_uncaptioned_path=tmp_u,
            final_uncaptioned_path=orig_u.parent.parent / "final_video.mp4",
            temp_captioned_path=tmp_c,
            final_captioned_path=orig_c.parent.parent / "final_video_captioned.mp4",
            session=db_session,
            video_id=video.id,
            expected_hash=snap_hash,
            expected_style_id=video.visual_style_id,
            expected_audio_plan_hash=plan_hash,
            expected_job_id=job.id,
            expected_lease_token=uuid.uuid4(),  # wrong lease token!
        )
    assert compute_file_checksum(orig_u) == orig_u_sha
    assert compute_file_checksum(orig_c) == orig_c_sha

    # 2. Concurrent storyboard audio edit -> rejected by BOTH atomic_promote_audio_remux & complete_job!
    mutated_sb = copy.deepcopy(steps["storyboard"].output)
    mutated_sb["storyboard"]["audio_intentions"][0]["prominence"] = "featured"
    steps["storyboard"].output = mutated_sb
    db_session.commit()

    tmp_u2 = tmp_path / "stage_u2.mp4"
    tmp_u2.write_bytes(orig_u.read_bytes())
    with pytest.raises(RenderPipelineError, match="superseded"):
        atomic_promote_audio_remux(
            temp_uncaptioned_path=tmp_u2,
            final_uncaptioned_path=orig_u.parent.parent / "final_video.mp4",
            temp_captioned_path=None,
            final_captioned_path=None,
            session=db_session,
            video_id=video.id,
            expected_hash=snap_hash,
            expected_style_id=video.visual_style_id,
            expected_audio_plan_hash=plan_hash,
            expected_job_id=job.id,
            expected_lease_token=lease_tok,
        )

    assert complete_job(
        db_session,
        job_id=job.id,
        lease_token=lease_tok,
        output={"video_path": str(orig_u), "meta": {"audio_plan_identity_hash": plan_hash}},
    ) is False

    # 3. Uncaptioned-only promotion when subtitles was previously 'done' MUST mark subtitles 'stale'
    # so mismatched old-audio captioned output is never served!
    new_plan_hash = compute_audio_plan_identity_hash(steps["storyboard"].output)
    job2 = PipelineJob(
        id=uuid.uuid4(),
        video_id=video.id,
        step_name="render",
        status="running",
        lease_token=lease_tok,
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    job.status = "cancelled"
    steps["render"].status = "running"
    steps["subtitles"].status = "done"
    db_session.add(job2)
    db_session.commit()

    tmp_u3 = tmp_path / "stage_u3.mp4"
    tmp_u3.write_bytes(orig_u.read_bytes())
    promoted_u, promoted_c = atomic_promote_audio_remux(
        temp_uncaptioned_path=tmp_u3,
        final_uncaptioned_path=orig_u.parent.parent / "final_video.mp4",
        temp_captioned_path=None,
        final_captioned_path=None,
        session=db_session,
        video_id=video.id,
        expected_hash=snap_hash,
        expected_style_id=video.visual_style_id,
        expected_audio_plan_hash=new_plan_hash,
        expected_job_id=job2.id,
        expected_lease_token=lease_tok,
    )
    assert Path(promoted_u).is_file()
    assert promoted_c is None
    db_session.refresh(steps["subtitles"])
    assert steps["subtitles"].status == "stale"
    assert steps["subtitles"].output["captioned_video_path"] is None


def test_narration_only_remux_compatibility_and_strict_optional_failure(tmp_path):
    """Narration-only (no audio plan) remux works cleanly; strict_optional_audio=True fails safely on broken optional audio."""
    narr = _write_wav(tmp_path / "narr.wav", duration=2.0)
    uncap_src = _make_tiny_mp4(tmp_path / "src_u.mp4", narr, color="navy", duration=2.0)

    scenes = [SceneTimingInterval(scene_index=1, start_time=0.0, end_time=2.0)]
    beats = [BeatTimingInterval(beat_id="b1", scene_index=1, order=1, start_time=0.0, end_time=2.0)]
    descs = [{
        "scene_index": 1, "beat_id": "b1", "order": 1,
        "image_file": "img1.png", "image_sha256": "a" * 64,
        "shot_type": "medium", "focal_point": "center",
        "motion": {"movement": "static", "intensity": "subtle"},
        "start_frame": 0, "frames": 30,
    }]
    ids = compute_visual_render_identities(
        visual_style_id="cinematic_documentary", visual_style_snapshot_hash="snap1",
        target_width=320, target_height=240, target_fps=15, motion_scale=1.0,
        beat_visual_descriptors=descs,
        narration_rel_path="narr.wav", narration_file_sha256=compute_file_checksum(narr),
        narration_duration_seconds=2.0, alignment_hash=None,
        scene_intervals=scenes, beat_intervals=beats,
        total_frames=30, expected_video_duration_seconds=2.0,
    )
    prov_u = build_render_visual_provenance(
        mp4_path=uncap_src, identities=ids, scene_intervals=scenes, beat_intervals=beats,
        target_fps=15, expected_video_duration_seconds=2.0,
    )
    elig = evaluate_audio_remux_eligibility(
        previous_render_output={"render": {"visual_provenance": prov_u}},
        previous_subtitles_output=None,
        current_identities=ids, current_alignment_hash=None, storage_root=tmp_path,
    )

    svc = AudioRemuxService()
    out_narr = tmp_path / "narr_only.mp4"
    res = svc.remux_audio_only(
        eligibility=elig,
        resolved_audio_plan=None,
        audio_plan_identity_hash="empty_plan",
        narration_wav_path=narr,
        narration_duration_seconds=2.0,
        alignment=None,
        output_uncaptioned_path=out_narr,
        output_captioned_path=None,
        regeneration_mode="remix",
    )
    assert out_narr.is_file()
    assert res.audio_mix_telemetry["status"] == "narration_only"
    assert res.video_stream_preserved is True
    assert res.reused_captioned is False

    # Broken plan with strict_optional_audio=True MUST raise instead of silently overwriting with narration-only!
    bad_plan = {"schema_version": "INVALID_SCHEMA_PAYLOAD"}
    out_fail = tmp_path / "should_not_exist.mp4"
    with pytest.raises(Exception):
        svc.remux_audio_only(
            eligibility=elig,
            resolved_audio_plan=bad_plan,
            audio_plan_identity_hash="bad_plan",
            narration_wav_path=narr,
            narration_duration_seconds=2.0,
            alignment=None,
            output_uncaptioned_path=out_fail,
            output_captioned_path=None,
            strict_optional_audio=True,
        )
    assert not out_fail.exists()
