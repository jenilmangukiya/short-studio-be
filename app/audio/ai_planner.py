"""Dedicated AI Audio-Only Planning Regeneration for Shorts Studio (Phase 3F.1).

Generates ONLY canonical `AudioIntention` entries using the existing LLM infrastructure,
Video Bible `audio_direction`, script narration, visual storyboard context, and optional
authoritative voiceover timing metadata — without ever regenerating or modifying script,
scenes, visual beats, image prompts, generated images, motion plans, narration WAV,
word alignment, or subtitle styling.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.audio.catalog import AudioLibraryCatalog
from app.audio.planning import (
    AudioIntention,
    build_effective_audio_intentions,
    validate_audio_intentions,
)
from app.audio.remux import compute_audio_plan_identity_hash
from app.audio.resolver import AudioResolver
from app.exceptions import PipelineError
from app.llm import BaseLLM, LLMError, get_llm
from app.models import Video, VideoStep

AUDIO_PLAN_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "audio_plan.md"


class AudioPlanningLLMOutput(BaseModel):
    """Focused structured LLM response containing ONLY canonical audio intentions."""

    model_config = ConfigDict(extra="ignore")

    audio_intentions: list[AudioIntention] = Field(
        default_factory=list,
        description=(
            "Canonical creative audio intentions for this storyboard. "
            "An empty list [] is valid for intentional restraint or silence."
        ),
    )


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


def load_audio_plan_prompt_template(path: Path = AUDIO_PLAN_PROMPT_PATH) -> tuple[str, str]:
    """Load `app/prompts/audio_plan.md` and return (content, version_with_hash)."""
    if not path.exists():
        raise FileNotFoundError(f"Audio planning prompt template not found at {path}")
    content = path.read_text(encoding="utf-8")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]
    first_line = content.splitlines()[0].strip() if content.splitlines() else ""
    label = "audio-plan-v1"
    if first_line.lower().startswith("version:"):
        label = first_line.split(":", 1)[1].strip()
    return content, f"{label}:{digest}"


def build_audio_plan_prompt(
    *,
    topic: str,
    script_narration: str,
    scenes: list[dict[str, Any]],
    video_bible_data: dict[str, Any] | None,
    creative_direction_data: dict[str, Any] | None,
    voiceover_data: dict[str, Any] | None,
    user_prompt: str | None = None,
) -> tuple[str, str]:
    """Assemble a concise, catalog-free prompt for regenerating ONLY audio intentions."""
    template, prompt_version = load_audio_plan_prompt_template()
    parts: list[str] = [template, "\n---\n## Current Video Context"]
    parts.append(f"- **Topic**: {topic or 'Untitled Video'}")

    if isinstance(creative_direction_data, dict) and creative_direction_data:
        parts.append("\n### Narrative Context (Creative Direction)")
        for key, label in (
            ("tone", "Tone"),
            ("central_thesis", "Central Thesis"),
            ("storytelling_angle", "Storytelling Angle"),
            ("narrative_arc", "Narrative Arc"),
        ):
            val = creative_direction_data.get(key)
            if val:
                parts.append(f"- **{label}**: {val}")

    if isinstance(video_bible_data, dict) and video_bible_data:
        audio_dir = video_bible_data.get("audio_direction")
        if isinstance(audio_dir, dict) and audio_dir:
            parts.append("\n### Authoritative Video Bible Audio Direction")
            parts.append("```json\n" + json.dumps(audio_dir, indent=2, sort_keys=True) + "\n```")

        # Compact entity & environment context (no image prompts!)
        entities = video_bible_data.get("entities") if isinstance(video_bible_data.get("entities"), dict) else video_bible_data
        envs = entities.get("environments") or []
        objs = entities.get("objects") or entities.get("objects_and_props") or []
        chars = entities.get("characters") or []
        if envs or objs or chars:
            parts.append("\n### Setting & Entities Context")
            if envs:
                env_lines = [
                    f"  - {e.get('name') or e.get('id')}: {e.get('spatial_layout') or e.get('description') or ''}"
                    for e in envs
                    if isinstance(e, dict)
                ]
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

    # Authoritative voiceover pacing summary (read-only context; never ask LLM to output timestamps)
    vo_by_scene: dict[int, dict[str, Any]] = {}
    if isinstance(voiceover_data, dict):
        vo_inner = voiceover_data.get("voiceover") if isinstance(voiceover_data.get("voiceover"), dict) else voiceover_data
        vo_items = vo_inner.get("items") if isinstance(vo_inner, dict) else []
        for it in vo_items or []:
            if isinstance(it, dict) and it.get("index") is not None:
                vo_by_scene[int(it["index"])] = it
        total_dur = vo_inner.get("total_duration_seconds") or voiceover_data.get("duration_seconds")
        if total_dur:
            parts.append(f"\n### Authoritative Voiceover Duration (Read-Only Pacing Context)\n- Total narration duration: {round(float(total_dur), 2)}s (use symbolic anchors only, never output raw timestamps).")

    parts.append(f"\n### Complete Verbatim Script Narration\n{script_narration.strip()}")

    parts.append("\n### Existing Visual Storyboard (Read-Only — Do NOT Modify)")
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
            b_desc = b.get("visual_description") or b.get("visual_purpose") or ""
            b_intent = b.get("visual_intent") or ""
            parts.append(f"  - Beat `{b_id}` ({b_intent}): \"{b_nar}\" — {b_desc[:180]}")

    if user_prompt and user_prompt.strip():
        parts.append(f"\n### User Audio Direction Guidance\n{user_prompt.strip()}")

    parts.append("\nReturn ONLY JSON matching `AudioPlanningLLMOutput` (`audio_intentions`).")
    return "\n".join(parts), prompt_version


def generate_audio_plan_only(
    *,
    video: Video,
    prev: dict[str, Any],
    step: VideoStep,
    pending_request: dict[str, Any],
    llm: BaseLLM | None = None,
    audio_catalog: AudioLibraryCatalog | None = None,
) -> dict[str, Any]:
    """Execute AI audio-only planning regeneration while keeping all visual storyboard data immutable.

    Uses bounded validation + 1 retry (max 2 LLM attempts). Raises PipelineError on invalid
    or failed generation so the caller/queue worker preserves the previous storyboard safely.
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

    # Resolve upstream read-only context from prev or video.steps
    def _step_out(name: str) -> dict[str, Any] | None:
        if isinstance(prev, dict) and isinstance(prev.get(name), dict):
            return prev[name]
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

    prompt_text, prompt_version = build_audio_plan_prompt(
        topic=str(getattr(video, "topic", "") or ""),
        script_narration=script_narration,
        scenes=existing_scenes,
        video_bible_data=vb_data,
        creative_direction_data=cd_data,
        voiceover_data=vo_out,
        user_prompt=user_prompt,
    )

    active_llm = llm or get_llm("storyboard")

    vb_audio_dir = vb_data.get("audio_direction") if isinstance(vb_data, dict) else None

    total_in_tokens = 0
    total_out_tokens = 0
    total_think_tokens: int | None = None
    total_latency = 0.0
    attempts = 0
    effective_intentions: list[AudioIntention] = []
    global_constraints: list[str] = []
    validation_errors: list[str] = []

    current_prompt = prompt_text
    for attempt_idx in (1, 2):
        attempts = attempt_idx
        try:
            llm_res = active_llm.generate_structured(
                prompt=current_prompt,
                response_model=AudioPlanningLLMOutput,
                task="storyboard",
            )
        except LLMError as exc:
            raise PipelineError(f"AI audio planning LLM failed (attempt {attempt_idx}): {exc}") from exc

        total_in_tokens += llm_res.input_tokens or 0
        total_out_tokens += llm_res.output_tokens or 0
        if llm_res.thinking_tokens is not None:
            total_think_tokens = (total_think_tokens or 0) + llm_res.thinking_tokens
        total_latency += float(llm_res.latency_seconds or 0.0)

        out_obj = llm_res.output
        if isinstance(out_obj, AudioPlanningLLMOutput):
            raw_intentions = list(out_obj.audio_intentions or [])
        elif isinstance(out_obj, dict):
            parsed = AudioPlanningLLMOutput.model_validate(out_obj)
            raw_intentions = list(parsed.audio_intentions or [])
        else:
            raw_intentions = []

        # MockLLM returns a generic dummy AudioIntention with invalid beat/scene -> normalize cleanly
        if active_llm.provider_name == "mock" and raw_intentions:
            # Keep deterministic valid mock intention only if valid; otherwise fallback cleanly to []
            cand_eff, cand_cons = build_effective_audio_intentions(
                storyboard_intentions=raw_intentions,
                video_bible_audio_direction=vb_audio_dir,
            )
            if validate_audio_intentions(cand_eff, scenes=existing_scenes, script_narration=script_narration):
                raw_intentions = []

        effective_intentions, global_constraints = build_effective_audio_intentions(
            storyboard_intentions=raw_intentions,
            video_bible_audio_direction=vb_audio_dir,
        )
        validation_errors = validate_audio_intentions(
            effective_intentions,
            scenes=existing_scenes,
            script_narration=script_narration,
        )
        if not validation_errors:
            break

        if attempt_idx == 1:
            current_prompt = (
                f"{prompt_text}\n\n"
                "[IMPORTANT VALIDATION FEEDBACK: Your previous audio_intentions failed validation:\n"
                + "\n".join(f"- {err}" for err in validation_errors)
                + "\nPlease regenerate ONLY `audio_intentions` fixing every validation error above, "
                "using ONLY valid existing scene indices, beat IDs, and verbatim narration phrases. "
                "An empty list `[]` is valid.]"
            )

    if validation_errors:
        raise PipelineError(
            "AI audio planning produced invalid audio intention(s) after retry: "
            + "; ".join(validation_errors)
        )

    # Resolve locally via canonical AudioResolver, deterministically reusing valid unchanged selections
    prev_resolved_plan = (
        sb_existing.get("resolved_audio_plan")
        if isinstance(sb_existing, dict)
        else None
    )
    resolver = AudioResolver(catalog=audio_catalog)
    resolved_plan = resolver.resolve_plan(
        intentions=effective_intentions,
        global_constraints=global_constraints,
        previous_plan=None if force_refresh else prev_resolved_plan,
        force_refresh=force_refresh,
    )

    # Mutate ONLY audio_intentions & resolved_audio_plan on a deep copy; ALL visual fields remain identical!
    merged_output = copy.deepcopy(existing_output)
    merged_sb = (
        merged_output.get("storyboard")
        if isinstance(merged_output.get("storyboard"), dict)
        else merged_output
    )
    merged_sb["audio_intentions"] = [it.model_dump(mode="json") for it in effective_intentions]
    merged_sb["resolved_audio_plan"] = resolved_plan.model_dump(mode="json")
    if isinstance(vb_data, dict):
        merged_sb["video_bible"] = copy.deepcopy(vb_data)

    audio_plan_identity_hash = compute_audio_plan_identity_hash(merged_output)

    prev_meta = dict(merged_output.get("meta")) if isinstance(merged_output.get("meta"), dict) else {}
    prev_meta.update(
        {
            "audio_plan_only": True,
            "audio_direction_stale": False,
            "audio_direction_hash": current_audio_dir_hash,
            "storyboard_visual_context_hash": current_visual_ctx_hash,
            "audio_plan_identity_hash": audio_plan_identity_hash,
            "audio_plan_prompt_version": prompt_version,
            "audio_plan_provider": active_llm.provider_name,
            "audio_plan_model": active_llm.model,
            "audio_plan_input_tokens": total_in_tokens,
            "audio_plan_output_tokens": total_out_tokens,
            "audio_plan_reasoning_tokens": total_think_tokens,
            "audio_plan_latency_seconds": round(total_latency, 4),
            "audio_plan_attempts": attempts,
            "audio_plan_force_refresh": force_refresh,
            "audio_plan_change_summary": change_summary,
        }
    )
    merged_output["meta"] = prev_meta

    prev_warnings = [w for w in (merged_output.get("warnings") or []) if not str(w).startswith("[AudioPlan]")]
    merged_output["warnings"] = prev_warnings + list(resolved_plan.warnings)
    return merged_output

