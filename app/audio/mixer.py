"""Intelligent 4-Bus Multi-Track Audio Mixer for Shorts Studio (Phase 3D.3).

Consumes:
- Authoritative continuous narration WAV (primary priority layer; never regenerated or shifted).
- Phase 3D.2 `AudioProcessingResult` (canonical 44.1 kHz stereo float32 processed clips +
  measured processed loudness, peaks, sample coordinates, and creative prominence).

Maintains four logical audio buses:
1. Narration (untouched timing & natural voice dynamics; gentle bounded gain only).
2. Music (loudness-aware per-clip gain, overlap attenuation, smooth narration-driven ducking).
3. Ambience (loudness-aware per-clip gain, overlap attenuation, gentler narration-driven ducking).
4. Sound Effects (sample-accurate placement, transient-preserving headroom & multi-hit safety).

Applies deterministic two-pass measured mastering with zero-latency 4x oversampled true-peak
limiting (`aresample=176400 -> alimiter(latency=1) -> aresample=44100`) and reports accurate
dual-channel sample peak, independent 4x true peak, integrated LUFS, and bus telemetry.
"""

from __future__ import annotations

import logging
import math
import shutil
import subprocess
from app.operations import run_subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.audio.exceptions import CorruptedAudioError
from app.audio.inspector import (
    AudioStreamMeasurements,
    compute_file_checksum,
    measure_stereo_audio,
)
from app.audio.planning import AudioProminence, PlaybackBehavior
from app.audio.processor import (
    AudioBus,
    AudioProcessingResult,
    CANONICAL_CHANNEL_LAYOUT,
    CANONICAL_CHANNELS,
    CANONICAL_PCM_CODEC,
    CANONICAL_SAMPLE_FORMAT,
    CANONICAL_SAMPLE_RATE,
    DEFAULT_FFMPEG_TIMEOUT_SECONDS,
    ProcessedAudioContribution,
    ProcessingOmission,
    seconds_to_samples,
)

logger = logging.getLogger(__name__)

MixStatus = Literal["mixed", "narration_only", "intentionally_silent", "fallback_narration_only"]
AudioOutcomeCode = Literal[
    "mixed_soundtrack",
    "partial_audio_resolution",
    "intentional_narration_only",
    "no_audio_plan",
    "unresolved_requested_audio",
    "timeline_or_processing_omitted",
    "mixing_failure_fallback",
]
LevelMetricKind = Literal["processed_lufs", "processed_rms", "processed_peak_est"]


def classify_audio_mix_outcome(
    *,
    status: MixStatus,
    planned_count: int,
    resolved_count: int,
    mixed_count: int,
    omitted_count: int = 0,
    omitted_reason_codes: list[str] | None = None,
    fallback_used: bool = False,
    fallback_reason: str | None = None,
) -> tuple[AudioOutcomeCode, str]:
    """Classify a render/remux audio mix outcome into an explicit canonical diagnostic code.

    Clearly separates intentional silence and absent plans from unresolved requested audio,
    partial resolution, timeline/processing omissions, and actual mixing failures.
    """
    if fallback_used or status == "fallback_narration_only":
        detail = f": {fallback_reason}" if fallback_reason else ""
        return (
            "mixing_failure_fallback",
            f"Optional soundtrack mixing failed and fell back to narration-only{detail}.",
        )

    if status == "intentionally_silent":
        return (
            "intentional_narration_only",
            "Intentional narration-only soundtrack (all planned audio intentions specify silence).",
        )

    silent_omissions = sum(
        1
        for rc in (omitted_reason_codes or [])
        if str(rc or "").strip() == "intentionally_silent"
    )
    non_silent_omissions = sum(
        1
        for rc in (omitted_reason_codes or [])
        if str(rc or "").strip() != "intentionally_silent"
    )
    if omitted_reason_codes is None:
        non_silent_omissions = max(0, int(omitted_count))

    if status == "mixed" and mixed_count > 0:
        planned_non_silent = max(0, int(planned_count) - silent_omissions)
        unresolved_non_silent = max(0, planned_non_silent - int(resolved_count))
        if non_silent_omissions > 0 or unresolved_non_silent > 0:
            return (
                "partial_audio_resolution",
                f"Mixed {mixed_count} audio placement(s) ({resolved_count}/{planned_non_silent} non-silent intentions resolved; "
                f"{max(non_silent_omissions, unresolved_non_silent)} omitted/unresolved).",
            )
        return (
            "mixed_soundtrack",
            f"Mixed {mixed_count} audio placement(s) across {resolved_count}/{planned_non_silent} planned non-silent intentions.",
        )

    if planned_count <= 0:
        return (
            "no_audio_plan",
            "No audio intentions or resolved audio plan were provided; rendered narration-only.",
        )

    if resolved_count <= 0:
        return (
            "unresolved_requested_audio",
            f"{planned_count} audio intention(s) were planned, but 0 resolved to eligible local recordings; rendered narration-only.",
        )

    return (
        "timeline_or_processing_omitted",
        f"{resolved_count}/{planned_count} audio intention(s) resolved, but all were omitted during timeline resolution or audio processing; rendered narration-only.",
    )


# ---------------------------------------------------------------------------
# 1. Configurable Mixing Policy & Concise Telemetry Models
# ---------------------------------------------------------------------------


class AudioMixConfig(BaseModel):
    """Configurable, technically justified parameters for 4-bus loudness-aware mixing."""

    model_config = ConfigDict(extra="ignore")

    sample_rate: int = CANONICAL_SAMPLE_RATE
    ffmpeg_timeout_seconds: float = DEFAULT_FFMPEG_TIMEOUT_SECONDS

    # Mastering engineering targets (never forced at the expense of vocal clarity or noise floor)
    target_integrated_lufs: float = -14.0
    true_peak_ceiling_dbtp: float = -1.5  # Leaves ~0.5 dB margin below -1.0 dBTP for AAC encoding overshoots
    max_narration_boost_db: float = 4.5
    max_narration_attenuation_db: float = -6.0
    master_trim_min_db: float = -3.0
    master_trim_max_db: float = 2.0

    # Relative target offsets (in LU/dB relative to effective narration LUFS) by (bus, prominence)
    music_relative_offsets_lu: dict[AudioProminence, float] = Field(
        default_factory=lambda: {
            "background": -16.0,
            "subtle": -13.0,
            "moderate": -10.0,
            "featured": -7.5,
        }
    )
    ambience_relative_offsets_lu: dict[AudioProminence, float] = Field(
        default_factory=lambda: {
            "background": -21.0,
            "subtle": -17.5,
            "moderate": -14.0,
            "featured": -11.0,
        }
    )
    sfx_relative_offsets_lu: dict[AudioProminence, float] = Field(
        default_factory=lambda: {
            "background": -14.0,
            "subtle": -10.5,
            "moderate": -6.5,
            "featured": -3.5,
        }
    )
    short_sfx_rms_crest_offset_db: float = -2.0

    # Per-clip anti-noise-floor boost caps and peak headroom ceilings
    max_clip_boost_db: dict[AudioBus, float] = Field(
        default_factory=lambda: {"music": 6.0, "ambience": 6.0, "sfx": 8.0}
    )
    min_clip_gain_db: float = -42.0
    bus_peak_ceilings_dbtp: dict[AudioBus, float] = Field(
        default_factory=lambda: {"music": -6.0, "ambience": -8.0, "sfx": -2.5}
    )

    # Narration-driven ducking parameters (distinct per bus; long release prevents word-gap pumping)
    ducking_enabled: bool = True
    duck_threshold_below_narration_db: float = 18.0
    duck_threshold_min_linear: float = 0.008
    duck_threshold_max_linear: float = 0.060
    duck_knee: float = 4.0
    music_duck_ratio: float = 3.5
    music_duck_attack_ms: float = 80.0
    music_duck_release_ms: float = 550.0
    ambience_duck_ratio: float = 2.2
    ambience_duck_attack_ms: float = 120.0
    ambience_duck_release_ms: float = 650.0

    # Multi-SFX bus peak safety ceiling (linear threshold = -2.0 dBFS, latency=1 -> 0 sample shift)
    sfx_multi_layer_limiter_db: float = -2.0

    # Bounded filtergraph chunk size per FFmpeg pass
    max_inputs_per_mix_pass: int = 16


class ClipGainDecision(BaseModel):
    """Transparent per-clip loudness-aware gain computation record."""

    model_config = ConfigDict(extra="ignore")

    placement_id: str
    bus: AudioBus
    asset_id: str
    asset_checksum: str
    prominence: AudioProminence
    level_metric: LevelMetricKind
    measured_level_db: float
    target_level_db: float
    max_concurrent_on_bus: int = Field(ge=1)
    overlap_attenuation_db: float = 0.0
    applied_gain_db: float
    headroom_clamped: bool = False
    boost_clamped: bool = False


class DuckingParameters(BaseModel):
    """Applied narration-driven ducking configuration recorded in mix telemetry."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool
    threshold_linear: float
    music_ratio: float
    music_attack_ms: float
    music_release_ms: float
    ambience_ratio: float
    ambience_attack_ms: float
    ambience_release_ms: float
    sfx_strategy: str = "headroom_and_overlap_attenuation_only"


class BusTelemetry(BaseModel):
    """Concise per-bus measurement summary."""

    model_config = ConfigDict(extra="ignore")

    bus: Literal["narration", "music", "ambience", "sfx"]
    contribution_count: int = Field(ge=0)
    max_concurrent_layers: int = Field(ge=0)
    pre_duck_measurements: AudioStreamMeasurements | None = None
    post_duck_measurements: AudioStreamMeasurements | None = None


class ExecutedAudioPlacement(BaseModel):
    """Concise, authoritative record of one actually executed or omitted audio placement.

    Never fabricates timestamps from storyboard estimates; omits temporary paths and waveform arrays.
    """

    model_config = ConfigDict(extra="ignore")

    placement_id: str
    intention_id: str
    occurrence_id: str | None = None
    occurrence_index: int | None = None
    asset_id: str | None = None
    category: AudioBus | None = None
    status: Literal["mixed", "omitted"]
    omission_reason_code: str | None = None
    omission_reason: str | None = None
    timeline_start_seconds: float | None = None
    timeline_end_seconds: float | None = None
    source_start_seconds: float | None = None
    source_end_seconds: float | None = None
    playback_behavior: PlaybackBehavior | None = None
    loop_applied: bool = False
    loop_cycles: int = Field(default=1, ge=1)
    loop_verified: bool = False
    applied_gain_db: float | None = None
    prominence: AudioProminence | None = None


class ExecutedAudioTimeline(BaseModel):
    """Authoritative execution summary shared identically by full renders and audio-only remuxes."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    status: MixStatus
    outcome_code: AudioOutcomeCode | None = None
    outcome_summary: str | None = None
    narration_duration_seconds: float = Field(ge=0.0)
    output_video_duration_seconds: float = Field(ge=0.0)
    planned_count: int = Field(default=0, ge=0)
    resolved_count: int = Field(default=0, ge=0)
    processed_count: int = Field(default=0, ge=0)
    mixed_count: int = Field(default=0, ge=0)
    omitted_count: int = Field(default=0, ge=0)
    fallback_used: bool = False
    fallback_reason: str | None = None
    placements: list[ExecutedAudioPlacement] = Field(default_factory=list)


def build_executed_audio_timeline(
    *,
    status: MixStatus,
    narration_duration_seconds: float,
    output_video_duration_seconds: float,
    planned_count: int,
    resolved_count: int,
    processed_count: int,
    mixed_contributions: list[ProcessedAudioContribution],
    gain_by_pid: dict[str, ClipGainDecision],
    omissions: list[ProcessingOmission],
    plan_items_by_id: dict[str, Any] | None = None,
    fallback_used: bool = False,
    fallback_reason: str | None = None,
) -> ExecutedAudioTimeline:
    """Build the canonical ExecutedAudioTimeline from actual mixer/processor execution results."""
    placements: list[ExecutedAudioPlacement] = []

    if status == "mixed" and not fallback_used:
        for c in mixed_contributions:
            g = gain_by_pid.get(c.placement_id)
            placements.append(
                ExecutedAudioPlacement(
                    placement_id=c.placement_id,
                    intention_id=c.intention_id,
                    occurrence_id=c.occurrence_id,
                    occurrence_index=c.occurrence_index,
                    asset_id=c.asset_id,
                    category=c.bus,
                    status="mixed",
                    timeline_start_seconds=round(float(c.timeline_start_sec), 4),
                    timeline_end_seconds=round(float(c.timeline_end_sec), 4),
                    source_start_seconds=round(float(c.source_start_sec), 4),
                    source_end_seconds=round(float(c.source_end_sec), 4),
                    playback_behavior=c.playback_behavior,
                    loop_applied=bool(c.loop_applied),
                    loop_cycles=int(c.loop_cycles),
                    loop_verified=bool(c.loop_verified),
                    applied_gain_db=g.applied_gain_db if g is not None else None,
                    prominence=c.prominence,
                )
            )

    contrib_by_pid = {c.placement_id: c for c in mixed_contributions}
    for om in omissions:
        plan_item = (plan_items_by_id or {}).get(om.intention_id)
        asset_id: str | None = None
        category: AudioBus | None = None
        behavior: PlaybackBehavior | None = None
        prominence: AudioProminence | None = None
        if plan_item is not None:
            asset_id = getattr(plan_item, "selected_asset_id", None)
            intention = getattr(plan_item, "intention", None)
            if intention is not None:
                category = getattr(intention, "asset_type", None)
                prominence = getattr(intention, "prominence", None)
                pb = getattr(intention, "playback", None)
                if pb is not None:
                    behavior = getattr(pb, "behavior", None)
        elif om.placement_id in contrib_by_pid:
            c = contrib_by_pid[om.placement_id]
            asset_id = c.asset_id
            category = c.bus
            behavior = c.playback_behavior
            prominence = c.prominence

        placements.append(
            ExecutedAudioPlacement(
                placement_id=om.placement_id,
                intention_id=om.intention_id,
                occurrence_id=om.occurrence_id,
                asset_id=asset_id,
                category=category,
                status="omitted",
                omission_reason_code=om.reason_code,
                omission_reason=om.reason,
                playback_behavior=behavior,
                prominence=prominence,
            )
        )

    placements.sort(
        key=lambda p: (
            0 if p.status == "mixed" else 1,
            p.timeline_start_seconds if p.timeline_start_seconds is not None else float("inf"),
            p.placement_id,
        )
    )

    mixed_count = sum(1 for p in placements if p.status == "mixed")
    omitted_count = sum(1 for p in placements if p.status == "omitted")
    omitted_codes = [p.omission_reason_code or "" for p in placements if p.status == "omitted"]
    outcome_code, outcome_summary = classify_audio_mix_outcome(
        status=status,
        planned_count=max(0, int(planned_count)),
        resolved_count=max(0, int(resolved_count)),
        mixed_count=mixed_count,
        omitted_count=omitted_count,
        omitted_reason_codes=omitted_codes,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
    )
    return ExecutedAudioTimeline(
        status=status,
        outcome_code=outcome_code,
        outcome_summary=outcome_summary,
        narration_duration_seconds=round(float(narration_duration_seconds), 4),
        output_video_duration_seconds=round(float(output_video_duration_seconds), 4),
        planned_count=max(0, int(planned_count)),
        resolved_count=max(0, int(resolved_count)),
        processed_count=max(0, int(processed_count)),
        mixed_count=mixed_count,
        omitted_count=omitted_count,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
        placements=placements,
    )


def build_non_mixed_executed_timeline(
    *,
    status: MixStatus,
    narration_duration_seconds: float,
    output_video_duration_seconds: float,
    planned_count: int,
    resolved_count: int,
    processed_count: int = 0,
    omission_records: list[dict[str, Any]] | None = None,
    plan_items_by_id: dict[str, Any] | None = None,
    fallback_used: bool = False,
    fallback_reason: str | None = None,
) -> ExecutedAudioTimeline:
    """Build ExecutedAudioTimeline for narration-only, intentionally-silent, or fallback paths.

    Guarantees ZERO placements are reported as 'mixed' when mixing did not succeed.
    """
    placements: list[ExecutedAudioPlacement] = []
    for rec in omission_records or []:
        iid = str(rec.get("intention_id") or rec.get("placement_id") or "")
        pid = str(rec.get("placement_id") or rec.get("occurrence_id") or iid)
        plan_item = (plan_items_by_id or {}).get(iid)
        asset_id = rec.get("asset_id") or (getattr(plan_item, "selected_asset_id", None) if plan_item else None)
        category = rec.get("category")
        behavior = None
        prominence = None
        if plan_item is not None and getattr(plan_item, "intention", None) is not None:
            intention = plan_item.intention
            category = category or getattr(intention, "asset_type", None)
            prominence = getattr(intention, "prominence", None)
            pb = getattr(intention, "playback", None)
            behavior = getattr(pb, "behavior", None) if pb is not None else None
        placements.append(
            ExecutedAudioPlacement(
                placement_id=pid,
                intention_id=iid,
                occurrence_id=rec.get("occurrence_id"),
                asset_id=asset_id,
                category=category,
                status="omitted",
                omission_reason_code=str(rec.get("reason_code") or "omitted"),
                omission_reason=str(rec.get("reason") or ""),
                playback_behavior=behavior,
                prominence=prominence,
            )
        )
    placements.sort(key=lambda p: p.placement_id)
    omitted_codes = [p.omission_reason_code or "" for p in placements if p.status == "omitted"]
    outcome_code, outcome_summary = classify_audio_mix_outcome(
        status=status,
        planned_count=max(0, int(planned_count)),
        resolved_count=max(0, int(resolved_count)),
        mixed_count=0,
        omitted_count=len(placements),
        omitted_reason_codes=omitted_codes,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
    )
    return ExecutedAudioTimeline(
        status=status,
        outcome_code=outcome_code,
        outcome_summary=outcome_summary,
        narration_duration_seconds=round(float(narration_duration_seconds), 4),
        output_video_duration_seconds=round(float(output_video_duration_seconds), 4),
        planned_count=max(0, int(planned_count)),
        resolved_count=max(0, int(resolved_count)),
        processed_count=max(0, int(processed_count)),
        mixed_count=0,
        omitted_count=len(placements),
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
        placements=placements,
    )


class AudioMixResult(BaseModel):
    """Canonical concise telemetry & result of Phase 3D.3 multi-bus audio mixing.

    Contains no temporary absolute paths or large waveform arrays — safe to embed directly
    into `render["audio_mix"]` and `meta["audio_mix"]`.
    """

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    status: MixStatus
    outcome_code: AudioOutcomeCode | None = None
    outcome_summary: str | None = None
    narration_duration_seconds: float = Field(gt=0.0)
    output_video_duration_seconds: float = Field(gt=0.0)
    output_total_samples: int = Field(gt=0)
    sample_rate: int = CANONICAL_SAMPLE_RATE
    channels: int = CANONICAL_CHANNELS
    planned_count: int = Field(default=0, ge=0)
    resolved_count: int = Field(default=0, ge=0)
    processed_count: int = Field(default=0, ge=0)
    mixed_count: int = Field(default=0, ge=0)
    omitted_count: int = Field(default=0, ge=0)
    mixed_asset_ids: list[str] = Field(default_factory=list)
    mixed_asset_checksums: dict[str, str] = Field(default_factory=dict)
    narration_gain_db: float = 0.0
    master_trim_db: float = 0.0
    ducking: DuckingParameters
    clip_gains: list[ClipGainDecision] = Field(default_factory=list)
    omissions: list[ProcessingOmission] = Field(default_factory=list)
    executed_timeline: ExecutedAudioTimeline | None = None
    narration_measurements: AudioStreamMeasurements
    bus_measurements: dict[str, BusTelemetry] = Field(default_factory=dict)
    pre_master_measurements: AudioStreamMeasurements | None = None
    final_pcm_measurements: AudioStreamMeasurements
    final_encoded_measurements: AudioStreamMeasurements | None = None
    sample_count_verified: bool = True
    duration_error_samples: int = 0
    fallback_used: bool = False
    fallback_reason: str | None = None
    mixing_elapsed_seconds: float = 0.0
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 2. Pure Loudness-Aware Gain & Overlap Helpers
# ---------------------------------------------------------------------------


def _db_to_linear(db: float) -> float:
    return float(10.0 ** (db / 20.0))


def compute_max_concurrent_overlaps(
    contributions: list[ProcessedAudioContribution],
) -> dict[str, int]:
    """Compute maximum simultaneous overlapping contributions on the same bus for each placement."""
    result: dict[str, int] = {}
    for c in contributions:
        # Sweep all boundary points inside [c.timeline_start_sample, c.timeline_end_sample)
        s0, s1 = c.timeline_start_sample, c.timeline_end_sample
        events: list[tuple[int, int]] = []
        for other in contributions:
            o0 = max(s0, other.timeline_start_sample)
            o1 = min(s1, other.timeline_end_sample)
            if o1 > o0:
                events.append((o0, 1))
                events.append((o1, -1))
        # Process end events (-1) before start events (+1) at identical sample indices
        events.sort(key=lambda e: (e[0], e[1]))
        cur = 0
        peak = 1
        for _, delta in events:
            cur += delta
            if cur > peak:
                peak = cur
        result[c.placement_id] = peak
    return result


def compute_narration_gain_db(
    narration_meas: AudioStreamMeasurements,
    config: AudioMixConfig,
) -> tuple[float, float, bool]:
    """Compute gentle bounded narration gain toward target_integrated_lufs without boosting noise floors.

    Returns:
        (narration_gain_db, effective_narration_lufs, was_boost_capped)
    """
    base_lufs = (
        narration_meas.integrated_lufs
        if narration_meas.integrated_lufs is not None
        else (narration_meas.rms_dbfs if narration_meas.rms_dbfs is not None else -20.0)
    )
    desired = config.target_integrated_lufs - base_lufs
    boost_capped = desired > config.max_narration_boost_db
    gain_db = max(config.max_narration_attenuation_db, min(config.max_narration_boost_db, desired))
    gain_db = round(gain_db, 2)
    return gain_db, round(base_lufs + gain_db, 2), boost_capped


def compute_clip_gain_decision(
    contribution: ProcessedAudioContribution,
    *,
    effective_narration_lufs: float,
    max_concurrent_on_bus: int,
    config: AudioMixConfig,
) -> ClipGainDecision:
    """Compute loudness-aware, overlap-aware, peak-safe gain for one processed contribution."""
    bus = contribution.bus
    prom = contribution.prominence
    ld = contribution.measurements.loudness

    # 1. Choose valid processed measurement (never blindly reuse stale catalog loudness)
    if bus in ("music", "ambience") and ld.integrated_lufs is not None:
        measured_db = float(ld.integrated_lufs)
        metric: LevelMetricKind = "processed_lufs"
    elif bus == "sfx" and contribution.processed_duration_seconds >= 0.40 and ld.integrated_lufs is not None:
        measured_db = float(ld.integrated_lufs)
        metric = "processed_lufs"
    elif ld.rms_dbfs is not None:
        measured_db = float(ld.rms_dbfs)
        metric = "processed_rms"
    elif ld.sample_peak_dbfs is not None:
        measured_db = float(ld.sample_peak_dbfs) - 12.0
        metric = "processed_peak_est"
    else:
        measured_db = -30.0
        metric = "processed_peak_est"

    # 2. Target level strictly relative to effective narration LUFS
    if bus == "music":
        rel_offset = config.music_relative_offsets_lu[prom]
    elif bus == "ambience":
        rel_offset = config.ambience_relative_offsets_lu[prom]
    else:
        rel_offset = config.sfx_relative_offsets_lu[prom]
        if metric == "processed_rms":
            rel_offset += config.short_sfx_rms_crest_offset_db

    target_db = round(effective_narration_lufs + rel_offset, 2)

    # 3. Energy-conserving overlap attenuation when multiple layers play concurrently on the same bus
    overlap_db = round(-10.0 * math.log10(max(1, max_concurrent_on_bus)), 2) if max_concurrent_on_bus > 1 else 0.0

    raw_gain = (target_db - measured_db) + overlap_db

    # 4. Anti-noise-floor boost cap & lower attenuation floor
    max_boost = float(config.max_clip_boost_db[bus])
    boost_clamped = raw_gain > max_boost
    clamped_gain = max(config.min_clip_gain_db, min(max_boost, raw_gain))

    # 5. Peak headroom cap (uses independent processed true peak when available, else sample peak)
    headroom_clamped = False
    ref_peak = ld.true_peak_dbtp if ld.true_peak_dbtp is not None else ld.sample_peak_dbfs
    if ref_peak is not None:
        bus_ceiling = float(config.bus_peak_ceilings_dbtp[bus])
        max_headroom_gain = bus_ceiling - float(ref_peak)
        if clamped_gain > max_headroom_gain:
            clamped_gain = max(config.min_clip_gain_db, max_headroom_gain)
            headroom_clamped = True

    return ClipGainDecision(
        placement_id=contribution.placement_id,
        bus=bus,
        asset_id=contribution.asset_id,
        asset_checksum=contribution.asset_checksum,
        prominence=prom,
        level_metric=metric,
        measured_level_db=round(measured_db, 2),
        target_level_db=target_db,
        max_concurrent_on_bus=max(1, max_concurrent_on_bus),
        overlap_attenuation_db=overlap_db,
        applied_gain_db=round(clamped_gain, 2),
        headroom_clamped=headroom_clamped,
        boost_clamped=boost_clamped,
    )


def compute_dynamic_duck_threshold(
    effective_narration_lufs: float,
    config: AudioMixConfig,
) -> float:
    """Compute sidechaincompress linear threshold anchored below actual effective narration loudness."""
    thresh_db = effective_narration_lufs - config.duck_threshold_below_narration_db
    thresh_lin = _db_to_linear(thresh_db)
    return round(
        max(config.duck_threshold_min_linear, min(config.duck_threshold_max_linear, thresh_lin)),
        5,
    )


# ---------------------------------------------------------------------------
# 3. Canonical 4-Bus AudioMixer Service
# ---------------------------------------------------------------------------


class AudioMixer:
    """Four-bus loudness-aware FFmpeg audio mixer with narration priority & true-peak mastering."""

    def __init__(self, config: AudioMixConfig | None = None) -> None:
        self.config = config or AudioMixConfig()

    def mix_soundtrack(
        self,
        *,
        narration_path: Path,
        processing_result: AudioProcessingResult,
        output_path: Path,
        output_codec: Literal["pcm_f32le", "pcm_s24le", "pcm_s16le"] = CANONICAL_PCM_CODEC,
        planned_count: int | None = None,
        resolved_count: int | None = None,
        plan_items_by_id: dict[str, Any] | None = None,
    ) -> AudioMixResult:
        """Mix authoritative narration with processed music, ambience, and SFX into a mastered PCM WAV.

        Raises:
            CorruptedAudioError: If primary narration is missing, empty, or unreadable (never falls back).
        """
        t0 = time.perf_counter()
        cfg = self.config
        sr = cfg.sample_rate
        narration_path = Path(narration_path)
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # 1. Validate and measure authoritative primary narration (missing/corrupt narration MUST fail!)
        if not narration_path.is_file() or narration_path.stat().st_size == 0:
            raise CorruptedAudioError(f"Primary narration WAV missing or empty: '{narration_path}'")

        narr_meas = measure_stereo_audio(
            narration_path,
            target_sample_rate=sr,
            timeout_seconds=cfg.ffmpeg_timeout_seconds,
        )
        if narr_meas.sample_count <= 0:
            raise CorruptedAudioError(f"Primary narration WAV decoded zero samples: '{narration_path}'")

        output_total_samples = max(
            processing_result.output_total_samples,
            seconds_to_samples(processing_result.output_video_duration_seconds, sr),
        )

        omissions: list[ProcessingOmission] = list(processing_result.omissions)
        warnings: list[str] = list(processing_result.warnings)

        # 2. Compute gentle bounded narration gain & dynamic ducking threshold
        narr_gain_db, eff_narr_lufs, narr_boost_capped = compute_narration_gain_db(narr_meas, cfg)
        duck_thresh = compute_dynamic_duck_threshold(eff_narr_lufs, cfg)
        duck_params = DuckingParameters(
            enabled=cfg.ducking_enabled,
            threshold_linear=duck_thresh,
            music_ratio=cfg.music_duck_ratio,
            music_attack_ms=cfg.music_duck_attack_ms,
            music_release_ms=cfg.music_duck_release_ms,
            ambience_ratio=cfg.ambience_duck_ratio,
            ambience_attack_ms=cfg.ambience_duck_attack_ms,
            ambience_release_ms=cfg.ambience_duck_release_ms,
        )

        # 3. Filter usable optional contributions (omit effectively silent or missing clips cleanly)
        usable_by_bus: dict[AudioBus, list[ProcessedAudioContribution]] = {
            "music": [],
            "ambience": [],
            "sfx": [],
        }
        for c in processing_result.contributions:
            if c.measurements.is_effectively_silent:
                omissions.append(
                    ProcessingOmission(
                        placement_id=c.placement_id,
                        intention_id=c.intention_id,
                        occurrence_id=c.occurrence_id,
                        reason_code="unexpected_truncation_or_silence",
                        reason=f"Omitted effectively silent processed clip for '{c.asset_id}' during mixing.",
                    )
                )
                continue
            try:
                clip_abs = processing_result.resolve_clip_path(c)
                if not clip_abs.is_file() or compute_file_checksum(clip_abs) != c.clip_sha256:
                    omissions.append(
                        ProcessingOmission(
                            placement_id=c.placement_id,
                            intention_id=c.intention_id,
                            occurrence_id=c.occurrence_id,
                            reason_code="asset_integrity_failed",
                            reason=f"Processed clip missing or checksum mismatch for '{c.placement_id}'.",
                        )
                    )
                    continue
            except Exception as exc:
                omissions.append(
                    ProcessingOmission(
                        placement_id=c.placement_id,
                        intention_id=c.intention_id,
                        occurrence_id=c.occurrence_id,
                        reason_code="asset_integrity_failed",
                        reason=f"Could not resolve processed clip '{c.placement_id}': {exc}",
                    )
                )
                continue
            usable_by_bus[c.bus].append(c)

        total_usable = sum(len(v) for v in usable_by_bus.values())
        eff_planned = (
            planned_count
            if planned_count is not None
            else len(processing_result.contributions) + len(processing_result.omissions)
        )
        eff_resolved = (
            resolved_count
            if resolved_count is not None
            else len(processing_result.contributions)
        )

        # Fast-path: Zero usable optional audio -> preserve narration timing/characteristics untouched!
        if total_usable == 0:
            self._render_narration_only_pcm(
                narration_path=narration_path,
                output_path=output_path,
                output_total_samples=output_total_samples,
                output_codec=output_codec,
            )
            final_meas = measure_stereo_audio(
                output_path,
                target_sample_rate=sr,
                timeout_seconds=cfg.ffmpeg_timeout_seconds,
            )
            all_silent_omissions = bool(omissions) and all(
                o.reason_code == "intentionally_silent" for o in omissions
            )
            status: MixStatus = "intentionally_silent" if all_silent_omissions else "narration_only"
            exec_tl = build_executed_audio_timeline(
                status=status,
                narration_duration_seconds=processing_result.narration_duration_seconds,
                output_video_duration_seconds=processing_result.output_video_duration_seconds,
                planned_count=eff_planned,
                resolved_count=eff_resolved,
                processed_count=len(processing_result.contributions),
                mixed_contributions=[],
                gain_by_pid={},
                omissions=omissions,
                plan_items_by_id=plan_items_by_id,
                fallback_used=False,
                fallback_reason=None,
            )
            return AudioMixResult(
                status=status,
                outcome_code=exec_tl.outcome_code,
                outcome_summary=exec_tl.outcome_summary,
                narration_duration_seconds=processing_result.narration_duration_seconds,
                output_video_duration_seconds=processing_result.output_video_duration_seconds,
                output_total_samples=output_total_samples,
                sample_rate=sr,
                channels=CANONICAL_CHANNELS,
                planned_count=eff_planned,
                resolved_count=eff_resolved,
                processed_count=len(processing_result.contributions),
                mixed_count=0,
                omitted_count=len(omissions),
                narration_gain_db=0.0,
                master_trim_db=0.0,
                ducking=duck_params,
                omissions=omissions,
                executed_timeline=exec_tl,
                narration_measurements=narr_meas,
                bus_measurements={
                    "narration": BusTelemetry(
                        bus="narration",
                        contribution_count=1,
                        max_concurrent_layers=1,
                        pre_duck_measurements=narr_meas,
                        post_duck_measurements=final_meas,
                    )
                },
                final_pcm_measurements=final_meas,
                sample_count_verified=(abs(final_meas.sample_count - output_total_samples) <= 2),
                duration_error_samples=final_meas.sample_count - output_total_samples,
                mixing_elapsed_seconds=round(time.perf_counter() - t0, 4),
                warnings=warnings,
            )

        # 4. Compute per-bus overlap counts and loudness-aware per-clip gains
        clip_gains: list[ClipGainDecision] = []
        gain_by_pid: dict[str, ClipGainDecision] = {}
        bus_max_overlap: dict[AudioBus, int] = {"music": 0, "ambience": 0, "sfx": 0}

        for bus in ("music", "ambience", "sfx"):
            bus_contribs = usable_by_bus[bus]
            if not bus_contribs:
                continue
            overlaps = compute_max_concurrent_overlaps(bus_contribs)
            bus_max_overlap[bus] = max(overlaps.values(), default=1)
            for c in bus_contribs:
                decision = compute_clip_gain_decision(
                    c,
                    effective_narration_lufs=eff_narr_lufs,
                    max_concurrent_on_bus=overlaps[c.placement_id],
                    config=cfg,
                )
                clip_gains.append(decision)
                gain_by_pid[c.placement_id] = decision

        # 5. Execute isolated 4-bus mixing + two-pass measured mastering
        mix_ws = Path(tempfile.mkdtemp(prefix="shorts_audio_mix_"))
        try:
            # 5a. Narration bus stem (exact sample length, gentle linear gain only, zero compression)
            narr_stem = mix_ws / "bus_narration.wav"
            self._render_narration_bus_stem(
                narration_path=narration_path,
                output_path=narr_stem,
                output_total_samples=output_total_samples,
                gain_db=narr_gain_db,
            )
            narr_stem_meas = measure_stereo_audio(
                narr_stem, target_sample_rate=sr, timeout_seconds=cfg.ffmpeg_timeout_seconds
            )
            bus_telemetry: dict[str, BusTelemetry] = {
                "narration": BusTelemetry(
                    bus="narration",
                    contribution_count=1,
                    max_concurrent_layers=1,
                    pre_duck_measurements=narr_meas,
                    post_duck_measurements=narr_stem_meas,
                )
            }

            active_bus_stems: list[Path] = [narr_stem]

            # 5b. Music, Ambience, and SFX bus stems (chunked for bounded filtergraphs)
            for bus in ("music", "ambience", "sfx"):
                bus_contribs = usable_by_bus[bus]
                if not bus_contribs:
                    continue

                raw_bus_stem = mix_ws / f"bus_{bus}_raw.wav"
                self._render_bus_stem(
                    bus=bus,
                    contributions=bus_contribs,
                    gain_by_pid=gain_by_pid,
                    processing_result=processing_result,
                    output_path=raw_bus_stem,
                    output_total_samples=output_total_samples,
                    work_dir=mix_ws,
                )
                pre_duck_meas = measure_stereo_audio(
                    raw_bus_stem, target_sample_rate=sr, timeout_seconds=cfg.ffmpeg_timeout_seconds
                )

                final_bus_stem = raw_bus_stem
                post_duck_meas = pre_duck_meas

                if bus == "music" and cfg.ducking_enabled:
                    ducked_stem = mix_ws / "bus_music_ducked.wav"
                    self._apply_sidechain_ducking(
                        bed_path=raw_bus_stem,
                        sidechain_narration_path=narr_stem,
                        output_path=ducked_stem,
                        output_total_samples=output_total_samples,
                        threshold=duck_thresh,
                        ratio=cfg.music_duck_ratio,
                        attack_ms=cfg.music_duck_attack_ms,
                        release_ms=cfg.music_duck_release_ms,
                    )
                    final_bus_stem = ducked_stem
                    post_duck_meas = measure_stereo_audio(
                        ducked_stem, target_sample_rate=sr, timeout_seconds=cfg.ffmpeg_timeout_seconds
                    )
                    if post_duck_meas.sample_count != output_total_samples:
                        raise RuntimeError(
                            f"Post-ducking music bus sample count mismatch "
                            f"(expected={output_total_samples}, actual={post_duck_meas.sample_count})."
                        )
                elif bus == "ambience" and cfg.ducking_enabled:
                    ducked_stem = mix_ws / "bus_ambience_ducked.wav"
                    self._apply_sidechain_ducking(
                        bed_path=raw_bus_stem,
                        sidechain_narration_path=narr_stem,
                        output_path=ducked_stem,
                        output_total_samples=output_total_samples,
                        threshold=duck_thresh,
                        ratio=cfg.ambience_duck_ratio,
                        attack_ms=cfg.ambience_duck_attack_ms,
                        release_ms=cfg.ambience_duck_release_ms,
                    )
                    final_bus_stem = ducked_stem
                    post_duck_meas = measure_stereo_audio(
                        ducked_stem, target_sample_rate=sr, timeout_seconds=cfg.ffmpeg_timeout_seconds
                    )
                    if post_duck_meas.sample_count != output_total_samples:
                        raise RuntimeError(
                            f"Post-ducking ambience bus sample count mismatch "
                            f"(expected={output_total_samples}, actual={post_duck_meas.sample_count})."
                        )
                elif bus == "sfx" and len(bus_contribs) > 1 and bus_max_overlap["sfx"] > 1:
                    # Transparent zero-latency peak safety ONLY when multiple SFX overlap simultaneously
                    safe_sfx_stem = mix_ws / "bus_sfx_headroom.wav"
                    sfx_lim = _db_to_linear(cfg.sfx_multi_layer_limiter_db)
                    self._run_ffmpeg(
                        [
                            "ffmpeg",
                            "-y",
                            "-v", "error",
                            "-i", str(raw_bus_stem),
                            "-af",
                            (
                                f"alimiter=limit={sfx_lim:.4f}:attack=2:release=40:level=0:asc=1:latency=1,"
                                f"atrim=start_sample=0:end_sample={output_total_samples},asetpts=PTS-STARTPTS"
                            ),
                            "-c:a", CANONICAL_PCM_CODEC,
                            str(safe_sfx_stem),
                        ],
                        context="sfx_multi_layer_headroom",
                    )
                    final_bus_stem = safe_sfx_stem
                    post_duck_meas = measure_stereo_audio(
                        safe_sfx_stem, target_sample_rate=sr, timeout_seconds=cfg.ffmpeg_timeout_seconds
                    )

                bus_telemetry[bus] = BusTelemetry(
                    bus=bus,
                    contribution_count=len(bus_contribs),
                    max_concurrent_layers=bus_max_overlap[bus],
                    pre_duck_measurements=pre_duck_meas,
                    post_duck_measurements=post_duck_meas,
                )
                active_bus_stems.append(final_bus_stem)

            # 5c. Pass 1 Master Sum (32-bit float unity sum — zero clipping before measured mastering)
            pre_master_wav = mix_ws / "pre_master_sum.wav"
            self._sum_bus_stems(
                stems=active_bus_stems,
                output_path=pre_master_wav,
                output_total_samples=output_total_samples,
            )
            pre_master_meas = measure_stereo_audio(
                pre_master_wav, target_sample_rate=sr, timeout_seconds=cfg.ffmpeg_timeout_seconds
            )

            # 5d. Pass 2 Deterministic Master Polish + Zero-Latency 4x Oversampled True-Peak Limiter
            master_trim_db = 0.0
            if pre_master_meas.integrated_lufs is not None:
                diff = cfg.target_integrated_lufs - pre_master_meas.integrated_lufs
                # Never artificially crank up quiet recordings whose narration boost was already capped!
                if narr_boost_capped and diff > 0.0:
                    master_trim_db = 0.0
                    warnings.append(
                        f"Narration was unusually quiet ({narr_meas.integrated_lufs} LUFS); capped boost to "
                        "protect noise floor instead of forcing integrated loudness to -14 LUFS."
                    )
                else:
                    master_trim_db = round(
                        max(cfg.master_trim_min_db, min(cfg.master_trim_max_db, diff)), 2
                    )

            self._master_final_mix(
                pre_master_path=pre_master_wav,
                output_path=output_path,
                output_total_samples=output_total_samples,
                master_trim_db=master_trim_db,
                true_peak_ceiling_dbtp=cfg.true_peak_ceiling_dbtp,
                output_codec=output_codec,
            )

            # 5e. Measure actual final PCM output (exact samples + independent 4x true peak + LUFS)
            final_pcm_meas = measure_stereo_audio(
                output_path, target_sample_rate=sr, timeout_seconds=cfg.ffmpeg_timeout_seconds
            )

            if (
                final_pcm_meas.true_peak_dbtp is not None
                and final_pcm_meas.true_peak_dbtp > -1.0
            ):
                warnings.append(
                    f"Final PCM true peak ({final_pcm_meas.true_peak_dbtp:+.2f} dBTP) exceeded -1.0 dBTP ceiling."
                )

            mixed_contribs = [c for bus in ("music", "ambience", "sfx") for c in usable_by_bus[bus]]
            mixed_ids = sorted({c.asset_id for c in mixed_contribs})
            mixed_shas = {c.asset_id: c.asset_checksum for c in mixed_contribs}

            exec_tl = build_executed_audio_timeline(
                status="mixed",
                narration_duration_seconds=processing_result.narration_duration_seconds,
                output_video_duration_seconds=processing_result.output_video_duration_seconds,
                planned_count=eff_planned,
                resolved_count=eff_resolved,
                processed_count=len(processing_result.contributions),
                mixed_contributions=mixed_contribs,
                gain_by_pid=gain_by_pid,
                omissions=omissions,
                plan_items_by_id=plan_items_by_id,
                fallback_used=False,
                fallback_reason=None,
            )

            dur_err = final_pcm_meas.sample_count - output_total_samples
            return AudioMixResult(
                status="mixed",
                outcome_code=exec_tl.outcome_code,
                outcome_summary=exec_tl.outcome_summary,
                narration_duration_seconds=processing_result.narration_duration_seconds,
                output_video_duration_seconds=processing_result.output_video_duration_seconds,
                output_total_samples=output_total_samples,
                sample_rate=sr,
                channels=CANONICAL_CHANNELS,
                planned_count=eff_planned,
                resolved_count=eff_resolved,
                processed_count=len(processing_result.contributions),
                mixed_count=len(mixed_contribs),
                omitted_count=len(omissions),
                mixed_asset_ids=mixed_ids,
                mixed_asset_checksums=mixed_shas,
                narration_gain_db=narr_gain_db,
                master_trim_db=master_trim_db,
                ducking=duck_params,
                clip_gains=clip_gains,
                omissions=omissions,
                executed_timeline=exec_tl,
                narration_measurements=narr_meas,
                bus_measurements=bus_telemetry,
                pre_master_measurements=pre_master_meas,
                final_pcm_measurements=final_pcm_meas,
                sample_count_verified=(abs(dur_err) <= 2),
                duration_error_samples=dur_err,
                fallback_used=False,
                fallback_reason=None,
                mixing_elapsed_seconds=round(time.perf_counter() - t0, 4),
                warnings=warnings,
            )
        finally:
            if mix_ws.exists():
                shutil.rmtree(mix_ws, ignore_errors=True)

    # ------------------------------------------------------------------
    # Internal FFmpeg Bus, Ducking & Mastering Builders
    # ------------------------------------------------------------------

    def _render_narration_only_pcm(
        self,
        *,
        narration_path: Path,
        output_path: Path,
        output_total_samples: int,
        output_codec: str,
    ) -> None:
        sr = self.config.sample_rate
        af = (
            f"aresample={sr}:resampler=soxr:precision=28,"
            f"aformat=sample_fmts={CANONICAL_SAMPLE_FORMAT}:channel_layouts={CANONICAL_CHANNEL_LAYOUT},"
            f"apad=whole_len={output_total_samples},"
            f"atrim=start_sample=0:end_sample={output_total_samples},asetpts=PTS-STARTPTS"
        )
        self._run_ffmpeg(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(narration_path),
                "-af", af,
                "-c:a", output_codec,
                str(output_path),
            ],
            context="narration_only_pcm",
        )

    def _render_narration_bus_stem(
        self,
        *,
        narration_path: Path,
        output_path: Path,
        output_total_samples: int,
        gain_db: float,
    ) -> None:
        sr = self.config.sample_rate
        chain = [
            f"aresample={sr}:resampler=soxr:precision=28",
            f"aformat=sample_fmts={CANONICAL_SAMPLE_FORMAT}:channel_layouts={CANONICAL_CHANNEL_LAYOUT}",
        ]
        if abs(gain_db) >= 0.01:
            chain.append(f"volume={gain_db:.3f}dB")
        chain.extend(
            [
                f"apad=whole_len={output_total_samples}",
                f"atrim=start_sample=0:end_sample={output_total_samples}",
                "asetpts=PTS-STARTPTS",
            ]
        )
        self._run_ffmpeg(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(narration_path),
                "-af", ",".join(chain),
                "-c:a", CANONICAL_PCM_CODEC,
                str(output_path),
            ],
            context="narration_bus_stem",
        )

    def _render_bus_stem(
        self,
        *,
        bus: AudioBus,
        contributions: list[ProcessedAudioContribution],
        gain_by_pid: dict[str, ClipGainDecision],
        processing_result: AudioProcessingResult,
        output_path: Path,
        output_total_samples: int,
        work_dir: Path,
    ) -> None:
        """Render a single bus stem with sample-accurate `adelay` and chunking for bounded graphs."""
        chunk_size = max(2, self.config.max_inputs_per_mix_pass)
        if len(contributions) <= chunk_size:
            self._render_bus_chunk(
                bus=bus,
                contributions=contributions,
                gain_by_pid=gain_by_pid,
                processing_result=processing_result,
                output_path=output_path,
                output_total_samples=output_total_samples,
            )
            return

        # Bounded hierarchical chunking when a bus has > max_inputs_per_mix_pass items
        sub_stems: list[Path] = []
        for idx in range(0, len(contributions), chunk_size):
            chunk = contributions[idx : idx + chunk_size]
            sub_path = work_dir / f"bus_{bus}_chunk_{idx // chunk_size:02d}.wav"
            self._render_bus_chunk(
                bus=bus,
                contributions=chunk,
                gain_by_pid=gain_by_pid,
                processing_result=processing_result,
                output_path=sub_path,
                output_total_samples=output_total_samples,
            )
            sub_stems.append(sub_path)

        self._sum_bus_stems(
            stems=sub_stems,
            output_path=output_path,
            output_total_samples=output_total_samples,
        )

    def _render_bus_chunk(
        self,
        *,
        bus: AudioBus,
        contributions: list[ProcessedAudioContribution],
        gain_by_pid: dict[str, ClipGainDecision],
        processing_result: AudioProcessingResult,
        output_path: Path,
        output_total_samples: int,
    ) -> None:
        cmd = ["ffmpeg", "-y", "-v", "error"]
        filter_parts: list[str] = []
        mix_labels: list[str] = []

        # Deduplicate FFmpeg `-i` inputs when repeated_events share the same clip file!
        clip_to_input_idx: dict[str, int] = {}
        input_use_counts: dict[int, int] = {}
        entry_input_map: list[tuple[int, ProcessedAudioContribution]] = []

        for c in contributions:
            clip_abs = processing_result.resolve_clip_path(c)
            key = str(clip_abs)
            if key not in clip_to_input_idx:
                in_idx = len(clip_to_input_idx)
                clip_to_input_idx[key] = in_idx
                cmd.extend(["-i", str(clip_abs)])
                input_use_counts[in_idx] = 0
            in_idx = clip_to_input_idx[key]
            input_use_counts[in_idx] += 1
            entry_input_map.append((in_idx, c))

        # Emit asplit for any shared input file so FFmpeg decodes each unique clip ONCE
        split_next_cursor: dict[int, int] = {}
        for in_idx, count in sorted(input_use_counts.items()):
            if count > 1:
                outs = "".join(f"[in{in_idx}_s{k}]" for k in range(count))
                filter_parts.append(f"[{in_idx}:a]asplit={count}{outs}")
                split_next_cursor[in_idx] = 0

        for pos, (in_idx, c) in enumerate(entry_input_map):
            if input_use_counts[in_idx] > 1:
                k = split_next_cursor[in_idx]
                split_next_cursor[in_idx] = k + 1
                src_lbl = f"[in{in_idx}_s{k}]"
            else:
                src_lbl = f"[{in_idx}:a]"

            gain_db = gain_by_pid[c.placement_id].applied_gain_db
            delay_s = max(0, int(c.timeline_start_sample))
            chain = [
                f"aformat=sample_fmts={CANONICAL_SAMPLE_FORMAT}:channel_layouts={CANONICAL_CHANNEL_LAYOUT}",
                f"volume={gain_db:.3f}dB",
            ]
            if delay_s > 0:
                chain.append(f"adelay={delay_s}S:all=1")
            chain.extend(
                [
                    f"apad=whole_len={output_total_samples}",
                    f"atrim=start_sample=0:end_sample={output_total_samples}",
                    "asetpts=PTS-STARTPTS",
                ]
            )
            lbl = f"c{pos}"
            filter_parts.append(f"{src_lbl}{','.join(chain)}[{lbl}]")
            mix_labels.append(f"[{lbl}]")

        if len(mix_labels) == 1:
            filter_parts.append(f"{mix_labels[0]}anull[out]")
        else:
            filter_parts.append(
                f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0:normalize=0,"
                f"atrim=start_sample=0:end_sample={output_total_samples},asetpts=PTS-STARTPTS[out]"
            )

        cmd.extend(
            [
                "-filter_complex", ";".join(filter_parts),
                "-map", "[out]",
                "-c:a", CANONICAL_PCM_CODEC,
                str(output_path),
            ]
        )
        self._run_ffmpeg(cmd, context=f"render_bus_{bus}")

    def _apply_sidechain_ducking(
        self,
        *,
        bed_path: Path,
        sidechain_narration_path: Path,
        output_path: Path,
        output_total_samples: int,
        threshold: float,
        ratio: float,
        attack_ms: float,
        release_ms: float,
    ) -> None:
        """Apply smooth zero-latency RMS narration-driven sidechain ducking to a bed bus.

        Pads both inputs with a deterministic 3-second trailing buffer and runs the complex
        filtergraph single-threaded (`-filter_complex_threads 1`) before trimming to exact
        `output_total_samples`, preventing FFmpeg 8.0 two-input `sidechaincompress` early EOF
        truncation while preserving the exact ducking curve and fade-out audio tail.
        """
        knee = self.config.duck_knee
        pad_total_samples = int(output_total_samples) + (3 * int(self.config.sample_rate))
        fg = (
            f"[0:a]apad=whole_len={pad_total_samples},asetpts=PTS-STARTPTS[bed_pad];"
            f"[1:a]apad=whole_len={pad_total_samples},asetpts=PTS-STARTPTS[sc_pad];"
            f"[bed_pad][sc_pad]sidechaincompress="
            f"threshold={threshold:.5f}:ratio={ratio:.2f}:"
            f"attack={attack_ms:.1f}:release={release_ms:.1f}:"
            f"makeup=1:knee={knee:.2f}:detection=rms:link=average,"
            f"atrim=start_sample=0:end_sample={output_total_samples},asetpts=PTS-STARTPTS[out]"
        )
        self._run_ffmpeg(
            [
                "ffmpeg", "-y", "-v", "error",
                "-filter_complex_threads", "1",
                "-i", str(bed_path),
                "-i", str(sidechain_narration_path),
                "-filter_complex", fg,
                "-map", "[out]",
                "-c:a", CANONICAL_PCM_CODEC,
                str(output_path),
            ],
            context="sidechain_ducking",
        )

    def _sum_bus_stems(
        self,
        *,
        stems: list[Path],
        output_path: Path,
        output_total_samples: int,
    ) -> None:
        if len(stems) == 1:
            shutil.copy2(stems[0], output_path)
            return
        cmd = ["ffmpeg", "-y", "-v", "error"]
        labels: list[str] = []
        for idx, s in enumerate(stems):
            cmd.extend(["-i", str(s)])
            labels.append(f"[{idx}:a]")
        fg = (
            f"{''.join(labels)}amix=inputs={len(stems)}:duration=first:dropout_transition=0:normalize=0,"
            f"atrim=start_sample=0:end_sample={output_total_samples},asetpts=PTS-STARTPTS[out]"
        )
        cmd.extend(
            [
                "-filter_complex", fg,
                "-map", "[out]",
                "-c:a", CANONICAL_PCM_CODEC,
                str(output_path),
            ]
        )
        self._run_ffmpeg(cmd, context="sum_bus_stems")

    def _master_final_mix(
        self,
        *,
        pre_master_path: Path,
        output_path: Path,
        output_total_samples: int,
        master_trim_db: float,
        true_peak_ceiling_dbtp: float,
        output_codec: str,
    ) -> None:
        """Apply bounded master trim + zero-latency 4x oversampled true-peak limiting."""
        sr = self.config.sample_rate
        oversample_sr = sr * 4
        tp_lin = max(0.1, min(0.99, _db_to_linear(true_peak_ceiling_dbtp)))

        chain: list[str] = []
        if abs(master_trim_db) >= 0.01:
            chain.append(f"volume={master_trim_db:.3f}dB")

        # 4x oversampled zero-latency true-peak limiter (`latency=1` -> verified 0-sample shift!)
        chain.extend(
            [
                f"aresample={oversample_sr}:resampler=soxr:precision=28",
                f"aformat=sample_fmts={CANONICAL_SAMPLE_FORMAT}:channel_layouts={CANONICAL_CHANNEL_LAYOUT}",
                f"alimiter=limit={tp_lin:.5f}:attack=5:release=60:level=0:asc=1:latency=1",
                f"aresample={sr}:resampler=soxr:precision=28",
                f"aformat=sample_fmts={CANONICAL_SAMPLE_FORMAT}:channel_layouts={CANONICAL_CHANNEL_LAYOUT}",
                f"apad=whole_len={output_total_samples}",
                f"atrim=start_sample=0:end_sample={output_total_samples}",
                "asetpts=PTS-STARTPTS",
            ]
        )
        self._run_ffmpeg(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(pre_master_path),
                "-af", ",".join(chain),
                "-c:a", output_codec,
                str(output_path),
            ],
            context="master_final_mix",
        )

    def _run_ffmpeg(self, cmd: list[str], *, context: str) -> None:
        res = run_subprocess(
            cmd,
            operation=f"audio.mix_{context}",
            timeout_seconds=self.config.ffmpeg_timeout_seconds,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            err_tail = (res.stderr or "").strip()[-400:]
            raise RuntimeError(f"FFmpeg ({context}) exited {res.returncode}: {err_tail}")
