"""Comprehensive regression suite for Phase 3G.1C:
Canonical Automatic Audio Planning (Option B) and Visual Contradiction Validator Correction.

Covers:
1. Initial automatic storyboard generation: visual LLM -> dedicated AI audio planner -> AudioResolver
   (without requiring voiceover), with zero audio instructions in visual prompt/schema and zero catalog exposure.
2. Shared canonical planner (`plan_and_resolve_audio_for_storyboard`) on both initial generation and
   explicit `POST /videos/{id}/audio/plan/regenerate`.
3. Stage 2 receives finalized scene IDs, beat IDs, and narration slices after visual normalization.
4. Visual validation retries complete BEFORE Stage 2 audio planning runs (audio runs once).
5. Audio validation retries occur WITHOUT re-running the visual storyboard LLM.
6. Explicit intentional silence vs bare empty `audio_intentions: []` rejection.
7. Explicit `music_decision="omit_music"` suppresses Video Bible music promotion.
8. Video Bible music promotion without duplication for `use_video_bible_music` vs `custom_music`.
9. Degraded initial audio planning fallback preserves visual storyboard + promotes valid Video Bible music + clear warning.
10. Failed explicit audio plan regeneration (`strict_mode=True`) raises loudly and preserves previous plan.
11. Queue fencing: cancellation, staleness, lease loss, expired lease, and mid-flight visual style change
    abort before Stage 2 audio LLM (`StepExecutionSupersededError`) without degrading to fallback.
12. Approval-required AND approval-disabled (`require_step_approval=False`) queue workflows keep the 8-step pipeline.
13. Visual landmark contradiction validator fix: eliminates Endurance false positives (`Endurance`, `Small`,
    `Wooden`, `Rough`, `Crossing`, `Pack`) while preserving genuine geographic contradictions (`Elephant`,
    `Georgia`, `Tambora`, `Caldera`).
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
from types import SimpleNamespace
import uuid
import wave

import numpy as np
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.audio.ai_planner import (
    AudioPlanningLLMOutput,
    StepExecutionSupersededError,
    build_audio_plan_prompt,
    plan_and_resolve_audio_for_storyboard,
)
from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum
from app.audio.planning import (
    AudioDirection,
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    MusicCueDirection,
    ResolvedAudioPlan,
)
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
)
from app.db import Base
from app.exceptions import PipelineError
from app.llm.base import LLMError, LLMResult
from app.models import Channel, PipelineJob, User, Video, VideoStep
from app.pipeline import LEGACY_EIGHT_STEPS, init_steps, request_audio_plan_regeneration
from app.queue.engine import claim_next_job, complete_job, enqueue_step_job
from app.steps.storyboard import (
    BeatMotionPlan,
    SceneInput,
    StoryboardLLMOutput,
    VisualBeat,
    build_storyboard_prompt,
    generate_storyboard_step,
)
from app.steps.storyboard_validation import validate_connected_storyboard
from app.styles.registry import get_style_by_id


# ---------------------------------------------------------------------------
# Helpers: Isolated Synthetic Audio Catalog & Storyboard Fixtures
# ---------------------------------------------------------------------------


def _write_tone_wav(path: Path, *, duration: float = 4.0, freq: float = 220.0, amp: float = 0.18) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sr = 44100
    n = int(round(duration * sr))
    t = np.arange(n, dtype=np.float64) / sr
    pcm = np.clip((amp * np.sin(2.0 * math.pi * freq * t)) * 32767.0, -32767, 32767).astype(np.int16)
    stereo = np.column_stack([pcm, pcm]).ravel()
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())
    return path


def _build_isolated_catalog(tmp_path: Path) -> AudioLibraryCatalog:
    lib_dir = tmp_path / "audio_lib_3g1c"
    cat = AudioLibraryCatalog(lib_dir)

    def _add(
        asset_id: str,
        name: str,
        asset_type: str,
        description: str,
        tags: list[str],
        moods: list[str],
        freq: float = 220.0,
        energy: str = "low",
        environments: list[str] | None = None,
        events: list[str] | None = None,
        quality_notes: list[str] | None = None,
        commercial_allowed: bool = True,
        verification_status: str = "verified",
    ) -> None:
        rel = f"{asset_type}/{asset_id}.wav"
        wav_path = _write_tone_wav(lib_dir / rel, duration=8.0, freq=freq)
        cat.register_asset(
            AudioAsset(
                id=asset_id,
                name=name,
                asset_type=asset_type,
                description=description,
                tags=tags,
                moods=moods,
                energy=energy,
                environments=environments or [],
                events=events or [],
                technical=AudioTechnicalMetadata(
                    path=rel,
                    format="wav",
                    duration_seconds=8.0,
                    sample_rate=44100,
                    channels=2,
                    file_size_bytes=wav_path.stat().st_size,
                    checksum=compute_file_checksum(wav_path),
                    loudness=AudioLoudness(
                        integrated_lufs=-18.0,
                        true_peak_dbtp=-6.0,
                        sample_peak_dbfs=-6.0,
                        rms_dbfs=-21.0,
                    ),
                    loop_suitable=(asset_type in ("music", "ambience")),
                    loop_verified=False,
                    quality_notes=quality_notes or [],
                ),
                license=AudioLicense(
                    license_id="CC0-1.0" if commercial_allowed else "CC-BY-NC-4.0",
                    source_provider="synthetic_test",
                    source_url="https://example.test/3g1c",
                    provider_asset_id=asset_id,
                    creator="Test Suite",
                    commercial_use_allowed=commercial_allowed,
                    attribution_required=False,
                    verification_status=verification_status,
                ),
            )
        )

    _add(
        "mus_dark_drone",
        "Dark Ambient Drone",
        "music",
        "Minimal evolving dark ambient synthesizer drone with low-density atmospheric textures.",
        tags=["dark", "ambient", "drone", "atmospheric", "minimal", "instrumental"],
        moods=["dark", "tense", "somber", "ominous", "resolute"],
        freq=110.0,
        energy="low",
    )
    _add(
        "mus_custom_piano",
        "Quiet Reflective Piano",
        "music",
        "Sparse reflective solo piano underscore for historical epilogue.",
        tags=["piano", "reflective", "sparse", "minimal", "instrumental", "calm"],
        moods=["reflective", "somber", "calm", "emotional"],
        freq=145.0,
        energy="low",
    )
    _add(
        "mus_ineligible_nc",
        "Non-Commercial Strings",
        "music",
        "Minimal sustained strings and low tones.",
        tags=["minimal", "strings", "sustained", "dark", "tense"],
        moods=["tense", "somber"],
        freq=180.0,
        energy="low",
        commercial_allowed=False,
        verification_status="ineligible",
    )
    _add(
        "amb_polar_wind",
        "Continuous Polar Wind",
        "ambience",
        "Steady cold polar wind blowing across Antarctic sea ice.",
        tags=["wind", "cold", "polar", "ice", "outdoor"],
        moods=["bleak", "cold", "atmospheric"],
        freq=230.0,
        environments=["polar", "antarctic", "ice", "outdoor"],
        events=["wind"],
    )
    _add(
        "amb_modern_traffic_coast",
        "Coastal Road Traffic",
        "ambience",
        "Ocean waves with modern highway traffic and motorboat engine noise.",
        tags=["ocean", "waves", "coast", "wind"],
        moods=["atmospheric"],
        freq=275.0,
        environments=["ocean", "coast"],
        quality_notes=["Contains distant motorboat engine and modern traffic"],
    )
    _add(
        "sfx_wood_creak",
        "Heavy Wooden Hull Creak",
        "sfx",
        "Deep strained wooden ship hull timbers creaking under pressure.",
        tags=["wood", "creak", "timber", "hull", "ship"],
        moods=["tense"],
        freq=320.0,
        events=["wood_creak", "hull_strain"],
    )
    return cat


def _endurance_video_bible_dict() -> dict:
    return {
        "bible_id": "vb_endurance_3g1c",
        "topic_summary": "Ernest Shackleton's ship Endurance trapped and crushed by Antarctic sea ice.",
        "audio_direction": {
            "use_background_music": True,
            "music_cues": [
                {
                    "section": "entire_video",
                    "description": "Restrained, tense, somber documentary underscore supporting endurance and survival.",
                    "moods": ["tense", "somber", "resolute"],
                    "energy": "low",
                    "musical_characteristics": [
                        "Minimal sustained strings and low ambient tones",
                        "No vocals, no flashy cinematic trailer percussion",
                        "Gradual emotional lift toward resolution without triumphalism",
                        "Sparse textures that stay well below voiceover",
                    ],
                }
            ],
            "ambience_approach": "Sparse cold polar wind across open pack ice.",
            "sound_design_preferences": "Subtle wooden hull timber creaks under ice pressure.",
            "context_constraints": [
                "No modern traffic, machinery, or electronic sound design",
                "Keep music and effects subordinate to clear narration",
                "Historical 1915 to 1916 maritime setting",
            ],
        },
        "entities": {
            "environments": [
                {
                    "id": "env_antarctic_pack_ice",
                    "name": "Antarctic Pack Ice Around Endurance",
                    "spatial_layout": (
                        "Vast, level-to-ridged Antarctic sea ice surrounding a trapped wooden ship, "
                        "with pressure ridges and fractures closing around the hull."
                    ),
                    "persistent_props": [
                        "Pressure ridges and fractured sea ice",
                        "Snow-covered ice field",
                        "Open, landless polar horizon",
                    ],
                },
                {
                    "id": "env_endurance_in_ice",
                    "name": "Endurance Trapped in the Ice",
                    "spatial_layout": (
                        "A wooden polar expedition ship held fast within pack ice. Deck, hull, and rigging "
                        "sit within an enclosed field of rising ice pressure."
                    ),
                    "persistent_props": [
                        "Wooden Endurance hull and deck",
                        "Masts, rigging, and period ship fittings",
                        "Ice pressed tightly against the hull",
                    ],
                },
                {
                    "id": "env_drifting_ice_camp",
                    "name": "Camp on the Drifting Ice",
                    "spatial_layout": "A temporary camp on a floating, shifting ice floe with open water beyond its edges.",
                    "persistent_props": [
                        "Drifting floe with visible cracks",
                        "Open water around the ice",
                        "Temporary expedition camp",
                    ],
                },
                {
                    "id": "env_elephant_island",
                    "name": "Elephant Island Refuge",
                    "spatial_layout": "Remote, rugged Antarctic island with a narrow rocky shore and steep dark terrain.",
                    "persistent_props": [
                        "Rocky shoreline",
                        "Steep rugged island terrain",
                        "Remote Antarctic waters",
                    ],
                },
                {
                    "id": "env_southern_ocean_crossing",
                    "name": "Small-Boat Crossing to South Georgia",
                    "spatial_layout": "Open, rough Southern Ocean with steep shifting swells surrounding a single small lifeboat.",
                    "persistent_props": [
                        "Rough open Southern Ocean",
                        "Small period lifeboat",
                        "Distant, often obscured horizon",
                    ],
                },
                {
                    "id": "env_south_georgia_interior",
                    "name": "Rugged Interior of South Georgia",
                    "spatial_layout": "A remote sub-Antarctic landscape of steep rugged mountains between the landing coast and the whaling station.",
                    "persistent_props": [
                        "Rugged mountain ridges",
                        "Steep, difficult island terrain",
                        "Remote sub-Antarctic landscape",
                    ],
                },
                {
                    "id": "env_south_georgia_whaling_station",
                    "name": "South Georgia Whaling Station",
                    "spatial_layout": "A small isolated whaling station on the South Georgia coast with utilitarian buildings.",
                    "persistent_props": [
                        "Utilitarian whaling-station buildings",
                        "South Georgia coastline",
                        "Rugged terrain behind the station",
                    ],
                },
            ],
            "objects": [
                {"id": "obj_endurance", "name": "Endurance"},
                {"id": "obj_lifeboats", "name": "Expedition Lifeboats"},
            ],
            "characters": [
                {"id": "char_endurance_crew", "name": "Endurance Crew"},
            ],
            "concepts": [],
        },
    }


def _make_valid_visual_output(*, omit_beat_ids: bool = False) -> tuple[str, StoryboardLLMOutput]:
    """Return a clean 6-scene storyboard that passes all visual soft checks on Attempt 1."""
    lines = [
        ("Ice gripped the wooden hull tightly.", "establishing", "wide", "eye-level", "Wooden hull in sea ice", "Wooden ship held fast in converging polar sea ice.", "cinematic_illustration", "push_in"),
        ("Then the strained timbers began to creak.", "action_event", "close-up", "low-angle", "Strained wooden timbers", "Close view of heavy dark timbers flexing under ice pressure.", "physical_close_up", "static"),
        ("Crew members watched the masts lean sideways.", "human_experience", "medium", "eye-level", "Bundled sailors on deck", "Sailors in heavy wool coats looking up at listing wooden masts.", "cinematic_illustration", "drift"),
        ("Pressure ridges rose higher across the white expanse.", "environmental_context", "aerial", "high-angle", "Jagged polar pressure ridges", "High view over fractured white sea ice surrounding the tiny ship.", "cinematic_illustration", "pull_out"),
        ("Men unloaded crates onto a drifting floe.", "action_event", "medium", "eye-level", "Salvaged wooden supply crates", "Crew lowering provisions from the leaning deck onto snow-covered ice.", "cinematic_illustration", "pan_right"),
        ("At last the broken hull slipped beneath dark water.", "narrative_resolution", "wide", "eye-level", "Empty fractured polar horizon", "Shattered sea ice closing over the spot where the ship sank.", "cinematic_illustration", "pull_out"),
    ]
    narration = " ".join(x[0] for x in lines)
    scenes = []
    for idx, (nar, v_int, shot, angle, focal, desc, tech, mov) in enumerate(lines, start=1):
        scenes.append(
            SceneInput(
                narration=nar,
                visual_intent=v_int,
                visual_purpose=f"Illustrate scene {idx}",
                environment="Antarctic pack ice",
                uses_anchor=(idx in (1, 2, 4, 6)),
                visual_beats=[
                    VisualBeat(
                        id="" if omit_beat_ids else f"beat_{idx}_1",
                        order=1,
                        narration_text=nar,
                        visual_description=desc,
                        visual_intent=v_int,
                        visual_purpose=f"Show beat {idx}",
                        shot_type=shot,
                        camera_angle=angle,
                        focal_point=focal,
                        visual_technique=tech,
                        motion=BeatMotionPlan(movement=mov, intensity="subtle", focal_x=0.5, focal_y=0.42),
                    )
                ],
            )
        )
    out = StoryboardLLMOutput(
        subject_anchor="A weathered wooden polar expedition ship with three dark masts.",
        environment_anchor="Vast snow-covered Antarctic pack ice under an overcast sky.",
        scenes=scenes,
    )
    return narration, out


def _make_valid_audio_output() -> AudioPlanningLLMOutput:
    return AudioPlanningLLMOutput(
        music_decision="use_video_bible_music",
        sound_design_decision="planned_cues",
        audio_intentions=[
            AudioIntention(
                intention_id="amb_polar_wind_all",
                asset_type="ambience",
                description="Sparse cold polar wind across sea ice.",
                identity_tags=["wind", "polar", "ice"],
                environments=["polar", "antarctic", "ice"],
                energy="low",
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
                prominence="subtle",
                context_constraints=["historical_1915_to_1916", "no_modern_traffic"],
            ),
            AudioIntention(
                intention_id="sfx_hull_creak_s2",
                asset_type="sfx",
                description="Heavy wooden hull timber creaking under ice pressure.",
                identity_tags=["wood", "creak", "timber"],
                events=["wood_creak"],
                anchor=AudioTimingAnchor(kind="beat_start", scene_index=2, beat_id="beat_2_1"),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
                prominence="moderate",
                context_constraints=["historical_1915_to_1916"],
            ),
        ],
    )


def _dummy_video() -> SimpleNamespace:
    preset = get_style_by_id("stylized_2d_narrative")
    return SimpleNamespace(
        id=uuid.uuid4(),
        topic="The Ship That Was Crushed by Ice",
        title="The Ship That Was Crushed by Ice",
        description="Endurance expedition",
        channel=SimpleNamespace(name="History", niche="history", settings={}),
        visual_style_id=preset.id,
        visual_style_version=preset.version,
        visual_style_snapshot=preset.model_dump(),
        duration_mode="manual",
        target_duration=30,
        steps=[],
    )


class _ScriptedTwoStageLLM:
    """Deterministic fake LLM recording call order, response models, and prompts."""

    def __init__(self, visual_responses: list, audio_responses: list, on_after_visual=None):
        self.provider_name = "scripted_test"
        self.model = "scripted-model-v1"
        # Storyboard retry budgets query the provider's configured request timeout.
        # Keep this fake aligned with the real LLM interface without changing runtime behavior.
        self.timeout_seconds = 120.0
        self._visual = list(visual_responses)
        self._audio = list(audio_responses)
        self._on_after_visual = on_after_visual
        self.call_order: list[str] = []
        self.visual_prompts: list[str] = []
        self.audio_prompts: list[str] = []

    def generate_structured(self, *, prompt: str, response_model, task: str = "storyboard", **kwargs) -> LLMResult:
        if response_model is AudioPlanningLLMOutput:
            self.call_order.append("audio")
            self.audio_prompts.append(prompt)
            item = self._audio.pop(0)
            if isinstance(item, Exception):
                raise item
            return LLMResult(
                output=item,
                provider=self.provider_name,
                model=self.model,
                input_tokens=320,
                output_tokens=180,
                thinking_tokens=40,
                latency_seconds=0.12,
                task=task,
            )

        self.call_order.append("visual")
        self.visual_prompts.append(prompt)
        item = self._visual.pop(0)
        if self._on_after_visual is not None and not self._visual:
            self._on_after_visual()
        if isinstance(item, Exception):
            raise item
        return LLMResult(
            output=item,
            provider=self.provider_name,
            model=self.model,
            input_tokens=900,
            output_tokens=600,
            thinking_tokens=100,
            latency_seconds=0.25,
            task=task,
        )


def _make_memory_db() -> Session:
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return Session(engine)


# ---------------------------------------------------------------------------
# 1. Visual vs Audio Separation & Initial Generation Without Voiceover
# ---------------------------------------------------------------------------


def test_initial_storyboard_runs_visual_then_dedicated_audio_planner_without_voiceover(tmp_path: Path, monkeypatch):
    """Initial generation uses visual LLM (no audio fields) -> dedicated audio planner -> local resolver."""
    # Verify competing audio_intentions field is removed from StoryboardLLMOutput schema
    assert "audio_intentions" not in StoryboardLLMOutput.model_fields

    cat = _build_isolated_catalog(tmp_path)
    narration, visual_out = _make_valid_visual_output(omit_beat_ids=True)
    audio_out = _make_valid_audio_output()
    vb_dict = _endurance_video_bible_dict()

    fake_llm = _ScriptedTwoStageLLM([visual_out], [audio_out])
    import app.steps.storyboard as sb_mod
    monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": fake_llm)

    # Confirm visual prompt excludes Video Bible audio_direction
    vis_prompt = build_storyboard_prompt(
        rules_text="RULES",
        topic="Endurance",
        script_data={"narration": narration},
        visual_style="Stylized 2D",
        video_bible_data=vb_dict,
    )
    assert "Audio Direction (from Video Bible)" not in vis_prompt
    assert "audio_intentions" not in vis_prompt

    sb_step = SimpleNamespace(name="storyboard", user_prompt=None, output=None, status="running")
    out = generate_storyboard_step(
        video=_dummy_video(),
        prev={
            "creative_direction": {"creative_direction": {"resolved_target_duration": 30, "tone": "tense documentary"}},
            "script": {"script": {"narration": narration}},
            "video_bible": {"video_bible": vb_dict},
            # Intentionally NO voiceover step yet!
        },
        step=sb_step,
        audio_catalog=cat,
    )

    assert fake_llm.call_order == ["visual", "audio"]
    # Stage 2 prompt received finalized normalized beat IDs (beat_1_1, beat_2_1) even though visual LLM omitted them!
    assert "beat_1_1" in fake_llm.audio_prompts[0]
    assert "beat_2_1" in fake_llm.audio_prompts[0]
    assert "Estimated Pacing Context (Pre-Voiceover)" in fake_llm.audio_prompts[0]
    assert "Authoritative Video Bible Audio Direction" in fake_llm.audio_prompts[0]
    # SFX and ambience are listed for the planner to pick; music stays with the resolver
    assert "mus_dark_drone" not in fake_llm.audio_prompts[0]
    assert "amb_polar_wind | " in fake_llm.audio_prompts[0]
    assert "sfx_wood_creak | " in fake_llm.audio_prompts[0]

    # Category-aware resolution succeeded across music (promoted from Video Bible), ambience, and SFX
    plan = ResolvedAudioPlan.model_validate(out["storyboard"]["resolved_audio_plan"])
    selected = {it.intention.intention_id: it.selected_asset_id for it in plan.items}
    assert selected == {
        "music_entire_video": "mus_dark_drone",
        "amb_polar_wind_all": "amb_polar_wind",
        "sfx_hull_creak_s2": "sfx_wood_creak",
    }
    assert plan.intentional_silence is False

    # Per-stage telemetry & hashes recorded cleanly
    meta = out["meta"]
    assert meta["audio_plan_outcome"] == "planned"
    assert meta["audio_plan_music_decision"] == "use_video_bible_music"
    assert meta["audio_plan_sound_design_decision"] == "planned_cues"
    assert meta["audio_plan_fallback_reason"] is None
    assert meta["visual_storyboard_attempts"] == 1
    assert meta["audio_plan_attempts"] == 1
    assert meta["visual_storyboard_input_tokens"] == 900
    assert meta["audio_plan_input_tokens"] == 320
    assert meta["input_tokens"] == 1220
    assert meta["output_tokens"] == 780
    assert meta["audio_direction_stale"] is False
    assert meta["storyboard_visual_context_hash"]
    assert meta["audio_plan_identity_hash"]


# ---------------------------------------------------------------------------
# 2. Retry Ordering: Visual Retries Finish First; Audio Retries Never Re-Run Visual
# ---------------------------------------------------------------------------


def test_visual_retry_finishes_before_audio_planning_starts(tmp_path: Path, monkeypatch):
    cat = _build_isolated_catalog(tmp_path)
    narration, good_visual = _make_valid_visual_output()
    bad_visual = copy.deepcopy(good_visual)
    # Trigger visual soft-check failure (altered narration on Attempt 1)
    bad_visual.scenes[0].narration = "Completely altered wrong narration."
    bad_visual.scenes[0].visual_beats[0].narration_text = "Completely altered wrong narration."

    fake_llm = _ScriptedTwoStageLLM([bad_visual, good_visual], [_make_valid_audio_output()])
    import app.steps.storyboard as sb_mod
    monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": fake_llm)

    out = generate_storyboard_step(
        video=_dummy_video(),
        prev={
            "creative_direction": {"creative_direction": {"resolved_target_duration": 30}},
            "script": {"script": {"narration": narration}},
            "video_bible": {"video_bible": _endurance_video_bible_dict()},
        },
        step=SimpleNamespace(name="storyboard", user_prompt=None, output=None, status="running"),
        audio_catalog=cat,
    )

    assert fake_llm.call_order == ["visual", "visual", "audio"]
    assert out["meta"]["attempts"] == 2
    assert out["meta"]["visual_storyboard_attempts"] == 2
    assert out["meta"]["audio_plan_attempts"] == 1
    assert out["meta"]["audio_plan_outcome"] == "planned"


def test_audio_validation_retry_does_not_rerun_visual_storyboard(tmp_path: Path, monkeypatch):
    cat = _build_isolated_catalog(tmp_path)
    narration, good_visual = _make_valid_visual_output()
    # Attempt 1 audio plan has invalid beat_id -> triggers audio-only retry
    bad_audio = AudioPlanningLLMOutput(
        music_decision="use_video_bible_music",
        sound_design_decision="planned_cues",
        audio_intentions=[
            AudioIntention(
                intention_id="sfx_bad_beat",
                asset_type="sfx",
                description="Creak on nonexistent beat.",
                identity_tags=["wood", "creak"],
                anchor=AudioTimingAnchor(kind="beat_start", scene_index=2, beat_id="beat_99_99"),
                playback=AudioPlaybackIntent(behavior="one_shot"),
            )
        ],
    )
    good_audio = _make_valid_audio_output()

    fake_llm = _ScriptedTwoStageLLM([good_visual], [bad_audio, good_audio])
    import app.steps.storyboard as sb_mod
    monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": fake_llm)

    out = generate_storyboard_step(
        video=_dummy_video(),
        prev={
            "creative_direction": {"creative_direction": {"resolved_target_duration": 30}},
            "script": {"script": {"narration": narration}},
            "video_bible": {"video_bible": _endurance_video_bible_dict()},
        },
        step=SimpleNamespace(name="storyboard", user_prompt=None, output=None, status="running"),
        audio_catalog=cat,
    )

    assert fake_llm.call_order == ["visual", "audio", "audio"]
    assert "IMPORTANT VALIDATION FEEDBACK" in fake_llm.audio_prompts[1]
    assert out["meta"]["visual_storyboard_attempts"] == 1
    assert out["meta"]["audio_plan_attempts"] == 2
    assert out["meta"]["audio_plan_outcome"] == "planned"
    assert len(out["storyboard"]["resolved_audio_plan"]["items"]) == 3


# ---------------------------------------------------------------------------
# 3. Canonical Music & Intentional Silence Decisions
# ---------------------------------------------------------------------------


def test_intentional_silence_omit_music_custom_music_and_empty_planned_cues_rejection(tmp_path: Path):
    cat = _build_isolated_catalog(tmp_path)
    narration, visual_out = _make_valid_visual_output()
    scenes = [
        {
            "index": idx,
            "narration": s.narration,
            "est_seconds": 3.0,
            "visual_beats": [b.model_dump() for b in s.visual_beats],
        }
        for idx, s in enumerate(visual_out.scenes, start=1)
    ]
    vb_dict = _endurance_video_bible_dict()

    # 3A. Explicit intentional_silence suppresses Video Bible music and sets intentional_silence=True
    llm_silent = _ScriptedTwoStageLLM(
        [],
        [
            AudioPlanningLLMOutput(
                music_decision="omit_music",
                sound_design_decision="intentional_silence",
                audio_intentions=[],
            )
        ],
    )
    res_silent = plan_and_resolve_audio_for_storyboard(
        topic="Endurance",
        script_narration=narration,
        scenes=scenes,
        video_bible_data=vb_dict,
        strict_mode=True,
        llm=llm_silent,
        audio_catalog=cat,
    )
    assert res_silent.outcome == "intentional_silence"
    assert res_silent.effective_intentions == []
    assert res_silent.resolved_plan.items == []
    assert res_silent.resolved_plan.intentional_silence is True

    # 3B. Bare `audio_intentions: []` claiming `sound_design_decision="planned_cues"` is REJECTED (never treated as silence!)
    llm_empty_planned = _ScriptedTwoStageLLM(
        [],
        [
            AudioPlanningLLMOutput.model_validate(
                {"music_decision": "use_video_bible_music", "sound_design_decision": "planned_cues", "audio_intentions": []}
            ),
            AudioPlanningLLMOutput.model_validate(
                {"music_decision": "use_video_bible_music", "sound_design_decision": "planned_cues", "audio_intentions": []}
            ),
        ],
    )
    with pytest.raises(PipelineError, match="empty audio_intentions"):
        plan_and_resolve_audio_for_storyboard(
            topic="Endurance",
            script_narration=narration,
            scenes=scenes,
            video_bible_data=vb_dict,
            strict_mode=True,
            llm=llm_empty_planned,
            audio_catalog=cat,
        )
    assert llm_empty_planned.call_order == ["audio", "audio"]

    # 3C. `music_decision="omit_music"` suppresses Video Bible music while preserving ambience/SFX
    llm_omit_music = _ScriptedTwoStageLLM(
        [],
        [
            AudioPlanningLLMOutput(
                music_decision="omit_music",
                sound_design_decision="planned_cues",
                audio_intentions=_make_valid_audio_output().audio_intentions,
            )
        ],
    )
    res_omit = plan_and_resolve_audio_for_storyboard(
        topic="Endurance",
        script_narration=narration,
        scenes=scenes,
        video_bible_data=vb_dict,
        strict_mode=True,
        llm=llm_omit_music,
        audio_catalog=cat,
    )
    assert res_omit.outcome == "planned"
    assert res_omit.music_decision == "omit_music"
    assert [it.intention.asset_type for it in res_omit.resolved_plan.items] == ["ambience", "sfx"]

    # 3C2. SFX-led narration can omit both background music and continuous ambience.
    sfx_only = _make_valid_audio_output().audio_intentions[-1]
    llm_sfx_only = _ScriptedTwoStageLLM(
        [],
        [
            AudioPlanningLLMOutput(
                music_decision="omit_music",
                sound_design_decision="planned_cues",
                audio_intentions=[sfx_only],
            )
        ],
    )
    res_sfx_only = plan_and_resolve_audio_for_storyboard(
        topic="Endurance",
        script_narration=narration,
        scenes=scenes,
        video_bible_data=vb_dict,
        strict_mode=True,
        llm=llm_sfx_only,
        audio_catalog=cat,
    )
    assert res_sfx_only.music_decision == "omit_music"
    assert [it.intention.asset_type for it in res_sfx_only.resolved_plan.items] == ["sfx"]
    assert res_sfx_only.resolved_plan.intentional_silence is False

    # 3D. `music_decision="custom_music"` uses custom music without duplicating Video Bible music cue
    custom_music_cue = AudioIntention(
        intention_id="mus_custom_epilogue",
        asset_type="music",
        description="Sparse reflective solo piano underscore.",
        identity_tags=["piano", "reflective", "sparse"],
        moods=["reflective", "somber"],
        energy="low",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
    )
    llm_custom = _ScriptedTwoStageLLM(
        [],
        [
            AudioPlanningLLMOutput(
                music_decision="custom_music",
                sound_design_decision="planned_cues",
                audio_intentions=[custom_music_cue, _make_valid_audio_output().audio_intentions[0]],
            )
        ],
    )
    res_custom = plan_and_resolve_audio_for_storyboard(
        topic="Endurance",
        script_narration=narration,
        scenes=scenes,
        video_bible_data=vb_dict,
        strict_mode=True,
        llm=llm_custom,
        audio_catalog=cat,
    )
    music_items = [it for it in res_custom.resolved_plan.items if it.intention.asset_type == "music"]
    assert len(music_items) == 1
    assert music_items[0].intention.intention_id == "mus_custom_epilogue"
    assert music_items[0].selected_asset_id == "mus_custom_piano"


# ---------------------------------------------------------------------------
# 4. Degraded Fallback (Initial) vs Strict Failure Preservation (Explicit Replan)
# ---------------------------------------------------------------------------


def test_degraded_initial_audio_fallback_preserves_visuals_and_promotes_vb_music(tmp_path: Path, monkeypatch):
    cat = _build_isolated_catalog(tmp_path)
    narration, good_visual = _make_valid_visual_output()
    fake_llm = _ScriptedTwoStageLLM([good_visual], [LLMError("Simulated transient audio LLM timeout")])

    import app.steps.storyboard as sb_mod
    monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": fake_llm)

    out = generate_storyboard_step(
        video=_dummy_video(),
        prev={
            "creative_direction": {"creative_direction": {"resolved_target_duration": 30}},
            "script": {"script": {"narration": narration}},
            "video_bible": {"video_bible": _endurance_video_bible_dict()},
        },
        step=SimpleNamespace(name="storyboard", user_prompt=None, output=None, status="running"),
        audio_catalog=cat,
    )

    assert fake_llm.call_order == ["visual", "audio"]
    assert len(out["storyboard"]["scenes"]) == 6
    assert out["meta"]["audio_plan_outcome"] == "degraded_fallback"
    assert "timeout" in (out["meta"]["audio_plan_fallback_reason"] or "").lower()
    assert any("[AudioPlan][Degraded]" in w for w in out["warnings"])
    # Video Bible music cue was still promoted & resolved cleanly
    plan = ResolvedAudioPlan.model_validate(out["storyboard"]["resolved_audio_plan"])
    assert len(plan.resolved_items) == 1
    assert plan.resolved_items[0].selected_asset_id == "mus_dark_drone"


def test_explicit_audio_replan_shares_canonical_planner_and_preserves_plan_on_failure(tmp_path: Path, monkeypatch):
    cat = _build_isolated_catalog(tmp_path)
    narration, good_visual = _make_valid_visual_output()
    vb_dict = _endurance_video_bible_dict()

    with _make_memory_db() as db:
        user = User(email="replan@test.local", password_hash="x")
        db.add(user)
        db.flush()
        channel = Channel(user_id=user.id, name="History", niche="history")
        db.add(channel)
        db.flush()
        preset = get_style_by_id("stylized_2d_narrative")
        video = Video(
            channel_id=channel.id,
            topic="Endurance",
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

        st_map = {s.name: s for s in video.steps}
        st_map["creative_direction"].status = "done"
        st_map["creative_direction"].output = {"creative_direction": {"resolved_target_duration": 30}}
        st_map["script"].status = "done"
        st_map["script"].output = {"script": {"narration": narration}}
        st_map["video_bible"].status = "done"
        st_map["video_bible"].output = {"video_bible": vb_dict}

        # Initial storyboard run (Stage 1 + Stage 2)
        init_llm = _ScriptedTwoStageLLM([good_visual], [_make_valid_audio_output()])
        import app.steps.storyboard as sb_mod
        monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": init_llm)
        sb_out = generate_storyboard_step(
            video,
            {
                "creative_direction": st_map["creative_direction"].output,
                "script": st_map["script"].output,
                "video_bible": st_map["video_bible"].output,
            },
            st_map["storyboard"],
            audio_catalog=cat,
        )
        st_map["storyboard"].status = "done"
        st_map["storyboard"].output = sb_out
        st_map["voiceover"].status = "done"
        st_map["voiceover"].output = {
            "voiceover": {
                "total_duration_seconds": 6.4,
                "items": [
                    {"index": 1, "duration_seconds": 3.1},
                    {"index": 2, "duration_seconds": 3.3},
                ],
            }
        }
        db.commit()

        visual_scenes_before = copy.deepcopy(st_map["storyboard"].output["storyboard"]["scenes"])
        prev_plan_before = copy.deepcopy(st_map["storyboard"].output["storyboard"]["resolved_audio_plan"])

        # Explicit replan failure MUST raise PipelineError and preserve previous storyboard & audio plan
        job_fail = request_audio_plan_regeneration(db, video, prompt="Try custom piano")
        job_fail.max_attempts = 1
        db.commit()
        claimed_fail = claim_next_job(db, worker_id="w1")
        assert claimed_fail is not None
        c_job_f, c_lease_f = claimed_fail

        fail_llm = _ScriptedTwoStageLLM([], [LLMError("Provider 503")])
        monkeypatch.setattr("app.audio.ai_planner.get_llm", lambda task="storyboard": fail_llm)
        db.refresh(video)
        sb_st = next(s for s in video.steps if s.name == "storyboard")
        sb_st._job_id = c_job_f.id
        sb_st._lease_token = c_lease_f
        prev_map = {s.name: s.output for s in video.steps if s.status == "done" and s.output}

        with pytest.raises(PipelineError, match="AI audio planning LLM failed"):
            generate_storyboard_step(video, prev_map, sb_st, audio_catalog=cat)

        # Previous plan remains intact
        assert sb_st.output["storyboard"]["resolved_audio_plan"] == prev_plan_before
        assert sb_st.output["storyboard"]["scenes"] == visual_scenes_before

        # Now run a successful explicit replan via the same canonical planner (with voiceover pacing present!)
        replan_llm = _ScriptedTwoStageLLM(
            [],
            [
                AudioPlanningLLMOutput(
                    music_decision="custom_music",
                    sound_design_decision="music_only",
                    audio_intentions=[
                        AudioIntention(
                            intention_id="mus_replan_piano",
                            asset_type="music",
                            description="Quiet reflective piano.",
                            identity_tags=["piano", "reflective"],
                            moods=["reflective", "somber"],
                            energy="low",
                            anchor=AudioTimingAnchor(kind="entire_video"),
                            playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
                        )
                    ],
                )
            ],
        )
        monkeypatch.setattr("app.audio.ai_planner.get_llm", lambda task="storyboard": replan_llm)
        replan_out = generate_storyboard_step(video, prev_map, sb_st, audio_catalog=cat)

        assert replan_llm.call_order == ["audio"]
        assert "Authoritative Voiceover Duration" in replan_llm.audio_prompts[0]
        assert replan_out["storyboard"]["scenes"] == visual_scenes_before
        assert replan_out["meta"]["audio_plan_only"] is True
        assert replan_out["meta"]["audio_plan_outcome"] == "music_only"
        assert replan_out["storyboard"]["resolved_audio_plan"]["items"][0]["selected_asset_id"] == "mus_custom_piano"


# ---------------------------------------------------------------------------
# 5. Queue Fencing: Cancellation, Staleness, Lease Loss, Style Change
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fence_mode", ["step_stale", "job_cancelled", "lease_lost", "lease_expired", "style_changed"])
def test_queue_fencing_aborts_before_stage2_audio_llm_without_degraded_fallback(
    tmp_path: Path, monkeypatch, fence_mode: str
):
    """Cancellation, staleness, lease loss, or style change after Stage 1 MUST raise
    StepExecutionSupersededError and NEVER invoke the Stage 2 audio LLM or degrade to fallback.
    """
    cat = _build_isolated_catalog(tmp_path)
    narration, good_visual = _make_valid_visual_output()
    vb_dict = _endurance_video_bible_dict()

    with _make_memory_db() as db:
        user = User(email=f"fence-{fence_mode}@test.local", password_hash="x")
        db.add(user)
        db.flush()
        channel = Channel(user_id=user.id, name="History", niche="history")
        db.add(channel)
        db.flush()
        preset = get_style_by_id("stylized_2d_narrative")
        video = Video(
            channel_id=channel.id,
            topic="Endurance",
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

        st_map = {s.name: s for s in video.steps}
        st_map["creative_direction"].status = "done"
        st_map["creative_direction"].output = {"creative_direction": {"resolved_target_duration": 30}}
        st_map["script"].status = "done"
        st_map["script"].output = {"script": {"narration": narration}}
        st_map["video_bible"].status = "done"
        st_map["video_bible"].output = {"video_bible": vb_dict}
        db.commit()

        enqueue_step_job(db, video.id, "storyboard")
        claimed = claim_next_job(db, worker_id="w-fence")
        assert claimed is not None
        job, lease_token = claimed
        db.refresh(video)
        sb_step = next(s for s in video.steps if s.name == "storyboard")
        sb_step._job_id = job.id
        sb_step._lease_token = lease_token

        def _mutate_mid_flight() -> None:
            if fence_mode == "step_stale":
                sb_step.status = "stale"
            elif fence_mode == "job_cancelled":
                job.status = "cancelled"
            elif fence_mode == "lease_lost":
                job.lease_token = uuid.uuid4()
            elif fence_mode == "lease_expired":
                job.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=30)
            elif fence_mode == "style_changed":
                other_preset = get_style_by_id("stickman_tactical_explainer")
                video.visual_style_id = other_preset.id
                video.visual_style_snapshot = other_preset.model_dump()
            db.commit()

        fake_llm = _ScriptedTwoStageLLM(
            [good_visual],
            [_make_valid_audio_output()],
            on_after_visual=_mutate_mid_flight,
        )
        import app.steps.storyboard as sb_mod
        monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": fake_llm)

        with pytest.raises(StepExecutionSupersededError):
            generate_storyboard_step(
                video=video,
                prev={
                    "creative_direction": st_map["creative_direction"].output,
                    "script": st_map["script"].output,
                    "video_bible": st_map["video_bible"].output,
                },
                step=sb_step,
                audio_catalog=cat,
            )

        # Stage 2 audio LLM MUST NOT have been called!
        assert fake_llm.call_order == ["visual"]


# ---------------------------------------------------------------------------
# 6. Approval-Required & Approval-Disabled Workflows Keep 8-Step Pipeline
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("require_approval", [True, False])
def test_queue_completion_works_for_both_approval_modes_in_eight_step_pipeline(
    tmp_path: Path, monkeypatch, require_approval: bool
):
    cat = _build_isolated_catalog(tmp_path)
    narration, good_visual = _make_valid_visual_output()
    vb_dict = _endurance_video_bible_dict()

    with _make_memory_db() as db:
        user = User(email=f"appr-{require_approval}@test.local", password_hash="x")
        db.add(user)
        db.flush()
        channel = Channel(
            user_id=user.id,
            name="History",
            niche="history",
            settings={"require_approval": require_approval, "strict_approval": require_approval},
        )
        db.add(channel)
        db.flush()
        preset = get_style_by_id("stylized_2d_narrative")
        video = Video(
            channel_id=channel.id,
            topic="Endurance",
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

        # This fixture exercises a persisted legacy eight-step record.
        assert [s.name for s in video.steps] == [
            "creative_direction",
            "script",
            "video_bible",
            "storyboard",
            "images",
            "voiceover",
            "render",
            "subtitles",
        ]

        st_map = {s.name: s for s in video.steps}
        st_map["creative_direction"].status = "done"
        st_map["creative_direction"].output = {"creative_direction": {"resolved_target_duration": 30}}
        st_map["script"].status = "done"
        st_map["script"].output = {"script": {"narration": narration}}
        st_map["video_bible"].status = "done"
        st_map["video_bible"].output = {"video_bible": vb_dict}
        db.commit()

        enqueue_step_job(db, video.id, "storyboard", run_all=True)
        claimed = claim_next_job(db, worker_id="w-appr")
        assert claimed is not None
        job, lease_token = claimed
        db.refresh(video)
        sb_step = next(s for s in video.steps if s.name == "storyboard")
        sb_step._job_id = job.id
        sb_step._lease_token = lease_token

        fake_llm = _ScriptedTwoStageLLM([good_visual], [_make_valid_audio_output()])
        import app.steps.storyboard as sb_mod
        monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": fake_llm)

        sb_out = generate_storyboard_step(
            video=video,
            prev={
                "creative_direction": st_map["creative_direction"].output,
                "script": st_map["script"].output,
                "video_bible": st_map["video_bible"].output,
            },
            step=sb_step,
            audio_catalog=cat,
        )
        assert complete_job(db, job.id, lease_token, sb_out) is True
        db.refresh(sb_step)

        next_img_jobs = (
            db.query(PipelineJob)
            .filter(PipelineJob.video_id == video.id, PipelineJob.step_name == "images")
            .all()
        )
        if require_approval:
            assert sb_step.status == "awaiting_approval"
            assert len(next_img_jobs) == 0
        else:
            assert sb_step.status == "done"
            assert len(next_img_jobs) == 1
            assert next_img_jobs[0].status == "queued"


# ---------------------------------------------------------------------------
# 7. Corrected Visual Landmark Contradiction Validator (Section 8)
# ---------------------------------------------------------------------------


def test_visual_validator_eliminates_endurance_false_positives_and_catches_real_contradictions():
    vb = _endurance_video_bible_dict()

    # Replay the exact Endurance scene patterns that previously triggered 11 false-positive [Contradiction] warnings:
    # - Shared portable entity "Endurance" across env_endurance_in_ice & env_antarctic_pack_ice
    # - Sentence-initial adjectives "Small", "Wooden", "Rough"
    # - Shared physical token "pack" and abstract title token "crossing"
    endurance_scenes = [
        {
            "index": 1,
            "entity_bindings": {"environment_id": "env_endurance_in_ice"},
            "shot_type": "wide",
            "visual_technique": "cinematic_illustration",
            "transition_from_previous": "establishing",
            "focal_point": "The wooden hull trapped between converging ice ridges",
            "image_prompt": "Endurance's dark wooden hull is squeezed between rising pack-ice ridges.",
        },
        {
            "index": 2,
            "entity_bindings": {"environment_id": "env_antarctic_pack_ice"},
            "shot_type": "wide",
            "visual_technique": "cinematic_illustration",
            "transition_from_previous": "spatial_cutaway",
            "focal_point": "Endurance surrounded by Antarctic sea ice",
            "image_prompt": "A wide view of Endurance lodged in the Antarctic pack, small figures of the crew stand on deck.",
        },
        {
            "index": 6,
            "entity_bindings": {"environment_id": "env_drifting_ice_camp"},
            "shot_type": "medium",
            "visual_technique": "cinematic_illustration",
            "transition_from_previous": "location_change",
            "focal_point": "Crew carrying supplies toward the small camp",
            "image_prompt": "A small group carries provisions across an uneven ice floe toward a modest camp.",
        },
        {
            "index": 7,
            "entity_bindings": {"environment_id": "env_southern_ocean_crossing"},
            "shot_type": "wide",
            "visual_technique": "cinematic_illustration",
            "transition_from_previous": "location_change",
            "focal_point": "The lifeboat and its crew among large swells",
            "image_prompt": "A weathered open wooden lifeboat rides steep swells toward a distant rugged island shoreline.",
        },
        {
            "index": 9,
            "entity_bindings": {"environment_id": "env_elephant_island"},
            "shot_type": "wide",
            "visual_technique": "cinematic_illustration",
            "transition_from_previous": "location_change",
            "focal_point": "The approaching vessel beyond the shoreline group",
            "image_prompt": "The crew waits on the rough shore in the foreground as a rescue vessel appears offshore.",
        },
        {
            "index": 10,
            "entity_bindings": {"environment_id": "env_antarctic_pack_ice"},
            "shot_type": "wide",
            "visual_technique": "cinematic_illustration",
            "transition_from_previous": "resolution_return",
            "focal_point": "The abandoned ship descending into the ice-bound water",
            "image_prompt": "Endurance disappears beneath fractured sea ice; the empty polar horizon shows the crossing failed.",
        },
    ]

    warnings = validate_connected_storyboard(endurance_scenes, vb)
    contradictions = [w for w in warnings if "[Contradiction]" in w]
    assert contradictions == []

    # Genuine remote landmark contradiction MUST still be flagged!
    # Placing South Georgia / Elephant Island directly into pack-ice scene without multi-location framing:
    bad_geo_scenes = [
        {
            "index": 1,
            "entity_bindings": {"environment_id": "env_antarctic_pack_ice"},
            "shot_type": "wide",
            "visual_technique": "cinematic_illustration",
            "transition_from_previous": "establishing",
            "focal_point": "Endurance trapped in ice beside South Georgia cliffs",
            "image_prompt": "The trapped wooden ship sits directly in front of the Georgia coastline.",
        }
    ]
    bad_warnings = validate_connected_storyboard(bad_geo_scenes, vb)
    assert any("[Contradiction]" in w and "Georgia" in w for w in bad_warnings)

    bad_elephant_scenes = [
        {
            "index": 1,
            "entity_bindings": {"environment_id": "env_antarctic_pack_ice"},
            "shot_type": "wide",
            "visual_technique": "cinematic_illustration",
            "transition_from_previous": "establishing",
            "focal_point": "Endurance trapped right beside Elephant Island rocks",
            "image_prompt": "Pack ice directly touching the rocky cliffs of Elephant Island.",
        }
    ]
    bad_el_warnings = validate_connected_storyboard(bad_elephant_scenes, vb)
    assert any("[Contradiction]" in w and "Elephant" in w and "env_elephant_island" in w for w in bad_el_warnings)
