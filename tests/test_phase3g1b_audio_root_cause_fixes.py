"""Phase 3G.1B Production Audio Root Cause Regression Suite.

Covers:
1. Token normalization (preventing 'strings' -> 'str' chained over-stemming) and
   negation semantics ('No vocals', 'without percussion', 'no_modern_traffic').
2. Music cue promotion & category-aware asset matching (exact Endurance AudioDirection
   fixture, 6 diverse realistic directions, and 7 negative cases).
3. Intentional silence vs. neglected planning advisory diagnostics & canonical
   7-state narration-only/mixed outcome diagnostics (`AudioOutcomeCode`).
4. Explicit audio regeneration strict guard on unresolved requested audio.
5. End-to-end production-shape FFmpeg regression (Video Bible -> Storyboard ->
   AudioResolver -> generate_render_step -> AudioTimelineResolver -> AudioProcessor ->
   AudioMixer -> uncaptioned MP4 -> generate_subtitles_step -> captioned MP4) with
   signal-level waveform residual verification during narration pauses.
"""

from __future__ import annotations

import math
import subprocess
import uuid
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from PIL import Image

from app.audio.catalog import (
    AudioLibraryCatalog,
    _extract_query_tokens,
    _normalize_token,
    split_positive_and_negated_terms,
)
from app.audio.inspector import compute_file_checksum
from app.audio.mixer import classify_audio_mix_outcome
from app.audio.planning import (
    AudioDirection,
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    MusicCueDirection,
    ResolvedAudioPlan,
    build_effective_audio_intentions,
)
from app.audio.remux import (
    AudioRemuxService,
    build_render_visual_provenance,
    compute_encoded_stream_hash,
    compute_visual_render_identities,
    evaluate_audio_remux_eligibility,
)
from app.audio.resolver import AudioResolver, check_contextual_suitability
from app.audio.timeline import BeatTimingInterval, SceneTimingInterval
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
    AudioTimeRegion,
)
from app.llm.base import LLMResult
from app.audio.ai_planner import AudioPlanningLLMOutput
from app.steps.render import generate_render_step
from app.steps.storyboard import (
    BeatMotionPlan,
    SceneInput,
    StoryboardLLMOutput,
    VisualBeat,
    generate_storyboard_step,
)
from app.steps.subtitles import generate_subtitles_step
from app.subtitles.types import SubtitleResult, SubtitleSegment, WordTimestamp
from app.styles.registry import get_style_by_id


# ---------------------------------------------------------------------------
# Helpers: Isolated Synthetic Audio Catalog & Media Builders
# ---------------------------------------------------------------------------


def _write_tone_wav(
    path: Path,
    *,
    duration: float,
    freq: float = 220.0,
    amp: float = 0.20,
    sr: int = 44100,
    channels: int = 2,
    silence_windows: list[tuple[float, float]] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration * sr))
    t = np.arange(n, dtype=np.float64) / sr
    sig = amp * np.sin(2.0 * math.pi * freq * t)
    if silence_windows:
        for s_sec, e_sec in silence_windows:
            s_i = max(0, int(round(s_sec * sr)))
            e_i = min(n, int(round(e_sec * sr)))
            sig[s_i:e_i] = 0.0
    pcm = np.clip(sig * 32767.0, -32767, 32767).astype(np.int16)
    if channels == 2:
        stereo = np.column_stack([pcm, pcm]).ravel()
    else:
        stereo = pcm
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())
    return path


def _register_asset(
    catalog: AudioLibraryCatalog,
    lib_dir: Path,
    *,
    asset_id: str,
    name: str,
    asset_type: str,
    duration_sec: float,
    freq: float = 220.0,
    amp: float = 0.20,
    description: str = "",
    tags: list[str] | None = None,
    moods: list[str] | None = None,
    energy: str = "low",
    environments: list[str] | None = None,
    events: list[str] | None = None,
    creative_uses: list[str] | None = None,
    quality_notes: list[str] | None = None,
    usable_region: AudioTimeRegion | None = None,
    commercial_allowed: bool = True,
    verification_status: str = "verified",
    license_id: str = "CC0-1.0",
) -> AudioAsset:
    rel = f"{asset_type}/{asset_id}.wav"
    wav_path = _write_tone_wav(lib_dir / rel, duration=duration_sec, freq=freq, amp=amp)
    sha = compute_file_checksum(wav_path)
    asset = AudioAsset(
        id=asset_id,
        name=name,
        asset_type=asset_type,
        description=description,
        tags=tags or [],
        moods=moods or [],
        energy=energy,
        environments=environments or [],
        events=events or [],
        creative_uses=creative_uses or [],
        technical=AudioTechnicalMetadata(
            path=rel,
            format="wav",
            duration_seconds=duration_sec,
            sample_rate=44100,
            channels=2,
            file_size_bytes=wav_path.stat().st_size,
            checksum=sha,
            loudness=AudioLoudness(
                integrated_lufs=-18.0,
                true_peak_dbtp=-6.0,
                sample_peak_dbfs=-6.0,
                rms_dbfs=-21.0,
            ),
            loop_suitable=(asset_type in ("music", "ambience")),
            loop_verified=False,
            usable_region=usable_region,
            quality_notes=quality_notes or [],
        ),
        license=AudioLicense(
            license_id=license_id,
            source_provider="synthetic_test",
            source_url="https://example.test/audio",
            provider_asset_id=asset_id,
            creator="Test Suite",
            commercial_use_allowed=commercial_allowed,
            attribution_required=False,
            verification_status=verification_status,
        ),
    )
    catalog.register_asset(asset)
    return asset


def _build_diverse_synthetic_catalog(tmp_path: Path) -> tuple[AudioLibraryCatalog, Path]:
    lib_dir = tmp_path / "audio_lib"
    cat = AudioLibraryCatalog(lib_dir)

    # Music candidates (spanning dark tense, calm documentary, emotional, mystery, high-energy martial, vocal, ineligible)
    _register_asset(
        cat, lib_dir,
        asset_id="mus_dark_drone",
        name="Dark Ambient Drone",
        asset_type="music",
        duration_sec=12.0,
        freq=110.0,
        description="Minimal evolving dark ambient synthesizer drone with low-density atmospheric textures.",
        tags=["dark", "ambient", "drone", "atmospheric", "minimal", "synthesizer", "instrumental"],
        moods=["dark", "ominous", "mysterious", "brooding", "tense"],
        energy="low",
        creative_uses=["mysterious_cinematic_bed", "dark_documentary_underscore", "suspense_narration_bed"],
    )
    _register_asset(
        cat, lib_dir,
        asset_id="mus_holst_high_brass",
        name="Martial Orchestral Brass",
        asset_type="music",
        duration_sec=10.0,
        freq=190.0,
        description="High-energy martial orchestral brass and heavy percussion ostinato.",
        tags=["orchestral", "classical", "brass", "percussion", "martial", "dramatic"],
        moods=["tense", "ominous", "intense"],
        energy="high",
        creative_uses=["impending_disaster_build"],
    )
    _register_asset(
        cat, lib_dir,
        asset_id="mus_vocal_choir",
        name="Tense Vocal Choir Underscore",
        asset_type="music",
        duration_sec=10.0,
        freq=260.0,
        description="Minimal sustained strings and low ambient choir vocals.",
        tags=["minimal", "strings", "ambient", "vocal", "choir", "tense"],
        moods=["tense", "somber", "dramatic"],
        energy="low",
    )
    _register_asset(
        cat, lib_dir,
        asset_id="mus_calm_explainer",
        name="Calm Curio Ambient",
        asset_type="music",
        duration_sec=12.0,
        freq=240.0,
        description="Calm gentle ambient instrumental for thoughtful educational and scientific explanation.",
        tags=["calm", "ambient", "gentle", "thoughtful", "electronic", "instrumental"],
        moods=["calm", "curious", "gentle", "thoughtful", "reflective"],
        energy="low",
        creative_uses=["calm_scientific_documentary_bed", "educational_explainer_underscore"],
    )
    _register_asset(
        cat, lib_dir,
        asset_id="mus_emotional_piano",
        name="Warm Emotional Piano",
        asset_type="music",
        duration_sec=12.0,
        freq=293.0,
        description="Calm atmospheric piano and ambient instrumental for emotional reflection and hopeful resolution.",
        tags=["piano", "calm", "atmospheric", "ambient", "emotional", "reflective", "instrumental"],
        moods=["calm", "reflective", "emotional", "gentle", "hopeful", "warm"],
        energy="low",
        creative_uses=["emotional_reflection_underscore", "historical_epilogue_bed"],
    )
    _register_asset(
        cat, lib_dir,
        asset_id="mus_mystery_shadows",
        name="Shadows Mystery Ambient",
        asset_type="music",
        duration_sec=12.0,
        freq=145.0,
        description="Eerie, mysterious atmospheric ambient instrumental for historical mystery.",
        tags=["mysterious", "eerie", "ambient", "suspense", "atmospheric", "dark", "instrumental"],
        moods=["mysterious", "suspenseful", "eerie", "dark", "haunting"],
        energy="low",
        creative_uses=["historical_mystery_bed", "mysterious_cinematic_bed"],
    )
    _register_asset(
        cat, lib_dir,
        asset_id="mus_ineligible_strings",
        name="Unverified Sustained Strings",
        asset_type="music",
        duration_sec=12.0,
        freq=165.0,
        description="Minimal sustained strings and low ambient tones.",
        tags=["minimal", "strings", "sustained", "ambient", "tense", "somber", "instrumental"],
        moods=["tense", "somber", "resolute"],
        energy="low",
        commercial_allowed=False,
        verification_status="ineligible",
        license_id="CC-BY-NC-4.0",
    )

    # Ambience candidates
    _register_asset(
        cat, lib_dir,
        asset_id="amb_polar_wind",
        name="Continuous Polar Wind",
        asset_type="ambience",
        duration_sec=10.0,
        freq=330.0,
        description="Steady cold wind blowing across open polar ice and sea.",
        tags=["wind", "cold", "polar", "ice", "outdoor", "gale", "continuous"],
        moods=["bleak", "cold", "atmospheric"],
        energy="low",
        environments=["polar", "antarctic", "outdoor", "ice", "open_sea"],
        events=["wind"],
    )
    _register_asset(
        cat, lib_dir,
        asset_id="amb_beach_motorboat",
        name="Coastal Ocean Waves",
        asset_type="ambience",
        duration_sec=10.0,
        freq=180.0,
        description="Ocean waves breaking on pebble beach shoreline.",
        tags=["ocean", "waves", "sea", "beach", "coast", "water"],
        moods=["atmospheric"],
        energy="low",
        environments=["ocean", "sea", "coast", "beach", "outdoor"],
        events=["waves"],
        quality_notes=["Faint distant motorboat audible around 0:04."],
    )
    _register_asset(
        cat, lib_dir,
        asset_id="amb_forest_birds",
        name="Woodland Wind and Birds",
        asset_type="ambience",
        duration_sec=10.0,
        freq=520.0,
        description="Forest wind with morning birdsong outdoors.",
        tags=["forest", "birds", "birdsong", "woodland", "outdoor", "nature"],
        moods=["calm", "peaceful"],
        energy="low",
        environments=["forest", "woodland", "outdoor"],
        events=["birdsong"],
    )

    # SFX candidates
    _register_asset(
        cat, lib_dir,
        asset_id="sfx_wood_creak",
        name="Heavy Wooden Hull Creak",
        asset_type="sfx",
        duration_sec=1.2,
        freq=160.0,
        description="Isolated heavy wooden timber creak under structural pressure.",
        tags=["wood", "wooden", "creak", "creaking", "timber", "hull", "strain"],
        moods=["tense"],
        energy="low",
        environments=["ship", "wooden_hull", "outdoor"],
        events=["wood_creak", "creaking"],
    )
    _register_asset(
        cat, lib_dir,
        asset_id="sfx_multitake_unverified",
        name="Assorted Metal Bangs Compilation",
        asset_type="sfx",
        duration_sec=6.0,
        freq=410.0,
        description="Multi-take compilation of separate metal impact strikes with internal silence gaps.",
        tags=["metal", "impact", "bang", "hit", "strike"],
        moods=["tense"],
        energy="medium",
        events=["metal_impact"],
        quality_notes=["Multi-take compilation with 3 separate strikes; trim individual take before use."],
        usable_region=None,
    )
    return cat, lib_dir


def _endurance_audio_direction() -> dict:
    """Exact persisted Video Bible audio_direction from Endurance video 71e54e18-ac5b-47cb-9077-891d40131fc0."""
    return {
        "voice_identifier": "am_adam",
        "default_speech_speed": 1.0,
        "use_background_music": True,
        "music_cues": [
            {
                "section": "entire_video",
                "description": (
                    "Restrained instrumental score that supports a tense survival account "
                    "and gradually opens into hard-won relief without overpowering narration."
                ),
                "moods": ["tense", "somber", "resolute", "relieved"],
                "energy": "low",
                "musical_characteristics": [
                    "Minimal sustained strings and low ambient tones",
                    "Slow, measured pacing",
                    "No vocals",
                    "Gentle lift near the rescue and resolution",
                ],
                "prominence": "subtle",
                "allow_creative_substitution": True,
            }
        ],
        "ambience_approach": (
            "Sparse, restrained polar ambience: wind, ice movement, and rough sea only "
            "when appropriate to the scene; keep environmental layers low beneath narration."
        ),
        "sound_design_preferences": (
            "Use subtle, grounded sounds for strained wood, shifting ice, wind, and boat travel. "
            "Avoid exaggerated cracking or disaster effects, invented voices, and melodramatic impacts. "
            "Leave brief space around the ship’s loss and the crew’s survival outcome."
        ),
        "context_constraints": [
            "historical_early_20th_century",
            "historical_1915_to_1916",
            "no_modern_traffic",
            "no_modern_machinery",
            "no_invented_dialogue",
            "polar_environment",
        ],
    }


def _decode_f32_stereo_44k(path: Path) -> np.ndarray:
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(path),
        "-vn", "-ac", "2", "-ar", "44100", "-f", "f32le", "pipe:1",
    ]
    raw = subprocess.check_output(cmd)
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2)


def _rms_db(x: np.ndarray) -> float:
    r = float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))
    return 20.0 * math.log10(r) if r > 1e-12 else -120.0


# ---------------------------------------------------------------------------
# 1. Token Normalization & Negation Semantics
# ---------------------------------------------------------------------------


def test_token_normalization_and_negation_semantics():
    # Chained over-stemming fixed: 'strings' -> 'string' (never 'str')
    assert _normalize_token("strings") == "string"
    assert _normalize_token("curious") == "curious"
    assert _normalize_token("string") == "string"
    assert _normalize_token("springs") == "spring"
    assert _normalize_token("spring") == "spring"
    assert _normalize_token("buildings") == "building"

    # Legitimate participial & plural normalization preserved
    assert _normalize_token("creaking") == "creak"
    assert _normalize_token("walking") == "walk"
    assert _normalize_token("wooden") == "wood"
    assert _normalize_token("waves") == "wave"
    assert _normalize_token("footsteps") == "footstep"

    # Negation semantics: 'No vocals' MUST NOT become positive preference for 'vocal'
    pos, neg = split_positive_and_negated_terms("No vocals")
    assert pos == []
    assert "vocal" in neg

    pos2, neg2 = split_positive_and_negated_terms("non-vocal minimal ambient, without drums or brass")
    assert "vocal" not in pos2
    assert "drum" not in pos2
    assert "brass" not in pos2
    assert "minimal" in pos2
    assert {"vocal", "drum", "brass"}.issubset(neg2)

    # _extract_query_tokens also preserves negation safety and handles hyphen/underscore terms
    q_toks = _extract_query_tokens("low-ambient ocean_waves no vocals", preserve_tokens={"ambient"})
    assert "vocal" not in q_toks
    assert "ambient" in q_toks
    assert "ocean" in q_toks
    assert "wave" in q_toks


def test_curious_music_mood_matches_related_mood_family(tmp_path: Path):
    cat, _ = _build_diverse_synthetic_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat)
    asset = cat.get("mus_calm_explainer").model_copy(update={"moods": ["calm"]})
    intention = AudioIntention(
        intention_id="curious_music",
        asset_type="music",
        description="Gentle ambient instrumental",
        identity_tags=["gentle", "ambient"],
        moods=["curious"],
        energy="low",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
        prominence="subtle",
        allow_creative_substitution=True,
    )

    scored = resolver._score_candidate(asset, intention)

    assert scored is not None
    assert scored["used_creative"] is True
    assert "calm" in scored["matched_terms"]


# ---------------------------------------------------------------------------
# 2. Endurance Fixture, Diverse Directions & Negative Resolver Cases
# ---------------------------------------------------------------------------


def test_endurance_fixture_diverse_directions_and_negative_cases(tmp_path: Path):
    cat, lib_dir = _build_diverse_synthetic_catalog(tmp_path)
    resolver = AudioResolver(catalog=cat)

    # A. Exact persisted Endurance Video Bible audio direction
    vb_endurance = _endurance_audio_direction()
    eff, g_cons = build_effective_audio_intentions([], vb_endurance)
    assert len(eff) == 1
    assert eff[0].intention_id == "music_entire_video"
    # Negative phrase moved to context_constraints, never a positive identity tag
    assert "vocal" not in [t.lower() for t in eff[0].identity_tags]
    assert "no_vocal" in eff[0].context_constraints
    assert "rescue" not in eff[0].identity_tags
    assert "resolution" not in eff[0].identity_tags

    plan_endurance = resolver.resolve_plan(eff, global_constraints=g_cons)
    item = plan_endurance.items[0]
    assert item.status == "resolved"
    assert item.selected_asset_id == "mus_dark_drone"
    assert item.selected_asset_summary is not None
    assert item.selected_asset_summary.eligible_for_production is True

    # Even if raw un-cleaned prose identity_tags arrive directly (legacy Endurance storyboard shape),
    # resolver still selects the appropriate low-energy tense ambient track!
    raw_prose_intention = AudioIntention(
        intention_id="music_raw_prose",
        asset_type="music",
        description=vb_endurance["music_cues"][0]["description"],
        identity_tags=list(vb_endurance["music_cues"][0]["musical_characteristics"]),
        moods=list(vb_endurance["music_cues"][0]["moods"]),
        energy="low",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
        prominence="subtle",
        allow_creative_substitution=True,
        context_constraints=list(vb_endurance["context_constraints"]),
    )
    raw_plan = resolver.resolve_plan([raw_prose_intention], global_constraints=g_cons)
    assert raw_plan.items[0].status == "resolved"
    assert raw_plan.items[0].selected_asset_id == "mus_dark_drone"

    # B. Diverse positive realistic directions
    # 1. Everyday educational explanation
    edu_eff, edu_c = build_effective_audio_intentions(
        [],
        AudioDirection(
            use_background_music=True,
            music_cues=[
                MusicCueDirection(
                    section="entire_video",
                    description="Light thoughtful instrumental underscore for everyday curiosity explainer.",
                    moods=["calm", "thoughtful", "curious"],
                    energy="low",
                    musical_characteristics=["gentle ambient pulse", "no vocals"],
                    allow_creative_substitution=True,
                )
            ],
        ),
    )
    edu_plan = resolver.resolve_plan(edu_eff, global_constraints=edu_c)
    assert edu_plan.items[0].status == "resolved"
    assert edu_plan.items[0].selected_asset_id == "mus_calm_explainer"

    # 2. Scientific explanation
    sci_eff, sci_c = build_effective_audio_intentions(
        [],
        AudioDirection(
            use_background_music=True,
            music_cues=[
                MusicCueDirection(
                    section="entire_video",
                    description="Focused calm scientific documentary underscore.",
                    moods=["curious", "calm"],
                    energy="low",
                    musical_characteristics=["ambient electronic", "no vocals"],
                    allow_creative_substitution=True,
                )
            ],
        ),
    )
    sci_plan = resolver.resolve_plan(sci_eff, global_constraints=sci_c)
    assert sci_plan.items[0].status == "resolved"
    assert sci_plan.items[0].selected_asset_id == "mus_calm_explainer"

    # 3. Emotional human story
    emo_eff, emo_c = build_effective_audio_intentions(
        [],
        AudioDirection(
            use_background_music=True,
            music_cues=[
                MusicCueDirection(
                    section="entire_video",
                    description="Warm reflective piano score for a human survival story.",
                    moods=["emotional", "reflective", "hopeful"],
                    energy="low",
                    musical_characteristics=["warm piano", "gentle ambient", "no vocals"],
                    allow_creative_substitution=True,
                )
            ],
        ),
    )
    emo_plan = resolver.resolve_plan(emo_eff, global_constraints=emo_c)
    assert emo_plan.items[0].status == "resolved"
    assert emo_plan.items[0].selected_asset_id == "mus_emotional_piano"

    # 4. Mystery
    mys_eff, mys_c = build_effective_audio_intentions(
        [],
        AudioDirection(
            use_background_music=True,
            music_cues=[
                MusicCueDirection(
                    section="entire_video",
                    description="Eerie atmospheric underscore for an unsolved historical mystery.",
                    moods=["mysterious", "eerie", "suspenseful"],
                    energy="low",
                    musical_characteristics=["atmospheric ambient", "no vocals"],
                    allow_creative_substitution=True,
                )
            ],
        ),
    )
    mys_plan = resolver.resolve_plan(mys_eff, global_constraints=mys_c)
    assert mys_plan.items[0].status == "resolved"
    assert mys_plan.items[0].selected_asset_id == "mus_mystery_shadows"

    # 5. Intentionally silent video
    sil_intent = AudioIntention(
        intention_id="silence_main",
        asset_type="music",
        description="Deliberate silence around the reveal.",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="silence"),
    )
    sil_plan = resolver.resolve_plan([sil_intent])
    assert sil_plan.items[0].status == "omitted_silence"
    assert sil_plan.items[0].selected_asset_id is None

    # C. Negative cases (MUST remain unresolved / rejected)
    # 1. No suitable local music (must NOT settle for low-energy ambient drone!)
    no_music = AudioIntention(
        intention_id="mus_tropical_funk",
        asset_type="music",
        description="Upbeat funky tropical ukulele and brass party groove.",
        identity_tags=["ukulele", "funk", "tropical", "jazz"],
        moods=["upbeat", "joyful", "party"],
        energy="high",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
        allow_creative_substitution=True,
    )
    assert resolver.resolve_plan([no_music]).items[0].status == "unresolved_no_match"

    # 2. Incompatible environment (outdoor woodland birds inside enclosed indoor room)
    indoor_quiet = AudioIntention(
        intention_id="amb_indoor_only",
        asset_type="ambience",
        description="Quiet enclosed interior stone cellar room tone.",
        identity_tags=["cellar", "room"],
        environments=["cellar", "room", "indoor"],
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        context_constraints=["indoor_enclosed"],
    )
    forest_asset = cat.get("amb_forest_birds")
    assert forest_asset is not None
    ok_env, env_reason = check_contextual_suitability(forest_asset, indoor_quiet, ["indoor_enclosed"])
    assert ok_env is False
    assert "indoor" in (env_reason or "").lower()
    assert resolver.resolve_plan([indoor_quiet]).items[0].status in (
        "unresolved_no_match",
        "unresolved_context_incompatible",
    )

    # 3. Modern recording in historical context ('distant motorboat' in quality_notes)
    hist_ocean = AudioIntention(
        intention_id="amb_hist_sea",
        asset_type="ambience",
        description="Cold Antarctic ocean waves in 1915.",
        identity_tags=["ocean", "waves", "sea"],
        environments=["ocean", "sea", "coast"],
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
        context_constraints=["historical_1915_to_1916", "no_modern_traffic"],
    )
    assert resolver.resolve_plan([hist_ocean]).items[0].status == "unresolved_context_incompatible"

    # 4. Incorrect physical SFX identity (mood similarity alone CANNOT match unrelated SFX!)
    wrong_sfx = AudioIntention(
        intention_id="sfx_glass",
        asset_type="sfx",
        description="Shattering window glass.",
        identity_tags=["glass", "shatter"],
        events=["glass_shatter"],
        moods=["tense"],
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )
    assert resolver.resolve_plan([wrong_sfx]).items[0].status == "unresolved_no_match"

    # 5. Unverified multi-take region rejected conservatively
    multitake_sfx = AudioIntention(
        intention_id="sfx_metal_hit",
        asset_type="sfx",
        description="Single heavy metal impact strike.",
        identity_tags=["metal", "impact", "strike"],
        events=["metal_impact"],
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )
    assert resolver.resolve_plan([multitake_sfx]).items[0].status == "unresolved_no_verified_region"

    # 6. Vocal recording rejected when vocals are prohibited (and brass/percussion rejected when prohibited)
    vocal_asset = cat.get("mus_vocal_choir")
    assert vocal_asset is not None
    ok_v, reason_v = check_contextual_suitability(vocal_asset, raw_prose_intention, g_cons)
    assert ok_v is False
    assert "vocal" in (reason_v or "").lower()

    brass_asset = cat.get("mus_holst_high_brass")
    assert brass_asset is not None
    no_perc_intent = AudioIntention(
        intention_id="mus_no_perc",
        asset_type="music",
        description="Tense orchestral score without percussion or brass.",
        identity_tags=["orchestral", "no percussion", "without brass"],
        moods=["tense", "ominous"],
        energy="high",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
    )
    ok_b, reason_b = check_contextual_suitability(brass_asset, no_perc_intent, [])
    assert ok_b is False
    assert "percussion" in (reason_b or "").lower() or "brass" in (reason_b or "").lower()

    # 7. Tampered asset fails checksum validation and falls through / rejects; ineligible asset never selected
    assert "mus_ineligible_strings" != item.selected_asset_id
    # Tamper mus_dark_drone on disk and verify resolver does not select the tampered file
    tampered_file = lib_dir / "music" / "mus_dark_drone.wav"
    tampered_file.write_bytes(tampered_file.read_bytes() + b"\x00\x01")
    tampered_plan = resolver.resolve_plan(eff, global_constraints=g_cons, force_refresh=True)
    assert tampered_plan.items[0].selected_asset_id != "mus_dark_drone"


# ---------------------------------------------------------------------------
# 3. Neglected Planning Advisory, Canonical Outcome Codes & Strict Remux Guard
# ---------------------------------------------------------------------------


def test_neglected_planning_advisory_outcome_codes_and_strict_remux_guard(tmp_path: Path):
    # A. All 7 canonical AudioOutcomeCode classifications
    assert classify_audio_mix_outcome(status="mixed", planned_count=3, resolved_count=3, mixed_count=3, omitted_count=0)[0] == "mixed_soundtrack"
    assert classify_audio_mix_outcome(status="mixed", planned_count=3, resolved_count=2, mixed_count=2, omitted_count=1, omitted_reason_codes=["unresolved_in_plan"])[0] == "partial_audio_resolution"
    assert classify_audio_mix_outcome(status="intentionally_silent", planned_count=1, resolved_count=0, mixed_count=0, omitted_count=1, omitted_reason_codes=["intentionally_silent"])[0] == "intentional_narration_only"
    assert classify_audio_mix_outcome(status="narration_only", planned_count=0, resolved_count=0, mixed_count=0, omitted_count=0)[0] == "no_audio_plan"
    assert classify_audio_mix_outcome(status="narration_only", planned_count=1, resolved_count=0, mixed_count=0, omitted_count=1, omitted_reason_codes=["unresolved_in_plan"])[0] == "unresolved_requested_audio"
    assert classify_audio_mix_outcome(status="narration_only", planned_count=2, resolved_count=2, mixed_count=0, omitted_count=2, omitted_reason_codes=["phrase_occurrence_not_found"])[0] == "timeline_or_processing_omitted"
    assert classify_audio_mix_outcome(status="fallback_narration_only", planned_count=2, resolved_count=2, mixed_count=0, fallback_used=True, fallback_reason="ffmpeg boom")[0] == "mixing_failure_fallback"

    # C. Explicit audio regeneration (strict_optional_audio=True) MUST fail and preserve media when planned audio resolved 0 assets
    narr = _write_tone_wav(tmp_path / "narr.wav", duration=2.0, freq=200.0, amp=0.18)
    src_mp4 = tmp_path / "src.mp4"
    img_p = tmp_path / "frame.png"
    Image.new("RGB", (320, 240), (20, 40, 80)).save(img_p)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-loop", "1", "-i", str(img_p), "-i", str(narr),
            "-t", "2.0", "-r", "15", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", "-shortest",
            str(src_mp4),
        ],
        check=True,
    )
    scenes = [SceneTimingInterval(scene_index=1, start_time=0.0, end_time=2.0)]
    beats = [BeatTimingInterval(beat_id="b1", scene_index=1, order=1, start_time=0.0, end_time=2.0)]
    descs = [{
        "scene_index": 1, "beat_id": "b1", "order": 1,
        "image_file": "frame.png", "image_sha256": compute_file_checksum(img_p),
        "shot_type": "medium", "focal_point": "center",
        "motion": {"movement": "static", "intensity": "subtle"},
        "start_frame": 0, "frames": 30,
    }]
    ids = compute_visual_render_identities(
        visual_style_id="stylized_2d_narrative", visual_style_snapshot_hash="snap",
        target_width=320, target_height=240, target_fps=15, motion_scale=0.8,
        beat_visual_descriptors=descs,
        narration_rel_path="narr.wav", narration_file_sha256=compute_file_checksum(narr),
        narration_duration_seconds=2.0, alignment_hash=None,
        scene_intervals=scenes, beat_intervals=beats,
        total_frames=30, expected_video_duration_seconds=2.0,
    )
    prov = build_render_visual_provenance(
        mp4_path=src_mp4, identities=ids, scene_intervals=scenes, beat_intervals=beats,
        target_fps=15, expected_video_duration_seconds=2.0,
    )
    elig = evaluate_audio_remux_eligibility(
        previous_render_output={"render": {"visual_provenance": prov}},
        previous_subtitles_output=None,
        current_identities=ids, current_alignment_hash=None, storage_root=tmp_path,
    )

    # Unresolved plan under strict_optional_audio=True MUST raise and NOT write output
    cat, _ = _build_diverse_synthetic_catalog(tmp_path / "strict_cat")
    unresolved_plan = AudioResolver(cat).resolve_plan([
        AudioIntention(
            intention_id="mus_impossible",
            asset_type="music",
            description="Upbeat tropical ukulele jazz party groove.",
            identity_tags=["ukulele", "jazz", "tropical"],
            moods=["upbeat", "party"],
            energy="high",
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
        )
    ])
    assert len(unresolved_plan.resolved_items) == 0

    svc = AudioRemuxService(catalog=cat)
    out_should_not_exist = tmp_path / "should_fail.mp4"
    with pytest.raises(RuntimeError, match="resolved to an eligible local asset"):
        svc.remux_audio_only(
            eligibility=elig,
            resolved_audio_plan=unresolved_plan,
            audio_plan_identity_hash="unres",
            narration_wav_path=narr,
            narration_duration_seconds=2.0,
            alignment=None,
            output_uncaptioned_path=out_should_not_exist,
            output_captioned_path=None,
            strict_optional_audio=True,
        )
    assert not out_should_not_exist.exists()

    # Intentional silence plan under strict_optional_audio=True STILL succeeds cleanly!
    silent_plan = AudioResolver(cat).resolve_plan([
        AudioIntention(
            intention_id="sil_1",
            asset_type="music",
            description="Intentional silence.",
            anchor=AudioTimingAnchor(kind="entire_video"),
            playback=AudioPlaybackIntent(behavior="silence"),
        )
    ])
    out_silent = tmp_path / "silent_ok.mp4"
    res_sil = svc.remux_audio_only(
        eligibility=elig,
        resolved_audio_plan=silent_plan,
        audio_plan_identity_hash="sil",
        narration_wav_path=narr,
        narration_duration_seconds=2.0,
        alignment=None,
        output_uncaptioned_path=out_silent,
        output_captioned_path=None,
        strict_optional_audio=True,
    )
    assert out_silent.is_file()
    assert res_sil.audio_mix_telemetry["status"] == "intentionally_silent"
    assert res_sil.audio_mix_telemetry["outcome_code"] == "intentional_narration_only"


# ---------------------------------------------------------------------------
# 4. End-to-End Production-Shape FFmpeg Regression (No Pre-Resolved Plan Injection!)
# ---------------------------------------------------------------------------


def test_end_to_end_production_shape_audio_mixing_and_waveform_residual(tmp_path: Path, monkeypatch):
    """Drives Video Bible -> Storyboard (mocked LLM) -> AudioResolver -> Render -> Subtitles.

    Verifies:
    - Music (promoted from verbose Video Bible prose), ambience, and SFX all resolve cleanly.
    - AudioTimelineResolver -> AudioProcessor -> AudioMixer execute inside generate_render_step.
    - Final captioned & uncaptioned MP4s carry bit-identical AAC streams and synchronized durations.
    - Signal-level waveform residual during narration pauses proves genuine mixed soundtrack
      (NOT narration-only AAC noise).
    - Intentionally silent and unresolved fixtures produce distinct canonical outcome codes.
    """
    from app.config import settings as app_settings

    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    cat, _ = _build_diverse_synthetic_catalog(tmp_path)

    monkeypatch.setattr(app_settings, "storage_dir", str(storage_dir))
    monkeypatch.setattr(app_settings, "audio_library_dir", str(cat.library_dir))
    monkeypatch.setattr(app_settings, "render_width", 360)
    monkeypatch.setattr(app_settings, "render_height", 640)
    monkeypatch.setattr(app_settings, "render_fps", 15)

    # Patch AudioResolver default catalog inside storyboard generation to use isolated catalog
    import app.steps.storyboard as sb_mod
    monkeypatch.setattr(sb_mod, "AudioResolver", lambda *a, **kw: AudioResolver(catalog=cat))

    video_id = uuid.uuid4()
    preset = get_style_by_id("stylized_2d_narrative")
    narration = "Ice gripped the wooden hull tightly. Then the strained timbers began to creak."
    vb_dict = {
        "bible_id": "vb_endurance_e2e",
        "topic_summary": "Endurance trapped in Antarctic ice",
        "audio_direction": _endurance_audio_direction(),
    }

    # Stage 1 visual LLM + Stage 2 canonical dedicated AI audio planner (NO music intention,
    # so Endurance Video Bible prose music_cues MUST promote and resolve cleanly!)
    sb_llm_out = StoryboardLLMOutput(
        subject_anchor="A wooden expedition ship gripped by sea ice.",
        environment_anchor="Vast Antarctic pack ice.",
        scenes=[
            SceneInput(
                index=1,
                narration="Ice gripped the wooden hull tightly.",
                visual_intent="establishing",
                visual_purpose="Establish trapped ship",
                environment="Antarctic pack ice",
                visual_beats=[
                    VisualBeat(
                        id="beat_1_1",
                        order=1,
                        narration_text="Ice gripped the wooden hull tightly.",
                        visual_description="Wooden ship held fast in converging polar sea ice.",
                        visual_intent="establishing",
                        visual_purpose="Show ship trapped in ice",
                        shot_type="wide",
                        camera_angle="eye-level",
                        focal_point="Wooden hull in sea ice",
                        visual_technique="cinematic_illustration",
                        motion=BeatMotionPlan(movement="push_in", intensity="subtle", focal_x=0.5, focal_y=0.42),
                    )
                ],
            ),
            SceneInput(
                index=2,
                narration="Then the strained timbers began to creak.",
                visual_intent="action_event",
                visual_purpose="Show hull strain",
                environment="Antarctic pack ice",
                visual_beats=[
                    VisualBeat(
                        id="beat_2_1",
                        order=1,
                        narration_text="Then the strained timbers began to creak.",
                        visual_description="Close view of heavy dark timbers flexing under pressure.",
                        visual_intent="action_event",
                        visual_purpose="Show timber strain",
                        shot_type="close-up",
                        camera_angle="low-angle",
                        focal_point="Strained wooden timbers",
                        visual_technique="physical_close_up",
                        motion=BeatMotionPlan(movement="static", intensity="subtle", focal_x=0.5, focal_y=0.42),
                    )
                ],
            ),
        ],
    )
    audio_plan_out = AudioPlanningLLMOutput(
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
                allow_creative_substitution=False,
                context_constraints=["historical_1915_to_1916", "no_modern_traffic"],
            ),
            AudioIntention(
                intention_id="sfx_hull_creak_s2",
                asset_type="sfx",
                description="Heavy wooden hull timber creaking under ice pressure.",
                identity_tags=["wood", "creak", "timber"],
                events=["wood_creak"],
                anchor=AudioTimingAnchor(kind="scene_start", scene_index=2),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
                prominence="moderate",
                allow_creative_substitution=False,
                context_constraints=["historical_1915_to_1916"],
            ),
        ],
    )

    mock_llm = MagicMock()
    mock_llm.provider_name = "mock_e2e"
    mock_llm.model = "mock-storyboard-e2e"

    def _dispatch_structured(*, prompt, response_model, task="storyboard", **kwargs):
        out_val = audio_plan_out if response_model is AudioPlanningLLMOutput else sb_llm_out
        return LLMResult(
            output=out_val,
            provider="mock_e2e",
            model="mock-storyboard-e2e",
            input_tokens=500,
            output_tokens=300,
            latency_seconds=0.1,
            task=task,
        )

    mock_llm.generate_structured.side_effect = _dispatch_structured
    import app.steps.storyboard as sb_mod
    monkeypatch.setattr(sb_mod, "get_llm", lambda task="storyboard": mock_llm)

    video = SimpleNamespace(
        id=video_id,
        topic="The Ship That Was Crushed by Ice",
        description="Endurance expedition",
        channel=SimpleNamespace(name="History", niche="history", settings={"voice": "am_adam", "voice_speed": 0.94}),
        visual_style_id=preset.id,
        visual_style_version=preset.version,
        visual_style_snapshot=preset.model_dump(),
        duration_mode="manual",
        target_duration=30,
        output_path=None,
        steps=[],
    )
    sb_step = SimpleNamespace(name="storyboard", user_prompt=None, output=None, status="running")

    # Stage 1: Generate storyboard -> Stage 2 canonical AI audio planner -> AudioResolver
    sb_output = generate_storyboard_step(
        video=video,
        prev={
            "creative_direction": {"creative_direction": {"resolved_target_duration": 30}},
            "script": {"script": {"narration": narration}},
            "video_bible": {"video_bible": vb_dict},
        },
        step=sb_step,
        audio_catalog=cat,
    )
    sb_inner = sb_output["storyboard"]
    plan = ResolvedAudioPlan.model_validate(sb_inner["resolved_audio_plan"])
    resolved_map = {it.intention.intention_id: it.selected_asset_id for it in plan.items}
    assert resolved_map == {
        "music_entire_video": "mus_dark_drone",
        "amb_polar_wind_all": "amb_polar_wind",
        "sfx_hull_creak_s2": "sfx_wood_creak",
    }

    # Stage 2: Prepare synthetic images + continuous narration WAV with explicit silent pauses!
    vid_dir = storage_dir / str(video_id)
    (vid_dir / "images").mkdir(parents=True, exist_ok=True)
    (vid_dir / "audio").mkdir(parents=True, exist_ok=True)
    img1 = vid_dir / "images" / "beat_1_1.png"
    img2 = vid_dir / "images" / "beat_2_1.png"
    Image.new("RGB", (360, 640), (30, 50, 75)).save(img1)
    Image.new("RGB", (360, 640), (50, 40, 35)).save(img2)

    # 4.0s narration with explicit silent pauses at [0.0, 0.8s] and [1.8, 2.5s] and [3.4, 4.0s]
    narr_wav = _write_tone_wav(
        vid_dir / "audio" / "narration_e2e.wav",
        duration=4.0,
        freq=210.0,
        amp=0.22,
        sr=24000,
        channels=1,
        silence_windows=[(0.0, 0.8), (1.8, 2.5), (3.4, 4.0)],
    )
    narr_rel = f"{video_id}/audio/narration_e2e.wav"
    narr_hash = compute_file_checksum(narr_wav)

    # Build real-shape cached alignment JSON
    words_s1 = [
        WordTimestamp(text="Ice", start=0.80, end=0.95),
        WordTimestamp(text="gripped", start=0.95, end=1.15),
        WordTimestamp(text="the", start=1.15, end=1.25),
        WordTimestamp(text="wooden", start=1.25, end=1.45),
        WordTimestamp(text="hull", start=1.45, end=1.60),
        WordTimestamp(text="tightly.", start=1.60, end=1.80),
    ]
    words_s2 = [
        WordTimestamp(text="Then", start=2.50, end=2.65),
        WordTimestamp(text="the", start=2.65, end=2.75),
        WordTimestamp(text="strained", start=2.75, end=2.95),
        WordTimestamp(text="timbers", start=2.95, end=3.10),
        WordTimestamp(text="began", start=3.10, end=3.22),
        WordTimestamp(text="to", start=3.22, end=3.28),
        WordTimestamp(text="creak.", start=3.28, end=3.40),
    ]
    align_res = SubtitleResult(
        segments=[
            SubtitleSegment(index=1, start=0.80, end=1.80, text="Ice gripped the wooden hull tightly.", words=words_s1),
            SubtitleSegment(index=2, start=2.50, end=3.40, text="Then the strained timbers began to creak.", words=words_s2),
        ],
        total_words=13,
        total_duration_seconds=4.0,
        timing_source="forced_alignment",
        provider="mock_aligner",
        model="mock-v1",
    )

    images_out = {
        "images": {
            "items": [
                {"index": 1, "beat_id": "beat_1_1", "order": 1, "status": "ok", "file": f"{video_id}/images/beat_1_1.png"},
                {"index": 2, "beat_id": "beat_2_1", "order": 1, "status": "ok", "file": f"{video_id}/images/beat_2_1.png"},
            ],
            "complete": True,
        }
    }
    voiceover_out = {
        "voiceover": {
            "continuous": True,
            "audio_file": narr_rel,
            "audio_hash": narr_hash,
            "narration_script": narration,
            "total_duration_seconds": 4.0,
            "timing_type": "aligned",
            "items": [
                {
                    "index": 1, "status": "ok", "narration": "Ice gripped the wooden hull tightly.",
                    "start_time": 0.0, "end_time": 2.0, "duration_seconds": 2.0, "timing_type": "aligned",
                    "visual_beats": [{"id": "beat_1_1", "order": 1, "start_time": 0.0, "end_time": 2.0, "duration_seconds": 2.0, "timing_type": "aligned"}],
                },
                {
                    "index": 2, "status": "ok", "narration": "Then the strained timbers began to creak.",
                    "start_time": 2.0, "end_time": 4.0, "duration_seconds": 2.0, "timing_type": "aligned",
                    "visual_beats": [{"id": "beat_2_1", "order": 1, "start_time": 2.0, "end_time": 4.0, "duration_seconds": 2.0, "timing_type": "aligned"}],
                },
            ],
        }
    }

    mock_sub_provider = MagicMock()
    mock_sub_provider.provider_name = "mock_aligner"
    mock_sub_provider.model = "mock-v1"
    mock_sub_provider.generate.return_value = align_res

    import app.steps.render as render_mod
    monkeypatch.setattr(render_mod, "get_subtitle_provider", lambda: mock_sub_provider)

    # Stage 3: Execute production `generate_render_step` (runs Timeline -> Processor -> Mixer -> FFmpeg mux!)
    render_step = SimpleNamespace(name="render", user_prompt=None, output=None, status="running")
    render_out = generate_render_step(
        video=video,
        prev={
            "storyboard": sb_output,
            "images": images_out,
            "voiceover": voiceover_out,
        },
        step=render_step,
        audio_catalog=cat,
    )
    amix = render_out["render"]["audio_mix"]
    assert amix["status"] == "mixed"
    assert amix["outcome_code"] == "mixed_soundtrack"
    assert amix["planned_count"] == 3
    assert amix["resolved_count"] == 3
    assert amix["processed_count"] == 3
    assert amix["mixed_count"] == 3
    assert amix["fallback_used"] is False
    assert amix["executed_timeline"]["mixed_count"] == 3
    assert amix["executed_timeline"]["outcome_code"] == "mixed_soundtrack"

    uncap_mp4 = (storage_dir / render_out["render"]["video_path"]).resolve()
    assert uncap_mp4.is_file()
    video.output_path = str(uncap_mp4)

    # Stage 4: Execute production `generate_subtitles_step` (burns ASS + copies AAC via `-c:a copy`)
    sub_step = SimpleNamespace(name="subtitles", user_prompt=None, output=None, status="running")
    sub_out = generate_subtitles_step(
        video=video,
        prev={"render": render_out, "voiceover": voiceover_out},
        step=sub_step,
        subtitle_provider=mock_sub_provider,
        subtitle_style="clean_cinematic",
    )
    cap_mp4 = (storage_dir / sub_out["subtitles"]["captioned_video_path"]).resolve()
    assert cap_mp4.is_file()

    # Stage 5: Stream hash & signal-level waveform residual verification (NOT loudness alone!)
    uncap_a_hash = compute_encoded_stream_hash(uncap_mp4, stream_kind="audio")
    cap_a_hash = compute_encoded_stream_hash(cap_mp4, stream_kind="audio")
    assert uncap_a_hash == cap_a_hash

    narr_pcm = _decode_f32_stereo_44k(narr_wav)
    cap_pcm = _decode_f32_stereo_44k(cap_mp4)
    assert abs(len(cap_pcm) / 44100.0 - 4.0) < 0.08

    # Check mid-track narration pause [1.85s .. 2.45s] where narration is 100% digital silence!
    p_start = int(1.85 * 44100)
    p_end = int(2.45 * 44100)
    narr_pause_rms = _rms_db(narr_pcm[p_start:p_end, 0])
    cap_pause_rms = _rms_db(cap_pcm[p_start:p_end, 0])
    assert narr_pause_rms < -100.0  # Original narration is silent during pause
    assert cap_pause_rms > -48.0    # Final captioned soundtrack has genuine mixed music+ambience+SFX!

    # Gain-adjusted full-track residual against narration WAV must be substantial (far above -55 dB AAC noise)
    n_min = min(len(narr_pcm), len(cap_pcm))
    w_m = narr_pcm[:n_min, 0].astype(np.float64)
    c_m = cap_pcm[:n_min, 0].astype(np.float64)
    gain = float(np.dot(w_m, c_m) / (np.dot(w_m, w_m) + 1e-12))
    resid_rms = _rms_db(c_m - gain * w_m)
    assert resid_rms > -45.0

    # Stage 6: Verify distinct canonical outcomes for unresolved vs intentionally silent renders
    sb_unresolved = {
        "storyboard": {
            **sb_inner,
            "resolved_audio_plan": AudioResolver(cat).resolve_plan([
                AudioIntention(
                    intention_id="mus_missing",
                    asset_type="music",
                    description="Upbeat tropical ukulele jazz party.",
                    identity_tags=["ukulele", "jazz", "tropical"],
                    moods=["upbeat", "party"],
                    energy="high",
                    anchor=AudioTimingAnchor(kind="entire_video"),
                    playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor"),
                )
            ]).model_dump(mode="json"),
        }
    }
    unres_render = generate_render_step(
        video=SimpleNamespace(**{**video.__dict__, "id": uuid.uuid4(), "output_path": None}),
        prev={"storyboard": sb_unresolved, "images": images_out, "voiceover": voiceover_out},
        step=SimpleNamespace(name="render", user_prompt=None, output=None, status="running"),
        audio_catalog=cat,
    )
    assert unres_render["render"]["audio_mix"]["status"] == "narration_only"
    assert unres_render["render"]["audio_mix"]["outcome_code"] == "unresolved_requested_audio"
    assert unres_render["render"]["audio_mix"]["executed_timeline"]["outcome_code"] == "unresolved_requested_audio"

    sb_silent = {
        "storyboard": {
            **sb_inner,
            "resolved_audio_plan": AudioResolver(cat).resolve_plan([
                AudioIntention(
                    intention_id="sil_all",
                    asset_type="music",
                    description="Intentional silence.",
                    anchor=AudioTimingAnchor(kind="entire_video"),
                    playback=AudioPlaybackIntent(behavior="silence"),
                )
            ]).model_dump(mode="json"),
        }
    }
    sil_render = generate_render_step(
        video=SimpleNamespace(**{**video.__dict__, "id": uuid.uuid4(), "output_path": None}),
        prev={"storyboard": sb_silent, "images": images_out, "voiceover": voiceover_out},
        step=SimpleNamespace(name="render", user_prompt=None, output=None, status="running"),
        audio_catalog=cat,
    )
    assert sil_render["render"]["audio_mix"]["status"] == "intentionally_silent"
    assert sil_render["render"]["audio_mix"]["outcome_code"] == "intentional_narration_only"
    assert sil_render["render"]["audio_mix"]["executed_timeline"]["outcome_code"] == "intentional_narration_only"
