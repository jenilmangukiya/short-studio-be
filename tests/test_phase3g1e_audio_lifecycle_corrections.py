"""Comprehensive regression suite for Phase 3G.1E: Audio Planning Lifecycle Corrections.

Tests actual pipeline mutation functions (`generate_storyboard_step`, `update_step_content`,
`rollback_step`, `request_audio_regeneration`, `generate_render_step`, `AudioRemuxService`,
`classify_storyboard_changes`, `compute_audio_plan_identity_hash`) with isolated test data.

Covers:
1. Intentional silence surviving motion-only PATCH (classifying as `motion_only`, skipping
   unnecessary AudioResolver re-resolution, preserving downstream `intentional_narration_only`).
2. Intentional silence surviving `re_resolve`, `remix`, `force_refresh`, and `audio_force_refresh` PATCH.
3. Adding active audio intentions invalidating contradictory silence state, and rollback restoring
   intentional silence + original planning metadata & audio identity hash.
4. Manual ambience/SFX additions to `music_only` plans and manual music additions to `omit_music`
   plans (via both storyboard PATCH and `POST /audio/regenerate` `mode="update_intentions"`),
   plus verifying unchanged intentions never reintroduce Video Bible music promotion.
5. Removing all intentions (`[]`) without falsely assuming intentional silence (downstream render
   classifies as `no_audio_plan`, distinct from `intentional_narration_only`).
6. Degraded planning metadata after manual edits: kept on motion-only / unresolved / empty edits,
   cleared cleanly (including `[AudioPlan][Degraded]` warnings) only when a manual edit produces
   a genuinely resolved soundtrack.
7. No-op PATCH preserving metadata, combined motion+audio PATCH, client metadata/warning spoofing
   rejection, and audio/visual identity hash correctness.
"""

from __future__ import annotations

import copy
import math
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock
import uuid
import wave

import numpy as np
from PIL import Image
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.audio.ai_planner import AudioPlanningLLMOutput
from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioPlan,
)
from app.audio.remux import (
    AudioRemuxService,
    build_render_visual_provenance,
    compute_audio_plan_identity_hash,
    compute_visual_render_identities,
    evaluate_audio_remux_eligibility,
)
from app.audio.resolver import AudioResolver
from app.audio.timeline import BeatTimingInterval, SceneTimingInterval
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
)
from app.config import settings as app_settings
from app.db import Base
from app.llm.base import LLMError, LLMResult
from app.models import Channel, User, Video
from app.pipeline import (
    LEGACY_EIGHT_STEPS,
    init_steps,
    request_audio_regeneration,
    rollback_step,
    update_step_content,
)
from app.steps.render import generate_render_step
from app.steps.storyboard import (
    BeatMotionPlan,
    SceneInput,
    StoryboardLLMOutput,
    VisualBeat,
    classify_storyboard_changes,
    generate_storyboard_step,
)
from app.styles.registry import canonical_snapshot_hash, get_style_by_id
from app.subtitles.types import SubtitleResult, SubtitleSegment, WordTimestamp


# ---------------------------------------------------------------------------
# Helpers: Isolated Catalog, Media, DB & Scripted LLM
# ---------------------------------------------------------------------------


def _write_tone_wav(path: Path, *, duration: float = 4.0, freq: float = 220.0, amp: float = 0.18, sr: int = 44100, channels: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration * sr))
    t = np.arange(n, dtype=np.float64) / sr
    pcm = np.clip((amp * np.sin(2.0 * math.pi * freq * t)) * 32767.0, -32767, 32767).astype(np.int16)
    frames = np.column_stack([pcm, pcm]).ravel() if channels == 2 else pcm
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(frames.tobytes())
    return path


def _build_isolated_catalog(tmp_path: Path) -> AudioLibraryCatalog:
    lib_dir = tmp_path / "audio_lib_3g1e"
    cat = AudioLibraryCatalog(lib_dir)

    def _add(asset_id: str, name: str, asset_type: str, desc: str, tags: list[str], moods: list[str], freq: float, environments=None, events=None):
        rel = f"{asset_type}/{asset_id}.wav"
        wav_path = _write_tone_wav(lib_dir / rel, duration=6.0, freq=freq)
        cat.register_asset(
            AudioAsset(
                id=asset_id,
                name=name,
                asset_type=asset_type,
                description=desc,
                tags=tags,
                moods=moods,
                energy="low",
                environments=environments or [],
                events=events or [],
                technical=AudioTechnicalMetadata(
                    path=rel,
                    format="wav",
                    duration_seconds=6.0,
                    sample_rate=44100,
                    channels=2,
                    file_size_bytes=wav_path.stat().st_size,
                    checksum=compute_file_checksum(wav_path),
                    loudness=AudioLoudness(integrated_lufs=-18.0, true_peak_dbtp=-6.0, sample_peak_dbfs=-6.0, rms_dbfs=-21.0),
                    loop_suitable=(asset_type in ("music", "ambience")),
                    loop_verified=False,
                ),
                license=AudioLicense(
                    license_id="CC0-1.0",
                    source_provider="synthetic_test",
                    source_url="https://example.test/3g1e",
                    provider_asset_id=asset_id,
                    creator="Test Suite",
                    commercial_use_allowed=True,
                    attribution_required=False,
                    verification_status="verified",
                ),
            )
        )

    _add("mus_dark_drone", "Dark Ambient Drone", "music", "Minimal dark ambient synthesizer drone.", ["dark", "ambient", "drone", "minimal", "instrumental"], ["dark", "tense", "somber"], freq=110.0)
    _add("mus_quiet_piano", "Quiet Solo Piano", "music", "Sparse reflective solo piano underscore.", ["piano", "reflective", "sparse", "minimal", "instrumental"], ["reflective", "calm", "somber"], freq=150.0)
    _add("amb_polar_wind", "Continuous Polar Wind", "ambience", "Steady cold wind blowing across Antarctic sea ice.", ["wind", "cold", "polar", "ice", "outdoor"], ["cold", "bleak"], freq=220.0, environments=["polar", "antarctic", "ice", "outdoor"], events=["wind"])
    _add("sfx_wood_creak", "Heavy Wooden Hull Creak", "sfx", "Deep strained wooden ship hull timbers creaking.", ["wood", "creak", "timber", "hull"], ["tense"], freq=310.0, events=["wood_creak"])
    return cat


def _make_valid_visual_output() -> tuple[str, StoryboardLLMOutput]:
    lines = [
        ("Ice gripped the wooden hull tightly.", "establishing", "wide", "eye-level", "Wooden hull in ice", "Wooden ship held fast in converging polar sea ice.", "cinematic_illustration", "push_in"),
        ("Then the strained timbers began to creak.", "action_event", "close-up", "low-angle", "Strained timbers", "Close view of heavy dark timbers flexing under ice pressure.", "physical_close_up", "static"),
        ("Crew members watched the masts lean sideways.", "human_experience", "medium", "eye-level", "Bundled sailors", "Sailors in heavy wool coats looking up at listing masts.", "cinematic_illustration", "drift"),
        ("Pressure ridges rose higher across the white expanse.", "environmental_context", "aerial", "high-angle", "Polar ridges", "High view over fractured white sea ice surrounding the ship.", "cinematic_illustration", "pull_out"),
        ("Men unloaded crates onto a drifting floe.", "action_event", "medium", "eye-level", "Supply crates", "Crew lowering provisions from the deck onto snow-covered ice.", "cinematic_illustration", "pan_right"),
        ("At last the broken hull slipped beneath dark water.", "narrative_resolution", "wide", "eye-level", "Polar horizon", "Shattered sea ice closing over the spot where the ship sank.", "cinematic_illustration", "pull_out"),
    ]
    narration = " ".join(x[0] for x in lines)
    scenes = [
        SceneInput(
            narration=nar,
            visual_intent=v_int,
            visual_purpose=f"Illustrate scene {idx}",
            environment="Antarctic pack ice",
            uses_anchor=(idx in (1, 2, 4, 6)),
            visual_beats=[
                VisualBeat(
                    id=f"beat_{idx}_1",
                    order=1,
                    narration_text=nar,
                    visual_description=desc,
                    visual_intent=v_int,
                    visual_purpose=f"Beat {idx}",
                    shot_type=shot,
                    camera_angle=angle,
                    focal_point=focal,
                    visual_technique=tech,
                    motion=BeatMotionPlan(movement=mov, intensity="subtle", focal_x=0.5, focal_y=0.42),
                )
            ],
        )
        for idx, (nar, v_int, shot, angle, focal, desc, tech, mov) in enumerate(lines, start=1)
    ]
    return narration, StoryboardLLMOutput(
        subject_anchor="A weathered wooden polar expedition ship with three dark masts.",
        environment_anchor="Vast snow-covered Antarctic pack ice under an overcast sky.",
        scenes=scenes,
    )


def _video_bible_dict(*, use_bg_music: bool = True) -> dict:
    return {
        "bible_id": "vb_3g1e",
        "topic_summary": "Endurance trapped in Antarctic ice",
        "audio_direction": {
            "use_background_music": use_bg_music,
            "music_cues": (
                [
                    {
                        "section": "entire_video",
                        "description": "Minimal dark tense ambient drone underscore.",
                        "moods": ["tense", "somber", "dark"],
                        "energy": "low",
                        "musical_characteristics": ["dark ambient drone", "minimal", "no vocals"],
                    }
                ]
                if use_bg_music
                else []
            ),
            "ambience_approach": "Sparse cold polar wind across sea ice.",
            "sound_design_preferences": "Subtle wooden hull timber creaks.",
            "context_constraints": ["historical_1915_to_1916", "no_modern_traffic"],
        },
    }


def _amb_intention() -> AudioIntention:
    return AudioIntention(
        intention_id="amb_polar_wind_1",
        asset_type="ambience",
        description="Cold polar wind across Antarctic sea ice.",
        identity_tags=["wind", "polar", "ice"],
        environments=["polar", "antarctic", "ice"],
        energy="low",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        prominence="subtle",
        context_constraints=["historical_1915_to_1916"],
    )


def _sfx_intention() -> AudioIntention:
    return AudioIntention(
        intention_id="sfx_creak_s2",
        asset_type="sfx",
        description="Heavy wooden hull timber creaking.",
        identity_tags=["wood", "creak", "timber"],
        events=["wood_creak"],
        anchor=AudioTimingAnchor(kind="beat_start", scene_index=2, beat_id="beat_2_1"),
        playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
        prominence="moderate",
    )


def _piano_music_intention() -> AudioIntention:
    return AudioIntention(
        intention_id="mus_custom_piano_1",
        asset_type="music",
        description="Sparse reflective solo piano underscore.",
        identity_tags=["piano", "reflective", "sparse"],
        moods=["reflective", "somber"],
        energy="low",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
        prominence="subtle",
    )


def _unresolvable_intention() -> AudioIntention:
    return AudioIntention(
        intention_id="sfx_laser_ufo",
        asset_type="sfx",
        description="Futuristic plasma laser beam explosion.",
        identity_tags=["laser", "plasma", "spaceship"],
        events=["laser_blast"],
        anchor=AudioTimingAnchor(kind="beat_start", scene_index=1, beat_id="beat_1_1"),
        playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
    )


class _TwoStageLLM:
    def __init__(self, visual_out, audio_out):
        self.provider_name = "test_ai"
        self.model = "test-model-v1"
        self._visual_out = visual_out
        self._audio_out = audio_out

    def generate_structured(self, *, prompt, response_model, task="storyboard", **kwargs) -> LLMResult:
        if response_model is AudioPlanningLLMOutput:
            if isinstance(self._audio_out, Exception):
                raise self._audio_out
            return LLMResult(
                output=self._audio_out,
                provider=self.provider_name,
                model=self.model,
                input_tokens=420,
                output_tokens=190,
                thinking_tokens=30,
                latency_seconds=0.15,
                task=task,
            )
        return LLMResult(
            output=self._visual_out,
            provider=self.provider_name,
            model=self.model,
            input_tokens=850,
            output_tokens=510,
            thinking_tokens=90,
            latency_seconds=0.30,
            task=task,
        )


def _seed_video_with_ai_storyboard(
    tmp_path: Path,
    monkeypatch,
    *,
    audio_llm_output,
    use_bg_music: bool = True,
    with_eligible_render: bool = False,
) -> tuple[Session, Video, AudioLibraryCatalog, Path]:
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    cat = _build_isolated_catalog(tmp_path)

    monkeypatch.setattr(app_settings, "storage_dir", str(storage_dir))
    monkeypatch.setattr(app_settings, "audio_library_dir", str(cat.library_dir))
    monkeypatch.setattr(app_settings, "audio_auto_discovery_enabled", False)
    monkeypatch.setattr(app_settings, "render_width", 360)
    monkeypatch.setattr(app_settings, "render_height", 640)
    monkeypatch.setattr(app_settings, "render_fps", 15)

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = Session(engine)

    user = User(email=f"u-{uuid.uuid4().hex[:6]}@test.local", password_hash="x")
    db.add(user)
    db.flush()
    channel = Channel(user_id=user.id, name="History", niche="history", settings={"voice": "am_adam"})
    db.add(channel)
    db.flush()

    preset = get_style_by_id("stylized_2d_narrative")
    video = Video(
        channel_id=channel.id,
        topic="The Ship That Was Crushed by Ice",
        visual_style_id=preset.id,
        visual_style_version=preset.version,
        visual_style_snapshot=preset.model_dump(),
        duration_mode="manual",
        target_duration=30,
    )
    db.add(video)
    db.flush()
    init_steps(db, video, steps=LEGACY_EIGHT_STEPS)
    db.flush()

    narration, visual_out = _make_valid_visual_output()
    vb_dict = _video_bible_dict(use_bg_music=use_bg_music)

    st_map = {s.name: s for s in video.steps}
    st_map["creative_direction"].status = "done"
    st_map["creative_direction"].output = {"creative_direction": {"resolved_target_duration": 30}}
    st_map["script"].status = "done"
    st_map["script"].output = {"script": {"narration": narration}}
    st_map["video_bible"].status = "done"
    st_map["video_bible"].output = {"video_bible": vb_dict}

    import app.steps.storyboard as sb_mod
    monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": _TwoStageLLM(visual_out, audio_llm_output))

    sb_out = generate_storyboard_step(
        video=video,
        prev={
            "creative_direction": st_map["creative_direction"].output,
            "script": st_map["script"].output,
            "video_bible": st_map["video_bible"].output,
        },
        step=st_map["storyboard"],
        audio_catalog=cat,
    )
    st_map["storyboard"].status = "done"
    st_map["storyboard"].output = sb_out

    # Seed images, voiceover, and optional eligible render/subtitles visual_provenance
    vid_dir = storage_dir / str(video.id)
    (vid_dir / "images").mkdir(parents=True, exist_ok=True)
    (vid_dir / "audio").mkdir(parents=True, exist_ok=True)

    img_items = []
    vo_items = []
    scene_intervals = []
    beat_intervals = []
    beat_descs = []
    t_cur = 0.0
    frame_cur = 0
    for idx, sc in enumerate(sb_out["storyboard"]["scenes"], start=1):
        b = sc["visual_beats"][0]
        img_rel = f"{video.id}/images/{b['id']}.png"
        img_abs = storage_dir / img_rel
        Image.new("RGB", (360, 640), (20 + idx * 10, 40, 70)).save(img_abs)
        img_items.append({"index": idx, "beat_id": b["id"], "order": 1, "status": "ok", "file": img_rel})
        dur = 0.5
        frames = 8 if idx < 6 else 5  # total 45 frames = 3.0s at 15fps
        vo_items.append({
            "index": idx,
            "status": "ok",
            "narration": sc["narration"],
            "start_time": t_cur,
            "end_time": t_cur + dur,
            "duration_seconds": dur,
            "timing_type": "aligned",
            "visual_beats": [{"id": b["id"], "order": 1, "start_time": t_cur, "end_time": t_cur + dur, "duration_seconds": dur, "timing_type": "aligned"}],
        })
        scene_intervals.append(SceneTimingInterval(scene_index=idx, start_time=t_cur, end_time=t_cur + dur))
        beat_intervals.append(BeatTimingInterval(beat_id=b["id"], scene_index=idx, order=1, start_time=t_cur, end_time=t_cur + dur))
        beat_descs.append({
            "scene_index": idx,
            "beat_id": b["id"],
            "order": 1,
            "image_file": img_rel,
            "image_sha256": compute_file_checksum(img_abs),
            "shot_type": b["shot_type"],
            "focal_point": b["focal_point"],
            "motion": b["motion"],
            "start_frame": frame_cur,
            "frames": frames,
        })
        t_cur += dur
        frame_cur += frames

    narr_rel = f"{video.id}/audio/narration.wav"
    narr_abs = _write_tone_wav(storage_dir / narr_rel, duration=3.0, freq=200.0, amp=0.20, sr=24000, channels=1)
    narr_hash = compute_file_checksum(narr_abs)

    st_map["images"].status = "done"
    st_map["images"].output = {"images": {"items": img_items, "complete": True}}
    st_map["voiceover"].status = "done"
    st_map["voiceover"].output = {
        "voiceover": {
            "continuous": True,
            "audio_file": narr_rel,
            "audio_hash": narr_hash,
            "narration_script": narration,
            "total_duration_seconds": 3.0,
            "timing_type": "aligned",
            "items": vo_items,
        }
    }

    if with_eligible_render:
        import app.steps.render as render_mod
        mock_aligner = MagicMock()
        mock_aligner.generate.return_value = SubtitleResult(
            segments=[SubtitleSegment(index=1, start=0.1, end=2.9, text=narration, words=[WordTimestamp(text="Ice", start=0.1, end=0.5)])],
            total_words=1,
            total_duration_seconds=3.0,
            timing_source="forced_alignment",
            provider="mock",
            model="mock",
        )
        monkeypatch.setattr(render_mod, "get_subtitle_provider", lambda: mock_aligner)
        detached_vid = SimpleNamespace(
            id=video.id,
            topic=video.topic,
            channel=SimpleNamespace(name="History", niche="history", settings={"voice": "am_adam"}),
            visual_style_id=video.visual_style_id,
            visual_style_version=video.visual_style_version,
            visual_style_snapshot=video.visual_style_snapshot,
            output_path=None,
            steps=[],
        )
        real_render_out = generate_render_step(
            video=detached_vid,
            prev={
                "storyboard": st_map["storyboard"].output,
                "images": st_map["images"].output,
                "voiceover": st_map["voiceover"].output,
            },
            step=SimpleNamespace(name="render", user_prompt=None, output=None, status="running"),
            audio_catalog=cat,
        )
        st_map["render"].status = "done"
        st_map["render"].output = real_render_out
        st_map["subtitles"].status = "done"
        st_map["subtitles"].output = {"subtitles": {"visual_provenance": {"placeholder": True}}}
    else:
        st_map["render"].status = "done"
        st_map["render"].output = {"render": {"ok": True}}
        st_map["subtitles"].status = "done"
        st_map["subtitles"].output = {"subtitles": {"visual_provenance": {"placeholder": True}}}

    db.commit()
    return db, video, cat, storage_dir


# ---------------------------------------------------------------------------
# 1. Intentional Silence Preservation Across Motion-Only, Re-Resolve, Force Refresh & Rollback
# ---------------------------------------------------------------------------


def test_intentional_silence_survives_motion_only_patch_and_stays_motion_only(tmp_path: Path, monkeypatch):
    silent_ai = AudioPlanningLLMOutput(
        music_decision="omit_music",
        sound_design_decision="intentional_silence",
        audio_intentions=[],
    )
    db, video, cat, _ = _seed_video_with_ai_storyboard(tmp_path, monkeypatch, audio_llm_output=silent_ai)
    try:
        sb_step = next(s for s in video.steps if s.name == "storyboard")
        orig_out = copy.deepcopy(sb_step.output)
        assert orig_out["storyboard"]["audio_intentions"] == []
        assert orig_out["storyboard"]["resolved_audio_plan"]["intentional_silence"] is True
        assert orig_out["meta"]["audio_plan_outcome"] == "intentional_silence"
        assert orig_out["meta"]["audio_plan_source"] == "ai_planner"
        orig_audio_hash = orig_out["meta"]["audio_plan_identity_hash"]

        # Spy on AudioResolver.resolve_plan to prove motion-only PATCH avoids unnecessary audio resolution
        resolve_calls = 0
        orig_resolve_plan = AudioResolver.resolve_plan

        def _spy_resolve(self, *args, **kwargs):
            nonlocal resolve_calls
            resolve_calls += 1
            return orig_resolve_plan(self, *args, **kwargs)

        monkeypatch.setattr(AudioResolver, "resolve_plan", _spy_resolve)

        # Pure motion-only PATCH (sending full storyboard as frontend does!)
        motion_patch = copy.deepcopy(orig_out)
        motion_patch["storyboard"]["scenes"][0]["visual_beats"][0]["motion"] = {
            "movement": "drift",
            "intensity": "moderate",
            "focal_x": 0.5,
            "focal_y": 0.42,
        }
        updated = update_step_content(db, video, "storyboard", motion_patch, change_summary="Motion tweak")

        assert resolve_calls == 0
        assert classify_storyboard_changes(orig_out, updated.output) == "motion_only"
        assert updated.output["storyboard"]["audio_intentions"] == []
        assert updated.output["storyboard"]["resolved_audio_plan"]["intentional_silence"] is True
        assert updated.output["meta"]["audio_plan_outcome"] == "intentional_silence"
        assert updated.output["meta"]["audio_plan_music_decision"] == "omit_music"
        assert updated.output["meta"]["audio_plan_sound_design_decision"] == "intentional_silence"
        assert updated.output["meta"]["audio_plan_source"] == "ai_planner"
        assert updated.output["meta"]["audio_plan_identity_hash"] == orig_audio_hash
        # Visual context hash updated because beat motion changed
        assert updated.output["meta"]["storyboard_visual_context_hash"] != orig_out["meta"]["storyboard_visual_context_hash"]
        # Images & voiceover preserved; render & subtitles stale; subtitles visual_provenance cleared (motion_only)
        st_map = {s.name: s for s in video.steps}
        assert st_map["images"].status == "done"
        assert st_map["voiceover"].status == "done"
        assert st_map["render"].status == "stale"
        assert st_map["subtitles"].status == "stale"
        assert st_map["subtitles"].output["subtitles"]["visual_provenance"] is None

        # Downstream render MUST classify this as intentionally_silent / intentional_narration_only!
        import app.steps.render as render_mod
        mock_aligner = MagicMock()
        mock_aligner.generate.return_value = SubtitleResult(
            segments=[SubtitleSegment(index=1, start=0.1, end=2.9, text="Ice gripped.", words=[WordTimestamp(text="Ice", start=0.1, end=0.5)])],
            total_words=1,
            total_duration_seconds=3.0,
            timing_source="forced_alignment",
            provider="mock",
            model="mock",
        )
        monkeypatch.setattr(render_mod, "get_subtitle_provider", lambda: mock_aligner)
        detached_vid = SimpleNamespace(
            id=video.id,
            topic=video.topic,
            channel=SimpleNamespace(name="History", niche="history", settings={"voice": "am_adam"}),
            visual_style_id=video.visual_style_id,
            visual_style_version=video.visual_style_version,
            visual_style_snapshot=video.visual_style_snapshot,
            output_path=None,
            steps=[],
        )
        render_out = generate_render_step(
            video=detached_vid,
            prev={
                "storyboard": updated.output,
                "images": st_map["images"].output,
                "voiceover": st_map["voiceover"].output,
            },
            step=SimpleNamespace(name="render", user_prompt=None, output=None, status="running"),
            audio_catalog=cat,
        )
        assert render_out["render"]["audio_mix"]["status"] == "intentionally_silent"
        assert render_out["render"]["audio_mix"]["outcome_code"] == "intentional_narration_only"
    finally:
        db.close()


def test_intentional_silence_survives_re_resolve_force_refresh_and_remix(tmp_path: Path, monkeypatch):
    silent_ai = AudioPlanningLLMOutput(
        music_decision="omit_music",
        sound_design_decision="intentional_silence",
        audio_intentions=[],
    )
    db, video, cat, _ = _seed_video_with_ai_storyboard(
        tmp_path, monkeypatch, audio_llm_output=silent_ai, with_eligible_render=True
    )
    try:
        sb_step = next(s for s in video.steps if s.name == "storyboard")
        orig_hash = sb_step.output["meta"]["audio_plan_identity_hash"]

        # 1. PATCH with audio_force_refresh=True
        fr_patch = copy.deepcopy(sb_step.output)
        fr_patch["audio_force_refresh"] = True
        sb_step = update_step_content(db, video, "storyboard", fr_patch, change_summary="Force refresh silent")
        assert sb_step.output["storyboard"]["audio_intentions"] == []
        assert sb_step.output["storyboard"]["resolved_audio_plan"]["intentional_silence"] is True
        assert sb_step.output["meta"]["audio_plan_outcome"] == "intentional_silence"
        assert sb_step.output["meta"]["audio_plan_identity_hash"] == orig_hash

        # 2. request_audio_regeneration(mode="re_resolve")
        job_re = request_audio_regeneration(db, video, mode="re_resolve")
        assert job_re is not None
        db.refresh(sb_step)
        assert sb_step.output["storyboard"]["audio_intentions"] == []
        assert sb_step.output["storyboard"]["resolved_audio_plan"]["intentional_silence"] is True
        assert sb_step.output["meta"]["audio_plan_outcome"] == "intentional_silence"
        assert sb_step.output["meta"]["audio_plan_source"] == "ai_planner"
        assert sb_step.output["meta"]["audio_plan_identity_hash"] == orig_hash

        # Cancel queued job and reset render step status to test mode="remix" with force_refresh=True
        job_re.status = "cancelled"
        next(s for s in video.steps if s.name == "render").status = "done"
        db.commit()
        job_mix = request_audio_regeneration(db, video, mode="remix", force_refresh=True)
        assert job_mix is not None
        db.refresh(sb_step)
        assert sb_step.output["storyboard"]["resolved_audio_plan"]["intentional_silence"] is True
        assert sb_step.output["meta"]["audio_plan_identity_hash"] == orig_hash

        # Verify downstream AudioRemuxService classifies this preserved plan as intentional_narration_only
        st_map = {s.name: s for s in video.steps}
        elig = evaluate_audio_remux_eligibility(
            previous_render_output=st_map["render"].output,
            previous_subtitles_output=None,
            current_identities=st_map["render"].output["render"]["visual_provenance"],
            current_alignment_hash=None,
            storage_root=Path(app_settings.storage_dir),
        )
        assert elig.eligible is True
        remux_out = Path(app_settings.storage_dir) / str(video.id) / "remux_silent.mp4"
        remux_res = AudioRemuxService(catalog=cat).remux_audio_only(
            eligibility=elig,
            resolved_audio_plan=ResolvedAudioPlan.model_validate(sb_step.output["storyboard"]["resolved_audio_plan"]),
            audio_plan_identity_hash=orig_hash,
            narration_wav_path=Path(app_settings.storage_dir) / st_map["voiceover"].output["voiceover"]["audio_file"],
            narration_duration_seconds=3.0,
            alignment=None,
            output_uncaptioned_path=remux_out,
            output_captioned_path=None,
            strict_optional_audio=True,
        )
        assert remux_res.audio_mix_telemetry["status"] == "intentionally_silent"
        assert remux_res.audio_mix_telemetry["outcome_code"] == "intentional_narration_only"
    finally:
        db.close()


def test_adding_active_intentions_clears_silence_and_rollback_restores_intentional_silence(tmp_path: Path, monkeypatch):
    silent_ai = AudioPlanningLLMOutput(
        music_decision="omit_music",
        sound_design_decision="intentional_silence",
        audio_intentions=[],
    )
    db, video, _, _ = _seed_video_with_ai_storyboard(tmp_path, monkeypatch, audio_llm_output=silent_ai)
    try:
        sb_step = next(s for s in video.steps if s.name == "storyboard")
        orig_audio_hash = sb_step.output["meta"]["audio_plan_identity_hash"]
        orig_vis_hash = sb_step.output["meta"]["storyboard_visual_context_hash"]

        # Manually add active ambience -> MUST clear intentional_silence & update metadata
        edited = copy.deepcopy(sb_step.output)
        edited["storyboard"]["audio_intentions"] = [_amb_intention().model_dump(mode="json")]
        sb_step = update_step_content(db, video, "storyboard", edited, change_summary="Add polar wind")

        assert sb_step.output["storyboard"]["resolved_audio_plan"]["intentional_silence"] is False
        assert sb_step.output["storyboard"]["resolved_audio_plan"]["items"][0]["selected_asset_id"] == "amb_polar_wind"
        meta = sb_step.output["meta"]
        assert meta["audio_plan_source"] == "manual_edit"
        assert meta["audio_plan_outcome"] == "planned"
        assert meta["audio_plan_music_decision"] == "omit_music"
        assert meta["audio_plan_sound_design_decision"] == "planned_cues"
        assert meta["audio_plan_identity_hash"] != orig_audio_hash
        assert meta["storyboard_visual_context_hash"] == orig_vis_hash
        # Historical AI telemetry preserved!
        assert meta["audio_plan_provider"] == "test_ai"
        assert meta["audio_plan_model"] == "test-model-v1"
        assert meta["audio_plan_input_tokens"] == 420

        # Rollback to Revision 1 (the snapshot before inline edit) -> MUST restore intentional_silence & AI metadata!
        sb_step = rollback_step(db, video, "storyboard", target_version=1)
        assert sb_step.output["storyboard"]["audio_intentions"] == []
        assert sb_step.output["storyboard"]["resolved_audio_plan"]["intentional_silence"] is True
        rest_meta = sb_step.output["meta"]
        assert rest_meta["audio_plan_source"] == "ai_planner"
        assert rest_meta["audio_plan_outcome"] == "intentional_silence"
        assert rest_meta["audio_plan_music_decision"] == "omit_music"
        assert rest_meta["audio_plan_sound_design_decision"] == "intentional_silence"
        assert rest_meta["audio_plan_identity_hash"] == orig_audio_hash
        assert rest_meta["storyboard_visual_context_hash"] == orig_vis_hash
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2. Manual Edits on music_only, omit_music, and Removing All Intentions
# ---------------------------------------------------------------------------


def test_manual_ambience_addition_to_music_only_and_music_addition_to_omit_music(tmp_path: Path, monkeypatch):
    # Part A: AI music_only plan (delegated to Video Bible music) -> user adds ambience + SFX
    music_only_ai = AudioPlanningLLMOutput(
        music_decision="use_video_bible_music",
        sound_design_decision="music_only",
        audio_intentions=[],
    )
    db, video, _, _ = _seed_video_with_ai_storyboard(tmp_path / "a", monkeypatch, audio_llm_output=music_only_ai)
    try:
        sb_step = next(s for s in video.steps if s.name == "storyboard")
        assert sb_step.output["meta"]["audio_plan_outcome"] == "music_only"
        assert sb_step.output["meta"]["audio_plan_music_decision"] == "use_video_bible_music"
        assert sb_step.output["meta"]["audio_plan_sound_design_decision"] == "music_only"
        orig_vis_hash = sb_step.output["meta"]["storyboard_visual_context_hash"]
        orig_audio_hash = sb_step.output["meta"]["audio_plan_identity_hash"]

        # Add ambience & SFX while keeping the Video Bible music cue untouched
        edited = copy.deepcopy(sb_step.output)
        edited["storyboard"]["audio_intentions"].extend([
            _amb_intention().model_dump(mode="json"),
            _sfx_intention().model_dump(mode="json"),
        ])
        sb_step = update_step_content(db, video, "storyboard", edited, change_summary="Add polar wind and creak")
        meta = sb_step.output["meta"]
        assert meta["audio_plan_source"] == "manual_edit"
        assert meta["audio_plan_outcome"] == "planned"
        # Music cue itself was untouched -> still truthfully use_video_bible_music!
        assert meta["audio_plan_music_decision"] == "use_video_bible_music"
        assert meta["audio_plan_sound_design_decision"] == "planned_cues"
        assert meta["audio_plan_identity_hash"] != orig_audio_hash
        assert meta["storyboard_visual_context_hash"] == orig_vis_hash
        assert meta["audio_plan_input_tokens"] == 420
    finally:
        db.close()

    # Part B: AI omit_music plan -> unchanged motion PATCH never promotes Video Bible music;
    # manual music addition via POST /audio/regenerate (mode="update_intentions") updates to custom_music!
    omit_music_ai = AudioPlanningLLMOutput(
        music_decision="omit_music",
        sound_design_decision="planned_cues",
        audio_intentions=[_amb_intention()],
    )
    db2, video2, _, _ = _seed_video_with_ai_storyboard(
        tmp_path / "b", monkeypatch, audio_llm_output=omit_music_ai, use_bg_music=True, with_eligible_render=True
    )
    try:
        sb2 = next(s for s in video2.steps if s.name == "storyboard")
        assert sb2.output["meta"]["audio_plan_music_decision"] == "omit_music"
        assert [it["asset_type"] for it in sb2.output["storyboard"]["audio_intentions"]] == ["ambience"]

        # re_resolve with unchanged intentions MUST NOT reintroduce Video Bible music!
        job_rr = request_audio_regeneration(db2, video2, mode="re_resolve")
        db2.refresh(sb2)
        assert [it["asset_type"] for it in sb2.output["storyboard"]["audio_intentions"]] == ["ambience"]
        assert sb2.output["meta"]["audio_plan_music_decision"] == "omit_music"
        assert sb2.output["meta"]["audio_plan_source"] == "ai_planner"

        job_rr.status = "cancelled"
        next(s for s in video2.steps if s.name == "render").status = "done"
        db2.commit()

        # Now add manual custom music via mode="update_intentions"
        new_intentions = sb2.output["storyboard"]["audio_intentions"] + [_piano_music_intention().model_dump(mode="json")]
        orig_hash_2 = sb2.output["meta"]["audio_plan_identity_hash"]
        job_upd = request_audio_regeneration(
            db2,
            video2,
            mode="update_intentions",
            audio_intentions=new_intentions,
            change_summary="Add quiet solo piano",
        )
        assert job_upd is not None
        db2.refresh(sb2)
        m2 = sb2.output["meta"]
        assert m2["audio_plan_source"] == "manual_edit"
        assert m2["audio_plan_outcome"] == "planned"
        assert m2["audio_plan_music_decision"] == "custom_music"
        assert m2["audio_plan_sound_design_decision"] == "planned_cues"
        assert m2["audio_plan_identity_hash"] != orig_hash_2
        assert m2["audio_plan_identity_hash"] == compute_audio_plan_identity_hash(sb2.output)
        # Render step pending request carries the exact same updated audio_plan_identity_hash
        r2 = next(s for s in video2.steps if s.name == "render")
        assert r2.output["_pending_audio_regeneration"]["audio_plan_identity_hash"] == m2["audio_plan_identity_hash"]
    finally:
        db2.close()


def test_removing_all_intentions_does_not_infer_intentional_silence_and_renders_no_audio_plan(tmp_path: Path, monkeypatch):
    planned_ai = AudioPlanningLLMOutput(
        music_decision="use_video_bible_music",
        sound_design_decision="planned_cues",
        audio_intentions=[_amb_intention()],
    )
    db, video, cat, _ = _seed_video_with_ai_storyboard(tmp_path, monkeypatch, audio_llm_output=planned_ai)
    try:
        sb_step = next(s for s in video.steps if s.name == "storyboard")
        assert len(sb_step.output["storyboard"]["audio_intentions"]) == 2

        # User removes ALL intentions -> bare []
        cleared = copy.deepcopy(sb_step.output)
        cleared["storyboard"]["audio_intentions"] = []
        sb_step = update_step_content(db, video, "storyboard", cleared, change_summary="Remove all audio cues")

        plan_dict = sb_step.output["storyboard"]["resolved_audio_plan"]
        assert plan_dict["items"] == []
        assert plan_dict["intentional_silence"] is False

        meta = sb_step.output["meta"]
        assert meta["audio_plan_source"] == "manual_edit"
        assert meta["audio_plan_outcome"] is None
        assert meta["audio_plan_music_decision"] is None
        assert meta["audio_plan_sound_design_decision"] is None
        assert meta["audio_plan_fallback_reason"] is None

        # Identity hash for empty non-silent [] MUST differ from an empty intentional_silence=True [] plan!
        silent_copy = copy.deepcopy(sb_step.output)
        silent_copy["storyboard"]["resolved_audio_plan"]["intentional_silence"] = True
        assert meta["audio_plan_identity_hash"] != compute_audio_plan_identity_hash(silent_copy)

        # Downstream render MUST report narration_only / no_audio_plan (NOT intentional_narration_only!)
        import app.steps.render as render_mod
        mock_aligner = MagicMock()
        mock_aligner.generate.return_value = SubtitleResult(
            segments=[SubtitleSegment(index=1, start=0.1, end=2.9, text="Ice gripped.", words=[WordTimestamp(text="Ice", start=0.1, end=0.5)])],
            total_words=1,
            total_duration_seconds=3.0,
            timing_source="forced_alignment",
            provider="mock",
            model="mock",
        )
        monkeypatch.setattr(render_mod, "get_subtitle_provider", lambda: mock_aligner)
        st_map = {s.name: s for s in video.steps}
        detached_vid = SimpleNamespace(
            id=video.id,
            topic=video.topic,
            channel=SimpleNamespace(name="History", niche="history", settings={"voice": "am_adam"}),
            visual_style_id=video.visual_style_id,
            visual_style_version=video.visual_style_version,
            visual_style_snapshot=video.visual_style_snapshot,
            output_path=None,
            steps=[],
        )
        render_out = generate_render_step(
            video=detached_vid,
            prev={
                "storyboard": sb_step.output,
                "images": st_map["images"].output,
                "voiceover": st_map["voiceover"].output,
            },
            step=SimpleNamespace(name="render", user_prompt=None, output=None, status="running"),
            audio_catalog=cat,
        )
        assert render_out["render"]["audio_mix"]["status"] == "narration_only"
        assert render_out["render"]["audio_mix"]["outcome_code"] == "no_audio_plan"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Degraded Fallback Metadata After Manual Edits, No-Op, Spoofing & Combined Edits
# ---------------------------------------------------------------------------


def test_degraded_planning_metadata_preserved_until_manual_edit_genuinely_resolves(tmp_path: Path, monkeypatch):
    db, video, _, _ = _seed_video_with_ai_storyboard(
        tmp_path,
        monkeypatch,
        audio_llm_output=LLMError("Simulated transient planner outage"),
    )
    try:
        sb_step = next(s for s in video.steps if s.name == "storyboard")
        assert sb_step.output["meta"]["audio_plan_outcome"] == "degraded_fallback"
        assert sb_step.output["meta"]["audio_plan_fallback_reason"]
        assert any("[AudioPlan][Degraded]" in w for w in sb_step.output["warnings"])

        # 1. No-op PATCH with client spoofing server-owned meta & warnings MUST be completely ignored!
        spoof_noop = copy.deepcopy(sb_step.output)
        spoof_noop["meta"]["audio_plan_outcome"] = "planned"
        spoof_noop["meta"]["audio_plan_fallback_reason"] = None
        spoof_noop["meta"]["audio_plan_identity_hash"] = "0000deadbeef"
        spoof_noop["warnings"] = []
        sb_step = update_step_content(db, video, "storyboard", spoof_noop, change_summary="Spoof noop")
        assert sb_step.output["meta"]["audio_plan_outcome"] == "degraded_fallback"
        assert sb_step.output["meta"]["audio_plan_fallback_reason"] is not None
        assert sb_step.output["meta"]["audio_plan_identity_hash"] != "0000deadbeef"
        assert any("[AudioPlan][Degraded]" in w for w in sb_step.output["warnings"])
        # No-op kept render & subtitles done!
        assert {s.name: s.status for s in video.steps}["render"] == "done"

        # 2. Manual edit that STILL leaves an unresolved cue MUST NOT clear degraded condition!
        unres_edit = copy.deepcopy(sb_step.output)
        unres_edit["storyboard"]["audio_intentions"].append(_unresolvable_intention().model_dump(mode="json"))
        sb_step = update_step_content(db, video, "storyboard", unres_edit, change_summary="Add unresolvable sfx")
        assert sb_step.output["meta"]["audio_plan_source"] == "manual_edit"
        assert sb_step.output["meta"]["audio_plan_outcome"] == "degraded_fallback"
        assert sb_step.output["meta"]["audio_plan_fallback_reason"] is not None
        assert any("[AudioPlan][Degraded]" in w for w in sb_step.output["warnings"])

        # 3. Manual edit emptying all cues to [] MUST NOT clear degraded condition!
        empty_edit = copy.deepcopy(sb_step.output)
        empty_edit["storyboard"]["audio_intentions"] = []
        sb_step = update_step_content(db, video, "storyboard", empty_edit, change_summary="Clear degraded plan")
        assert sb_step.output["meta"]["audio_plan_outcome"] == "degraded_fallback"
        assert sb_step.output["meta"]["audio_plan_fallback_reason"] is not None
        assert any("[AudioPlan][Degraded]" in w for w in sb_step.output["warnings"])

        # 4. Manual edit supplying valid, fully resolved cues + motion edit (combined motion_and_audio_only):
        # genuinely resolves soundtrack -> clears obsolete degraded fallback & warnings!
        prev_vis_hash = sb_step.output["meta"]["storyboard_visual_context_hash"]
        prev_aud_hash = sb_step.output["meta"]["audio_plan_identity_hash"]
        resolved_combo = copy.deepcopy(sb_step.output)
        resolved_combo["storyboard"]["scenes"][0]["visual_beats"][0]["motion"] = {
            "movement": "pull_out",
            "intensity": "moderate",
            "focal_x": 0.5,
            "focal_y": 0.42,
        }
        resolved_combo["storyboard"]["audio_intentions"] = [
            _piano_music_intention().model_dump(mode="json"),
            _amb_intention().model_dump(mode="json"),
        ]
        prev_before_combo = copy.deepcopy(sb_step.output)
        sb_step = update_step_content(db, video, "storyboard", resolved_combo, change_summary="Resolve soundtrack + motion")

        assert classify_storyboard_changes(prev_before_combo, sb_step.output) == "motion_and_audio_only"
        meta = sb_step.output["meta"]
        assert meta["audio_plan_source"] == "manual_edit"
        assert meta["audio_plan_outcome"] == "planned"
        assert meta["audio_plan_music_decision"] == "custom_music"
        assert meta["audio_plan_sound_design_decision"] == "planned_cues"
        assert meta["audio_plan_fallback_reason"] is None
        assert not any("[AudioPlan][Degraded]" in w for w in sb_step.output["warnings"])
        assert meta["audio_plan_identity_hash"] != prev_aud_hash
        assert meta["audio_plan_identity_hash"] == compute_audio_plan_identity_hash(sb_step.output)
        assert meta["storyboard_visual_context_hash"] != prev_vis_hash
        # Historical AI telemetry still preserved!
        assert meta["audio_plan_provider"] == "test_ai"
        assert meta["audio_plan_model"] == "test-model-v1"
        assert {s.name: s.status for s in video.steps}["images"] == "done"
        assert {s.name: s.status for s in video.steps}["voiceover"] == "done"
    finally:
        db.close()
