"""Two-pass Creative generation: narration first, metadata second."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.llm import get_llm
from app.llm.base import BaseLLM
from app.schemas import CreativeDirectionOutput
from app.styles.registry import LEGACY_DEFAULT_PRESET, get_style_by_id
from app.steps.creative_direction import validate_creative_direction
from app.steps.duration import MAX_ALLOWED_DURATION_SECONDS, MIN_ALLOWED_DURATION_SECONDS
from app.steps.script import (
    ScriptOutput,
    calculate_target_word_count_range,
    check_objective_technical_failures,
    estimate_spoken_duration_seconds,
    normalize_for_comparison,
    recommended_duration_warning,
    resolve_requested_duration,
    validate_script_soft_checks,
)

PROMPT_FILE_PATH = Path(__file__).resolve().parent.parent / "prompts" / "unified_creative.md"
STORYTELLING_REFERENCES_PATH = PROMPT_FILE_PATH.with_name("creative_v4_references.md")
WRITER_PROMPT_PATH = PROMPT_FILE_PATH.with_name("creative_writer_v2.md")
WRITER_REFERENCES_PATH = WRITER_PROMPT_PATH.with_name("creative_writer_v2_references.md")
METADATA_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "creative_metadata_v1.md"


class CreativeGenerationError(ValueError):
    """Raised when one generated creative package violates a production contract."""


class CreativeGenerationResponse(BaseModel):
    """Legacy combined schema retained for compatibility with old responses."""

    script: ScriptOutput
    creative_direction: CreativeDirectionOutput


class CreativeMetadataResponse(BaseModel):
    """Metadata for completed narration. The schema cannot return narration."""

    model_config = ConfigDict(extra="forbid")

    title: str
    hook: str
    claims_to_verify: list[str] = Field(default_factory=list)
    creative_direction: CreativeDirectionOutput


class CreativePackage(BaseModel):
    """Validated unified result with one warning list and one generation record."""

    script: ScriptOutput
    creative_direction: CreativeDirectionOutput
    warnings: list[str] = Field(default_factory=list)
    meta: dict[str, Any]

    def downstream_inputs(self) -> dict[str, dict[str, Any]]:
        """Project the package into the established downstream input shapes."""
        shared_meta = dict(self.meta)
        return {
            "script": {"script": self.script.model_dump(), "meta": dict(shared_meta)},
            "creative_direction": {
                "creative_direction": self.creative_direction.model_dump(),
                "meta": dict(shared_meta),
            },
        }


def project_pipeline_outputs(step_outputs: dict[str, Any]) -> dict[str, Any]:
    """Expose unified package parts under established downstream step keys.

    Legacy keys win only when there is no unified package. New pipeline records
    contain no legacy creative rows, while this precedence protects old records.
    """
    projected = dict(step_outputs or {})
    raw = projected.get("creative")
    if not isinstance(raw, dict):
        return projected
    try:
        package = CreativePackage.model_validate(raw)
    except ValidationError as exc:
        raise CreativeGenerationError(f"Stored creative package is invalid: {exc}") from exc
    aliases = package.downstream_inputs()
    projected["script"] = aliases["script"]
    projected["creative_direction"] = aliases["creative_direction"]
    return projected


def creative_components_from_steps(steps: list[Any] | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read canonical or legacy persisted step rows without rewriting either."""
    by_name = {
        getattr(step, "name", ""): getattr(step, "output", None)
        for step in (steps or [])
    }
    canonical = by_name.get("creative")
    if isinstance(canonical, dict):
        try:
            package = CreativePackage.model_validate(canonical)
        except ValidationError as exc:
            raise CreativeGenerationError(f"Stored creative package is invalid: {exc}") from exc
        return package.script.model_dump(), package.creative_direction.model_dump()

    script_out = by_name.get("script")
    cd_out = by_name.get("creative_direction")
    script = script_out.get("script") if isinstance(script_out, dict) else None
    direction = cd_out.get("creative_direction") if isinstance(cd_out, dict) else None
    return (
        script if isinstance(script, dict) else None,
        direction if isinstance(direction, dict) else None,
    )


def validate_and_refresh_package(
    output: dict[str, Any], video: Any, *, mark_content_edited: bool = False
) -> dict[str, Any]:
    """Validate a package edit/rollback and recompute duration-derived fields."""
    try:
        package = CreativePackage.model_validate(output)
    except ValidationError as exc:
        raise CreativeGenerationError(f"Creative package is invalid: {exc}") from exc
    _validate_hook_consistency(package.script)

    channel = getattr(video, "channel", None)
    settings = getattr(channel, "settings", None) if channel else None
    speed = _voice_speed(settings)
    estimate = estimate_spoken_duration_seconds(package.script.narration, voice_speed=speed)
    mode = getattr(video, "duration_mode", "auto")
    target = getattr(video, "target_duration", None)
    if mode == "manual":
        if target is None or not MIN_ALLOWED_DURATION_SECONDS <= int(target) <= MAX_ALLOWED_DURATION_SECONDS:
            raise CreativeGenerationError("Manual duration must be between 30 and 180 seconds.")
        resolved = int(target)
        duration_range = resolve_requested_duration(explicit_duration=resolved)
        word_range = calculate_target_word_count_range(duration_range, speaking_speed=speed)
        package.creative_direction.resolved_target_duration = resolved
    elif mode == "auto":
        if estimate < MIN_ALLOWED_DURATION_SECONDS:
            raise CreativeGenerationError(
                f"Estimated narration duration {estimate:.1f}s is below the supported 30-second minimum."
            )
        resolved = min(MAX_ALLOWED_DURATION_SECONDS, int(round(estimate)))
        duration_range = None
        word_range = calculate_target_word_count_range(
            (MIN_ALLOWED_DURATION_SECONDS, MAX_ALLOWED_DURATION_SECONDS), speaking_speed=speed
        )
        package.creative_direction.recommended_duration_seconds = resolved
        package.creative_direction.resolved_target_duration = resolved
        package.creative_direction.duration_rationale = (
            f"Resolved from the completed narration using the application spoken-duration estimator "
            f"at voice speed {speed:g} ({estimate:.1f} seconds)."
        )
    else:
        raise CreativeGenerationError("duration_mode must be 'auto' or 'manual'.")

    review_word_range = word_range
    review_duration_range = duration_range
    if estimate > MAX_ALLOWED_DURATION_SECONDS:
        review_word_range = calculate_target_word_count_range(
            (MIN_ALLOWED_DURATION_SECONDS, estimate), speaking_speed=speed
        )
        if duration_range is not None:
            review_duration_range = (duration_range[0], max(duration_range[1], estimate))
    failures = check_objective_technical_failures(
        package.script, target_word_range=review_word_range,
        target_duration_range=review_duration_range, voice_speed=speed,
    )
    if failures:
        raise CreativeGenerationError("Creative package failed technical validation: " + "; ".join(failures))

    warnings = validate_script_soft_checks(
        package.script, target_duration=review_duration_range, target_word_range=review_word_range, voice_speed=speed
    )
    duration_warning = recommended_duration_warning(estimate)
    if duration_warning:
        warnings.append(duration_warning)
    warnings.extend(validate_creative_direction(package.creative_direction, topic=getattr(video, "topic", "")))
    if not package.creative_direction.storytelling_angle.strip():
        warnings.append("Creative Direction has no storytelling angle for the completed narration.")
    if not package.creative_direction.tone.strip():
        warnings.append("Creative Direction has no tone for the completed narration.")

    package.warnings = warnings
    package.meta = {
        **package.meta,
        "duration_mode": mode,
        "target_duration_seconds": int(target) if mode == "manual" else None,
        "estimated_duration_seconds": estimate,
        "resolved_duration_seconds": resolved,
        "voice_speed": speed,
        "validation_status": "passed_with_warnings" if warnings else "passed",
    }
    if mark_content_edited:
        package.meta["content_edited"] = True
    return package.model_dump(mode="json")


def load_creative_prompt_template(path: Path = PROMPT_FILE_PATH) -> tuple[str, str]:
    """Load the unified template and hash its resolved shared references once."""
    if not path.exists():
        raise FileNotFoundError(f"Unified creative prompt template not found at {path}")
    template = path.read_text(encoding="utf-8")
    if template.count("{{STORYTELLING_REFERENCES}}") != 1:
        raise ValueError("Unified creative prompt must include the reference block exactly once")
    references = STORYTELLING_REFERENCES_PATH.read_text(encoding="utf-8").rstrip()
    resolved_template = template.replace("{{STORYTELLING_REFERENCES}}", references)
    digest = hashlib.sha256(resolved_template.encode("utf-8")).hexdigest()[:8]
    first_line = resolved_template.splitlines()[0].strip()
    version_label = first_line.partition(":")[2].strip() if first_line.lower().startswith("version:") else "creative-v1"
    return resolved_template, f"{version_label}:{digest}"


def _voice_speed(channel_settings: dict[str, Any] | None) -> float:
    try:
        speed = float((channel_settings or {}).get("voice_speed", 1.0))
    except (TypeError, ValueError):
        return 1.0
    return speed if speed > 0 else 1.0


def _project_context(
    topic: str,
    description: str | None,
    channel_name: str | None,
    channel_niche: str | None,
    channel_settings: dict[str, Any] | None,
    visual_style_id: str | None,
    visual_style_snapshot: dict[str, Any] | None,
) -> str:
    data: dict[str, Any] = {"topic": topic}
    if description:
        data["user_description_and_creative_notes"] = description
    if channel_name:
        data["channel_name"] = channel_name
    if channel_niche:
        data["channel_niche"] = channel_niche
    if channel_settings:
        for key in ("storytelling_preferences", "creative_preferences", "narrative_preferences"):
            if channel_settings.get(key):
                data["channel_storytelling_preferences"] = channel_settings[key]
                break
    medium = _selected_visual_medium(
        visual_style_id, visual_style_snapshot, channel_settings
    )
    if medium:
        data["selected_visual_medium"] = medium
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _selected_visual_medium(
    visual_style_id: str | None,
    visual_style_snapshot: dict[str, Any] | None,
    channel_settings: dict[str, Any] | None,
) -> str | None:
    """Expose only a short medium label, never persisted visual-production rules."""
    category = None
    if isinstance(visual_style_snapshot, dict):
        category = visual_style_snapshot.get("category")
    elif visual_style_snapshot is not None:
        category = getattr(visual_style_snapshot, "category", None)

    if not category and visual_style_id:
        try:
            category = get_style_by_id(visual_style_id).category
        except KeyError:
            # Preserve existing style validation in downstream stages; context assembly
            # must not serialize or reinterpret an invalid production configuration.
            category = None

    labels = {
        "illustrated_2d": "2D illustrated visuals",
        "3d_render": "3D rendered visuals",
        "photorealistic": "photorealistic visuals",
        "hybrid": "hybrid visual medium",
    }
    if category in labels:
        return labels[category]

    # Preserve the legacy channel visual fallback without serializing its detailed
    # instructions. If no such fallback exists, the established default is Clean 3D.
    has_legacy_visual_context = any(
        (channel_settings or {}).get(key)
        for key in ("visual_style", "style_prompt", "visual_direction")
    )
    if visual_style_id is None and visual_style_snapshot is None and not has_legacy_visual_context:
        return labels.get(LEGACY_DEFAULT_PRESET.category)
    return None


def build_creative_prompt(
    template: str,
    *,
    topic: str,
    description: str | None = None,
    channel_name: str | None = None,
    channel_niche: str | None = None,
    channel_settings: dict[str, Any] | None = None,
    visual_style_id: str | None = None,
    visual_style_snapshot: dict[str, Any] | None = None,
    duration_mode: str = "auto",
    target_duration: int | None = None,
    voice_speed: float = 1.0,
    previous_package: dict[str, Any] | None = None,
    revision_instruction: str | None = None,
) -> str:
    """Assemble one prompt; static references occur only in the resolved template."""
    if duration_mode == "manual":
        if target_duration is None or not MIN_ALLOWED_DURATION_SECONDS <= int(target_duration) <= MAX_ALLOWED_DURATION_SECONDS:
            raise CreativeGenerationError("Manual duration must be between 30 and 180 seconds.")
        duration_guidance = (
            f"Manual target: {int(target_duration)} seconds. Shape the narration for this target. "
            f"The existing duration validation tolerance applies. Voice speed: {voice_speed:g}."
        )
    elif duration_mode == "auto":
        if target_duration is not None:
            raise CreativeGenerationError("Automatic duration cannot include a manual target.")
        duration_guidance = (
            "Automatic duration: choose the natural length needed for a complete, engaging experience. "
            "Aim for at least 30 seconds; 180 seconds is the recommended maximum. If the complete story runs longer, preserve it and let the application report a warning. "
            f"Voice speed for the application's spoken-duration estimate: {voice_speed:g}. "
            "Do not pad or compress mechanically; the application resolves duration after generation."
        )
    else:
        raise CreativeGenerationError("duration_mode must be 'auto' or 'manual'.")

    prompt = template.replace(
        "{{PROJECT_CONTEXT}}",
        _project_context(
            topic, description, channel_name, channel_niche, channel_settings,
            visual_style_id, visual_style_snapshot,
        ),
    ).replace("{{DURATION_GUIDANCE}}", duration_guidance)
    if "{{PROJECT_CONTEXT}}" in prompt or "{{DURATION_GUIDANCE}}" in prompt:
        raise CreativeGenerationError("Unified creative prompt contains unresolved placeholders.")
    if previous_package:
        prompt += "\n\n## Previous Creative Package\n" + json.dumps(
            previous_package, ensure_ascii=False, indent=2, default=str
        )
    if revision_instruction and revision_instruction.strip():
        prompt += (
            "\n\n## User Revision Request\n"
            "Revise the complete package according to this request. Keep narration and creative guidance coherent; "
            "return the full package, not only changed fields.\n"
            + revision_instruction.strip()
        )
    return prompt


def _validate_hook_consistency(script: ScriptOutput) -> None:
    hook = normalize_for_comparison(script.hook or "").rstrip(".!? ")
    narration = normalize_for_comparison(script.narration or "")
    if not hook or not narration.startswith(hook):
        raise CreativeGenerationError("Narration must begin with the complete hook.")


def build_writer_prompt(*, topic: str, description: str | None = None,
                        channel_name: str | None = None, channel_niche: str | None = None,
                        channel_settings: dict[str, Any] | None = None,
                        visual_style_id: str | None = None,
                        visual_style_snapshot: dict[str, Any] | None = None,
                        duration_mode: str = "auto", target_duration: int | None = None,
                        voice_speed: float = 1.0,
                        previous_narration: str | None = None,
                        revision_instruction: str | None = None) -> tuple[str, str]:
    """Load the standalone Writer prompt with the same allowlisted project context."""
    if not WRITER_PROMPT_PATH.exists():
        raise FileNotFoundError(f"Creative Writer prompt not found: {WRITER_PROMPT_PATH}")
    template = WRITER_PROMPT_PATH.read_text(encoding="utf-8")
    if template.count("{{STORYTELLING_REFERENCES}}") != 1:
        raise CreativeGenerationError("Creative Writer prompt must include the reference block exactly once.")
    references = WRITER_REFERENCES_PATH.read_text(encoding="utf-8").rstrip()
    if not references:
        raise CreativeGenerationError("Creative Writer references are empty.")
    template = template.replace("{{STORYTELLING_REFERENCES}}", references)
    if duration_mode == "auto":
        if target_duration is not None:
            raise CreativeGenerationError("Automatic duration cannot include a manual target.")
        duration = ("Natural length for a complete narration. Existing duration validation requires an estimated "
                    f"spoken duration of at least 30 seconds; 180 seconds is the recommended maximum. A longer complete story is allowed and will receive a warning. Voice speed: {voice_speed:g}.")
    elif duration_mode == "manual":
        if target_duration is None or not MIN_ALLOWED_DURATION_SECONDS <= int(target_duration) <= MAX_ALLOWED_DURATION_SECONDS:
            raise CreativeGenerationError("Manual duration must be between 30 and 180 seconds.")
        duration = (f"Shape narration for the manual target of {int(target_duration)} seconds, using existing "
                    f"duration validation tolerance. Voice speed: {voice_speed:g}.")
    else:
        raise CreativeGenerationError("duration_mode must be 'auto' or 'manual'.")
    context = _project_context(topic, description, channel_name, channel_niche, channel_settings,
                              visual_style_id, visual_style_snapshot)
    resolved = template.replace("{{PROJECT_CONTEXT}}", context).replace("{{DURATION_GUIDANCE}}", duration)
    if previous_narration:
        resolved += "\n\n## Previous narration to revise\n" + previous_narration
    if revision_instruction and revision_instruction.strip():
        resolved += "\n\n## User revision request\n" + revision_instruction.strip()
    if "{{" in resolved:
        raise CreativeGenerationError("Creative Writer prompt contains unresolved placeholders.")
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:8]
    return resolved, f"writer-v2:{digest}"


def build_metadata_prompt(*, topic: str, narration: str,
                          description: str | None = None, channel_name: str | None = None,
                          channel_niche: str | None = None,
                          channel_settings: dict[str, Any] | None = None,
                          visual_style_id: str | None = None,
                          visual_style_snapshot: dict[str, Any] | None = None,
                          previous_package: dict[str, Any] | None = None,
                          revision_instruction: str | None = None) -> str:
    """Build metadata-only request grounded in the finished Writer narration."""
    if not METADATA_PROMPT_PATH.exists():
        raise FileNotFoundError(f"Creative metadata prompt not found: {METADATA_PROMPT_PATH}")
    rules = METADATA_PROMPT_PATH.read_text(encoding="utf-8")
    context = _project_context(topic, description, channel_name, channel_niche, channel_settings,
                              visual_style_id, visual_style_snapshot)
    prompt = (f"{rules}\n\n## Project Context\n{context}\n\n## Finished Narration (immutable)\n"
              f"{narration}\n\nReturn only title, hook, claims_to_verify, and creative_direction. "
              "Do not return or rewrite the full narration. Copy its opening verbatim as the hook; that hook is the only narration excerpt to include.")
    if previous_package:
        prompt += "\n\n## Previous Package Context\n" + json.dumps(previous_package, ensure_ascii=False, indent=2)
    if revision_instruction and revision_instruction.strip():
        prompt += "\n\n## User Revision Request\n" + revision_instruction.strip()
    return prompt


def generate_creative_package(
    *, topic: str, description: str | None = None, channel_name: str | None = None,
    channel_niche: str | None = None, channel_settings: dict[str, Any] | None = None,
    visual_style_id: str | None = None, visual_style_snapshot: dict[str, Any] | None = None,
    duration_mode: str = "auto", target_duration: int | None = None,
    previous_package: dict[str, Any] | None = None,
    revision_instruction: str | None = None, llm: BaseLLM | None = None,
) -> CreativePackage:
    """Generate and validate narration before requesting metadata for that narration."""
    clean_topic = (topic or "").strip()
    if not clean_topic:
        raise CreativeGenerationError("A topic is required for creative generation.")
    speed = _voice_speed(channel_settings)
    writer_prompt, writer_version = build_writer_prompt(
        topic=clean_topic, description=description, channel_name=channel_name,
        channel_niche=channel_niche, channel_settings=channel_settings,
        visual_style_id=visual_style_id, visual_style_snapshot=visual_style_snapshot,
        duration_mode=duration_mode, target_duration=target_duration, voice_speed=speed,
        previous_narration=(previous_package or {}).get("script", {}).get("narration"),
        revision_instruction=revision_instruction,
    )
    active_llm = llm or get_llm(task="script")
    writer_result = active_llm.generate(prompt=writer_prompt, task="script")
    if not isinstance(writer_result.output, str) or not writer_result.output.strip():
        raise CreativeGenerationError("Writer returned empty or non-text narration.")
    narration = writer_result.output

    estimated_seconds = estimate_spoken_duration_seconds(narration, voice_speed=speed)
    if duration_mode == "auto":
        if estimated_seconds < MIN_ALLOWED_DURATION_SECONDS:
            raise CreativeGenerationError(
                f"Estimated narration duration {estimated_seconds:.1f}s is below the supported 30-second minimum."
            )
        resolved_duration = min(MAX_ALLOWED_DURATION_SECONDS, int(round(estimated_seconds)))
        target_duration_range = None
        target_word_range = calculate_target_word_count_range(
            (MIN_ALLOWED_DURATION_SECONDS, max(MAX_ALLOWED_DURATION_SECONDS, estimated_seconds)), speaking_speed=speed
        )
    else:
        assert target_duration is not None
        resolved_duration = int(target_duration)
        target_duration_range = resolve_requested_duration(explicit_duration=resolved_duration)
        target_word_range = calculate_target_word_count_range(target_duration_range, speaking_speed=speed)

    provisional = ScriptOutput(title=clean_topic, hook="", narration=narration, claims_to_verify=[])
    hard_failures = check_objective_technical_failures(
        provisional, target_word_range=target_word_range,
        target_duration_range=target_duration_range, voice_speed=speed,
    )
    if hard_failures:
        raise CreativeGenerationError("Writer narration failed technical validation: " + "; ".join(hard_failures))

    metadata_version = hashlib.sha256(METADATA_PROMPT_PATH.read_bytes()).hexdigest()[:8]
    metadata_prompt = build_metadata_prompt(
        topic=clean_topic, narration=narration, description=description,
        channel_name=channel_name, channel_niche=channel_niche, channel_settings=channel_settings,
        visual_style_id=visual_style_id, visual_style_snapshot=visual_style_snapshot,
    )
    # Do not catch/relabel provider failures here: worker classification controls retry policy.
    # A retryable failure restarts this handler and may repeat the already completed Writer call.
    metadata_result = active_llm.generate_structured_once(
        prompt=metadata_prompt, response_model=CreativeMetadataResponse, task="creative_direction"
    )
    try:
        metadata = CreativeMetadataResponse.model_validate(metadata_result.output)
    except ValidationError as exc:
        raise CreativeGenerationError(f"Creative metadata response is invalid: {exc}") from exc

    script = ScriptOutput(
        title=metadata.title, hook=metadata.hook, narration=narration,
        claims_to_verify=metadata.claims_to_verify,
    )
    direction = metadata.creative_direction
    _validate_hook_consistency(script)
    direction.resolved_target_duration = resolved_duration
    if duration_mode == "auto":
        direction.recommended_duration_seconds = resolved_duration
        direction.duration_rationale = (
            f"Resolved from the completed narration using the application spoken-duration estimator "
            f"at voice speed {speed:g} ({estimated_seconds:.1f} seconds)."
        )
    review_word_range = target_word_range
    review_duration_range = target_duration_range
    if estimated_seconds > MAX_ALLOWED_DURATION_SECONDS:
        review_word_range = calculate_target_word_count_range(
            (MIN_ALLOWED_DURATION_SECONDS, estimated_seconds), speaking_speed=speed
        )
        if target_duration_range is not None:
            review_duration_range = (
                target_duration_range[0], max(target_duration_range[1], estimated_seconds)
            )
    warnings = validate_script_soft_checks(
        script, target_duration=review_duration_range,
        target_word_range=review_word_range, voice_speed=speed,
    )
    duration_warning = recommended_duration_warning(estimated_seconds)
    if duration_warning:
        warnings.append(duration_warning)
    hard_failures = check_objective_technical_failures(
        script, target_word_range=review_word_range,
        target_duration_range=review_duration_range, voice_speed=speed,
    )
    if hard_failures:
        raise CreativeGenerationError("Writer narration failed technical validation: " + "; ".join(hard_failures))
    warnings.extend(validate_creative_direction(direction, topic=clean_topic))
    if not direction.storytelling_angle.strip():
        warnings.append("Creative Direction has no storytelling angle for the completed narration.")
    if not direction.tone.strip():
        warnings.append("Creative Direction has no tone for the completed narration.")

    try:
        package_script = ScriptOutput.model_validate(script)
        package_direction = CreativeDirectionOutput.model_validate(direction)
        # Round-trip through the actual package schema before this handler can publish it.
        package = CreativePackage(
            script=package_script, creative_direction=package_direction, warnings=warnings,
            meta={},
        )
    except ValidationError as exc:
        raise CreativeGenerationError(f"Generated creative package is invalid: {exc}") from exc

    writer_provider = getattr(active_llm, "provider_name", writer_result.provider)
    writer_model = getattr(active_llm, "model", writer_result.model)
    meta = {
        "generation_id": str(uuid4()), "task": "creative",
        "provider": writer_provider, "model": writer_model,
        "reasoning_effort": getattr(active_llm, "reasoning_effort", None)
        or getattr(active_llm, "thinking_level", None),
        "prompt_version": f"{writer_version}+creative-metadata-v1:{metadata_version}",
        "writer_prompt_version": writer_version,
        "input_tokens": (writer_result.input_tokens or 0) + (metadata_result.input_tokens or 0),
        "output_tokens": (writer_result.output_tokens or 0) + (metadata_result.output_tokens or 0),
        "reasoning_tokens": (writer_result.thinking_tokens or 0) + (metadata_result.thinking_tokens or 0),
        "latency_seconds": round(writer_result.latency_seconds + metadata_result.latency_seconds, 4),
        "writer_input_tokens": writer_result.input_tokens,
        "writer_output_tokens": writer_result.output_tokens,
        "writer_reasoning_tokens": writer_result.thinking_tokens,
        "writer_latency_seconds": round(writer_result.latency_seconds, 4),
        "metadata_input_tokens": metadata_result.input_tokens,
        "metadata_output_tokens": metadata_result.output_tokens,
        "metadata_reasoning_tokens": metadata_result.thinking_tokens,
        "metadata_latency_seconds": round(metadata_result.latency_seconds, 4),
        "attempts": 2, "writer_attempts": 1, "metadata_attempts": 1,
        "duration_mode": duration_mode,
        "revision": bool(previous_package or revision_instruction),
        "target_duration_seconds": int(target_duration) if duration_mode == "manual" else None,
        "estimated_duration_seconds": estimated_seconds,
        "resolved_duration_seconds": resolved_duration, "voice_speed": speed,
        "validation_status": "passed_with_warnings" if warnings else "passed",
        "revision_instruction": revision_instruction,
    }
    package.meta = meta
    return CreativePackage.model_validate(package.model_dump(mode="python"))
