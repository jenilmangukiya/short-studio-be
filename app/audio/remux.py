"""Audio-Only Regeneration & Lossless Video Stream Reuse for Shorts Studio (Phase 3E).

Provides:
- Deterministic dependency identity fingerprints separating visual content/motion/frames,
  narration/alignment, subtitle visual state, and audio planning state.
- Strict reuse eligibility validation (never relying on filename or duration alone).
- Single-encode mastered AAC with bounded 1-retry true-peak overshoot guard.
- Lossless FFmpeg `-c:v copy -c:a copy` MP4 remuxing for both uncaptioned and visually valid
  captioned outputs, cryptographically verifying bit-exact H.264 packet preservation and
  identical encoded AAC streams across both outputs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
from app.operations import run_subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import (
    AudioStreamMeasurements,
    compute_file_checksum,
    measure_stereo_audio,
)
from app.audio.mixer import (
    AudioMixConfig,
    AudioMixer,
    build_non_mixed_executed_timeline,
)
from app.audio.planning import ResolvedAudioPlan
from app.audio.processor import AudioProcessor
from app.audio.timeline import (
    AudioTimelineResolver,
    BeatTimingInterval,
    SceneTimingInterval,
    build_timing_context_from_render_allocations,
)
from app.config import settings
from app.subtitles.types import SubtitleResult

logger = logging.getLogger(__name__)

AudioRegenerationMode = Literal["remix", "re_resolve", "update_intentions"]

# Bounded AAC true-peak overshoot ceiling & retry policy (Section 13)
AAC_TRUE_PEAK_CEILING_DBTP = -1.0
AAC_RETRY_TARGET_DBTP = -1.25
AAC_MAX_CORRECTION_RETRIES = 1
DEFAULT_REMUX_TIMEOUT_SECONDS = 120.0

# Physics-derived lossless stream-copy remux integrity tolerances (Phase 3G.2B.1):
# - AAC-LC frame duration at 44,100 Hz = 1024 / 44100 = 23.21995 ms.
# - Video stream is authoritative and copied verbatim (-c:v copy, NO -shortest), so video
#   duration drift must stay within 2 ms (container timescale rounding only).
# - Encoded AAC container duration naturally quantizes within [-1 AAC frame, +2 AAC frames]
#   due to 1024-sample framing and MP4 edit-list priming:
#   * Underflow ceiling: 35 ms (~1.5 AAC frames) accommodates 1 quantization frame + rounding.
#   * Overflow ceiling:  50 ms (~2.15 AAC frames) accommodates priming + 1 final partial frame.
#   * A/V start offset:  30 ms (~1.3 AAC frames) verifies start alignment with priming edit list.
AAC_LC_FRAME_DURATION_SECONDS = 1024.0 / 44100.0
REMUX_VIDEO_DURATION_TOLERANCE_SECONDS = 0.002
REMUX_AV_START_TOLERANCE_SECONDS = 0.030
REMUX_AUDIO_MAX_UNDERFLOW_SECONDS = 0.035
REMUX_AUDIO_MAX_OVERFLOW_SECONDS = 0.050


# ---------------------------------------------------------------------------
# 1. Canonical Provenance & Eligibility Schemas
# ---------------------------------------------------------------------------


class MP4StreamSummary(BaseModel):
    """Probed stream summary for verifying MP4 visual & audio integrity."""

    model_config = ConfigDict(extra="ignore")

    video_stream_count: int = 0
    audio_stream_count: int = 0
    video_codec: str = ""
    audio_codec: str = ""
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    fps: float = 0.0
    frame_count: int = 0
    video_duration_seconds: float = 0.0
    audio_duration_seconds: float = 0.0
    container_duration_seconds: float = 0.0
    video_start_time_seconds: float = 0.0
    audio_start_time_seconds: float = 0.0
    audio_sample_rate: int = 0
    audio_channels: int = 0


class RemuxEligibilityResult(BaseModel):
    """Explicit result of visual stream reuse eligibility evaluation."""

    model_config = ConfigDict(extra="ignore")

    eligible: bool
    reason: str
    visual_render_identity_hash: str | None = None
    uncaptioned_source_path: str | None = None
    uncaptioned_file_sha256: str | None = None
    uncaptioned_video_stream_hash: str | None = None
    captioned_eligible: bool = False
    captioned_reason: str = "no_captioned_output"
    captioned_source_path: str | None = None
    captioned_file_sha256: str | None = None
    captioned_video_stream_hash: str | None = None
    subtitle_visual_identity_hash: str | None = None
    scene_intervals: list[SceneTimingInterval] = Field(default_factory=list)
    beat_intervals: list[BeatTimingInterval] = Field(default_factory=list)
    expected_video_duration_seconds: float | None = None
    target_fps: int = 30
    frame_count: int = 0


class AudioRemuxResult(BaseModel):
    """Verified outcome of lossless audio-only MP4 remuxing (ready for atomic publication)."""

    model_config = ConfigDict(extra="ignore")

    execution_mode: Literal["audio_only_remux"] = "audio_only_remux"
    regeneration_mode: AudioRegenerationMode = "remix"
    audio_plan_identity_hash: str
    visual_render_identity_hash: str
    reused_uncaptioned_source_sha256: str
    reused_uncaptioned_video_stream_hash: str
    reused_captioned: bool = False
    reused_captioned_source_sha256: str | None = None
    reused_captioned_video_stream_hash: str | None = None
    captioned_skip_reason: str | None = None
    video_stream_preserved: bool = True
    captioned_video_stream_preserved: bool | None = None
    encoded_audio_stream_hash: str
    captioned_audio_stream_identical: bool | None = None
    aac_correction_applied_db: float = 0.0
    aac_encode_attempts: int = 1
    aac_peak_within_ceiling: bool = True
    aac_remaining_overshoot_db: float = 0.0
    audio_mix_telemetry: dict[str, Any] = Field(default_factory=dict)
    encoded_audio_measurements: AudioStreamMeasurements
    uncaptioned_stream_summary: MP4StreamSummary
    captioned_stream_summary: MP4StreamSummary | None = None
    remux_elapsed_seconds: float = 0.0
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 2. Deterministic Dependency Identity Fingerprints (Section 2)
# ---------------------------------------------------------------------------


def _sha256_canonical(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_audio_plan_identity_hash(storyboard_output: dict[str, Any] | None) -> str:
    """Compute a deterministic SHA-256 identity for storyboard audio intentions & resolved plan.

    Ignores volatile bookkeeping fields (`resolved_at`, `reused_previous_selection`, `selection_rationale`, `candidate_diagnostics`).
    """
    if not isinstance(storyboard_output, dict):
        return _sha256_canonical({"intentions": [], "resolved": None})
    sb = (
        storyboard_output.get("storyboard")
        if isinstance(storyboard_output.get("storyboard"), dict)
        else storyboard_output
    )
    intentions = sb.get("audio_intentions") if isinstance(sb, dict) else None
    raw_plan = sb.get("resolved_audio_plan") if isinstance(sb, dict) else None
    if raw_plan is None and isinstance(storyboard_output.get("resolved_audio_plan"), dict):
        raw_plan = storyboard_output.get("resolved_audio_plan")

    norm_plan: dict[str, Any] | None = None
    if isinstance(raw_plan, dict):
        norm_items = []
        for it in raw_plan.get("items") or []:
            if isinstance(it, dict):
                cleaned = {
                    k: v
                    for k, v in it.items()
                    if k not in ("reused_previous_selection", "selection_rationale", "selected_asset_summary", "candidate_diagnostics")
                }
                norm_items.append(cleaned)
        norm_plan = {
            "schema_version": raw_plan.get("schema_version", 1),
            "context_constraints": sorted(raw_plan.get("context_constraints") or []),
            "intentional_silence": bool(raw_plan.get("intentional_silence", False)),
            "items": norm_items,
        }

    return _sha256_canonical(
        {
            "audio_intentions": intentions or [],
            "resolved_audio_plan": norm_plan,
        }
    )


def compute_visual_render_identities(
    *,
    visual_style_id: str | None,
    visual_style_snapshot_hash: str | None,
    target_width: int,
    target_height: int,
    target_fps: int,
    motion_scale: float,
    beat_visual_descriptors: list[dict[str, Any]],
    narration_rel_path: str,
    narration_file_sha256: str,
    narration_duration_seconds: float,
    alignment_hash: str | None,
    scene_intervals: list[SceneTimingInterval],
    beat_intervals: list[BeatTimingInterval],
    total_frames: int,
    expected_video_duration_seconds: float,
) -> dict[str, str]:
    """Compute clean separate visual, narration, frame-allocation, and composite render identity hashes."""
    visual_content_hash = _sha256_canonical(
        {
            "visual_style_id": visual_style_id,
            "visual_style_snapshot_hash": visual_style_snapshot_hash,
            "width": int(target_width),
            "height": int(target_height),
            "fps": int(target_fps),
            "motion_scale": round(float(motion_scale), 4),
            "beats": beat_visual_descriptors,
        }
    )
    narration_identity_hash = _sha256_canonical(
        {
            "narration_rel_path": str(narration_rel_path),
            "narration_file_sha256": str(narration_file_sha256),
            "narration_duration_seconds": round(float(narration_duration_seconds), 4),
            "alignment_hash": alignment_hash,
        }
    )
    frame_allocation_hash = _sha256_canonical(
        {
            "total_frames": int(total_frames),
            "expected_video_duration_seconds": round(float(expected_video_duration_seconds), 4),
            "scenes": [s.model_dump() for s in scene_intervals],
            "beats": [b.model_dump() for b in beat_intervals],
        }
    )
    visual_render_identity_hash = _sha256_canonical(
        {
            "visual_content_hash": visual_content_hash,
            "narration_identity_hash": narration_identity_hash,
            "frame_allocation_hash": frame_allocation_hash,
        }
    )
    return {
        "visual_content_hash": visual_content_hash,
        "narration_identity_hash": narration_identity_hash,
        "frame_allocation_hash": frame_allocation_hash,
        "visual_render_identity_hash": visual_render_identity_hash,
    }


def compute_subtitle_visual_identity_hash(
    *,
    visual_render_identity_hash: str,
    subtitle_style: str,
    alignment_hash: str | None,
    ass_file_sha256: str,
) -> str:
    """Compute deterministic identity for burned-in captioned visual frames."""
    return _sha256_canonical(
        {
            "visual_render_identity_hash": visual_render_identity_hash,
            "subtitle_style": str(subtitle_style),
            "alignment_hash": alignment_hash,
            "ass_file_sha256": ass_file_sha256,
        }
    )


# ---------------------------------------------------------------------------
# 3. Stream-Level Probing & Cryptographic Packet Hashing
# ---------------------------------------------------------------------------


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str:
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 4) if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(rate_str), 4)
    except ValueError:
        return 0.0


def probe_mp4_streams(
    mp4_path: Path,
    *,
    timeout_seconds: float = 30.0,
) -> MP4StreamSummary:
    """Inspect MP4 streams (codecs, geometry, frame count, duration, stream counts) via ffprobe."""
    p = Path(mp4_path)
    if not p.is_file() or p.stat().st_size == 0:
        raise FileNotFoundError(f"MP4 file missing or empty: '{p}'")

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate,nb_frames,duration,start_time,sample_rate,channels",
        "-show_entries", "format=duration",
        "-of", "json",
        str(p),
    ]
    res = run_subprocess(
        cmd,
        operation="audio.remux_ffprobe_summary",
        timeout_seconds=timeout_seconds,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    data = json.loads(res.stdout)
    streams = data.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    fmt = data.get("format") or {}

    v = v_streams[0] if v_streams else {}
    a = a_streams[0] if a_streams else {}

    nb_frames_raw = v.get("nb_frames")
    frame_count = int(nb_frames_raw) if (nb_frames_raw and str(nb_frames_raw).isdigit()) else 0

    return MP4StreamSummary(
        video_stream_count=len(v_streams),
        audio_stream_count=len(a_streams),
        video_codec=str(v.get("codec_name") or ""),
        audio_codec=str(a.get("codec_name") or ""),
        width=int(v.get("width") or 0),
        height=int(v.get("height") or 0),
        pix_fmt=str(v.get("pix_fmt") or ""),
        fps=_parse_fps(v.get("r_frame_rate")),
        frame_count=frame_count,
        video_duration_seconds=round(float(v.get("duration") or fmt.get("duration") or 0.0), 4),
        audio_duration_seconds=round(float(a.get("duration") or 0.0), 4),
        container_duration_seconds=round(float(fmt.get("duration") or 0.0), 4),
        video_start_time_seconds=round(float(v.get("start_time") or 0.0), 4),
        audio_start_time_seconds=round(float(a.get("start_time") or 0.0), 4),
        audio_sample_rate=int(a.get("sample_rate") or 0),
        audio_channels=int(a.get("channels") or 0),
    )


def compute_video_packet_timing_hash(
    media_path: Path,
    *,
    timeout_seconds: float = 45.0,
) -> str:
    """Compute SHA-256 over the exact video packet timing table (pts,dts,duration) via ffprobe.

    Proves every video frame timestamp and packet duration was preserved verbatim across remuxing.
    """
    p = Path(media_path)
    if not p.is_file() or p.stat().st_size == 0:
        raise FileNotFoundError(f"MP4 file missing or empty: '{p}'")
    proc = run_subprocess(
        [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts,dts,duration",
            "-of", "csv=p=0",
            str(p),
        ],
        operation="audio.remux_ffprobe_packet_hash",
        timeout_seconds=timeout_seconds,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    if not proc.stdout:
        raise RuntimeError(f"No video packet timing records returned by ffprobe for '{p}'.")
    return hashlib.sha256(proc.stdout).hexdigest()


def compute_encoded_stream_hash(
    media_path: Path,
    *,
    stream_kind: Literal["video", "audio"] = "video",
    timeout_seconds: float = 45.0,
) -> str:
    """Compute SHA-256 of the raw encoded H.264 video packets or ADTS AAC audio packets via FFmpeg stream copy.

    Proves cryptographically whether video packets were copied losslessly without re-encoding,
    and whether two remuxed MP4 files carry bit-for-bit identical encoded audio streams.
    """
    p = Path(media_path)
    if stream_kind == "video":
        map_spec = "0:v:0"
        mux_fmt = "h264"
    else:
        map_spec = "0:a:0"
        mux_fmt = "adts"

    proc = run_subprocess(
        [
            "ffmpeg",
            "-v", "error",
            "-i", str(p),
            "-map", map_spec,
            "-c", "copy",
            "-f", mux_fmt,
            "pipe:1",
        ],
        operation=f"audio.remux_{stream_kind}_stream_hash",
        timeout_seconds=timeout_seconds,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0 or not proc.stdout:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-300:]
        raise RuntimeError(f"Failed hashing {stream_kind} stream of '{p}': {err}")
    return hashlib.sha256(proc.stdout).hexdigest()


def build_render_visual_provenance(
    *,
    mp4_path: Path,
    identities: dict[str, str],
    scene_intervals: list[SceneTimingInterval],
    beat_intervals: list[BeatTimingInterval],
    target_fps: int,
    expected_video_duration_seconds: float,
) -> dict[str, Any]:
    """Build canonical persisted visual provenance metadata for future audio-only stream reuse."""
    summary = probe_mp4_streams(mp4_path)
    file_sha = compute_file_checksum(mp4_path)
    v_stream_sha = compute_encoded_stream_hash(mp4_path, stream_kind="video")
    return {
        "schema_version": 1,
        **identities,
        "uncaptioned_video_path": str(mp4_path),
        "uncaptioned_file_sha256": file_sha,
        "uncaptioned_video_stream_hash": v_stream_sha,
        "video_codec": summary.video_codec,
        "width": summary.width,
        "height": summary.height,
        "pix_fmt": summary.pix_fmt,
        "fps": target_fps,
        "frame_count": summary.frame_count,
        "expected_video_duration_seconds": round(float(expected_video_duration_seconds), 4),
        "scene_intervals": [s.model_dump() for s in scene_intervals],
        "beat_intervals": [b.model_dump() for b in beat_intervals],
    }


def build_subtitle_visual_provenance(
    *,
    captioned_mp4_path: Path,
    visual_render_identity_hash: str,
    subtitle_style: str,
    alignment_hash: str | None,
    ass_abs_path: Path,
) -> dict[str, Any]:
    """Build canonical persisted captioned visual provenance metadata for lossless captioned remuxing."""
    ass_sha = compute_file_checksum(ass_abs_path)
    sub_visual_hash = compute_subtitle_visual_identity_hash(
        visual_render_identity_hash=visual_render_identity_hash,
        subtitle_style=subtitle_style,
        alignment_hash=alignment_hash,
        ass_file_sha256=ass_sha,
    )
    file_sha = compute_file_checksum(captioned_mp4_path)
    v_stream_sha = compute_encoded_stream_hash(captioned_mp4_path, stream_kind="video")
    return {
        "schema_version": 1,
        "visual_render_identity_hash": visual_render_identity_hash,
        "subtitle_visual_identity_hash": sub_visual_hash,
        "subtitle_style": str(subtitle_style),
        "alignment_hash": alignment_hash,
        "ass_file_sha256": ass_sha,
        "captioned_video_path": str(captioned_mp4_path),
        "captioned_file_sha256": file_sha,
        "captioned_video_stream_hash": v_stream_sha,
    }


# ---------------------------------------------------------------------------
# 4. Strict Reuse Eligibility Evaluator (Section 8)
# ---------------------------------------------------------------------------


def evaluate_audio_remux_eligibility(
    *,
    previous_render_output: dict[str, Any] | None,
    previous_subtitles_output: dict[str, Any] | None,
    current_identities: dict[str, str],
    current_alignment_hash: str | None,
    storage_root: Path,
) -> RemuxEligibilityResult:
    """Strictly verify whether existing uncaptioned (and optionally captioned) MP4 video streams can be reused.

    Never relies on matching filename or duration alone: requires matching visual_render_identity_hash,
    persisted authoritative scene/beat intervals, intact on-disk SHA-256, valid H.264 stream probe,
    and matching raw encoded video packet hash.
    """
    cur_vis_hash = current_identities["visual_render_identity_hash"]

    if not isinstance(previous_render_output, dict):
        return RemuxEligibilityResult(
            eligible=False,
            reason="No previous render output exists; full visual render is required.",
            visual_render_identity_hash=cur_vis_hash,
        )

    render_inner = (
        previous_render_output.get("render")
        if isinstance(previous_render_output.get("render"), dict)
        else previous_render_output
    )
    prov = render_inner.get("visual_provenance") if isinstance(render_inner, dict) else None
    if not isinstance(prov, dict):
        return RemuxEligibilityResult(
            eligible=False,
            reason="Previous render lacks visual_provenance metadata (legacy render); full visual render is required.",
            visual_render_identity_hash=cur_vis_hash,
        )

    # 1. Compare exact visual/narration/frame-allocation dependency identities
    prev_vis_hash = prov.get("visual_render_identity_hash")
    if prev_vis_hash != cur_vis_hash:
        diffs: list[str] = []
        if prov.get("visual_content_hash") != current_identities["visual_content_hash"]:
            diffs.append("visual content/images/motion/style changed")
        if prov.get("narration_identity_hash") != current_identities["narration_identity_hash"]:
            diffs.append("narration WAV or alignment changed")
        if prov.get("frame_allocation_hash") != current_identities["frame_allocation_hash"]:
            diffs.append("scene/beat frame allocation changed")
        detail = ", ".join(diffs) if diffs else "visual_render_identity_hash mismatch"
        return RemuxEligibilityResult(
            eligible=False,
            reason=f"Existing visual render is no longer valid for reuse ({detail}).",
            visual_render_identity_hash=cur_vis_hash,
        )

    # 2. Validate persisted authoritative timing metadata
    raw_scenes = prov.get("scene_intervals")
    raw_beats = prov.get("beat_intervals")
    exp_dur = prov.get("expected_video_duration_seconds")
    if not isinstance(raw_scenes, list) or not raw_scenes or not isinstance(raw_beats, list) or not raw_beats or not exp_dur:
        return RemuxEligibilityResult(
            eligible=False,
            reason="Previous render lacks authoritative persisted scene/beat timing intervals.",
            visual_render_identity_hash=cur_vis_hash,
        )
    try:
        scene_intervals = [SceneTimingInterval.model_validate(s) for s in raw_scenes]
        beat_intervals = [BeatTimingInterval.model_validate(b) for b in raw_beats]
    except Exception as exc:
        return RemuxEligibilityResult(
            eligible=False,
            reason=f"Persisted render timing metadata is invalid: {exc}",
            visual_render_identity_hash=cur_vis_hash,
        )

    # 3. Verify uncaptioned MP4 file existence, SHA-256, ffprobe stream integrity & H.264 stream hash
    uncap_path_raw = prov.get("uncaptioned_video_path") or render_inner.get("video_path")
    expected_file_sha = prov.get("uncaptioned_file_sha256")
    expected_v_sha = prov.get("uncaptioned_video_stream_hash")
    if not uncap_path_raw or not expected_file_sha or not expected_v_sha:
        return RemuxEligibilityResult(
            eligible=False,
            reason="Previous render provenance is missing uncaptioned artifact path or checksums.",
            visual_render_identity_hash=cur_vis_hash,
        )

    uncap_path = Path(str(uncap_path_raw))
    if not uncap_path.is_file() or uncap_path.stat().st_size == 0:
        return RemuxEligibilityResult(
            eligible=False,
            reason=f"Existing uncaptioned MP4 is missing or empty on disk: '{uncap_path.name}'.",
            visual_render_identity_hash=cur_vis_hash,
        )

    actual_file_sha = compute_file_checksum(uncap_path)
    if actual_file_sha != expected_file_sha:
        return RemuxEligibilityResult(
            eligible=False,
            reason="Existing uncaptioned MP4 was modified on disk (file SHA-256 mismatch).",
            visual_render_identity_hash=cur_vis_hash,
        )

    try:
        v_summary = probe_mp4_streams(uncap_path)
        if v_summary.video_stream_count != 1 or v_summary.video_codec != "h264" or v_summary.frame_count <= 0:
            return RemuxEligibilityResult(
                eligible=False,
                reason=f"Existing uncaptioned MP4 has invalid video stream (codec={v_summary.video_codec}, streams={v_summary.video_stream_count}).",
                visual_render_identity_hash=cur_vis_hash,
            )
        actual_v_sha = compute_encoded_stream_hash(uncap_path, stream_kind="video")
        if actual_v_sha != expected_v_sha:
            return RemuxEligibilityResult(
                eligible=False,
                reason="Existing uncaptioned MP4 video stream hash mismatch.",
                visual_render_identity_hash=cur_vis_hash,
            )
    except Exception as exc:
        return RemuxEligibilityResult(
            eligible=False,
            reason=f"Existing uncaptioned MP4 failed stream verification: {exc}",
            visual_render_identity_hash=cur_vis_hash,
        )

    # 4. Independently evaluate captioned MP4 stream reuse eligibility (Section 7)
    cap_eligible = False
    cap_reason = "no_captioned_output"
    cap_path_str: str | None = None
    cap_file_sha: str | None = None
    cap_v_sha: str | None = None
    cap_vis_hash: str | None = None

    if isinstance(previous_subtitles_output, dict):
        sub_inner = (
            previous_subtitles_output.get("subtitles")
            if isinstance(previous_subtitles_output.get("subtitles"), dict)
            else previous_subtitles_output
        )
        sub_prov = sub_inner.get("visual_provenance") if isinstance(sub_inner, dict) else None
        if not isinstance(sub_prov, dict):
            cap_reason = "captioned_missing_visual_provenance"
        else:
            ass_raw = previous_subtitles_output.get("ass_path") or (
                str((storage_root / sub_inner["ass_file"]).resolve())
                if isinstance(sub_inner, dict) and sub_inner.get("ass_file")
                else None
            )
            cur_style = str(sub_inner.get("style") or "") if isinstance(sub_inner, dict) else ""
            cap_raw = sub_prov.get("captioned_video_path")
            exp_cap_file_sha = sub_prov.get("captioned_file_sha256")
            exp_cap_v_sha = sub_prov.get("captioned_video_stream_hash")
            exp_sub_vis_hash = sub_prov.get("subtitle_visual_identity_hash")

            if not ass_raw or not Path(ass_raw).is_file():
                cap_reason = "subtitle_ass_artifact_missing"
            elif not cap_raw or not Path(str(cap_raw)).is_file() or Path(str(cap_raw)).stat().st_size == 0:
                cap_reason = "captioned_mp4_missing_or_empty"
            else:
                cur_ass_sha = compute_file_checksum(Path(ass_raw))
                cur_sub_vis_hash = compute_subtitle_visual_identity_hash(
                    visual_render_identity_hash=cur_vis_hash,
                    subtitle_style=cur_style,
                    alignment_hash=current_alignment_hash,
                    ass_file_sha256=cur_ass_sha,
                )
                if cur_sub_vis_hash != exp_sub_vis_hash:
                    cap_reason = "subtitle_style_or_timing_changed"
                elif compute_file_checksum(Path(str(cap_raw))) != exp_cap_file_sha:
                    cap_reason = "captioned_mp4_modified_on_disk"
                else:
                    try:
                        c_sum = probe_mp4_streams(Path(str(cap_raw)))
                        c_v_sha = compute_encoded_stream_hash(Path(str(cap_raw)), stream_kind="video")
                        if c_sum.video_stream_count != 1 or c_sum.video_codec != "h264" or c_v_sha != exp_cap_v_sha:
                            cap_reason = "captioned_video_stream_invalid"
                        else:
                            cap_eligible = True
                            cap_reason = "eligible"
                            cap_path_str = str(cap_raw)
                            cap_file_sha = exp_cap_file_sha
                            cap_v_sha = exp_cap_v_sha
                            cap_vis_hash = cur_sub_vis_hash
                    except Exception as exc:
                        cap_reason = f"captioned_probe_failed:{exc}"

    return RemuxEligibilityResult(
        eligible=True,
        reason="eligible",
        visual_render_identity_hash=cur_vis_hash,
        uncaptioned_source_path=str(uncap_path),
        uncaptioned_file_sha256=actual_file_sha,
        uncaptioned_video_stream_hash=actual_v_sha,
        captioned_eligible=cap_eligible,
        captioned_reason=cap_reason,
        captioned_source_path=cap_path_str,
        captioned_file_sha256=cap_file_sha,
        captioned_video_stream_hash=cap_v_sha,
        subtitle_visual_identity_hash=cap_vis_hash,
        scene_intervals=scene_intervals,
        beat_intervals=beat_intervals,
        expected_video_duration_seconds=float(exp_dur),
        target_fps=int(prov.get("fps") or 30),
        frame_count=v_summary.frame_count,
    )


# ---------------------------------------------------------------------------
# 5. Canonical Lossless Audio-Only Remux Service (Sections 5, 6, 7, 13)
# ---------------------------------------------------------------------------


class AudioRemuxService:
    """Regenerates soundtrack via canonical Phase 3D pipeline and losslessly remuxes MP4 video streams."""

    def __init__(
        self,
        catalog: AudioLibraryCatalog | None = None,
        mix_config: AudioMixConfig | None = None,
        timeout_seconds: float = DEFAULT_REMUX_TIMEOUT_SECONDS,
    ) -> None:
        self.catalog = catalog or AudioLibraryCatalog(settings.resolved_audio_library_dir)
        self.mix_config = mix_config
        self.timeout_seconds = float(timeout_seconds)

    def remux_audio_only(
        self,
        *,
        eligibility: RemuxEligibilityResult,
        resolved_audio_plan: ResolvedAudioPlan | dict[str, Any] | None,
        audio_plan_identity_hash: str,
        narration_wav_path: Path,
        narration_duration_seconds: float,
        alignment: SubtitleResult | None,
        output_uncaptioned_path: Path,
        output_captioned_path: Path | None = None,
        regeneration_mode: AudioRegenerationMode = "remix",
        strict_optional_audio: bool = False,
    ) -> AudioRemuxResult:
        """Generate new soundtrack once, encode AAC once with bounded overshoot check, and stream-copy remux.

        Args:
            strict_optional_audio: When True (explicit audio-only regeneration), fails loudly instead
                of silently replacing a previously valid soundtrack if requested optional audio fails.
        """
        t0 = time.perf_counter()
        if not eligibility.eligible or not eligibility.uncaptioned_source_path:
            raise RuntimeError(f"Video is not eligible for audio-only remuxing: {eligibility.reason}")

        narration_wav_path = Path(narration_wav_path)
        if not narration_wav_path.is_file() or narration_wav_path.stat().st_size == 0:
            raise FileNotFoundError(f"Primary narration WAV missing or empty: '{narration_wav_path}'")

        uncap_src = Path(eligibility.uncaptioned_source_path)
        cap_src = (
            Path(eligibility.captioned_source_path)
            if (eligibility.captioned_eligible and eligibility.captioned_source_path and output_captioned_path is not None)
            else None
        )
        # Keep the authoritative source video stream duration as the exact visual reference
        uncap_src_sum = probe_mp4_streams(uncap_src, timeout_seconds=self.timeout_seconds)
        uncap_src_pkt_hash = compute_video_packet_timing_hash(uncap_src, timeout_seconds=self.timeout_seconds)
        exp_dur = (
            float(uncap_src_sum.video_duration_seconds)
            if uncap_src_sum.video_duration_seconds > 0
            else float(eligibility.expected_video_duration_seconds or narration_duration_seconds)
        )

        warnings: list[str] = []
        ws = Path(tempfile.mkdtemp(prefix="shorts_audio_remux_"))
        try:
            # 1. Build new mastered WAV (or verified narration-only WAV for silent/empty plan)
            master_wav = ws / "master_soundtrack.wav"
            audio_mix_telemetry, is_mixed = self._build_soundtrack_wav(
                resolved_audio_plan=resolved_audio_plan,
                narration_wav_path=narration_wav_path,
                narration_duration_seconds=narration_duration_seconds,
                expected_video_duration=exp_dur,
                scene_intervals=eligibility.scene_intervals,
                beat_intervals=eligibility.beat_intervals,
                alignment=alignment,
                output_wav=master_wav,
                strict_optional_audio=strict_optional_audio,
            )

            # 2. Encode mastered AAC ONCE with bounded 1-retry true-peak overshoot correction (Section 13)
            encoded_m4a = ws / "soundtrack_192k.m4a"
            enc_meas, aac_corr_db, enc_attempts, enc_warnings = self._encode_aac_with_overshoot_guard(
                input_wav=master_wav,
                output_m4a=encoded_m4a,
                target_duration_seconds=exp_dur,
                is_mixed=is_mixed,
            )
            warnings.extend(enc_warnings)
            audio_mix_telemetry["final_encoded_measurements"] = enc_meas.model_dump()
            aac_within = (
                True
                if enc_meas.true_peak_dbtp is None
                else (enc_meas.true_peak_dbtp <= AAC_TRUE_PEAK_CEILING_DBTP + 0.01)
            )
            aac_rem_overshoot = (
                0.0
                if (enc_meas.true_peak_dbtp is None or enc_meas.true_peak_dbtp <= AAC_TRUE_PEAK_CEILING_DBTP)
                else round(enc_meas.true_peak_dbtp - AAC_TRUE_PEAK_CEILING_DBTP, 2)
            )
            audio_mix_telemetry["aac_peak_within_ceiling"] = aac_within
            audio_mix_telemetry["aac_remaining_overshoot_db"] = aac_rem_overshoot

            # 3. Lossless stream-copy remux of uncaptioned MP4 (-map 0:v:0 -map 1:a:0 -c:v copy -c:a copy)
            output_uncaptioned_path = Path(output_uncaptioned_path)
            output_uncaptioned_path.parent.mkdir(parents=True, exist_ok=True)
            staged_uncap = ws / "remuxed_uncaptioned.mp4"
            self._remux_single_mp4(
                source_mp4=uncap_src,
                encoded_audio_m4a=encoded_m4a,
                output_mp4=staged_uncap,
                context="remux_uncaptioned",
            )

            # Strictly verify lossless H.264 stream, frame count, packet timing, visual duration & A/V sync
            uncap_sum, out_uncap_v_sha, uncap_a_sha = self._verify_remuxed_mp4(
                output_mp4=staged_uncap,
                source_summary=uncap_src_sum,
                expected_video_stream_hash=str(eligibility.uncaptioned_video_stream_hash or ""),
                expected_video_packet_timing_hash=uncap_src_pkt_hash,
                label="uncaptioned",
            )

            # 4. Lossless stream-copy remux of captioned MP4 using the EXACT SAME encoded AAC stream (Section 7)
            reused_cap = False
            cap_sum: MP4StreamSummary | None = None
            cap_v_preserved: bool | None = None
            cap_a_identical: bool | None = None
            cap_skip_reason: str | None = None if cap_src is not None else eligibility.captioned_reason
            staged_cap: Path | None = None

            if cap_src is not None and output_captioned_path is not None:
                output_captioned_path = Path(output_captioned_path)
                output_captioned_path.parent.mkdir(parents=True, exist_ok=True)
                cap_src_sum = probe_mp4_streams(cap_src, timeout_seconds=self.timeout_seconds)
                cap_src_pkt_hash = compute_video_packet_timing_hash(cap_src, timeout_seconds=self.timeout_seconds)
                staged_cap = ws / "remuxed_captioned.mp4"
                self._remux_single_mp4(
                    source_mp4=cap_src,
                    encoded_audio_m4a=encoded_m4a,
                    output_mp4=staged_cap,
                    context="remux_captioned",
                )
                cap_sum, _out_cap_v_sha, cap_a_sha = self._verify_remuxed_mp4(
                    output_mp4=staged_cap,
                    source_summary=cap_src_sum,
                    expected_video_stream_hash=str(eligibility.captioned_video_stream_hash or ""),
                    expected_video_packet_timing_hash=cap_src_pkt_hash,
                    label="captioned",
                )
                if cap_a_sha != uncap_a_sha:
                    raise RuntimeError("Remuxed captioned and uncaptioned MP4s do not contain identical encoded audio streams.")
                reused_cap = True
                cap_v_preserved = True
                cap_a_identical = True

            # Move verified staged outputs to requested target paths ONLY after all checks pass!
            shutil.move(str(staged_uncap), str(output_uncaptioned_path))
            if staged_cap is not None and output_captioned_path is not None:
                shutil.move(str(staged_cap), str(output_captioned_path))

            return AudioRemuxResult(
                execution_mode="audio_only_remux",
                regeneration_mode=regeneration_mode,
                audio_plan_identity_hash=audio_plan_identity_hash,
                visual_render_identity_hash=str(eligibility.visual_render_identity_hash or ""),
                reused_uncaptioned_source_sha256=str(eligibility.uncaptioned_file_sha256 or ""),
                reused_uncaptioned_video_stream_hash=out_uncap_v_sha,
                reused_captioned=reused_cap,
                reused_captioned_source_sha256=eligibility.captioned_file_sha256 if reused_cap else None,
                reused_captioned_video_stream_hash=eligibility.captioned_video_stream_hash if reused_cap else None,
                captioned_skip_reason=cap_skip_reason,
                video_stream_preserved=True,
                captioned_video_stream_preserved=cap_v_preserved,
                encoded_audio_stream_hash=uncap_a_sha,
                captioned_audio_stream_identical=cap_a_identical,
                aac_correction_applied_db=aac_corr_db,
                aac_encode_attempts=enc_attempts,
                aac_peak_within_ceiling=aac_within,
                aac_remaining_overshoot_db=aac_rem_overshoot,
                audio_mix_telemetry=audio_mix_telemetry,
                encoded_audio_measurements=enc_meas,
                uncaptioned_stream_summary=uncap_sum,
                captioned_stream_summary=cap_sum,
                remux_elapsed_seconds=round(time.perf_counter() - t0, 4),
                warnings=warnings,
            )
        finally:
            if ws.exists():
                shutil.rmtree(ws, ignore_errors=True)

    # ------------------------------------------------------------------
    # Internal Canonical Soundtrack Build, AAC Guard & Stream Copy Helpers
    # ------------------------------------------------------------------

    def _build_soundtrack_wav(
        self,
        *,
        resolved_audio_plan: ResolvedAudioPlan | dict[str, Any] | None,
        narration_wav_path: Path,
        narration_duration_seconds: float,
        expected_video_duration: float,
        scene_intervals: list[SceneTimingInterval],
        beat_intervals: list[BeatTimingInterval],
        alignment: SubtitleResult | None,
        output_wav: Path,
        strict_optional_audio: bool,
    ) -> tuple[dict[str, Any], bool]:
        """Run canonical AudioTimelineResolver -> AudioProcessor -> AudioMixer into output_wav."""
        plan: ResolvedAudioPlan | None = None
        if resolved_audio_plan is not None:
            plan = (
                resolved_audio_plan
                if isinstance(resolved_audio_plan, ResolvedAudioPlan)
                else ResolvedAudioPlan.model_validate(resolved_audio_plan)
            )

        plan_items_by_id = (
            {it.intention.intention_id: it for it in plan.items}
            if plan is not None
            else {}
        )

        # Narration-only / intentionally silent target
        if plan is None or not plan.items or not plan.resolved_items:
            all_silent = bool(
                plan
                and (
                    plan.intentional_silence
                    or (plan.items and all(it.status == "omitted_silence" for it in plan.items))
                )
            )
            if strict_optional_audio and plan is not None and plan.items and not all_silent:
                reasons = "; ".join(
                    f"{it.intention.intention_id}: {it.status}"
                    for it in plan.items
                    if it.status != "omitted_silence"
                )
                raise RuntimeError(
                    f"None of the {len(plan.items)} planned audio intention(s) resolved to an eligible local asset "
                    f"({reasons}); keeping previous soundtrack."
                )
            shutil.copy2(narration_wav_path, output_wav)
            nar_meas = measure_stereo_audio(output_wav, timeout_seconds=self.timeout_seconds)
            omissions = (
                [
                    {
                        "placement_id": it.intention.intention_id,
                        "intention_id": it.intention.intention_id,
                        "occurrence_id": None,
                        "reason_code": "intentionally_silent" if it.status == "omitted_silence" else "unresolved_in_plan",
                        "reason": it.unresolved_reason or f"Item status: {it.status}",
                    }
                    for it in (plan.items if plan else [])
                ]
                if plan
                else []
            )
            status_val: Any = "intentionally_silent" if all_silent else "narration_only"
            exec_tl = build_non_mixed_executed_timeline(
                status=status_val,
                narration_duration_seconds=narration_duration_seconds,
                output_video_duration_seconds=expected_video_duration,
                planned_count=len(plan.items) if plan else 0,
                resolved_count=0,
                processed_count=0,
                omission_records=omissions,
                plan_items_by_id=plan_items_by_id,
                fallback_used=False,
                fallback_reason=None,
            )
            return (
                {
                    "status": status_val,
                    "outcome_code": exec_tl.outcome_code,
                    "outcome_summary": exec_tl.outcome_summary,
                    "planned_count": len(plan.items) if plan else 0,
                    "resolved_count": 0,
                    "processed_count": 0,
                    "mixed_count": 0,
                    "omitted_count": len(omissions),
                    "omissions": omissions,
                    "executed_timeline": exec_tl.model_dump(),
                    "narration_measurements": nar_meas.model_dump(),
                    "final_pcm_measurements": nar_meas.model_dump(),
                    "fallback_used": False,
                    "fallback_reason": None,
                },
                False,
            )

        timing_ctx = build_timing_context_from_render_allocations(
            narration_duration_seconds=narration_duration_seconds,
            output_video_duration_seconds=expected_video_duration,
            scene_intervals=scene_intervals,
            beat_intervals=beat_intervals,
            alignment=alignment,
        )

        tl_resolver = AudioTimelineResolver(catalog=self.catalog)
        timeline = tl_resolver.resolve_timeline(plan, timing_ctx)
        if not timeline.placements:
            if strict_optional_audio:
                reasons = "; ".join(f"{o.intention_id}: {o.reason_code}" for o in timeline.omitted_cues)
                raise RuntimeError(f"All planned optional audio cues were omitted during timeline resolution ({reasons}).")
            shutil.copy2(narration_wav_path, output_wav)
            tl_oms = [
                {
                    "placement_id": o.occurrence_id or o.intention_id,
                    "intention_id": o.intention_id,
                    "occurrence_id": o.occurrence_id,
                    "reason_code": o.reason_code,
                    "reason": o.reason,
                }
                for o in timeline.omitted_cues
            ]
            all_tl_silent = bool(tl_oms) and all(o["reason_code"] == "intentionally_silent" for o in tl_oms)
            tl_status: Any = "intentionally_silent" if all_tl_silent else "narration_only"
            exec_tl = build_non_mixed_executed_timeline(
                status=tl_status,
                narration_duration_seconds=narration_duration_seconds,
                output_video_duration_seconds=expected_video_duration,
                planned_count=len(plan.items),
                resolved_count=len(plan.resolved_items),
                processed_count=0,
                omission_records=tl_oms,
                plan_items_by_id=plan_items_by_id,
                fallback_used=False,
                fallback_reason=None,
            )
            return (
                {
                    "status": tl_status,
                    "outcome_code": exec_tl.outcome_code,
                    "outcome_summary": exec_tl.outcome_summary,
                    "planned_count": len(plan.items),
                    "resolved_count": len(plan.resolved_items),
                    "processed_count": 0,
                    "mixed_count": 0,
                    "omitted_count": len(tl_oms),
                    "omissions": tl_oms,
                    "executed_timeline": exec_tl.model_dump(),
                    "fallback_used": False,
                    "fallback_reason": None,
                },
                False,
            )

        processor = AudioProcessor(catalog=self.catalog)
        with processor.process_timeline(timeline) as proc_result:
            if not proc_result.contributions:
                if strict_optional_audio:
                    reasons = "; ".join(f"{o.placement_id}: {o.reason_code}" for o in proc_result.omissions)
                    raise RuntimeError(f"All optional audio clips failed processing ({reasons}); keeping previous soundtrack.")
                shutil.copy2(narration_wav_path, output_wav)
                proc_oms = [o.model_dump() for o in proc_result.omissions]
                exec_tl = build_non_mixed_executed_timeline(
                    status="fallback_narration_only",
                    narration_duration_seconds=narration_duration_seconds,
                    output_video_duration_seconds=expected_video_duration,
                    planned_count=len(plan.items),
                    resolved_count=len(plan.resolved_items),
                    processed_count=0,
                    omission_records=proc_oms,
                    plan_items_by_id=plan_items_by_id,
                    fallback_used=True,
                    fallback_reason="All optional audio clips failed processing.",
                )
                return (
                    {
                        "status": "fallback_narration_only",
                        "outcome_code": exec_tl.outcome_code,
                        "outcome_summary": exec_tl.outcome_summary,
                        "planned_count": len(plan.items),
                        "resolved_count": len(plan.resolved_items),
                        "processed_count": 0,
                        "mixed_count": 0,
                        "omitted_count": len(proc_oms),
                        "omissions": proc_oms,
                        "executed_timeline": exec_tl.model_dump(),
                        "fallback_used": True,
                        "fallback_reason": "All optional audio clips failed processing.",
                    },
                    False,
                )

            mixer = AudioMixer(config=self.mix_config)
            mix_res = mixer.mix_soundtrack(
                narration_path=narration_wav_path,
                processing_result=proc_result,
                output_path=output_wav,
                planned_count=len(plan.items),
                resolved_count=len(plan.resolved_items),
                plan_items_by_id=plan_items_by_id,
            )
            return mix_res.model_dump(), (mix_res.status == "mixed")

    def _encode_aac_with_overshoot_guard(
        self,
        *,
        input_wav: Path,
        output_m4a: Path,
        target_duration_seconds: float,
        is_mixed: bool,
    ) -> tuple[AudioStreamMeasurements, float, int, list[str]]:
        """Encode WAV once to 44.1 kHz stereo 192k AAC; apply at most 1 bounded retry if true peak > -1.0 dBTP."""
        warnings: list[str] = []
        correction_db = 0.0
        attempts = 0

        def _do_encode(trim_db: float) -> AudioStreamMeasurements:
            af_parts = [f"apad=whole_dur={target_duration_seconds:.4f}", f"atrim=start=0:end={target_duration_seconds:.4f}", "asetpts=PTS-STARTPTS"]
            if abs(trim_db) >= 0.05:
                af_parts.insert(0, f"volume={trim_db:.3f}dB")
            cmd = [
                "ffmpeg",
                "-y",
                "-v", "error",
                "-i", str(input_wav),
                "-af", ",".join(af_parts),
                "-c:a", "aac",
                "-b:a", "192k",
                "-ar", "44100",
                "-ac", "2",
                "-movflags", "+faststart",
                str(output_m4a),
            ]
            self._run_ffmpeg(cmd, context="encode_aac_soundtrack")
            return measure_stereo_audio(output_m4a, timeout_seconds=self.timeout_seconds)

        attempts += 1
        meas = _do_encode(0.0)

        if is_mixed and meas.true_peak_dbtp is not None and meas.true_peak_dbtp > AAC_TRUE_PEAK_CEILING_DBTP:
            # Bounded single retry (never loops!)
            needed = AAC_RETRY_TARGET_DBTP - meas.true_peak_dbtp
            correction_db = round(max(-3.0, min(-0.3, needed)), 2)
            attempts += 1
            meas = _do_encode(correction_db)
            warnings.append(
                f"AAC encoding true-peak overshoot corrected with {correction_db:+.2f} dB single-retry trim "
                f"(final decoded AAC true peak: {meas.true_peak_dbtp:+.2f} dBTP)."
            )
            if meas.true_peak_dbtp is not None and meas.true_peak_dbtp > AAC_TRUE_PEAK_CEILING_DBTP:
                warnings.append(
                    f"Decoded AAC true peak ({meas.true_peak_dbtp:+.2f} dBTP) remained slightly above "
                    f"{AAC_TRUE_PEAK_CEILING_DBTP:.1f} dBTP after bounded single retry."
                )

        return meas, correction_db, attempts, warnings

    def _verify_remuxed_mp4(
        self,
        *,
        output_mp4: Path,
        source_summary: MP4StreamSummary,
        expected_video_stream_hash: str,
        expected_video_packet_timing_hash: str,
        label: str,
    ) -> tuple[MP4StreamSummary, str, str]:
        """Strictly verify lossless H.264 preservation, packet timing, and A/V duration integrity."""
        out_sum = probe_mp4_streams(output_mp4, timeout_seconds=self.timeout_seconds)
        if out_sum.video_stream_count != 1 or out_sum.audio_stream_count != 1:
            raise RuntimeError(
                f"Remuxed {label} MP4 has unexpected streams "
                f"(video={out_sum.video_stream_count}, audio={out_sum.audio_stream_count})."
            )
        if source_summary.frame_count > 0 and out_sum.frame_count != source_summary.frame_count:
            raise RuntimeError(
                f"Remuxed {label} MP4 video frame count mismatch "
                f"(expected={source_summary.frame_count}, actual={out_sum.frame_count})."
            )
        if (
            out_sum.width != source_summary.width
            or out_sum.height != source_summary.height
            or out_sum.video_codec != source_summary.video_codec
            or abs(out_sum.fps - source_summary.fps) > 0.05
        ):
            raise RuntimeError(
                f"Remuxed {label} MP4 visual stream geometry/codec changed "
                f"({source_summary.width}x{source_summary.height}@{source_summary.fps} {source_summary.video_codec} -> "
                f"{out_sum.width}x{out_sum.height}@{out_sum.fps} {out_sum.video_codec})."
            )
        if (
            source_summary.video_duration_seconds > 0
            and abs(out_sum.video_duration_seconds - source_summary.video_duration_seconds)
            > REMUX_VIDEO_DURATION_TOLERANCE_SECONDS
        ):
            raise RuntimeError(
                f"Remuxed {label} MP4 visual duration drifted "
                f"(expected={source_summary.video_duration_seconds:.4f}s, actual={out_sum.video_duration_seconds:.4f}s)."
            )
        out_v_sha = compute_encoded_stream_hash(output_mp4, stream_kind="video", timeout_seconds=self.timeout_seconds)
        if out_v_sha != expected_video_stream_hash:
            raise RuntimeError(f"Remuxed {label} MP4 failed lossless H.264 video stream preservation check.")
        out_pkt_hash = compute_video_packet_timing_hash(output_mp4, timeout_seconds=self.timeout_seconds)
        if out_pkt_hash != expected_video_packet_timing_hash:
            raise RuntimeError(f"Remuxed {label} MP4 video packet timing (PTS/DTS/duration) was altered.")
        if out_sum.audio_codec != "aac" or out_sum.audio_duration_seconds <= 0:
            raise RuntimeError(
                f"Remuxed {label} MP4 has invalid audio stream "
                f"(codec='{out_sum.audio_codec}', duration={out_sum.audio_duration_seconds:.4f}s)."
            )
        start_diff = abs(out_sum.audio_start_time_seconds - out_sum.video_start_time_seconds)
        if start_diff > REMUX_AV_START_TOLERANCE_SECONDS:
            raise RuntimeError(
                f"Remuxed {label} MP4 A/V start alignment exceeded tolerance "
                f"(video_start={out_sum.video_start_time_seconds:.4f}s, "
                f"audio_start={out_sum.audio_start_time_seconds:.4f}s, diff={start_diff:.4f}s)."
            )
        audio_delta = out_sum.audio_duration_seconds - out_sum.video_duration_seconds
        if audio_delta < -REMUX_AUDIO_MAX_UNDERFLOW_SECONDS or audio_delta > REMUX_AUDIO_MAX_OVERFLOW_SECONDS:
            raise RuntimeError(
                f"Remuxed {label} MP4 audio/video end duration mismatch exceeded tolerance "
                f"(video={out_sum.video_duration_seconds:.4f}s, audio={out_sum.audio_duration_seconds:.4f}s, "
                f"delta={audio_delta:+.4f}s; allowed=[-{REMUX_AUDIO_MAX_UNDERFLOW_SECONDS:.3f}s, "
                f"+{REMUX_AUDIO_MAX_OVERFLOW_SECONDS:.3f}s])."
            )
        out_a_sha = compute_encoded_stream_hash(output_mp4, stream_kind="audio", timeout_seconds=self.timeout_seconds)
        return out_sum, out_v_sha, out_a_sha

    def _remux_single_mp4(
        self,
        *,
        source_mp4: Path,
        encoded_audio_m4a: Path,
        output_mp4: Path,
        context: str,
    ) -> None:
        """Lossless FFmpeg stream-copy remux replacing old audio with exact single encoded AAC stream.

        Intentionally omits `-shortest` so AAC-LC frame-quantization duration deltas (1–23 ms
        below the authoritative video duration) can never truncate the final H.264 video frame;
        audio duration is already bounded to the authoritative video duration prior to AAC
        encoding and strictly verified post-remux by `_verify_remuxed_mp4`.
        """
        cmd = [
            "ffmpeg",
            "-y",
            "-v", "error",
            "-i", str(source_mp4),
            "-i", str(encoded_audio_m4a),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "copy",
            "-movflags", "+faststart",
            str(output_mp4),
        ]
        self._run_ffmpeg(cmd, context=context)
        if not output_mp4.is_file() or output_mp4.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg ({context}) produced an empty MP4 file.")

    def _run_ffmpeg(self, cmd: list[str], *, context: str) -> None:
        res = run_subprocess(
            cmd,
            operation=f"audio.remux_ffmpeg_{context}",
            timeout_seconds=self.timeout_seconds,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            err_tail = (res.stderr or "").strip()[-400:]
            raise RuntimeError(f"FFmpeg ({context}) exited {res.returncode}: {err_tail}")
