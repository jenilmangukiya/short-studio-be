"""Deterministic Audio Timeline Resolution for Shorts Studio (Phase 3D.1).

Converts a canonical Phase 3C `ResolvedAudioPlan` + authoritative narration/alignment/scene/beat
timings into an ephemeral, deterministic `ExecutableAudioTimeline` ready for Phase 3D.2/3D.3
FFmpeg extraction, looping, loudness-aware gain balancing, and multi-bus mixing.

Design guarantees:
- Reuses authoritative voiceover/alignment/render timings (never estimated script duration).
- Maintains strict separation between source file coordinates (`source_start_sec..source_end_sec`)
  and final video timeline coordinates (`timeline_start_sec..timeline_end_sec`).
- Exact contiguous normalized-token narration phrase matching scoped to beat/scene/script
  with strict 1-based `phrase_occurrence` (zero approximate substring matching).
- Exact overlap-adjusted crossfade loop math: `D(N) = N * seg - (N - 1) * crossfade`.
- Discrete per-occurrence placements for `repeated_events` (never loops one-shots; refuses to
  invent evenly spaced times when explicit `repeat_anchors` are absent).
- Preserves natural transient decay across visual cuts; omits or safely fades cues near end of video
  without extending video duration or silently clipping meaningful transients.
- Carries creative `prominence` + measured `source_loudness` (zero fixed gain_db guesses).
- Verifies catalog eligibility and on-disk SHA-256 integrity before emitting any placement.
"""

from __future__ import annotations

import math
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.audio.catalog import AudioLibraryCatalog
from app.audio.planning import (
    AudioProminence,
    AudioTimingAnchor,
    LoopStrategy,
    PlaybackBehavior,
    ResolvedAudioItem,
    ResolvedAudioPlan,
)
from app.audio.types import AssetType, AudioAsset, AudioLoudness
from app.config import settings
from app.subtitles.alignment import compute_aligned_scene_timings
from app.subtitles.types import SubtitleResult

_TOKEN_RE = re.compile(r"[a-z0-9]+")

TimingSourceKind = Literal["aligned", "estimated", "render_frame_snapped"]

OmissionReasonCode = Literal[
    "intentionally_silent",
    "unresolved_in_plan",
    "asset_integrity_failed",
    "asset_ineligible",
    "missing_alignment",
    "anchor_not_found",
    "phrase_occurrence_not_found",
    "ambiguous_repeat_anchors",
    "out_of_timeline_bounds",
    "transient_clipped_by_end_boundary",
    "invalid_source_region",
    "zero_length_interval",
]


# ---------------------------------------------------------------------------
# 1. Authoritative Timing Context Inputs (Reusing Existing Voiceover/Render Timings)
# ---------------------------------------------------------------------------


class AlignedWordTiming(BaseModel):
    """One authoritative word timestamp from Vosk forced alignment."""

    model_config = ConfigDict(extra="ignore")

    text: str
    start: float = Field(ge=0.0)
    end: float = Field(ge=0.0)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class SceneTimingInterval(BaseModel):
    """Authoritative scene interval on the final continuous timeline."""

    model_config = ConfigDict(extra="ignore")

    scene_index: int = Field(ge=1)
    start_time: float = Field(ge=0.0)
    end_time: float = Field(gt=0.0)
    speech_start_time: float | None = Field(default=None, ge=0.0)
    speech_end_time: float | None = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def _check_bounds(self) -> "SceneTimingInterval":
        if self.end_time <= self.start_time:
            raise ValueError(
                f"Scene {self.scene_index} end_time ({self.end_time}) must be > start_time ({self.start_time})."
            )
        return self


class BeatTimingInterval(BaseModel):
    """Authoritative visual beat interval on the final continuous timeline."""

    model_config = ConfigDict(extra="ignore")

    beat_id: str
    scene_index: int = Field(ge=1)
    order: int = Field(ge=1)
    start_time: float = Field(ge=0.0)
    end_time: float = Field(gt=0.0)
    start_word_index: int | None = Field(default=None, ge=0)
    end_word_index: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check_bounds(self) -> "BeatTimingInterval":
        if self.end_time <= self.start_time:
            raise ValueError(
                f"Beat '{self.beat_id}' end_time ({self.end_time}) must be > start_time ({self.start_time})."
            )
        return self


class AudioTimingContext(BaseModel):
    """Authoritative timing snapshot derived from voiceover alignment and/or render allocations."""

    model_config = ConfigDict(extra="ignore")

    narration_duration_seconds: float = Field(gt=0.0)
    output_video_duration_seconds: float | None = Field(default=None, gt=0.0)
    scenes: list[SceneTimingInterval] = Field(default_factory=list)
    beats: list[BeatTimingInterval] = Field(default_factory=list)
    scene_words: dict[int, list[AlignedWordTiming]] = Field(default_factory=dict)
    timing_source: TimingSourceKind = "aligned"
    alignment_hash: str | None = None

    @property
    def effective_duration_seconds(self) -> float:
        """Authoritative timeline ceiling (frame-snapped output video duration when provided, else WAV duration)."""
        if self.output_video_duration_seconds is not None:
            return round(float(self.output_video_duration_seconds), 4)
        return round(float(self.narration_duration_seconds), 4)


def build_timing_context_from_alignment(
    scenes: list[dict[str, Any]],
    alignment: SubtitleResult,
    narration_duration_seconds: float,
    output_video_duration_seconds: float | None = None,
) -> AudioTimingContext:
    """Build an authoritative AudioTimingContext directly via `compute_aligned_scene_timings`."""
    aligned_scenes = compute_aligned_scene_timings(
        scenes=scenes,
        alignment=alignment,
        total_duration=narration_duration_seconds,
    )
    scene_intervals: list[SceneTimingInterval] = []
    beat_intervals: list[BeatTimingInterval] = []

    for sc in aligned_scenes:
        sc_idx = int(sc["index"])
        scene_intervals.append(
            SceneTimingInterval(
                scene_index=sc_idx,
                start_time=float(sc["start_time"]),
                end_time=float(sc["end_time"]),
                speech_start_time=float(sc["speech_start_time"]) if sc.get("speech_start_time") is not None else None,
                speech_end_time=float(sc["speech_end_time"]) if sc.get("speech_end_time") is not None else None,
            )
        )
        for b_pos, b in enumerate(sc.get("visual_beats") or [], start=1):
            beat_intervals.append(
                BeatTimingInterval(
                    beat_id=str(b.get("id") or f"beat_{sc_idx}_{b_pos}"),
                    scene_index=sc_idx,
                    order=int(b.get("order") or b_pos),
                    start_time=float(b["start_time"]),
                    end_time=float(b["end_time"]),
                    start_word_index=int(b["start_word_index"]) if b.get("start_word_index") is not None else None,
                    end_word_index=int(b["end_word_index"]) if b.get("end_word_index") is not None else None,
                )
            )

    scene_words: dict[int, list[AlignedWordTiming]] = {}
    for seg in alignment.segments:
        scene_words[int(seg.index)] = [
            AlignedWordTiming(
                text=str(w.text),
                start=float(w.start),
                end=float(w.end),
                confidence=float(w.confidence),
            )
            for w in (seg.words or [])
        ]

    return AudioTimingContext(
        narration_duration_seconds=round(float(narration_duration_seconds), 4),
        output_video_duration_seconds=(
            round(float(output_video_duration_seconds), 4)
            if output_video_duration_seconds is not None
            else None
        ),
        scenes=scene_intervals,
        beats=beat_intervals,
        scene_words=scene_words,
        timing_source="aligned",
        alignment_hash=alignment.alignment_hash,
    )


def build_timing_context_from_render_allocations(
    *,
    narration_duration_seconds: float,
    output_video_duration_seconds: float,
    scene_intervals: list[SceneTimingInterval],
    beat_intervals: list[BeatTimingInterval],
    alignment: SubtitleResult | None = None,
) -> AudioTimingContext:
    """Build an authoritative AudioTimingContext directly from render.py's frame-snapped allocations."""
    scene_words: dict[int, list[AlignedWordTiming]] = {}
    alignment_hash: str | None = None
    if alignment is not None:
        alignment_hash = alignment.alignment_hash
        for seg in alignment.segments:
            scene_words[int(seg.index)] = [
                AlignedWordTiming(
                    text=str(w.text),
                    start=float(w.start),
                    end=float(w.end),
                    confidence=float(w.confidence),
                )
                for w in (seg.words or [])
            ]

    return AudioTimingContext(
        narration_duration_seconds=round(float(narration_duration_seconds), 4),
        output_video_duration_seconds=round(float(output_video_duration_seconds), 4),
        scenes=list(scene_intervals),
        beats=list(beat_intervals),
        scene_words=scene_words,
        timing_source="render_frame_snapped",
        alignment_hash=alignment_hash,
    )


# ---------------------------------------------------------------------------
# 2. Canonical Executable Audio Timeline Contract (Phase 3D.1 Output -> 3D.2 Input)
# ---------------------------------------------------------------------------


class LoopExecutionPlan(BaseModel):
    """Exact deterministic loop and crossfade overlap schedule for Phase 3D.2 FFmpeg execution."""

    model_config = ConfigDict(extra="ignore")

    strategy: LoopStrategy = "none"
    loop_verified: bool = False
    cycle_count: int = Field(default=1, ge=1)
    source_segment_seconds: float = Field(gt=0.0)
    crossfade_seconds: float = Field(default=0.0, ge=0.0)
    effective_cycle_duration_seconds: float = Field(gt=0.0)
    final_trim_seconds: float = Field(gt=0.0)

    @model_validator(mode="after")
    def _validate_loop_math(self) -> "LoopExecutionPlan":
        if self.cycle_count > 1 and self.crossfade_seconds >= self.source_segment_seconds * 0.5:
            raise ValueError(
                f"crossfade_seconds ({self.crossfade_seconds}) must be < half of source_segment_seconds ({self.source_segment_seconds})."
            )
        if self.final_trim_seconds > self.effective_cycle_duration_seconds + 0.01:
            raise ValueError(
                f"final_trim_seconds ({self.final_trim_seconds}) exceeds effective_cycle_duration_seconds ({self.effective_cycle_duration_seconds})."
            )
        return self


class ExecutableAudioPlacement(BaseModel):
    """One concrete, non-destructive executable placement on the final output timeline.

    Carries independent source coordinates and timeline coordinates, validated fade/loop parameters,
    creative `prominence`, and measured `source_loudness` (no fixed dB mixing gains).
    """

    model_config = ConfigDict(extra="ignore")

    intention_id: str
    occurrence_id: str | None = None
    occurrence_index: int | None = Field(default=None, ge=1)
    asset_id: str
    asset_path: str
    asset_checksum: str
    asset_type: AssetType
    playback_behavior: PlaybackBehavior
    source_start_sec: float = Field(ge=0.0)
    source_end_sec: float = Field(gt=0.0)
    timeline_start_sec: float = Field(ge=0.0)
    timeline_end_sec: float = Field(gt=0.0)
    loop_plan: LoopExecutionPlan
    fade_in_seconds: float = Field(default=0.0, ge=0.0)
    fade_out_seconds: float = Field(default=0.0, ge=0.0)
    prominence: AudioProminence = "subtle"
    source_loudness: AudioLoudness | None = None
    anchor_summary: str = ""
    end_boundary_truncated: bool = False
    original_source_end_sec: float | None = None
    quality_warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_placement_bounds(self) -> "ExecutableAudioPlacement":
        raw_p = self.asset_path.strip()
        if raw_p.startswith("/") or raw_p.startswith("\\") or (len(raw_p) >= 2 and raw_p[1] == ":"):
            raise ValueError(f"asset_path must be relative, got absolute: '{raw_p}'")
        if ".." in raw_p.replace("\\", "/").split("/"):
            raise ValueError(f"asset_path cannot contain parent traversal: '{raw_p}'")
        if self.source_end_sec <= self.source_start_sec:
            raise ValueError(
                f"source_end_sec ({self.source_end_sec}) must be > source_start_sec ({self.source_start_sec})."
            )
        if self.timeline_end_sec <= self.timeline_start_sec:
            raise ValueError(
                f"timeline_end_sec ({self.timeline_end_sec}) must be > timeline_start_sec ({self.timeline_start_sec})."
            )
        dur = self.timeline_end_sec - self.timeline_start_sec
        if self.fade_in_seconds + self.fade_out_seconds > dur + 0.005:
            raise ValueError(
                f"Combined fades ({self.fade_in_seconds} + {self.fade_out_seconds}) exceed playback duration ({dur:.4f}s)."
            )
        return self

    @property
    def playback_duration_seconds(self) -> float:
        return round(self.timeline_end_sec - self.timeline_start_sec, 4)

    @property
    def source_duration_seconds(self) -> float:
        return round(self.source_end_sec - self.source_start_sec, 4)


class OmittedAudioCue(BaseModel):
    """Explicit record of an intentionally silent, unresolved, or omitted cue/occurrence."""

    model_config = ConfigDict(extra="ignore")

    intention_id: str
    occurrence_id: str | None = None
    reason_code: OmissionReasonCode
    reason: str


class ExecutableAudioTimeline(BaseModel):
    """Ephemeral deterministic audio execution plan ready for Phase 3D.2/3D.3 FFmpeg mixing."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    narration_duration_seconds: float = Field(gt=0.0)
    output_video_duration_seconds: float = Field(gt=0.0)
    timing_source: TimingSourceKind = "aligned"
    alignment_hash: str | None = None
    placements: list[ExecutableAudioPlacement] = Field(default_factory=list)
    omitted_cues: list[OmittedAudioCue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 3. Deterministic Helper Functions (Loop Math, Phrase Alignment, Fade Clamping)
# ---------------------------------------------------------------------------


def compute_crossfade_loop_plan(
    *,
    source_segment_seconds: float,
    required_duration_seconds: float,
    requested_crossfade_seconds: float | None,
    loop_verified: bool,
) -> tuple[LoopExecutionPlan, list[str]]:
    """Compute exact overlap-adjusted cycle counts for continuous crossfade looping.

    Formula:
        effective_duration(N) = N * seg - (N - 1) * xfade
                              = seg + (N - 1) * (seg - xfade)

    Example: 3 cycles of 10.0s with 1.0s crossfade -> 30.0 - 2.0 = 28.0s effective duration.
    """
    notes: list[str] = []
    seg = round(float(source_segment_seconds), 4)
    req = round(float(required_duration_seconds), 4)

    if seg <= 0.0:
        raise ValueError(f"source_segment_seconds must be > 0, got {seg}")

    if req <= seg + 0.0005:
        trim_dur = round(min(seg, req), 4)
        return (
            LoopExecutionPlan(
                strategy="none",
                loop_verified=loop_verified,
                cycle_count=1,
                source_segment_seconds=seg,
                crossfade_seconds=0.0,
                effective_cycle_duration_seconds=seg,
                final_trim_seconds=trim_dur,
            ),
            notes,
        )

    # Ensure crossfade is strictly shorter than half the source segment so adjacent overlaps never collide
    max_safe_xf = round(seg * 0.40, 4)
    raw_xf = 0.0 if requested_crossfade_seconds is None else max(0.0, float(requested_crossfade_seconds))
    if raw_xf > max_safe_xf:
        notes.append(
            f"Clamped crossfade_seconds from {raw_xf:.2f}s to {max_safe_xf:.2f}s to remain strictly shorter than source segment ({seg:.2f}s)."
        )
        xf = max_safe_xf
    else:
        xf = round(raw_xf, 4)

    net_step = seg - xf
    if net_step <= 0.01:
        xf = 0.0
        net_step = seg

    extra_needed = max(0.0, req - seg)
    cycles = 1 + int(math.ceil((extra_needed - 1e-9) / net_step))
    effective_dur = round(cycles * seg - (cycles - 1) * xf, 4)

    return (
        LoopExecutionPlan(
            strategy="crossfade_loop",
            loop_verified=loop_verified,
            cycle_count=cycles,
            source_segment_seconds=seg,
            crossfade_seconds=xf,
            effective_cycle_duration_seconds=effective_dur,
            final_trim_seconds=req,
        ),
        notes,
    )


def _clamp_fades_for_duration(
    fade_in: float,
    fade_out: float,
    playback_duration: float,
    *,
    is_short_transient: bool,
) -> tuple[float, float, list[str]]:
    """Validate and clamp fade durations so fades are non-negative and never silence short sounds."""
    notes: list[str] = []
    fi = max(0.0, float(fade_in))
    fo = max(0.0, float(fade_out))
    dur = max(0.001, float(playback_duration))

    # Protect short transient attack from unintended long fade-in
    if is_short_transient and fi > min(0.05, dur * 0.15):
        clamped_fi = round(min(0.02, dur * 0.1), 4)
        notes.append(
            f"Reduced transient fade_in from {fi:.2f}s to {clamped_fi:.3f}s to preserve natural attack."
        )
        fi = clamped_fi

    max_combined = round(dur * 0.80, 4)
    if fi + fo > max_combined and (fi + fo) > 0.0:
        scale = max_combined / (fi + fo)
        new_fi = round(fi * scale, 4)
        new_fo = round(fo * scale, 4)
        notes.append(
            f"Scaled fades from ({fi:.2f}s, {fo:.2f}s) to ({new_fi:.3f}s, {new_fo:.3f}s) to fit {dur:.3f}s playback."
        )
        fi, fo = new_fi, new_fo

    return round(fi, 4), round(fo, 4), notes


def _tokenize_phrase(text: str) -> list[str]:
    """Normalize text into exact alphanumeric word tokens matching Vosk punctuation normalization."""
    return _TOKEN_RE.findall((text or "").lower())


def _flatten_aligned_tokens(
    words: list[AlignedWordTiming],
) -> list[tuple[str, float, float]]:
    """Expand aligned words into `(norm_token, word_start, word_end)` entries preserving exact timestamps."""
    flat: list[tuple[str, float, float]] = []
    for w in words:
        sub_tokens = _tokenize_phrase(w.text)
        for tok in sub_tokens:
            flat.append((tok, float(w.start), float(w.end)))
    return flat


# ---------------------------------------------------------------------------
# 4. Deterministic AudioTimelineResolver
# ---------------------------------------------------------------------------


class AudioTimelineResolver:
    """Resolves a canonical ResolvedAudioPlan + AudioTimingContext into an ExecutableAudioTimeline."""

    # Minimum fraction of a one-shot transient that must fit before video end when preserve_transient_decay=True.
    # Tightened in Phase 3D.2 so meaningful transient body/decay is not heavily truncated; Phase 3D.2
    # AudioProcessor additionally inspects actual decoded tail energy whenever end_boundary_truncated=True.
    MIN_END_TRANSIENT_RATIO_SHORT = 0.85  # <= 1.5s short transients
    MIN_END_TRANSIENT_RATIO_LONG = 0.80   # > 1.5s longer one-shots

    def __init__(
        self,
        catalog: AudioLibraryCatalog | None = None,
        verify_asset_checksums: bool = True,
    ) -> None:
        self.catalog = catalog or AudioLibraryCatalog(settings.resolved_audio_library_dir)
        self.verify_asset_checksums = bool(verify_asset_checksums)

    def resolve_timeline(
        self,
        resolved_plan: ResolvedAudioPlan | dict[str, Any],
        timing: AudioTimingContext,
    ) -> ExecutableAudioTimeline:
        """Deterministically resolve all audio items onto the authoritative final timeline."""
        plan = (
            resolved_plan
            if isinstance(resolved_plan, ResolvedAudioPlan)
            else ResolvedAudioPlan.model_validate(resolved_plan)
        )

        effective_dur = timing.effective_duration_seconds
        scenes_by_idx = {s.scene_index: s for s in timing.scenes}
        beats_by_id = {b.beat_id: b for b in timing.beats}

        placements: list[ExecutableAudioPlacement] = []
        omitted: list[OmittedAudioCue] = []
        warnings: list[str] = []

        for item in plan.items:
            iid = item.intention.intention_id

            # 1. Explicit intentional silence
            if item.status == "omitted_silence" or item.intention.playback.behavior == "silence":
                omitted.append(
                    OmittedAudioCue(
                        intention_id=iid,
                        reason_code="intentionally_silent",
                        reason="Intentional creative silence preserved.",
                    )
                )
                continue

            # 2. Unresolved items from Phase 3C stay explicitly omitted
            if item.status != "resolved" or not item.selected_asset_id or item.playback_plan is None:
                omitted.append(
                    OmittedAudioCue(
                        intention_id=iid,
                        reason_code="unresolved_in_plan",
                        reason=item.unresolved_reason or f"Item was not resolved in audio plan (status={item.status}).",
                    )
                )
                continue

            # 3. Verify asset eligibility & SHA-256 disk integrity at timeline boundary
            asset, asset_err_code, asset_err_msg = self._verify_asset_integrity(item)
            if asset is None:
                omitted.append(
                    OmittedAudioCue(
                        intention_id=iid,
                        reason_code=asset_err_code or "asset_integrity_failed",
                        reason=asset_err_msg or f"Asset '{item.selected_asset_id}' failed pre-execution verification.",
                    )
                )
                warnings.append(asset_err_msg or f"Omitted '{iid}': asset integrity verification failed.")
                continue

            # 4. Validate source region bounds against actual asset duration
            src_region = item.playback_plan.source_region
            if src_region is not None:
                base_src_start = float(src_region.start_sec)
                base_src_end = float(src_region.end_sec)
            else:
                base_src_start = 0.0
                base_src_end = float(asset.technical.duration_seconds)

            if (
                base_src_start < 0.0
                or base_src_end <= base_src_start
                or base_src_end > asset.technical.duration_seconds + 0.05
            ):
                omitted.append(
                    OmittedAudioCue(
                        intention_id=iid,
                        reason_code="invalid_source_region",
                        reason=(
                            f"Source region [{base_src_start:.3f}, {base_src_end:.3f}] is out of bounds "
                            f"for asset '{asset.id}' (duration={asset.technical.duration_seconds:.3f}s)."
                        ),
                    )
                )
                continue
            base_src_end = min(base_src_end, float(asset.technical.duration_seconds))

            # 5. Dispatch by playback behavior
            behavior = item.playback_plan.behavior
            if behavior == "repeated_events":
                rep_placements, rep_omitted, rep_warnings = self._resolve_repeated_events(
                    item=item,
                    asset=asset,
                    base_src_start=base_src_start,
                    base_src_end=base_src_end,
                    timing=timing,
                    scenes_by_idx=scenes_by_idx,
                    beats_by_id=beats_by_id,
                    effective_dur=effective_dur,
                )
                placements.extend(rep_placements)
                omitted.extend(rep_omitted)
                warnings.extend(rep_warnings)
            else:
                pl, om, ws = self._resolve_single_item(
                    item=item,
                    asset=asset,
                    anchor=item.intention.anchor,
                    base_src_start=base_src_start,
                    base_src_end=base_src_end,
                    timing=timing,
                    scenes_by_idx=scenes_by_idx,
                    beats_by_id=beats_by_id,
                    effective_dur=effective_dur,
                    occurrence_id=None,
                    occurrence_index=None,
                )
                if pl is not None:
                    placements.append(pl)
                if om is not None:
                    omitted.append(om)
                warnings.extend(ws)

        # Deterministic ordering: timeline_start_sec asc, asset_type priority (music, ambience, sfx), intention_id, occurrence_index
        type_order = {"music": 0, "ambience": 1, "sfx": 2}
        placements.sort(
            key=lambda p: (
                p.timeline_start_sec,
                type_order.get(p.asset_type, 3),
                p.intention_id,
                p.occurrence_index or 0,
            )
        )

        return ExecutableAudioTimeline(
            schema_version=1,
            narration_duration_seconds=round(float(timing.narration_duration_seconds), 4),
            output_video_duration_seconds=round(float(effective_dur), 4),
            timing_source=timing.timing_source,
            alignment_hash=timing.alignment_hash,
            placements=placements,
            omitted_cues=omitted,
            warnings=warnings,
        )

    def _verify_asset_integrity(
        self,
        item: ResolvedAudioItem,
    ) -> tuple[AudioAsset | None, OmissionReasonCode | None, str | None]:
        """Verify catalog presence, production eligibility, path safety, and exact SHA-256 checksum."""
        asset_id = item.selected_asset_id
        if not asset_id:
            return None, "unresolved_in_plan", "Missing selected_asset_id."

        asset = self.catalog.get(asset_id)
        if asset is None:
            return None, "asset_integrity_failed", f"Selected asset '{asset_id}' not found in audio catalog."

        if not asset.is_eligible_for_production:
            return None, "asset_ineligible", f"Selected asset '{asset_id}' is not eligible for production."

        if self.verify_asset_checksums:
            val = self.catalog.validator.validate_asset(asset, check_file_on_disk=True)
            if not val.is_valid:
                return (
                    None,
                    "asset_integrity_failed",
                    f"Selected asset '{asset_id}' failed disk/checksum validation: {'; '.join(val.errors)}",
                )
            if item.selected_asset_checksum and asset.technical.checksum != item.selected_asset_checksum:
                return (
                    None,
                    "asset_integrity_failed",
                    f"Selected asset '{asset_id}' checksum mismatch "
                    f"(plan={item.selected_asset_checksum[:12]}, disk={asset.technical.checksum[:12]}).",
                )

        return asset, None, None

    def _resolve_anchor(
        self,
        anchor: AudioTimingAnchor,
        timing: AudioTimingContext,
        scenes_by_idx: dict[int, SceneTimingInterval],
        beats_by_id: dict[str, BeatTimingInterval],
        effective_dur: float,
    ) -> tuple[float | None, float | None, bool, str, OmissionReasonCode | None, str | None]:
        """Resolve a symbolic AudioTimingAnchor to concrete coordinates.

        Returns:
            (start_sec, end_sec_or_none, is_span_anchor, summary, error_code, error_message)
        """
        offset = float(anchor.offset_seconds or 0.0)

        if anchor.kind == "entire_video":
            start = round(0.0 + offset, 4)
            end = round(effective_dur, 4)
            return start, end, True, f"entire_video+{offset:.2f}s" if offset else "entire_video", None, None

        if anchor.kind == "narrative_section":
            s_start = scenes_by_idx.get(anchor.scene_index or -1)
            s_end = scenes_by_idx.get(anchor.end_scene_index or -1)
            if s_start is None or s_end is None:
                return (
                    None, None, True, "",
                    "anchor_not_found",
                    f"narrative_section scenes {anchor.scene_index}..{anchor.end_scene_index} not found in authoritative timings.",
                )
            start = round(s_start.start_time + offset, 4)
            end = round(s_end.end_time, 4)
            return start, end, True, f"scenes_{anchor.scene_index}_to_{anchor.end_scene_index}", None, None

        if anchor.kind == "scene_start":
            sc = scenes_by_idx.get(anchor.scene_index or -1)
            if sc is None:
                return None, None, False, "", "anchor_not_found", f"scene_index {anchor.scene_index} not found."
            start = round(sc.start_time + offset, 4)
            return start, None, False, f"scene_{anchor.scene_index}_start", None, None

        if anchor.kind == "scene_duration":
            sc = scenes_by_idx.get(anchor.scene_index or -1)
            if sc is None:
                return None, None, True, "", "anchor_not_found", f"scene_index {anchor.scene_index} not found."
            start = round(sc.start_time + offset, 4)
            end = round(sc.end_time, 4)
            return start, end, True, f"scene_{anchor.scene_index}_duration", None, None

        if anchor.kind == "beat_start":
            bid = (anchor.beat_id or "").strip()
            bt = beats_by_id.get(bid)
            if bt is None:
                return None, None, False, "", "anchor_not_found", f"beat_id '{bid}' not found in authoritative beat timings."
            if anchor.scene_index is not None and bt.scene_index != anchor.scene_index:
                return (
                    None, None, False, "",
                    "anchor_not_found",
                    f"beat_id '{bid}' belongs to scene {bt.scene_index}, not scene {anchor.scene_index}.",
                )
            start = round(bt.start_time + offset, 4)
            return start, None, False, f"beat_{bid}_start", None, None

        if anchor.kind == "beat_duration":
            bid = (anchor.beat_id or "").strip()
            bt = beats_by_id.get(bid)
            if bt is None:
                return None, None, True, "", "anchor_not_found", f"beat_id '{bid}' not found in authoritative beat timings."
            if anchor.scene_index is not None and bt.scene_index != anchor.scene_index:
                return (
                    None, None, True, "",
                    "anchor_not_found",
                    f"beat_id '{bid}' belongs to scene {bt.scene_index}, not scene {anchor.scene_index}.",
                )
            start = round(bt.start_time + offset, 4)
            end = round(bt.end_time, 4)
            return start, end, True, f"beat_{bid}_duration", None, None

        if anchor.kind == "narration_phrase":
            return self._resolve_narration_phrase_anchor(anchor, timing, scenes_by_idx, beats_by_id)

        return None, None, False, "", "anchor_not_found", f"Unsupported anchor kind '{anchor.kind}'."

    def _resolve_narration_phrase_anchor(
        self,
        anchor: AudioTimingAnchor,
        timing: AudioTimingContext,
        scenes_by_idx: dict[int, SceneTimingInterval],
        beats_by_id: dict[str, BeatTimingInterval],
    ) -> tuple[float | None, float | None, bool, str, OmissionReasonCode | None, str | None]:
        """Exact contiguous normalized-token narration phrase lookup using authoritative word timestamps."""
        if not timing.scene_words:
            return (
                None, None, False, "",
                "missing_alignment",
                f"Cannot resolve narration_phrase '{anchor.narration_phrase}': word-level alignment is unavailable.",
            )

        phrase_tokens = _tokenize_phrase(anchor.narration_phrase or "")
        if not phrase_tokens:
            return None, None, False, "", "phrase_occurrence_not_found", "Empty normalized narration_phrase."

        scoped_words: list[AlignedWordTiming] = []
        scope_label = "script"

        if anchor.beat_id and anchor.beat_id.strip():
            bid = anchor.beat_id.strip()
            bt = beats_by_id.get(bid)
            if bt is None:
                return None, None, False, "", "anchor_not_found", f"beat_id '{bid}' not found."
            if anchor.scene_index is not None and bt.scene_index != anchor.scene_index:
                return (
                    None, None, False, "",
                    "anchor_not_found",
                    f"beat_id '{bid}' belongs to scene {bt.scene_index}, not scene {anchor.scene_index}.",
                )
            seg_words = timing.scene_words.get(bt.scene_index) or []
            if not seg_words:
                return (
                    None, None, False, "",
                    "missing_alignment",
                    f"No aligned words available for scene {bt.scene_index} (beat '{bid}').",
                )
            if bt.start_word_index is not None and bt.end_word_index is not None:
                scoped_words = seg_words[bt.start_word_index : bt.end_word_index + 1]
            else:
                scoped_words = [
                    w for w in seg_words
                    if w.start >= bt.start_time - 0.05 and w.end <= bt.end_time + 0.05
                ]
            scope_label = f"beat:{bid}"
        elif anchor.scene_index is not None:
            if anchor.scene_index not in scenes_by_idx and anchor.scene_index not in timing.scene_words:
                return None, None, False, "", "anchor_not_found", f"scene_index {anchor.scene_index} not found."
            scoped_words = timing.scene_words.get(anchor.scene_index) or []
            if not scoped_words:
                return (
                    None, None, False, "",
                    "missing_alignment",
                    f"No aligned words available for scene {anchor.scene_index}.",
                )
            scope_label = f"scene:{anchor.scene_index}"
        else:
            for sc_idx in sorted(timing.scene_words.keys()):
                scoped_words.extend(timing.scene_words[sc_idx])

        flat = _flatten_aligned_tokens(scoped_words)
        p_len = len(phrase_tokens)
        matches: list[tuple[float, float]] = []

        idx = 0
        while idx <= len(flat) - p_len:
            if all(flat[idx + k][0] == phrase_tokens[k] for k in range(p_len)):
                p_start = flat[idx][1]
                p_end = flat[idx + p_len - 1][2]
                matches.append((p_start, p_end))
                idx += p_len  # non-overlapping exact occurrences
            else:
                idx += 1

        occ = anchor.phrase_occurrence
        if occ > len(matches):
            return (
                None, None, False, "",
                "phrase_occurrence_not_found",
                f"Narration phrase '{anchor.narration_phrase}' occurrence #{occ} not found in {scope_label} "
                f"(found {len(matches)} exact aligned match(es)).",
            )

        raw_start, raw_end = matches[occ - 1]
        offset = float(anchor.offset_seconds or 0.0)
        start = round(raw_start + offset, 4)
        end = round(raw_end + offset, 4)
        summary = f"phrase:'{anchor.narration_phrase}'#{occ}({scope_label})"
        return start, end, False, summary, None, None

    def _resolve_repeated_events(
        self,
        *,
        item: ResolvedAudioItem,
        asset: AudioAsset,
        base_src_start: float,
        base_src_end: float,
        timing: AudioTimingContext,
        scenes_by_idx: dict[int, SceneTimingInterval],
        beats_by_id: dict[str, BeatTimingInterval],
        effective_dur: float,
    ) -> tuple[list[ExecutableAudioPlacement], list[OmittedAudioCue], list[str]]:
        """Resolve repeated_events into independent discrete placements (never looping or arbitrary spacing)."""
        iid = item.intention.intention_id
        pb = item.playback_plan
        assert pb is not None

        if not pb.repeat_anchors or len(pb.repeat_anchors) < 2:
            return (
                [],
                [
                    OmittedAudioCue(
                        intention_id=iid,
                        reason_code="ambiguous_repeat_anchors",
                        reason=(
                            f"repeated_events intention '{iid}' lacks explicit per-occurrence repeat_anchors; "
                            "refusing to invent arbitrary evenly spaced timestamps."
                        ),
                    )
                ],
                [f"Omitted '{iid}': missing explicit repeat_anchors for repeated_events."],
            )

        placements: list[ExecutableAudioPlacement] = []
        omitted: list[OmittedAudioCue] = []
        warnings: list[str] = []

        for occ_idx, occ_anchor in enumerate(pb.repeat_anchors, start=1):
            occ_id = f"{iid}_occ_{occ_idx}"
            pl, om, ws = self._resolve_single_item(
                item=item,
                asset=asset,
                anchor=occ_anchor,
                base_src_start=base_src_start,
                base_src_end=base_src_end,
                timing=timing,
                scenes_by_idx=scenes_by_idx,
                beats_by_id=beats_by_id,
                effective_dur=effective_dur,
                occurrence_id=occ_id,
                occurrence_index=occ_idx,
            )
            if pl is not None:
                placements.append(pl)
            if om is not None:
                omitted.append(om)
            warnings.extend(ws)

        return placements, omitted, warnings

    def _resolve_single_item(
        self,
        *,
        item: ResolvedAudioItem,
        asset: AudioAsset,
        anchor: AudioTimingAnchor,
        base_src_start: float,
        base_src_end: float,
        timing: AudioTimingContext,
        scenes_by_idx: dict[int, SceneTimingInterval],
        beats_by_id: dict[str, BeatTimingInterval],
        effective_dur: float,
        occurrence_id: str | None,
        occurrence_index: int | None,
    ) -> tuple[ExecutableAudioPlacement | None, OmittedAudioCue | None, list[str]]:
        """Resolve a single intention (or one occurrence of repeated_events) into an ExecutableAudioPlacement."""
        iid = item.intention.intention_id
        pb = item.playback_plan
        assert pb is not None

        a_start, a_end, is_span, anchor_summary, err_code, err_msg = self._resolve_anchor(
            anchor, timing, scenes_by_idx, beats_by_id, effective_dur
        )
        if err_code is not None or a_start is None:
            return (
                None,
                OmittedAudioCue(
                    intention_id=iid,
                    occurrence_id=occurrence_id,
                    reason_code=err_code or "anchor_not_found",
                    reason=err_msg or f"Failed to resolve timing anchor for '{iid}'.",
                ),
                [],
            )

        src_avail = round(base_src_end - base_src_start, 4)
        if src_avail <= 0.0:
            return (
                None,
                OmittedAudioCue(
                    intention_id=iid,
                    occurrence_id=occurrence_id,
                    reason_code="invalid_source_region",
                    reason=f"Zero-length source region for asset '{asset.id}'.",
                ),
                [],
            )

        local_warnings: list[str] = list(item.quality_warnings or [])
        plan_warnings: list[str] = []
        behavior = pb.behavior
        duration_mode = pb.duration_mode

        # ------------------------------------------------------------------
        # Case A: One-shot / Repeated individual SFX
        # Preserves natural attack, body, and decay; allowed to decay across visual cuts.
        # ------------------------------------------------------------------
        if behavior in ("one_shot", "repeated_events"):
            tl_start = a_start
            if tl_start < 0.0:
                if abs(tl_start) <= 0.15:
                    local_warnings.append(
                        f"Negative offset placed onset at {tl_start:.3f}s; clamped safely to 0.0s."
                    )
                    tl_start = 0.0
                else:
                    return (
                        None,
                        OmittedAudioCue(
                            intention_id=iid,
                            occurrence_id=occurrence_id,
                            reason_code="out_of_timeline_bounds",
                            reason=f"Event onset ({tl_start:.3f}s) falls before timeline start 0.0s.",
                        ),
                        [],
                    )
            if tl_start >= effective_dur:
                return (
                    None,
                    OmittedAudioCue(
                        intention_id=iid,
                        occurrence_id=occurrence_id,
                        reason_code="out_of_timeline_bounds",
                        reason=f"Event onset ({tl_start:.3f}s) is at or past output video end ({effective_dur:.3f}s).",
                    ),
                    [],
                )

            # Determine natural source span (do not compress transient into narration phrase duration!)
            if duration_mode == "bounded_seconds" and not pb.preserve_transient_decay and pb.intended_duration_seconds:
                desired_dur = min(src_avail, float(pb.intended_duration_seconds))
            else:
                desired_dur = src_avail

            remaining = round(effective_dur - tl_start, 4)
            end_truncated = False
            orig_src_end: float | None = None
            if desired_dur <= remaining + 0.0005:
                play_dur = round(min(desired_dur, remaining), 4)
                src_end = round(base_src_start + play_dur, 4)
                fade_out = pb.fade_out_seconds
            else:
                # Near video end: protect meaningful transient body & decay rather than allowing heavy truncation!
                ratio = (
                    self.MIN_END_TRANSIENT_RATIO_SHORT
                    if desired_dur <= 1.5
                    else self.MIN_END_TRANSIENT_RATIO_LONG
                )
                min_acceptable = max(desired_dur * ratio, 0.50 if desired_dur > 1.5 else desired_dur * ratio)
                if pb.preserve_transient_decay and remaining < min_acceptable:
                    return (
                        None,
                        OmittedAudioCue(
                            intention_id=iid,
                            occurrence_id=occurrence_id,
                            reason_code="transient_clipped_by_end_boundary",
                            reason=(
                                f"Transient sound '{asset.id}' ({desired_dur:.2f}s) at {tl_start:.2f}s has only "
                                f"{remaining:.2f}s remaining before video end ({effective_dur:.2f}s, "
                                f"requiring >= {min_acceptable:.2f}s); omitted to preserve transient integrity."
                            ),
                        ),
                        [],
                    )
                end_truncated = True
                orig_src_end = round(base_src_start + desired_dur, 4)
                play_dur = remaining
                src_end = round(base_src_start + play_dur, 4)
                fade_out = max(pb.fade_out_seconds, round(min(0.15, play_dur * 0.2), 4))
                local_warnings.append(
                    f"Event tail clamped to video end ({effective_dur:.3f}s) with {fade_out:.2f}s safety fade-out "
                    "(pending decoded tail-energy verification in AudioProcessor)."
                )

            tl_end = round(tl_start + play_dur, 4)
            fi, fo, fade_notes = _clamp_fades_for_duration(
                pb.fade_in_seconds,
                fade_out,
                play_dur,
                is_short_transient=(play_dur <= 1.5 and pb.preserve_transient_decay),
            )
            local_warnings.extend(fade_notes)

            loop_plan = LoopExecutionPlan(
                strategy="none",
                loop_verified=False,
                cycle_count=1,
                source_segment_seconds=play_dur,
                crossfade_seconds=0.0,
                effective_cycle_duration_seconds=play_dur,
                final_trim_seconds=play_dur,
            )
            return (
                ExecutableAudioPlacement(
                    intention_id=iid,
                    occurrence_id=occurrence_id,
                    occurrence_index=occurrence_index,
                    asset_id=asset.id,
                    asset_path=asset.technical.path,
                    asset_checksum=asset.technical.checksum,
                    asset_type=asset.asset_type,
                    playback_behavior=behavior,
                    source_start_sec=round(base_src_start, 4),
                    source_end_sec=src_end,
                    timeline_start_sec=round(tl_start, 4),
                    timeline_end_sec=tl_end,
                    loop_plan=loop_plan,
                    fade_in_seconds=fi,
                    fade_out_seconds=fo,
                    prominence=pb.prominence,
                    source_loudness=asset.technical.loudness,
                    anchor_summary=anchor_summary,
                    end_boundary_truncated=end_truncated,
                    original_source_end_sec=orig_src_end,
                    quality_warnings=local_warnings,
                ),
                None,
                plan_warnings,
            )

        # ------------------------------------------------------------------
        # Case B: Partial Excerpt (bounded portion of a longer recording)
        # Source extraction [source_start_sec, source_end_sec] is independent of timeline placement.
        # ------------------------------------------------------------------
        if behavior == "partial_excerpt":
            if a_start < 0.0:
                local_warnings.append(
                    f"Partial excerpt start ({a_start:.3f}s) clamped to 0.0s."
                )
            tl_start = max(0.0, a_start)
            if tl_start >= effective_dur:
                return (
                    None,
                    OmittedAudioCue(
                        intention_id=iid,
                        occurrence_id=occurrence_id,
                        reason_code="out_of_timeline_bounds",
                        reason=f"Partial excerpt start ({tl_start:.3f}s) is past output duration ({effective_dur:.3f}s).",
                    ),
                    [],
                )

            if duration_mode == "bounded_seconds" and pb.intended_duration_seconds is not None:
                req_dur = float(pb.intended_duration_seconds)
            elif duration_mode == "match_anchor" and is_span and a_end is not None:
                req_dur = min(effective_dur, a_end) - tl_start
            else:
                req_dur = src_avail

            remaining = effective_dur - tl_start
            play_dur = round(min(req_dur, src_avail, remaining), 4)
            if play_dur <= 0.01:
                return (
                    None,
                    OmittedAudioCue(
                        intention_id=iid,
                        occurrence_id=occurrence_id,
                        reason_code="zero_length_interval",
                        reason=f"Partial excerpt '{iid}' resolved to zero/negligible duration ({play_dur:.4f}s).",
                    ),
                    [],
                )

            src_end = round(base_src_start + play_dur, 4)
            tl_end = round(tl_start + play_dur, 4)
            fi, fo, fade_notes = _clamp_fades_for_duration(
                pb.fade_in_seconds,
                pb.fade_out_seconds,
                play_dur,
                is_short_transient=False,
            )
            local_warnings.extend(fade_notes)

            loop_plan = LoopExecutionPlan(
                strategy="none",
                loop_verified=False,
                cycle_count=1,
                source_segment_seconds=play_dur,
                crossfade_seconds=0.0,
                effective_cycle_duration_seconds=play_dur,
                final_trim_seconds=play_dur,
            )
            return (
                ExecutableAudioPlacement(
                    intention_id=iid,
                    occurrence_id=occurrence_id,
                    occurrence_index=occurrence_index,
                    asset_id=asset.id,
                    asset_path=asset.technical.path,
                    asset_checksum=asset.technical.checksum,
                    asset_type=asset.asset_type,
                    playback_behavior=behavior,
                    source_start_sec=round(base_src_start, 4),
                    source_end_sec=src_end,
                    timeline_start_sec=round(tl_start, 4),
                    timeline_end_sec=tl_end,
                    loop_plan=loop_plan,
                    fade_in_seconds=fi,
                    fade_out_seconds=fo,
                    prominence=pb.prominence,
                    source_loudness=asset.technical.loudness,
                    anchor_summary=anchor_summary,
                    quality_warnings=local_warnings,
                ),
                None,
                plan_warnings,
            )

        # ------------------------------------------------------------------
        # Case C: Continuous / Loop-or-Extend (Music & Environmental Ambience)
        # ------------------------------------------------------------------
        if a_start < 0.0:
            local_warnings.append(
                f"Continuous cue start ({a_start:.3f}s) clamped to 0.0s."
            )
        tl_start = max(0.0, a_start)
        if tl_start >= effective_dur:
            return (
                None,
                OmittedAudioCue(
                    intention_id=iid,
                    occurrence_id=occurrence_id,
                    reason_code="out_of_timeline_bounds",
                    reason=f"Continuous cue start ({tl_start:.3f}s) is past output duration ({effective_dur:.3f}s).",
                ),
                [],
            )

        if duration_mode == "bounded_seconds" and pb.intended_duration_seconds is not None:
            target_end = min(effective_dur, tl_start + float(pb.intended_duration_seconds))
        elif duration_mode == "match_anchor" and is_span and a_end is not None:
            target_end = min(effective_dur, a_end)
        elif duration_mode == "match_anchor":
            target_end = effective_dur
        else:
            # natural
            target_end = min(effective_dur, tl_start + src_avail)

        req_dur = round(target_end - tl_start, 4)
        if req_dur <= 0.01:
            return (
                None,
                OmittedAudioCue(
                    intention_id=iid,
                    occurrence_id=occurrence_id,
                    reason_code="zero_length_interval",
                    reason=f"Continuous cue '{iid}' resolved to zero/negligible interval ({req_dur:.4f}s).",
                ),
                [],
            )

        if src_avail >= req_dur - 0.0005:
            # Trim longer continuous recording cleanly
            play_dur = round(min(req_dur, src_avail), 4)
            src_end = round(base_src_start + play_dur, 4)
            loop_plan = LoopExecutionPlan(
                strategy="none",
                loop_verified=pb.loop_verified,
                cycle_count=1,
                source_segment_seconds=play_dur,
                crossfade_seconds=0.0,
                effective_cycle_duration_seconds=play_dur,
                final_trim_seconds=play_dur,
            )
        elif pb.loop_strategy == "crossfade_loop":
            # Compute exact overlap-adjusted loop cycles
            loop_plan, loop_notes = compute_crossfade_loop_plan(
                source_segment_seconds=src_avail,
                required_duration_seconds=req_dur,
                requested_crossfade_seconds=pb.crossfade_seconds,
                loop_verified=pb.loop_verified,
            )
            local_warnings.extend(loop_notes)
            play_dur = req_dur
            src_end = round(base_src_end, 4)
        else:
            # Do NOT force looping — play natural shorter duration cleanly
            play_dur = round(min(src_avail, req_dur), 4)
            src_end = round(base_src_start + play_dur, 4)
            loop_plan = LoopExecutionPlan(
                strategy="shorter_playback" if src_avail < req_dur else "none",
                loop_verified=pb.loop_verified,
                cycle_count=1,
                source_segment_seconds=play_dur,
                crossfade_seconds=0.0,
                effective_cycle_duration_seconds=play_dur,
                final_trim_seconds=play_dur,
            )
            if src_avail < req_dur:
                local_warnings.append(
                    f"Source duration ({src_avail:.2f}s) is shorter than requested interval ({req_dur:.2f}s); "
                    "playing shorter without forced looping."
                )

        tl_end = round(tl_start + play_dur, 4)
        fi, fo, fade_notes = _clamp_fades_for_duration(
            pb.fade_in_seconds,
            pb.fade_out_seconds,
            play_dur,
            is_short_transient=False,
        )
        local_warnings.extend(fade_notes)

        return (
            ExecutableAudioPlacement(
                intention_id=iid,
                occurrence_id=occurrence_id,
                occurrence_index=occurrence_index,
                asset_id=asset.id,
                asset_path=asset.technical.path,
                asset_checksum=asset.technical.checksum,
                asset_type=asset.asset_type,
                playback_behavior=behavior,
                source_start_sec=round(base_src_start, 4),
                source_end_sec=src_end,
                timeline_start_sec=round(tl_start, 4),
                timeline_end_sec=tl_end,
                loop_plan=loop_plan,
                fade_in_seconds=fi,
                fade_out_seconds=fo,
                prominence=pb.prominence,
                source_loudness=asset.technical.loudness,
                anchor_summary=anchor_summary,
                quality_warnings=local_warnings,
            ),
            None,
            plan_warnings,
        )
