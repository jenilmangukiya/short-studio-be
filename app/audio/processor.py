"""Non-Destructive FFmpeg Audio Processing for Shorts Studio (Phase 3D.2).

Consumes a canonical Phase 3D.1 `ExecutableAudioTimeline` and executes actual FFmpeg audio
processing inside an isolated temporary workspace:
- TOCTOU-mitigated source verification & read-only staging (SHA-256 verified on copied bytes).
- Sample-accurate decoded source extraction (`aresample=44100:resampler=soxr` + `atrim=start_sample:end_sample`).
- Overlap-adjusted crossfade looping via O(log N) binary `acrossfade` filtergraphs (`c1=qsin:c2=qsin`).
- Sample-accurate fade-in / fade-out (`afade` with `qsin` curves, zero-duration fades omitted).
- Deduplicated processing of identical source+loop+fade segments across `repeated_events` occurrences.
- Decoded tail-energy verification for end-boundary truncated one-shots (prevents cutting active transient bodies).
- Post-processing technical measurement (exact decoded sample count, duration, RMS, sample peak, EBU R128 LUFS,
  true peak, silence/truncation checks, and technical loop-seam discontinuity metrics).
- Sample-accurate timeline placement materialization (`adelay=<samples>S:all=1`) for verification and
  standalone demonstration renders (unity gain only — final multi-bus mixing, loudness normalization,
  narration ducking, and render.py integration belong to Phase 3D.3).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
from app.operations import run_subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Literal

import numpy as np
import soundfile as sf
from pydantic import BaseModel, ConfigDict, Field

from app.audio.catalog import AudioLibraryCatalog
from app.audio.exceptions import UnsafePathError
from app.audio.inspector import AudioInspector, compute_file_checksum, measure_stereo_audio
from app.audio.planning import AudioProminence, PlaybackBehavior
from app.audio.timeline import ExecutableAudioPlacement, ExecutableAudioTimeline
from app.audio.types import AudioAsset, AudioLoudness, SUPPORTED_AUDIO_FORMATS
from app.config import settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical Internal Audio Processing Constants (Compatible with render.py)
# ---------------------------------------------------------------------------

CANONICAL_SAMPLE_RATE = 44100
CANONICAL_CHANNELS = 2
CANONICAL_CHANNEL_LAYOUT = "stereo"
CANONICAL_SAMPLE_FORMAT = "flt"          # FFmpeg internal float32 sample format
CANONICAL_PCM_CODEC = "pcm_f32le"        # 32-bit IEEE float WAV preserves full headroom without intermediate clipping
CANONICAL_BIT_DEPTH = 32
CANONICAL_CROSSFADE_CURVE = "qsin"       # Equal-power quarter-sine crossfade (sin^2 + cos^2 = 1)
CANONICAL_FADE_CURVE = "qsin"            # Smooth quarter-sine fade-in / fade-out

MAX_LOOP_CYCLES = 64                     # Guards against pathological filtergraphs / excessive CPU
DEFAULT_FFMPEG_TIMEOUT_SECONDS = 45.0
DEFAULT_MAX_WORKERS = 3

# Decoded tail-energy thresholds for end-boundary truncated one-shots (Section 5):
# If cutting at output_video_duration_seconds removes >=15% of total signal energy OR
# leaves a peak within 12 dB (>= 25% linear amplitude) of the clip peak, the truncation
# slices through active transient content rather than a quiet decay tail -> omit safely.
UNSAFE_TAIL_ENERGY_RATIO = 0.15
UNSAFE_TAIL_PEAK_RATIO = 0.25

AudioBus = Literal["music", "ambience", "sfx"]

ProcessingOmissionReason = Literal[
    # Upstream Phase 3D.1 timeline omission codes (preserved verbatim)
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
    # Phase 3D.2 processing omission codes
    "asset_not_found",
    "unsafe_path",
    "invalid_timeline_parameters",
    "invalid_loop_plan",
    "corrupted_or_unsupported_audio",
    "ffmpeg_processing_failed",
    "ffmpeg_timeout",
    "transient_unsafe_end_truncation",
    "unexpected_truncation_or_silence",
]


# ---------------------------------------------------------------------------
# 1. Lean Phase 3D.3 Execution Contract Models
# ---------------------------------------------------------------------------


class ProcessedAudioFormat(BaseModel):
    """Canonical PCM audio format of processed intermediate clips."""

    model_config = ConfigDict(extra="ignore")

    sample_rate: int = CANONICAL_SAMPLE_RATE
    channels: int = CANONICAL_CHANNELS
    channel_layout: str = CANONICAL_CHANNEL_LAYOUT
    codec: str = CANONICAL_PCM_CODEC
    bit_depth: int = CANONICAL_BIT_DEPTH


class ProcessedAudioMeasurements(BaseModel):
    """Technical measurements computed on the actual processed output clip.

    Strictly distinguishes measured output properties from original catalog source loudness.
    Technical metrics (such as `loop_boundary_max_step`) never prove perceptual seamlessness.
    """

    model_config = ConfigDict(extra="ignore")

    decoded_duration_seconds: float = Field(gt=0.0)
    sample_count: int = Field(gt=0)
    sample_rate: int = Field(gt=0)
    channels: int = Field(ge=1)
    channel_layout: str = CANONICAL_CHANNEL_LAYOUT
    loudness: AudioLoudness
    is_effectively_silent: bool = False
    duration_error_samples: int = 0
    loop_boundary_max_step: float | None = None
    source_loudness_metadata: AudioLoudness | None = None


class ProcessedAudioContribution(BaseModel):
    """Minimal, self-contained execution artifact for one timeline placement ready for Phase 3D.3 mixing."""

    model_config = ConfigDict(extra="ignore")

    placement_id: str
    intention_id: str
    occurrence_id: str | None = None
    occurrence_index: int | None = None
    bus: AudioBus
    asset_id: str
    asset_checksum: str
    playback_behavior: PlaybackBehavior
    source_start_sec: float = Field(ge=0.0)
    source_end_sec: float = Field(gt=0.0)
    source_start_sample: int = Field(ge=0)
    source_end_sample: int = Field(gt=0)
    timeline_start_sec: float = Field(ge=0.0)
    timeline_end_sec: float = Field(gt=0.0)
    timeline_start_sample: int = Field(ge=0)
    timeline_end_sample: int = Field(gt=0)
    processed_duration_seconds: float = Field(gt=0.0)
    processed_sample_count: int = Field(gt=0)
    audio_format: ProcessedAudioFormat
    clip_rel_path: str  # Relative to ephemeral workspace_dir; never persisted as permanent DB data
    clip_sha256: str
    reused_processed_segment: bool = False
    loop_applied: bool = False
    loop_cycles: int = Field(default=1, ge=1)
    loop_verified: bool = False
    fade_in_seconds: float = Field(default=0.0, ge=0.0)
    fade_out_seconds: float = Field(default=0.0, ge=0.0)
    prominence: AudioProminence = "subtle"
    measurements: ProcessedAudioMeasurements
    warnings: list[str] = Field(default_factory=list)


class ProcessingOmission(BaseModel):
    """Explicit record of an omitted audio placement (upstream timeline or processing failure)."""

    model_config = ConfigDict(extra="ignore")

    placement_id: str
    intention_id: str
    occurrence_id: str | None = None
    reason_code: ProcessingOmissionReason
    reason: str


class AudioProcessingResult(BaseModel):
    """Ephemeral output of Phase 3D.2 AudioProcessor ready for Phase 3D.3 multi-bus mixing.

    Supports context-manager cleanup (`with processor.process_timeline(tl) as result:`) so
    isolated temporary workspaces are deterministically removed after consumption or failure.
    Machine-specific `workspace_dir` is excluded from serialized JSON (`model_dump`).
    """

    model_config = ConfigDict(extra="ignore", arbitrary_types_allowed=True)

    schema_version: int = 1
    narration_duration_seconds: float = Field(gt=0.0)
    output_video_duration_seconds: float = Field(gt=0.0)
    output_total_samples: int = Field(gt=0)
    audio_format: ProcessedAudioFormat
    contributions: list[ProcessedAudioContribution] = Field(default_factory=list)
    omissions: list[ProcessingOmission] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    unique_clips_processed: int = 0
    reused_clip_count: int = 0
    processing_elapsed_seconds: float = 0.0

    # Ephemeral runtime handle — excluded from JSON serialization so temp paths never persist
    workspace_dir: Path | None = Field(default=None, exclude=True)
    owns_workspace: bool = Field(default=False, exclude=True)

    def resolve_clip_path(self, contribution: ProcessedAudioContribution) -> Path:
        """Safely resolve a contribution's ephemeral clip path within `workspace_dir`."""
        if self.workspace_dir is None:
            raise RuntimeError("AudioProcessingResult workspace has been cleaned up or is unset.")
        rel = Path(contribution.clip_rel_path)
        if rel.is_absolute() or any(part == ".." for part in rel.parts):
            raise UnsafePathError(f"Unsafe clip relative path: '{contribution.clip_rel_path}'")
        ws_root = self.workspace_dir.resolve()
        target = (ws_root / rel).resolve()
        if not target.is_relative_to(ws_root):
            raise UnsafePathError(f"Clip path escapes workspace: '{contribution.clip_rel_path}'")
        return target

    def contributions_for_bus(self, bus: AudioBus) -> list[ProcessedAudioContribution]:
        """Return processed contributions belonging to the specified bus ('music', 'ambience', 'sfx')."""
        return [c for c in self.contributions if c.bus == bus]

    def cleanup(self) -> None:
        """Delete the isolated temporary processing workspace if owned by this result."""
        ws = self.workspace_dir
        if ws is not None and self.owns_workspace and ws.exists():
            shutil.rmtree(ws, ignore_errors=True)
        self.workspace_dir = None
        self.owns_workspace = False

    def __enter__(self) -> "AudioProcessingResult":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()


# ---------------------------------------------------------------------------
# 2. Pure Filtergraph & Sample-Math Helpers
# ---------------------------------------------------------------------------


def seconds_to_samples(seconds: float, sample_rate: int = CANONICAL_SAMPLE_RATE) -> int:
    """Convert seconds to integer sample index using consistent half-to-even rounding."""
    return max(0, int(round(float(seconds) * int(sample_rate))))


def build_crossfade_loop_filter_chain(
    *,
    input_label: str,
    output_label: str,
    cycle_count: int,
    crossfade_samples: int,
    curve: str = CANONICAL_CROSSFADE_CURVE,
) -> str:
    """Build an O(log N) binary-decomposed FFmpeg `acrossfade` filtergraph for N overlap-adjusted cycles.

    Because `crossfade_samples < 0.5 * seg_samples`, adjacent crossfade regions never overlap, so
    power-of-two doubling produces bit-for-bit identical overlap geometry to linear chaining:
        total_samples(N) = N * seg_samples - (N - 1) * crossfade_samples
    while using O(log N) `acrossfade` nodes instead of N - 1 linear nodes.
    """
    if cycle_count < 2:
        raise ValueError(f"cycle_count must be >= 2 for crossfade looping, got {cycle_count}")
    if cycle_count > MAX_LOOP_CYCLES:
        raise ValueError(f"cycle_count ({cycle_count}) exceeds safety limit ({MAX_LOOP_CYCLES})")
    if crossfade_samples < 1:
        raise ValueError(f"crossfade_samples must be >= 1, got {crossfade_samples}")

    bits = [k for k in range(cycle_count.bit_length()) if (cycle_count >> k) & 1]
    max_k = cycle_count.bit_length() - 1
    xf_spec = f"acrossfade=ns={crossfade_samples}:o=1:c1={curve}:c2={curve}"

    parts: list[str] = []
    accum_labels: list[str] = []
    cur_label = input_label

    for k in range(max_k + 1):
        need_accum = k in bits
        need_double = k < max_k
        copies = (1 if need_accum else 0) + (2 if need_double else 0)

        if copies == 1:
            # Must be need_accum only (at max_k)
            accum_labels.append(cur_label)
            continue

        split_outs: list[str] = []
        acc_lbl: str | None = None
        if need_accum:
            acc_lbl = f"xf_acc_{k}"
            split_outs.append(acc_lbl)
        dbl_a = f"xf_d{k}a"
        dbl_b = f"xf_d{k}b"
        if need_double:
            split_outs.extend([dbl_a, dbl_b])

        outs_str = "".join(f"[{lbl}]" for lbl in split_outs)
        parts.append(f"[{cur_label}]asplit={copies}{outs_str}")

        if acc_lbl is not None:
            accum_labels.append(acc_lbl)

        if need_double:
            next_lbl = f"xf_pow_{k + 1}"
            parts.append(f"[{dbl_a}][{dbl_b}]{xf_spec}[{next_lbl}]")
            cur_label = next_lbl

    if len(accum_labels) == 1:
        # Rename final single accumulator cleanly via anull to guarantee requested output_label
        parts.append(f"[{accum_labels[0]}]anull[{output_label}]")
    else:
        acc_cur = accum_labels[0]
        for idx in range(1, len(accum_labels)):
            nxt = accum_labels[idx]
            target_lbl = output_label if idx == len(accum_labels) - 1 else f"xf_sum_{idx}"
            parts.append(f"[{acc_cur}][{nxt}]{xf_spec}[{target_lbl}]")
            acc_cur = target_lbl

    return ";".join(parts)


def build_clip_filter_complex(
    *,
    sample_rate: int,
    source_start_sample: int,
    source_end_sample: int,
    loop_strategy: str,
    cycle_count: int,
    crossfade_samples: int,
    final_samples: int,
    fade_in_samples: int,
    fade_out_samples: int,
    pad_short_source_to_segment: bool = False,
) -> str:
    """Build deterministic sample-accurate FFmpeg filter_complex for one clip."""
    if source_end_sample <= source_start_sample:
        raise ValueError(
            f"source_end_sample ({source_end_sample}) must be > source_start_sample ({source_start_sample})"
        )
    if final_samples <= 0:
        raise ValueError(f"final_samples must be > 0, got {final_samples}")

    seg_samples = source_end_sample - source_start_sample
    chains: list[str] = []

    # 1. Decode -> high-precision libsoxr resample -> float32 stereo -> sample-accurate atrim
    extract_filters = [
        f"aresample={sample_rate}:resampler=soxr:precision=28",
        f"aformat=sample_fmts={CANONICAL_SAMPLE_FORMAT}:channel_layouts={CANONICAL_CHANNEL_LAYOUT}",
        f"atrim=start_sample={source_start_sample}:end_sample={source_end_sample}",
        "asetpts=PTS-STARTPTS",
    ]
    if pad_short_source_to_segment:
        extract_filters.append(f"apad=whole_len={seg_samples}")
        extract_filters.append(f"atrim=start_sample=0:end_sample={seg_samples}")
        extract_filters.append("asetpts=PTS-STARTPTS")

    chains.append(f"[0:a]{','.join(extract_filters)}[seg]")
    cur_label = "seg"

    # 2. Optional overlap-adjusted crossfade looping + exact final sample trim
    if loop_strategy == "crossfade_loop" and cycle_count > 1:
        loop_chain = build_crossfade_loop_filter_chain(
            input_label=cur_label,
            output_label="looped",
            cycle_count=cycle_count,
            crossfade_samples=crossfade_samples,
            curve=CANONICAL_CROSSFADE_CURVE,
        )
        chains.append(loop_chain)
        chains.append(
            f"[looped]atrim=start_sample=0:end_sample={final_samples},asetpts=PTS-STARTPTS[trimmed]"
        )
        cur_label = "trimmed"
    elif final_samples < seg_samples:
        chains.append(
            f"[{cur_label}]atrim=start_sample=0:end_sample={final_samples},asetpts=PTS-STARTPTS[trimmed]"
        )
        cur_label = "trimmed"

    # 3. Sample-accurate fade-in / fade-out (omitted completely when 0 samples)
    post_filters: list[str] = []
    if fade_in_samples > 0:
        fi_ns = min(fade_in_samples, final_samples)
        post_filters.append(f"afade=t=in:ss=0:ns={fi_ns}:c={CANONICAL_FADE_CURVE}")
    if fade_out_samples > 0:
        fo_ns = min(fade_out_samples, final_samples)
        fo_ss = max(0, final_samples - fo_ns)
        post_filters.append(f"afade=t=out:ss={fo_ss}:ns={fo_ns}:c={CANONICAL_FADE_CURVE}")

    if post_filters:
        chains.append(f"[{cur_label}]{','.join(post_filters)}[out]")
    else:
        chains.append(f"[{cur_label}]anull[out]")

    return ";".join(chains)


# ---------------------------------------------------------------------------
# 3. Canonical AudioProcessor Service
# ---------------------------------------------------------------------------


class AudioProcessor:
    """Non-destructive FFmpeg processor consuming Phase 3D.1 ExecutableAudioTimeline."""

    def __init__(
        self,
        catalog: AudioLibraryCatalog | None = None,
        sample_rate: int = CANONICAL_SAMPLE_RATE,
        ffmpeg_timeout_seconds: float = DEFAULT_FFMPEG_TIMEOUT_SECONDS,
        max_workers: int = DEFAULT_MAX_WORKERS,
        inspector: AudioInspector | None = None,
    ) -> None:
        self.catalog = catalog or AudioLibraryCatalog(settings.resolved_audio_library_dir)
        self.sample_rate = int(sample_rate)
        self.ffmpeg_timeout_seconds = float(ffmpeg_timeout_seconds)
        self.max_workers = max(1, int(max_workers))
        self.inspector = inspector or AudioInspector(cache_file=None)

    def process_timeline(
        self,
        timeline: ExecutableAudioTimeline | dict[str, Any],
        *,
        work_dir: Path | None = None,
        measure_loudness: bool = True,
    ) -> AudioProcessingResult:
        """Process all placements in an ExecutableAudioTimeline into verified canonical PCM clips.

        - Validates eligibility, canonical asset identity, relative path containment, and SHA-256
          checksum by staging each unique source file once into an isolated workspace (eliminating
          check-to-FFmpeg-open TOCTOU races against library files).
        - Deduplicates identical `(asset_checksum, source_samples, loop_plan, fades)` segments across
          repeated occurrences so FFmpeg never redundantly decodes the same segment.
        - Isolates optional placement failures as explicit `ProcessingOmission` entries while
          preserving all valid independent contributions.
        """
        t0 = time.perf_counter()
        tl = (
            timeline
            if isinstance(timeline, ExecutableAudioTimeline)
            else ExecutableAudioTimeline.model_validate(timeline)
        )

        audio_fmt = ProcessedAudioFormat(
            sample_rate=self.sample_rate,
            channels=CANONICAL_CHANNELS,
            channel_layout=CANONICAL_CHANNEL_LAYOUT,
            codec=CANONICAL_PCM_CODEC,
            bit_depth=CANONICAL_BIT_DEPTH,
        )
        output_total_samples = max(1, seconds_to_samples(tl.output_video_duration_seconds, self.sample_rate))

        # Preserve upstream Phase 3D.1 omissions verbatim
        omissions: list[ProcessingOmission] = [
            ProcessingOmission(
                placement_id=o.occurrence_id or o.intention_id,
                intention_id=o.intention_id,
                occurrence_id=o.occurrence_id,
                reason_code=o.reason_code,
                reason=o.reason,
            )
            for o in tl.omitted_cues
        ]
        run_warnings: list[str] = list(tl.warnings)

        # Fast-path for intentionally silent / empty timelines (no temp directory needed unless caller supplied one)
        if not tl.placements:
            return AudioProcessingResult(
                schema_version=1,
                narration_duration_seconds=tl.narration_duration_seconds,
                output_video_duration_seconds=tl.output_video_duration_seconds,
                output_total_samples=output_total_samples,
                audio_format=audio_fmt,
                contributions=[],
                omissions=omissions,
                warnings=run_warnings,
                unique_clips_processed=0,
                reused_clip_count=0,
                processing_elapsed_seconds=round(time.perf_counter() - t0, 4),
                workspace_dir=None,
                owns_workspace=False,
            )

        # Create isolated temporary workspace
        if work_dir is not None:
            ws_dir = Path(work_dir)
            ws_dir.mkdir(parents=True, exist_ok=True)
            owns_ws = False
        else:
            ws_dir = Path(tempfile.mkdtemp(prefix="shorts_audio_proc_"))
            owns_ws = True

        staging_dir = ws_dir / "staging"
        clips_dir = ws_dir / "clips"
        staging_dir.mkdir(parents=True, exist_ok=True)
        clips_dir.mkdir(parents=True, exist_ok=True)

        # Thread-safe caches scoped strictly to this single execution
        stage_lock = threading.Lock()
        staged_cache: dict[str, tuple[Path | None, AudioAsset | None, ProcessingOmissionReason | None, str | None]] = {}

        try:
            # Phase A: Validate & stage each placement, grouping identical clip specs for deduplication
            validated_entries: list[dict[str, Any]] = []
            unique_jobs: dict[tuple[Any, ...], dict[str, Any]] = {}

            for idx, pl in enumerate(tl.placements):
                pid = pl.occurrence_id or pl.intention_id

                # 1. Verify timeline parameters & loop plan sanity before touching disk
                param_err = self._validate_placement_parameters(pl, tl.output_video_duration_seconds)
                if param_err is not None:
                    code, msg = param_err
                    omissions.append(
                        ProcessingOmission(
                            placement_id=pid,
                            intention_id=pl.intention_id,
                            occurrence_id=pl.occurrence_id,
                            reason_code=code,
                            reason=msg,
                        )
                    )
                    continue

                # 2. Verify catalog asset, eligibility, path containment & stage verified copy (TOCTOU-safe)
                staged_path, asset, err_code, err_msg = self._stage_verified_source(
                    placement=pl,
                    staging_dir=staging_dir,
                    staged_cache=staged_cache,
                    stage_lock=stage_lock,
                )
                if staged_path is None or asset is None:
                    omissions.append(
                        ProcessingOmission(
                            placement_id=pid,
                            intention_id=pl.intention_id,
                            occurrence_id=pl.occurrence_id,
                            reason_code=err_code or "asset_integrity_failed",
                            reason=err_msg or f"Asset '{pl.asset_id}' failed pre-processing integrity verification.",
                        )
                    )
                    run_warnings.append(f"Omitted '{pid}': {err_msg}")
                    continue

                # 3. Verify source extraction bounds against catalog technical duration
                if (
                    pl.source_start_sec < 0.0
                    or pl.source_end_sec <= pl.source_start_sec
                    or pl.source_end_sec > asset.technical.duration_seconds + 0.05
                ):
                    omissions.append(
                        ProcessingOmission(
                            placement_id=pid,
                            intention_id=pl.intention_id,
                            occurrence_id=pl.occurrence_id,
                            reason_code="invalid_source_region",
                            reason=(
                                f"Source extraction [{pl.source_start_sec:.4f}, {pl.source_end_sec:.4f}] exceeds "
                                f"asset '{asset.id}' duration ({asset.technical.duration_seconds:.4f}s)."
                            ),
                        )
                    )
                    continue

                # 4. Compute exact sample coordinates
                src_start_s = seconds_to_samples(pl.source_start_sec, self.sample_rate)
                src_end_s = seconds_to_samples(pl.source_end_sec, self.sample_rate)
                if src_end_s <= src_start_s:
                    omissions.append(
                        ProcessingOmission(
                            placement_id=pid,
                            intention_id=pl.intention_id,
                            occurrence_id=pl.occurrence_id,
                            reason_code="invalid_source_region",
                            reason=f"Source region rounds to zero samples at {self.sample_rate} Hz.",
                        )
                    )
                    continue

                tl_start_s = seconds_to_samples(pl.timeline_start_sec, self.sample_rate)
                tl_end_s = min(output_total_samples, seconds_to_samples(pl.timeline_end_sec, self.sample_rate))
                final_samples = tl_end_s - tl_start_s
                if final_samples <= 0:
                    omissions.append(
                        ProcessingOmission(
                            placement_id=pid,
                            intention_id=pl.intention_id,
                            occurrence_id=pl.occurrence_id,
                            reason_code="zero_length_interval",
                            reason=f"Placement '{pid}' resolves to zero timeline samples.",
                        )
                    )
                    continue

                lp = pl.loop_plan
                xf_samples = seconds_to_samples(lp.crossfade_seconds, self.sample_rate) if lp.cycle_count > 1 else 0
                if lp.strategy == "crossfade_loop" and lp.cycle_count > 1:
                    seg_s = src_end_s - src_start_s
                    if xf_samples < 1 or xf_samples >= seg_s // 2:
                        omissions.append(
                            ProcessingOmission(
                                placement_id=pid,
                                intention_id=pl.intention_id,
                                occurrence_id=pl.occurrence_id,
                                reason_code="invalid_loop_plan",
                                reason=(
                                    f"Crossfade samples ({xf_samples}) invalid for segment samples ({seg_s})."
                                ),
                            )
                        )
                        continue
                    eff_samples = lp.cycle_count * seg_s - (lp.cycle_count - 1) * xf_samples
                    if final_samples > eff_samples + 4:
                        omissions.append(
                            ProcessingOmission(
                                placement_id=pid,
                                intention_id=pl.intention_id,
                                occurrence_id=pl.occurrence_id,
                                reason_code="invalid_loop_plan",
                                reason=(
                                    f"Requested final samples ({final_samples}) exceed overlap-adjusted "
                                    f"effective samples ({eff_samples}) for {lp.cycle_count} cycles."
                                ),
                            )
                        )
                        continue
                    final_samples = min(final_samples, eff_samples)
                    tl_end_s = tl_start_s + final_samples

                fade_in_s = seconds_to_samples(pl.fade_in_seconds, self.sample_rate)
                fade_out_s = seconds_to_samples(pl.fade_out_seconds, self.sample_rate)
                orig_src_end_s = (
                    seconds_to_samples(pl.original_source_end_sec, self.sample_rate)
                    if (pl.end_boundary_truncated and pl.original_source_end_sec is not None)
                    else None
                )

                # Deduplication key: identical verified audio + source span + loop + fades + end-truncation check
                clip_key = (
                    asset.technical.checksum,
                    src_start_s,
                    src_end_s,
                    lp.strategy,
                    lp.cycle_count,
                    xf_samples,
                    final_samples,
                    fade_in_s,
                    fade_out_s,
                    bool(pl.end_boundary_truncated),
                    orig_src_end_s,
                )

                if clip_key not in unique_jobs:
                    clip_idx = len(unique_jobs) + 1
                    clip_filename = f"clip_{clip_idx:03d}_{asset.id[:24]}.wav"
                    unique_jobs[clip_key] = {
                        "clip_key": clip_key,
                        "clip_rel_path": f"clips/{clip_filename}",
                        "clip_abs_path": clips_dir / clip_filename,
                        "staged_path": staged_path,
                        "asset": asset,
                        "src_start_s": src_start_s,
                        "src_end_s": src_end_s,
                        "loop_strategy": lp.strategy,
                        "cycle_count": lp.cycle_count,
                        "loop_verified": lp.loop_verified,
                        "xf_samples": xf_samples,
                        "final_samples": final_samples,
                        "fade_in_s": fade_in_s,
                        "fade_out_s": fade_out_s,
                        "end_boundary_truncated": bool(pl.end_boundary_truncated),
                        "orig_src_end_s": orig_src_end_s,
                        "measure_loudness": measure_loudness,
                    }

                validated_entries.append(
                    {
                        "order_idx": idx,
                        "placement": pl,
                        "placement_id": pid,
                        "asset": asset,
                        "clip_key": clip_key,
                        "src_start_s": src_start_s,
                        "src_end_s": src_end_s,
                        "tl_start_s": tl_start_s,
                        "tl_end_s": tl_end_s,
                        "final_samples": final_samples,
                    }
                )

            # Phase B: Execute unique FFmpeg clip jobs with bounded concurrency
            job_outcomes: dict[tuple[Any, ...], dict[str, Any]] = {}
            if unique_jobs:
                worker_count = min(self.max_workers, len(unique_jobs))
                if worker_count == 1:
                    for key, job in unique_jobs.items():
                        job_outcomes[key] = self._execute_clip_job(job)
                else:
                    with ThreadPoolExecutor(max_workers=worker_count) as pool:
                        fut_to_key = {
                            pool.submit(self._execute_clip_job, job): key
                            for key, job in unique_jobs.items()
                        }
                        for fut in as_completed(fut_to_key):
                            key = fut_to_key[fut]
                            try:
                                job_outcomes[key] = fut.result()
                            except Exception as exc:
                                job_outcomes[key] = {
                                    "ok": False,
                                    "reason_code": "ffmpeg_processing_failed",
                                    "reason": f"Unexpected processing error: {exc}",
                                }

            # Phase C: Assemble independent ProcessedAudioContribution entries
            contributions: list[ProcessedAudioContribution] = []
            seen_keys: set[tuple[Any, ...]] = set()
            unique_ok_keys: set[tuple[Any, ...]] = set()
            reused_count = 0

            for entry in validated_entries:
                pl: ExecutableAudioPlacement = entry["placement"]
                pid: str = entry["placement_id"]
                asset: AudioAsset = entry["asset"]
                key = entry["clip_key"]
                outcome = job_outcomes[key]

                if not outcome.get("ok"):
                    omissions.append(
                        ProcessingOmission(
                            placement_id=pid,
                            intention_id=pl.intention_id,
                            occurrence_id=pl.occurrence_id,
                            reason_code=outcome.get("reason_code", "ffmpeg_processing_failed"),
                            reason=outcome.get("reason", "Audio clip processing failed."),
                        )
                    )
                    run_warnings.append(f"Omitted '{pid}': {outcome.get('reason')}")
                    continue

                is_reused = key in seen_keys
                seen_keys.add(key)
                unique_ok_keys.add(key)
                if is_reused:
                    reused_count += 1

                measurements: ProcessedAudioMeasurements = outcome["measurements"]
                actual_samples = measurements.sample_count
                tl_start_s = entry["tl_start_s"]
                tl_end_s = min(output_total_samples, tl_start_s + actual_samples)

                combined_warnings = list(pl.quality_warnings) + list(outcome.get("warnings") or [])
                contributions.append(
                    ProcessedAudioContribution(
                        placement_id=pid,
                        intention_id=pl.intention_id,
                        occurrence_id=pl.occurrence_id,
                        occurrence_index=pl.occurrence_index,
                        bus=pl.asset_type,
                        asset_id=asset.id,
                        asset_checksum=asset.technical.checksum,
                        playback_behavior=pl.playback_behavior,
                        source_start_sec=pl.source_start_sec,
                        source_end_sec=pl.source_end_sec,
                        source_start_sample=entry["src_start_s"],
                        source_end_sample=entry["src_end_s"],
                        timeline_start_sec=round(tl_start_s / self.sample_rate, 6),
                        timeline_end_sec=round(tl_end_s / self.sample_rate, 6),
                        timeline_start_sample=tl_start_s,
                        timeline_end_sample=tl_end_s,
                        processed_duration_seconds=measurements.decoded_duration_seconds,
                        processed_sample_count=actual_samples,
                        audio_format=audio_fmt,
                        clip_rel_path=outcome["clip_rel_path"],
                        clip_sha256=outcome["clip_sha256"],
                        reused_processed_segment=is_reused,
                        loop_applied=(pl.loop_plan.strategy == "crossfade_loop" and pl.loop_plan.cycle_count > 1),
                        loop_cycles=pl.loop_plan.cycle_count,
                        loop_verified=pl.loop_plan.loop_verified,
                        fade_in_seconds=pl.fade_in_seconds,
                        fade_out_seconds=pl.fade_out_seconds,
                        prominence=pl.prominence,
                        measurements=measurements,
                        warnings=combined_warnings,
                    )
                )

            # Deterministic output ordering
            bus_order = {"music": 0, "ambience": 1, "sfx": 2}
            contributions.sort(
                key=lambda c: (
                    c.timeline_start_sample,
                    bus_order.get(c.bus, 3),
                    c.intention_id,
                    c.occurrence_index or 0,
                )
            )

            # Clean staging copies immediately; only final clips are needed by Phase 3D.3
            shutil.rmtree(staging_dir, ignore_errors=True)

            return AudioProcessingResult(
                schema_version=1,
                narration_duration_seconds=tl.narration_duration_seconds,
                output_video_duration_seconds=tl.output_video_duration_seconds,
                output_total_samples=output_total_samples,
                audio_format=audio_fmt,
                contributions=contributions,
                omissions=omissions,
                warnings=run_warnings,
                unique_clips_processed=len(unique_ok_keys),
                reused_clip_count=reused_count,
                processing_elapsed_seconds=round(time.perf_counter() - t0, 4),
                workspace_dir=ws_dir,
                owns_workspace=owns_ws,
            )
        except Exception:
            if owns_ws and ws_dir.exists():
                shutil.rmtree(ws_dir, ignore_errors=True)
            raise

    # ------------------------------------------------------------------
    # Sample-Accurate Timeline Placement Materializer (Unity Gain Only)
    # ------------------------------------------------------------------

    def materialize_placed_track(
        self,
        result: AudioProcessingResult,
        output_path: Path,
        *,
        contributions: list[ProcessedAudioContribution] | None = None,
        output_codec: Literal["pcm_f32le", "pcm_s24le", "pcm_s16le"] = CANONICAL_PCM_CODEC,
    ) -> dict[str, Any]:
        """Place processed contributions at exact sample positions onto an output-length WAV (unity gain).

        Uses sample-accurate `adelay=<timeline_start_sample>S:all=1` + `apad=whole_len=<total_samples>`
        + `atrim=start_sample=0:end_sample=<total_samples>` and unity-gain `amix=normalize=0`.
        Applies NO loudness normalization, NO gain balancing, and NO narration ducking (Phase 3D.3).
        """
        selected = list(result.contributions if contributions is None else contributions)
        total_samples = result.output_total_samples
        sr = result.audio_format.sample_rate
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        if not selected:
            # Pure silence track matching exact output duration
            cmd = [
                "ffmpeg",
                "-y",
                "-v", "error",
                "-f", "lavfi",
                "-i", f"anullsrc=r={sr}:cl={CANONICAL_CHANNEL_LAYOUT}",
                "-af", f"atrim=start_sample=0:end_sample={total_samples},asetpts=PTS-STARTPTS",
                "-c:a", output_codec,
                str(output_path),
            ]
            self._run_ffmpeg(cmd, context="materialize_silence_track")
            info = sf.info(output_path)
            return {
                "path": str(output_path),
                "sample_count": info.frames,
                "duration_seconds": round(info.frames / float(info.samplerate), 6),
                "sample_rate": info.samplerate,
                "channels": info.channels,
                "placed_count": 0,
            }

        cmd = ["ffmpeg", "-y", "-v", "error"]
        filter_parts: list[str] = []
        mix_labels: list[str] = []

        for idx, c in enumerate(selected):
            clip_abs = result.resolve_clip_path(c)
            if not clip_abs.is_file():
                raise FileNotFoundError(f"Processed clip missing for '{c.placement_id}': {clip_abs}")
            # Re-verify clip checksum before opening
            if compute_file_checksum(clip_abs) != c.clip_sha256:
                raise RuntimeError(f"Processed clip checksum mismatch for '{c.placement_id}'")

            cmd.extend(["-i", str(clip_abs)])
            lbl = f"p{idx}"
            delay_s = max(0, int(c.timeline_start_sample))
            chain_items: list[str] = [
                f"aformat=sample_fmts={CANONICAL_SAMPLE_FORMAT}:channel_layouts={CANONICAL_CHANNEL_LAYOUT}",
            ]
            if delay_s > 0:
                chain_items.append(f"adelay={delay_s}S:all=1")
            chain_items.extend(
                [
                    f"apad=whole_len={total_samples}",
                    f"atrim=start_sample=0:end_sample={total_samples}",
                    "asetpts=PTS-STARTPTS",
                ]
            )
            filter_parts.append(f"[{idx}:a]{','.join(chain_items)}[{lbl}]")
            mix_labels.append(f"[{lbl}]")

        if len(mix_labels) == 1:
            filter_parts.append(f"{mix_labels[0]}anull[out]")
        else:
            # normalize=0 preserves exact unity gain (no auto-scaling / mixing gain decisions here)
            filter_parts.append(
                f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0:normalize=0,"
                f"atrim=start_sample=0:end_sample={total_samples},asetpts=PTS-STARTPTS[out]"
            )

        cmd.extend(
            [
                "-filter_complex", ";".join(filter_parts),
                "-map", "[out]",
                "-c:a", output_codec,
                str(output_path),
            ]
        )
        self._run_ffmpeg(cmd, context="materialize_placed_track")

        info = sf.info(output_path)
        return {
            "path": str(output_path),
            "sample_count": info.frames,
            "duration_seconds": round(info.frames / float(info.samplerate), 6),
            "sample_rate": info.samplerate,
            "channels": info.channels,
            "placed_count": len(selected),
        }

    # ------------------------------------------------------------------
    # Internal Security, Staging, Execution & Measurement Helpers
    # ------------------------------------------------------------------

    def _validate_placement_parameters(
        self,
        pl: ExecutableAudioPlacement,
        output_duration_sec: float,
    ) -> tuple[ProcessingOmissionReason, str] | None:
        """Verify executable timeline parameters and loop bounds before touching disk."""
        if pl.timeline_start_sec < 0.0 or pl.timeline_end_sec <= pl.timeline_start_sec:
            return (
                "invalid_timeline_parameters",
                f"Invalid timeline bounds [{pl.timeline_start_sec}, {pl.timeline_end_sec}].",
            )
        if pl.timeline_end_sec > output_duration_sec + 0.01:
            return (
                "out_of_timeline_bounds",
                f"Placement end ({pl.timeline_end_sec:.4f}s) exceeds output video duration ({output_duration_sec:.4f}s).",
            )
        if pl.fade_in_seconds < 0.0 or pl.fade_out_seconds < 0.0:
            return ("invalid_timeline_parameters", "Negative fade duration is invalid.")

        lp = pl.loop_plan
        if lp.cycle_count < 1 or lp.cycle_count > MAX_LOOP_CYCLES:
            return (
                "invalid_loop_plan",
                f"Loop cycle_count ({lp.cycle_count}) outside safe range [1, {MAX_LOOP_CYCLES}].",
            )
        if lp.strategy == "crossfade_loop" and lp.cycle_count > 1:
            if lp.crossfade_seconds <= 0.0 or lp.crossfade_seconds >= lp.source_segment_seconds * 0.5:
                return (
                    "invalid_loop_plan",
                    f"Crossfade ({lp.crossfade_seconds}s) must be in (0, 0.5 * seg) for {lp.source_segment_seconds}s segment.",
                )
        return None

    def _stage_verified_source(
        self,
        *,
        placement: ExecutableAudioPlacement,
        staging_dir: Path,
        staged_cache: dict[str, tuple[Path | None, AudioAsset | None, ProcessingOmissionReason | None, str | None]],
        stage_lock: threading.Lock,
    ) -> tuple[Path | None, AudioAsset | None, ProcessingOmissionReason | None, str | None]:
        """Verify catalog eligibility + path safety + SHA-256 while copying once to isolated staging.

        Mitigates check-to-FFmpeg-open TOCTOU races by hashing the exact bytes copied into the
        private 0o600 staging file and passing only that private copy to FFmpeg.
        """
        asset = self.catalog.get(placement.asset_id)
        if asset is None:
            return None, None, "asset_not_found", f"Asset '{placement.asset_id}' not found in audio catalog."

        if not asset.is_eligible_for_production:
            return None, None, "asset_ineligible", f"Asset '{asset.id}' is not eligible for production."

        if asset.technical.format.lower() not in SUPPORTED_AUDIO_FORMATS:
            return (
                None,
                None,
                "corrupted_or_unsupported_audio",
                f"Unsupported audio format '{asset.technical.format}' for asset '{asset.id}'.",
            )

        if placement.asset_path != asset.technical.path:
            return (
                None,
                None,
                "unsafe_path",
                f"Placement asset_path '{placement.asset_path}' does not match canonical catalog path '{asset.technical.path}'.",
            )

        if placement.asset_checksum != asset.technical.checksum:
            return (
                None,
                None,
                "asset_integrity_failed",
                f"Placement checksum does not match catalog checksum for asset '{asset.id}'.",
            )

        cache_key = f"{asset.id}:{asset.technical.checksum}"
        with stage_lock:
            if cache_key in staged_cache:
                return staged_cache[cache_key]

        # Path containment & symlink escape check
        try:
            resolved_src = self.catalog.validator.verify_safe_path(asset.technical.path)
        except UnsafePathError as exc:
            res = (None, None, "unsafe_path", str(exc))
            with stage_lock:
                staged_cache[cache_key] = res
            return res

        if not resolved_src.exists() or not resolved_src.is_file():
            res = (None, None, "asset_integrity_failed", f"Audio file missing on disk: '{asset.technical.path}'")
            with stage_lock:
                staged_cache[cache_key] = res
            return res

        # Copy bytes via O_NOFOLLOW into private 0o600 staged file while computing SHA-256 on exact bytes copied
        suffix = Path(asset.technical.path).suffix.lower() or f".{asset.technical.format.lower()}"
        staged_file = staging_dir / f"{asset.technical.checksum[:24]}{suffix}"

        hasher = hashlib.sha256()
        copied_bytes = 0
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            src_fd = os.open(str(resolved_src), flags)
            try:
                dst_fd = os.open(str(staged_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    while True:
                        chunk = os.read(src_fd, 65536)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        copied_bytes += len(chunk)
                        os.write(dst_fd, chunk)
                finally:
                    os.close(dst_fd)
            finally:
                os.close(src_fd)
        except OSError as exc:
            staged_file.unlink(missing_ok=True)
            res = (None, None, "asset_integrity_failed", f"Failed to safely stage '{asset.id}': {exc}")
            with stage_lock:
                staged_cache[cache_key] = res
            return res

        computed_sha = hasher.hexdigest()
        if copied_bytes != asset.technical.file_size_bytes or computed_sha != asset.technical.checksum:
            staged_file.unlink(missing_ok=True)
            res = (
                None,
                None,
                "asset_integrity_failed",
                (
                    f"Integrity verification failed for '{asset.id}': "
                    f"size={copied_bytes}/{asset.technical.file_size_bytes}, "
                    f"sha256={computed_sha[:12]}/{asset.technical.checksum[:12]}."
                ),
            )
            with stage_lock:
                staged_cache[cache_key] = res
            return res

        res = (staged_file, asset, None, None)
        with stage_lock:
            staged_cache[cache_key] = res
        return res

    def _execute_clip_job(self, job: dict[str, Any]) -> dict[str, Any]:
        """Execute one unique FFmpeg extraction/loop/fade job and inspect actual decoded output."""
        staged_path: Path = job["staged_path"]
        asset: AudioAsset = job["asset"]
        clip_abs: Path = job["clip_abs_path"]
        src_start_s: int = job["src_start_s"]
        src_end_s: int = job["src_end_s"]
        loop_strategy: str = job["loop_strategy"]
        cycle_count: int = job["cycle_count"]
        xf_samples: int = job["xf_samples"]
        final_samples: int = job["final_samples"]
        fade_in_s: int = job["fade_in_s"]
        fade_out_s: int = job["fade_out_s"]
        end_boundary_truncated: bool = job["end_boundary_truncated"]
        orig_src_end_s: int | None = job["orig_src_end_s"]
        measure_loudness: bool = job["measure_loudness"]

        warnings: list[str] = []

        # 1. Probe staged source with ffprobe to catch corrupted/unreadable files early
        try:
            probe = self._probe_audio_stream(staged_path)
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "reason_code": "ffmpeg_timeout",
                "reason": f"ffprobe timed out inspecting staged asset '{asset.id}'.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "reason_code": "corrupted_or_unsupported_audio",
                "reason": f"Staged audio '{asset.id}' failed ffprobe inspection: {exc}",
            }

        probed_dur = float(probe.get("duration") or 0.0)
        if probed_dur <= 0.0:
            return {
                "ok": False,
                "reason_code": "corrupted_or_unsupported_audio",
                "reason": f"Staged audio '{asset.id}' reports non-positive duration ({probed_dur}).",
            }

        # 2. Decoded tail-energy verification for end-boundary truncated one-shots (Section 5)
        if end_boundary_truncated and orig_src_end_s is not None and orig_src_end_s > src_end_s:
            safe_trunc, trunc_reason = self._verify_end_truncation_safety(
                staged_path=staged_path,
                src_start_s=src_start_s,
                cut_end_s=src_end_s,
                full_end_s=orig_src_end_s,
                asset_id=asset.id,
            )
            if not safe_trunc:
                return {
                    "ok": False,
                    "reason_code": "transient_unsafe_end_truncation",
                    "reason": trunc_reason,
                }
            warnings.append(trunc_reason)

        # Determine if source_end_s sits within ~15ms of compressed file EOF so we avoid 1-2 sample priming shortfalls
        seg_samples = src_end_s - src_start_s
        probed_samples = seconds_to_samples(probed_dur, self.sample_rate)
        near_eof = abs(src_end_s - probed_samples) <= int(0.02 * self.sample_rate)

        # 3. Build deterministic filter_complex and execute FFmpeg
        try:
            filter_complex = build_clip_filter_complex(
                sample_rate=self.sample_rate,
                source_start_sample=src_start_s,
                source_end_sample=src_end_s,
                loop_strategy=loop_strategy,
                cycle_count=cycle_count,
                crossfade_samples=xf_samples,
                final_samples=final_samples,
                fade_in_samples=fade_in_s,
                fade_out_samples=fade_out_s,
                pad_short_source_to_segment=near_eof,
            )
        except ValueError as exc:
            return {
                "ok": False,
                "reason_code": "invalid_loop_plan",
                "reason": str(exc),
            }

        cmd = [
            "ffmpeg",
            "-y",
            "-v", "error",
            "-i", str(staged_path),
            "-filter_complex", filter_complex,
            "-map", "[out]",
            "-c:a", CANONICAL_PCM_CODEC,
            str(clip_abs),
        ]

        try:
            self._run_ffmpeg(cmd, context=f"process_clip:{asset.id}")
        except subprocess.TimeoutExpired:
            clip_abs.unlink(missing_ok=True)
            return {
                "ok": False,
                "reason_code": "ffmpeg_timeout",
                "reason": f"FFmpeg timed out after {self.ffmpeg_timeout_seconds}s processing '{asset.id}'.",
            }
        except Exception as exc:
            clip_abs.unlink(missing_ok=True)
            return {
                "ok": False,
                "reason_code": "ffmpeg_processing_failed",
                "reason": f"FFmpeg failed processing '{asset.id}': {exc}",
            }

        if not clip_abs.is_file() or clip_abs.stat().st_size == 0:
            clip_abs.unlink(missing_ok=True)
            return {
                "ok": False,
                "reason_code": "unexpected_truncation_or_silence",
                "reason": f"FFmpeg produced an empty output clip for '{asset.id}'.",
            }

        # 4. Inspect actual processed output samples, ffprobe stream, and loudness
        try:
            measurements, meas_warnings = self._inspect_processed_clip(
                clip_path=clip_abs,
                expected_samples=final_samples,
                asset=asset,
                loop_applied=(loop_strategy == "crossfade_loop" and cycle_count > 1),
                seg_samples=seg_samples,
                xf_samples=xf_samples,
                cycle_count=cycle_count,
                measure_loudness=measure_loudness,
            )
        except Exception as exc:
            clip_abs.unlink(missing_ok=True)
            return {
                "ok": False,
                "reason_code": "corrupted_or_unsupported_audio",
                "reason": f"Processed clip inspection failed for '{asset.id}': {exc}",
            }

        warnings.extend(meas_warnings)

        # Reject severe unexpected truncation (> 50ms or > 5% shorter than expected)
        max_shortfall = max(256, int(0.05 * self.sample_rate))
        if measurements.sample_count < final_samples - max_shortfall:
            clip_abs.unlink(missing_ok=True)
            return {
                "ok": False,
                "reason_code": "unexpected_truncation_or_silence",
                "reason": (
                    f"Processed clip for '{asset.id}' was unexpectedly truncated: "
                    f"got {measurements.sample_count} samples, expected {final_samples}."
                ),
            }

        if measurements.is_effectively_silent:
            warnings.append(
                f"Processed clip for '{asset.id}' measured effectively silent (peak {measurements.loudness.sample_peak_dbfs} dBFS)."
            )

        clip_sha = compute_file_checksum(clip_abs)
        return {
            "ok": True,
            "clip_rel_path": job["clip_rel_path"],
            "clip_sha256": clip_sha,
            "measurements": measurements,
            "warnings": warnings,
        }

    def _verify_end_truncation_safety(
        self,
        *,
        staged_path: Path,
        src_start_s: int,
        cut_end_s: int,
        full_end_s: int,
        asset_id: str,
    ) -> tuple[bool, str]:
        """Decode the natural source region and verify whether end-boundary truncation cuts active transient energy."""
        fg = (
            f"[0:a]aresample={self.sample_rate}:resampler=soxr:precision=28,"
            f"aformat=sample_fmts={CANONICAL_SAMPLE_FORMAT}:channel_layouts={CANONICAL_CHANNEL_LAYOUT},"
            f"atrim=start_sample={src_start_s}:end_sample={full_end_s},asetpts=PTS-STARTPTS[out]"
        )
        cmd = [
            "ffmpeg",
            "-v", "error",
            "-i", str(staged_path),
            "-filter_complex", fg,
            "-map", "[out]",
            "-f", "f32le",
            "-acodec", "pcm_f32le",
            "pipe:1",
        ]
        try:
            proc = run_subprocess(
                cmd,
                operation="audio.processor_boundary_check",
                timeout_seconds=self.ffmpeg_timeout_seconds,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
        except Exception as exc:
            return False, f"Could not verify end-boundary truncation safety for '{asset_id}': {exc}"

        raw = np.frombuffer(proc.stdout, dtype=np.float32)
        if raw.size < CANONICAL_CHANNELS * 2:
            return False, f"Decoded audio for '{asset_id}' was too short to verify end-boundary truncation."

        frames = raw.reshape(-1, CANONICAL_CHANNELS)
        cut_idx = cut_end_s - src_start_s
        if cut_idx >= len(frames):
            return True, f"Decoded duration of '{asset_id}' fits completely within end boundary."

        kept = frames[:cut_idx]
        discarded = frames[cut_idx:]

        kept_energy = float(np.sum(kept.astype(np.float64) ** 2))
        disc_energy = float(np.sum(discarded.astype(np.float64) ** 2))
        total_energy = kept_energy + disc_energy
        total_peak = float(np.max(np.abs(frames))) if frames.size else 0.0
        disc_peak = float(np.max(np.abs(discarded))) if discarded.size else 0.0

        if total_energy > 1e-12:
            disc_energy_ratio = disc_energy / total_energy
            disc_peak_ratio = (disc_peak / total_peak) if total_peak > 1e-9 else 0.0
            if disc_energy_ratio >= UNSAFE_TAIL_ENERGY_RATIO or disc_peak_ratio >= UNSAFE_TAIL_PEAK_RATIO:
                return (
                    False,
                    (
                        f"End-boundary truncation of '{asset_id}' rejected: discarded tail contains "
                        f"{disc_energy_ratio * 100:.1f}% of signal energy (peak ratio {disc_peak_ratio:.2f}), "
                        "indicating active transient content would be cut off."
                    ),
                )
            return (
                True,
                (
                    f"Verified end-boundary tail truncation safe for '{asset_id}': discarded tail has "
                    f"{disc_energy_ratio * 100:.1f}% energy and {disc_peak_ratio:.2f} peak ratio."
                ),
            )
        return True, f"End-boundary truncation check completed on near-silent tail for '{asset_id}'."

    def _inspect_processed_clip(
        self,
        *,
        clip_path: Path,
        expected_samples: int,
        asset: AudioAsset,
        loop_applied: bool,
        seg_samples: int,
        xf_samples: int,
        cycle_count: int,
        measure_loudness: bool,
    ) -> tuple[ProcessedAudioMeasurements, list[str]]:
        """Inspect actual processed PCM samples, ffprobe stream metadata, and EBU R128 loudness."""
        warnings: list[str] = []

        # 1. ffprobe stream verification
        probe = self._probe_audio_stream(clip_path)
        probed_sr = int(probe.get("sample_rate") or 0)
        probed_ch = int(probe.get("channels") or 0)
        if probed_sr != self.sample_rate or probed_ch != CANONICAL_CHANNELS:
            raise RuntimeError(
                f"Processed clip format mismatch: got {probed_sr}Hz/{probed_ch}ch, "
                f"expected {self.sample_rate}Hz/{CANONICAL_CHANNELS}ch."
            )

        # 2. Exact decoded float32 PCM inspection
        data, sr = sf.read(clip_path, dtype="float32", always_2d=True)
        sample_count = int(data.shape[0])
        channels = int(data.shape[1])
        decoded_dur = round(sample_count / float(sr), 6)
        dur_err_samples = sample_count - int(expected_samples)

        abs_data = np.abs(data)
        peak_lin = float(np.max(abs_data)) if abs_data.size else 0.0
        rms_lin = float(np.sqrt(np.mean(data.astype(np.float64) ** 2))) if data.size else 0.0

        sample_peak_dbfs = round(20.0 * math.log10(peak_lin), 2) if peak_lin > 1e-10 else None
        rms_dbfs = round(20.0 * math.log10(rms_lin), 2) if rms_lin > 1e-10 else None
        is_silent = sample_peak_dbfs is None or sample_peak_dbfs < -75.0

        # 3. Technical loop seam discontinuity metric (never claims perceptual seamlessness)
        loop_max_step: float | None = None
        if loop_applied and cycle_count > 1 and seg_samples > xf_samples:
            step_stride = seg_samples - xf_samples
            seam_steps: list[float] = []
            for k in range(1, cycle_count):
                seam_start = k * step_stride
                seam_end = seam_start + xf_samples
                for idx in (seam_start, seam_end):
                    if 1 <= idx < sample_count:
                        step = float(np.max(np.abs(data[idx] - data[idx - 1])))
                        seam_steps.append(step)
            if seam_steps:
                loop_max_step = round(max(seam_steps), 6)
                if loop_max_step > 0.25:
                    warnings.append(
                        f"Measured technical sample jump ({loop_max_step:.3f}) near crossfade seam; "
                        "crossfading does not guarantee perceptual loop seamlessness."
                    )

        # 4. Independent ITU-R BS.1770-4 LUFS & 4x oversampled stereo true-peak measurement
        integrated_lufs: float | None = None
        true_peak_dbtp: float | None = None
        if measure_loudness and not is_silent:
            stereo_meas = measure_stereo_audio(
                clip_path,
                target_sample_rate=self.sample_rate,
                timeout_seconds=self.ffmpeg_timeout_seconds,
            )
            integrated_lufs = stereo_meas.integrated_lufs
            true_peak_dbtp = stereo_meas.true_peak_dbtp
            if stereo_meas.sample_peak_dbfs is not None:
                sample_peak_dbfs = stereo_meas.sample_peak_dbfs
            if stereo_meas.rms_dbfs is not None:
                rms_dbfs = stereo_meas.rms_dbfs

        if sample_peak_dbfs is not None and sample_peak_dbfs > 0.0:
            warnings.append(
                f"Float32 clip peak ({sample_peak_dbfs:+.2f} dBFS) exceeds 0 dBFS; preserved without intermediate clipping "
                "for Phase 3D.3 headroom protection."
            )

        loudness = AudioLoudness(
            integrated_lufs=integrated_lufs,
            rms_dbfs=rms_dbfs,
            sample_peak_dbfs=sample_peak_dbfs,
            true_peak_dbtp=true_peak_dbtp,
        )

        return (
            ProcessedAudioMeasurements(
                decoded_duration_seconds=decoded_dur,
                sample_count=sample_count,
                sample_rate=sr,
                channels=channels,
                channel_layout=CANONICAL_CHANNEL_LAYOUT,
                loudness=loudness,
                is_effectively_silent=is_silent,
                duration_error_samples=dur_err_samples,
                loop_boundary_max_step=loop_max_step,
                source_loudness_metadata=asset.technical.loudness,
            ),
            warnings,
        )

    def _probe_audio_stream(self, file_path: Path) -> dict[str, Any]:
        """Run ffprobe to inspect audio stream properties."""
        cmd = [
            "ffprobe",
            "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=codec_type,codec_name,sample_rate,channels,duration",
            "-show_entries", "format=duration",
            "-of", "json",
            str(file_path),
        ]
        res = run_subprocess(
            cmd,
            operation="audio.processor_ffprobe",
            timeout_seconds=min(self.ffmpeg_timeout_seconds, 30.0),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        data = json.loads(res.stdout)
        streams = data.get("streams") or []
        if not streams:
            raise RuntimeError("No audio stream found.")
        st = streams[0]
        if not st.get("duration") and (data.get("format") or {}).get("duration"):
            st["duration"] = data["format"]["duration"]
        return st

    def _run_ffmpeg(self, cmd: list[str], *, context: str) -> None:
        """Execute an FFmpeg subprocess safely without shell interpretation."""
        res = run_subprocess(
            cmd,
            operation=f"audio.processor_ffmpeg_{context}",
            timeout_seconds=self.ffmpeg_timeout_seconds,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            err_tail = (res.stderr or "").strip()[-400:]
            raise RuntimeError(f"FFmpeg ({context}) exited {res.returncode}: {err_tail}")
