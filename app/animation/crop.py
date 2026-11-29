"""Crop engine and portrait crop calculations for Shorts Studio.

Provides deterministic portrait (9:16) cropping without FFmpeg rendering dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .types import DEFAULT_SUBJECT_Y

TARGET_ASPECT_RATIO: float = 9.0 / 16.0  # 0.5625


@dataclass
class CropRegion:
    """Represents a bounded rectangular crop window inside a source image.

    Coordinates are normalized to [0.0, 1.0] relative to source image dimensions,
    along with exact integer pixel coordinates.
    """

    x_min: float
    y_min: float
    x_max: float
    y_max: float
    pixel_x: int
    pixel_y: int
    pixel_width: int
    pixel_height: int
    scale_factor: float = 1.0

    @property
    def normalized_width(self) -> float:
        """Width of crop window in normalized coordinates."""
        return round(self.x_max - self.x_min, 4)

    @property
    def normalized_height(self) -> float:
        """Height of crop window in normalized coordinates."""
        return round(self.y_max - self.y_min, 4)

    @property
    def center_x(self) -> float:
        """Horizontal center of crop window in normalized coordinates."""
        return round((self.x_min + self.x_max) / 2.0, 4)

    @property
    def center_y(self) -> float:
        """Vertical center of crop window in normalized coordinates."""
        return round((self.y_min + self.y_max) / 2.0, 4)

    @property
    def aspect_ratio(self) -> float:
        """Aspect ratio (width / height) of the pixel crop region."""
        if self.pixel_height <= 0:
            return 0.0
        return round(self.pixel_width / self.pixel_height, 4)

    def to_dict(self) -> dict[str, Any]:
        """Convert crop region to JSON-serializable dictionary."""
        return {
            "x_min": round(self.x_min, 4),
            "y_min": round(self.y_min, 4),
            "x_max": round(self.x_max, 4),
            "y_max": round(self.y_max, 4),
            "pixel_x": self.pixel_x,
            "pixel_y": self.pixel_y,
            "pixel_width": self.pixel_width,
            "pixel_height": self.pixel_height,
            "scale_factor": round(self.scale_factor, 3),
            "center_x": self.center_x,
            "center_y": self.center_y,
            "aspect_ratio": self.aspect_ratio,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CropRegion:
        """Construct a CropRegion from a dictionary."""
        return cls(
            x_min=float(data["x_min"]),
            y_min=float(data["y_min"]),
            x_max=float(data["x_max"]),
            y_max=float(data["y_max"]),
            pixel_x=int(data["pixel_x"]),
            pixel_y=int(data["pixel_y"]),
            pixel_width=int(data["pixel_width"]),
            pixel_height=int(data["pixel_height"]),
            scale_factor=float(data.get("scale_factor", 1.0)),
        )


def calculate_portrait_crop(
    source_width: int,
    source_height: int,
    focal_x: float = 0.5,
    focal_y: float = DEFAULT_SUBJECT_Y,
    scale_factor: float = 1.0,
    target_aspect: float = TARGET_ASPECT_RATIO,
) -> CropRegion:
    """Calculate a deterministic, strictly bounded 9:16 portrait crop window inside a source image.

    Guarantees:
    1. Resulting crop region aspect ratio strictly matches target_aspect (9:16 = 0.5625).
    2. Crop coordinates never exceed source image boundaries (0 <= x_min < x_max <= 1.0).
    3. Pixel dimensions are even integers to ensure video encoder (yuv420p) compatibility.
    4. Focal point centering is clamped gracefully without warping or cropping outside bounds.

    Args:
        source_width: Source image pixel width (> 0).
        source_height: Source image pixel height (> 0).
        focal_x: Normalized horizontal focal point (0.0 to 1.0).
        focal_y: Normalized vertical focal point (0.0 to 1.0).
        scale_factor: Zoom/crop magnification factor (>= 1.0, where 1.0 is full 9:16 view).
        target_aspect: Desired aspect ratio (default 9/16 = 0.5625).

    Returns:
        CropRegion with exact pixel and normalized coordinates.
    """
    if source_width <= 0 or source_height <= 0:
        raise ValueError(f"Invalid image dimensions: {source_width}x{source_height}")

    scale = max(1.0, float(scale_factor))

    # 1. Base maximum 9:16 rectangle that fits completely inside source dimensions
    src_ratio = source_width / source_height
    if src_ratio >= target_aspect:
        # Source is wider than target aspect (e.g. 2:3, 1:1, 16:9)
        base_h = source_height
        base_w = int(round(base_h * target_aspect))
        if base_w % 2 != 0:
            base_w -= 1
    else:
        # Source is narrower than target aspect
        base_w = source_width
        base_h = int(round(base_w / target_aspect))
        if base_h % 2 != 0:
            base_h -= 1

    # 2. Scale down the crop window according to zoom/framing factor
    crop_h = max(2, int(round(base_h / scale)))
    if crop_h % 2 != 0:
        crop_h -= 1
    crop_w = max(2, int(round(crop_h * target_aspect)))
    if crop_w % 2 != 0:
        crop_w -= 1

    # Ensure crop window does not exceed source dimensions
    crop_w = min(crop_w, source_width)
    crop_h = min(crop_h, source_height)

    # 3. Position crop window centered around focal point with boundary clamping
    fx = max(0.0, min(1.0, float(focal_x)))
    fy = max(0.0, min(1.0, float(focal_y)))

    center_px_x = fx * source_width
    center_px_y = fy * source_height

    # Clamping range for center coordinate:
    min_cx = crop_w / 2.0
    max_cx = source_width - (crop_w / 2.0)
    clamped_cx = max(min_cx, min(max_cx, center_px_x))

    min_cy = crop_h / 2.0
    max_cy = source_height - (crop_h / 2.0)
    clamped_cy = max(min_cy, min(max_cy, center_px_y))

    # Compute top-left pixel coordinates
    px_x = int(round(clamped_cx - crop_w / 2.0))
    px_y = int(round(clamped_cy - crop_h / 2.0))

    # Strict clamping to source image boundaries
    px_x = max(0, min(source_width - crop_w, px_x))
    px_y = max(0, min(source_height - crop_h, px_y))

    # Normalized bounds
    x_min = px_x / float(source_width)
    y_min = px_y / float(source_height)
    x_max = (px_x + crop_w) / float(source_width)
    y_max = (px_y + crop_h) / float(source_height)

    return CropRegion(
        x_min=round(x_min, 6),
        y_min=round(y_min, 6),
        x_max=round(x_max, 6),
        y_max=round(y_max, 6),
        pixel_x=px_x,
        pixel_y=px_y,
        pixel_width=crop_w,
        pixel_height=crop_h,
        scale_factor=round(scale, 3),
    )
