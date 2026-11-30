"""Unit tests for VisualBeat Crop Engine and Canonical Beat Motion Resolution."""

from pathlib import Path
import pytest

from app.animation.crop import (
    TARGET_ASPECT_RATIO,
    CropRegion,
    calculate_portrait_crop,
)
from app.animation.planner import resolve_beat_motion_plan
from app.animation.types import DEFAULT_SUBJECT_Y, SUBTITLE_SAFETY_MAX_Y, AnimationPlan
from app.schemas import BeatMotionPlan
from app.steps.storyboard import VisualBeat


# ===========================================================================
# 1. calculate_portrait_crop Tests
# ===========================================================================


def test_calculate_portrait_crop_standard_2_3():
    """Verify 9:16 portrait crop calculation inside common 1024x1536 (2:3) image."""
    crop = calculate_portrait_crop(
        source_width=1024,
        source_height=1536,
        focal_x=0.5,
        focal_y=DEFAULT_SUBJECT_Y,
        scale_factor=1.0,
    )
    # Target 9:16 aspect ratio: 864 / 1536 = 0.5625
    assert crop.pixel_width == 864
    assert crop.pixel_height == 1536
    assert abs(crop.aspect_ratio - TARGET_ASPECT_RATIO) < 0.005

    # Coordinates strictly within bounds
    assert 0 <= crop.pixel_x <= 1024 - crop.pixel_width
    assert 0 <= crop.pixel_y <= 1536 - crop.pixel_height
    assert 0.0 <= crop.x_min < crop.x_max <= 1.0
    assert 0.0 <= crop.y_min < crop.y_max <= 1.0

    # Even pixel dimensions
    assert crop.pixel_width % 2 == 0
    assert crop.pixel_height % 2 == 0


def test_calculate_portrait_crop_native_9_16():
    """Verify crop calculation on native 1080x1920 (9:16) image returns full frame at scale 1.0."""
    crop = calculate_portrait_crop(
        source_width=1080,
        source_height=1920,
        focal_x=0.5,
        focal_y=0.5,
        scale_factor=1.0,
    )
    assert crop.pixel_width == 1080
    assert crop.pixel_height == 1920
    assert crop.pixel_x == 0
    assert crop.pixel_y == 0
    assert crop.x_min == 0.0
    assert crop.x_max == 1.0
    assert crop.y_min == 0.0
    assert crop.y_max == 1.0


def test_calculate_portrait_crop_square_image():
    """Verify 9:16 portrait crop calculation inside a 1024x1024 square image."""
    crop = calculate_portrait_crop(
        source_width=1024,
        source_height=1024,
        focal_x=0.5,
        focal_y=0.5,
        scale_factor=1.0,
    )
    # 1024 * (9/16) = 576
    assert crop.pixel_width == 576
    assert crop.pixel_height == 1024
    assert crop.aspect_ratio == 0.5625
    assert crop.pixel_x == (1024 - 576) // 2  # 224
    assert crop.pixel_y == 0


def test_calculate_portrait_crop_narrow_tall_image():
    """Verify 9:16 portrait crop on image narrower than 9:16 (e.g. 720x1440)."""
    crop = calculate_portrait_crop(
        source_width=720,
        source_height=1440,
        focal_x=0.5,
        focal_y=0.5,
        scale_factor=1.0,
    )
    assert crop.pixel_width == 720
    # 720 / (9/16) = 1280
    assert crop.pixel_height == 1280
    assert abs(crop.aspect_ratio - TARGET_ASPECT_RATIO) < 0.005
    assert 0 <= crop.pixel_y <= 1440 - 1280


def test_calculate_portrait_crop_extreme_focal_points_never_exceed_bounds():
    """Verify extreme focal anchors (corners) never produce negative or out-of-bounds crops."""
    # Top-left corner
    crop_tl = calculate_portrait_crop(1024, 1536, focal_x=0.0, focal_y=0.0, scale_factor=1.2)
    assert crop_tl.pixel_x == 0
    assert crop_tl.pixel_y == 0
    assert crop_tl.pixel_x + crop_tl.pixel_width <= 1024
    assert crop_tl.pixel_y + crop_tl.pixel_height <= 1536

    # Bottom-right corner
    crop_br = calculate_portrait_crop(1024, 1536, focal_x=1.0, focal_y=1.0, scale_factor=1.2)
    assert crop_br.pixel_x + crop_br.pixel_width == 1024
    assert crop_br.pixel_y + crop_br.pixel_height == 1536
    assert crop_br.pixel_x >= 0
    assert crop_br.pixel_y >= 0


def test_calculate_portrait_crop_zoom_scaling():
    """Verify zoom scaling factor proportionally tightens crop window."""
    crop_1x = calculate_portrait_crop(1024, 1536, scale_factor=1.0)
    crop_1_5x = calculate_portrait_crop(1024, 1536, scale_factor=1.5)

    assert crop_1_5x.pixel_width < crop_1x.pixel_width
    assert crop_1_5x.pixel_height < crop_1x.pixel_height
    # Aspect ratio remains 9:16
    assert abs(crop_1_5x.aspect_ratio - TARGET_ASPECT_RATIO) < 0.005


def test_calculate_portrait_crop_invalid_dimensions():
    """Verify invalid source dimensions raise ValueError."""
    with pytest.raises(ValueError):
        calculate_portrait_crop(0, 1536)
    with pytest.raises(ValueError):
        calculate_portrait_crop(1024, -10)


def test_crop_region_dict_roundtrip():
    """Verify CropRegion serialization and deserialization."""
    crop = calculate_portrait_crop(1024, 1536, scale_factor=1.25)
    data = crop.to_dict()
    assert isinstance(data, dict)
    restored = CropRegion.from_dict(data)
    assert restored.pixel_x == crop.pixel_x
    assert restored.pixel_y == crop.pixel_y
    assert restored.pixel_width == crop.pixel_width
    assert restored.pixel_height == crop.pixel_height
    assert restored.scale_factor == crop.scale_factor


# ===========================================================================
# 2. Canonical Beat Motion Resolution Tests
# ===========================================================================


def test_resolve_beat_motion_plan_with_portrait_crop():
    """Verify beat motion plan coordinates map consistently within portrait crop bounds."""
    crop = calculate_portrait_crop(1024, 1536, focal_x=0.5, focal_y=0.42, scale_factor=1.0)
    motion = BeatMotionPlan(
        movement="push_in",
        intensity="subtle",
        focal_x=0.5,
        focal_y=0.42,
    )
    plan = resolve_beat_motion_plan(motion=motion, duration_seconds=3.0)
    assert plan.animation_type == "push_in"
    assert plan.start_scale == 1.00
    assert plan.end_scale == 1.05
    assert plan.focal_x == 0.5
    assert plan.focal_y == 0.42
    assert 0 <= crop.pixel_x <= 1024 - crop.pixel_width


def test_resolve_beat_motion_plan_all_canonical_movements():
    """Verify all 8 canonical movements resolve properly for visual beats."""
    movements = ["push_in", "pull_out", "pan_left", "pan_right", "pan_up", "pan_down", "drift", "static"]
    for mov in movements:
        motion = BeatMotionPlan(movement=mov, intensity="moderate")
        plan = resolve_beat_motion_plan(motion=motion, duration_seconds=2.0)
        assert plan.animation_type == mov
        assert plan.duration_seconds == 2.0


def test_resolve_beat_motion_plan_subtitle_safety_clamp():
    """Verify vertical anchor preserves intentional framing within safe bounds [0.05, 0.95]."""
    motion = BeatMotionPlan(
        movement="push_in",
        intensity="subtle",
        focal_x=0.5,
        focal_y=0.90,  # Below subtitle safety line
    )
    plan = resolve_beat_motion_plan(motion=motion, duration_seconds=2.5)
    assert plan.focal_y == 0.90
    assert plan.start_y == 0.90
    assert plan.end_y == 0.90


def test_resolve_beat_motion_plan_intensity_levels():
    """Verify subtle, moderate, and dramatic zoom deltas."""
    subtle = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
        duration_seconds=2.0,
    )
    moderate = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="moderate"),
        duration_seconds=2.0,
    )
    dramatic = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="dramatic"),
        duration_seconds=2.0,
    )

    assert subtle.end_scale == 1.05
    assert moderate.end_scale == 1.07
    assert dramatic.end_scale == 1.12
    assert subtle.end_scale < moderate.end_scale < dramatic.end_scale


def test_resolve_beat_motion_plan_pan_overscan():
    """Verify horizontal and vertical pans ensure overscan scaling >= 1.05."""
    for mov in ["pan_left", "pan_right", "pan_up", "pan_down"]:
        plan = resolve_beat_motion_plan(
            motion=BeatMotionPlan(movement=mov, intensity="subtle"),
            duration_seconds=3.0,
        )
        assert plan.start_scale >= 1.05
        assert plan.end_scale >= 1.05


def test_resolve_beat_motion_plan_static_hold():
    """Verify static hold movement locks scales and positions."""
    plan = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="static", intensity="subtle"),
        duration_seconds=4.0,
    )
    assert plan.animation_type == "static"
    assert plan.start_scale == 1.00
    assert plan.end_scale == 1.00
    assert plan.start_x == plan.end_x == plan.focal_x
    assert plan.start_y == plan.end_y == plan.focal_y
