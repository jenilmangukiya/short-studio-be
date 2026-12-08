"""Legacy Creative Direction generation and shared output validation.

New videos use the unified Creative stage. This handler remains registered so
persisted pre-cutover jobs can finish; ``validate_creative_direction`` is also
shared by unified-package validation.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from pydantic import ValidationError

from app.llm import LLMError, get_llm
from app.models import Video, VideoStep
from app.schemas import CreativeDirectionOutput
from app.steps.duration import clamp_duration_seconds


class PipelineError(Exception):
    """Raised when pipeline preconditions or execution fail."""

PROMPT_FILE_PATH = Path(__file__).resolve().parent.parent / "prompts" / "creative_direction.md"
STORYTELLING_REFERENCES_PATH = PROMPT_FILE_PATH.with_name("storytelling_references.md")

# Targeted sensory and bodily reflex keywords for non-blocking advisory warnings
HUMAN_SENSORY_TOPIC_REGEX = re.compile(
    r"\b(?:"
    r"hypnic\s+jerk|"
    r"falling\s+asleep|"
    r"sleep\s+paralysis|"
    r"(?:why\s+(?:we|do\s+we|people))\s+(?:yawn|dream|shiver|blush|sweat)|"
    r"brain\s+freeze|"
    r"goosebumps|"
    r"deja\s+vu"
    r")\b",
    re.IGNORECASE,
)


def load_prompt_template(path: Path = PROMPT_FILE_PATH) -> tuple[str, str]:
    """Load the creative direction rules from disk and compute a version hash."""
    if not path.exists():
        raise FileNotFoundError(f"Creative direction prompt template not found at {path}")

    content = path.read_text(encoding="utf-8")
    if "{{STORYTELLING_REFERENCES}}" in content:
        references = STORYTELLING_REFERENCES_PATH.read_text(encoding="utf-8").rstrip()
        content = content.replace("{{STORYTELLING_REFERENCES}}", references)
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]
    return content, f"cd-rules-{content_hash}"


def filter_conflicting_channel_settings(
    channel_settings: dict[str, Any] | None,
    has_active_preset: bool = True,
) -> dict[str, Any]:
    """Filter out conflicting artistic instructions inherited from channel settings.

    Preserves unrelated channel preferences such as tone, target audience, voice speed,
    brand colors, etc., while ensuring the active visual style preset remains the single
    source of truth for artistic presentation.
    """
    if not channel_settings:
        return {}
    if not has_active_preset:
        return dict(channel_settings)

    conflicting_artistic_keys = {
        "visual_style", "style_prompt", "visual_direction", "aesthetic",
        "artistic_direction", "rendering_style", "art_style", "render_style",
        "drawing_style"
    }
    return {
        k: v for k, v in channel_settings.items()
        if k.lower() not in conflicting_artistic_keys
    }


def build_creative_direction_prompt(
    rules_text: str,
    topic: str,
    description: str | None = None,
    channel_name: str | None = None,
    channel_niche: str | None = None,
    channel_settings: dict[str, Any] | None = None,
    previous_creative_direction: dict[str, Any] | None = None,
    revision_instruction: str | None = None,
    visual_style_snapshot: dict[str, Any] | None = None,
    visual_style_id: str | None = None,
    duration_mode: str = "auto",
    target_duration: int | None = None,
) -> str:
    """Build the complete prompt for creative direction generation."""
    sections: list[str] = [rules_text, "\n## Project Context"]

    sections.append(f"- **Video Topic**: {topic}")
    if description:
        sections.append(f"- **Topic Description / User Creative Notes (priority over adaptive defaults)**: {description}")

    # Inject duration configuration
    sections.append("\n### Duration Configuration")
    if duration_mode == "manual" and target_duration is not None:
        sections.append(f"- **Duration Mode**: Manual (User Specified)")
        sections.append(f"- **Target Duration**: {target_duration} seconds")
        sections.append(
            f"- **Directive**: Shape the requested treatment to fit {target_duration} seconds. "
            f"Set recommended_duration_seconds={target_duration} and briefly explain the pacing."
        )
    else:
        sections.append("- **Duration Mode**: Automatic (AI Storytelling Recommendation)")
        sections.append(
            "- **Directive**: Recommend a natural duration for the requested treatment and this topic's essential material. "
            "Set `recommended_duration_seconds` between 30 and 180 seconds, and briefly explain the pacing. "
            "State your rationale in `duration_rationale`."
        )

    # Inject frozen canonical visual style context if present
    if visual_style_snapshot or visual_style_id:
        sections.append("\n### Visual Style Context (Canonical Single Source of Truth)")
        style_id = visual_style_id or (visual_style_snapshot.get("id") if visual_style_snapshot else None)
        if style_id:
            sections.append(f"- **Visual Style ID**: {style_id}")
        if visual_style_snapshot:
            d_name = visual_style_snapshot.get("display_name")
            desc = visual_style_snapshot.get("description")
            art = visual_style_snapshot.get("art_direction") or {}
            if d_name:
                sections.append(f"- **Style Name**: {d_name}")
            if desc:
                sections.append(f"- **Style Summary**: {desc}")
            if art.get("rendering_texture"):
                sections.append(f"- **Rendering Texture**: {art.get('rendering_texture')}")
            if art.get("lighting_philosophy"):
                sections.append(f"- **Lighting Philosophy**: {art.get('lighting_philosophy')}")
        sections.append(
            "- **Note**: Artistic rendering and visual presentation are governed canonical by this frozen visual style preset. "
            "Creative Direction defines the narrative structure, storytelling angle, and human presence."
        )

    if channel_name or channel_niche or channel_settings:
        sections.append("\n### Channel Context (descriptive; user creative notes take priority)")
        if channel_name:
            sections.append(f"- **Channel Name**: {channel_name}")
        if channel_niche:
            sections.append(f"- **Niche**: {channel_niche}")
        if channel_settings:
            # If a visual style preset is active, filter out conflicting artistic prompt strings from channel settings
            has_preset = bool(visual_style_snapshot or visual_style_id)
            filtered_settings = filter_conflicting_channel_settings(channel_settings, has_active_preset=has_preset)
            if filtered_settings:
                sections.append(f"- **Brand Settings**: {json.dumps(filtered_settings)}")

    if previous_creative_direction and revision_instruction:
        sections.append("\n## REVISION MODE")
        sections.append(
            "A previous version of the creative direction exists. Modify ONLY what the revision instruction requests, "
            "and preserve everything else."
        )
        sections.append(f"- **Revision Instruction**: {revision_instruction}")
        sections.append(f"- **Previous Creative Direction**: {json.dumps(previous_creative_direction, indent=2)}")

    sections.append(
        "\n## Instructions\n"
        "Return a CreativeDirectionOutput that conforms to the schema."
    )

    return "\n".join(sections)


def validate_creative_direction(cd: CreativeDirectionOutput, topic: str = "") -> list[str]:
    """Validate creative direction consistency and return any soft warnings."""
    warnings: list[str] = []

    if cd.protagonist_config.human_presence in ("single", "ensemble") and not cd.protagonist_config.archetype_summary:
        warnings.append("Protagonist config specified characters but provided no archetype summary.")

    if cd.recommended_duration_seconds < 30 or cd.recommended_duration_seconds > 180:
        warnings.append(
            f"Recommended duration {cd.recommended_duration_seconds}s is outside valid range (30-180 seconds)."
        )

    # Non-blocking advisory check for human sensory/bodily topics with human_presence == "none"
    if cd.protagonist_config.human_presence == "none":
        context_str = f"{topic} {cd.central_thesis} {cd.storytelling_angle}".strip()
        if HUMAN_SENSORY_TOPIC_REGEX.search(context_str):
            warnings.append(
                "Topic involves a human physical or sensory experience, but human_presence is set to 'none'. "
                "Consider whether a relatable human subject would improve visual storytelling."
            )

    return warnings


def generate_creative_direction_step(
    video: Video,
    prev: dict[str, Any],
    step: VideoStep,
) -> dict[str, Any]:
    """Pipeline step handler for generating Creative Direction.

    Signature conforms to pipeline handler interface: (video, prev, step) -> dict.
    """
    topic = getattr(video, "topic", "")
    if not topic or not topic.strip():
        from app.pipeline import PipelineError as AppPipelineError
        raise AppPipelineError("Video topic is required to generate creative direction")

    channel = getattr(video, "channel", None)
    channel_name = getattr(channel, "name", None) if channel else None
    channel_niche = getattr(channel, "niche", None) if channel else None
    channel_settings = getattr(channel, "settings", None) if channel else None
    duration_mode = getattr(video, "duration_mode", "auto")
    target_duration = getattr(video, "target_duration", None)

    # Check revision mode
    previous_cd = None
    if step.user_prompt and isinstance(step.output, dict) and step.output.get("creative_direction"):
        previous_cd = step.output["creative_direction"]

    rules_text, prompt_version = load_prompt_template()

    prompt = build_creative_direction_prompt(
        rules_text=rules_text,
        topic=topic.strip(),
        description=getattr(video, "description", None),
        channel_name=channel_name,
        channel_niche=channel_niche,
        channel_settings=channel_settings,
        previous_creative_direction=previous_cd,
        revision_instruction=step.user_prompt,
        visual_style_snapshot=getattr(video, "visual_style_snapshot", None),
        visual_style_id=getattr(video, "visual_style_id", None),
        duration_mode=duration_mode,
        target_duration=target_duration,
    )

    llm = get_llm(task="creative_direction")

    try:
        result = llm.generate_structured(
            prompt=prompt,
            response_model=CreativeDirectionOutput,
            task="creative_direction",
        )
    except Exception as exc:
        raise LLMError(f"Creative direction generation failed: {exc}") from exc

    cd_output: CreativeDirectionOutput = result.output

    # Enforce canonical duration resolution and manual precedence
    cd_output.recommended_duration_seconds = clamp_duration_seconds(cd_output.recommended_duration_seconds)
    if duration_mode == "manual" and target_duration is not None:
        cd_output.resolved_target_duration = clamp_duration_seconds(target_duration)
    else:
        cd_output.resolved_target_duration = clamp_duration_seconds(cd_output.recommended_duration_seconds)

    warnings = validate_creative_direction(cd_output, topic=topic)

    return {
        "creative_direction": cd_output.model_dump(),
        "warnings": warnings,
        "meta": {
            "provider": llm.provider_name,
            "model": getattr(llm, "model", "mock"),
            "task": "creative_direction",
            "prompt_version": prompt_version,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "latency_seconds": round(result.latency_seconds, 3),
        },
    }
