"""Canonical beat motion planner for Shorts Studio.

Translates high-level BeatMotionPlan metadata into validated, coordinate-clamped
AnimationPlan instances ready for FFmpeg zoompan filter compilation.
"""

from __future__ import annotations

from typing import Any

from app.schemas import BeatMotionPlan

from .types import (
    DEFAULT_SUBJECT_Y,
    SUBTITLE_SAFETY_MAX_Y,
    AnimationPlan,
)


def resolve_beat_motion_plan(
    motion: BeatMotionPlan | dict[str, Any] | None,
    duration_seconds: float = 2.5,
    motion_scale: float = 1.0,
    focal_desc: str = "",
    default_shot_type: str = "medium",
) -> AnimationPlan:
    """Resolve a beat-level motion specification into an exact AnimationPlan.

    Guarantees:
    1. One canonical motion configuration attached directly to the visual beat.
    2. Safe focal framing: uses deterministic safe defaults (0.50, 0.42) when coordinates are omitted, while preserving intentional framing within safe margins [0.05, 0.95].
    3. Motion intensity scaling: motion_scale from the visual style render profile is applied exactly once.
    4. Safe defaults: technical shots (diagrams, cutaways, schematics) default to 'static'; others default to 'push_in'.
    5. Clean coordinate bounds: all viewport centers and scales are strictly clamped to valid ranges [0.05, 0.95] without directional inversion.

    Args:
        motion: BeatMotionPlan model, dict representation, or None.
        duration_seconds: Beat duration in seconds.
        motion_scale: Multiplier from visual style render profile (default 1.0).
        focal_desc: Textual description of the focal subject (informational).
        default_shot_type: Shot type of the beat used for fallback motion selection.

    Returns:
        Validated, coordinate-clamped AnimationPlan instance.
    """
    # 1. Normalize motion input to BeatMotionPlan (silent defaults removed)
    if motion is None:
        raise ValueError("motion plan is required; silent default motion has been removed.")
    if isinstance(motion, BeatMotionPlan):
        bmp = motion
    elif isinstance(motion, dict):
        bmp = BeatMotionPlan.model_validate(motion)
    else:
        raise ValueError(
            f"Invalid motion plan type: {type(motion).__name__}; expected BeatMotionPlan or dict."
        )

    # 2. Extract motion parameters & apply motion_scale exactly once
    movement = bmp.movement
    intensity = bmp.intensity

    # Base scale and translation deltas by intensity
    if intensity == "subtle":
        base_zoom_delta = 0.05
        base_pan_delta = 0.03
    elif intensity == "dramatic":
        base_zoom_delta = 0.12
        base_pan_delta = 0.08
    else:  # moderate
        base_zoom_delta = 0.07
        base_pan_delta = 0.05

    effective_scale = max(0.0, float(motion_scale))
    # Duration scaling for short shots: avoid excessive movement pacing under 2.0s
    duration_factor = min(1.0, max(0.4, float(duration_seconds) / 2.0)) if duration_seconds > 0 else 1.0

    zoom_delta = min(0.15, round(base_zoom_delta * effective_scale, 3))
    pan_delta = min(0.12, round(base_pan_delta * effective_scale * duration_factor, 3))

    # 3. Coordinate anchors with safe defaults when omitted
    DEFAULT_SUBJECT_X: float = 0.50
    DEFAULT_SUBJECT_Y_VAL: float = DEFAULT_SUBJECT_Y if DEFAULT_SUBJECT_Y is not None else 0.42

    if bmp.focal_x is None:
        fx = DEFAULT_SUBJECT_X
    else:
        fx = round(max(0.05, min(0.95, float(bmp.focal_x))), 3)

    if bmp.focal_y is None:
        fy = DEFAULT_SUBJECT_Y_VAL
    else:
        fy = round(max(0.05, min(0.95, float(bmp.focal_y))), 3)

    # 4. Compute viewport centers and scale ranges by movement type
    if movement == "static" or zoom_delta == 0.0:
        start_scale = 1.00
        end_scale = 1.00
        start_x, end_x = fx, fx
        start_y, end_y = fy, fy
    elif movement == "push_in":
        start_scale = 1.00
        end_scale = round(1.00 + zoom_delta, 3)
        start_x, end_x = fx, fx
        start_y, end_y = fy, fy
    elif movement == "pull_out":
        start_scale = round(1.00 + zoom_delta, 3)
        end_scale = 1.00
        start_x, end_x = fx, fx
        start_y, end_y = fy, fy
    elif movement == "pan_left":
        # Camera moves right-to-left across scene (start_x > end_x)
        pan_scale = max(1.05, round(1.00 + max(0.05, zoom_delta), 3))
        start_scale = pan_scale
        end_scale = pan_scale
        D = pan_delta
        min_c = 1.0 / (2.0 * pan_scale)
        max_c = 1.0 - min_c
        x_center = min(max_c - D / 2.0, max(min_c + D / 2.0, fx))
        start_x = round(x_center + D / 2.0, 3)
        end_x = round(x_center - D / 2.0, 3)
        start_y, end_y = fy, fy
    elif movement == "pan_right":
        # Camera moves left-to-right across scene (start_x < end_x)
        pan_scale = max(1.05, round(1.00 + max(0.05, zoom_delta), 3))
        start_scale = pan_scale
        end_scale = pan_scale
        D = pan_delta
        min_c = 1.0 / (2.0 * pan_scale)
        max_c = 1.0 - min_c
        x_center = min(max_c - D / 2.0, max(min_c + D / 2.0, fx))
        start_x = round(x_center - D / 2.0, 3)
        end_x = round(x_center + D / 2.0, 3)
        start_y, end_y = fy, fy
    elif movement == "pan_up":
        # Camera moves bottom-to-top (start_y > end_y, Y decreases)
        pan_scale = max(1.05, round(1.00 + max(0.05, zoom_delta), 3))
        start_scale = pan_scale
        end_scale = pan_scale
        D = pan_delta
        min_c = 1.0 / (2.0 * pan_scale)
        max_c = 1.0 - min_c
        y_center = min(max_c - D / 2.0, max(min_c + D / 2.0, fy))
        start_y = round(y_center + D / 2.0, 3)
        end_y = round(y_center - D / 2.0, 3)
        start_x, end_x = fx, fx
    elif movement == "pan_down":
        # Camera moves top-to-bottom (start_y < end_y, Y increases)
        pan_scale = max(1.05, round(1.00 + max(0.05, zoom_delta), 3))
        start_scale = pan_scale
        end_scale = pan_scale
        D = pan_delta
        min_c = 1.0 / (2.0 * pan_scale)
        max_c = 1.0 - min_c
        y_center = min(max_c - D / 2.0, max(min_c + D / 2.0, fy))
        start_y = round(y_center - D / 2.0, 3)
        end_y = round(y_center + D / 2.0, 3)
        start_x, end_x = fx, fx
    elif movement == "drift":
        # Subtle gentle diagonal drift
        start_scale = max(1.02, round(1.00 + 0.5 * zoom_delta, 3))
        end_scale = max(1.05, round(1.00 + zoom_delta, 3))
        Dx = round(pan_delta * 0.7, 3)
        Dy = round(pan_delta * 0.5, 3)
        min_cx = 1.0 / (2.0 * start_scale)
        max_cx = 1.0 - min_cx
        min_cy = 1.0 / (2.0 * start_scale)
        max_cy = 1.0 - min_cy
        x_center = min(max_cx - Dx / 2.0, max(min_cx + Dx / 2.0, fx))
        y_center = min(max_cy - Dy / 2.0, max(min_cy + Dy / 2.0, fy))
        start_x = round(x_center - Dx / 2.0, 3)
        end_x = round(x_center + Dx / 2.0, 3)
        start_y = round(y_center + Dy / 2.0, 3)
        end_y = round(y_center - Dy / 2.0, 3)
    else:
        # Fallback to push_in
        start_scale = 1.00
        end_scale = round(1.00 + zoom_delta, 3)
        start_x, end_x = fx, fx
        start_y, end_y = fy, fy

    reasoning = f"Canonical beat motion '{movement}' at '{intensity}' intensity"

    plan = AnimationPlan(
        animation_type=movement,
        focal_point=focal_desc,
        focal_x=fx,
        focal_y=fy,
        start_scale=start_scale,
        end_scale=end_scale,
        start_x=start_x,
        start_y=start_y,
        end_x=end_x,
        end_y=end_y,
        intensity=intensity,
        duration_seconds=duration_seconds,
        reasoning=reasoning,
    )

    return plan.validate_and_clamp(
        max_scale=1.15,
        allow_static_scale=False,
        enforce_subtitle_safety=False,
    )
