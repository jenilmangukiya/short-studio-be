"""Subtitles pipeline step implementation for Shorts Studio.

Generates synchronized word-level and scene-level subtitle timing for the rendered video
using ground-truth continuous narration audio and acoustic forced alignment (Vosk Kaldi HMM-TDNN).
Caches alignment results by a deterministic SHA-256 hash of narration script, audio identity,
and aligner configuration.
Exports clean JSON, WebVTT, SRT, and ASS subtitle artifacts, and uses FFmpeg with libass
to burn animated word-level highlighted subtitles into a separate captioned MP4.
The original uncaptioned MP4 is preserved intact.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import time
from typing import Any
import uuid

from sqlalchemy.orm import object_session

from app.audio.remux import build_subtitle_visual_provenance
from app.config import settings
from app.operations import operation_scope, remaining_timeout, run_subprocess
from app.models import Video, VideoStep
from app.styles import canonical_snapshot_hash
from app.subtitles import (
    BaseSubtitleProvider,
    SubtitleError,
    SubtitleResult,
    apply_aligned_timings_to_items,
    compute_aligned_scene_timings,
    compute_alignment_hash,
    get_subtitle_provider,
    load_cached_alignment,
)
from app.db import atomic_promote_file


class PipelineError(Exception):
    """Raised when preconditions or subtitle generation fails."""


def _run_process_tree(
    command: list[str], *, operation: str, timeout_seconds: float
) -> subprocess.CompletedProcess[str]:
    """Run a renderer and its descendants in one process group, cleaning up on timeout."""
    with operation_scope(operation, timeout_seconds=timeout_seconds):
        effective_timeout = remaining_timeout(timeout_seconds)
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=(os.name == "posix"),
        )
        try:
            stdout, stderr = proc.communicate(timeout=effective_timeout)
        except subprocess.TimeoutExpired as exc:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            else:
                proc.terminate()
            try:
                stdout, stderr = proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                stdout, stderr = proc.communicate()
            raise subprocess.TimeoutExpired(command, effective_timeout, output=stdout, stderr=stderr) from exc
        if proc.returncode:
            raise subprocess.CalledProcessError(
                proc.returncode, command, output=stdout, stderr=stderr
            )
        return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _render_skia_captions(
    *, input_video: Path, captions_json: Path, output_video: Path,
    metrics_path: Path, timeout_seconds: float,
) -> dict[str, Any]:
    """Render a transparent caption-region overlay with Skia, then composite in FFmpeg."""
    from fractions import Fraction

    probe_cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate,duration",
        "-show_entries", "format=duration", "-of", "json", str(input_video),
    ]
    probe = run_subprocess(
        probe_cmd, operation="subtitles.ffprobe_source", timeout_seconds=min(timeout_seconds, 30.0),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True,
    )
    info = json.loads(probe.stdout)
    streams = info.get("streams") or []
    if not streams:
        raise PipelineError("Skia caption renderer requires a video stream")
    stream = streams[0]
    try:
        fps = float(Fraction(str(stream.get("avg_frame_rate") or stream.get("r_frame_rate"))))
    except (ValueError, ZeroDivisionError):
        fps = float(settings.render_fps)
    duration_raw = stream.get("duration") or (info.get("format") or {}).get("duration")
    duration = float(duration_raw) if duration_raw not in (None, "N/A") else 0.0
    if duration <= 0 or fps <= 0:
        raise PipelineError("Could not determine source video duration and frame rate for Skia captions")

    renderer_script = Path(__file__).resolve().parents[1] / "subtitles" / "skia" / "render.mjs"
    command = [
        settings.subtitle_node_binary,
        str(renderer_script),
        str(input_video), str(captions_json), str(output_video), str(metrics_path),
        str(int(stream["width"])), str(int(stream["height"])), f"{fps:.8f}", f"{duration:.9f}",
    ]
    _run_process_tree(
        command,
        operation="subtitles.skia_caption_burn",
        timeout_seconds=timeout_seconds,
    )
    return json.loads(metrics_path.read_text(encoding="utf-8"))


def _resolve_continuous_audio(
    vo_data: dict[str, Any], storage_root: Path
) -> tuple[str | None, Path | None, str | None, str | None]:
    """Extract continuous narration audio relative path, absolute path, script, and hash from voiceover output."""
    cont_rel: str | None = None
    narration_script: str | None = None
    audio_hash: str | None = None

    if isinstance(vo_data, dict):
        inner = vo_data.get("voiceover") if isinstance(vo_data.get("voiceover"), dict) else {}

        for candidate in (
            vo_data.get("audio_file"),
            inner.get("audio_file"),
            vo_data.get("file"),
            inner.get("file"),
        ):
            if isinstance(candidate, str) and candidate.strip().endswith((".wav", ".mp3", ".flac", ".ogg", ".m4a")):
                cont_rel = candidate.strip()
                break

        narration_script = (
            vo_data.get("narration_script")
            or inner.get("narration_script")
        )
        audio_hash = (
            vo_data.get("audio_hash")
            or inner.get("audio_hash")
        )

    cont_abs: Path | None = None
    if cont_rel:
        cont_abs = (storage_root / cont_rel).resolve()

    return cont_rel, cont_abs, narration_script, audio_hash


def _compute_alignment_hash(
    sorted_scenes: list[dict[str, Any]],
    narration_script: str | None,
    continuous_audio_abs: Path | None,
    audio_hash: str | None,
    provider: BaseSubtitleProvider,
) -> str:
    """Compute a stable SHA-256 hash of narration text, audio content/identity, and aligner configuration.

    Delegates to the shared helper so alignments persisted by the voiceover/render steps are
    cache hits here (no second Vosk run).
    """
    return compute_alignment_hash(
        sorted_scenes=sorted_scenes,
        narration_script=narration_script,
        continuous_audio_abs=continuous_audio_abs,
        audio_hash=audio_hash,
        provider=provider,
    )


def _sync_voiceover_timings(
    video: Video,
    prev: dict[str, Any],
    sorted_scenes: list[dict[str, Any]],
    result: SubtitleResult,
    alignment_hash: str,
) -> list[dict[str, Any]] | None:
    """Back-fill aligned scene timings into the voiceover output if it still holds estimates."""
    try:
        timings = compute_aligned_scene_timings(
            sorted_scenes, result, result.total_duration_seconds
        )
    except SubtitleError:
        return None

    def _patch(vo_out: Any) -> None:
        if not isinstance(vo_out, dict) or not isinstance(vo_out.get("voiceover"), dict):
            return
        inner = vo_out["voiceover"]
        items = inner.get("items")
        if not isinstance(items, list) or not items:
            return
        if all(isinstance(it, dict) and it.get("timing_type") == "aligned" for it in items):
            return
        inner["items"] = apply_aligned_timings_to_items(items, timings)
        inner["timing_type"] = "aligned"
        inner["alignment_hash"] = alignment_hash

    vo_prev = prev.get("voiceover")
    _patch(vo_prev)

    for vstep in getattr(video, "steps", None) or []:
        if getattr(vstep, "name", None) == "voiceover" and isinstance(getattr(vstep, "output", None), dict):
            new_out = json.loads(json.dumps(vstep.output))
            before = json.dumps(new_out, sort_keys=True)
            _patch(new_out)
            if json.dumps(new_out, sort_keys=True) != before:
                vstep.output = new_out
    return timings


def generate_subtitles_step(
    video: Video,
    prev: dict[str, Any],
    step: VideoStep | None = None,
    subtitle_provider: BaseSubtitleProvider | None = None,
    subtitle_style: str | None = None,
) -> dict[str, Any]:
    """Execute the subtitle generation and video captioning step for a video.

    Args:
        video: Video ORM model instance.
        prev: Dictionary containing outputs of preceding pipeline steps.
        step: Current VideoStep instance (for status and error handling).
        subtitle_provider: Optional provider override (e.g. for testing).
        subtitle_style: Optional style ID override (e.g. 'remotion_neon').

    Returns:
        Structured dictionary conforming to the pipeline handler interface.
    """
    subtitles_start_snapshot_hash = canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None))
    subtitles_start_style_id = getattr(video, "visual_style_id", None)
    start_time = time.perf_counter()

    # 1. Validate render step precondition
    render_data = prev.get("render")
    video_path = getattr(video, "output_path", None)
    if not render_data and not video_path:
        raise PipelineError("Video render step must be completed before generating subtitles")

    # 2. Validate voiceover step precondition
    vo_data = prev.get("voiceover", {})
    if isinstance(vo_data, dict) and isinstance(vo_data.get("voiceover"), dict):
        vo_items = vo_data["voiceover"].get("items", [])
    elif isinstance(vo_data, dict) and isinstance(vo_data.get("items"), list):
        vo_items = vo_data["items"]
    else:
        vo_items = []

    valid_audio_items = [
        it for it in vo_items if isinstance(it, dict) and it.get("status") == "ok"
    ]
    if not valid_audio_items:
        raise PipelineError("Voiceover step must be completed with valid audio before generating subtitles")

    # 3. Sort scene audio items by index
    sorted_scenes = sorted(valid_audio_items, key=lambda it: it.get("index", 0))

    # 4. Resolve provider
    provider = subtitle_provider or get_subtitle_provider()

    # 5. Prepare filesystem storage directory
    storage_root = getattr(settings, "resolved_storage_dir", Path(settings.storage_dir).resolve())
    video_dir = storage_root / str(video.id)
    video_dir.mkdir(parents=True, exist_ok=True)

    json_rel_path = f"{video.id}/subtitles.json"
    vtt_rel_path = f"{video.id}/subtitles.vtt"
    srt_rel_path = f"{video.id}/subtitles.srt"
    ass_rel_path = f"{video.id}/subtitles.ass"
    captioned_rel_path = f"{video.id}/final_video_captioned.mp4"

    json_abs_path = storage_root / json_rel_path
    vtt_abs_path = storage_root / vtt_rel_path
    srt_abs_path = storage_root / srt_rel_path
    ass_abs_path = storage_root / ass_rel_path
    captioned_abs_path = storage_root / captioned_rel_path

    # 6. Resolve continuous narration audio
    cont_rel, cont_abs, narration_script, audio_hash = _resolve_continuous_audio(
        vo_data if isinstance(vo_data, dict) else {}, storage_root
    )
    if not cont_rel or not cont_abs:
        raise PipelineError(
            "Voiceover step must include continuous narration audio before generating subtitles"
        )
    if not cont_abs.is_file():
        raise PipelineError(
            f"Continuous narration WAV referenced in voiceover step does not exist: {cont_abs}"
        )

    alignment_hash = _compute_alignment_hash(
        sorted_scenes=sorted_scenes,
        narration_script=narration_script,
        continuous_audio_abs=cont_abs,
        audio_hash=audio_hash,
        provider=provider,
    )
    cache_rel_path = f"{video.id}/audio/alignment_{alignment_hash[:12]}.json"
    cache_abs_path = storage_root / cache_rel_path

    # 7. Check inline-edited step output, alignment cache, or execute subtitle alignment
    result: SubtitleResult | None = None
    reused_cache = False

    if (
        step is not None
        and not step.user_prompt
        and isinstance(step.output, dict)
        and isinstance(step.output.get("subtitles"), dict)
        and isinstance(step.output.get("meta"), dict)
        and step.output["meta"].get("captioned_burned") is False
        and step.output["subtitles"].get("alignment_hash") == alignment_hash
        and step.output["subtitles"].get("segments")
    ):
        try:
            result = SubtitleResult.from_dict(step.output["subtitles"], reused=True)
            reused_cache = True
        except Exception:
            result = None

    if result is None:
        # Reuse the alignment persisted by the voiceover/render steps (no second Vosk run).
        result = load_cached_alignment(cache_abs_path, alignment_hash)
        if result is not None:
            reused_cache = True

    if result is None:
        try:
            with operation_scope(
                "subtitles.align_narration",
                timeout_seconds=settings.render_timeout_seconds,
                provider=provider.provider_name,
                model=provider.model,
            ):
                result = provider.generate(
                    scenes=sorted_scenes,
                    storage_root=storage_root,
                    continuous_audio_path=cont_abs if (cont_abs and cont_abs.is_file()) else None,
                    narration_script=narration_script,
                )
            result.alignment_hash = alignment_hash
            result.reused = False
        except Exception as exc:
            raise PipelineError(f"Subtitle generation failed: {exc}") from exc

    if cont_abs and cont_abs.parent.is_dir() and (not result.reused or not cache_abs_path.is_file()):
        try:
            cache_abs_path.write_text(
                json.dumps(result.to_dict(), indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    # Keep voiceover scene timings consistent with the alignment used for captions.
    _sync_voiceover_timings(video, prev, sorted_scenes, result, alignment_hash)

    # Resolve subtitle visual style:
    # 1. Explicit style supplied in rerun / caller argument
    # 2. Previously selected style for that video (from step output)
    # 3. Canonical fallback ('clean_cinematic') if video has no previously selected style
    candidate_style: str | None = subtitle_style
    if not candidate_style and step is not None and isinstance(step.output, dict):
        sub_out = step.output.get("subtitles")
        if isinstance(sub_out, dict) and sub_out.get("style"):
            candidate_style = str(sub_out["style"])
        elif step.output.get("style"):
            candidate_style = str(step.output["style"])

    from app.subtitles.styles import DEFAULT_SUBTITLE_STYLE_ID, get_subtitle_style

    style_obj = get_subtitle_style(candidate_style)
    active_style_id = style_obj.id

    # 8. Write subtitle artifacts to storage
    subtitles_dict = result.to_dict()
    subtitles_dict["style"] = active_style_id
    json_abs_path.write_text(json.dumps(subtitles_dict, indent=2), encoding="utf-8")
    vtt_abs_path.write_text(result.to_vtt(), encoding="utf-8")
    srt_abs_path.write_text(result.to_srt(), encoding="utf-8")
    ass_abs_path.write_text(result.to_ass(style=style_obj), encoding="utf-8")

    # 9. Burn subtitles into separate captioned video via FFmpeg if rendered video exists
    warnings: list[str] = []
    burn_succeeded = False
    configured_renderer = str(getattr(settings, "subtitle_renderer", "ffmpeg_ass") or "ffmpeg_ass").strip().lower()
    if configured_renderer not in {"ffmpeg_ass", "skia_canvas"}:
        warnings.append(
            f"Unknown subtitle renderer '{configured_renderer}'; using legacy ffmpeg_ass renderer"
        )
        configured_renderer = "ffmpeg_ass"
    renderer_metrics: dict[str, Any] | None = None
    render_data = prev.get("render") if isinstance(prev, dict) else {}
    input_video_path = getattr(video, "output_path", None)
    if not input_video_path or not Path(input_video_path).is_file():
        if isinstance(render_data, dict):
            r_rel = render_data.get("video_path") or render_data.get("video_file")
            if r_rel:
                cand = (storage_root / r_rel).resolve() if not Path(r_rel).is_absolute() else Path(r_rel)
                if cand.is_file():
                    input_video_path = str(cand)
        if not input_video_path or not Path(input_video_path).is_file():
            render_step = next((s for s in (getattr(video, "steps", None) or []) if s.name == "render"), None)
            # Fall back to canonical filename ONLY if render step is completed and not stale, or legacy video
            if (render_step and render_step.status in ("done", "awaiting_approval")) or (
                not getattr(video, "visual_style_id", None) and not getattr(video, "visual_style_snapshot", None)
            ):
                candidate = video_dir / "final_video.mp4"
                if candidate.is_file():
                    input_video_path = str(candidate)

    if input_video_path and Path(input_video_path).is_file():
        temp_captioned_path = video_dir / f"tmp_burn_{uuid.uuid4().hex[:8]}.mp4"
        temp_caption_json_path = video_dir / f"tmp_captions_{uuid.uuid4().hex[:8]}.json"
        temp_metrics_path = video_dir / f"tmp_caption_metrics_{uuid.uuid4().hex[:8]}.json"
        total_audio_sec = getattr(result, "total_duration_seconds", 60.0) if result else 60.0
        base_timeout = getattr(settings, "render_timeout_seconds", 300.0)
        timeout_sec = max(base_timeout, total_audio_sec * 2.0 + 60.0)

        burn_cmd = [
            "ffmpeg",
            "-y",
            "-i", str(input_video_path),
            "-vf", f"ass={ass_abs_path.resolve()}",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            "-movflags", "+faststart",
            str(temp_captioned_path),
        ]

        try:
            if configured_renderer == "skia_canvas":
                temp_caption_json_path.write_text(
                    json.dumps(subtitles_dict, ensure_ascii=False), encoding="utf-8"
                )
                renderer_metrics = _render_skia_captions(
                    input_video=Path(input_video_path),
                    captions_json=temp_caption_json_path,
                    output_video=temp_captioned_path,
                    metrics_path=temp_metrics_path,
                    timeout_seconds=timeout_sec,
                )
            else:
                run_subprocess(
                    burn_cmd,
                    operation="subtitles.ffmpeg_caption_burn",
                    timeout_seconds=timeout_sec,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=True,
                )

            sess = None
            try:
                sess = object_session(video)
            except Exception:
                sess = None

            execution_id = getattr(step, "_execution_id", None) or uuid.uuid4().hex[:12]
            if step is not None:
                setattr(step, "_execution_id", execution_id)

            promoted_path = atomic_promote_file(
                temp_path=temp_captioned_path,
                final_path=captioned_abs_path,
                session=sess,
                video_id=video.id,
                expected_hash=subtitles_start_snapshot_hash,
                expected_style_id=subtitles_start_style_id,
                expected_execution_id=execution_id,
                step_name="subtitles",
                expected_job_id=getattr(step, "_job_id", None) if step is not None else None,
                expected_lease_token=getattr(step, "_lease_token", None) if step is not None else None,
            )
            captioned_abs_path = Path(promoted_path)
            captioned_rel_path = str(captioned_abs_path.relative_to(storage_root))
            burn_succeeded = True
        except subprocess.CalledProcessError as exc:
            err_tail = exc.stderr[-500:] if exc.stderr else "Unknown error"
            warnings.append(f"Subtitle burning failed: {err_tail.strip()}")
        except Exception as exc:
            warnings.append(f"Subtitle burning encountered error: {exc}")
        finally:
            if temp_captioned_path.exists():
                try:
                    temp_captioned_path.unlink()
                except OSError:
                    pass
            for temp_path in (temp_caption_json_path, temp_metrics_path):
                if temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass

    # 10. Check for user revision prompts (informational warning)
    if step and step.user_prompt:
        warnings.append("Subtitle timing was regenerated. To alter narration text, revise the script step.")

    total_latency = round(time.perf_counter() - start_time, 4)

    is_captioned_ready = burn_succeeded and captioned_abs_path.is_file() and captioned_abs_path.stat().st_size > 0

    # Persist subtitle visual provenance when render visual provenance exists (enables Phase 3E lossless captioned remux)
    sub_visual_provenance: dict[str, Any] | None = None
    if is_captioned_ready and ass_abs_path.is_file():
        render_vp = None
        if isinstance(render_data, dict):
            r_inner = render_data.get("render") if isinstance(render_data.get("render"), dict) else render_data
            if isinstance(r_inner, dict) and isinstance(r_inner.get("visual_provenance"), dict):
                render_vp = r_inner["visual_provenance"]
        if render_vp is None:
            r_step = next((s for s in (getattr(video, "steps", None) or []) if s.name == "render"), None)
            if r_step and isinstance(r_step.output, dict):
                r_in = r_step.output.get("render") if isinstance(r_step.output.get("render"), dict) else r_step.output
                if isinstance(r_in, dict) and isinstance(r_in.get("visual_provenance"), dict):
                    render_vp = r_in["visual_provenance"]
        vis_render_hash = render_vp.get("visual_render_identity_hash") if isinstance(render_vp, dict) else None
        if vis_render_hash:
            try:
                sub_visual_provenance = build_subtitle_visual_provenance(
                    captioned_mp4_path=captioned_abs_path,
                    visual_render_identity_hash=str(vis_render_hash),
                    subtitle_style=active_style_id,
                    alignment_hash=alignment_hash,
                    ass_abs_path=ass_abs_path,
                )
            except Exception:
                sub_visual_provenance = None

    # 11. Build output payload conforming to Shorts Studio conventions
    payload: dict[str, Any] = {
        "subtitles": {
            "segments": subtitles_dict["segments"],
            "format": "word_level",
            "timing_source": result.timing_source,
            "alignment_hash": alignment_hash,
            "reused": reused_cache,
            "audio_file": cont_rel,
            "total_words": result.total_words,
            "total_duration_seconds": result.total_duration_seconds,
            "file": json_rel_path,
            "vtt_file": vtt_rel_path,
            "srt_file": srt_rel_path,
            "ass_file": ass_rel_path,
            "captioned_file": captioned_rel_path if is_captioned_ready else None,
            "captioned_video_path": str(captioned_abs_path) if is_captioned_ready else None,
            "style": active_style_id,
            "caption_renderer": configured_renderer,
            "visual_provenance": sub_visual_provenance,
        },
        "subtitles_path": str(json_abs_path),
        "vtt_path": str(vtt_abs_path),
        "srt_path": str(srt_abs_path),
        "ass_path": str(ass_abs_path),
        "captioned_video_path": str(captioned_abs_path) if is_captioned_ready else None,
        "warnings": warnings,
        "meta": {
            "task": "subtitles",
            "provider": result.provider,
            "model": result.model,
            "timing_source": result.timing_source,
            "alignment_hash": alignment_hash,
            "reused": reused_cache,
            "scenes_count": len(result.segments),
            "words_count": result.total_words,
            "duration_seconds": result.total_duration_seconds,
            "captioned_burned": is_captioned_ready,
            "caption_renderer": configured_renderer,
            "caption_render_metrics": renderer_metrics,
            "latency_seconds": total_latency,
            "visual_style_id": getattr(video, "visual_style_id", None),
            "visual_style_snapshot_hash": canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None)),
        },
    }

    if provider.provider_name == "mock":
        payload["mock"] = True
        payload["meta"]["mock"] = True

    # 12. Persist step output and commit if session attached
    if step is not None:
        sess = None
        try:
            sess = object_session(step)
        except Exception:
            sess = None

        if sess is not None:
            try:
                curr_vid = sess.get(Video, step.video_id)
                if curr_vid is not None:
                    curr_hash = canonical_snapshot_hash(getattr(curr_vid, "visual_style_snapshot", None))
                    curr_id = getattr(curr_vid, "visual_style_id", None)
                    if (subtitles_start_snapshot_hash and curr_hash != subtitles_start_snapshot_hash) or (
                        subtitles_start_style_id and curr_id != subtitles_start_style_id
                    ):
                        raise PipelineError("Subtitle job was superseded by visual style change; output discarded")
            except PipelineError:
                raise
            except Exception:
                pass

        if getattr(step, "status", None) == "stale":
            raise PipelineError("Subtitle job was superseded by visual style change; output discarded")

        if sess is not None:
            try:
                curr_step = sess.get(VideoStep, step.id)
                if curr_step and isinstance(curr_step.output, dict):
                    curr_cap = curr_step.output.get("captioned_video_path") or curr_step.output.get("subtitles", {}).get("captioned_video_path")
                    if curr_cap and curr_cap != str(captioned_abs_path):
                        logger.warning("Subtitle job superseded by newer generation")
                        return payload
            except Exception:
                pass

        step.output = payload
        if sess is not None:
            try:
                sess.commit()
            except Exception:
                sess.rollback()

    return payload
