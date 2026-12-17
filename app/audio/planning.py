"""Canonical Phase 3C audio planning, timing anchor, playback intent, and resolution schemas.

Separates three architectural concerns cleanly without schema bloat:
1. Creative Audio Direction & Intentions (Video Bible + Storyboard LLM outputs — no filenames,
   no asset IDs, no invented source/final timestamps).
2. Resolved Audio Plan (deterministic local asset selection, non-destructive source region
   selection, and playback instructions persisted with the storyboard).
3. Executable Audio Timeline (deferred to Phase 3D after voiceover alignment yields actual
   word and beat timestamps).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.audio.types import AssetType, RegionVerificationStatus

AudioEnergy = Literal["low", "medium", "high"]
AudioProminence = Literal["background", "subtle", "moderate", "featured"]

TimingAnchorKind = Literal[
    "entire_video",
    "narrative_section",
    "scene_start",
    "scene_duration",
    "beat_start",
    "beat_duration",
    "narration_phrase",
]

PlaybackBehavior = Literal[
    "one_shot",
    "partial_excerpt",
    "continuous",
    "loop_or_extend",
    "repeated_events",
    "silence",
]

DurationMode = Literal[
    "natural",
    "match_anchor",
    "bounded_seconds",
]

ResolutionStatus = Literal[
    "resolved",
    "unresolved_no_match",
    "unresolved_context_incompatible",
    "unresolved_no_verified_region",
    "unresolved_asset_unavailable",
    "omitted_silence",
]

LoopStrategy = Literal["none", "crossfade_loop", "shorter_playback"]
SourceRegionKind = Literal["full_asset", "verified_region", "continuous_excerpt"]

_NORM_WS_RE = re.compile(r"\s+")
_NORM_PUNCT_RE = re.compile(r"[^a-z0-9\s]")


def normalize_narration_text(text: str) -> str:
    """Normalize narration text for deterministic phrase-anchor matching without altering stored script."""
    cleaned = _NORM_PUNCT_RE.sub(" ", (text or "").lower())
    return _NORM_WS_RE.sub(" ", cleaned).strip()


# ---------------------------------------------------------------------------
# 1. Video Bible — Overall Creative Audio Direction
# ---------------------------------------------------------------------------


class MusicCueDirection(BaseModel):
    """Creative musical direction for the entire video or a narrative section."""

    model_config = ConfigDict(extra="ignore")

    section: str = Field(
        default="entire_video",
        description="Narrative scope (e.g. 'entire_video', 'opening', 'investigation', 'climax', 'resolution')",
    )
    description: str = Field(
        default="",
        description="Natural-language musical mood and texture (never invent filenames or asset IDs)",
    )
    moods: list[str] = Field(default_factory=list)
    energy: AudioEnergy = "low"
    musical_characteristics: list[str] = Field(
        default_factory=list,
        description="Musical descriptors such as 'minimal ambient drone', 'soft piano', 'steady dynamics', 'no vocals'",
    )
    prominence: AudioProminence = "background"
    allow_creative_substitution: bool = True


class AudioDirection(BaseModel):
    """Canonical Video Bible overall audio direction.

    Preserves voice configuration (`voice_identifier`, `default_speech_speed`) consumed by
    voiceover synthesis while replacing legacy filename-guessing fields with structured intent.
    """

    model_config = ConfigDict(extra="ignore")

    voice_identifier: str = "am_adam"
    default_speech_speed: float = 1.0
    use_background_music: bool = Field(
        default=True,
        description="Whether background music serves this video; set false when intentional silence is preferred.",
    )
    music_cues: list[MusicCueDirection] = Field(
        default_factory=list,
        description="One or more creative musical cues; empty when use_background_music is false.",
    )
    ambience_approach: str = Field(
        default="",
        description="Overall environmental ambience philosophy (or 'none' when silence is preferred).",
    )
    sound_design_preferences: str = Field(
        default="",
        description="Restrained sound design guidance, authenticity principles, and silence notes.",
    )
    context_constraints: list[str] = Field(
        default_factory=list,
        description="Setting/era acoustic constraints (e.g. 'historical_19th_century', 'no_modern_traffic', 'abandoned_no_voices').",
    )


# ---------------------------------------------------------------------------
# 2. Storyboard — Timing Anchors, Playback Intent & Audio Intentions
# ---------------------------------------------------------------------------


class AudioTimingAnchor(BaseModel):
    """Symbolic narrative timing anchor resolved against voiceover alignment in Phase 3D.

    Never fabricates final video timestamps.
    """

    model_config = ConfigDict(extra="ignore")

    kind: TimingAnchorKind
    scene_index: int | None = Field(default=None, ge=1)
    end_scene_index: int | None = Field(default=None, ge=1)
    beat_id: str | None = None
    narration_phrase: str | None = None
    phrase_occurrence: int = Field(
        default=1,
        ge=1,
        description="1-based occurrence index to disambiguate repeated narration phrases within scope.",
    )
    offset_seconds: float = Field(
        default=0.0,
        ge=-10.0,
        le=30.0,
        description="Optional relative offset in seconds from the resolved anchor.",
    )

    @model_validator(mode="after")
    def _validate_anchor_structure(self) -> "AudioTimingAnchor":
        if self.kind == "entire_video":
            if self.scene_index is not None or self.end_scene_index is not None:
                raise ValueError("Timing anchor kind 'entire_video' cannot specify scene_index or end_scene_index.")
            if self.beat_id is not None and self.beat_id.strip():
                raise ValueError("Timing anchor kind 'entire_video' cannot specify beat_id.")
            if self.narration_phrase is not None and self.narration_phrase.strip():
                raise ValueError("Timing anchor kind 'entire_video' cannot specify narration_phrase.")
            if self.offset_seconds < 0.0:
                raise ValueError("Timing anchor kind 'entire_video' cannot use a negative offset_seconds.")
        elif self.kind in ("scene_start", "scene_duration"):
            if self.scene_index is None:
                raise ValueError(f"Timing anchor kind '{self.kind}' requires scene_index.")
            if self.end_scene_index is not None:
                raise ValueError(f"Timing anchor kind '{self.kind}' cannot specify end_scene_index (use 'narrative_section').")
            if self.beat_id is not None and self.beat_id.strip():
                raise ValueError(f"Timing anchor kind '{self.kind}' cannot specify beat_id.")
            if self.narration_phrase is not None and self.narration_phrase.strip():
                raise ValueError(f"Timing anchor kind '{self.kind}' cannot specify narration_phrase.")
        elif self.kind == "narrative_section":
            if self.scene_index is None or self.end_scene_index is None:
                raise ValueError(
                    "Timing anchor kind 'narrative_section' requires both scene_index and end_scene_index."
                )
            if self.end_scene_index < self.scene_index:
                raise ValueError(
                    f"end_scene_index ({self.end_scene_index}) cannot be less than scene_index ({self.scene_index})."
                )
            if self.beat_id is not None and self.beat_id.strip():
                raise ValueError("Timing anchor kind 'narrative_section' cannot specify beat_id.")
            if self.narration_phrase is not None and self.narration_phrase.strip():
                raise ValueError("Timing anchor kind 'narrative_section' cannot specify narration_phrase.")
        elif self.kind in ("beat_start", "beat_duration"):
            if not self.beat_id or not self.beat_id.strip():
                raise ValueError(f"Timing anchor kind '{self.kind}' requires beat_id.")
            if self.end_scene_index is not None:
                raise ValueError(f"Timing anchor kind '{self.kind}' cannot specify end_scene_index.")
            if self.narration_phrase is not None and self.narration_phrase.strip():
                raise ValueError(f"Timing anchor kind '{self.kind}' cannot specify narration_phrase.")
        elif self.kind == "narration_phrase":
            if not self.narration_phrase or not self.narration_phrase.strip():
                raise ValueError("Timing anchor kind 'narration_phrase' requires non-empty narration_phrase.")
            if self.end_scene_index is not None:
                raise ValueError("Timing anchor kind 'narration_phrase' cannot specify end_scene_index.")
        return self

    def identity_key(self) -> tuple[Any, ...]:
        """Return a canonical tuple identifying this anchor for duplicate/distinguishability checks."""
        return (
            self.kind,
            self.scene_index,
            self.end_scene_index,
            (self.beat_id or "").strip() or None,
            normalize_narration_text(self.narration_phrase or "") or None,
            self.phrase_occurrence,
            round(float(self.offset_seconds), 3),
        )


class AudioPlaybackIntent(BaseModel):
    """Canonical playback intent describing how a sound should behave independent of source file length."""

    model_config = ConfigDict(extra="ignore")

    behavior: PlaybackBehavior = "one_shot"
    duration_mode: DurationMode = "natural"
    target_duration_seconds: float | None = Field(default=None, gt=0.0, le=300.0)
    preserve_transient_decay: bool = True
    allow_looping: bool = False
    repeat_count: int | None = Field(default=None, ge=2, le=12)
    repeat_motivation: str | None = None
    repeat_anchors: list[AudioTimingAnchor] = Field(default_factory=list)
    fade_in_seconds: float | None = Field(default=None, ge=0.0, le=10.0)
    fade_out_seconds: float | None = Field(default=None, ge=0.0, le=10.0)
    crossfade_seconds: float | None = Field(default=None, ge=0.0, le=5.0)

    @model_validator(mode="after")
    def _validate_playback_contract(self) -> "AudioPlaybackIntent":
        if self.behavior == "one_shot" and self.allow_looping:
            raise ValueError("one_shot playback cannot enable allow_looping.")
        if self.behavior == "loop_or_extend":
            self.allow_looping = True
        if self.behavior == "repeated_events":
            if self.allow_looping:
                raise ValueError("repeated_events must use discrete narrative occurrences, not continuous looping.")
            if self.repeat_anchors:
                if len(self.repeat_anchors) < 2:
                    raise ValueError("repeated_events with repeat_anchors requires at least 2 anchors.")
                if self.repeat_count is not None and self.repeat_count != len(self.repeat_anchors):
                    raise ValueError(
                        f"repeated_events repeat_count ({self.repeat_count}) contradicts "
                        f"len(repeat_anchors) ({len(self.repeat_anchors)})."
                    )
                seen_keys: set[tuple[Any, ...]] = set()
                for idx, ra in enumerate(self.repeat_anchors, start=1):
                    if ra.kind in ("entire_video", "narrative_section"):
                        raise ValueError(
                            f"repeated_events repeat_anchors[{idx}] cannot use broad span kind '{ra.kind}'."
                        )
                    key = ra.identity_key()
                    if key in seen_keys:
                        raise ValueError(
                            f"repeated_events repeat_anchors[{idx}] duplicates an earlier occurrence; "
                            "each repeated event anchor must be distinguishable."
                        )
                    seen_keys.add(key)
                if self.repeat_count is None:
                    self.repeat_count = len(self.repeat_anchors)
            elif self.repeat_count is None:
                raise ValueError(
                    "repeated_events requires repeat_count >= 2 or at least 2 explicit repeat_anchors."
                )
        else:
            if self.repeat_count is not None or self.repeat_anchors:
                raise ValueError(
                    f"repeat_count and repeat_anchors are only valid for behavior='repeated_events', not '{self.behavior}'."
                )
        if self.duration_mode == "bounded_seconds" and self.target_duration_seconds is None:
            raise ValueError("duration_mode='bounded_seconds' requires target_duration_seconds.")
        return self


class AudioIntention(BaseModel):
    """Canonical creative intention; may reference catalog IDs but never filenames or final timestamps."""

    model_config = ConfigDict(extra="ignore")

    intention_id: str = Field(
        description="Unique slug within the video (e.g. 'music_main', 'amb_coast_s1_s3', 'sfx_steps_b2_1')"
    )
    asset_type: AssetType = Field(description="'music', 'ambience', or 'sfx'")
    description: str = Field(
        description="Concise natural-language description of the intended sound or silence."
    )
    identity_tags: list[str] = Field(
        default_factory=list,
        description="Core factual sound identity tags (e.g. ['ocean', 'waves', 'shore']).",
    )
    moods: list[str] = Field(default_factory=list)
    environments: list[str] = Field(default_factory=list)
    events: list[str] = Field(default_factory=list)
    energy: AudioEnergy | None = None
    narrative_purpose: str = Field(default="", description="Why this sound or silence serves the story.")
    anchor: AudioTimingAnchor
    playback: AudioPlaybackIntent = Field(default_factory=AudioPlaybackIntent)
    prominence: AudioProminence = "subtle"
    allow_creative_substitution: bool = False
    context_constraints: list[str] = Field(
        default_factory=list,
        description="Contextual suitability constraints for this cue (merged with Video Bible constraints).",
    )
    # Optional catalog-aware planning fields. Legacy planner outputs remain valid.
    preferred_asset_id: str | None = None
    alternative_asset_ids: list[str] = Field(default_factory=list)
    sound_role: Literal[
        "foley", "ambience", "emotional_underscore", "emphasis", "transition",
        "reveal", "suspense", "release", "other",
    ] | None = None
    selection_mode: Literal["literal", "creative_substitution"] = "literal"
    selection_rationale: str = ""


class UnmatchedSoundOpportunity(BaseModel):
    """Important audible opportunity with no suitable eligible local asset."""

    model_config = ConfigDict(extra="ignore")

    opportunity_id: str
    asset_type: Literal["sfx", "ambience", "music"]
    sound_role: Literal[
        "foley", "ambience", "emotional_underscore", "emphasis", "transition",
        "reveal", "suspense", "release", "other",
    ] = "other"
    description: str
    narrative_purpose: str = ""
    anchor: AudioTimingAnchor
    reason_unmatched: str


# ---------------------------------------------------------------------------
# 3. Resolved Audio Plan & Non-Destructive Source Region Selection
# ---------------------------------------------------------------------------


class SourceRegionSelection(BaseModel):
    """Non-destructive source extraction region inside the selected library file.

    Strictly independent of final timeline placement (which is resolved in Phase 3D).
    """

    model_config = ConfigDict(extra="ignore")

    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    region_kind: SourceRegionKind = "full_asset"
    verification_status: RegionVerificationStatus = "verified"
    notes: str | None = None

    @model_validator(mode="after")
    def _validate_bounds(self) -> "SourceRegionSelection":
        if self.end_sec <= self.start_sec:
            raise ValueError(
                f"SourceRegionSelection end_sec ({self.end_sec}) must be strictly greater than start_sec ({self.start_sec})."
            )
        return self

    @property
    def duration_seconds(self) -> float:
        return round(self.end_sec - self.start_sec, 4)


class ResolvedPlaybackPlan(BaseModel):
    """Backend-determined technical playback parameters ready for Phase 3D timeline execution.

    Carries relative `prominence` rather than fixed final dB gains; Phase 3D computes final
    technical gain from measured source loudness/RMS/peak, narration level, prominence,
    headroom, concurrent layers, and ducking.
    """

    model_config = ConfigDict(extra="ignore")

    behavior: PlaybackBehavior
    duration_mode: DurationMode = "natural"
    source_region: SourceRegionSelection | None = None
    intended_duration_seconds: float | None = Field(default=None, gt=0.0)
    loop_strategy: LoopStrategy = "none"
    loop_verified: bool = False
    preserve_transient_decay: bool = True
    repeat_count: int | None = Field(default=None, ge=2, le=12)
    repeat_anchors: list[AudioTimingAnchor] = Field(default_factory=list)
    fade_in_seconds: float = Field(default=0.0, ge=0.0)
    fade_out_seconds: float = Field(default=0.0, ge=0.0)
    crossfade_seconds: float | None = Field(default=None, ge=0.0)
    prominence: AudioProminence = "subtle"


class ResolvedAssetSummary(BaseModel):
    """Compact server-authored metadata for a selected recording (no catalog duplication or absolute paths)."""

    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    description: str = ""
    asset_type: AssetType
    duration_seconds: float = Field(gt=0.0)
    license_id: str
    source_provider: str
    creator: str | None = None
    commercial_use_allowed: bool = True
    attribution_required: bool = False
    attribution_text: str | None = None
    eligible_for_production: bool = True
    preview_url: str


class AudioCandidateDiagnostic(BaseModel):
    """Bounded read-only resolver trace for one scored candidate."""

    model_config = ConfigDict(extra="ignore")

    asset_id: str
    name: str
    status: Literal["selected", "rejected_relevance", "rejected_context", "rejected_playback", "rejected_integrity", "ranked"]
    match_score: float | None = None
    factual_score: float | None = None
    coverage: float | None = None
    matched_terms: list[str] = Field(default_factory=list)
    lexical_overlap_terms: list[str] = Field(default_factory=list)
    rejection_reason: str | None = None


class ResolvedAudioItem(BaseModel):
    """Resolution outcome for one AudioIntention."""

    model_config = ConfigDict(extra="ignore")

    intention: AudioIntention
    status: ResolutionStatus
    selected_asset_id: str | None = None
    selected_asset_path: str | None = None
    selected_asset_checksum: str | None = None
    selected_asset_duration_seconds: float | None = None
    selected_asset_summary: ResolvedAssetSummary | None = None
    selection_rationale: str = ""
    match_score: float | None = None
    used_creative_substitution: bool = False
    playback_plan: ResolvedPlaybackPlan | None = None
    quality_warnings: list[str] = Field(default_factory=list)
    unresolved_reason: str | None = None
    discovery_attempted: bool = False
    discovery_note: str | None = None
    reused_previous_selection: bool = False
    candidate_diagnostics: list[AudioCandidateDiagnostic] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_relative_asset_path(self) -> "ResolvedAudioItem":
        if self.selected_asset_path is not None:
            raw = self.selected_asset_path.strip()
            if not raw:
                self.selected_asset_path = None
            else:
                if raw.startswith("/") or raw.startswith("\\") or (len(raw) >= 2 and raw[1] == ":"):
                    raise ValueError(
                        f"selected_asset_path must be a relative library path, not absolute: '{raw}'"
                    )
                if ".." in raw.replace("\\", "/").split("/"):
                    raise ValueError(
                        f"selected_asset_path cannot contain parent traversal ('..'): '{raw}'"
                    )
        return self


class ResolvedAudioPlan(BaseModel):
    """Canonical persisted resolved audio plan stored alongside storyboard output."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    resolution_mode: Literal["local_only", "local_first_no_provider", "local_first_auto_discovery"] = "local_only"
    auto_discovery_enabled: bool = False
    discovery_provider: str | None = None
    intentional_silence: bool = False
    resolved_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    context_constraints: list[str] = Field(default_factory=list)
    items: list[ResolvedAudioItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @property
    def resolved_items(self) -> list[ResolvedAudioItem]:
        return [it for it in self.items if it.status == "resolved"]

    @property
    def unresolved_items(self) -> list[ResolvedAudioItem]:
        return [it for it in self.items if it.status.startswith("unresolved_")]


# ---------------------------------------------------------------------------
# 4. Deterministic Validation & Helper Utilities
# ---------------------------------------------------------------------------


def intention_fingerprint(
    intention: AudioIntention,
    global_constraints: list[str] | None = None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint for an intention + effective context constraints."""
    payload = intention.model_dump(mode="json")
    payload["_effective_constraints"] = sorted(
        {c.strip().lower() for c in (global_constraints or []) if c and c.strip()}
        | {c.strip().lower() for c in (intention.context_constraints or []) if c and c.strip()}
    )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _count_phrase_occurrences(haystack: str, needle: str) -> int:
    """Count exact word-bounded normalized phrase occurrences without modifying text."""
    h = normalize_narration_text(haystack)
    n = normalize_narration_text(needle)
    if not h or not n:
        return 0
    pattern = re.compile(rf"(?<!\w){re.escape(n)}(?!\w)")
    return len(pattern.findall(h))


def _validate_single_anchor(
    anchor: AudioTimingAnchor,
    label: str,
    scene_map: dict[int, str],
    beat_map: dict[str, tuple[int, str]],
    full_narration: str,
) -> list[str]:
    """Validate one AudioTimingAnchor against storyboard scenes, beats, and verbatim narration."""
    errors: list[str] = []
    num_scenes = len(scene_map)

    if anchor.kind in ("scene_start", "scene_duration"):
        if anchor.scene_index not in scene_map:
            errors.append(
                f"{label}: scene_index {anchor.scene_index} does not exist (valid scenes: 1..{num_scenes})."
            )
    elif anchor.kind == "narrative_section":
        if anchor.scene_index not in scene_map:
            errors.append(
                f"{label}: narrative_section start scene_index {anchor.scene_index} does not exist (1..{num_scenes})."
            )
        if anchor.end_scene_index is not None and anchor.end_scene_index not in scene_map:
            errors.append(
                f"{label}: narrative_section end_scene_index {anchor.end_scene_index} does not exist (1..{num_scenes})."
            )
    elif anchor.kind in ("beat_start", "beat_duration"):
        bid = (anchor.beat_id or "").strip()
        if bid not in beat_map:
            errors.append(f"{label}: beat_id '{bid}' does not exist in storyboard.")
        elif anchor.scene_index is not None and beat_map[bid][0] != anchor.scene_index:
            errors.append(
                f"{label}: beat_id '{bid}' belongs to scene {beat_map[bid][0]}, not scene {anchor.scene_index}."
            )
    elif anchor.kind == "narration_phrase":
        phrase = (anchor.narration_phrase or "").strip()
        scope_text = full_narration
        scope_desc = "script narration"
        if anchor.beat_id and anchor.beat_id.strip():
            bid = anchor.beat_id.strip()
            if bid not in beat_map:
                errors.append(f"{label}: narration_phrase references non-existent beat_id '{bid}'.")
                return errors
            if anchor.scene_index is not None and beat_map[bid][0] != anchor.scene_index:
                errors.append(
                    f"{label}: narration_phrase beat_id '{bid}' belongs to scene {beat_map[bid][0]}, not scene {anchor.scene_index}."
                )
                return errors
            scope_text = beat_map[bid][1]
            scope_desc = f"beat '{bid}'"
        elif anchor.scene_index is not None:
            if anchor.scene_index not in scene_map:
                errors.append(
                    f"{label}: narration_phrase references non-existent scene_index {anchor.scene_index}."
                )
                return errors
            scope_text = scene_map[anchor.scene_index]
            scope_desc = f"scene {anchor.scene_index}"

        count = _count_phrase_occurrences(scope_text, phrase)
        if count == 0:
            errors.append(
                f"{label}: narration_phrase '{phrase}' was not found verbatim in {scope_desc}."
            )
        elif anchor.phrase_occurrence > count:
            errors.append(
                f"{label}: narration_phrase '{phrase}' occurrence {anchor.phrase_occurrence} exceeds "
                f"actual occurrences ({count}) in {scope_desc}."
            )

    return errors


def validate_audio_intentions(
    intentions: list[AudioIntention | dict[str, Any]],
    scenes: list[dict[str, Any]],
    script_narration: str = "",
) -> list[str]:
    """Validate audio intentions' IDs, timing anchors, and narration phrase references.

    Returns a list of concrete validation errors (empty list means all intentions are valid).
    Never modifies approved narration text.
    """
    errors: list[str] = []
    if not intentions:
        return errors

    scene_map: dict[int, str] = {}
    beat_map: dict[str, tuple[int, str]] = {}
    joined_parts: list[str] = []

    for idx, sc in enumerate(scenes, start=1):
        sc_idx = int(sc.get("index", idx)) if isinstance(sc, dict) else idx
        sc_narr = (sc.get("narration") if isinstance(sc, dict) else getattr(sc, "narration", "")) or ""
        scene_map[sc_idx] = sc_narr
        if sc_narr.strip():
            joined_parts.append(sc_narr.strip())
        beats = (sc.get("visual_beats") if isinstance(sc, dict) else getattr(sc, "visual_beats", [])) or []
        for b_order, b in enumerate(beats, start=1):
            b_id = (
                (b.get("id") if isinstance(b, dict) else getattr(b, "id", None))
                or f"beat_{sc_idx}_{b_order}"
            )
            b_narr = (
                (b.get("narration_text") if isinstance(b, dict) else getattr(b, "narration_text", None))
                or sc_narr
            )
            beat_map[str(b_id)] = (sc_idx, str(b_narr))

    full_narration = script_narration.strip() if script_narration and script_narration.strip() else " ".join(joined_parts)
    seen_ids: set[str] = set()

    for pos, raw in enumerate(intentions, start=1):
        try:
            intent = raw if isinstance(raw, AudioIntention) else AudioIntention.model_validate(raw)
        except Exception as exc:
            errors.append(f"Audio intention #{pos} schema invalid: {exc}")
            continue

        iid = intent.intention_id.strip()
        if not iid:
            errors.append(f"Audio intention #{pos} has an empty intention_id.")
        elif iid in seen_ids:
            errors.append(f"Duplicate audio intention_id '{iid}'.")
        else:
            seen_ids.add(iid)

        errors.extend(
            _validate_single_anchor(
                intent.anchor,
                label=f"Audio intention '{iid or pos}'",
                scene_map=scene_map,
                beat_map=beat_map,
                full_narration=full_narration,
            )
        )

        for r_idx, r_anchor in enumerate(intent.playback.repeat_anchors, start=1):
            errors.extend(
                _validate_single_anchor(
                    r_anchor,
                    label=f"Audio intention '{iid or pos}' repeat_anchor[{r_idx}]",
                    scene_map=scene_map,
                    beat_map=beat_map,
                    full_narration=full_narration,
                )
            )

    return errors


_MUSIC_PROSE_NON_IDENTITY_TOKENS: frozenset[str] = frozenset({
    "story", "stories", "account", "narrative", "narration", "voiceover",
    "video", "scene", "scenes", "beat", "beats", "section", "chapter",
    "opening", "middle", "ending", "resolution", "rescue", "survival",
    "journey", "expedition", "viewer", "viewers", "audience", "throughout",
    "entire", "overall", "gradual", "gradually", "lift", "shift", "shifts",
    "progression", "pacing", "pace", "pac", "measure", "measur", "measured",
    "support", "supports", "supporting", "overpower", "overpowering",
    "compete", "competing", "leave", "leaving", "space", "brief", "moment",
    "moments", "hard", "won", "tone", "tones", "score", "underscore",
    "soundtrack", "piece", "composition", "music", "musical", "character",
    "characteristics", "texture", "textures", "feel", "feeling", "style",
})


def _partition_music_characteristics(
    characteristics: list[str],
) -> tuple[list[str], list[str]]:
    """Separate concise positive musical characteristics from negative restrictions.

    - Negative requirements (e.g. 'No vocals', 'without percussion') are converted
      into explicit context constraints ('no_vocal', 'no_percussion') rather than
      positive identity_tags.
    - Concise 1-2 word musical tags (e.g. 'ambient', 'drone', 'solo cello') are
      preserved cleanly.
    - Verbose multi-word prose sentences have narrative filler stripped so prose
      never inflates positive search tags, while preserving meaningful musical
      characteristics (e.g. 'minimal', 'sustain', 'string', 'low', 'ambient', 'slow', 'gentle').
    """
    from app.audio.catalog import _normalize_token, split_positive_and_negated_terms

    pos_tags: list[str] = []
    pos_seen: set[str] = set()
    neg_constraints: list[str] = []
    neg_seen: set[str] = set()

    for raw_item in characteristics or []:
        text = str(raw_item or "").strip()
        if not text:
            continue
        pos_tokens, neg_tokens = split_positive_and_negated_terms(
            text,
            preserve_tokens={"ambient"},
            strip_media_filler=True,
        )
        # Preserve explicit negative constraints (canonicalized once per normalized stem as 'no_<stem>')
        for nt in sorted(neg_tokens):
            stem = _normalize_token(nt)
            if len(stem) >= 3 and stem not in _MUSIC_PROSE_NON_IDENTITY_TOKENS:
                c = f"no_{stem}"
                if c not in neg_seen:
                    neg_seen.add(c)
                    neg_constraints.append(c)

        if not pos_tokens:
            continue

        # Keep short clean tags (1-2 words with no negation) as concise tags;
        # decompose verbose descriptive prose into concise non-narrative musical tokens.
        word_count = len(re.findall(r"[A-Za-z0-9]+", text))
        if word_count <= 2 and not neg_tokens:
            clean = text.strip()
            key = clean.lower()
            if key not in pos_seen and key not in _MUSIC_PROSE_NON_IDENTITY_TOKENS:
                pos_seen.add(key)
                pos_tags.append(clean)
        else:
            for pt in pos_tokens:
                if pt in _MUSIC_PROSE_NON_IDENTITY_TOKENS:
                    continue
                if pt not in pos_seen:
                    pos_seen.add(pt)
                    pos_tags.append(pt)

    return pos_tags, neg_constraints


_FULL_VIDEO_MUSIC_SECTIONS: frozenset[str] = frozenset({
    "entire_video",
    "entire",
    "overall",
    "full_video",
    "full",
    "main",
    "all",
})


def _select_promotable_video_bible_music_cue(
    music_cues: list[MusicCueDirection],
) -> MusicCueDirection | None:
    """Select at most ONE Video Bible music cue when promoting to an `entire_video` fallback bed.

    Prevents multiple section-specific Video Bible music cues (e.g., 'opening', 'climax',
    'resolution') from being silently stacked simultaneously across the entire video.
    Section-specific music progressions should be emitted by the audio planner using
    `music_decision='custom_music'` with explicit `narrative_section` anchors.
    """
    if not music_cues:
        return None
    if len(music_cues) == 1:
        return music_cues[0]
    for cue in music_cues:
        norm_sec = re.sub(r"[^a-z0-9]+", "_", (cue.section or "").lower()).strip("_")
        if norm_sec in _FULL_VIDEO_MUSIC_SECTIONS:
            return cue
    return music_cues[0]


def build_effective_audio_intentions(
    storyboard_intentions: list[AudioIntention | dict[str, Any]],
    video_bible_audio_direction: AudioDirection | dict[str, Any] | None = None,
    *,
    allow_video_bible_music_promotion: bool = True,
) -> tuple[list[AudioIntention], list[str]]:
    """Combine Video Bible overall music direction with planned intentions without duplication.

    Rules:
    - Always preserves Video Bible `context_constraints` as global constraints.
    - If `allow_video_bible_music_promotion` is False (e.g. planner explicitly chose `omit_music`
      or `intentional_silence`), NEVER promotes Video Bible `music_cues`.
    - If Video Bible specifies `use_background_music=True` with `music_cues` AND planner did not
      already emit explicit `music` intentions (and promotion is allowed), promotes AT MOST ONE
      primary Video Bible music cue to `entire_video` (never stacking multiple section-specific
      cues simultaneously onto `entire_video`), cleanly separating concise musical characteristics
      from negative requirements and narrative prose.
    - If planner already emitted explicit `music` intentions, uses the planner's music intentions
      instead of duplicating Video Bible `music_cues`.
    - If Video Bible specifies `use_background_music=False`, emits no fallback music cues.
    """
    parsed_sb: list[AudioIntention] = [
        it if isinstance(it, AudioIntention) else AudioIntention.model_validate(it)
        for it in (storyboard_intentions or [])
    ]

    vb_dir: AudioDirection | None = None
    if isinstance(video_bible_audio_direction, AudioDirection):
        vb_dir = video_bible_audio_direction
    elif isinstance(video_bible_audio_direction, dict) and video_bible_audio_direction:
        vb_dir = AudioDirection.model_validate(video_bible_audio_direction)

    global_constraints: list[str] = []
    if vb_dir and vb_dir.context_constraints:
        global_constraints = [c.strip() for c in vb_dir.context_constraints if c and c.strip()]

    has_sb_music = any(it.asset_type == "music" for it in parsed_sb)
    combined: list[AudioIntention] = []

    if (
        allow_video_bible_music_promotion
        and vb_dir
        and vb_dir.use_background_music
        and vb_dir.music_cues
        and not has_sb_music
    ):
        existing_ids = {it.intention_id for it in parsed_sb}
        cue = _select_promotable_video_bible_music_cue(list(vb_dir.music_cues))
        if cue is not None:
            slug = re.sub(r"[^a-z0-9]+", "_", (cue.section or "entire_video").lower()).strip("_") or "entire_video"
            iid = f"music_{slug}"
            if iid in existing_ids:
                iid = f"{iid}_1"
            existing_ids.add(iid)

            desc = cue.description.strip() or (
                f"{', '.join(cue.moods)} {', '.join(cue.musical_characteristics)}".strip()
                or "Restrained instrumental background music"
            )
            concise_tags, derived_neg_constraints = _partition_music_characteristics(
                list(cue.musical_characteristics or [])
            )
            cue_constraints = list(global_constraints)
            existing_c_lower = {c.lower() for c in cue_constraints}
            for nc in derived_neg_constraints:
                if nc.lower() not in existing_c_lower:
                    cue_constraints.append(nc)
                    existing_c_lower.add(nc.lower())

            combined.append(
                AudioIntention(
                    intention_id=iid,
                    asset_type="music",
                    description=desc,
                    identity_tags=concise_tags,
                    moods=list(cue.moods),
                    energy=cue.energy,
                    narrative_purpose=f"Overall musical direction for {cue.section}",
                    anchor=AudioTimingAnchor(kind="entire_video"),
                    playback=AudioPlaybackIntent(
                        behavior="loop_or_extend",
                        duration_mode="match_anchor",
                        allow_looping=True,
                        fade_in_seconds=1.0,
                        fade_out_seconds=1.5,
                    ),
                    prominence=cue.prominence,
                    allow_creative_substitution=cue.allow_creative_substitution,
                    context_constraints=cue_constraints,
                )
            )

    combined.extend(parsed_sb)
    return combined, global_constraints
