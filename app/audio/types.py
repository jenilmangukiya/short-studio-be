"""Audio library canonical schemas and types.

Supports a hybrid, self-expanding audio library across music, environmental ambience,
and sound effects with technical metadata, licensing provenance, and production eligibility.
"""

from datetime import datetime, timezone
import re
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

AssetType = Literal["music", "ambience", "sfx"]
AcquisitionMethod = Literal["manual", "auto_discovery"]
LicenseVerificationStatus = Literal["verified", "pending", "ineligible", "unverified"]
RegionVerificationStatus = Literal["verified", "technical_candidate", "unverified"]

SUPPORTED_AUDIO_FORMATS: set[str] = {"wav", "mp3", "ogg", "oga", "flac", "aac", "m4a"}
SUPPORTED_AUDIO_EXTENSIONS: set[str] = {f".{fmt}" for fmt in SUPPORTED_AUDIO_FORMATS}

_INELIGIBLE_LICENSE_TOKENS: set[str] = {
    "nc",
    "noncommercial",
    "nd",
    "noderivatives",
    "sa",
    "sharealike",
    "by",
    "gpl",
    "lgpl",
    "agpl",
    "oal",
    "fal",
    "copyleft",
    "unknown",
    "none",
    "unverified",
    "pending",
}

_INELIGIBLE_LICENSE_PHRASES: tuple[str, ...] = (
    "non-commercial",
    "no-derivatives",
    "share-alike",
    "eu-only",
    "us-only",
    "eu-audio-only",
)


class AudioLoudness(BaseModel):
    """Measured audio loudness in EBU R128, RMS, and peak terms."""
    model_config = ConfigDict(extra="ignore")

    integrated_lufs: float | None = None
    rms_dbfs: float | None = None
    sample_peak_dbfs: float | None = None
    true_peak_dbtp: float | None = None


class AudioLoopPoints(BaseModel):
    """Loop point boundaries in seconds."""
    model_config = ConfigDict(extra="ignore")

    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)


class AudioTimeRegion(BaseModel):
    """Non-destructive reference to a meaningful usable audio region in seconds."""
    model_config = ConfigDict(extra="ignore")

    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    description: str | None = None
    event_identity: str | None = None
    quality_limitations: list[str] = Field(default_factory=list)
    verification_status: RegionVerificationStatus = "technical_candidate"


class AudioTechnicalMetadata(BaseModel):
    """Inspected technical audio properties."""
    model_config = ConfigDict(extra="ignore")

    path: str
    format: str
    duration_seconds: float = Field(gt=0.0)
    sample_rate: int = Field(gt=0)
    channels: int = Field(ge=1, le=2)
    file_size_bytes: int = Field(gt=0)
    checksum: str
    loudness: AudioLoudness | None = None
    loop_suitable: bool = False
    loop_verified: bool = False
    loop_points: AudioLoopPoints | None = None
    usable_region: AudioTimeRegion | None = None
    usable_regions: list[AudioTimeRegion] = Field(default_factory=list)
    quality_notes: list[str] = Field(default_factory=list)


class AudioLicense(BaseModel):
    """Licensing, acquisition provenance, and commercial usage metadata."""
    model_config = ConfigDict(extra="ignore")

    acquisition_method: AcquisitionMethod = "manual"
    source_provider: str
    original_asset_id: str | None = None
    source_url: str | None = None
    creator: str | None = None
    license_id: str
    license_url: str | None = None
    commercial_use_allowed: bool = True
    attribution_required: bool = False
    attribution_text: str | None = None
    verification_status: LicenseVerificationStatus = "verified"
    verification_date: str | None = None
    license_evidence: str | None = None
    acquired_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class AudioAsset(BaseModel):
    """Canonical audio asset in the shared audio library.

    Factual identity fields (`name`, `description`, `tags`, `environments`, `events`)
    describe what was actually recorded. Optional `creative_uses` separates secondary
    foley or storytelling applications from the recording's factual identity.
    """
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    asset_type: AssetType
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    moods: list[str] = Field(default_factory=list)
    energy: str | None = None
    environments: list[str] = Field(default_factory=list)
    events: list[str] = Field(default_factory=list)
    creative_uses: list[str] = Field(default_factory=list)
    technical: AudioTechnicalMetadata
    license: AudioLicense

    @property
    def is_eligible_for_production(self) -> bool:
        """Determines if the asset is strictly eligible for automated production selection."""
        lic = self.license
        if not lic.source_provider or not lic.source_provider.strip():
            return False

        lic_id = (lic.license_id or "").lower().strip()
        if not lic_id:
            return False

        lic_tokens = {tok for tok in re.split(r"[^a-z0-9]+", lic_id) if tok}
        if lic_tokens & _INELIGIBLE_LICENSE_TOKENS:
            return False
        if any(phrase in lic_id for phrase in _INELIGIBLE_LICENSE_PHRASES):
            return False

        # Attribution-required assets are ineligible for automated production until an attribution workflow exists
        if lic.attribution_required:
            return False

        return (
            lic.commercial_use_allowed is True
            and lic.verification_status == "verified"
            and bool(self.technical.checksum)
            and self.technical.duration_seconds > 0.0
            and self.technical.sample_rate > 0
            and self.technical.channels in (1, 2)
        )


class AudioSearchResult(BaseModel):
    """Ranked search candidate with lexical relevance diagnostics."""
    model_config = ConfigDict(extra="ignore")

    asset: AudioAsset
    score: float
    factual_score: float
    coverage: float
    matched_tokens: list[str] = Field(default_factory=list)
    factual_matched_tokens: list[str] = Field(default_factory=list)
    matched_fields: list[str] = Field(default_factory=list)


class AudioCatalog(BaseModel):
    """Shared audio library catalog containing registered assets."""
    model_config = ConfigDict(extra="ignore")

    version: int = 1
    updated_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    assets: list[AudioAsset] = Field(default_factory=list)
