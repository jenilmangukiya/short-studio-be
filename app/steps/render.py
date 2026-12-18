"""Video rendering step implementation for Shorts Studio.

Composes vertical short videos (1080x1920, 30 fps, H.264 / AAC) by animating
each storyboard scene's vertical image according to its timing metadata and
muxing the complete continuous narration audio WAV using FFmpeg.
"""

from __future__ import annotations

import json
import hashlib
import logging
import math
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any
import uuid

logger = logging.getLogger(__name__)

from sqlalchemy.orm import object_session

from app.animation import (
    DEFAULT_SUBJECT_Y,
    build_ffmpeg_zoompan_filter,
    resolve_beat_motion_plan,
)
from app.animation.crop import calculate_portrait_crop
from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum, measure_stereo_audio
from app.audio.mixer import (
    AudioMixConfig,
    AudioMixer,
    build_non_mixed_executed_timeline,
)
from app.audio.planning import ResolvedAudioPlan
from app.audio.processor import AudioProcessor
from app.audio.remux import (
    AudioRemuxService,
    RemuxEligibilityResult,
    build_render_visual_provenance,
    compute_audio_plan_identity_hash,
    compute_visual_render_identities,
    evaluate_audio_remux_eligibility,
)
from app.audio.timeline import (
    AudioTimelineResolver,
    BeatTimingInterval,
    SceneTimingInterval,
    build_timing_context_from_render_allocations,
)
from app.schemas import BeatMotionPlan
from app.config import settings
from app.operations import operation_scope, report_progress, run_subprocess
from app.db import atomic_promote_audio_remux, atomic_promote_file
from app.models import Video, VideoStep
from app.styles import canonical_snapshot_hash, resolve_visual_style_preset
from app.subtitles import (
    SubtitleError,
    compute_aligned_scene_timings,
    get_subtitle_provider,
    load_cached_alignment,
    load_or_compute_alignment,
)


class PipelineError(Exception):
    """Raised when preconditions or render pipeline execution fails."""


def _probe_video_file(file_path: Path) -> dict[str, Any]:
    """Inspect a rendered MP4 video using ffprobe and return parsed metadata."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "stream=codec_type,codec_name,width,height,r_frame_rate,channels,sample_rate,pix_fmt",
        "-show_entries", "format=duration,size,bit_rate",
        "-of", "json",
        str(file_path),
    ]

    try:
        proc = run_subprocess(
            cmd,
            operation="render.ffprobe",
            timeout_seconds=30.0,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)
    except subprocess.CalledProcessError as exc:
        raise PipelineError(f"ffprobe inspection failed for '{file_path}': {exc.stderr.strip()}") from exc
    except Exception as exc:
        raise PipelineError(f"Failed to inspect rendered video with ffprobe: {exc}") from exc


def _resolve_aligned_bounds(
    video: Video,
    vo_data: dict[str, Any],
    valid_audio: dict[int, dict[str, Any]],
    all_indices: list[int],
    continuous_audio_abs: Path,
    continuous_duration: float,
    storage_root: Path,
) -> tuple[dict[int, tuple[float, float]] | None, str, str | None, bool]:
    """Resolve per-scene (start, end) intervals from actual narration word timestamps.

    1. Use voiceover items already carrying ``timing_type == "aligned"``.
    2. Otherwise (legacy voiceover output with estimated timing), load the persisted alignment
       or run forced alignment once on the continuous WAV and persist it for reuse.
    3. Return (None, "estimated", ...) when alignment is unavailable.
    """
    inner = vo_data.get("voiceover") if isinstance(vo_data.get("voiceover"), dict) else {}
    items = [valid_audio[idx] for idx in all_indices]

    def _bounds_from(entries: list[dict[str, Any]]) -> dict[int, tuple[float, float]] | None:
        bounds: dict[int, tuple[float, float]] = {}
        prev_end = 0.0
        for idx, it in zip(all_indices, entries):
            try:
                s = float(it["start_time"])
                e = float(it["end_time"])
            except (KeyError, TypeError, ValueError):
                return None
            if e <= s or abs(s - prev_end) > 0.002:
                return None
            bounds[idx] = (s, e)
            prev_end = e
        if abs(prev_end - continuous_duration) > 0.25:
            return None
        return bounds

    alignment_hash = inner.get("alignment_hash") or vo_data.get("alignment_hash")
    if items and all(it.get("timing_type") == "aligned" for it in items):
        bounds = _bounds_from(items)
        if bounds is not None:
            return bounds, "aligned", alignment_hash, True

    # Legacy/estimated voiceover output: try the shared alignment cache (or align once).
    vo_meta = vo_data.get("meta") if isinstance(vo_data.get("meta"), dict) else {}
    if vo_meta.get("provider") == "mock" or vo_data.get("mock"):
        return None, "estimated", None, False
    if not all(str(it.get("narration") or "").strip() for it in items):
        return None, "estimated", None, False

    try:
        aligner = get_subtitle_provider()
    except Exception:
        return None, "estimated", None, False
    if aligner.provider_name == "mock":
        return None, "estimated", None, False

    scenes = []
    for idx, it in zip(all_indices, items):
        entry: dict[str, Any] = {"index": idx, "narration": str(it.get("narration") or "").strip()}
        if it.get("visual_beats"):
            entry["visual_beats"] = it["visual_beats"]
        scenes.append(entry)

    try:
        with operation_scope(
            "render.align_narration",
            timeout_seconds=settings.render_timeout_seconds,
            provider=aligner.provider_name,
            model=aligner.model,
        ):
            alignment, alignment_hash, reused = load_or_compute_alignment(
                video_id=video.id,
                storage_root=storage_root,
                sorted_scenes=scenes,
                narration_script=vo_data.get("narration_script") or inner.get("narration_script"),
                continuous_audio_abs=continuous_audio_abs,
                audio_hash=vo_data.get("audio_hash") or inner.get("audio_hash"),
                provider=aligner,
            )
        timings = compute_aligned_scene_timings(scenes, alignment, continuous_duration)
    except SubtitleError:
        return None, "estimated", None, False

    for t in timings:
        t_idx = t.get("index")
        if t_idx in valid_audio and "visual_beats" in t:
            valid_audio[t_idx]["visual_beats"] = t["visual_beats"]

    bounds = {t["index"]: (float(t["start_time"]), float(t["end_time"])) for t in timings}
    return bounds, "aligned", alignment_hash, reused


def _resolve_beat_image(
    beat: dict[str, Any],
    scene_idx: int,
    valid_images: dict[int, dict[str, Any]],
    img_items: list[dict[str, Any]],
    storage_root: Path,
) -> tuple[Path, str, bool]:
    """Resolve the source image file for an individual visual beat.

    Attempts to resolve an explicitly assigned ``source_image_id`` first (by scene index,
    image item ID, or storage file path). Falls back to the parent scene's generated image.

    Returns:
        tuple of (image_abs_path, image_rel_path, is_distinct_image_from_parent)
    """
    parent_rel = str(valid_images[scene_idx]["file"]) if scene_idx in valid_images and "file" in valid_images[scene_idx] else ""
    parent_abs = (storage_root / parent_rel).resolve() if parent_rel else Path("")

    source_image_id = beat.get("source_image_id")
    beat_id = str(beat.get("id") or "").strip()

    # 1. First check if a distinct per-beat image was generated in img_items
    if beat_id:
        for it in img_items:
            if not isinstance(it, dict):
                continue
            if (str(it.get("id") or "") == beat_id or str(it.get("beat_id") or "") == beat_id) and it.get("file"):
                cand_rel = str(it["file"])
                cand_abs = (storage_root / cand_rel).resolve()
                if cand_abs.is_file():
                    return cand_abs, cand_rel, (cand_rel != parent_rel)

    # 2. If no explicit source_image_id, fall back to parent scene image
    if not source_image_id or not str(source_image_id).strip():
        return parent_abs, parent_rel, False

    sid = str(source_image_id).strip()
    if sid == str(scene_idx):
        return parent_abs, parent_rel, False

    # 3. Match as integer scene index
    try:
        sid_int = int(sid)
        if sid_int in valid_images:
            cand_rel = str(valid_images[sid_int]["file"])
            cand_abs = (storage_root / cand_rel).resolve()
            if cand_abs.is_file():
                return cand_abs, cand_rel, (sid_int != scene_idx)
    except ValueError:
        pass

    # 4. Match in img_items by id, image_id, beat_id, or file
    for it in img_items:
        if not isinstance(it, dict):
            continue
        if (
            str(it.get("id") or "") == sid
            or str(it.get("image_id") or "") == sid
            or str(it.get("beat_id") or "") == sid
            or str(it.get("file") or "") == sid
        ):
            cand_rel = it.get("file")
            if cand_rel and isinstance(cand_rel, str):
                cand_abs = (storage_root / cand_rel).resolve()
                if cand_abs.is_file():
                    return cand_abs, cand_rel, (cand_rel != parent_rel)

    # 5. Direct path relative to storage root
    cand_abs = (storage_root / sid).resolve()
    if cand_abs.is_file():
        return cand_abs, sid, (cand_abs != parent_abs)

    # Explicit image reference was not found: do NOT silently reuse previous/parent image
    raise PipelineError(f"Referenced image '{sid}' for visual beat '{beat_id or 'unknown'}' was not found.")


def _resolve_scene_beats(
    scene_idx: int,
    scene_meta: dict[str, Any],
    audio_meta: dict[str, Any],
    scene_start_time: float,
    scene_end_time: float,
) -> tuple[list[dict[str, Any]], str | None]:
    """Extract, validate, and normalize usable visual beats for a scene.

    Normalizes beat timestamps strictly at the whole-scene collection level:
    - If all beats use continuous-timeline coordinates ([scene_start, scene_end]), preserves them.
    - If all beats use intra-scene relative coordinates ([0, scene_dur]), shifts all beats uniformly by scene_start_time.
    - If timing is missing, invalid, non-monotonic, or out-of-bounds, returns ([], fallback_reason).
    - If no beats were provided (normal legacy scene), returns ([], None).

    Returns:
        tuple of (usable_beats_list, fallback_reason)
    """
    raw_beats: list[Any] = audio_meta.get("visual_beats") or scene_meta.get("visual_beats") or []
    if not isinstance(raw_beats, list) or len(raw_beats) == 0:
        return [], "no_visual_beats"

    # Map storyboard beats by order or id to retrieve visual direction metadata
    sb_beats_by_order: dict[int, dict[str, Any]] = {}
    sb_beats_list = scene_meta.get("visual_beats") or []
    if isinstance(sb_beats_list, list):
        for idx_b, b in enumerate(sb_beats_list, start=1):
            if isinstance(b, dict):
                o = int(b.get("order") or idx_b)
                sb_beats_by_order[o] = b
            else:
                o = int(getattr(b, "order", idx_b) or idx_b)
                sb_beats_by_order[o] = b.model_dump() if hasattr(b, "model_dump") else dict(b)

    parsed_beats: list[dict[str, Any]] = []
    for idx_b, b in enumerate(raw_beats, start=1):
        b_dict = dict(b) if isinstance(b, dict) else (b.model_dump() if hasattr(b, "model_dump") else {})
        order = int(b_dict.get("order") or idx_b)
        sb_meta = sb_beats_by_order.get(order, {})

        # Merge storyboard visual metadata and voiceover timing metadata
        merged = {**sb_meta, **b_dict}
        for v_field in (
            "visual_description",
            "visual_purpose",
            "shot_type",
            "camera_angle",
            "focal_point",
            "visual_technique",
            "image_strategy",
            "source_image_id",
            "motion",
        ):
            if sb_meta.get(v_field) and not merged.get(v_field):
                merged[v_field] = sb_meta[v_field]

        # Timing validation
        s_t = merged.get("start_time")
        e_t = merged.get("end_time")
        if s_t is None or e_t is None:
            return [], "missing_or_invalid_timing"

        try:
            s_val = float(s_t)
            e_val = float(e_t)
        except (TypeError, ValueError):
            return [], "missing_or_invalid_timing"

        if e_val <= s_val:
            return [], "non_monotonic_or_overlapping"

        merged["start_time"] = s_val
        merged["end_time"] = e_val
        merged["duration_seconds"] = round(e_val - s_val, 3)
        merged["order"] = order
        parsed_beats.append(merged)

    # Validate strictly monotonic ordering within their initial coordinate system
    for i in range(len(parsed_beats) - 1):
        if parsed_beats[i + 1]["start_time"] < parsed_beats[i]["start_time"] - 0.005:
            return [], "non_monotonic_or_overlapping"
        # Overlap check: beat i end cannot significantly exceed beat i+1 start
        if parsed_beats[i]["end_time"] > parsed_beats[i + 1]["start_time"] + 0.05:
            return [], "non_monotonic_or_overlapping"

    scene_dur = round(scene_end_time - scene_start_time, 3)
    first_s = parsed_beats[0]["start_time"]
    last_e = parsed_beats[-1]["end_time"]

    # Negative timestamps are always invalid
    if first_s < -0.05:
        return [], "out_of_bounds_timing"

    explicit_aligned = any(
        str(b.get("timing_type") or "").lower() in ("aligned", "fallback_proportional")
        for b in parsed_beats
    )
    explicit_relative = any(
        str(b.get("timing_type") or "").lower() in ("relative", "scene_relative")
        for b in parsed_beats
    )

    # 1. First scene (starts at 0.0): continuous and relative are identical [0, scene_dur]
    if scene_start_time <= 0.05:
        if last_e > scene_dur + 0.35:
            return [], "out_of_bounds_timing"
        parsed_beats[0]["start_time"] = max(0.0, parsed_beats[0]["start_time"])
        parsed_beats[-1]["end_time"] = scene_end_time
        for b in parsed_beats:
            b["duration_seconds"] = round(b["end_time"] - b["start_time"], 3)
        return parsed_beats, None

    # 2. Non-zero start scene
    if explicit_relative:
        if last_e > scene_dur + 0.35:
            return [], "out_of_bounds_timing"
        for b in parsed_beats:
            b["start_time"] = round(scene_start_time + b["start_time"], 3)
            b["end_time"] = round(scene_start_time + b["end_time"], 3)
            b["duration_seconds"] = round(b["end_time"] - b["start_time"], 3)
        parsed_beats[0]["start_time"] = scene_start_time
        parsed_beats[-1]["end_time"] = scene_end_time
        for b in parsed_beats:
            b["duration_seconds"] = round(b["end_time"] - b["start_time"], 3)
        return parsed_beats, None

    if explicit_aligned:
        if first_s < scene_start_time - 0.25 or last_e > scene_end_time + 0.35:
            return [], "out_of_bounds_timing"
        parsed_beats[0]["start_time"] = scene_start_time
        parsed_beats[-1]["end_time"] = scene_end_time
        for b in parsed_beats:
            b["duration_seconds"] = round(b["end_time"] - b["start_time"], 3)
        return parsed_beats, None

    # No explicit timing_type: evaluate continuous-timeline vs scene-relative across the entire collection
    is_continuous = (
        first_s >= scene_start_time - 0.25
        and last_e <= scene_end_time + 0.35
    )
    is_relative = (
        first_s <= 0.15
        and last_e <= scene_dur + 0.35
    )

    if is_continuous and not is_relative:
        parsed_beats[0]["start_time"] = scene_start_time
        parsed_beats[-1]["end_time"] = scene_end_time
        for b in parsed_beats:
            b["duration_seconds"] = round(b["end_time"] - b["start_time"], 3)
        return parsed_beats, None

    elif is_relative and not is_continuous:
        for b in parsed_beats:
            b["start_time"] = round(scene_start_time + b["start_time"], 3)
            b["end_time"] = round(scene_start_time + b["end_time"], 3)
            b["duration_seconds"] = round(b["end_time"] - b["start_time"], 3)
        parsed_beats[0]["start_time"] = scene_start_time
        parsed_beats[-1]["end_time"] = scene_end_time
        for b in parsed_beats:
            b["duration_seconds"] = round(b["end_time"] - b["start_time"], 3)
        return parsed_beats, None

    elif is_continuous and is_relative:
        return [], "ambiguous_timing"

    else:
        return [], "out_of_bounds_timing"


def _calculate_beat_frame_allocations(
    beats: list[dict[str, Any]],
    scene_start_frame: int,
    scene_total_frames: int,
    target_fps: int = 30,
) -> list[tuple[dict[str, Any], int, int, float]]:
    """Calculate deterministic, contiguous frame allocations for beats within a scene.

    Guarantees:
    1. Returns [] if scene_total_frames < number of beats (insufficient frames defensive guard).
    2. Every allocated beat gets at least 1 frame.
    3. Zero frame gaps: beat[k].start_frame == beat[k-1].end_frame.
    4. Zero overlaps.
    5. Final beat ends exactly at scene_start_frame + scene_total_frames.
    6. Sum of beat frames equals scene_total_frames.

    Returns:
        List of tuples: (beat_dict, start_frame, frame_count, duration_seconds)
    """
    n_beats = len(beats)
    if n_beats == 0:
        return []

    # Defensive guard: if available frames is fewer than beats, reject cleanly
    # to trigger graceful fallback to scene-level rendering without negative/inverted frames
    if scene_total_frames < n_beats:
        return []

    scene_end_frame = scene_start_frame + scene_total_frames
    allocations: list[tuple[dict[str, Any], int, int, float]] = []
    prev_cum_frame = scene_start_frame

    for i, beat in enumerate(beats):
        if i == n_beats - 1:
            cum_frame = scene_end_frame
        else:
            raw_end = float(beat.get("end_time", 0.0))
            raw_cum = int(round(raw_end * target_fps))
            # Bound cumulative frame so every remaining beat gets >= 1 frame
            min_allowed = prev_cum_frame + 1
            max_allowed = scene_end_frame - (n_beats - 1 - i)
            cum_frame = max(min_allowed, min(max_allowed, raw_cum))

        b_frames = max(1, cum_frame - prev_cum_frame)
        b_start_frame = prev_cum_frame
        b_dur = round(b_frames / float(target_fps), 4)
        allocations.append((beat, b_start_frame, b_frames, b_dur))
        prev_cum_frame = cum_frame

    return allocations


def build_audio_mux_command(
    temp_video_mp4: Path,
    continuous_audio_abs: Path,
    temp_final_mp4: Path,
) -> list[str]:
    """Construct FFmpeg command for multiplexing silent video with narration or mastered soundtrack.

    Encodes final audio at 44.1 kHz stereo AAC (192 kbps) with `-c:v copy` and `-movflags +faststart`.
    """
    return [
        "ffmpeg",
        "-y",
        "-i", str(temp_video_mp4),
        "-i", str(continuous_audio_abs),
        "-map", "0:v",
        "-map", "1:a",
        "-c:v", "copy",
        "-af", "apad",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "44100",
        "-ac", "2",
        "-shortest",
        "-movflags", "+faststart",
        str(temp_final_mp4),
    ]


def _prepare_render_soundtrack(
    *,
    resolved_audio_plan_raw: Any,
    continuous_audio_abs: Path,
    continuous_duration: float,
    expected_video_duration: float,
    scene_intervals: list[SceneTimingInterval],
    beat_intervals: list[BeatTimingInterval],
    video_id: Any,
    storage_root: Path,
    alignment_hash: str | None,
    temp_dir: Path,
    audio_catalog: AudioLibraryCatalog | None = None,
    audio_mix_config: AudioMixConfig | None = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Build mastered multi-bus soundtrack from canonical ResolvedAudioPlan, or preserve narration-only.

    Never modifies primary narration or visual timings. Any failure in optional soundtrack stages
    produces an explicit narration-only fallback telemetry record rather than failing the video
    or silently claiming mixed audio succeeded.

    Returns:
        (audio_path_to_mux, audio_mix_telemetry_dict, soundtrack_was_mixed)
    """
    if not resolved_audio_plan_raw or not isinstance(resolved_audio_plan_raw, dict):
        exec_tl = build_non_mixed_executed_timeline(
            status="narration_only",
            narration_duration_seconds=continuous_duration,
            output_video_duration_seconds=expected_video_duration,
            planned_count=0,
            resolved_count=0,
            processed_count=0,
        )
        return (
            continuous_audio_abs,
            {
                "status": "narration_only",
                "outcome_code": exec_tl.outcome_code,
                "outcome_summary": exec_tl.outcome_summary,
                "planned_count": 0,
                "resolved_count": 0,
                "processed_count": 0,
                "mixed_count": 0,
                "omitted_count": 0,
                "executed_timeline": exec_tl.model_dump(),
                "fallback_used": False,
                "fallback_reason": None,
            },
            False,
        )

    try:
        plan = ResolvedAudioPlan.model_validate(resolved_audio_plan_raw)
    except Exception as exc:
        logger.warning(f"Invalid resolved_audio_plan on storyboard for video {video_id}; falling back to narration-only: {exc}")
        exec_tl = build_non_mixed_executed_timeline(
            status="fallback_narration_only",
            narration_duration_seconds=continuous_duration,
            output_video_duration_seconds=expected_video_duration,
            planned_count=0,
            resolved_count=0,
            processed_count=0,
            fallback_used=True,
            fallback_reason=f"Invalid resolved_audio_plan: {exc}",
        )
        return (
            continuous_audio_abs,
            {
                "status": "fallback_narration_only",
                "outcome_code": exec_tl.outcome_code,
                "outcome_summary": exec_tl.outcome_summary,
                "planned_count": 0,
                "resolved_count": 0,
                "processed_count": 0,
                "mixed_count": 0,
                "omitted_count": 0,
                "executed_timeline": exec_tl.model_dump(),
                "fallback_used": True,
                "fallback_reason": f"Invalid resolved_audio_plan: {exc}",
            },
            False,
        )

    plan_items_by_id = {it.intention.intention_id: it for it in plan.items}

    if not plan.items:
        empty_status: Any = "intentionally_silent" if plan.intentional_silence else "narration_only"
        exec_tl = build_non_mixed_executed_timeline(
            status=empty_status,
            narration_duration_seconds=continuous_duration,
            output_video_duration_seconds=expected_video_duration,
            planned_count=0,
            resolved_count=0,
            processed_count=0,
        )
        return (
            continuous_audio_abs,
            {
                "status": empty_status,
                "outcome_code": exec_tl.outcome_code,
                "outcome_summary": exec_tl.outcome_summary,
                "planned_count": 0,
                "resolved_count": 0,
                "processed_count": 0,
                "mixed_count": 0,
                "omitted_count": 0,
                "executed_timeline": exec_tl.model_dump(),
                "fallback_used": False,
                "fallback_reason": None,
            },
            False,
        )

    all_silent = bool(plan.intentional_silence) or all(it.status == "omitted_silence" for it in plan.items)
    if all_silent or not plan.resolved_items:
        status: Any = "intentionally_silent" if all_silent else "narration_only"
        omissions = [
            {
                "placement_id": it.intention.intention_id,
                "intention_id": it.intention.intention_id,
                "occurrence_id": None,
                "reason_code": "intentionally_silent" if it.status == "omitted_silence" else "unresolved_in_plan",
                "reason": it.unresolved_reason or f"Item status: {it.status}",
            }
            for it in plan.items
        ]
        exec_tl = build_non_mixed_executed_timeline(
            status=status,
            narration_duration_seconds=continuous_duration,
            output_video_duration_seconds=expected_video_duration,
            planned_count=len(plan.items),
            resolved_count=0,
            processed_count=0,
            omission_records=omissions,
            plan_items_by_id=plan_items_by_id,
        )
        return (
            continuous_audio_abs,
            {
                "status": status,
                "outcome_code": exec_tl.outcome_code,
                "outcome_summary": exec_tl.outcome_summary,
                "planned_count": len(plan.items),
                "resolved_count": 0,
                "processed_count": 0,
                "mixed_count": 0,
                "omitted_count": len(omissions),
                "omissions": omissions,
                "executed_timeline": exec_tl.model_dump(),
                "fallback_used": False,
                "fallback_reason": None,
            },
            False,
        )

    mixed_wav_path = temp_dir / "mixed_soundtrack.wav"
    try:
        cached_alignment = (
            load_cached_alignment(
                continuous_audio_abs.parent / f"alignment_{alignment_hash[:12]}.json",
                alignment_hash,
            )
            if alignment_hash
            else None
        )
        timing_ctx = build_timing_context_from_render_allocations(
            narration_duration_seconds=continuous_duration,
            output_video_duration_seconds=expected_video_duration,
            scene_intervals=scene_intervals,
            beat_intervals=beat_intervals,
            alignment=cached_alignment,
        )

        catalog = audio_catalog or AudioLibraryCatalog(settings.resolved_audio_library_dir)
        tl_resolver = AudioTimelineResolver(catalog=catalog)
        timeline = tl_resolver.resolve_timeline(plan, timing_ctx)

        if not timeline.placements:
            tl_omissions = [
                {
                    "placement_id": o.occurrence_id or o.intention_id,
                    "intention_id": o.intention_id,
                    "occurrence_id": o.occurrence_id,
                    "reason_code": o.reason_code,
                    "reason": o.reason,
                }
                for o in timeline.omitted_cues
            ]
            all_tl_silent = bool(tl_omissions) and all(
                o["reason_code"] == "intentionally_silent" for o in tl_omissions
            )
            tl_status: Any = "intentionally_silent" if all_tl_silent else "narration_only"
            exec_tl = build_non_mixed_executed_timeline(
                status=tl_status,
                narration_duration_seconds=continuous_duration,
                output_video_duration_seconds=expected_video_duration,
                planned_count=len(plan.items),
                resolved_count=len(plan.resolved_items),
                processed_count=0,
                omission_records=tl_omissions,
                plan_items_by_id=plan_items_by_id,
            )
            return (
                continuous_audio_abs,
                {
                    "status": tl_status,
                    "outcome_code": exec_tl.outcome_code,
                    "outcome_summary": exec_tl.outcome_summary,
                    "planned_count": len(plan.items),
                    "resolved_count": len(plan.resolved_items),
                    "processed_count": 0,
                    "mixed_count": 0,
                    "omitted_count": len(tl_omissions),
                    "omissions": tl_omissions,
                    "executed_timeline": exec_tl.model_dump(),
                    "warnings": list(timeline.warnings),
                    "fallback_used": False,
                    "fallback_reason": None,
                },
                False,
            )

        processor = AudioProcessor(catalog=catalog)
        with processor.process_timeline(timeline) as proc_result:
            if not proc_result.contributions:
                proc_oms = [o.model_dump() for o in proc_result.omissions]
                exec_tl = build_non_mixed_executed_timeline(
                    status="narration_only",
                    narration_duration_seconds=continuous_duration,
                    output_video_duration_seconds=expected_video_duration,
                    planned_count=len(plan.items),
                    resolved_count=len(plan.resolved_items),
                    processed_count=0,
                    omission_records=proc_oms,
                    plan_items_by_id=plan_items_by_id,
                )
                return (
                    continuous_audio_abs,
                    {
                        "status": "narration_only",
                        "outcome_code": exec_tl.outcome_code,
                        "outcome_summary": exec_tl.outcome_summary,
                        "planned_count": len(plan.items),
                        "resolved_count": len(plan.resolved_items),
                        "processed_count": 0,
                        "mixed_count": 0,
                        "omitted_count": len(proc_oms),
                        "omissions": proc_oms,
                        "executed_timeline": exec_tl.model_dump(),
                        "warnings": list(proc_result.warnings),
                        "fallback_used": False,
                        "fallback_reason": None,
                    },
                    False,
                )

            mixer = AudioMixer(config=audio_mix_config)
            mix_result = mixer.mix_soundtrack(
                narration_path=continuous_audio_abs,
                processing_result=proc_result,
                output_path=mixed_wav_path,
                planned_count=len(plan.items),
                resolved_count=len(plan.resolved_items),
                plan_items_by_id=plan_items_by_id,
            )
            if mix_result.status == "mixed" and mixed_wav_path.is_file() and mixed_wav_path.stat().st_size > 0:
                return mixed_wav_path, mix_result.model_dump(), True
            return continuous_audio_abs, mix_result.model_dump(), False
    except Exception as exc:
        logger.warning(
            f"Optional audio mixing failed for video {video_id}; falling back explicitly to narration-only: {exc}"
        )
        mixed_wav_path.unlink(missing_ok=True)
        fb_omissions = [
            {
                "placement_id": it.intention.intention_id,
                "intention_id": it.intention.intention_id,
                "occurrence_id": None,
                "reason_code": "mix_fallback_narration_only",
                "reason": f"Fallback to narration-only after mixing failure: {exc}",
            }
            for it in plan.items
        ]
        exec_tl = build_non_mixed_executed_timeline(
            status="fallback_narration_only",
            narration_duration_seconds=continuous_duration,
            output_video_duration_seconds=expected_video_duration,
            planned_count=len(plan.items),
            resolved_count=len(plan.resolved_items),
            processed_count=0,
            omission_records=fb_omissions,
            plan_items_by_id=plan_items_by_id,
            fallback_used=True,
            fallback_reason=str(exc),
        )
        return (
            continuous_audio_abs,
            {
                "status": "fallback_narration_only",
                "outcome_code": exec_tl.outcome_code,
                "outcome_summary": exec_tl.outcome_summary,
                "planned_count": len(plan.items),
                "resolved_count": len(plan.resolved_items),
                "processed_count": 0,
                "mixed_count": 0,
                "omitted_count": len(fb_omissions),
                "omissions": fb_omissions,
                "executed_timeline": exec_tl.model_dump(),
                "fallback_used": True,
                "fallback_reason": str(exc),
                "warnings": [f"Audio mixing failed; fell back to narration-only: {exc}"],
            },
            False,
        )


def check_video_audio_remux_eligibility(
    *,
    video: Video,
    prev: dict[str, Any],
    previous_render_output: dict[str, Any] | None,
    previous_subtitles_output: dict[str, Any] | None,
) -> RemuxEligibilityResult:
    """Authoritatively evaluate whether a video is eligible for lossless audio-only MP4 remuxing.

    Reuses the exact same scene/beat frame allocation, image SHA-256, motion, style, and narration
    checks as `generate_render_step` — never relies on filename or duration matching alone.
    """
    storage_root = getattr(settings, "resolved_storage_dir", Path(settings.storage_dir).resolve())
    img_data = prev.get("images") or {}
    img_items = img_data.get("images", {}).get("items", []) if isinstance(img_data, dict) else []
    valid_images = {
        int(it["index"]): it
        for it in img_items
        if isinstance(it, dict) and it.get("status") == "ok" and it.get("file") and it.get("index") is not None
    }
    vo_data = prev.get("voiceover") or {}
    vo_items = vo_data.get("voiceover", {}).get("items", []) if isinstance(vo_data, dict) else []
    valid_audio = {
        int(it["index"]): it
        for it in vo_items
        if isinstance(it, dict) and it.get("status") == "ok" and it.get("index") is not None
    }
    if not valid_images or not valid_audio:
        return RemuxEligibilityResult(eligible=False, reason="Completed images and voiceover steps are required.")

    all_indices = sorted(set(valid_images.keys()) | set(valid_audio.keys()))
    if any(idx not in valid_images or idx not in valid_audio for idx in all_indices):
        return RemuxEligibilityResult(eligible=False, reason="Scene mismatch between images and voiceover.")

    cont_rel: str | None = None
    if isinstance(vo_data, dict):
        inner_vo = vo_data.get("voiceover") if isinstance(vo_data.get("voiceover"), dict) else {}
        for cand in (vo_data.get("audio_file"), vo_data.get("file"), inner_vo.get("audio_file"), inner_vo.get("file")):
            if isinstance(cand, str) and cand.strip().endswith((".wav", ".mp3", ".aac", ".ogg", ".flac", ".m4a")):
                cont_rel = cand.strip()
                break
    if not cont_rel:
        return RemuxEligibilityResult(eligible=False, reason="Continuous narration audio file is missing.")
    cont_abs = (storage_root / cont_rel).resolve()
    if not cont_abs.is_file() or cont_abs.stat().st_size == 0:
        return RemuxEligibilityResult(eligible=False, reason=f"Continuous narration WAV missing on disk: '{cont_rel}'.")

    try:
        import soundfile as sf
        continuous_duration = float(sf.info(str(cont_abs)).duration)
    except Exception as exc:
        return RemuxEligibilityResult(eligible=False, reason=f"Failed reading narration WAV: {exc}")

    active_preset = resolve_visual_style_preset(
        snapshot=getattr(video, "visual_style_snapshot", None),
        style_id=getattr(video, "visual_style_id", None),
        style_version=getattr(video, "visual_style_version", None),
    )
    if active_preset is not None:
        render_profile = getattr(active_preset, "render_profile", None)
        raw_scale = getattr(render_profile, "motion_scale", 1.0) if render_profile is not None else 1.0
        motion_scale = float(raw_scale) if raw_scale is not None else 1.0
    else:
        motion_scale = 1.0
    target_width = getattr(settings, "render_width", 1080)
    target_height = getattr(settings, "render_height", 1920)
    target_fps = getattr(settings, "render_fps", 30)

    aligned_bounds, _, alignment_hash, _ = _resolve_aligned_bounds(
        video=video,
        vo_data=vo_data if isinstance(vo_data, dict) else {},
        valid_audio=valid_audio,
        all_indices=all_indices,
        continuous_audio_abs=cont_abs,
        continuous_duration=continuous_duration,
        storage_root=storage_root,
    )

    scene_durations: dict[int, float] = {}
    prelim: dict[int, float] = {}
    for idx in all_indices:
        sc_a = valid_audio[idx]
        raw_d = float(sc_a.get("duration_seconds", 0.0) or 0.0)
        if raw_d <= 0.0 and "end_time" in sc_a and "start_time" in sc_a:
            raw_d = float(sc_a["end_time"]) - float(sc_a["start_time"])
        if raw_d <= 0.0:
            raw_d = continuous_duration / len(all_indices)
        prelim[idx] = max(0.5, round(raw_d, 3))
    if len(all_indices) == 1:
        scene_durations[all_indices[0]] = round(continuous_duration, 3)
    else:
        tot_p = sum(prelim.values())
        scale = (continuous_duration / tot_p) if (tot_p > 0 and abs(tot_p - continuous_duration) > 0.05) else 1.0
        acc = 0.0
        for i, idx in enumerate(all_indices):
            if i == len(all_indices) - 1:
                scene_durations[idx] = max(0.5, round(continuous_duration - acc, 3))
            else:
                d = max(0.5, round(prelim[idx] * scale, 3))
                scene_durations[idx] = d
                acc += d

    if aligned_bounds is not None:
        scene_end_times = {idx: aligned_bounds[idx][1] for idx in all_indices}
        scene_end_times[all_indices[-1]] = continuous_duration
    else:
        scene_end_times = {}
        run = 0.0
        for idx in all_indices:
            run += scene_durations[idx]
            scene_end_times[idx] = run

    scene_frames: dict[int, int] = {}
    scene_start_frames: dict[int, int] = {}
    prev_cum = 0
    for idx in all_indices:
        cum = int(math.ceil(round(scene_end_times[idx] * target_fps, 4))) if idx == all_indices[-1] else int(round(scene_end_times[idx] * target_fps))
        fr = max(1, cum - prev_cum)
        scene_frames[idx] = fr
        scene_start_frames[idx] = prev_cum
        prev_cum += fr

    sb_outer = prev.get("storyboard") or {}
    sb_inner = sb_outer.get("storyboard") if isinstance(sb_outer, dict) and isinstance(sb_outer.get("storyboard"), dict) else (sb_outer if isinstance(sb_outer, dict) else {})
    sb_scenes = sb_inner.get("scenes") if isinstance(sb_inner.get("scenes"), list) else []
    scenes_by_idx = {s["index"]: s for s in sb_scenes if isinstance(s, dict) and s.get("index")}

    scene_intervals: list[SceneTimingInterval] = []
    beat_intervals: list[BeatTimingInterval] = []
    beat_visual_descriptors: list[dict[str, Any]] = []

    for idx in all_indices:
        sc_meta = scenes_by_idx.get(idx, {})
        sc_audio = valid_audio.get(idx, {})
        s_t = round(scene_start_frames[idx] / float(target_fps), 4)
        e_t = round((scene_start_frames[idx] + scene_frames[idx]) / float(target_fps), 4)
        scene_intervals.append(
            SceneTimingInterval(
                scene_index=idx,
                start_time=s_t,
                end_time=e_t,
                speech_start_time=float(sc_audio["speech_start_time"]) if sc_audio.get("speech_start_time") is not None else None,
                speech_end_time=float(sc_audio["speech_end_time"]) if sc_audio.get("speech_end_time") is not None else None,
            )
        )
        usable_beats, fb_reason = _resolve_scene_beats(idx, sc_meta, sc_audio, s_t, e_t)
        if not usable_beats:
            return RemuxEligibilityResult(eligible=False, reason=f"Scene {idx} missing allocatable visual beats ({fb_reason}).")
        allocs = _calculate_beat_frame_allocations(usable_beats, scene_start_frames[idx], scene_frames[idx], target_fps)
        for alloc_idx, (beat, b_sf, b_fr, _b_dur) in enumerate(allocs, start=1):
            b_order = int(beat.get("order") or alloc_idx)
            b_id = str(beat.get("id") or f"beat_{idx}_{b_order}")
            try:
                b_img_abs, b_img_rel, _ = _resolve_beat_image(beat, idx, valid_images, img_items, storage_root)
            except PipelineError as exc:
                return RemuxEligibilityResult(eligible=False, reason=str(exc))
            if not b_img_abs.is_file():
                return RemuxEligibilityResult(eligible=False, reason=f"Beat image missing on disk: '{b_img_rel}'.")
            motion_raw = beat.get("motion")
            if not motion_raw:
                return RemuxEligibilityResult(eligible=False, reason=f"Beat '{b_id}' missing required motion plan.")
            beat_motion = BeatMotionPlan.model_validate(motion_raw)
            beat_intervals.append(
                BeatTimingInterval(
                    beat_id=b_id,
                    scene_index=idx,
                    order=b_order,
                    start_time=round(b_sf / float(target_fps), 4),
                    end_time=round((b_sf + b_fr) / float(target_fps), 4),
                    start_word_index=int(beat["start_word_index"]) if beat.get("start_word_index") is not None else None,
                    end_word_index=int(beat["end_word_index"]) if beat.get("end_word_index") is not None else None,
                )
            )
            beat_visual_descriptors.append(
                {
                    "scene_index": idx,
                    "beat_id": b_id,
                    "order": b_order,
                    "image_file": b_img_rel,
                    "image_sha256": compute_file_checksum(b_img_abs),
                    "shot_type": str(beat.get("shot_type") or sc_meta.get("shot_type") or "medium").lower().strip(),
                    "focal_point": str(beat.get("focal_point") or ""),
                    "motion": beat_motion.model_dump(),
                    "start_frame": b_sf,
                    "frames": b_fr,
                }
            )

    identities = compute_visual_render_identities(
        visual_style_id=getattr(video, "visual_style_id", None),
        visual_style_snapshot_hash=canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None)),
        target_width=target_width,
        target_height=target_height,
        target_fps=target_fps,
        motion_scale=motion_scale,
        beat_visual_descriptors=beat_visual_descriptors,
        narration_rel_path=cont_rel,
        narration_file_sha256=compute_file_checksum(cont_abs),
        narration_duration_seconds=continuous_duration,
        alignment_hash=alignment_hash,
        scene_intervals=scene_intervals,
        beat_intervals=beat_intervals,
        total_frames=prev_cum,
        expected_video_duration_seconds=round(prev_cum / float(target_fps), 4),
    )

    return evaluate_audio_remux_eligibility(
        previous_render_output=previous_render_output,
        previous_subtitles_output=previous_subtitles_output,
        current_identities=identities,
        current_alignment_hash=alignment_hash,
        storage_root=storage_root,
    )


def generate_render_step(
    video: Video,
    prev: dict[str, Any],
    step: VideoStep | None = None,
    audio_catalog: AudioLibraryCatalog | None = None,
    audio_mix_config: AudioMixConfig | None = None,
) -> dict[str, Any]:
    """Execute the video rendering step using FFmpeg.

    Args:
        video: Video ORM model instance.
        prev: Dictionary containing outputs of preceding pipeline steps.
        step: Current VideoStep instance.

    Returns:
        Structured dictionary conforming to the pipeline handler interface.
    """
    render_start = time.perf_counter()
    render_start_snapshot_hash = canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None))
    render_start_style_id = getattr(video, "visual_style_id", None)

    active_preset = resolve_visual_style_preset(
        snapshot=getattr(video, "visual_style_snapshot", None),
        style_id=getattr(video, "visual_style_id", None),
        style_version=getattr(video, "visual_style_version", None),
    )

    if active_preset is not None:
        render_profile = getattr(active_preset, "render_profile", None)
        if render_profile is None:
            motion_scale = 1.0
        else:
            raw_scale = getattr(render_profile, "motion_scale", 1.0)
            if raw_scale is None:
                motion_scale = 1.0
            else:
                try:
                    motion_scale = float(raw_scale)
                except (ValueError, TypeError) as exc:
                    raise PipelineError(f"Invalid motion_scale in visual style snapshot: {exc}") from exc
                if motion_scale <= 0.0 or motion_scale > 2.0:
                    raise PipelineError(
                        f"Unsupported motion_scale {motion_scale} in visual style snapshot; must be within (0.0, 2.0]"
                    )
    else:
        motion_scale = 1.0

    # 1. Validate images step
    img_data = prev.get("images", {})
    if isinstance(img_data, dict) and isinstance(img_data.get("images"), dict):
        img_items = img_data["images"].get("items", [])
    elif isinstance(img_data, dict) and isinstance(img_data.get("items"), list):
        img_items = img_data["items"]
    else:
        img_items = []

    image_revision_fingerprint = hashlib.sha256(json.dumps(
        sorted((str(it.get("beat_id") or it.get("id") or it.get("index")), str(it.get("image_revision_id") or it.get("file") or "")) for it in img_items if isinstance(it, dict)),
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()

    valid_images: dict[int, dict[str, Any]] = {}
    for it in img_items:
        if isinstance(it, dict) and it.get("index") and it.get("status") == "ok" and it.get("file"):
            idx_int = int(it["index"])
            if idx_int not in valid_images or int(it.get("order") or 1) == 1:
                valid_images[idx_int] = it
    if not valid_images:
        raise PipelineError("Images step must be completed with valid generated images before rendering")

    # 2. Validate voiceover step
    vo_data = prev.get("voiceover", {})
    if isinstance(vo_data, dict) and isinstance(vo_data.get("voiceover"), dict):
        vo_items = vo_data["voiceover"].get("items", [])
    elif isinstance(vo_data, dict) and isinstance(vo_data.get("items"), list):
        vo_items = vo_data["items"]
    else:
        vo_items = []

    valid_audio = {
        it["index"]: it
        for it in vo_items
        if isinstance(it, dict) and it.get("index") and it.get("status", "ok") == "ok"
    }
    if not valid_audio:
        raise PipelineError("Voiceover step must be completed with valid generated audio before rendering")

    # 3. Check scene alignment between images and audio
    all_indices = sorted(set(valid_images.keys()) | set(valid_audio.keys()))
    missing_images = [idx for idx in all_indices if idx not in valid_images]
    missing_audio = [idx for idx in all_indices if idx not in valid_audio]

    if missing_images or missing_audio:
        err_parts = []
        if missing_images:
            err_parts.append(f"scenes missing images: {missing_images}")
        if missing_audio:
            err_parts.append(f"scenes missing audio: {missing_audio}")
        raise PipelineError(f"Cannot render: {', '.join(err_parts)}")

    # 4. Resolve storage paths
    storage_root = getattr(settings, "resolved_storage_dir", Path(settings.storage_dir).resolve())
    video_dir = storage_root / str(video.id)
    video_dir.mkdir(parents=True, exist_ok=True)

    final_mp4_path = video_dir / "final_video.mp4"
    temp_dir = video_dir / f"tmp_render_{uuid.uuid4().hex[:8]}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_final_mp4 = temp_dir / "temp_final.mp4"

    # 5. Detect and validate continuous narration audio asset
    cont_audio_rel: str | None = None
    if isinstance(vo_data, dict):
        if vo_data.get("audio_file") and isinstance(vo_data["audio_file"], str):
            cont_audio_rel = vo_data["audio_file"]
        elif vo_data.get("file") and isinstance(vo_data["file"], str) and vo_data["file"].endswith((".wav", ".mp3", ".aac", ".ogg", ".flac", ".m4a")):
            cont_audio_rel = vo_data["file"]
        elif isinstance(vo_data.get("voiceover"), dict):
            inner_vo = vo_data["voiceover"]
            if inner_vo.get("audio_file") and isinstance(inner_vo["audio_file"], str):
                cont_audio_rel = inner_vo["audio_file"]
            elif inner_vo.get("file") and isinstance(inner_vo["file"], str) and inner_vo["file"].endswith((".wav", ".mp3", ".aac", ".ogg", ".flac", ".m4a")):
                cont_audio_rel = inner_vo["file"]

    if not cont_audio_rel:
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise PipelineError("Continuous narration audio file is missing in voiceover step output")

    continuous_audio_abs = (storage_root / cont_audio_rel).resolve()
    if not continuous_audio_abs.is_file():
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise PipelineError(f"Continuous narration audio file does not exist: {continuous_audio_abs}")

    try:
        import soundfile as sf
        audio_info = sf.info(str(continuous_audio_abs))
        continuous_duration = float(audio_info.duration)
    except Exception as exc:
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise PipelineError(f"Failed to decode continuous narration audio '{continuous_audio_abs}': {exc}") from exc

    if continuous_duration <= 0.0:
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise PipelineError(f"Continuous narration audio file has zero duration: {continuous_audio_abs}")

    # 6. Allocate per-scene visual display intervals.
    # Preferred: actual narration word timestamps (forced alignment), so visual cuts land in the
    # pauses between scenes. Fallback: legacy estimated durations scaled to the audio length.
    aligned_bounds, timing_source, alignment_hash, alignment_reused = _resolve_aligned_bounds(
        video=video,
        vo_data=vo_data if isinstance(vo_data, dict) else {},
        valid_audio=valid_audio,
        all_indices=all_indices,
        continuous_audio_abs=continuous_audio_abs,
        continuous_duration=continuous_duration,
        storage_root=storage_root,
    )

    scene_durations: dict[int, float] = {}
    prelim_durations: dict[int, float] = {}
    for idx in all_indices:
        sc_audio = valid_audio[idx]
        raw_dur = float(sc_audio.get("duration_seconds", 0.0) or 0.0)
        if raw_dur <= 0.0 and "end_time" in sc_audio and "start_time" in sc_audio:
            raw_dur = float(sc_audio["end_time"]) - float(sc_audio["start_time"])
        if raw_dur <= 0.0:
            raw_dur = continuous_duration / len(all_indices)
        prelim_durations[idx] = max(0.5, round(raw_dur, 3))

    # Adjust scene durations so total visual timeline matches continuous audio duration
    if len(all_indices) == 1:
        scene_durations[all_indices[0]] = round(continuous_duration, 3)
    else:
        total_prelim = sum(prelim_durations.values())
        scale = (continuous_duration / total_prelim) if (total_prelim > 0 and abs(total_prelim - continuous_duration) > 0.05) else 1.0

        accum = 0.0
        for i, idx in enumerate(all_indices):
            if i == len(all_indices) - 1:
                final_dur = max(0.5, round(continuous_duration - accum, 3))
                scene_durations[idx] = final_dur
            else:
                d = max(0.5, round(prelim_durations[idx] * scale, 3))
                scene_durations[idx] = d
                accum += d

    # Render configurations
    target_width = getattr(settings, "render_width", 1080)
    target_height = getattr(settings, "render_height", 1920)
    target_fps = getattr(settings, "render_fps", 30)
    timeout_sec = max(getattr(settings, "render_timeout_seconds", 300.0), continuous_duration * 3.0 + 60.0)

    # Cumulative scene end times on the narration timeline.
    if aligned_bounds is not None:
        scene_end_times = {idx: aligned_bounds[idx][1] for idx in all_indices}
        scene_end_times[all_indices[-1]] = continuous_duration
    else:
        scene_end_times = {}
        running = 0.0
        for idx in all_indices:
            running += scene_durations[idx]
            scene_end_times[idx] = running

    # Frame-accurate segment lengths derived from cumulative end timestamps so that rounding
    # never accumulates drift between the concatenated picture and the continuous narration.
    scene_frames: dict[int, int] = {}
    scene_start_frames: dict[int, int] = {}
    prev_cum_frames = 0
    for idx in all_indices:
        if idx == all_indices[-1]:
            # Ceil final scene frame boundary to guarantee video covers entire continuous audio duration
            cum_frames = int(math.ceil(round(scene_end_times[idx] * target_fps, 4)))
        else:
            cum_frames = int(round(scene_end_times[idx] * target_fps))
        frames = max(1, cum_frames - prev_cum_frames)
        scene_frames[idx] = frames
        scene_start_frames[idx] = prev_cum_frames
        prev_cum_frames += frames
        scene_durations[idx] = round(frames / float(target_fps), 4)

    try:
        # 7. Render individual scene segments into temp_dir
        segment_paths: list[Path] = []
        expected_total_duration = 0.0

        # Extract storyboard scene metadata if available to guide camera motion
        sb_outer = prev.get("storyboard") or {}
        if isinstance(sb_outer, dict) and isinstance(sb_outer.get("meta"), dict):
            if sb_outer["meta"].get("audio_direction_stale") is True:
                raise PipelineError(
                    "Cannot render video: storyboard audio intentions are stale after a Video Bible "
                    "audio_direction update. Regenerate audio intentions first."
                )
        sb_step_obj = next(
            (s for s in (getattr(video, "steps", None) or []) if s.name == "storyboard"),
            None,
        )
        if sb_step_obj is not None and isinstance(sb_step_obj.output, dict):
            sb_step_meta = sb_step_obj.output.get("meta") if isinstance(sb_step_obj.output.get("meta"), dict) else {}
            if sb_step_meta.get("audio_direction_stale") is True:
                raise PipelineError(
                    "Cannot render video: storyboard audio intentions are stale after a Video Bible "
                    "audio_direction update. Regenerate audio intentions first."
                )
        sb_inner = (
            sb_outer.get("storyboard")
            if isinstance(sb_outer, dict) and isinstance(sb_outer.get("storyboard"), dict)
            else (sb_outer if isinstance(sb_outer, dict) else {})
        )
        sb_scenes = sb_inner.get("scenes") if isinstance(sb_inner.get("scenes"), list) else []
        scenes_by_idx = {
            s["index"]: s
            for s in sb_scenes
            if isinstance(s, dict) and s.get("index")
        }

        rendered_animations: list[dict[str, Any]] = []
        render_scene_intervals: list[SceneTimingInterval] = []
        render_beat_intervals: list[BeatTimingInterval] = []
        beat_visual_descriptors: list[dict[str, Any]] = []
        prev_anim_type: str | None = None

        # Pre-check Phase 3E lossless audio-only remux eligibility before encoding any video frames!
        audio_plan_identity_hash = compute_audio_plan_identity_hash(sb_outer if isinstance(sb_outer, dict) else None)
        previous_render_output = (
            step.output if (step is not None and isinstance(step.output, dict)) else prev.get("_previous_render")
        )
        sub_step_obj = next(
            (s for s in (getattr(video, "steps", None) or []) if s.name in ("subtitles", "subtitle")),
            None,
        )
        previous_subtitles_output = (
            sub_step_obj.output
            if (sub_step_obj is not None and isinstance(sub_step_obj.output, dict))
            else prev.get("_previous_subtitles")
        )
        pending_audio_req = (
            previous_render_output.get("_pending_audio_regeneration")
            if isinstance(previous_render_output, dict)
            else None
        )
        strict_audio_only = bool(isinstance(pending_audio_req, dict) and pending_audio_req.get("strict_audio_only"))
        regen_mode = (
            str(pending_audio_req.get("mode") or "remix")
            if isinstance(pending_audio_req, dict)
            else "remix"
        )

        remux_eligibility: RemuxEligibilityResult | None = None
        if previous_render_output is not None or strict_audio_only:
            remux_eligibility = check_video_audio_remux_eligibility(
                video=video,
                prev=prev,
                previous_render_output=previous_render_output,
                previous_subtitles_output=previous_subtitles_output,
            )
            if strict_audio_only and not remux_eligibility.eligible:
                raise PipelineError(f"Audio-only regeneration unavailable: {remux_eligibility.reason}")

        # Phase 3E Fast Path: Lossless `-c:v copy` audio-only remux (uncaptioned + valid captioned MP4)
        if remux_eligibility is not None and remux_eligibility.eligible:
            resolved_audio_plan_raw = sb_inner.get("resolved_audio_plan") if isinstance(sb_inner, dict) else None
            if resolved_audio_plan_raw is None and isinstance(sb_outer, dict):
                resolved_audio_plan_raw = sb_outer.get("resolved_audio_plan")

            cached_alignment = (
                load_cached_alignment(
                    continuous_audio_abs.parent / f"alignment_{alignment_hash[:12]}.json",
                    alignment_hash,
                )
                if alignment_hash
                else None
            )
            temp_remux_uncap = temp_dir / "temp_remux_uncaptioned.mp4"
            temp_remux_cap = (temp_dir / "temp_remux_captioned.mp4") if remux_eligibility.captioned_eligible else None
            final_cap_mp4 = video_dir / "final_video_captioned.mp4"

            remux_svc = AudioRemuxService(
                catalog=audio_catalog,
                mix_config=audio_mix_config,
                timeout_seconds=timeout_sec,
            )
            try:
                remux_res = remux_svc.remux_audio_only(
                    eligibility=remux_eligibility,
                    resolved_audio_plan=resolved_audio_plan_raw,
                    audio_plan_identity_hash=audio_plan_identity_hash,
                    narration_wav_path=continuous_audio_abs,
                    narration_duration_seconds=continuous_duration,
                    alignment=cached_alignment,
                    output_uncaptioned_path=temp_remux_uncap,
                    output_captioned_path=temp_remux_cap,
                    regeneration_mode=regen_mode,  # type: ignore[arg-type]
                    strict_optional_audio=strict_audio_only,
                )
            except Exception as exc:
                raise PipelineError(f"Audio-only remux failed: {exc}") from exc

            sess = None
            try:
                sess = object_session(video)
            except Exception:
                sess = None

            execution_id = getattr(step, "_execution_id", None) or uuid.uuid4().hex[:12]
            if step is not None:
                setattr(step, "_execution_id", execution_id)

            promoted_u, promoted_c = atomic_promote_audio_remux(
                temp_uncaptioned_path=temp_remux_uncap,
                final_uncaptioned_path=final_mp4_path,
                temp_captioned_path=temp_remux_cap if remux_res.reused_captioned else None,
                final_captioned_path=final_cap_mp4 if remux_res.reused_captioned else None,
                session=sess,
                video_id=video.id,
                expected_hash=render_start_snapshot_hash,
                expected_style_id=render_start_style_id,
                expected_audio_plan_hash=audio_plan_identity_hash,
                expected_execution_id=execution_id,
                expected_job_id=getattr(step, "_job_id", None) if step is not None else None,
                expected_lease_token=getattr(step, "_lease_token", None) if step is not None else None,
                expected_image_revision_fingerprint=image_revision_fingerprint,
            )
            final_mp4_path = Path(promoted_u)
            video.output_path = str(final_mp4_path)

            prev_r_inner = (
                previous_render_output.get("render")
                if isinstance(previous_render_output, dict) and isinstance(previous_render_output.get("render"), dict)
                else (previous_render_output if isinstance(previous_render_output, dict) else {})
            )
            prev_animations = list(prev_r_inner.get("animations") or [])
            prev_vp = dict(prev_r_inner.get("visual_provenance") or {})
            prev_vp["uncaptioned_video_path"] = str(final_mp4_path)
            prev_vp["uncaptioned_file_sha256"] = compute_file_checksum(final_mp4_path)
            prev_vp["uncaptioned_video_stream_hash"] = remux_res.reused_uncaptioned_video_stream_hash

            render_latency = round(time.perf_counter() - render_start, 3)
            file_size_bytes = final_mp4_path.stat().st_size
            actual_duration = round(remux_res.uncaptioned_stream_summary.container_duration_seconds, 3)
            was_mixed = remux_res.audio_mix_telemetry.get("status") == "mixed"
            remux_telemetry = {
                "execution_mode": "audio_only_remux",
                "regeneration_mode": remux_res.regeneration_mode,
                "audio_plan_identity_hash": remux_res.audio_plan_identity_hash,
                "visual_render_identity_hash": remux_res.visual_render_identity_hash,
                "reused_uncaptioned_source_sha256": remux_res.reused_uncaptioned_source_sha256,
                "video_stream_preserved": remux_res.video_stream_preserved,
                "reused_captioned": remux_res.reused_captioned,
                "reused_captioned_source_sha256": remux_res.reused_captioned_source_sha256,
                "captioned_video_stream_preserved": remux_res.captioned_video_stream_preserved,
                "captioned_audio_stream_identical": remux_res.captioned_audio_stream_identical,
                "captioned_skip_reason": remux_res.captioned_skip_reason,
                "captioned_video_path": promoted_c,
                "encoded_audio_stream_hash": remux_res.encoded_audio_stream_hash,
                "aac_correction_applied_db": remux_res.aac_correction_applied_db,
                "aac_encode_attempts": remux_res.aac_encode_attempts,
                "aac_peak_within_ceiling": remux_res.aac_peak_within_ceiling,
                "aac_remaining_overshoot_db": remux_res.aac_remaining_overshoot_db,
                "remux_elapsed_seconds": remux_res.remux_elapsed_seconds,
                "warnings": remux_res.warnings,
            }

            return {
                "render": {
                    "video_path": str(final_mp4_path),
                    "duration_seconds": actual_duration,
                    "resolution": f"{target_width}x{target_height}",
                    "fps": target_fps,
                    "codec": "h264",
                    "audio_codec": "aac",
                    "file_size_bytes": file_size_bytes,
                    "scenes_rendered": len(all_indices),
                    "beats_rendered": len(prev_animations),
                    "render_mode": prev_r_inner.get("render_mode", "visual_beats"),
                    "render_execution_mode": "audio_only_remux",
                    "beat_fallback_reasons": prev_r_inner.get("beat_fallback_reasons", {}),
                    "animations": prev_animations,
                    "audio_source": "mixed_soundtrack" if was_mixed else "continuous",
                    "audio_file": cont_audio_rel,
                    "timing_source": timing_source,
                    "alignment_hash": alignment_hash,
                    "audio_mix": remux_res.audio_mix_telemetry,
                    "audio_remux": remux_telemetry,
                    "visual_provenance": prev_vp,
                },
                "video_path": str(final_mp4_path),
                "duration_seconds": actual_duration,
                "meta": {
                    "task": "render",
                    "scenes_count": len(all_indices),
                    "visual_style_id": render_start_style_id,
                    "visual_style_snapshot_hash": render_start_snapshot_hash,
                    "audio_plan_identity_hash": audio_plan_identity_hash,
                    "image_revision_fingerprint": image_revision_fingerprint,
                    "motion_scale": motion_scale,
                    "beats_rendered": len(prev_animations),
                    "render_mode": prev_r_inner.get("render_mode", "visual_beats"),
                    "render_execution_mode": "audio_only_remux",
                    "beat_fallback_reasons": prev_r_inner.get("beat_fallback_reasons", {}),
                    "resolution": f"{target_width}x{target_height}",
                    "fps": target_fps,
                    "latency_seconds": render_latency,
                    "file_size_bytes": file_size_bytes,
                    "audio_source": "mixed_soundtrack" if was_mixed else "continuous",
                    "audio_file": cont_audio_rel,
                    "timing_source": timing_source,
                    "alignment_hash": alignment_hash,
                    "alignment_reused": alignment_reused,
                    "audio_mix": remux_res.audio_mix_telemetry,
                    "audio_remux": remux_telemetry,
                },
            }

        report_progress(
            "render.encode_scenes",
            0,
            len(all_indices),
            label="rendered scenes",
            force=True,
        )
        for scene_progress_idx, idx in enumerate(all_indices, start=1):
            img_rel = valid_images[idx]["file"]
            img_abs = (storage_root / img_rel).resolve()
            if not img_abs.is_file():
                raise PipelineError(f"Image file for scene {idx} does not exist: {img_abs}")

            scene_dur = scene_durations[idx]
            expected_total_duration += scene_dur

            sc_meta = scenes_by_idx.get(idx, {})
            sc_audio = valid_audio.get(idx, {})

            scene_start_t = round(scene_start_frames[idx] / float(target_fps), 4)
            scene_end_t = round((scene_start_frames[idx] + scene_frames[idx]) / float(target_fps), 4)
            render_scene_intervals.append(
                SceneTimingInterval(
                    scene_index=idx,
                    start_time=scene_start_t,
                    end_time=scene_end_t,
                    speech_start_time=(
                        float(sc_audio["speech_start_time"])
                        if sc_audio.get("speech_start_time") is not None
                        else None
                    ),
                    speech_end_time=(
                        float(sc_audio["speech_end_time"])
                        if sc_audio.get("speech_end_time") is not None
                        else None
                    ),
                )
            )

            usable_beats, fallback_reason = _resolve_scene_beats(
                scene_idx=idx,
                scene_meta=sc_meta,
                audio_meta=sc_audio,
                scene_start_time=scene_start_t,
                scene_end_time=scene_end_t,
            )

            if not usable_beats:
                raise PipelineError(
                    f"Cannot render scene {idx}: missing or unallocatable visual beats ({fallback_reason})"
                )

            allocations = _calculate_beat_frame_allocations(
                beats=usable_beats,
                scene_start_frame=scene_start_frames[idx],
                scene_total_frames=scene_frames[idx],
                target_fps=target_fps,
            )
            if not allocations:
                raise PipelineError(f"Cannot render scene {idx}: insufficient frames for visual beats")

            # -------------------------------------------------------------
            # Canonical Beat-level rendering path
            # -------------------------------------------------------------
            for alloc_idx, (beat, b_start_frame, b_frames, b_dur) in enumerate(allocations, start=1):
                b_order = int(beat.get("order") or alloc_idx)
                b_id = str(beat.get("id") or f"beat_{idx}_{b_order}")
                seg_path = temp_dir / f"scene_{idx:02d}_beat_{b_order:02d}.mp4"

                b_img_abs, b_img_rel, is_distinct = _resolve_beat_image(
                    beat=beat,
                    scene_idx=idx,
                    valid_images=valid_images,
                    img_items=img_items,
                    storage_root=storage_root,
                )
                if not b_img_abs.is_file():
                    raise PipelineError(f"Image file for beat {b_id} does not exist: {b_img_abs}")

                beat_shot_type = str(beat.get("shot_type") or sc_meta.get("shot_type") or "medium").lower().strip()
                motion_raw = beat.get("motion")
                if not motion_raw:
                    raise PipelineError(
                        f"Scene {idx} visual beat {b_id} is missing required 'motion' plan. Cannot render video."
                    )
                try:
                    beat_motion = BeatMotionPlan.model_validate(motion_raw)
                except Exception as e:
                    raise PipelineError(
                        f"Scene {idx} visual beat {b_id} has invalid motion plan: {e}"
                    ) from e

                anim_plan = resolve_beat_motion_plan(
                    motion=beat_motion,
                    duration_seconds=b_dur,
                    motion_scale=motion_scale,
                    focal_desc=str(beat.get("focal_point") or ""),
                    default_shot_type=beat_shot_type,
                )

                z_expr, x_expr, y_expr, filter_chain, resolved_anim = build_ffmpeg_zoompan_filter(
                    plan=anim_plan,
                    scene_dur=b_dur,
                    target_fps=target_fps,
                    target_width=target_width,
                    target_height=target_height,
                    fallback_shot_type=beat_shot_type,
                    fallback_scene_idx=idx,
                )
                prev_anim_type = resolved_anim.get("animation_type")
                rendered_animations.append(
                    {
                        "scene_index": idx,
                        "beat_id": b_id,
                        "beat_order": b_order,
                        "render_mode": "visual_beat",
                        "image_file": b_img_rel,
                        "motion": beat_motion.model_dump(),
                        **resolved_anim,
                        "start_time": round(b_start_frame / float(target_fps), 3),
                        "end_time": round((b_start_frame + b_frames) / float(target_fps), 3),
                        "frames": b_frames,
                    }
                )
                render_beat_intervals.append(
                    BeatTimingInterval(
                        beat_id=b_id,
                        scene_index=idx,
                        order=b_order,
                        start_time=round(b_start_frame / float(target_fps), 4),
                        end_time=round((b_start_frame + b_frames) / float(target_fps), 4),
                        start_word_index=(
                            int(beat["start_word_index"])
                            if beat.get("start_word_index") is not None
                            else None
                        ),
                        end_word_index=(
                            int(beat["end_word_index"])
                            if beat.get("end_word_index") is not None
                            else None
                        ),
                    )
                )
                beat_visual_descriptors.append(
                    {
                        "scene_index": idx,
                        "beat_id": b_id,
                        "order": b_order,
                        "image_file": b_img_rel,
                        "image_sha256": compute_file_checksum(b_img_abs),
                        "shot_type": beat_shot_type,
                        "focal_point": str(beat.get("focal_point") or ""),
                        "motion": beat_motion.model_dump(),
                        "start_frame": b_start_frame,
                        "frames": b_frames,
                    }
                )

                seg_cmd = [
                    "ffmpeg",
                    "-y",
                    "-i", str(b_img_abs),
                    "-filter_complex", f"[0:v]{filter_chain}[v]",
                    "-map", "[v]",
                    "-frames:v", str(b_frames),
                    "-c:v", "libx264",
                    "-preset", "fast",
                    "-crf", "19",
                    "-pix_fmt", "yuv420p",
                    "-an",
                    str(seg_path),
                ]

                try:
                    run_subprocess(
                        seg_cmd,
                        operation=f"render.ffmpeg_beat_{b_id}",
                        timeout_seconds=timeout_sec,
                        persist_state=False,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        check=True,
                    )
                except subprocess.CalledProcessError as exc:
                    err_tail = exc.stderr[-500:] if exc.stderr else "Unknown error"
                    raise PipelineError(f"FFmpeg failed rendering beat {b_id} (scene {idx}): {err_tail.strip()}") from exc
                except subprocess.TimeoutExpired as exc:
                    raise PipelineError(f"FFmpeg timed out rendering beat {b_id} (scene {idx}) after {timeout_sec}s") from exc

                if not seg_path.is_file() or seg_path.stat().st_size == 0:
                    raise PipelineError(f"FFmpeg produced empty segment file for beat {b_id} (scene {idx})")

                segment_paths.append(seg_path)

            report_progress(
                "render.encode_scenes",
                scene_progress_idx,
                len(all_indices),
                label="rendered scenes",
                force=scene_progress_idx == len(all_indices),
            )

        # 8. Concatenate segments and mux continuous narration audio
        concat_file = temp_dir / "concat_list.txt"
        concat_lines = [f"file '{p.resolve()}'" for p in segment_paths]
        concat_file.write_text("\n".join(concat_lines), encoding="utf-8")

        temp_video_mp4 = temp_dir / "temp_video.mp4"
        concat_cmd = [
            "ffmpeg",
            "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_file),
            "-c", "copy",
            str(temp_video_mp4),
        ]
        try:
            run_subprocess(
                concat_cmd,
                operation="render.ffmpeg_concat",
                timeout_seconds=timeout_sec,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            err_tail = exc.stderr[-500:] if exc.stderr else "Unknown error"
            raise PipelineError(f"FFmpeg video concatenation failed: {err_tail.strip()}") from exc
        except subprocess.TimeoutExpired as exc:
            raise PipelineError(f"FFmpeg timed out concatenating video segments after {timeout_sec}s") from exc

        if not temp_video_mp4.is_file() or temp_video_mp4.stat().st_size == 0:
            raise PipelineError("FFmpeg produced empty concatenated video")

        # 8b. Prepare canonical multi-bus soundtrack (or preserve narration-only path untouched)
        expected_video_duration_for_audio = round(prev_cum_frames / float(target_fps), 4)
        resolved_audio_plan_raw = sb_inner.get("resolved_audio_plan") if isinstance(sb_inner, dict) else None
        if resolved_audio_plan_raw is None and isinstance(sb_outer, dict):
            resolved_audio_plan_raw = sb_outer.get("resolved_audio_plan")

        audio_to_mux, audio_mix_telemetry, soundtrack_was_mixed = _prepare_render_soundtrack(
            resolved_audio_plan_raw=resolved_audio_plan_raw,
            continuous_audio_abs=continuous_audio_abs,
            continuous_duration=continuous_duration,
            expected_video_duration=expected_video_duration_for_audio,
            scene_intervals=render_scene_intervals,
            beat_intervals=render_beat_intervals,
            video_id=video.id,
            storage_root=storage_root,
            alignment_hash=alignment_hash,
            temp_dir=temp_dir,
            audio_catalog=audio_catalog,
            audio_mix_config=audio_mix_config,
        )

        # Mux continuous narration (or mastered multi-bus soundtrack WAV) into final MP4.
        mux_cmd = build_audio_mux_command(
            temp_video_mp4=temp_video_mp4,
            continuous_audio_abs=audio_to_mux,
            temp_final_mp4=temp_final_mp4,
        )
        try:
            run_subprocess(
                mux_cmd,
                operation="render.ffmpeg_audio_mux",
                timeout_seconds=timeout_sec,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            err_tail = exc.stderr[-500:] if exc.stderr else "Unknown error"
            raise PipelineError(f"FFmpeg audio muxing failed: {err_tail.strip()}") from exc
        except subprocess.TimeoutExpired as exc:
            raise PipelineError(f"FFmpeg timed out muxing continuous audio after {timeout_sec}s") from exc

        if not temp_final_mp4.is_file() or temp_final_mp4.stat().st_size == 0:
            raise PipelineError("FFmpeg produced empty concatenated video output")

        # Measure decoded final AAC stream when a multi-bus soundtrack was mixed (detects AAC overshoots)
        if soundtrack_was_mixed:
            try:
                encoded_meas = measure_stereo_audio(temp_final_mp4, timeout_seconds=min(timeout_sec, 60.0))
                audio_mix_telemetry["final_encoded_measurements"] = encoded_meas.model_dump()
                if encoded_meas.true_peak_dbtp is not None and encoded_meas.true_peak_dbtp > -0.5:
                    audio_mix_telemetry.setdefault("warnings", []).append(
                        f"Decoded final AAC true peak measured {encoded_meas.true_peak_dbtp:+.2f} dBTP."
                    )
            except Exception as enc_exc:
                logger.debug(f"Final AAC stream measurement skipped for video {video.id}: {enc_exc}")

        # 9. Validate rendered MP4 using ffprobe
        probe_data = _probe_video_file(temp_final_mp4)

        streams = probe_data.get("streams", [])
        v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

        if not v_stream:
            raise PipelineError("Rendered video contains no video stream")
        if not a_stream:
            raise PipelineError("Rendered video contains no audio stream")

        v_codec = v_stream.get("codec_name", "")
        if v_codec != "h264":
            raise PipelineError(f"Expected video codec 'h264', got '{v_codec}'")

        v_pix_fmt = v_stream.get("pix_fmt", "")
        if v_pix_fmt != "yuv420p":
            raise PipelineError(f"Expected pixel format 'yuv420p', got '{v_pix_fmt}'")

        v_width = v_stream.get("width")
        v_height = v_stream.get("height")
        if v_width != target_width or v_height != target_height:
            raise PipelineError(f"Expected resolution {target_width}x{target_height}, got {v_width}x{v_height}")

        a_codec = a_stream.get("codec_name", "")
        if a_codec != "aac":
            raise PipelineError(f"Expected audio codec 'aac', got '{a_codec}'")

        format_info = probe_data.get("format", {})
        actual_duration = round(float(format_info.get("duration", 0.0)), 3)
        file_size_bytes = int(format_info.get("size", temp_final_mp4.stat().st_size))

        if actual_duration <= 0.5:
            raise PipelineError(f"Rendered video duration ({actual_duration}s) is suspiciously short")

        # Duration integrity checks:
        # 1. Video duration must match expected duration derived from total frame count within 1 frame
        expected_video_duration = round(prev_cum_frames / float(target_fps), 3)
        v_stream_dur = round(float(v_stream.get("duration") or actual_duration), 3)
        if abs(v_stream_dur - expected_video_duration) > (1.0 / target_fps + 0.02):
            raise PipelineError(
                f"Video stream duration ({v_stream_dur}s) deviates from expected duration ({expected_video_duration}s)"
            )

        # 2. Audio stream must not be truncated below continuous narration duration
        a_stream_dur = round(float(a_stream.get("duration") or actual_duration), 3)
        if a_stream_dur < round(continuous_duration - 0.05, 3):
            raise PipelineError(
                f"Rendered audio stream duration ({a_stream_dur}s) was truncated below narration audio duration ({continuous_duration}s)"
            )

        # 10. Check staleness and promote file under atomic database lock
        sess = None
        try:
            sess = object_session(video)
        except Exception:
            sess = None

        execution_id = getattr(step, "_execution_id", None) or uuid.uuid4().hex[:12]
        if step is not None:
            setattr(step, "_execution_id", execution_id)

        promoted_path = atomic_promote_file(
            temp_path=temp_final_mp4,
            final_path=final_mp4_path,
            session=sess,
            video_id=video.id,
            expected_hash=render_start_snapshot_hash,
            expected_style_id=render_start_style_id,
            expected_execution_id=execution_id,
            step_name="render",
            expected_job_id=getattr(step, "_job_id", None) if step is not None else None,
            expected_lease_token=getattr(step, "_lease_token", None) if step is not None else None,
            expected_image_revision_fingerprint=image_revision_fingerprint,
        )
        final_mp4_path = Path(promoted_path)
        video.output_path = str(final_mp4_path)

        # Persist visual render provenance so future audio-only edits can losslessly reuse this H.264 stream
        visual_provenance: dict[str, Any] | None = None
        try:
            render_identities = compute_visual_render_identities(
                visual_style_id=render_start_style_id,
                visual_style_snapshot_hash=render_start_snapshot_hash,
                target_width=target_width,
                target_height=target_height,
                target_fps=target_fps,
                motion_scale=motion_scale,
                beat_visual_descriptors=beat_visual_descriptors,
                narration_rel_path=cont_audio_rel,
                narration_file_sha256=compute_file_checksum(continuous_audio_abs),
                narration_duration_seconds=continuous_duration,
                alignment_hash=alignment_hash,
                scene_intervals=render_scene_intervals,
                beat_intervals=render_beat_intervals,
                total_frames=prev_cum_frames,
                expected_video_duration_seconds=expected_video_duration_for_audio,
            )
            visual_provenance = build_render_visual_provenance(
                mp4_path=final_mp4_path,
                identities=render_identities,
                scene_intervals=render_scene_intervals,
                beat_intervals=render_beat_intervals,
                target_fps=target_fps,
                expected_video_duration_seconds=expected_video_duration_for_audio,
            )
        except Exception as vp_exc:
            logger.debug(f"Visual provenance capture skipped for video {video.id}: {vp_exc}")

        remux_fallback_reason = (
            remux_eligibility.reason
            if (remux_eligibility is not None and not remux_eligibility.eligible)
            else None
        )

        render_latency = round(time.perf_counter() - render_start, 3)
        total_beats_rendered = sum(1 for a in rendered_animations if a.get("render_mode") == "visual_beat")
        render_mode = "visual_beats" if total_beats_rendered > 0 else "scene"
        beat_fallbacks = {
            a["scene_index"]: a["beat_fallback_reason"]
            for a in rendered_animations
            if a.get("beat_fallback_reason") is not None
        }

        # 12. Construct structured output
        return {
            "render": {
                "video_path": str(final_mp4_path),
                "duration_seconds": actual_duration,
                "resolution": f"{target_width}x{target_height}",
                "fps": target_fps,
                "codec": "h264",
                "audio_codec": "aac",
                "file_size_bytes": file_size_bytes,
                "scenes_rendered": len(all_indices),
                "beats_rendered": total_beats_rendered,
                "render_mode": render_mode,
                "render_execution_mode": "full_render",
                "remux_fallback_reason": remux_fallback_reason,
                "beat_fallback_reasons": beat_fallbacks,
                "animations": rendered_animations,
                "audio_source": "mixed_soundtrack" if soundtrack_was_mixed else "continuous",
                "audio_file": cont_audio_rel,
                "timing_source": timing_source,
                "alignment_hash": alignment_hash,
                "audio_mix": audio_mix_telemetry,
                "visual_provenance": visual_provenance,
            },
            # Top-level video_path and duration_seconds for backward compatibility
            "video_path": str(final_mp4_path),
            "duration_seconds": actual_duration,
            "meta": {
                "task": "render",
                "scenes_count": len(all_indices),
                "visual_style_id": render_start_style_id,
                "visual_style_snapshot_hash": render_start_snapshot_hash,
                "audio_plan_identity_hash": audio_plan_identity_hash,
                "image_revision_fingerprint": image_revision_fingerprint,
                "motion_scale": motion_scale,
                "beats_rendered": total_beats_rendered,
                "render_mode": render_mode,
                "render_execution_mode": "full_render",
                "remux_fallback_reason": remux_fallback_reason,
                "beat_fallback_reasons": beat_fallbacks,
                "resolution": f"{target_width}x{target_height}",
                "fps": target_fps,
                "latency_seconds": render_latency,
                "file_size_bytes": file_size_bytes,
                "audio_source": "mixed_soundtrack" if soundtrack_was_mixed else "continuous",
                "audio_file": cont_audio_rel,
                "timing_source": timing_source,
                "alignment_hash": alignment_hash,
                "alignment_reused": alignment_reused,
                "audio_mix": audio_mix_telemetry,
            },
        }

    finally:
        # Clean up temporary segments directory
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
