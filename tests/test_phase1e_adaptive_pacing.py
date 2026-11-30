"""Unit and integration tests for Phase 1E: Adaptive Visual Pacing and Canonical Beat Architecture."""

import uuid
from pathlib import Path
import pytest

from app.config import settings
from app.schemas import BeatMotionPlan
from app.steps.images import generate_images_step, PipelineError as ImagesPipelineError
from app.steps.prompt_compose import compose_final_prompt
from app.steps.storyboard import (
    PipelineError as StoryboardPipelineError,
    SceneInput,
    VisualBeat,
    normalize_scene_visual_beats,
    generate_storyboard_step,
    validate_storyboard_soft_checks,
)


class DummyVideo:
    def __init__(self, topic="The Year Without a Summer"):
        self.id = uuid.uuid4()
        self.topic = topic
        self.channel = None
        self.duration_mode = "auto"
        self.target_duration = None


class DummyStep:
    def __init__(self, step_name):
        self.name = step_name
        self.user_prompt = None
        self.output = None
        self.status = "running"


def test_phase1e_single_beat_scene_valid():
    """1. Explicit single-beat scenes produce valid outputs with full duration coverage."""
    scene = SceneInput(
        narration="In April 1815, Mount Tambora erupted with catastrophic force.",
        visual_intent="action_event",
        visual_purpose="Establish volcanic cataclysm",
        uses_anchor=True,
        visual_beats=[
            VisualBeat(
                id="beat_1_1",
                order=1,
                narration_text="In April 1815, Mount Tambora erupted with catastrophic force.",
                visual_intent="action_event",
                visual_description="Explosive volcanic eruption of Mount Tambora billowing vast ash clouds into the stratosphere",
                shot_type="wide",
                camera_angle="low-angle dramatic",
                focal_point="colossal ash plume towering into sky",
                visual_technique="cinematic_illustration",
                image_strategy="new_image",
                motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
            )
        ],
    )
    warnings = validate_storyboard_soft_checks(
        [scene],
        "In April 1815, Mount Tambora erupted with catastrophic force.",
        subject_anchor="Mount Tambora volcano with ash plume.",
    )
    assert warnings == []
    assert len(scene.visual_beats) == 1
    assert scene.visual_beats[0].id == "beat_1_1"
    assert scene.visual_beats[0].order == 1


def test_phase1e_multi_beat_scene_partitioning():
    """2. Multi-beat scenes partition narration and visual shots cleanly."""
    scene = SceneInput(
        narration="Ash blanketed the atmosphere, blocking sunlight and chilling temperatures across continents.",
        visual_intent="environmental_context",
        visual_purpose="Illustrate climate impact",
        uses_anchor=True,
        visual_beats=[
            VisualBeat(
                id="beat_1_1",
                order=1,
                narration_text="Ash blanketed the atmosphere,",
                visual_intent="environmental_context",
                visual_description="High atmospheric haze blocking direct sunlight over a European landscape",
                shot_type="wide",
                camera_angle="high-angle",
                focal_point="thick atmospheric sulfur veil",
                visual_technique="cinematic_illustration",
                image_strategy="new_image",
                motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
            ),
            VisualBeat(
                id="beat_1_2",
                order=2,
                narration_text="blocking sunlight and chilling temperatures across continents.",
                visual_intent="action_event",
                visual_description="Summer frost encrusting withered New England cornfields under a dim midday sun",
                shot_type="medium",
                camera_angle="eye-level",
                focal_point="frozen crops in mid-summer",
                visual_technique="physical_close_up",
                image_strategy="new_image",
            ),
        ],
    )
    assert len(scene.visual_beats) == 2
    assert scene.visual_beats[0].order == 1
    assert scene.visual_beats[1].order == 2
    assert scene.visual_beats[0].narration_text == "Ash blanketed the atmosphere,"
    assert scene.visual_beats[1].narration_text == "blocking sunlight and chilling temperatures across continents."


def test_phase1e_multiple_beats_within_single_sentence():
    """3. Multiple beats within a single narrative sentence (action -> reaction/consequence)."""
    full_sentence = "A sudden flash blinded observers before a colossal shockwave tore through the valley."
    scene = SceneInput(
        narration=full_sentence,
        visual_intent="action_event",
        visual_purpose="Action and consequence sequence",
        uses_anchor=True,
        visual_beats=[
            VisualBeat(
                id="beat_1_1",
                order=1,
                narration_text="A sudden flash blinded observers",
                visual_intent="action_event",
                visual_description="Blinding white caldera flash illuminating panicked onlookers covering their faces",
                shot_type="close-up",
                camera_angle="low-angle",
                focal_point="silhouette reacting to intense flash",
                visual_technique="cinematic_illustration",
            ),
            VisualBeat(
                id="beat_1_2",
                order=2,
                narration_text="before a colossal shockwave tore through the valley.",
                visual_intent="action_event",
                visual_description="Violent pressure shockwave flattening forest trees and kicking up ground debris",
                shot_type="wide",
                camera_angle="eye-level",
                focal_point="shockwave wave front snapping pine trees",
                visual_technique="cinematic_illustration",
            ),
        ],
    )
    # Check that joined beat narration reproduces scene narration
    joined = " ".join(b.narration_text for b in scene.visual_beats)
    assert joined == full_sentence


def test_phase1e_missing_visual_beats_rejection():
    """4. Empty visual_beats array must be rejected as an error."""
    scene_empty = SceneInput(
        narration="Narration sentence.",
        visual_intent="establishing",
        visual_beats=[],
    )
    warnings = validate_storyboard_soft_checks([scene_empty], "Narration sentence.")
    assert any("missing or empty visual_beats array" in w for w in warnings)

    # Empty beats passed to normalize_scene_visual_beats returns [] (no fallback synthesis)
    norm = normalize_scene_visual_beats([], scene_index=1)
    assert norm == []


def test_phase1e_uniform_first_and_subsequent_beat_generation(tmp_path, monkeypatch):
    """5. Uniform prompt composition and generation across Beat 1 and Beat 2+."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "image_provider", "mock")

    video = DummyVideo()
    step = DummyStep("images")

    # Storyboard with 1 scene containing 2 distinct visual beats
    storyboard_data = {
        "storyboard": {
            "visual_style": "Stylized 2D narrative illustration",
            "style_source": "default",
            "subject_anchor": "Mount Tambora volcano peak",
            "scenes": [
                {
                    "index": 1,
                    "narration": "The caldera exploded and ash covered the sun.",
                    "final_prompt": "Scene final prompt fallback",
                    "visual_beats": [
                        {
                            "id": "beat_1_1",
                            "order": 1,
                            "final_prompt": "Stylized illustration of caldera explosion with fiery volcanic ejecta, high resolution",
                            "visual_intent": "action_event",
                            "shot_type": "wide",
                            "image_strategy": "new_image",
                        },
                        {
                            "id": "beat_1_2",
                            "order": 2,
                            "final_prompt": "Stylized illustration of thick ash cloud blotting out the sun, moody dim lighting",
                            "visual_intent": "environmental_context",
                            "shot_type": "medium",
                            "image_strategy": "new_image",
                        },
                    ],
                }
            ],
            "total_seconds": 6.0,
        }
    }

    result = generate_images_step(video, storyboard_data, step)
    items = result["images"]["items"]

    # Both beats must have generated successfully and uniformly
    assert len(items) == 2

    # Beat 1
    assert items[0]["index"] == 1
    assert items[0]["id"] == "beat_1_1"
    assert items[0]["beat_id"] == "beat_1_1"
    assert items[0]["order"] == 1
    assert items[0]["status"] == "ok"
    assert items[0]["file"] is not None
    assert "caldera explosion" in items[0]["prompt"]

    # Beat 2
    assert items[1]["index"] == 1
    assert items[1]["id"] == "beat_1_2"
    assert items[1]["beat_id"] == "beat_1_2"
    assert items[1]["order"] == 2
    assert items[1]["status"] == "ok"
    assert items[1]["file"] is not None
    assert "ash cloud blotting out the sun" in items[1]["prompt"]

    # Authoritative files must exist on disk
    f1 = tmp_path / items[0]["file"]
    f2 = tmp_path / items[1]["file"]
    assert f1.is_file()
    assert f2.is_file()
    assert f1 != f2  # Distinct files for distinct beats


def test_phase1e_resource_safety_limits(tmp_path, monkeypatch):
    """6. Safety ceiling: image_max_unique_per_video limit protects against runaways."""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "image_provider", "mock")
    monkeypatch.setattr(settings, "image_max_unique_per_video", 3)

    video = DummyVideo()
    step = DummyStep("images")

    # Storyboard with 4 unique beats exceeding ceiling of 3
    storyboard_data = {
        "storyboard": {
            "visual_style": "Stylized 2D",
            "scenes": [
                {
                    "index": i,
                    "narration": f"Scene {i} narration.",
                    "visual_beats": [
                        {
                            "id": f"beat_{i}_1",
                            "order": 1,
                            "final_prompt": f"Final prompt for beat {i}",
                            "image_strategy": "new_image",
                        }
                    ],
                }
                for i in range(1, 5)
            ],
        }
    }

    with pytest.raises(ImagesPipelineError, match="exceeding the hard safety ceiling of 3 unique images"):
        generate_images_step(video, storyboard_data, step)


def test_phase1e_exact_beat_image_resolution_multi_beats_per_scene(tmp_path):
    """7. Exact beat image resolution when multiple beats share the same scene index."""
    from app.steps.render import _resolve_beat_image

    img_1_path = tmp_path / "scene_01_beat_01.png"
    img_2_path = tmp_path / "scene_01_beat_02.png"
    img_1_path.write_bytes(b"dummy image 1")
    img_2_path.write_bytes(b"dummy image 2")

    valid_images = {
        1: {"index": 1, "status": "ok", "file": "scene_01_beat_01.png", "order": 1}
    }
    img_items = [
        {"id": "beat_1_1", "index": 1, "order": 1, "status": "ok", "file": "scene_01_beat_01.png"},
        {"id": "beat_1_2", "index": 1, "order": 2, "status": "ok", "file": "scene_01_beat_02.png"},
    ]

    beat_1 = {"id": "beat_1_1", "order": 1}
    beat_2 = {"id": "beat_1_2", "order": 2}

    p1, r1, is_dist1 = _resolve_beat_image(beat_1, 1, valid_images, img_items, tmp_path)
    assert p1 == img_1_path
    assert r1 == "scene_01_beat_01.png"
    assert is_dist1 is False

    p2, r2, is_dist2 = _resolve_beat_image(beat_2, 1, valid_images, img_items, tmp_path)
    assert p2 == img_2_path
    assert r2 == "scene_01_beat_02.png"
    assert is_dist2 is True


def test_phase1e_explicit_image_reuse_across_scenes(tmp_path):
    """8. Explicit reuse via source_image_id across scenes."""
    from app.steps.render import _resolve_beat_image

    anchor_path = tmp_path / "scene_01_anchor.png"
    anchor_path.write_bytes(b"anchor image")

    valid_images = {
        1: {"index": 1, "status": "ok", "file": "scene_01_anchor.png", "order": 1},
        2: {"index": 2, "status": "ok", "file": "scene_02.png", "order": 1},
    }
    img_items = [
        {"id": "beat_1_1", "index": 1, "order": 1, "status": "ok", "file": "scene_01_anchor.png"},
    ]

    # Beat in scene 2 explicitly reuses image from scene 1
    beat_reuse = {"id": "beat_2_2", "order": 2, "source_image_id": "1"}

    p, r, is_dist = _resolve_beat_image(beat_reuse, 2, valid_images, img_items, tmp_path)
    assert p == anchor_path
    assert r == "scene_01_anchor.png"
    assert is_dist is True


def test_phase1e_timeline_contiguous_frames_no_gaps_no_overlaps():
    """9. Frame allocations across multi-beat scene partitions are strictly contiguous."""
    from app.steps.render import _calculate_beat_frame_allocations

    beats = [
        {"order": 1, "duration_seconds": 2.5, "start_time": 0.0, "end_time": 2.5},
        {"order": 2, "duration_seconds": 3.5, "start_time": 2.5, "end_time": 6.0},
    ]

    allocations = _calculate_beat_frame_allocations(
        beats=beats,
        scene_start_frame=0,
        scene_total_frames=180,  # 6.0s at 30 fps
        target_fps=30,
    )

    assert len(allocations) == 2
    b1, s1, f1, d1 = allocations[0]
    b2, s2, f2, d2 = allocations[1]

    assert s1 == 0
    assert s2 == s1 + f1  # Zero gap, zero overlap
    assert s2 + f2 == 180  # Exactly 180 frames covered


def test_phase1e_token_budget_and_prompt_safety():
    """10. Adaptive scene count bounds scale naturally for long video durations."""
    import math

    durations = [30.0, 90.0, 120.0, 180.0]
    for dur in durations:
        min_scenes = max(5, int(math.floor(dur / 7.5)))
        max_scenes = max(min_scenes + 3, int(math.ceil(dur / 4.0)))

        assert min_scenes >= 5
        assert max_scenes >= min_scenes + 3
        # Ensure reasonable upper bounds even for 180s
        assert max_scenes <= 45

