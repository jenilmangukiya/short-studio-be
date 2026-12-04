"""Unit tests for the real storyboard step (network-free)."""

import json
import re
import uuid
import pytest

from app.config import settings
from app.schemas import BeatMotionPlan
from app.pipeline import h_images, h_voiceover
from app.steps.prompt_compose import (
    COMPOSITION_RULES,
    MAX_FINAL_PROMPT_LENGTH,
    compose_final_prompt,
    recompute_final_prompts,
)
from app.steps.storyboard import (
    ALLOWED_SHOT_TYPES,
    ALLOWED_VISUAL_INTENTS,
    DEFAULT_MOCK_SUBJECT_ANCHOR,
    FORBIDDEN_PROMPT_WORDS,
    FORBIDDEN_WORDS_REGEX,
    PipelineError,
    SceneInput,
    VisualBeat,
    StoryboardLLMOutput,
    WORDS_PER_SECOND,
    build_storyboard_prompt,
    find_first_difference,
    generate_storyboard_step,
    load_default_visual_style,
    load_prompt_template,
    normalize_for_comparison,
    split_script_for_mock,
    validate_storyboard_soft_checks,
)


def _make_sample_script_dict(
    hook="Have a look at airplane windows.",
    narration=None,
) -> dict:
    """Helper to build a valid script output dictionary."""
    if narration is None:
        narration = (
            f"{hook} Air travelers often notice a tiny hole in the passenger window. "
            "This small bleed hole balances the immense pressure difference between the pressurized cabin "
            "and the thin outside atmosphere. Aircraft windows consist of three separate acrylic panes. "
            "The outer pane bears the primary pressure load, while the inner pane prevents passengers "
            "from scratching the crucial middle layer. The bleed hole allows moisture to escape, preventing "
            "frost from obstructing the view. Without this simple engineering detail, windows could fail "
            "or fog completely. Aircraft designers solved a massive cabin pressure challenge with a miniature opening. "
            "Every commercial jet flying at high altitude relies on these tiny ports for passenger safety and "
            "clear visibility throughout the entire flight."
        )

    return {
        "title": "Why Airplane Windows Have Tiny Holes",
        "hook": hook,
        "narration": narration,
        "angle": "why it's designed this way",
        "claims_to_verify": [
            "Airplane windows have three acrylic panes.",
            "The bleed hole balances cabin pressure.",
        ],
        "hashtags": ["#aviation", "#engineering", "#facts"],
    }


def _make_valid_scenes(script_narration: str, count: int = 8) -> list[SceneInput]:
    """Helper to generate `count` valid scenes splitting the script narration."""
    words = script_narration.split()
    n = len(words)
    chunk_size = max(1, n // count)
    boundaries = [0]
    dangling = frozenset({
        "and", "or", "but", "so", "because", "of", "to", "in", "for",
        "with", "from", "at", "by", "that", "which", "a", "an", "the",
    })

    for i in range(1, count):
        target = i * chunk_size
        if target < n:
            w = words[target - 1].strip(",.;:!?").lower()
            if w in dangling and target + 1 < n:
                target += 1
        boundaries.append(target)
    boundaries.append(n)

    scenes: list[SceneInput] = []
    for i in range(count):
        chunk_words = words[boundaries[i]:boundaries[i + 1]]
        shot_type = ALLOWED_SHOT_TYPES[i % len(ALLOWED_SHOT_TYPES)]
        visual_intent = ALLOWED_VISUAL_INTENTS[i % len(ALLOWED_VISUAL_INTENTS)]
        prompt_desc = f"A mechanical component for scene {i+1} illustrating operation"
        scenes.append(
            SceneInput(
                narration=" ".join(chunk_words),
                visual_intent=visual_intent,
                uses_anchor=(i + 1) not in (2, 5),
                visual_beats=[
                    VisualBeat(
                        id=f"beat_{i+1}_1",
                        order=1,
                        visual_intent=visual_intent,
                        visual_description=prompt_desc,
                        shot_type=shot_type,
                        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
                    )
                ],
            )
        )
    return scenes


# ==============================================================================
# 1. Soft-Check Validator Tests
# ==============================================================================

def test_validator_passes_on_compliant_storyboard():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=9)
    warnings = validate_storyboard_soft_checks(
        scenes,
        script["narration"],
        subject_anchor="A small glossy blue cube with rounded edges.",
        visual_style="Clean 3D render, soft studio lighting",
    )
    assert warnings == []


def test_validator_allows_flexible_scene_counts():
    """Phase 1E: Obsolete 8-12 scene limits removed; flexible scene counts allowed."""
    script = _make_sample_script_dict()
    scenes_5 = _make_valid_scenes(script["narration"], count=5)
    warnings_5 = validate_storyboard_soft_checks(scenes_5, script["narration"])
    assert not any("scene count is 5" in w.lower() for w in warnings_5)

    scenes_14 = _make_valid_scenes(script["narration"], count=14)
    warnings_14 = validate_storyboard_soft_checks(scenes_14, script["narration"])
    assert not any("scene count is 14" in w.lower() for w in warnings_14)


def test_validator_detects_missing_visual_beats():
    """Phase 1E: Every scene must contain an explicit non-empty visual_beats array."""
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    scenes[0].visual_beats = []
    warnings = validate_storyboard_soft_checks(scenes, script["narration"])
    assert any("scene 1 has missing or empty visual_beats array" in w.lower() for w in warnings)


def test_validator_allows_flexible_scene_durations():
    """Phase 1E: Obsolete 2.0-7.0s scene duration clamps removed."""
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    # Scene with 2 words -> 0.8s
    scenes[0].narration = "Short text."
    warnings = validate_storyboard_soft_checks(scenes, script["narration"])
    assert not any("duration is 0.8s" in w.lower() for w in warnings)


def test_validator_detects_empty_image_prompt():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    scenes[1].visual_beats[0].visual_description = "   "
    warnings = validate_storyboard_soft_checks(scenes, script["narration"])
    assert any("empty visual_description" in w.lower() or "image prompt is empty" in w.lower() for w in warnings)


def test_validator_detects_image_prompt_too_long():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    scenes[2].visual_beats[0].visual_description = "a" * 505
    warnings = validate_storyboard_soft_checks(scenes, script["narration"])
    assert any("at most 500 chars" in w.lower() for w in warnings)


def test_validator_detects_forbidden_words_whole_word_only():
    # 1. Exact forbidden word triggers warning
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    scenes[0].visual_beats[0].visual_description = "Close-up of window with text visible on surface"
    warnings = validate_storyboard_soft_checks(scenes, script["narration"])
    assert any("contains forbidden whole words" in w.lower() and "text" in w.lower() for w in warnings)

    # 2. Similar words that contain forbidden substring ("textured", "context", "texture") MUST PASS
    scenes[0].visual_beats[0].visual_description = "Close-up of textured metal surface in realistic context with smooth texture"
    warnings_clean = validate_storyboard_soft_checks(scenes, script["narration"])
    assert not any("contains forbidden whole words" in w.lower() for w in warnings_clean)


def test_validator_detects_consecutive_identical_shot_types():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    scenes[1].visual_beats[0].shot_type = scenes[0].visual_beats[0].shot_type  # Consecutive duplicates
    warnings = validate_storyboard_soft_checks(scenes, script["narration"])
    assert any("identical shot type" in w.lower() for w in warnings)


def test_validator_normalizes_quotes_and_whitespace_for_narration_match():
    # Script narration has straight quotes and hyphen
    narration_straight = "Don't ignore the window - it balances cabin pressure."
    script = {"narration": narration_straight}

    # Scenes use curly quotes and em-dash
    scenes = [
        SceneInput(
            narration="Don’t ignore the window—",
            visual_intent="environmental_context",
            uses_anchor=True,
            visual_beats=[
                VisualBeat(
                    order=1,
                    visual_intent="environmental_context",
                    visual_description="A passenger window",
                    shot_type="close-up",
                )
            ],
        ),
        SceneInput(
            narration="it balances cabin pressure.",
            visual_intent="mechanism_explanation",
            uses_anchor=False,
            visual_beats=[
                VisualBeat(
                    order=1,
                    visual_intent="mechanism_explanation",
                    visual_description="Pressure bleed hole",
                    shot_type="macro",
                )
            ],
        ),
    ]
    warnings = validate_storyboard_soft_checks(scenes, narration_straight)
    assert not any("do not reproduce the script narration" in w.lower() for w in warnings)


def test_validator_reports_first_difference_on_narration_mismatch():
    script_narration = "The outer pane bears the primary pressure load."
    scenes = [
        SceneInput(
            narration="The outer pane carries the primary pressure load.",
            visual_intent="detail_focus",
            uses_anchor=True,
            visual_beats=[
                VisualBeat(
                    order=1,
                    visual_intent="detail_focus",
                    visual_description="Acrylic window pane",
                    shot_type="close-up",
                )
            ],
        )
    ]
    warnings = validate_storyboard_soft_checks(scenes, script_narration)
    mismatch_warning = next(w for w in warnings if "do not reproduce" in w.lower())
    assert "Divergence at position" in mismatch_warning
    assert "bears" in mismatch_warning or "carries" in mismatch_warning


# ==============================================================================
# 2. Timing and Duration Computation Tests
# ==============================================================================

def test_est_seconds_computation():
    words_5 = "One two three four five."
    assert round(len(words_5.split()) / WORDS_PER_SECOND, 1) == 2.0

    words_11 = "One two three four five six seven eight nine ten eleven."
    assert round(len(words_11.split()) / WORDS_PER_SECOND, 1) == 4.4


# ==============================================================================
# 3. Visual Style Fallback, Source, and Framing Independence Tests
# ==============================================================================

def test_visual_style_channel_setting(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "llm_provider_storyboard", "mock")

    class DummyChannel:
        settings = {"visual_style": "Vintage claymation, warm tungsten lighting"}

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Airplane windows"
        channel = DummyChannel()
        duration_mode = "manual"
        target_duration = 60

    class DummyStep:
        name = "storyboard"
        user_prompt = None
        output = None

    prev = {"script": {"script": _make_sample_script_dict()}}
    result = generate_storyboard_step(DummyVideo(), prev, DummyStep())

    assert result["storyboard"]["visual_style"] == "Vintage claymation, warm tungsten lighting"
    assert result["storyboard"]["style_source"] == "channel"


def test_visual_style_default_fallback(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "llm_provider_storyboard", "mock")

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Airplane windows"
        channel = None
        duration_mode = "manual"
        target_duration = 60

    class DummyStep:
        name = "storyboard"
        user_prompt = None
        output = None

    prev = {"script": {"script": _make_sample_script_dict()}}
    result = generate_storyboard_step(DummyVideo(), prev, DummyStep())

    default_style = load_default_visual_style()
    assert result["storyboard"]["visual_style"] == default_style
    assert result["storyboard"]["style_source"] == "default"


def test_default_visual_style_does_not_contain_framing_or_aspect_ratio():
    """Verify that default_visual_style owns only the aesthetic and no 9:16 or hero object framing."""
    style_text = load_default_visual_style()
    assert "9:16" not in style_text
    assert "single hero object" not in style_text


# ==============================================================================
# 4. Prompt Assembly Tests (Fresh vs Revision Mode)
# ==============================================================================

def test_build_storyboard_prompt_fresh():
    rules_text, prompt_version = load_prompt_template()
    script = _make_sample_script_dict()
    prompt = build_storyboard_prompt(
        rules_text=rules_text,
        topic="Airplane windows",
        script_data=script,
        visual_style="Clean 3D render",
    )
    assert "## Video Script to Storyboard" in prompt
    assert f"- **Opening Hook**: {script['hook']}" in prompt
    assert "Opening Visual Hook" in prompt
    assert script["narration"] in prompt
    assert "Target Visual Style" in prompt
    assert "REVISION MODE" not in prompt


def test_build_storyboard_prompt_revision_mode():
    rules_text, prompt_version = load_prompt_template()
    script = _make_sample_script_dict()
    prev_sb = {
        "visual_style": "Clean 3D render",
        "subject_anchor": "A titanium window frame.",
        "scenes": [
            {
                "index": 1,
                "image_prompt": "Old prompt",
                "narration": "Some narration",
                "uses_anchor": True,
            }
        ],
    }
    instruction = "Change scene 1 framing to top-down"

    prompt = build_storyboard_prompt(
        rules_text=rules_text,
        topic="Airplane windows",
        script_data=script,
        visual_style="Clean 3D render",
        previous_storyboard=prev_sb,
        revision_instruction=instruction,
    )
    assert "## REVISION MODE" in prompt
    assert instruction in prompt
    assert "Never alter the narration text" in prompt
    assert "Keep subject_anchor and every uses_anchor flag unchanged" in prompt
    assert "Old prompt" in prompt


# ==============================================================================
# 5. Deterministic Mock Splitter Tests
# ==============================================================================

def test_mock_splitter_standard_script():
    script = _make_sample_script_dict()
    scenes, anchor = split_script_for_mock(script["narration"])

    # 1. 8 to 12 scenes produced
    assert 8 <= len(scenes) <= 12

    # 2. Anchor is deterministic placeholder
    assert anchor == DEFAULT_MOCK_SUBJECT_ANCHOR

    # 3. uses_anchor by scene index membership (false for 2 and 5, true for others)
    assert scenes[0].uses_anchor is True   # index 1
    assert scenes[1].uses_anchor is False  # index 2
    assert scenes[2].uses_anchor is True   # index 3
    assert scenes[3].uses_anchor is True   # index 4
    assert scenes[4].uses_anchor is False  # index 5
    if len(scenes) > 5:
        assert scenes[5].uses_anchor is True

    # 4. Re-joining scenes reproduces script narration exactly
    joined = " ".join(s.narration for s in scenes)
    assert normalize_for_comparison(joined) == normalize_for_comparison(script["narration"])

    # 5. Rotating shot types (no neighbouring duplicates)
    for i in range(1, len(scenes)):
        assert scenes[i].visual_beats[0].shot_type != scenes[i - 1].visual_beats[0].shot_type

    # 6. Image prompts are non-empty and have no forbidden whole words
    for s in scenes:
        assert s.visual_beats[0].visual_description
        assert not FORBIDDEN_WORDS_REGEX.findall(s.visual_beats[0].visual_description)


def test_mock_splitter_short_script_does_not_crash():
    # Very short script (~10 words) yielding 2 scenes
    short_text = "Airplane windows have a hole. It balances cabin pressure."
    scenes, anchor = split_script_for_mock(short_text)

    assert len(scenes) == 2
    assert anchor == DEFAULT_MOCK_SUBJECT_ANCHOR
    assert scenes[0].uses_anchor is True   # index 1
    assert scenes[1].uses_anchor is False  # index 2
    joined = " ".join(s.narration for s in scenes)
    assert normalize_for_comparison(joined) == normalize_for_comparison(short_text)


def test_mock_splitter_empty_input():
    assert split_script_for_mock("") == ([], "")
    assert split_script_for_mock("   \n\t  ") == ([], "")


def test_mock_splitter_preserves_natural_boundaries_and_avoids_fragments():
    """Verify that mock splitter avoids splitting short introductory phrases into awkward fragments."""
    script_text = (
        "In fact, airplane windows have tiny holes. "
        "Air travelers often notice a small opening near the bottom of the acrylic pane. "
        "This bleed hole balances the immense pressure difference between the cabin and the atmosphere, "
        "while the outer structural pane holds the primary pressure load. "
        "Without this simple engineering design, passenger windows could crack under extreme forces. "
        "Commercial aircraft rely on this microscopic detail to keep every flight safe."
    )
    scenes, anchor = split_script_for_mock(script_text)

    # 1. Produced multiple valid scenes reproducing narration verbatim
    assert len(scenes) >= 6
    joined = " ".join(s.narration for s in scenes)
    assert normalize_for_comparison(joined) == normalize_for_comparison(script_text)

    # 2. No scene is a tiny fragment (< 4 words)
    for idx, s in enumerate(scenes, 1):
        words = s.narration.split()
        assert len(words) >= 4, f"Scene {idx} has only {len(words)} words: '{s.narration}'"

    # 3. First scene keeps introductory clause intact
    assert scenes[0].narration.startswith("In fact, airplane windows")


def test_validator_detects_awkward_narration_fragments_and_dangling_words():
    """Verify soft-check validator catches awkward 1-2 word fragments and dangling boundary words."""
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)

    # Inject a 2-word fragment into scene 1
    scenes[0].narration = "In fact,"
    # Inject a dangling word into scene 2
    scenes[1].narration = "Aircraft windows consist of"

    warnings = validate_storyboard_soft_checks(scenes, script["narration"])

    # 1. Detects awkward fragment
    assert any("awkward fragment" in w.lower() or "only 2 words" in w.lower() for w in warnings)

    # 2. Detects dangling boundary word
    assert any("dangling word 'of'" in w.lower() for w in warnings)


# ==============================================================================
# 6. Full Pipeline Step Execution with Mock Provider
# ==============================================================================

def test_full_storyboard_step_mock(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "llm_provider_storyboard", "mock")

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Airplane windows"
        channel = None
        duration_mode = "manual"
        target_duration = 60

    class DummyStep:
        name = "storyboard"
        user_prompt = None
        output = None

    script_data = _make_sample_script_dict()
    prev = {"script": {"script": script_data}}

    result = generate_storyboard_step(DummyVideo(), prev, DummyStep())

    assert "storyboard" in result
    assert "warnings" in result
    assert "meta" in result

    sb = result["storyboard"]
    assert "scenes" in sb
    assert "total_seconds" in sb
    assert sb["style_source"] == "default"
    assert sb["subject_anchor"] == DEFAULT_MOCK_SUBJECT_ANCHOR
    assert len(sb["scenes"]) >= 8

    # Each scene has index, est_seconds, uses_anchor, and final_prompt
    for idx, s in enumerate(sb["scenes"], start=1):
        assert s["index"] == idx
        assert s["est_seconds"] > 0
        assert s["shot_type"] in ALLOWED_SHOT_TYPES
        assert "uses_anchor" in s
        assert "final_prompt" in s
        assert s["final_prompt"].startswith(s["image_prompt"])
        assert COMPOSITION_RULES in s["final_prompt"]

        # Check anchor presence aligns with uses_anchor flag
        if s["uses_anchor"]:
            assert DEFAULT_MOCK_SUBJECT_ANCHOR in s["final_prompt"]
        else:
            assert DEFAULT_MOCK_SUBJECT_ANCHOR not in s["final_prompt"]

    meta = result["meta"]
    assert meta["provider"] == "mock"
    assert meta["task"] == "storyboard"
    assert meta["revision"] is False
    assert any(
        tag in meta["prompt_version"]
        for tag in ("storyboard-v9:", "storyboard-v8:", "storyboard-v7:", "storyboard-v6:", "storyboard-v5:", "storyboard-v4:")
    )


def test_full_storyboard_step_revision_mode(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "llm_provider_storyboard", "mock")

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Airplane windows"
        channel = None
        duration_mode = "manual"
        target_duration = 60

    class DummyStep:
        name = "storyboard"
        user_prompt = "Change scene 1 shot type to macro"
        output = {
            "storyboard": {
                "visual_style": "Clean 3D render",
                "subject_anchor": "A custom titanium frame.",
                "scenes": [
                    {
                        "index": 1,
                        "narration": "Have a look at airplane windows.",
                        "image_prompt": "Airplane window",
                        "shot_type": "close-up",
                        "uses_anchor": True,
                        "final_prompt": "Old final prompt",
                        "est_seconds": 2.4,
                    }
                ],
                "total_seconds": 2.4,
            }
        }

    script_data = _make_sample_script_dict()
    prev = {"script": {"script": script_data}}

    result = generate_storyboard_step(DummyVideo(), prev, DummyStep())
    assert result["meta"]["revision"] is True
    # Final prompts recomputed cleanly
    for s in result["storyboard"]["scenes"]:
        assert COMPOSITION_RULES in s["final_prompt"]


def test_missing_script_error():
    class DummyVideo:
        id = uuid.uuid4()
        topic = "Airplane windows"
        channel = None
        duration_mode = "manual"
        target_duration = 60

    class DummyStep:
        name = "storyboard"
        user_prompt = None
        output = None

    with pytest.raises(PipelineError, match="Script step must be completed"):
        generate_storyboard_step(DummyVideo(), {}, DummyStep())

    with pytest.raises(PipelineError, match="Script step must be completed"):
        generate_storyboard_step(DummyVideo(), {"script": {}}, DummyStep())

    with pytest.raises(PipelineError, match="Script step must be completed"):
        generate_storyboard_step(DummyVideo(), {"script": {"script": {}}}, DummyStep())


# ==============================================================================
# 7. Pipeline Downstream Mock Handlers Integration Test
# ==============================================================================

def test_pipeline_downstream_handlers_support_nested_storyboard(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "image_provider", "mock")
    monkeypatch.setattr(settings, "voiceover_provider", "mock")

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Test video"

    prev = {
        "storyboard": {
            "storyboard": {
                "visual_style": "Clean 3D render",
                "style_source": "default",
                "subject_anchor": "A small glossy blue cube.",
                "scenes": [
                    {
                        "index": 1,
                        "narration": "First scene narration.",
                        "image_prompt": "First scene prompt",
                        "shot_type": "close-up",
                        "uses_anchor": True,
                        "final_prompt": "First scene final prompt",
                        "est_seconds": 2.0,
                        "visual_beats": [
                            {
                                "id": "beat_1_1",
                                "order": 1,
                                "final_prompt": "First scene final prompt",
                                "visual_description": "First scene prompt",
                                "shot_type": "close-up",
                                "image_strategy": "new_image",
                            }
                        ],
                    },
                    {
                        "index": 2,
                        "narration": "Second scene narration.",
                        "image_prompt": "Second scene prompt",
                        "shot_type": "macro",
                        "uses_anchor": False,
                        "final_prompt": "Second scene final prompt",
                        "est_seconds": 3.0,
                        "visual_beats": [
                            {
                                "id": "beat_2_1",
                                "order": 1,
                                "final_prompt": "Second scene final prompt",
                                "visual_description": "Second scene prompt",
                                "shot_type": "macro",
                                "image_strategy": "new_image",
                            }
                        ],
                    },
                ],
                "total_seconds": 5.0,
            }
        }
    }

    # h_images extracts scenes and uses final_prompt
    img_result = h_images(DummyVideo(), prev, None)
    assert img_result["mock"] is True
    assert len(img_result["images"]["items"]) == 2
    assert img_result["images"]["items"][0]["index"] == 1

    # Check written file contents
    img_file = tmp_path / img_result["images"]["items"][0]["file"]
    assert img_file.is_file()
    assert img_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert "First scene final prompt" in img_result["images"]["items"][0]["prompt"]

    # h_voiceover extracts total_seconds and writes voice.txt
    vo_result = h_voiceover(DummyVideo(), prev, None)
    assert vo_result["mock"] is True
    assert vo_result["duration_seconds"] > 4.5  # Includes start/end silence (0.75s, 1.0s) and hook pause (0.75s)


def test_backward_compatibility_old_shape_storyboard(tmp_path, monkeypatch):
    """Ensure older storyboards without subject_anchor, uses_anchor, or final_prompt don't crash downstream."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "image_provider", "mock")
    monkeypatch.setattr(settings, "voiceover_provider", "mock")

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Legacy video"

    old_sb_output = {
        "storyboard": {
            "visual_style": "Clean 3D render",
            "style_source": "default",
            # No subject_anchor
            "scenes": [
                {
                    "index": 1,
                    "narration": "Legacy scene narration.",
                    "image_prompt": "Legacy image prompt",
                    "shot_type": "close-up",
                    "est_seconds": 2.0,
                    # No uses_anchor, no final_prompt
                    "visual_beats": [
                        {
                            "id": "beat_1_1",
                            "order": 1,
                            "visual_description": "Legacy image prompt",
                            "image_prompt": "Legacy image prompt",
                            "shot_type": "close-up",
                            "image_strategy": "new_image",
                        }
                    ],
                }
            ],
            "total_seconds": 2.0,
        }
    }

    # Downstream images handler should fall back to image_prompt without crashing
    img_result = h_images(DummyVideo(), prev={"storyboard": old_sb_output}, step=None)
    assert img_result["mock"] is True
    assert len(img_result["images"]["items"]) == 1
    img_file = tmp_path / img_result["images"]["items"][0]["file"]
    assert img_file.is_file()
    assert img_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert "Legacy image prompt" in img_result["images"]["items"][0]["prompt"]

    # Recomputing final prompts on legacy storyboard works gracefully
    updated = recompute_final_prompts(old_sb_output)
    scene_1 = updated["storyboard"]["scenes"][0]
    assert "final_prompt" in scene_1
    assert "Legacy image prompt" in scene_1["final_prompt"]
    assert COMPOSITION_RULES in scene_1["final_prompt"]


# ==============================================================================
# 8. Prompt Composition Unit Tests
# ==============================================================================

def test_compose_final_prompt_with_and_without_anchor():
    anchor = "A sleek titanium window frame with three panes."
    style = "Clean 3D render, soft studio lighting"

    # 1. uses_anchor is True
    scene_with = {
        "image_prompt": "Close-up of airplane passenger window bleed hole",
        "uses_anchor": True,
    }
    p_with = compose_final_prompt(scene_with, subject_anchor=anchor, visual_style=style)
    assert "Close-up of airplane passenger window bleed hole." in p_with
    assert anchor in p_with
    assert style in p_with
    assert COMPOSITION_RULES in p_with

    # 2. uses_anchor is False
    scene_without = {
        "image_prompt": "High altitude clouds floating in the sky",
        "uses_anchor": False,
    }
    p_without = compose_final_prompt(scene_without, subject_anchor=anchor, visual_style=style)
    assert "High altitude clouds floating in the sky." in p_without
    assert anchor not in p_without
    assert style in p_without
    assert COMPOSITION_RULES in p_without


def test_compose_final_prompt_clean_punctuation_joining():
    # Prompt with messy punctuation: trailing dots, trailing comma in style
    scene = {
        "image_prompt": "A macro shot of acrylic pane..",
        "uses_anchor": True,
    }
    anchor = "A small blue cube. "
    style = "Matte 3D materials, studio light, "

    prompt = compose_final_prompt(scene, subject_anchor=anchor, visual_style=style)
    # No duplicate periods
    assert ".." not in prompt
    assert ",." not in prompt
    assert "  " not in prompt
    assert prompt.endswith(".")


def test_recompute_final_prompts_updates_in_place():
    sb = {
        "visual_style": "Minimalist clay",
        "subject_anchor": "A blue rubber ball.",
        "scenes": [
            {
                "index": 1,
                "image_prompt": "Ball bouncing on wooden floor",
                "uses_anchor": True,
                "final_prompt": "Stale prompt",
            },
            {
                "index": 2,
                "image_prompt": "Empty wooden room",
                "uses_anchor": False,
                "final_prompt": "Stale prompt",
            },
        ],
    }

    recompute_final_prompts(sb)
    assert "A blue rubber ball" in sb["scenes"][0]["final_prompt"]
    assert "A blue rubber ball" not in sb["scenes"][1]["final_prompt"]
    assert "Stale prompt" not in sb["scenes"][0]["final_prompt"]


# ==============================================================================
# 9. New Soft Check Validation Tests (Subject Anchor, Uses Anchor, Final Prompt)
# ==============================================================================

def test_validator_detects_empty_subject_anchor():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    warnings = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor="")
    assert any("subject anchor is empty" in w.lower() for w in warnings)


def test_validator_detects_subject_anchor_too_long():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    long_anchor = "A" * 255
    warnings = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor=long_anchor)
    assert any("subject anchor length is 255 chars" in w.lower() for w in warnings)


def test_validator_lenient_sentence_count():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)

    # 1. Decimals (2.5) and abbreviations (approx.) should NOT count as extra sentences
    lenient_anchor = "A 2.5cm cube with approx. 3.0mm rounded corners. It has a glossy blue tint."
    warnings = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor=lenient_anchor)
    assert not any("sentences (target: at most 2 sentences)" in w.lower() for w in warnings)

    # 2. Three real sentences SHOULD trigger a warning
    three_sentences = "This is sentence one. This is sentence two. This is sentence three."
    warnings_3 = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor=three_sentences)
    assert any("has 3 sentences (target: at most 2 sentences)" in w.lower() for w in warnings_3)


def test_validator_detects_subject_anchor_forbidden_words():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    anchor_with_logo = "A small metallic cube with a company logo embossed on top."
    warnings = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor=anchor_with_logo)
    assert any("subject anchor contains forbidden whole words" in w.lower() and "logo" in w.lower() for w in warnings)


def test_validator_detects_no_scene_uses_anchor():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    for s in scenes:
        s.uses_anchor = False
    warnings = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor="A small blue cube.")
    assert any("no scenes have uses_anchor set to true" in w.lower() for w in warnings)


def test_validator_composed_prompt_with_rules_does_not_trigger_forbidden_words():
    """Ensure that composition rules ('no text, no letters, no logos') do NOT trigger forbidden-word warning on final_prompt."""
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    anchor = "A small glossy blue cube with rounded edges."
    style = "Clean 3D render, soft studio lighting"

    warnings = validate_storyboard_soft_checks(
        scenes,
        script["narration"],
        subject_anchor=anchor,
        visual_style=style,
    )
    # Must NOT warn about forbidden words from COMPOSITION_RULES
    assert not any("forbidden whole words" in w.lower() for w in warnings)


def test_validator_detects_final_prompt_too_long():
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)
    # Construct a scene whose composed final_prompt exceeds MAX_FINAL_PROMPT_LENGTH (1500)
    scenes[0].visual_beats[0].visual_description = "A" * 900
    long_anchor = "B" * 350
    long_style = "C" * 350

    warnings = validate_storyboard_soft_checks(
        scenes,
        script["narration"],
        subject_anchor=long_anchor,
        visual_style=long_style,
    )
    assert any("final prompt length is" in w.lower() and f"target: at most {MAX_FINAL_PROMPT_LENGTH} chars" in w.lower() for w in warnings)


# ==============================================================================
# 10. Edge Cases and Retry Flow Tests
# ==============================================================================

def test_validator_detects_zero_scenes():
    warnings = validate_storyboard_soft_checks([], "Some narration")
    assert warnings == ["Storyboard contains zero scenes."]


def test_find_first_difference_edge_branches():
    assert find_first_difference("same text", "same text") == "No difference detected."
    early = find_first_difference("abc", "abcdefgh")
    assert "ends early" in early
    extra = find_first_difference("abcdefgh", "abc")
    assert "extra text" in extra


def test_storyboard_step_retry_on_warning(monkeypatch):
    """Test that a non-mock LLM triggers retry once when checks fail, updating attempts to 2."""
    from app.audio.ai_planner import AudioPlanningLLMOutput
    from app.llm.base import BaseLLM

    visual_call_count = 0
    audio_call_count = 0

    class FakeLLM(BaseLLM):
        @property
        def provider_name(self) -> str:
            return "fake-provider"

        def _execute_text(self, prompt, system_prompt):
            return "dummy", 10, 10, None, "stop"

        def _execute_structured(self, prompt, response_model, system_prompt):
            nonlocal visual_call_count, audio_call_count
            if response_model is AudioPlanningLLMOutput:
                audio_call_count += 1
                return (
                    AudioPlanningLLMOutput(
                        music_decision="omit_music",
                        sound_design_decision="intentional_silence",
                        audio_intentions=[],
                    ),
                    40,
                    20,
                    None,
                    "stop",
                )
            visual_call_count += 1
            script = _make_sample_script_dict()
            if visual_call_count == 1:
                # Attempt 1: 5 scenes (will fail scene count check)
                scenes = _make_valid_scenes(script["narration"], count=5)
            else:
                # Attempt 2: 8 scenes (compliant)
                scenes = _make_valid_scenes(script["narration"], count=8)

            return (
                StoryboardLLMOutput(
                    subject_anchor="A small glossy blue cube with rounded edges.",
                    scenes=scenes,
                ),
                100,
                100,
                10,
                "stop",
            )

    import app.steps.storyboard as sb_module
    monkeypatch.setattr(sb_module, "get_llm", lambda task: FakeLLM(model="fake-model"))

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Test retry"
        channel = None
        duration_mode = "manual"
        target_duration = 60

    class DummyStep:
        name = "storyboard"
        user_prompt = None
        output = None

    script_data = _make_sample_script_dict()
    prev = {"script": {"script": script_data}}

    result = generate_storyboard_step(DummyVideo(), prev, DummyStep())

    assert visual_call_count == 2
    assert audio_call_count == 1
    assert result["meta"]["attempts"] == 2
    assert result["warnings"] == []
    assert len(result["storyboard"]["scenes"]) == 8


def test_revision_mode_runs_narration_checks_and_retries(monkeypatch):
    """Test that revision mode also executes narration validation and the retry path."""
    from app.audio.ai_planner import AudioPlanningLLMOutput
    from app.llm.base import BaseLLM

    visual_call_count = 0
    audio_call_count = 0

    class FakeLLM(BaseLLM):
        @property
        def provider_name(self) -> str:
            return "fake-provider"

        def _execute_text(self, prompt, system_prompt):
            return "dummy", 10, 10, None, "stop"

        def _execute_structured(self, prompt, response_model, system_prompt):
            nonlocal visual_call_count, audio_call_count
            if response_model is AudioPlanningLLMOutput:
                audio_call_count += 1
                return (
                    AudioPlanningLLMOutput(
                        music_decision="omit_music",
                        sound_design_decision="intentional_silence",
                        audio_intentions=[],
                    ),
                    40,
                    20,
                    None,
                    "stop",
                )
            visual_call_count += 1
            script = _make_sample_script_dict()
            if visual_call_count == 1:
                # Attempt 1: revised scenes accidentally altered narration
                scenes = _make_valid_scenes(script["narration"], count=8)
                scenes[0].narration = "Altered narration text here."
            else:
                # Attempt 2: fixed to match original narration
                scenes = _make_valid_scenes(script["narration"], count=8)

            return (
                StoryboardLLMOutput(
                    subject_anchor="A small glossy blue cube with rounded edges.",
                    scenes=scenes,
                ),
                100,
                100,
                None,
                "stop",
            )

    import app.steps.storyboard as sb_module
    monkeypatch.setattr(sb_module, "get_llm", lambda task: FakeLLM(model="fake-model"))

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Test revision retry"
        channel = None
        duration_mode = "manual"
        target_duration = 60

    class DummyStep:
        name = "storyboard"
        user_prompt = "Change visual style to macro"
        output = {
            "storyboard": {
                "visual_style": "Clean 3D render",
                "subject_anchor": "A small glossy blue cube.",
                "scenes": [],
                "total_seconds": 10.0,
            }
        }

    script_data = _make_sample_script_dict()
    prev = {"script": {"script": script_data}}

    result = generate_storyboard_step(DummyVideo(), prev, DummyStep())

    assert visual_call_count == 2
    assert audio_call_count == 1
    assert result["meta"]["attempts"] == 2
    assert result["meta"]["revision"] is True
    assert result["warnings"] == []


# ==============================================================================
# 11. Visual Diversity and Story Progression Tests
# ==============================================================================

def test_validator_detects_consecutive_repetitive_prompts():
    """Verify that validator catches suspiciously repetitive consecutive image prompts."""
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)

    # Make scene 1 and scene 2 describe the exact same physical subject with high keyword overlap
    scenes[0].visual_beats[0].visual_description = "A sleek titanium airplane window with clear acrylic glass panes in daylight"
    scenes[1].visual_beats[0].visual_description = "A sleek titanium airplane window with clear acrylic glass panes in shadows"

    warnings = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor="A small blue cube.")
    assert any(
        "suspiciously repetitive visual subjects" in w.lower()
        and "scenes 1 and 2" in w.lower()
        for w in warnings
    )


def test_validator_detects_consecutive_identical_focal_points():
    """Verify that validator detects consecutive scenes sharing identical focal points."""
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)

    scenes[1].visual_beats[0].focal_point = "commercial airplane window"
    scenes[2].visual_beats[0].focal_point = "commercial airplane window"

    warnings = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor="A small blue cube.")
    assert any(
        "identical visual focal point" in w.lower()
        and "commercial airplane window" in w.lower()
        for w in warnings
    )


def test_validator_detects_insufficient_shot_diversity():
    """Verify that validator flags storyboards that alternate between fewer than 4 shot types."""
    script = _make_sample_script_dict()
    scenes = _make_valid_scenes(script["narration"], count=8)

    # Force only 2 shot types across all 8 scenes
    for i, s in enumerate(scenes):
        s.visual_beats[0].shot_type = "close-up" if i % 2 == 0 else "medium"

    warnings = validate_storyboard_soft_checks(scenes, script["narration"], subject_anchor="A small blue cube.")
    assert any(
        "distinct shot types across 8 scenes" in w.lower()
        and "target: at most 4 distinct" not in w.lower()
        for w in warnings
    )


def test_mock_storyboard_produces_diverse_scenes(monkeypatch):
    """Verify that mock storyboard generation produces story-driven, diverse scenes with zero warnings."""
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "llm_provider_storyboard", "mock")

    class DummyVideo:
        id = uuid.uuid4()
        topic = "Why is there a tiny hole in an airplane window?"
        channel = None
        duration_mode = "manual"
        target_duration = 60

    class DummyStep:
        name = "storyboard"
        user_prompt = None
        output = None

    script_data = _make_sample_script_dict()
    prev = {"script": {"script": script_data}}

    result = generate_storyboard_step(DummyVideo(), prev, DummyStep())

    assert "storyboard" in result
    assert "warnings" in result
    assert not any("suspiciously repetitive" in w.lower() for w in result["warnings"])
    assert not any("identical shot type" in w.lower() for w in result["warnings"])
    assert not any("distinct shot types across" in w.lower() for w in result["warnings"])
    scenes = result["storyboard"]["scenes"]
    assert len(scenes) >= 8

    # Verify visual storytelling fields are present and populated
    shot_types = set()
    visual_purposes = set()
    focal_points = set()

    for s in scenes:
        assert s["visual_purpose"], f"Scene {s['index']} missing visual_purpose"
        assert s["shot_type"] in ALLOWED_SHOT_TYPES
        assert s["camera_angle"], f"Scene {s['index']} missing camera_angle"
        assert s["focal_point"], f"Scene {s['index']} missing focal_point"
        assert s["visual_technique"], f"Scene {s['index']} missing visual_technique"
        shot_types.add(s["shot_type"])
        visual_purposes.add(s["visual_purpose"])
        focal_points.add(s["focal_point"])

    # Across the storyboard, at least 4 distinct shot types must be used
    assert len(shot_types) >= 4, f"Expected >= 4 shot types, got {shot_types}"
    assert len(visual_purposes) >= 4, f"Expected varied visual purposes, got {visual_purposes}"


def test_airplane_window_story_progression():
    """Demonstrate the airplane-window visual storytelling progression and validate it passes soft checks."""
    script_data = _make_sample_script_dict()
    narration_words = script_data["narration"].split()

    # Split narration into 8 slices respecting duration and natural boundaries
    n = len(narration_words)
    chunk_size = max(1, n // 8)
    boundaries = [0]
    dangling = frozenset({
        "and", "or", "but", "so", "because", "of", "to", "in", "for",
        "with", "from", "at", "by", "that", "which", "a", "an", "the",
    })
    for i in range(1, 8):
        target = i * chunk_size
        if target < n:
            w = narration_words[target - 1].strip(",.;:!?").lower()
            if w in dangling and target + 1 < n:
                target += 1
        boundaries.append(target)
    boundaries.append(n)
    chunks = [" ".join(narration_words[boundaries[i]:boundaries[i + 1]]) for i in range(8)]

    # Construct the story-driven storyboard requested for the airplane window topic
    airplane_scenes = [
        SceneInput(
            narration=chunks[0],
            visual_intent="establishing",
            visual_purpose="Establish the subject with wide scale",
            uses_anchor=False,
            visual_beats=[
                VisualBeat(
                    id="beat_1_1",
                    order=1,
                    visual_intent="establishing",
                    visual_description="Wide exterior aerial shot of a commercial passenger airplane soaring smoothly above a sea of clouds under bright daylight",
                    shot_type="aerial",
                    camera_angle="high-angle aerial",
                    focal_point="commercial airliner soaring above clouds",
                    visual_technique="cinematic_illustration",
                    motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
                )
            ],
        ),
        SceneInput(
            narration=chunks[1],
            visual_intent="environmental_context",
            visual_purpose="Direct attention to the passenger window",
            uses_anchor=True,
            visual_beats=[
                VisualBeat(
                    id="beat_2_1",
                    order=1,
                    visual_intent="environmental_context",
                    visual_description="Close-up of the airplane exterior fuselage with several passenger windows visible, one specific window subtly emphasized",
                    shot_type="medium",
                    camera_angle="exterior 45-degree angle",
                    focal_point="highlighted passenger fuselage window",
                    visual_technique="cinematic_illustration",
                    motion=BeatMotionPlan(movement="pull_out", intensity="subtle"),
                )
            ],
        ),
        SceneInput(
            narration=chunks[2],
            visual_intent="detail_focus",
            visual_purpose="Reveal the tiny bleed hole detail",
            uses_anchor=True,
            visual_beats=[
                VisualBeat(
                    id="beat_3_1",
                    order=1,
                    visual_intent="detail_focus",
                    visual_description="Extreme macro close-up of the actual small circular bleed hole near the bottom of the passenger window acrylic pane",
                    shot_type="macro",
                    camera_angle="extreme close-up 90-degree",
                    focal_point="miniature bleed hole near bottom of acrylic pane",
                    visual_technique="physical_close_up",
                    motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
                )
            ],
        ),
        SceneInput(
            narration=chunks[3],
            visual_intent="human_experience",
            visual_purpose="Show the perspective from inside cabin",
            uses_anchor=False,
            visual_beats=[
                VisualBeat(
                    id="beat_4_1",
                    order=1,
                    visual_intent="human_experience",
                    visual_description="Interior passenger perspective looking toward the airplane window frame, showing cabin seating bezel and outside blue sky",
                    shot_type="interior",
                    camera_angle="passenger-perspective eye-level",
                    focal_point="cabin window frame and outside sky",
                    visual_technique="cinematic_illustration",
                    motion=BeatMotionPlan(movement="pan_left", intensity="subtle"),
                )
            ],
        ),
        SceneInput(
            narration=chunks[4],
            visual_intent="mechanism_explanation",
            visual_purpose="Explain window construction and 3-pane assembly",
            uses_anchor=False,
            visual_beats=[
                VisualBeat(
                    id="beat_5_1",
                    order=1,
                    visual_intent="mechanism_explanation",
                    visual_description="Exploded technical cutaway diagram of a passenger window assembly showing outer pane, middle pane with bleed hole, and inner pane",
                    shot_type="cutaway",
                    camera_angle="isometric technical cutaway",
                    focal_point="three separate acrylic window panes in exploded view",
                    visual_technique="cutaway",
                    motion=BeatMotionPlan(movement="static", intensity="subtle"),
                )
            ],
        ),
        SceneInput(
            narration=chunks[5],
            visual_intent="mechanism_explanation",
            visual_purpose="Explain airflow and pressure equalization mechanism",
            uses_anchor=False,
            visual_beats=[
                VisualBeat(
                    id="beat_6_1",
                    order=1,
                    visual_intent="mechanism_explanation",
                    visual_description="Simplified cross-section diagram showing pressure equalization between pressurized cabin and outside atmosphere through the hole",
                    shot_type="diagram",
                    camera_angle="side cross-section schematic",
                    focal_point="airflow pressure balance arrows through bleed hole",
                    visual_technique="diagram",
                    motion=BeatMotionPlan(movement="static", intensity="subtle"),
                )
            ],
        ),
        SceneInput(
            narration=chunks[6],
            visual_intent="action_event",
            visual_purpose="Demonstrate moisture and frost prevention proof",
            uses_anchor=True,
            visual_beats=[
                VisualBeat(
                    id="beat_7_1",
                    order=1,
                    visual_intent="action_event",
                    visual_description="Close-up of the crystal-clear acrylic window pane free of fog or frost despite freezing high-altitude conditions outside",
                    shot_type="close-up",
                    camera_angle="low-angle close-up",
                    focal_point="crystal-clear frost-free window pane",
                    visual_technique="cinematic_illustration",
                    motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
                )
            ],
        ),
        SceneInput(
            narration=chunks[7],
            visual_intent="narrative_resolution",
            visual_purpose="Finish with a memorable visual conclusion",
            uses_anchor=False,
            visual_beats=[
                VisualBeat(
                    id="beat_8_1",
                    order=1,
                    visual_intent="narrative_resolution",
                    visual_description="Cinematic wide shot of the passenger airplane cruising gracefully above clouds during a dramatic golden sunset",
                    shot_type="wide",
                    camera_angle="wide cinematic horizon",
                    focal_point="passenger aircraft flying into golden sunset",
                    visual_technique="cinematic_illustration",
                    motion=BeatMotionPlan(movement="pull_out", intensity="subtle"),
                )
            ],
        ),
    ]

    subject_anchor = "A commercial passenger airliner window with rounded frame and triple-pane acrylic glass."
    visual_style = "Clean cinematic lighting, crisp details, photorealistic aviation photography"

    warnings = validate_storyboard_soft_checks(
        airplane_scenes,
        script_data["narration"],
        subject_anchor=subject_anchor,
        visual_style=visual_style,
    )

    # 1. Zero soft-check or diversity warnings
    assert [w for w in warnings if not w.startswith("[Advisory]")] == []

    # 2. Check shot variety: 7 distinct shot types across 8 scenes
    shot_types = {s.visual_beats[0].shot_type for s in airplane_scenes}
    assert len(shot_types) >= 6
    assert "aerial" in shot_types
    assert "macro" in shot_types
    assert "cutaway" in shot_types
    assert "interior" in shot_types
    assert "diagram" in shot_types

    # 3. Check final prompt composition for distinct beats
    final_prompts = [
        compose_final_prompt(s, subject_anchor=subject_anchor, visual_style=visual_style)
        for s in airplane_scenes
    ]

    # Scene 1: Aerial exterior shot does NOT force subject anchor
    assert "Wide exterior aerial shot" in final_prompts[0]
    assert subject_anchor not in final_prompts[0]

    # Scene 3: Macro shot focuses on the tiny bleed hole and includes anchor
    assert "Extreme macro close-up" in final_prompts[2]
    assert subject_anchor in final_prompts[2]

    # Scene 5: Technical cutaway diagram explains 3-layer assembly without forcing anchor
    assert "Exploded technical cutaway diagram" in final_prompts[4]
    assert subject_anchor not in final_prompts[4]

    # All final prompts satisfy COMPOSITION_RULES and length bounds
    for p in final_prompts:
        assert COMPOSITION_RULES in p
        assert len(p) <= MAX_FINAL_PROMPT_LENGTH


def test_split_script_for_mock_flows_long_sentence_across_scenes():
    """Verify an 8-sentence script containing a 22-word multi-clause sentence splits cleanly across scenes."""
    narration = (
        "Why do people yawn when someone else yawns? "
        "Seeing a friend yawn can make your own jaw stretch within seconds. "
        "Many people blame low oxygen, but breathing extra oxygen does not stop the reflex at all. "
        "Instead, your brain automatically mirrors the facial actions of people nearby, while empathy networks light up to keep the group in sync. "
        "This automatic mirroring builds quiet social connection across the group. "
        "Even dogs can catch a yawn from the person sitting beside them. "
        "People who feel closer to each other catch yawns much faster than strangers do. "
        "Next time you catch a yawn, remember your brain is quietly syncing with the room."
    )
    scenes, anchor = split_script_for_mock(narration)
    assert 8 <= len(scenes) <= 12
    # Every scene should be within the 5-17 word (2.0-7.0s) window
    for s in scenes:
        wc = len(s.narration.split())
        assert 4 <= wc <= 17
    warnings = validate_storyboard_soft_checks(
        scenes,
        narration,
        subject_anchor=anchor,
        visual_style="Clean 3D render",
    )
    assert [w for w in warnings if not w.startswith("[Advisory]")] == []


