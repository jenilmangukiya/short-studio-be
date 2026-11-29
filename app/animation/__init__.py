"""AI-directed camera animation package for Shorts Studio."""

from .analyzer import analyze_image_composition
from .crop import (
    TARGET_ASPECT_RATIO,
    CropRegion,
    calculate_portrait_crop,
)
from .planner import resolve_beat_motion_plan
from .renderer import (
    build_fallback_ken_burns_filter,
    build_ffmpeg_zoompan_filter,
)
from .types import (
    ALLOWED_ANIMATION_TYPES,
    DEFAULT_SUBJECT_Y,
    SUBTITLE_SAFETY_MAX_Y,
    AnimationPlan,
    AnimationType,
    BeatMotionPlan,
    MotionIntensity,
    MotionMovementType,
)

__all__ = [
    "ALLOWED_ANIMATION_TYPES",
    "AnimationPlan",
    "AnimationType",
    "BeatMotionPlan",
    "CropRegion",
    "DEFAULT_SUBJECT_Y",
    "MotionIntensity",
    "MotionMovementType",
    "SUBTITLE_SAFETY_MAX_Y",
    "TARGET_ASPECT_RATIO",
    "analyze_image_composition",
    "build_fallback_ken_burns_filter",
    "build_ffmpeg_zoompan_filter",
    "calculate_portrait_crop",
    "resolve_beat_motion_plan",
]
