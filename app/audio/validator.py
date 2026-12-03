"""Validation and security checks for the audio library catalog and assets.

Enforces:
- Asset ID formatting.
- Path traversal and symlink escape prevention.
- Supported audio formats.
- Technical audio bounds and integrity checks.
- Valid loop point ranges.
- Licensing completeness and commercial production eligibility.
"""

from __future__ import annotations

import re
from pathlib import Path
from pydantic import BaseModel, Field

from app.audio.exceptions import (
    AudioValidationError,
    CorruptedAudioError,
    IneligibleLicenseError,
    UnsafePathError,
)
from app.audio.inspector import compute_file_checksum
from app.audio.types import (
    AudioAsset,
    SUPPORTED_AUDIO_EXTENSIONS,
    SUPPORTED_AUDIO_FORMATS,
)

_RE_ASSET_ID = re.compile(r"^[a-z0-9][a-z0-9_\-\.]{1,63}$", re.IGNORECASE)


class ValidationResult(BaseModel):
    """Result of catalog and asset validation."""

    is_valid: bool
    is_eligible_for_production: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class AudioValidator:
    """Validates audio assets and verifies filesystem security."""

    def __init__(self, library_dir: Path) -> None:
        self.library_dir = library_dir.resolve()

    def verify_safe_path(self, relative_path: str) -> Path:
        """Verifies that relative_path does not escape library_dir via traversal or symlinks.

        Returns the resolved absolute Path if safe.
        Raises UnsafePathError if path is absolute, traversals escape root, or symlink points outside.
        """
        p = Path(relative_path)
        if p.is_absolute():
            raise UnsafePathError(f"Asset path must be relative to audio library, got absolute: '{relative_path}'")

        if any(part == ".." for part in p.parts):
            raise UnsafePathError(f"Path traversal ('..') is strictly prohibited: '{relative_path}'")

        target_path = self.library_dir.joinpath(p)

        # Resolve symlinks and canonical path
        try:
            resolved_target = target_path.resolve()
        except Exception as e:
            raise UnsafePathError(f"Failed to resolve path '{relative_path}': {e}") from e

        # Check symlink or traversal escape
        try:
            if not resolved_target.is_relative_to(self.library_dir):
                raise UnsafePathError(
                    f"Path escape detected: '{relative_path}' resolves outside library directory"
                )
        except ValueError:
            raise UnsafePathError(
                f"Path escape detected: '{relative_path}' does not reside within '{self.library_dir}'"
            )

        return resolved_target

    def validate_asset_id(self, asset_id: str) -> None:
        """Validates asset ID format and rejects traversal sequences."""
        if (
            not asset_id
            or ".." in asset_id
            or "/" in asset_id
            or "\\" in asset_id
            or "\x00" in asset_id
            or not _RE_ASSET_ID.match(asset_id)
        ):
            raise AudioValidationError(
                f"Invalid asset ID '{asset_id}'. Must be 2-64 alphanumeric characters, underscores, hyphens, or dots without '..'."
            )

    def validate_asset(
        self,
        asset: AudioAsset,
        check_file_on_disk: bool = True,
        strict_licensing: bool = False,
    ) -> ValidationResult:
        """Validates complete asset metadata, filesystem presence, integrity, and licensing."""
        errors: list[str] = []
        warnings: list[str] = []

        # 1. Asset ID
        try:
            self.validate_asset_id(asset.id)
        except AudioValidationError as e:
            errors.append(str(e))

        # 2. Asset Type
        if asset.asset_type not in ("music", "ambience", "sfx"):
            errors.append(f"Invalid asset_type '{asset.asset_type}'. Must be 'music', 'ambience', or 'sfx'.")

        # 3. Path & Format
        rel_path = asset.technical.path
        try:
            resolved_file = self.verify_safe_path(rel_path)
        except UnsafePathError as e:
            errors.append(str(e))
            resolved_file = None

        raw_fmt = asset.technical.format.lower()
        if raw_fmt not in SUPPORTED_AUDIO_FORMATS:
            errors.append(
                f"Unsupported audio format '{raw_fmt}'. Supported formats: {sorted(SUPPORTED_AUDIO_FORMATS)}"
            )

        suffix = Path(rel_path).suffix.lower()
        if suffix not in SUPPORTED_AUDIO_EXTENSIONS:
            errors.append(
                f"Unsupported audio file extension '{suffix}'. Supported: {sorted(SUPPORTED_AUDIO_EXTENSIONS)}"
            )

        # 4. Technical metadata bounds
        if asset.technical.duration_seconds <= 0.0:
            errors.append(f"Technical duration must be > 0, got {asset.technical.duration_seconds}")
        if asset.technical.sample_rate <= 0:
            errors.append(f"Technical sample_rate must be > 0, got {asset.technical.sample_rate}")
        if asset.technical.channels < 1:
            errors.append(f"Technical channels must be >= 1, got {asset.technical.channels}")
        if asset.technical.file_size_bytes <= 0:
            errors.append(f"Technical file_size_bytes must be > 0, got {asset.technical.file_size_bytes}")
        if not asset.technical.checksum:
            errors.append("Technical checksum (SHA-256) is missing")

        # 5. Loop points & usable region validation
        if asset.technical.loop_points:
            lp = asset.technical.loop_points
            if lp.start_sec < 0.0:
                errors.append(f"Loop point start_sec cannot be negative, got {lp.start_sec}")
            if lp.end_sec <= lp.start_sec:
                errors.append(
                    f"Loop point end_sec ({lp.end_sec}) must be strictly greater than start_sec ({lp.start_sec})"
                )
            if lp.end_sec > asset.technical.duration_seconds + 0.05:  # small float tolerance
                errors.append(
                    f"Loop point end_sec ({lp.end_sec}) exceeds duration ({asset.technical.duration_seconds})"
                )

        if asset.technical.usable_region:
            ur = asset.technical.usable_region
            if ur.start_sec < 0.0:
                errors.append(f"Usable region start_sec cannot be negative, got {ur.start_sec}")
            if ur.end_sec <= ur.start_sec:
                errors.append(
                    f"Usable region end_sec ({ur.end_sec}) must be strictly greater than start_sec ({ur.start_sec})"
                )
            if ur.end_sec > asset.technical.duration_seconds + 0.05:
                errors.append(
                    f"Usable region end_sec ({ur.end_sec}) exceeds duration ({asset.technical.duration_seconds})"
                )

        for idx, ur in enumerate(asset.technical.usable_regions or []):
            if ur.start_sec < 0.0:
                errors.append(f"Usable region[{idx}] start_sec cannot be negative, got {ur.start_sec}")
            if ur.end_sec <= ur.start_sec:
                errors.append(
                    f"Usable region[{idx}] end_sec ({ur.end_sec}) must be strictly greater than start_sec ({ur.start_sec})"
                )
            if ur.end_sec > asset.technical.duration_seconds + 0.05:
                errors.append(
                    f"Usable region[{idx}] end_sec ({ur.end_sec}) exceeds duration ({asset.technical.duration_seconds})"
                )

        # 6. Licensing validation
        lic = asset.license
        if not lic.source_provider or not lic.source_provider.strip():
            errors.append("License source_provider is required")
        if not lic.license_id or not lic.license_id.strip() or lic.license_id.lower() in ("unknown", "none"):
            errors.append(f"Invalid or missing license_id '{lic.license_id}'")

        if lic.attribution_required and not (lic.attribution_text and lic.attribution_text.strip()):
            warnings.append("License specifies attribution_required=True but attribution_text is empty")

        if strict_licensing:
            if not lic.commercial_use_allowed:
                errors.append("Strict licensing: commercial_use_allowed is False")
            if lic.verification_status != "verified":
                errors.append(f"Strict licensing: verification_status is '{lic.verification_status}', must be 'verified'")

        # 7. File presence and integrity on disk
        if check_file_on_disk and resolved_file:
            if not resolved_file.exists():
                errors.append(f"Audio file missing on disk at '{resolved_file}'")
            elif not resolved_file.is_file():
                errors.append(f"Audio path on disk is not a regular file: '{resolved_file}'")
            else:
                actual_size = resolved_file.stat().st_size
                if actual_size != asset.technical.file_size_bytes:
                    errors.append(
                        f"File size mismatch: disk has {actual_size} bytes, metadata states {asset.technical.file_size_bytes}"
                    )
                actual_checksum = compute_file_checksum(resolved_file)
                if actual_checksum != asset.technical.checksum:
                    errors.append(
                        f"Checksum mismatch: disk sha256 is '{actual_checksum}', metadata states '{asset.technical.checksum}'"
                    )

        is_valid = len(errors) == 0
        is_eligible = (
            is_valid
            and asset.is_eligible_for_production
            and asset.license.commercial_use_allowed is True
            and asset.license.verification_status == "verified"
        )

        return ValidationResult(
            is_valid=is_valid,
            is_eligible_for_production=is_eligible,
            errors=errors,
            warnings=warnings,
        )
