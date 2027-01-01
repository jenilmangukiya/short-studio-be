"""Canonical Dedicated AI Audio Planner for Shorts Studio (Phase 3F.1 / Phase 3G.1C).

Single canonical AI audio planning implementation shared by BOTH:
1. Initial automatic storyboard generation (`generate_storyboard_step`, Stage 2 after visual
   storyboard finalization — `strict_mode=False`, degraded Video Bible music fallback on
   optional audio planning failure without ever retrying visual storyboard generation).
2. Independent AI audio-only planning regeneration (`POST /videos/{video_id}/audio/plan/regenerate`
   -> `generate_audio_plan_only` — `strict_mode=True`, fails loudly on error and preserves the
   previous valid plan).

Generates ONLY canonical audio planning decisions (`music_decision`, `sound_design_decision`,
`audio_intentions`) and resolves them locally via `AudioResolver` without ever modifying
script, scenes, visual beats, image prompts, generated images, motion plans, narration WAV,
word alignment, or subtitle styling.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Callable, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import object_session

from app.audio.catalog import AudioLibraryCatalog
from app.audio.discovery.registry import get_configured_discovery_provider
from app.audio.planning import (
    AudioIntention,
    ResolvedAudioPlan,
    UnmatchedSoundOpportunity,
    build_effective_audio_intentions,
    validate_audio_intentions,
)
from app.audio.remux import compute_audio_plan_identity_hash
from app.audio.resolver import AudioDiscoveryProvider, AudioResolver, classify_recording_structure
from app.audio.variety import load_recent_music_usage
from app.config import settings
from app.exceptions import PipelineError
from app.llm import BaseLLM, LLMError, get_llm
from app.models import PipelineJob, Video, VideoStep

logger = logging.getLogger(__name__)

AUDIO_PLAN_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "audio_plan.md"
AUDIO_PLAN_CATALOG_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "audio_plan_catalog_aware.md"

AudioMusicDecision = Literal["use_video_bible_music", "custom_music", "omit_music"]
AudioSoundDesignDecision = Literal["planned_cues", "music_only", "intentional_silence"]
AudioPlanOutcome = Literal["planned", "intentional_silence", "music_only", "degraded_fallback"]
AudioPlanSource = Literal["ai_planner", "manual_edit"]

# Server-authoritative storyboard meta keys that client PATCH payloads must never spoof or overwrite.
SERVER_OWNED_STORYBOARD_META_KEYS: frozenset[str] = frozenset({
    "audio_direction_stale",
    "audio_direction_hash",
    "storyboard_visual_context_hash",
    "audio_plan_identity_hash",
    "audio_plan_source",
    "audio_plan_outcome",
    "audio_plan_music_decision",
    "audio_plan_sound_design_decision",
    "audio_plan_fallback_reason",
    "audio_plan_only",
    "audio_plan_prompt_version",
    "audio_plan_provider",
    "audio_plan_model",
    "audio_plan_attempts",
    "audio_plan_input_tokens",
    "audio_plan_output_tokens",
    "audio_plan_reasoning_tokens",
    "audio_plan_latency_seconds",
    "audio_plan_force_refresh",
    "audio_plan_change_summary",
    "prompt_version",
    "provider",
    "model",
    "task",
    "input_tokens",
    "output_tokens",
    "last_attempt_output_tokens",
    "reasoning_tokens",
    "latency_seconds",
    "attempts",
    "revision",
    "visual_storyboard_prompt_version",
    "visual_storyboard_provider",
    "visual_storyboard_model",
    "visual_storyboard_attempts",
    "visual_storyboard_input_tokens",
    "visual_storyboard_output_tokens",
    "visual_storyboard_reasoning_tokens",
    "visual_storyboard_latency_seconds",
})


class StepExecutionSupersededError(PipelineError):
    """Raised when an active step job was cancelled, superseded, stale, or lost its queue lease.

    Must NEVER be caught and downgraded into an optional degraded audio planning fallback.
    """


class AudioPlanningLLMOutput(BaseModel):
    """Focused structured LLM response containing ONLY canonical audio planning decisions."""

    model_config = ConfigDict(extra="ignore")

    music_decision: AudioMusicDecision = Field(
        default="use_video_bible_music",
        description=(
            "Explicit music choice: 'use_video_bible_music' delegates the overall music bed to "
            "Video Bible music_cues (when enabled); 'custom_music' means you emitted explicit "
            "music intention(s) in audio_intentions; 'omit_music' means you explicitly chose NO "
            "background music (suppressing Video Bible music cue promotion)."
        ),
    )
    sound_design_decision: AudioSoundDesignDecision = Field(
        default="planned_cues",
        description=(
            "Explicit sound design choice: 'planned_cues' when audio_intentions contains motivated "
            "ambience, SFX, and/or custom music cues; 'music_only' when intentionally using only "
            "background music; 'intentional_silence' when intentionally choosing a completely "
            "narration-only soundtrack with no music, ambience, or SFX."
        ),
    )
    audio_intentions: list[AudioIntention] = Field(
        default_factory=list,
        description=(
            "Canonical creative audio intentions for this storyboard. Empty [] is expected ONLY "
            "when sound_design_decision is 'intentional_silence' or 'music_only' (delegating "
            "music to Video Bible cues)."
        ),
    )
    unmatched_sound_opportunities: list[UnmatchedSoundOpportunity] = Field(
        default_factory=list,
        description="Important anchored sound needs for which no suitable listed asset is available.",
    )


@dataclass
class AudioPlanningExecutionResult:
    """Structured output of canonical `plan_and_resolve_audio_for_storyboard`."""

    effective_intentions: list[AudioIntention]
    resolved_plan: ResolvedAudioPlan
    outcome: AudioPlanOutcome
    music_decision: AudioMusicDecision
    sound_design_decision: AudioSoundDesignDecision
    prompt_version: str
    provider: str
    model: str
    attempts: int
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int | None
    latency_seconds: float
    unmatched_sound_opportunities: list[UnmatchedSoundOpportunity] = field(default_factory=list)
    catalog_aware: bool = False
    fallback_reason: str | None = None
    warnings: list[str] = field(default_factory=list)
    checkpoint_reused: bool = False
    generation_requests: int = 0


def _sha256_canonical(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_audio_direction_hash(video_bible_output: dict[str, Any] | None) -> str:
    """Compute a deterministic SHA-256 hash of the Video Bible's `audio_direction` section."""
    if not isinstance(video_bible_output, dict):
        return _sha256_canonical(None)
    vb = (
        video_bible_output.get("video_bible")
        if isinstance(video_bible_output.get("video_bible"), dict)
        else video_bible_output
    )
    ad = vb.get("audio_direction") if isinstance(vb, dict) else None
    return _sha256_canonical(ad)


def compute_storyboard_visual_context_hash(
    storyboard_output: dict[str, Any] | None,
    script_output: dict[str, Any] | None,
) -> str:
    """Compute a deterministic SHA-256 hash of visual scenes, beats, and script narration.

    Ignores audio fields (`audio_intentions`, `resolved_audio_plan`, `_pending_*`, `meta`)
    so concurrent visual/script changes invalidate in-flight audio planning jobs while
    audio-only metadata changes do not.
    """
    sb = (
        storyboard_output.get("storyboard")
        if isinstance(storyboard_output, dict) and isinstance(storyboard_output.get("storyboard"), dict)
        else (storyboard_output if isinstance(storyboard_output, dict) else {})
    )
    sc = (
        script_output.get("script")
        if isinstance(script_output, dict) and isinstance(script_output.get("script"), dict)
        else (script_output if isinstance(script_output, dict) else {})
    )
    scenes_raw = sb.get("scenes") if isinstance(sb, dict) else None
    narration = sc.get("narration", "") if isinstance(sc, dict) else ""
    return _sha256_canonical(
        {
            "narration": narration,
            "scenes": scenes_raw or [],
        }
    )


def check_step_execution_active(
    *,
    video: Video | None,
    step: VideoStep | None,
    initial_style_id: str | None = None,
    initial_snapshot_hash: str | None = None,
) -> None:
    """Verify that the current queue job/step has not been cancelled, superseded, or lost its lease.

    Raises `StepExecutionSupersededError` immediately when the execution is no longer valid,
    preventing wasted secondary LLM calls and stale publication.
    """
    if step is None:
        return

    step_status = getattr(step, "status", None)
    if step_status in ("stale", "cancelled"):
        raise StepExecutionSupersededError(
            f"Step '{getattr(step, 'name', 'storyboard')}' became '{step_status}' before audio planning began."
        )

    sess = None
    try:
        sess = object_session(step)
    except Exception:
        sess = None
    if sess is None and video is not None:
        try:
            sess = object_session(video)
        except Exception:
            sess = None

    if sess is None:
        return

    try:
        # 1. Verify active VideoStep status in DB
        step_id = getattr(step, "id", None)
        if step_id is not None:
            curr_step = sess.get(VideoStep, step_id)
            if curr_step is not None:
                sess.refresh(curr_step)
                if curr_step.status in ("stale", "cancelled") or (
                    step_status == "running" and curr_step.status != "running"
                ):
                    raise StepExecutionSupersededError(
                        f"Step '{curr_step.name}' status changed to '{curr_step.status}'; aborting audio planning."
                    )

        # 2. Verify visual style snapshot has not changed mid-flight
        if video is not None and getattr(video, "id", None) is not None:
            from app.styles.registry import canonical_snapshot_hash

            curr_vid = sess.get(Video, video.id)
            if curr_vid is not None:
                sess.refresh(curr_vid)
                curr_style_id = getattr(curr_vid, "visual_style_id", None)
                curr_snap_hash = canonical_snapshot_hash(getattr(curr_vid, "visual_style_snapshot", None))
                if initial_style_id is not None and curr_style_id != initial_style_id:
                    raise StepExecutionSupersededError(
                        f"Video visual style changed from '{initial_style_id}' to '{curr_style_id}'; aborting audio planning."
                    )
                if initial_snapshot_hash is not None and curr_snap_hash != initial_snapshot_hash:
                    raise StepExecutionSupersededError(
                        "Video visual style snapshot changed mid-execution; aborting audio planning."
                    )

        # 3. Verify PipelineJob status, lease token, and lease expiration when running under QueueWorker
        job_id = getattr(step, "_job_id", None)
        lease_token = getattr(step, "_lease_token", None)
        if job_id is not None:
            parsed_job_id = uuid.UUID(str(job_id)) if isinstance(job_id, str) else job_id
            job = sess.get(PipelineJob, parsed_job_id)
            if job is not None:
                sess.refresh(job)
                if job.status != "running":
                    raise StepExecutionSupersededError(
                        f"Queue job {job.id} is no longer running (status='{job.status}'); aborting audio planning."
                    )
                if lease_token is not None and str(job.lease_token) != str(lease_token):
                    raise StepExecutionSupersededError(
                        f"Queue job {job.id} lost lease ownership; aborting audio planning."
                    )
                if job.lease_expires_at is not None:
                    now = datetime.now(timezone.utc)
                    exp = job.lease_expires_at
                    if exp.tzinfo is None:
                        exp = exp.replace(tzinfo=timezone.utc)
                    if exp < now:
                        raise StepExecutionSupersededError(
                            f"Queue job {job.id} lease expired at {exp.isoformat()}; aborting audio planning."
                        )
    except StepExecutionSupersededError:
        raise
    except Exception as exc:
        logger.debug("Non-fatal error inspecting DB lease state before audio planning: %s", exc)


def load_audio_plan_prompt_template(path: Path = AUDIO_PLAN_PROMPT_PATH) -> tuple[str, str]:
    """Load an audio planning prompt and return (content, version_with_hash)."""
    if not path.exists():
        raise FileNotFoundError(f"Audio planning prompt template not found at {path}")
    content = path.read_text(encoding="utf-8")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]
    first_line = content.splitlines()[0].strip() if content.splitlines() else ""
    label = "audio-plan-v3"
    if first_line.lower().startswith("version:"):
        label = first_line.split(":", 1)[1].strip()
    return content, f"{label}:{digest}"


def get_available_sound_lines(audio_catalog: AudioLibraryCatalog | None = None) -> list[str]:
    """Return compact `id | type | name | tags | length` lines for playable, production-eligible SFX and ambience.

    Music is left out: the resolver picks tracks so recently used ones can rotate.
    """
    catalog = audio_catalog or AudioLibraryCatalog()
    lines: list[str] = []
    for asset in catalog.load_catalog().assets:
        if asset.asset_type not in ("sfx", "ambience") or not asset.is_eligible_for_production:
            continue
        tech = asset.technical
        if classify_recording_structure(asset) == "multi_take_compilation" and not any(
            region is not None and region.verification_status == "verified"
            for region in [tech.usable_region, *(tech.usable_regions or [])]
        ):
            continue
        lines.append(
            f"{asset.id} | {asset.asset_type} | {asset.name.strip()} | "
            f"{', '.join(asset.tags[:6])} | {tech.duration_seconds:.1f}s"
        )
    return sorted(lines)


def get_eligible_audio_asset_descriptors(audio_catalog: AudioLibraryCatalog | None = None) -> tuple[list[dict[str, Any]], str]:
    """Build compact, local-only metadata for eligible assets; return records and snapshot hash."""
    catalog = audio_catalog or AudioLibraryCatalog(settings.resolved_audio_library_dir)
    assets = [a for a in catalog.load_catalog().assets if a.is_eligible_for_production]
    descriptors: list[dict[str, Any]] = []
    for asset in sorted(assets, key=lambda a: (a.asset_type, a.id)):
        tech = asset.technical
        structure = classify_recording_structure(asset)
        verified_regions = []
        for region in [tech.usable_region, *(tech.usable_regions or [])]:
            if region is not None and region.verification_status == "verified":
                verified_regions.append({
                    "start_seconds": round(region.start_sec, 3),
                    "end_seconds": round(region.end_sec, 3),
                    "identity": region.event_identity,
                })
        capabilities = ["natural_full_file"]
        if structure == "single_event" or verified_regions:
            capabilities.append("one_shot")
        if verified_regions:
            capabilities.append("verified_excerpt")
        if asset.asset_type in ("music", "ambience") or structure == "continuous":
            capabilities.append("continuous")
        if tech.loop_verified and tech.loop_points:
            capabilities.append("verified_loop")
        descriptors.append({
            "asset_id": asset.id,
            "asset_type": asset.asset_type,
            "name": asset.name,
            "description": asset.description,
            "tags": asset.tags,
            "events": asset.events,
            "environments": asset.environments,
            "moods": asset.moods,
            "energy": asset.energy,
            "creative_uses": asset.creative_uses,
            "duration_seconds": round(tech.duration_seconds, 3),
            "recording_structure": structure,
            "playback_capabilities": capabilities,
            "verified_regions": verified_regions,
            "loop_verified": bool(tech.loop_verified),
            "quality_notes": tech.quality_notes,
        })
    packed = json.dumps(descriptors, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return descriptors, hashlib.sha256(packed.encode("utf-8")).hexdigest()[:12]


def build_audio_plan_prompt(
    *,
    topic: str,
    script_narration: str,
    scenes: list[dict[str, Any]],
    video_bible_data: dict[str, Any] | None,
    creative_direction_data: dict[str, Any] | None,
    voiceover_data: dict[str, Any] | None,
    user_prompt: str | None = None,
    available_sounds: list[str] | None = None,
    catalog_aware: bool = False,
    audio_catalog: AudioLibraryCatalog | None = None,
) -> tuple[str, str]:
    """Assemble the canonical storyboard audio prompt with an optional list of eligible local sounds."""
    if catalog_aware:
        template, prompt_version = load_audio_plan_prompt_template(AUDIO_PLAN_CATALOG_PROMPT_PATH)
    else:
        template, prompt_version = load_audio_plan_prompt_template()
    parts: list[str] = [template, "\n---\n## Current Video Context"]

    if catalog_aware:
        descriptors, snapshot_hash = get_eligible_audio_asset_descriptors(audio_catalog)
        parts.append(
            "\n### Eligible Local Audio Assets (read-only catalog snapshot)\n"
            "Descriptions are catalog metadata, not proof of audition or acoustic truth. Select only IDs from this list; "
            "the server rechecks licensing, factual fit, context, integrity, regions, and playback.\n"
            "```json\n" + json.dumps(descriptors, ensure_ascii=False, separators=(",", ":")) + "\n```"
        )
        prompt_version = f"{prompt_version}:catalog-{snapshot_hash}"
    elif available_sounds is not None:
        lines = sorted({line.strip() for line in available_sounds if line and line.strip()})
        digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:8]
        prompt_version = f"{prompt_version}:sounds-{digest}"
        parts.append(
            "\n### Available Sounds (id | type | name | tags | length)\n"
            + ("\n".join(f"- {line}" for line in lines) if lines else "- None")
        )
    parts.append(f"- **Topic**: {topic or 'Untitled Video'}")

    if isinstance(creative_direction_data, dict) and creative_direction_data:
        parts.append("\n### Narrative Context (Creative Direction)")
        for key, label in (
            ("tone", "Tone"),
            ("central_thesis", "Central Thesis"),
            ("storytelling_angle", "Storytelling Angle"),
            ("narrative_arc", "Narrative Arc"),
            ("format_archetype", "Format Archetype"),
        ):
            val = creative_direction_data.get(key)
            if val:
                parts.append(f"- **{label}**: {val}")

    if isinstance(video_bible_data, dict) and video_bible_data:
        audio_dir = video_bible_data.get("audio_direction")
        if isinstance(audio_dir, dict) and audio_dir:
            parts.append("\n### Authoritative Video Bible Audio Direction")
            parts.append("```json\n" + json.dumps(audio_dir, indent=2, sort_keys=True) + "\n```")

        # Compact entity & environment context (no image prompts or audio catalog!)
        entities = video_bible_data.get("entities") if isinstance(video_bible_data.get("entities"), dict) else video_bible_data
        envs = entities.get("environments") or []
        objs = entities.get("objects") or entities.get("objects_and_props") or []
        chars = entities.get("characters") or []
        if envs or objs or chars:
            parts.append("\n### Setting & Entities Context")
            if envs:
                env_lines: list[str] = []
                for e in envs:
                    if not isinstance(e, dict):
                        continue
                    e_name = e.get("name") or e.get("id") or "environment"
                    e_layout = e.get("spatial_layout") or e.get("description") or ""
                    e_extras: list[str] = []
                    if e.get("time_of_day"):
                        e_extras.append(f"time_of_day: {e['time_of_day']}")
                    props = e.get("persistent_props") or []
                    if isinstance(props, list) and props:
                        clean_props = [str(p).strip() for p in props if p and str(p).strip()]
                        if clean_props:
                            e_extras.append(f"persistent_props: {', '.join(clean_props)}")
                    extra_suffix = f" ({'; '.join(e_extras)})" if e_extras else ""
                    env_lines.append(f"  - {e_name}: {e_layout}{extra_suffix}")
                if env_lines:
                    parts.append("- **Environments**:\n" + "\n".join(env_lines))
            if objs:
                obj_lines = [
                    f"  - {o.get('name') or o.get('id')}: {o.get('material_and_finish') or o.get('visual_description') or ''}"
                    for o in objs
                    if isinstance(o, dict)
                ]
                if obj_lines:
                    parts.append("- **Key Objects**:\n" + "\n".join(obj_lines))
            if chars:
                char_names = [str(c.get("name") or c.get("id")) for c in chars if isinstance(c, dict)]
                if char_names:
                    parts.append(f"- **Characters**: {', '.join(char_names)}")

    # Authoritative voiceover pacing summary when available; estimated pacing pre-voiceover
    vo_by_scene: dict[int, dict[str, Any]] = {}
    if isinstance(voiceover_data, dict):
        vo_inner = voiceover_data.get("voiceover") if isinstance(voiceover_data.get("voiceover"), dict) else voiceover_data
        vo_items = vo_inner.get("items") if isinstance(vo_inner, dict) else []
        for it in vo_items or []:
            if isinstance(it, dict) and it.get("index") is not None:
                vo_by_scene[int(it["index"])] = it
        total_dur = vo_inner.get("total_duration_seconds") or voiceover_data.get("duration_seconds")
        if total_dur:
            parts.append(
                f"\n### Authoritative Voiceover Duration (Read-Only Pacing Context)\n"
                f"- Total narration duration: {round(float(total_dur), 2)}s (use symbolic anchors only, never output raw timestamps)."
            )
    else:
        est_total = sum(float(sc.get("est_seconds") or 0.0) for sc in scenes if isinstance(sc, dict))
        if est_total > 0:
            parts.append(
                f"\n### Estimated Pacing Context (Pre-Voiceover)\n"
                f"- Estimated narration duration: ~{round(est_total, 1)}s (voiceover not yet generated; use symbolic anchors only)."
            )

    parts.append(f"\n### Complete Verbatim Script Narration\n{script_narration.strip()}")

    parts.append("\n### Finalized Visual Storyboard (Read-Only — Do NOT Modify)")
    for sc in scenes:
        if not isinstance(sc, dict):
            continue
        s_idx = sc.get("index")
        vo_info = vo_by_scene.get(int(s_idx)) if s_idx is not None else None
        dur_hint = ""
        if vo_info and vo_info.get("duration_seconds"):
            dur_hint = f" [actual duration: {round(float(vo_info['duration_seconds']), 2)}s]"
        elif sc.get("est_seconds"):
            dur_hint = f" [est: {sc['est_seconds']}s]"
        env_txt = f" | env: {sc.get('environment')}" if sc.get("environment") else ""
        parts.append(f"- **Scene {s_idx}**{dur_hint}{env_txt}")
        parts.append(f"  - Narration: \"{sc.get('narration', '')}\"")
        beats = sc.get("visual_beats") or []
        for b in beats:
            if not isinstance(b, dict):
                continue
            b_id = b.get("id")
            b_nar = b.get("narration_text") or ""
            b_desc = (b.get("visual_description") or b.get("visual_purpose") or "").strip()
            b_intent = b.get("visual_intent") or ""
            motion_hint = ""
            motion = b.get("motion")
            if isinstance(motion, dict) and motion.get("movement"):
                mv = str(motion.get("movement")).strip()
                mi = str(motion.get("intensity") or "").strip()
                motion_hint = f" [camera: {mv}, {mi}]" if mi else f" [camera: {mv}]"
            parts.append(f"  - Beat `{b_id}` ({b_intent}){motion_hint}: \"{b_nar}\" — {b_desc}")

    if user_prompt and user_prompt.strip():
        parts.append(f"\n### User Audio Direction Guidance\n{user_prompt.strip()}")

    response_fields = "`music_decision`, `sound_design_decision`, `audio_intentions`, `unmatched_sound_opportunities`" if catalog_aware or available_sounds is not None else "`music_decision`, `sound_design_decision`, `audio_intentions`"
    parts.append(f"\nReturn ONLY JSON matching `AudioPlanningLLMOutput` ({response_fields}).")
    return "\n".join(parts), prompt_version


def _validate_planner_decisions(
    *,
    music_decision: AudioMusicDecision,
    sound_design_decision: AudioSoundDesignDecision,
    raw_intentions: list[AudioIntention],
    explicit_sound_design_set: bool,
    vb_audio_dir: dict[str, Any] | None,
) -> list[str]:
    """Validate coherence between explicit planner decisions and emitted audio_intentions."""
    errors: list[str] = []
    has_non_silent_music = any(
        it.asset_type == "music" and it.playback.behavior != "silence" for it in raw_intentions
    )

    if music_decision == "custom_music" and not has_non_silent_music:
        errors.append(
            "music_decision='custom_music' requires at least one non-silence music AudioIntention "
            "(or choose 'use_video_bible_music' or 'omit_music')."
        )
    if music_decision == "omit_music" and has_non_silent_music:
        errors.append(
            "music_decision='omit_music' conflicts with explicit music AudioIntention(s) in audio_intentions."
        )
    if sound_design_decision == "intentional_silence" and any(
        it.playback.behavior != "silence" for it in raw_intentions
    ):
        errors.append(
            "sound_design_decision='intentional_silence' cannot include non-silence audio_intentions."
        )

    # Guard against ambiguous empty `audio_intentions: []` claiming `planned_cues`
    if sound_design_decision == "planned_cues" and not raw_intentions:
        vb_wants_music = bool(
            isinstance(vb_audio_dir, dict)
            and vb_audio_dir.get("use_background_music", False)
            and vb_audio_dir.get("music_cues")
        )
        if explicit_sound_design_set or vb_wants_music:
            errors.append(
                "sound_design_decision='planned_cues' returned an empty audio_intentions list; "
                "either provide story-motivated audio_intentions or explicitly set "
                "sound_design_decision to 'music_only' or 'intentional_silence'."
            )

    return errors


def reconcile_storyboard_audio_metadata(
    *,
    candidate_output: dict[str, Any],
    old_intentions: list[AudioIntention],
    new_intentions: list[AudioIntention],
    resolved_plan: ResolvedAudioPlan,
    intentions_changed: bool,
    is_rollback: bool = False,
    script_output: dict[str, Any] | None = None,
    visual_changed: bool = False,
) -> None:
    """Canonical server-side reconciliation of storyboard audio planning metadata and hashes.

    Shared across `update_step_content`, `rollback_step`, and `request_audio_regeneration` so
    planning metadata always truthfully reflects the current authoritative audio plan while:
    - Preserving historical AI generation telemetry (provider, model, tokens, latency, attempts).
    - Preserving unchanged AI decisions on no-op, motion-only, remix, and re-resolve operations.
    - Marking manually edited intentions with `audio_plan_source='manual_edit'` and updating
      outcome/music/sound-design decisions honestly (using `None` rather than fabricating an
      inaccurate decision when all intentions are removed without explicit silence).
    - Clearing obsolete degraded fallback reasons/warnings ONLY when a manual edit actually
      produces a valid resolved soundtrack or explicit intentional silence, and keeping degraded
      conditions intact when unresolved active cues or an empty non-silent fallback remain.
    - Recomputing authoritative `audio_plan_identity_hash` via the canonical hash implementation
      and preserving unchanged `storyboard_visual_context_hash`.
    """
    if not isinstance(candidate_output, dict):
        return

    meta = dict(candidate_output.get("meta")) if isinstance(candidate_output.get("meta"), dict) else {}

    # Always stamp canonical audio plan identity hash for current authoritative plan
    meta["audio_plan_identity_hash"] = compute_audio_plan_identity_hash(candidate_output)

    # Preserve unchanged visual context hash; recompute only when visual scenes changed
    if visual_changed and script_output is not None:
        meta["storyboard_visual_context_hash"] = compute_storyboard_visual_context_hash(
            candidate_output,
            script_output,
        )

    if is_rollback or not intentions_changed:
        candidate_output["meta"] = meta
        return

    # Manual audio intention mutation: preserve historical AI telemetry, mark manual provenance,
    # and reconcile planning decisions truthfully against the rebuilt authoritative plan.
    meta["audio_plan_source"] = "manual_edit"

    active_music = [
        it for it in new_intentions
        if it.asset_type == "music" and it.playback.behavior != "silence"
    ]
    active_non_music = [
        it for it in new_intentions
        if it.asset_type in ("ambience", "sfx") and it.playback.behavior != "silence"
    ]
    has_active_music = bool(active_music)
    has_active_non_music = bool(active_non_music)
    has_active_any = has_active_music or has_active_non_music
    is_intentional_silence = bool(resolved_plan.intentional_silence)
    has_unresolved_active = any(
        item.status not in ("resolved", "omitted_silence")
        for item in resolved_plan.items
    )

    prev_outcome = meta.get("audio_plan_outcome")
    prev_music_decision = meta.get("audio_plan_music_decision")
    old_music_dump = [it.model_dump(mode="json") for it in old_intentions if it.asset_type == "music"]
    new_music_dump = [it.model_dump(mode="json") for it in new_intentions if it.asset_type == "music"]
    music_intentions_unchanged = old_music_dump == new_music_dump

    # 1. Reconcile music decision
    if is_intentional_silence:
        meta["audio_plan_music_decision"] = "omit_music"
    elif has_active_music:
        if prev_music_decision == "use_video_bible_music" and music_intentions_unchanged:
            meta["audio_plan_music_decision"] = "use_video_bible_music"
        else:
            meta["audio_plan_music_decision"] = "custom_music"
    elif has_active_non_music:
        meta["audio_plan_music_decision"] = "omit_music"
    else:
        meta["audio_plan_music_decision"] = None

    # 2. Reconcile sound design decision
    if is_intentional_silence:
        meta["audio_plan_sound_design_decision"] = "intentional_silence"
    elif has_active_non_music:
        meta["audio_plan_sound_design_decision"] = "planned_cues"
    elif has_active_music:
        meta["audio_plan_sound_design_decision"] = "music_only"
    else:
        meta["audio_plan_sound_design_decision"] = None

    # 3. Reconcile outcome, fallback reason, and obsolete degraded fallback warnings
    keep_degraded = (
        prev_outcome == "degraded_fallback"
        and (has_unresolved_active or (not has_active_any and not is_intentional_silence))
    )

    if keep_degraded:
        meta["audio_plan_outcome"] = "degraded_fallback"
        if not meta.get("audio_plan_fallback_reason"):
            meta["audio_plan_fallback_reason"] = (
                "Manual audio edit left unresolved or empty audio plan after degraded AI planning fallback."
            )
    else:
        if is_intentional_silence:
            meta["audio_plan_outcome"] = "intentional_silence"
        elif has_active_non_music:
            meta["audio_plan_outcome"] = "planned"
        elif has_active_music:
            meta["audio_plan_outcome"] = "music_only"
        else:
            meta["audio_plan_outcome"] = None
        meta["audio_plan_fallback_reason"] = None

        # Clear obsolete degraded fallback warnings once manual edit genuinely resolved the soundtrack
        if isinstance(candidate_output.get("warnings"), list):
            candidate_output["warnings"] = [
                w for w in candidate_output["warnings"]
                if not str(w).startswith("[AudioPlan][Degraded]")
            ]

    candidate_output["meta"] = meta


def _build_authorized_resolver(
    *,
    audio_catalog: AudioLibraryCatalog | None,
    allow_auto_discovery: bool,
    cancellation_check: Callable[[], None] | None,
    discovery_provider: AudioDiscoveryProvider | None,
    recent_music_usage: dict[str, int] | None = None,
) -> tuple[AudioResolver, list[str]]:
    """Construct AudioResolver enforcing leased background authorization for automatic discovery."""
    extra_warnings: list[str] = []
    if discovery_provider is not None and allow_auto_discovery:
        return (
            AudioResolver(
                catalog=audio_catalog,
                auto_discovery_enabled=True,
                discovery_provider=discovery_provider,
                recent_music_usage=recent_music_usage,
            ),
            extra_warnings,
        )

    if allow_auto_discovery and cancellation_check is not None and settings.audio_auto_discovery_enabled:
        cache_dir = audio_catalog.cache_dir if audio_catalog is not None else None
        provider, cfg_warn = get_configured_discovery_provider(
            allow_network_discovery=True,
            cache_dir=cache_dir,
        )
        if cfg_warn:
            extra_warnings.append(f"[AudioDiscovery][Config] {cfg_warn}")
        return (
            AudioResolver(
                catalog=audio_catalog,
                auto_discovery_enabled=True,
                discovery_provider=provider,
                recent_music_usage=recent_music_usage,
            ),
            extra_warnings,
        )

    return (
        AudioResolver(
            catalog=audio_catalog,
            auto_discovery_enabled=False,
            discovery_provider=None,
            recent_music_usage=recent_music_usage,
        ),
        extra_warnings,
    )


def _build_degraded_fallback_result(
    *,
    reason: str,
    vb_audio_dir: dict[str, Any] | None,
    scenes: list[dict[str, Any]],
    script_narration: str,
    previous_resolved_plan: dict[str, Any] | None,
    force_refresh: bool,
    audio_catalog: AudioLibraryCatalog | None,
    prompt_version: str,
    provider: str,
    model: str,
    attempts: int,
    input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int | None,
    latency_seconds: float,
    generation_requests: int = 0,
    allow_auto_discovery: bool = False,
    catalog_aware: bool = False,
    cancellation_check: Callable[[], None] | None = None,
    discovery_provider: AudioDiscoveryProvider | None = None,
    recent_music_usage: dict[str, int] | None = None,
) -> AudioPlanningExecutionResult:
    """Build explicit degraded initial-generation fallback using valid Video Bible music cues."""
    eff_intentions, global_constraints = build_effective_audio_intentions(
        storyboard_intentions=[],
        video_bible_audio_direction=vb_audio_dir,
        allow_video_bible_music_promotion=True,
    )
    anchor_errs = validate_audio_intentions(
        eff_intentions,
        scenes=scenes,
        script_narration=script_narration,
    )
    if anchor_errs:
        eff_intentions = []

    resolver, cfg_warnings = _build_authorized_resolver(
        audio_catalog=audio_catalog,
        allow_auto_discovery=allow_auto_discovery,
        cancellation_check=cancellation_check,
        discovery_provider=discovery_provider,
        recent_music_usage=recent_music_usage,
    )
    resolved_plan = resolver.resolve_plan(
        intentions=eff_intentions,
        global_constraints=global_constraints,
        previous_plan=None if force_refresh else previous_resolved_plan,
        force_refresh=force_refresh,
        intentional_silence=False,
        cancellation_check=cancellation_check,
    )
    warnings = [
        f"[AudioPlan][Degraded] Dedicated AI audio planning could not complete ({reason}); "
        f"preserved finalized visual storyboard and fell back to {len(eff_intentions)} Video Bible music cue(s) "
        f"({len(resolved_plan.resolved_items)} resolved)."
    ] + cfg_warnings + list(resolved_plan.warnings)

    return AudioPlanningExecutionResult(
        effective_intentions=eff_intentions,
        resolved_plan=resolved_plan,
        outcome="degraded_fallback",
        music_decision="use_video_bible_music" if eff_intentions else "omit_music",
        sound_design_decision="music_only" if eff_intentions else "planned_cues",
        prompt_version=prompt_version,
        provider=provider,
        model=model,
        attempts=attempts,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        latency_seconds=round(latency_seconds, 4),
        catalog_aware=catalog_aware,
        fallback_reason=reason,
        warnings=warnings,
        generation_requests=generation_requests,
    )


def plan_and_resolve_audio_for_storyboard(
    *,
    topic: str,
    script_narration: str,
    scenes: list[dict[str, Any]],
    video_bible_data: dict[str, Any] | None,
    creative_direction_data: dict[str, Any] | None = None,
    voiceover_data: dict[str, Any] | None = None,
    previous_resolved_plan: dict[str, Any] | None = None,
    user_prompt: str | None = None,
    force_refresh: bool = False,
    strict_mode: bool = False,
    cancellation_check: Callable[[], None] | None = None,
    llm: BaseLLM | None = None,
    audio_catalog: AudioLibraryCatalog | None = None,
    allow_auto_discovery: bool = False,
    discovery_provider: AudioDiscoveryProvider | None = None,
    catalog_aware: bool | None = None,
    validated_checkpoint: dict[str, Any] | None = None,
    on_validated_plan: Callable[[dict[str, Any]], None] | None = None,
    recent_music_usage: dict[str, int] | None = None,
) -> AudioPlanningExecutionResult:
    """Single canonical AI audio planning + deterministic local asset resolution orchestrator.

    Used by BOTH:
    - Initial/revision storyboard generation (`strict_mode=False`, degraded Video Bible fallback
      on optional planner LLM/validation failure; never triggers visual storyboard retry).
    - Explicit `POST /videos/{id}/audio/plan/regenerate` (`strict_mode=True`, raises
      `PipelineError` on failure and preserves the previous valid audio plan).

    `StepExecutionSupersededError` raised by `cancellation_check` ALWAYS propagates loudly in
    both modes so cancelled, superseded, or lease-expired executions abort cleanly.
    """
    if cancellation_check is not None:
        cancellation_check()

    use_catalog_aware = settings.audio_catalog_aware_planning_enabled if catalog_aware is None else bool(catalog_aware)
    prompt_text, prompt_version = build_audio_plan_prompt(
        topic=topic,
        script_narration=script_narration,
        scenes=scenes,
        video_bible_data=video_bible_data,
        creative_direction_data=creative_direction_data,
        voiceover_data=voiceover_data,
        user_prompt=user_prompt,
        available_sounds=None if use_catalog_aware else get_available_sound_lines(audio_catalog),
        catalog_aware=use_catalog_aware,
        audio_catalog=audio_catalog,
    )

    active_llm = llm or get_llm("storyboard")
    vb_audio_dir = video_bible_data.get("audio_direction") if isinstance(video_bible_data, dict) else None

    total_in_tokens = 0
    total_out_tokens = 0
    total_think_tokens: int | None = None
    total_latency = 0.0
    attempts = 0

    effective_intentions: list[AudioIntention] = []
    unmatched_sound_opportunities: list[UnmatchedSoundOpportunity] = []
    global_constraints: list[str] = []
    final_music_decision: AudioMusicDecision = "use_video_bible_music"
    final_sound_design_decision: AudioSoundDesignDecision = "planned_cues"
    validation_errors: list[str] = []

    current_prompt = prompt_text
    checkpoint_reused = False
    generation_requests = 0
    for attempt_idx in (1, 2):
        if cancellation_check is not None:
            cancellation_check()

        use_checkpoint = bool(validated_checkpoint is not None and attempt_idx == 1)
        attempts = 0 if use_checkpoint else generation_requests + 1
        try:
            if use_checkpoint:
                class _CachedResult:
                    output = AudioPlanningLLMOutput.model_validate(validated_checkpoint)
                    input_tokens = output_tokens = thinking_tokens = 0
                    latency_seconds = 0.0
                llm_res = _CachedResult()
                checkpoint_reused = True
            else:
                generation_requests += 1
                llm_res = active_llm.generate_structured(
                    prompt=current_prompt,
                    response_model=AudioPlanningLLMOutput,
                    task="storyboard",
                )
        except StepExecutionSupersededError:
            raise
        except LLMError as exc:
            if strict_mode:
                raise PipelineError(f"AI audio planning LLM failed (attempt {attempt_idx}): {exc}") from exc
            return _build_degraded_fallback_result(
                reason=f"LLM provider error on attempt {attempt_idx}: {exc}",
                vb_audio_dir=vb_audio_dir,
                scenes=scenes,
                script_narration=script_narration,
                previous_resolved_plan=previous_resolved_plan,
                force_refresh=force_refresh,
                audio_catalog=audio_catalog,
                prompt_version=prompt_version,
                provider=active_llm.provider_name,
                model=active_llm.model,
                attempts=attempts,
                input_tokens=total_in_tokens,
                output_tokens=total_out_tokens,
                reasoning_tokens=total_think_tokens,
                latency_seconds=total_latency,
                generation_requests=generation_requests,
                allow_auto_discovery=allow_auto_discovery,
                catalog_aware=use_catalog_aware,
                cancellation_check=cancellation_check,
                discovery_provider=discovery_provider,
                recent_music_usage=recent_music_usage,
            )
        except Exception as exc:
            if strict_mode:
                raise PipelineError(f"Unexpected AI audio planning error (attempt {attempt_idx}): {exc}") from exc
            return _build_degraded_fallback_result(
                reason=f"Unexpected planner error on attempt {attempt_idx}: {exc}",
                vb_audio_dir=vb_audio_dir,
                scenes=scenes,
                script_narration=script_narration,
                previous_resolved_plan=previous_resolved_plan,
                force_refresh=force_refresh,
                audio_catalog=audio_catalog,
                prompt_version=prompt_version,
                provider=active_llm.provider_name,
                model=active_llm.model,
                attempts=attempts,
                input_tokens=total_in_tokens,
                output_tokens=total_out_tokens,
                reasoning_tokens=total_think_tokens,
                latency_seconds=total_latency,
                generation_requests=generation_requests,
                allow_auto_discovery=allow_auto_discovery,
                catalog_aware=use_catalog_aware,
                cancellation_check=cancellation_check,
                discovery_provider=discovery_provider,
                recent_music_usage=recent_music_usage,
            )

        total_in_tokens += llm_res.input_tokens or 0
        total_out_tokens += llm_res.output_tokens or 0
        if llm_res.thinking_tokens is not None:
            total_think_tokens = (total_think_tokens or 0) + llm_res.thinking_tokens
        total_latency += float(llm_res.latency_seconds or 0.0)

        out_obj = llm_res.output
        explicit_sd_set = False
        if isinstance(out_obj, AudioPlanningLLMOutput):
            raw_intentions = list(out_obj.audio_intentions or [])
            unmatched_sound_opportunities = list(out_obj.unmatched_sound_opportunities or [])
            final_music_decision = out_obj.music_decision
            final_sound_design_decision = out_obj.sound_design_decision
            explicit_sd_set = "sound_design_decision" in out_obj.model_fields_set
        elif isinstance(out_obj, dict):
            explicit_sd_set = "sound_design_decision" in out_obj
            parsed = AudioPlanningLLMOutput.model_validate(out_obj)
            raw_intentions = list(parsed.audio_intentions or [])
            unmatched_sound_opportunities = list(parsed.unmatched_sound_opportunities or [])
            final_music_decision = parsed.music_decision
            final_sound_design_decision = parsed.sound_design_decision
        else:
            raw_intentions = []
            unmatched_sound_opportunities = []
            final_music_decision = "use_video_bible_music"
            final_sound_design_decision = "music_only"

        # MockLLM returns a generic dummy AudioIntention with invalid beat/scene -> normalize cleanly
        if active_llm.provider_name == "mock":
            if raw_intentions:
                cand_eff, _ = build_effective_audio_intentions(
                    storyboard_intentions=raw_intentions,
                    video_bible_audio_direction=vb_audio_dir,
                    allow_video_bible_music_promotion=True,
                )
                if validate_audio_intentions(cand_eff, scenes=scenes, script_narration=script_narration):
                    raw_intentions = []
            if not raw_intentions:
                final_sound_design_decision = (
                    "music_only"
                    if (isinstance(vb_audio_dir, dict) and vb_audio_dir.get("use_background_music") and vb_audio_dir.get("music_cues"))
                    else "intentional_silence"
                )
                if final_sound_design_decision == "intentional_silence":
                    final_music_decision = "omit_music"
                explicit_sd_set = False

        # Infer `custom_music` cleanly if caller returned explicit music intention(s) without changing default field
        if (
            final_music_decision == "use_video_bible_music"
            and any(it.asset_type == "music" and it.playback.behavior != "silence" for it in raw_intentions)
        ):
            final_music_decision = "custom_music"

        # Infer `intentional_silence` cleanly when every explicit intention is behavior='silence'
        if raw_intentions and all(it.playback.behavior == "silence" for it in raw_intentions):
            final_sound_design_decision = "intentional_silence"
            final_music_decision = "omit_music"

        decision_errors = _validate_planner_decisions(
            music_decision=final_music_decision,
            sound_design_decision=final_sound_design_decision,
            raw_intentions=raw_intentions,
            explicit_sound_design_set=explicit_sd_set,
            vb_audio_dir=vb_audio_dir,
        )

        allow_vb_music = (
            final_music_decision == "use_video_bible_music"
            and final_sound_design_decision != "intentional_silence"
        )
        effective_intentions, global_constraints = build_effective_audio_intentions(
            storyboard_intentions=raw_intentions,
            video_bible_audio_direction=vb_audio_dir,
            allow_video_bible_music_promotion=allow_vb_music,
        )
        anchor_errors = validate_audio_intentions(
            effective_intentions,
            scenes=scenes,
            script_narration=script_narration,
        )
        opportunity_intentions = [
            AudioIntention(
                intention_id=f"unmatched_{op.opportunity_id}",
                asset_type=op.asset_type,
                description=op.description,
                narrative_purpose=op.narrative_purpose,
                sound_role=op.sound_role,
                anchor=op.anchor,
            )
            for op in unmatched_sound_opportunities
        ]
        opportunity_anchor_errors = validate_audio_intentions(
            opportunity_intentions,
            scenes=scenes,
            script_narration=script_narration,
        )
        validation_errors = decision_errors + anchor_errors + opportunity_anchor_errors
        if not validation_errors:
            if on_validated_plan is not None and not checkpoint_reused:
                on_validated_plan({
                    "music_decision": final_music_decision,
                    "sound_design_decision": final_sound_design_decision,
                    "audio_intentions": [it.model_dump(mode="json") for it in raw_intentions],
                    "unmatched_sound_opportunities": [op.model_dump(mode="json") for op in unmatched_sound_opportunities],
                    "generation": {
                        "attempts": attempts,
                        "input_tokens": total_in_tokens,
                        "output_tokens": total_out_tokens,
                        "reasoning_tokens": total_think_tokens,
                        "latency_seconds": round(total_latency, 4),
                        "provider": active_llm.provider_name,
                        "model": active_llm.model,
                    },
                })
            break

        if use_checkpoint:
            # A compatible hash with a semantically invalid payload is a cache miss.
            # The next bounded iteration regenerates it instead of treating cache data
            # as a schema/quality correction attempt.
            checkpoint_reused = False
            current_prompt = prompt_text
            continue

        if attempt_idx == 1:
            current_prompt = (
                f"{prompt_text}\n\n"
                "[IMPORTANT VALIDATION FEEDBACK: Your previous audio plan failed validation:\n"
                + "\n".join(f"- {err}" for err in validation_errors)
                + "\nPlease regenerate ONLY `AudioPlanningLLMOutput` (`music_decision`, "
                "`sound_design_decision`, `audio_intentions`, `unmatched_sound_opportunities`) fixing every validation error above, "
                "using ONLY valid existing scene indices, beat IDs, and verbatim narration phrases.]"
            )

    if validation_errors:
        err_summary = "; ".join(validation_errors)
        if strict_mode:
            raise PipelineError(
                f"AI audio planning produced invalid audio intention(s) after retry: {err_summary}"
            )
        return _build_degraded_fallback_result(
            reason=f"Validation failed after {attempts} attempts: {err_summary}",
            vb_audio_dir=vb_audio_dir,
            scenes=scenes,
            script_narration=script_narration,
            previous_resolved_plan=previous_resolved_plan,
            force_refresh=force_refresh,
            audio_catalog=audio_catalog,
            prompt_version=prompt_version,
            provider=active_llm.provider_name,
            model=active_llm.model,
            attempts=attempts,
            input_tokens=total_in_tokens,
            output_tokens=total_out_tokens,
            reasoning_tokens=total_think_tokens,
            latency_seconds=total_latency,
            generation_requests=generation_requests,
            allow_auto_discovery=allow_auto_discovery,
            catalog_aware=use_catalog_aware,
            cancellation_check=cancellation_check,
            discovery_provider=discovery_provider,
            recent_music_usage=recent_music_usage,
        )

    if cancellation_check is not None:
        cancellation_check()

    # Deterministic local-first asset resolution (automatic discovery strictly gated on worker authorization)
    explicit_silence_flag = final_sound_design_decision == "intentional_silence"
    resolver, cfg_warnings = _build_authorized_resolver(
        audio_catalog=audio_catalog,
        allow_auto_discovery=allow_auto_discovery,
        cancellation_check=cancellation_check,
        discovery_provider=discovery_provider,
        recent_music_usage=recent_music_usage,
    )
    resolved_plan = resolver.resolve_plan(
        intentions=effective_intentions,
        global_constraints=global_constraints,
        previous_plan=None if force_refresh else previous_resolved_plan,
        force_refresh=force_refresh,
        intentional_silence=explicit_silence_flag,
        cancellation_check=cancellation_check,
    )

    is_intentional_silence = bool(resolved_plan.intentional_silence)

    if is_intentional_silence:
        outcome: AudioPlanOutcome = "intentional_silence"
    elif final_sound_design_decision == "music_only":
        outcome = "music_only"
    else:
        outcome = "planned"

    return AudioPlanningExecutionResult(
        effective_intentions=effective_intentions,
        resolved_plan=resolved_plan,
        outcome=outcome,
        music_decision=final_music_decision,
        sound_design_decision=final_sound_design_decision,
        prompt_version=prompt_version,
        provider=active_llm.provider_name,
        model=active_llm.model,
        attempts=attempts,
        input_tokens=total_in_tokens,
        output_tokens=total_out_tokens,
        reasoning_tokens=total_think_tokens,
        latency_seconds=round(total_latency, 4),
        unmatched_sound_opportunities=unmatched_sound_opportunities,
        catalog_aware=use_catalog_aware,
        fallback_reason=None,
        warnings=cfg_warnings + list(resolved_plan.warnings),
        checkpoint_reused=checkpoint_reused,
        generation_requests=generation_requests,
    )


def generate_audio_plan_only(
    *,
    video: Video,
    prev: dict[str, Any],
    step: VideoStep,
    pending_request: dict[str, Any],
    llm: BaseLLM | None = None,
    audio_catalog: AudioLibraryCatalog | None = None,
    discovery_provider: AudioDiscoveryProvider | None = None,
) -> dict[str, Any]:
    """Execute explicit AI audio-only planning regeneration while keeping visual storyboard immutable.

    Delegates to canonical `plan_and_resolve_audio_for_storyboard(..., strict_mode=True)` so
    failures raise `PipelineError` cleanly and preserve the previous valid audio plan.
    """
    if not isinstance(step.output, dict):
        raise PipelineError("Cannot regenerate audio plan: existing storyboard output is missing.")

    existing_output = copy.deepcopy(step.output)
    existing_output.pop("_pending_audio_plan_regeneration", None)

    sb_existing = (
        existing_output.get("storyboard")
        if isinstance(existing_output.get("storyboard"), dict)
        else existing_output
    )
    existing_scenes = sb_existing.get("scenes") if isinstance(sb_existing, dict) else None
    if not isinstance(existing_scenes, list) or not existing_scenes:
        raise PipelineError("Cannot regenerate audio plan: existing storyboard has no scenes.")

    def _step_out(name: str) -> dict[str, Any] | None:
        if isinstance(prev, dict) and isinstance(prev.get(name), dict):
            return prev[name]
        if name in ("script", "creative_direction"):
            from app.steps.creative import creative_components_from_steps

            script_data, direction_data = creative_components_from_steps(
                getattr(video, "steps", None)
            )
            if name == "script" and script_data:
                return {"script": script_data}
            if name == "creative_direction" and direction_data:
                return {"creative_direction": direction_data}
        st = next((s for s in (getattr(video, "steps", None) or []) if s.name == name), None)
        return st.output if (st is not None and isinstance(st.output, dict)) else None

    script_out = _step_out("script") or {}
    script_inner = script_out.get("script") if isinstance(script_out.get("script"), dict) else script_out
    script_narration = str(script_inner.get("narration") or "").strip()
    if not script_narration:
        script_narration = " ".join(
            str(s.get("narration") or "").strip() for s in existing_scenes if isinstance(s, dict)
        ).strip()
    if not script_narration:
        raise PipelineError("Cannot regenerate audio plan: script narration is empty.")

    vb_out = _step_out("video_bible")
    vb_data = (
        vb_out.get("video_bible")
        if isinstance(vb_out, dict) and isinstance(vb_out.get("video_bible"), dict)
        else (vb_out if isinstance(vb_out, dict) else None)
    )
    cd_out = _step_out("creative_direction")
    cd_data = (
        cd_out.get("creative_direction")
        if isinstance(cd_out, dict) and isinstance(cd_out.get("creative_direction"), dict)
        else (cd_out if isinstance(cd_out, dict) else None)
    )
    vo_out = _step_out("voiceover")

    user_prompt = pending_request.get("prompt")
    force_refresh = bool(pending_request.get("force_refresh", False))
    change_summary = pending_request.get("change_summary")

    current_audio_dir_hash = compute_audio_direction_hash(vb_out)
    current_visual_ctx_hash = compute_storyboard_visual_context_hash(existing_output, script_out)
    from app.styles.registry import canonical_snapshot_hash

    initial_style_id = getattr(video, "visual_style_id", None)
    initial_snapshot_hash = canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None))

    prev_resolved_plan = (
        sb_existing.get("resolved_audio_plan")
        if isinstance(sb_existing, dict)
        else None
    )

    has_worker_lease = bool(getattr(step, "_job_id", None) and getattr(step, "_lease_token", None))
    plan_res = plan_and_resolve_audio_for_storyboard(
        topic=str(getattr(video, "topic", "") or ""),
        script_narration=script_narration,
        scenes=existing_scenes,
        video_bible_data=vb_data,
        creative_direction_data=cd_data,
        voiceover_data=vo_out,
        previous_resolved_plan=prev_resolved_plan,
        user_prompt=user_prompt,
        force_refresh=force_refresh,
        strict_mode=True,
        cancellation_check=lambda: check_step_execution_active(
            video=video,
            step=step,
            initial_style_id=initial_style_id,
            initial_snapshot_hash=initial_snapshot_hash,
        ),
        llm=llm,
        audio_catalog=audio_catalog,
        allow_auto_discovery=has_worker_lease,
        discovery_provider=discovery_provider,
        recent_music_usage=load_recent_music_usage(video),
    )

    # Mutate only audio-planning fields on a deep copy; all visual fields remain identical.
    merged_output = copy.deepcopy(existing_output)
    merged_sb = (
        merged_output.get("storyboard")
        if isinstance(merged_output.get("storyboard"), dict)
        else merged_output
    )
    merged_sb["audio_intentions"] = [it.model_dump(mode="json") for it in plan_res.effective_intentions]
    merged_sb["resolved_audio_plan"] = plan_res.resolved_plan.model_dump(mode="json")
    merged_sb["unmatched_sound_opportunities"] = [
        opportunity.model_dump(mode="json") for opportunity in plan_res.unmatched_sound_opportunities
    ]
    if isinstance(vb_data, dict):
        merged_sb["video_bible"] = copy.deepcopy(vb_data)

    audio_plan_identity_hash = compute_audio_plan_identity_hash(merged_output)

    prev_meta = dict(merged_output.get("meta")) if isinstance(merged_output.get("meta"), dict) else {}
    prev_meta.update(
        {
            "audio_plan_only": True,
            "audio_plan_source": "ai_planner",
            "audio_direction_stale": False,
            "audio_direction_hash": current_audio_dir_hash,
            "storyboard_visual_context_hash": current_visual_ctx_hash,
            "audio_plan_identity_hash": audio_plan_identity_hash,
            "audio_plan_outcome": plan_res.outcome,
            "audio_plan_catalog_aware": plan_res.catalog_aware,
            "audio_plan_music_decision": plan_res.music_decision,
            "audio_plan_sound_design_decision": plan_res.sound_design_decision,
            "audio_plan_fallback_reason": plan_res.fallback_reason,
            "audio_plan_prompt_version": plan_res.prompt_version,
            "audio_plan_provider": plan_res.provider,
            "audio_plan_model": plan_res.model,
            "audio_plan_input_tokens": plan_res.input_tokens,
            "audio_plan_output_tokens": plan_res.output_tokens,
            "audio_plan_reasoning_tokens": plan_res.reasoning_tokens,
            "audio_plan_latency_seconds": plan_res.latency_seconds,
            "audio_plan_attempts": plan_res.attempts,
            "audio_plan_force_refresh": force_refresh,
            "audio_plan_change_summary": change_summary,
        }
    )
    merged_output["meta"] = prev_meta

    prev_warnings = [w for w in (merged_output.get("warnings") or []) if not str(w).startswith("[AudioPlan]")]
    merged_output["warnings"] = prev_warnings + list(plan_res.warnings)
    return merged_output
