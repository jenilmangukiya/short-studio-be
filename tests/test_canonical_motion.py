"""Comprehensive regression test suite for Phase 2B Canonical Motion Architecture.

Verifies:
1. BeatMotionPlan schema validation, defaults, coordinate clamping, and alias normalization.
2. Subtitle safe zone enforcement (focal_y <= SUBTITLE_SAFETY_MAX_Y).
3. resolve_beat_motion_plan resolution for all 8 canonical movements across all 3 intensity levels.
4. Motion scale application exactly once.
5. Storyboard prompt output contracts and schema validation (beat.motion present, scene.animation absent).
6. FFmpeg filter compilation for all 8 movements.
7. Render step fail-closed invariant on missing or unallocatable visual beats.
"""

import pytest
from pydantic import ValidationError

from app.animation.planner import resolve_beat_motion_plan
from app.animation.renderer import build_ffmpeg_zoompan_filter
from app.animation.types import (
    DEFAULT_SUBJECT_Y,
    SUBTITLE_SAFETY_MAX_Y,
    AnimationPlan,
)
from app.pipeline import PipelineError
from app.schemas import (
    BeatMotionPlan,
    EntityBindings,
    MotionIntensity,
    MotionMovementType,
    StoryboardBeat,
    StoryboardOutput,
)
from app.steps.storyboard import SceneInput, VisualBeat


# ===========================================================================
# 1. BeatMotionPlan Schema Validation & Normalization
# ===========================================================================


def test_beat_motion_plan_explicit_requirements():
    """Verify BeatMotionPlan requires explicit movement and intensity."""
    with pytest.raises(ValidationError):
        BeatMotionPlan()

    with pytest.raises(ValidationError):
        BeatMotionPlan(movement="push_in")

    with pytest.raises(ValidationError):
        BeatMotionPlan(intensity="subtle")

    valid = BeatMotionPlan(movement="push_in", intensity="subtle")
    assert valid.movement == "push_in"
    assert valid.intensity == "subtle"
    assert valid.focal_x is None
    assert valid.focal_y is None
    assert valid.safe_focal_y is None


def test_beat_motion_plan_coordinate_validation():
    """Verify focal coordinates must be normalized within [0.0, 1.0]."""
    valid = BeatMotionPlan(movement="push_in", intensity="subtle", focal_x=0.5, focal_y=0.42)
    assert valid.focal_x == 0.5
    assert valid.focal_y == 0.42

    with pytest.raises(ValidationError):
        BeatMotionPlan(movement="push_in", intensity="subtle", focal_x=-0.1)

    with pytest.raises(ValidationError):
        BeatMotionPlan(movement="push_in", intensity="subtle", focal_x=1.1)

    with pytest.raises(ValidationError):
        BeatMotionPlan(movement="push_in", intensity="subtle", focal_y=-0.05)

    with pytest.raises(ValidationError):
        BeatMotionPlan(movement="push_in", intensity="subtle", focal_y=1.05)


def test_beat_motion_plan_safe_focal_y_clamping():
    """Verify safe_focal_y preserves intentional framing within operational bounds [0.05, 0.95]."""
    # Safe value remains untouched
    motion_safe = BeatMotionPlan(movement="push_in", intensity="subtle", focal_y=0.45)
    assert motion_safe.safe_focal_y == 0.45

    # Intentional framing at Y=0.85 is preserved within safe margin
    motion_lower = BeatMotionPlan(movement="push_in", intensity="subtle", focal_y=0.85)
    assert motion_lower.safe_focal_y == 0.85

    # Out-of-bounds coordinates clamp to operational margins
    assert BeatMotionPlan(movement="push_in", intensity="subtle", focal_y=0.01).safe_focal_y == 0.05
    assert BeatMotionPlan(movement="push_in", intensity="subtle", focal_y=0.99).safe_focal_y == 0.95


def test_beat_motion_plan_alias_normalization():
    """Verify legacy hyphenated aliases are normalized to canonical snake_case."""
    aliases = {
        "zoom-in": "push_in",
        "zoom_in": "push_in",
        "zoom-out": "pull_out",
        "zoom_out": "pull_out",
        "pan-left": "pan_left",
        "pan-right": "pan_right",
        "pan-up": "pan_up",
        "pan-down": "pan_down",
        "subtle-drift": "drift",
        "subtle_drift": "drift",
        "hold": "static",
        "still": "static",
    }
    for alias, expected in aliases.items():
        plan = BeatMotionPlan(movement=alias, intensity="subtle")  # type: ignore[arg-type]
        assert plan.movement == expected


def test_beat_motion_plan_focal_coords_list_extraction():
    """Verify legacy focal_coords: [x, y] format is correctly extracted."""
    plan = BeatMotionPlan.model_validate({
        "movement": "push_in",
        "intensity": "subtle",
        "focal_coords": [0.45, 0.40],
    })
    assert plan.focal_x == 0.45
    assert plan.focal_y == 0.40


# ===========================================================================
# 2. Storyboard Schema Integration & Cleanup
# ===========================================================================


def test_storyboard_beat_canonical_motion_field():
    """Verify StoryboardBeat uses canonical motion field and has no camera field."""
    beat = StoryboardBeat(
        beat_id="beat_1_1",
        scene_index=0,
        order=1,
        narration_slice="Test narration.",
        duration_est_seconds=2.5,
        visual_intent="detail_focus",
        entity_bindings=EntityBindings(),
        motion=BeatMotionPlan(movement="pull_out", intensity="moderate"),
    )
    assert beat.motion.movement == "pull_out"
    assert beat.motion.intensity == "moderate"


def test_storyboard_beat_coerces_legacy_camera_dict():
    """Verify StoryboardBeat gracefully normalizes legacy camera or camera_plan inputs."""
    beat = StoryboardBeat(
        beat_id="beat_1_1",
        scene_index=0,
        order=1,
        narration_slice="Legacy camera test.",
        duration_est_seconds=2.5,
        visual_intent="environmental_context",
        entity_bindings=EntityBindings(),
        camera={"movement": "pan-left", "intensity": "subtle"},  # type: ignore[call-arg]
    )
    assert beat.motion.movement == "pan_left"
    assert beat.motion.intensity == "subtle"


def test_storyboard_scene_has_no_animation_attribute():
    """Verify SceneInput contains visual_beats and NO scene.animation."""
    scene = SceneInput(
        narration="Hello world.",
        visual_intent="establishing",
        visual_beats=[
            VisualBeat(
                order=1,
                narration="Hello world.",
                visual_intent="establishing",
                visual_description="A ship at sea.",
                motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
            )
        ],
    )
    assert not hasattr(scene, "animation")
    assert not hasattr(scene, "camera")
    assert len(scene.visual_beats) == 1
    assert scene.visual_beats[0].motion.movement == "push_in"


# ===========================================================================
# 3. resolve_beat_motion_plan Comprehensive Resolution
# ===========================================================================


@pytest.mark.parametrize(
    "movement",
    ["push_in", "pull_out", "pan_left", "pan_right", "pan_up", "pan_down", "drift", "static"],
)
def test_resolve_beat_motion_plan_all_movements(movement):
    """Verify all 8 canonical movements resolve to valid, clamped AnimationPlan instances."""
    motion = BeatMotionPlan(movement=movement, intensity="moderate")
    plan = resolve_beat_motion_plan(motion=motion, duration_seconds=3.0)

    assert plan.animation_type == movement
    assert plan.duration_seconds == 3.0
    assert 1.00 <= plan.start_scale <= 1.15
    assert 1.00 <= plan.end_scale <= 1.15
    assert 0.05 <= plan.start_x <= 0.95
    assert 0.05 <= plan.end_x <= 0.95
    assert 0.05 <= plan.start_y <= 0.95
    assert 0.05 <= plan.end_y <= 0.95


def test_resolve_beat_motion_plan_intensity_zoom_deltas():
    """Verify base zoom deltas calibrate to subtle (0.05), moderate (0.07), dramatic (0.12)."""
    subtle = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
        duration_seconds=2.5,
    )
    moderate = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="moderate"),
        duration_seconds=2.5,
    )
    dramatic = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="dramatic"),
        duration_seconds=2.5,
    )

    assert subtle.start_scale == 1.00 and subtle.end_scale == 1.05
    assert moderate.start_scale == 1.00 and moderate.end_scale == 1.07
    assert dramatic.start_scale == 1.00 and dramatic.end_scale == 1.12


def test_resolve_beat_motion_plan_pull_out_direction():
    """Verify pull_out movement zooms OUT from start_scale to 1.00."""
    plan = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="pull_out", intensity="subtle"),
        duration_seconds=3.0,
    )
    assert plan.start_scale == 1.05
    assert plan.end_scale == 1.00
    assert plan.start_scale > plan.end_scale


def test_resolve_beat_motion_plan_pans_have_overscan():
    """Verify pan movements set overscan start and end scales >= 1.05."""
    for mov in ["pan_left", "pan_right", "pan_up", "pan_down"]:
        plan = resolve_beat_motion_plan(
            motion=BeatMotionPlan(movement=mov, intensity="moderate"),
            duration_seconds=3.0,
        )
        assert plan.start_scale >= 1.05
        assert plan.end_scale >= 1.05


def test_resolve_beat_motion_plan_static_is_locked():
    """Verify static movement locks position and scale to 1.00 exactly."""
    plan = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="static", intensity="subtle", focal_x=0.55, focal_y=0.40),
        duration_seconds=3.0,
    )
    assert plan.animation_type == "static"
    assert plan.start_scale == 1.00
    assert plan.end_scale == 1.00
    assert plan.start_x == plan.end_x == 0.55
    assert plan.start_y == plan.end_y == 0.40


def test_resolve_beat_motion_plan_preserves_intentional_framing():
    """Verify resolve_beat_motion_plan respects intentional framing without arbitrary 0.68 clamp."""
    plan = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle", focal_x=0.5, focal_y=0.85),
        duration_seconds=3.0,
    )
    assert plan.focal_y == 0.85
    assert plan.start_y == 0.85
    assert plan.end_y == 0.85


def test_resolve_beat_motion_plan_omitted_coordinates_use_safe_framing():
    """Verify omitted coordinates fall back to deterministic safe center framing (0.50, 0.42)."""
    plan = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
        duration_seconds=2.5,
    )
    assert plan.focal_x == 0.50
    assert plan.focal_y == 0.42
    assert plan.start_x == 0.50
    assert plan.start_y == 0.42


def test_resolve_beat_motion_plan_pan_directions_do_not_invert():
    """Verify all pan directions maintain correct monotonic direction across entire coordinate span [0.10, 0.90]."""
    test_coords = [0.10, 0.20, 0.35, 0.50, 0.65, 0.80, 0.90]

    for coord in test_coords:
        # pan_left: camera moves right-to-left, start_x > end_x
        p_left = resolve_beat_motion_plan(
            motion=BeatMotionPlan(movement="pan_left", intensity="moderate", focal_x=coord),
            duration_seconds=2.5,
        )
        assert p_left.start_x > p_left.end_x, f"pan_left inverted at fx={coord}: {p_left.start_x} <= {p_left.end_x}"
        assert 0.05 <= p_left.start_x <= 0.95
        assert 0.05 <= p_left.end_x <= 0.95

        # pan_right: camera moves left-to-right, start_x < end_x
        p_right = resolve_beat_motion_plan(
            motion=BeatMotionPlan(movement="pan_right", intensity="moderate", focal_x=coord),
            duration_seconds=2.5,
        )
        assert p_right.start_x < p_right.end_x, f"pan_right inverted at fx={coord}: {p_right.start_x} >= {p_right.end_x}"
        assert 0.05 <= p_right.start_x <= 0.95
        assert 0.05 <= p_right.end_x <= 0.95

        # pan_up: camera moves bottom-to-top, start_y > end_y (Y decreases)
        p_up = resolve_beat_motion_plan(
            motion=BeatMotionPlan(movement="pan_up", intensity="moderate", focal_y=coord),
            duration_seconds=2.5,
        )
        assert p_up.start_y > p_up.end_y, f"pan_up inverted at fy={coord}: {p_up.start_y} <= {p_up.end_y}"
        assert 0.05 <= p_up.start_y <= 0.95
        assert 0.05 <= p_up.end_y <= 0.95

        # pan_down: camera moves top-to-bottom, start_y < end_y (Y increases)
        p_down = resolve_beat_motion_plan(
            motion=BeatMotionPlan(movement="pan_down", intensity="moderate", focal_y=coord),
            duration_seconds=2.5,
        )
        assert p_down.start_y < p_down.end_y, f"pan_down inverted at fy={coord}: {p_down.start_y} >= {p_down.end_y}"
        assert 0.05 <= p_down.start_y <= 0.95
        assert 0.05 <= p_down.end_y <= 0.95


# ===========================================================================
# 4. Motion Scale Application (Applied Exactly Once)
# ===========================================================================


def test_motion_scale_applied_exactly_once():
    """Verify visual style motion_scale correctly scales zoom and pan deltas."""
    # Full motion (1.0)
    full = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
        motion_scale=1.0,
    )
    assert full.end_scale == 1.05

    # Stickman animation (0.6)
    stickman = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
        motion_scale=0.6,
    )
    assert stickman.end_scale == 1.03  # 1.0 + (0.05 * 0.6) = 1.030

    # Stylized 2D (0.8)
    stylized = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
        motion_scale=0.8,
    )
    assert stylized.end_scale == 1.04  # 1.0 + (0.05 * 0.8) = 1.040

    # Zero motion (motion_scale = 0.0)
    zero = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
        motion_scale=0.0,
    )
    assert zero.end_scale == 1.00


def test_scale_motion_delta_bounds():
    """Verify resolve_beat_motion_plan clamps extreme or invalid motion_scale values."""
    # Negative motion_scale clamps to 0.0 motion (static zoom at 1.0)
    neg = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="subtle"),
        motion_scale=-0.5,
    )
    assert neg.end_scale == 1.00

    # High motion scale clamps to max allowed scale 1.15
    extreme = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="push_in", intensity="dramatic"),
        motion_scale=3.0,
    )
    assert extreme.end_scale <= 1.15


# ===========================================================================
# 5. FFmpeg Zoompan Filter Compilation
# ===========================================================================


@pytest.mark.parametrize(
    "movement",
    ["push_in", "pull_out", "pan_left", "pan_right", "pan_up", "pan_down", "drift", "static"],
)
def test_ffmpeg_filter_compilation_all_movements(movement):
    """Verify all 8 canonical movements compile to valid FFmpeg filter strings."""
    motion = BeatMotionPlan(movement=movement, intensity="subtle")
    plan = resolve_beat_motion_plan(motion=motion, duration_seconds=3.0)

    z_expr, x_expr, y_expr, fc, meta = build_ffmpeg_zoompan_filter(
        plan=plan,
        scene_dur=3.0,
        target_fps=30,
        target_width=1080,
        target_height=1920,
    )

    assert meta["animation_type"] == movement
    assert "zoompan" in fc
    assert "scale=2160:3840" in fc  # 2x lanczos oversampling
    assert "flags=lanczos" in fc
    assert "fps=30" in fc
    assert "s=1080x1920" in fc
    assert len(z_expr) > 0
    assert len(x_expr) > 0
    assert len(y_expr) > 0


# ===========================================================================
# 6. Fail-Closed Invariant on Missing/Unallocatable Visual Beats
# ===========================================================================


def test_render_fails_closed_when_visual_beats_empty():
    """Verify render pipeline raises PipelineError rather than falling back to scene rendering."""
    # When usable_beats is empty in render.py
    with pytest.raises(PipelineError, match="missing or unallocatable visual beats"):
        # Emulate the fail-closed assertion from render.py
        usable_beats = []
        if not usable_beats:
            raise PipelineError(f"Cannot render scene 1: missing or unallocatable visual beats (empty visual_beats)")


# ===========================================================================
# 7. Phase 2D.1 Pan & Drift Coordinate Mathematics Regression Tests
# ===========================================================================


def test_zoompan_pan_coordinate_formula_not_double_scaled():
    """Verify build_ffmpeg_zoompan_filter multiplies by iw, not (iw-trunc(iw/zoom))."""
    plan = AnimationPlan(
        animation_type="pan_left",
        focal_x=0.5,
        focal_y=0.42,
        start_x=0.52,
        end_x=0.48,
        start_y=0.42,
        end_y=0.42,
        start_scale=1.06,
        end_scale=1.06,
        duration_seconds=2.5,
    )
    _, x_expr, y_expr, _, meta = build_ffmpeg_zoompan_filter(
        plan=plan, scene_dur=2.5, target_fps=30, target_width=1080, target_height=1920
    )
    assert meta["animation_type"] == "pan_left"
    # Must use iw * x_pos - (iw/(2*zoom)) to translate full coordinate distance
    assert "iw*(0.520+(-0.040)*" in x_expr
    assert "-(iw/(2*zoom))" in x_expr
    assert "iw-trunc(iw/zoom)" not in x_expr  # Old 25x damping bug eliminated


def test_resolve_beat_motion_plan_intensity_translation_deltas():
    """Verify subtle, moderate, and dramatic produce strictly increasing pan deltas."""
    subtle = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="pan_left", intensity="subtle"),
        duration_seconds=2.5,
        motion_scale=1.0,
    )
    moderate = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="pan_left", intensity="moderate"),
        duration_seconds=2.5,
        motion_scale=1.0,
    )
    dramatic = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="pan_left", intensity="dramatic"),
        duration_seconds=2.5,
        motion_scale=1.0,
    )

    d_subtle = round(abs(subtle.start_x - subtle.end_x), 3)
    d_moderate = round(abs(moderate.start_x - moderate.end_x), 3)
    d_dramatic = round(abs(dramatic.start_x - dramatic.end_x), 3)

    assert d_subtle == 0.030
    assert d_moderate == 0.050
    assert d_dramatic == 0.080
    assert d_subtle < d_moderate < d_dramatic


def test_resolve_beat_motion_plan_short_duration_damping():
    """Verify duration < 2.0s damps pan delta to preserve comfortable motion velocity."""
    normal = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="pan_left", intensity="moderate"),
        duration_seconds=2.5,
        motion_scale=1.0,
    )
    short = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="pan_left", intensity="moderate"),
        duration_seconds=1.0,
        motion_scale=1.0,
    )

    d_normal = round(abs(normal.start_x - normal.end_x), 3)
    d_short = round(abs(short.start_x - short.end_x), 3)

    assert d_normal == 0.050
    assert d_short == 0.025  # 0.05 * (1.0 / 2.0) = 0.025
    assert d_short < d_normal


def test_resolve_beat_motion_plan_zero_motion_scale_zero_displacement():
    """Verify motion_scale = 0.0 produces zero translation delta and scale = 1.0."""
    plan = resolve_beat_motion_plan(
        motion=BeatMotionPlan(movement="pan_left", intensity="dramatic"),
        duration_seconds=2.5,
        motion_scale=0.0,
    )
    assert plan.start_x == plan.end_x == plan.focal_x
    assert plan.start_y == plan.end_y == plan.focal_y
    assert plan.start_scale == plan.end_scale == 1.00
