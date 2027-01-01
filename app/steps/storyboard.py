"""Storyboard step implementation for Shorts Studio.

Divides a structured video script into consecutive visual scenes using task-routed LLMs
(Mock, Gemini, OpenAI). Validates scene counts, timing, verbatim narration coverage,
forbidden prompt words, shot type diversity, subject anchors, and code-composed final prompts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session, object_session

from app.audio.planning import (
    AudioIntention,
    ResolvedAudioPlan,
    build_effective_audio_intentions,
    validate_audio_intentions,
)
from app.audio.resolver import AudioResolver
from app.config import settings
from app.llm import LLMError, get_llm
from app.models import Video, VideoStep
from app.steps.storyboard_checkpoints import checkpoint_identity, read_checkpoint, save_checkpoint
from app.operations import (
    MIN_LLM_REQUEST_BUDGET_SECONDS,
    current_execution,
    log_operation_event,
    operation_scope,
    remaining_timeout,
)
from app.steps.duration import resolve_video_target_duration
from app.schemas import (
    BeatMotionPlan,
    CameraDirection,
    CharacterState,
    EntityBindings,
    StoryboardBeat,
    VisualIntentType,
    VisualTechniqueType,
)
from app.steps.prompt_compose import (
    COMPOSITION_RULES,
    MAX_FINAL_PROMPT_LENGTH,
    compose_final_prompt,
    recompute_final_prompts,
)
from app.steps.storyboard_validation import validate_connected_storyboard
from app.styles.registry import (
    VisualStyleResolutionError,
    get_style,
    is_valid_style_id,
    resolve_visual_style_preset,
)
from app.styles.schemas import VisualStylePreset

logger = logging.getLogger("shorts_studio.storyboard")


def _save_audio_checkpoint(video: Video, step: VideoStep, identity: str, payload: dict[str, Any]) -> None:
    with operation_scope("storyboard.checkpoint.save_audio_plan", timeout_seconds=15.0, persist_state=True):
        save_checkpoint(
            video=video,
            step=step,
            kind="audio_plan",
            identity=identity,
            payload={
                "plan": {k: v for k, v in payload.items() if k != "generation"},
                "generation": payload.get("generation", {}),
            },
        )

# Single source of truth for allowed shot framing types
ALLOWED_SHOT_TYPES: tuple[str, ...] = (
    "close-up",
    "macro",
    "extreme-close-up",
    "wide",
    "medium",
    "aerial",
    "interior",
    "exterior",
    "top-down",
    "cutaway",
    "cross-section",
    "diagram",
    "in-context",
)

ShotType = Literal[
    "close-up",
    "macro",
    "extreme-close-up",
    "wide",
    "medium",
    "aerial",
    "interior",
    "exterior",
    "top-down",
    "cutaway",
    "cross-section",
    "diagram",
    "in-context",
]

ALLOWED_VISUAL_INTENTS: tuple[str, ...] = (
    "establishing",
    "action_event",
    "environmental_context",
    "mechanism_explanation",
    "human_experience",
    "detail_focus",
    "abstract_visualization",
    "narrative_resolution",
)

ALLOWED_VISUAL_TECHNIQUES: tuple[str, ...] = (
    "cinematic_illustration",
    "physical_close_up",
    "in_scene_cue",
    "cutaway",
    "diagram",
)

# Single source of truth for visual beat image sourcing strategies
ALLOWED_IMAGE_STRATEGIES: tuple[str, ...] = (
    "reuse_scene_image",
    "reuse_previous_image",
    "new_image",
)

ImageStrategy = Literal[
    "reuse_scene_image",
    "reuse_previous_image",
    "new_image",
]

# Words per second speech constant for calculating estimated scene duration
WORDS_PER_SECOND: float = 2.5

# Words excluded when evaluating consecutive scene semantic keyword repetition
DIVERSITY_STOPWORDS: frozenset[str] = frozenset({
    "this", "that", "with", "from", "into", "onto", "over", "under", "about",
    "scene", "view", "shows", "showing", "look", "looking", "light", "lighting",
    "soft", "clean", "upper", "lower", "frame", "middle", "background", "foreground",
    "through", "across", "along", "against", "around", "behind", "between", "while",
    "where", "small", "large", "their", "other", "another", "mechanical", "component",
    "element", "illustrating", "operation", "concept", "object", "placeholder", "details",
    "shot", "angle", "high", "deep", "dramatic", "subtle", "distinct", "style", "render",
})

# Single source of truth for words forbidden in scene image prompts (matched as whole words)
FORBIDDEN_PROMPT_WORDS: tuple[str, ...] = (
    "text",
    "letters",
    "lettering",
    "words",
    "word",
    "logo",
    "logos",
    "caption",
    "captions",
    "watermark",
    "subtitle",
    "subtitles",
)

FORBIDDEN_WORDS_REGEX = re.compile(
    r"\b(" + "|".join(re.escape(w) for w in FORBIDDEN_PROMPT_WORDS) + r")\b",
    flags=re.IGNORECASE,
)


def detect_forbidden_prompt_words(text: str) -> list[str]:
    """Detect unwanted on-screen text, logo, or watermark requests while ignoring
    legitimate negative instructions and caption-safe layout guidance.
    """
    if not text or not text.strip():
        return []
    cleaned = text
    cleaned = re.sub(
        r"\b(?:no|without|avoid|never|zero)\s+(?:visible\s+)?(?:text|words?|labels?|lettering|letters?|logos?|watermarks?|captions?|subtitles?)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\b(?:caption|subtitle)[-\s]*(?:safe|space|area|margin|zone)\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\b(?:lower\s+third|bottom\s+margin|calm\s+lower|uncluttered\s+lower|clear\s+lower)\s*(?:margin|area|third|space)?\s*(?:for|leaving\s+room\s+for|leaving\s+space\s+for)?\s*(?:captions?|subtitles?)?\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\bleave\s+(?:lower\s+)?(?:caption|subtitle)[-\s]*safe\s+space\b", " ", cleaned, flags=re.IGNORECASE)

    matches = {m.lower() for m in FORBIDDEN_WORDS_REGEX.findall(cleaned)}
    return sorted(list(matches))

# Words that should not dangle at scene cut boundaries without terminal punctuation
DANGLING_BOUNDARY_WORDS: frozenset[str] = frozenset({
    "and", "or", "but", "so", "because", "of", "to", "in", "for",
    "with", "from", "at", "by", "that", "which", "a", "an", "the",
})

# Default deterministic subject anchor for mock LLM runs
DEFAULT_MOCK_SUBJECT_ANCHOR: str = "A small glossy blue cube with rounded edges."
DEFAULT_MOCK_ENVIRONMENT_ANCHOR: str = ""

# Maximum allowed character length for raw scene image_prompt
MAX_IMAGE_PROMPT_LENGTH: int = 500

PROMPT_FILE_PATH = Path(__file__).resolve().parent.parent / "prompts" / "storyboard.md"
DEFAULT_STYLE_PATH = Path(__file__).resolve().parent.parent / "prompts" / "default_visual_style.txt"


from app.exceptions import PipelineError


class VisualBeat(BaseModel):
    """An individual visual moment or shot within a parent scene."""

    id: str = Field(
        default="",
        description="Unique beat identifier, e.g. 'beat_1_1'",
    )
    scene_id: str = Field(
        default="",
        description="Reference identifier of parent scene, e.g. '1' or scene index",
    )
    order: int = Field(
        default=1,
        ge=1,
        description="1-based position or sequence of this beat within the parent scene",
    )
    narration_text: str = Field(
        default="",
        description="The specific narration phrase or sentence slice spoken during this visual beat",
    )
    start_time: float | None = Field(
        default=None,
        description="Beat start timestamp in seconds on the continuous narration timeline",
    )
    end_time: float | None = Field(
        default=None,
        description="Beat end timestamp in seconds on the continuous narration timeline",
    )
    duration_seconds: float | None = Field(
        default=None,
        description="Duration of this visual beat in seconds (end_time - start_time)",
    )
    start_word_index: int | None = Field(
        default=None,
        ge=0,
        description="0-based index of the first aligned narration word assigned to this beat within parent scene (inclusive)",
    )
    end_word_index: int | None = Field(
        default=None,
        ge=0,
        description="0-based index of the last aligned narration word assigned to this beat within parent scene (inclusive)",
    )
    timing_type: str = Field(
        default="unassigned",
        description="Source of beat timing: 'aligned', 'fallback', or 'unassigned'",
    )
    visual_description: str = Field(
        description="Clear description of what should be visually visible during this moment",
    )
    image_prompt: str = Field(
        default="",
        description="Shot-specific visual description or image prompt",
    )

    @model_validator(mode="before")
    @classmethod
    def _sync_visual_description(cls, data: Any) -> Any:
        if isinstance(data, dict):
            desc = str(data.get("visual_description") or data.get("image_prompt") or "").strip()
            if desc:
                data["visual_description"] = desc
                data["image_prompt"] = desc
        elif hasattr(data, "visual_description") or hasattr(data, "image_prompt"):
            desc = str(getattr(data, "visual_description", "") or getattr(data, "image_prompt", "") or "").strip()
            if desc and hasattr(data, "__dict__"):
                data.__dict__["visual_description"] = desc
                data.__dict__["image_prompt"] = desc
        return data
    visual_intent: VisualIntentType = Field(
        description="Structured visual intent: establishing, action_event, environmental_context, mechanism_explanation, human_experience, detail_focus, abstract_visualization, narrative_resolution",
    )
    visual_purpose: str = Field(
        default="",
        description="Why this visual moment exists in the story (e.g. establish subject, direct focus, reveal detail, show reaction)",
    )
    shot_type: ShotType = Field(
        default="medium",
        description="Camera framing / shot type for this visual beat",
    )
    camera_angle: str = Field(
        default="eye-level",
        description="Camera angle or perspective (e.g. eye-level, low-angle, isometric, top-down)",
    )
    focal_point: str = Field(
        default="",
        description="The primary subject or detail viewers should notice in this moment",
    )
    visual_technique: VisualTechniqueType = Field(
        default="cinematic_illustration",
        description="Canonical visual presentation technique",
    )
    image_strategy: ImageStrategy = Field(
        default="new_image",
        description="Image strategy planning hint: 'new_image', 'reuse_scene_image', or 'reuse_previous_image'",
    )
    source_image_id: str | None = Field(
        default=None,
        description="Optional reference to an existing image if reusing a specific image asset",
    )
    entity_bindings: EntityBindings | None = Field(
        default=None,
        description="Bound entity IDs from Video Bible",
    )
    motion: BeatMotionPlan | None = Field(
        default=None,
        description="Canonical camera motion plan for this visual beat",
    )
    character_state: CharacterState | None = Field(
        default=None,
        description="Character pose, expression, and action in progress",
    )
    environment_state_override: str | None = Field(
        default=None,
        description="Environment lighting or state override for this moment",
    )
    transition_from_previous: str = Field(
        default="same_scene_reframe",
        description="Transition type from previous beat",
    )
    continuity_intent: str = Field(
        default="",
        description="Directorial intent for visual continuity",
    )
    final_prompt: str | None = Field(
        default=None,
        description="The complete composed image prompt for this visual beat",
    )

    @property
    def image_id(self) -> str:
        """Effective image identifier for this visual beat."""
        if self.source_image_id and str(self.source_image_id).strip():
            return str(self.source_image_id).strip()
        return self.id or f"beat_{self.scene_id}_{self.order}"


class SceneInput(BaseModel):
    """Raw scene produced by the LLM representing narrative context and narration grouping."""

    model_config = ConfigDict(extra="ignore")

    narration: str = Field(
        description="The exact words spoken in this scene, reproducing a slice of the script verbatim"
    )
    visual_intent: VisualIntentType = Field(
        description="Structured visual intent: establishing, action_event, environmental_context, mechanism_explanation, human_experience, detail_focus, abstract_visualization, narrative_resolution",
    )
    visual_purpose: str = Field(
        default="",
        description="The visual story beat or viewer takeaway (e.g. establish subject, direct attention, reveal detail, interior perspective, structural cutaway, mechanism diagram, proof, closure)",
    )
    environment: str = Field(
        default="",
        description="The specific environment or background setting for this shot/scene (e.g. data center server hall, passenger cabin, outer space, minimal technical void)",
    )
    uses_anchor: bool = Field(
        default=False,
        description="True ONLY if the recurring anchor object is the central physical subject of this specific shot. Set to false for establishing shots, interior POV, diagrams, cutaways, etc.",
    )
    entity_bindings: EntityBindings | None = Field(
        default=None,
        description="Bound entity IDs from Video Bible (character, environment, objects, concept)",
    )
    character_state: CharacterState | None = Field(
        default=None,
        description="Character pose, expression, and action in progress if character appears",
    )
    environment_state_override: str | None = Field(
        default=None,
        description="Environment lighting or state override for this moment",
    )
    transition_from_previous: str = Field(
        default="establishing",
        description="Transition type from previous scene",
    )
    continuity_intent: str = Field(
        default="",
        description="Directorial intent for visual continuity",
    )
    visual_beats: list[VisualBeat] = Field(
        default_factory=list,
        description="Ordered list of 1 or more explicitly generated visual beats (shots) within this scene",
    )


class StoryboardLLMVisualBeat(BaseModel):
    """Fields the visual storyboard model must decide for one beat.

    Timing, the legacy ``image_prompt`` alias, and the composed ``final_prompt`` stay
    on the persisted VisualBeat model, but are computed or populated by the backend.
    """

    model_config = ConfigDict(extra="ignore")

    id: str = Field(default="", description="Unique beat identifier, e.g. 'beat_1_1'")
    scene_id: str = Field(default="", description="Parent scene identifier")
    order: int = Field(default=1, ge=1, description="1-based position within the scene")
    narration_text: str = Field(default="", description="Exact narration phrase assigned to this beat")
    visual_description: str = Field(
        description="Clear description of what should be visually visible during this moment"
    )
    visual_intent: VisualIntentType = Field(description="Structured visual intent for this beat")
    visual_purpose: str = Field(default="", description="Why this visual moment exists in the story")
    shot_type: ShotType = Field(default="medium", description="Camera framing for this visual beat")
    camera_angle: str = Field(default="eye-level", description="Camera angle or perspective")
    focal_point: str = Field(default="", description="Primary subject or detail viewers should notice")
    visual_technique: VisualTechniqueType = Field(
        default="cinematic_illustration", description="Canonical visual presentation technique"
    )
    image_strategy: ImageStrategy = Field(
        default="new_image", description="Image strategy planning hint"
    )
    source_image_id: str | None = Field(default=None, description="Referenced image when reusing an image")
    entity_bindings: EntityBindings | None = Field(default=None, description="Bound Video Bible entity IDs")
    motion: BeatMotionPlan | None = Field(default=None, description="Camera motion plan for this beat")
    character_state: CharacterState | None = Field(default=None, description="Character pose and action")
    environment_state_override: str | None = Field(default=None, description="Environment state override")
    transition_from_previous: str = Field(default="same_scene_reframe", description="Transition into this beat")
    continuity_intent: str = Field(default="", description="Directorial intent for visual continuity")

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_image_prompt(cls, data: Any) -> Any:
        """Read older cached responses that only have image_prompt without advertising it to the LLM."""
        if isinstance(data, BaseModel):
            data = data.model_dump()
        if isinstance(data, dict) and not data.get("visual_description") and data.get("image_prompt"):
            data = {**data, "visual_description": data["image_prompt"]}
        return data


class StoryboardLLMScene(SceneInput):
    """LLM scene shape using the lean model-facing beat schema."""

    visual_beats: list[StoryboardLLMVisualBeat] = Field(
        default_factory=list,
        description="Ordered list of visual beats (shots) within this scene",
    )

    @model_validator(mode="before")
    @classmethod
    def _accept_existing_scene_model(cls, data: Any) -> Any:
        """Keep internal callers and cached SceneInput instances readable by the LLM DTO."""
        return data.model_dump() if isinstance(data, BaseModel) else data


def normalize_scene_visual_beats(
    raw_beats: list[VisualBeat | dict[str, Any]] | None,
    scene_index: int,
    fallback_scene: SceneInput | dict[str, Any] | None = None,
    require_motion: bool = False,
) -> list[VisualBeat]:
    """Ensure a scene's explicitly provided VisualBeats are sanitized and sequentially ordered.

    Returns an empty list if raw_beats is None or empty (no silent single-beat synthesis).
    Guarantees stable sequential order (1..N) and normalized fields for valid beats.
    Silent default motion synthesis has been completely removed; missing motion yields None
    or raises PipelineError when require_motion=True.
    """
    if not raw_beats:
        return []

    def _extract_sc(field: str, default: Any = "") -> Any:
        if fallback_scene is None:
            return default
        if isinstance(fallback_scene, dict):
            return fallback_scene.get(field, default)
        return getattr(fallback_scene, field, default)

    sc_shot = _extract_sc("shot_type", "medium")
    fallback_shot: ShotType = sc_shot if sc_shot in ALLOWED_SHOT_TYPES else "medium"
    sc_intent = _extract_sc("visual_intent", "environmental_context")
    fallback_intent: VisualIntentType = sc_intent if sc_intent in ALLOWED_VISUAL_INTENTS else "environmental_context"
    fallback_angle = str(_extract_sc("camera_angle", "eye-level") or "eye-level").strip()
    fallback_focal = str(_extract_sc("focal_point", "") or "").strip()
    sc_tech = _extract_sc("visual_technique", "cinematic_illustration")
    fallback_tech: VisualTechniqueType = sc_tech if sc_tech in ALLOWED_VISUAL_TECHNIQUES else "cinematic_illustration"
    fallback_purpose = str(_extract_sc("visual_purpose", "") or "").strip()
    fallback_prompt = str(_extract_sc("image_prompt", "") or "").strip()
    fallback_narration = str(_extract_sc("narration", "") or "").strip()
    fallback_desc = fallback_purpose or fallback_prompt or f"Scene {scene_index} visual moment"

    fallback_bindings = _extract_sc("entity_bindings", None)
    fallback_camera = _extract_sc("camera", None)
    fallback_char_state = _extract_sc("character_state", None)
    fallback_env_override = _extract_sc("environment_state_override", None)
    fallback_transition = _extract_sc("transition_from_previous", "same_scene_reframe")
    fallback_continuity = _extract_sc("continuity_intent", "")

    normalized: list[VisualBeat] = []
    for item in raw_beats:
        if isinstance(item, VisualBeat):
            b_dict = item.model_dump()
        elif isinstance(item, BaseModel):
            b_dict = item.model_dump()
        elif isinstance(item, dict):
            b_dict = dict(item)
        else:
            continue

        seq_order = len(normalized) + 1
        b_id = str(b_dict.get("id") or "").strip() or f"beat_{scene_index}_{seq_order}"
        b_desc = str(b_dict.get("visual_description") or b_dict.get("image_prompt") or "").strip() or fallback_desc
        b_intent_raw = b_dict.get("visual_intent")
        b_intent: VisualIntentType = b_intent_raw if b_intent_raw in ALLOWED_VISUAL_INTENTS else fallback_intent
        b_purpose = str(b_dict.get("visual_purpose") or "").strip() or fallback_purpose
        b_narr = str(b_dict.get("narration_text") or "").strip()
        if not b_narr and len(raw_beats) == 1:
            b_narr = fallback_narration

        b_start_time = float(b_dict["start_time"]) if b_dict.get("start_time") is not None else None
        b_end_time = float(b_dict["end_time"]) if b_dict.get("end_time") is not None else None
        b_duration = float(b_dict["duration_seconds"]) if b_dict.get("duration_seconds") is not None else None
        b_start_word = int(b_dict["start_word_index"]) if b_dict.get("start_word_index") is not None else None
        b_end_word = int(b_dict["end_word_index"]) if b_dict.get("end_word_index") is not None else None
        b_timing_type = str(b_dict.get("timing_type") or "unassigned")

        b_shot_raw = b_dict.get("shot_type")
        b_shot: ShotType = b_shot_raw if b_shot_raw in ALLOWED_SHOT_TYPES else fallback_shot

        b_angle = str(b_dict.get("camera_angle") or "").strip() or fallback_angle or "eye-level"
        b_focal = str(b_dict.get("focal_point") or "").strip() or fallback_focal
        b_tech_raw = b_dict.get("visual_technique")
        b_tech: VisualTechniqueType = b_tech_raw if b_tech_raw in ALLOWED_VISUAL_TECHNIQUES else fallback_tech

        b_strat_raw = b_dict.get("image_strategy")
        if b_strat_raw in ALLOWED_IMAGE_STRATEGIES:
            b_strat: ImageStrategy = b_strat_raw
        else:
            b_strat = "new_image"

        b_source_raw = b_dict.get("source_image_id")
        b_source_id = str(b_source_raw).strip() if b_source_raw is not None and str(b_source_raw).strip() else None
        if b_strat == "reuse_scene_image" and not b_source_id:
            b_source_id = str(scene_index)
        elif b_strat == "reuse_previous_image" and not b_source_id:
            # Do not automatically infer or carry-forward previous scene or beat's image
            b_source_id = None

        raw_motion = b_dict.get("motion")
        if raw_motion is None:
            if require_motion:
                raise PipelineError(
                    f"Scene {scene_index} beat {seq_order} is missing required 'motion' plan. "
                    "Every visual beat must explicitly specify movement and intensity."
                )
            b_motion_val = None
        elif isinstance(raw_motion, BeatMotionPlan):
            b_motion_val = raw_motion
        elif isinstance(raw_motion, dict):
            try:
                b_motion_val = BeatMotionPlan.model_validate(raw_motion)
            except Exception as e:
                raise PipelineError(
                    f"Scene {scene_index} beat {seq_order} has invalid motion plan: {e}"
                ) from e
        else:
            raise PipelineError(
                f"Scene {scene_index} beat {seq_order} motion plan is malformed (expected dict or BeatMotionPlan)."
            )

        normalized.append(
            VisualBeat(
                id=b_id,
                scene_id=str(scene_index),
                order=seq_order,
                narration_text=b_narr,
                start_time=b_start_time,
                end_time=b_end_time,
                duration_seconds=b_duration,
                start_word_index=b_start_word,
                end_word_index=b_end_word,
                timing_type=b_timing_type,
                visual_description=b_desc,
                image_prompt=b_desc,
                visual_intent=b_intent,
                visual_purpose=b_purpose,
                shot_type=b_shot,
                camera_angle=b_angle,
                focal_point=b_focal,
                visual_technique=b_tech,
                image_strategy=b_strat,
                source_image_id=b_source_id,
                entity_bindings=b_dict.get("entity_bindings") or fallback_bindings,
                motion=b_motion_val,
                character_state=b_dict.get("character_state") or fallback_char_state,
                environment_state_override=b_dict.get("environment_state_override") or fallback_env_override,
                transition_from_previous=b_dict.get("transition_from_previous") or fallback_transition or "same_scene_reframe",
                continuity_intent=b_dict.get("continuity_intent") or fallback_continuity or "",
            )
        )

    return normalized


class StoryboardLLMOutput(BaseModel):
    """Structured visual storyboard output returned by the visual storyboard LLM.

    Audio planning is handled separately by the canonical dedicated AI audio planner
    (`app/audio/ai_planner.py`) after visual scenes, beats, and motion plans are finalized.
    """

    subject_anchor: str = Field(
        default="",
        description=(
            "One or two plain sentences describing the main recurring object(s) of the video: "
            "shape, colors, materials, size cues. No style words, no text, letters, numbers, logos, brands or people."
        ),
    )
    environment_anchor: str = Field(
        default="",
        description=(
            "One or two plain sentences describing the primary environment or setting across scenes "
            "(e.g. room architecture, materials, ambient colors, environmental lighting). "
            "Leave empty if scenes take place across varied environments."
        ),
    )
    scenes: list[StoryboardLLMScene] = Field(
        description="List of consecutive narrative scenes covering the entire narration verbatim"
    )


def load_prompt_template(path: Path = PROMPT_FILE_PATH) -> tuple[str, str]:
    """Load the storyboard prompt rules from disk and derive a version string with a content hash.

    Returns:
        tuple of (prompt_text, prompt_version_identifier)
    """
    if not path.exists():
        raise FileNotFoundError(f"Storyboard prompt template not found at {path}")

    content = path.read_text(encoding="utf-8")
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]

    version_label = "storyboard-v1"
    first_line = content.splitlines()[0].strip() if content.splitlines() else ""
    if first_line.lower().startswith("version:"):
        version_label = first_line.split(":", 1)[1].strip()
    elif first_line.startswith("#"):
        version_label = first_line.lstrip("#").strip().split()[0]

    prompt_version = f"{version_label}:{content_hash}"
    return content, prompt_version


def load_default_visual_style(path: Path = DEFAULT_STYLE_PATH) -> str:
    """Load the fallback visual style description from disk."""
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return text
    return (
        "Clean 3D render, soft studio lighting, smooth matte materials, "
        "simple pastel gradient background, shallow depth of field"
    )


def normalize_for_comparison(text: str) -> str:
    """Normalize whitespace, dashes, and smart quotes for reliable matching."""
    t = text.strip()
    # Replace curly/smart quotes with standard quotes
    t = t.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    # Normalize dashes and hyphens with surrounding spacing
    t = t.replace("—", "-").replace("–", "-")
    t = re.sub(r"\s*-\s*", " - ", t)
    # Collapse multiple whitespace
    t = re.sub(r"\s+", " ", t)
    return t


def find_first_difference(str1: str, str2: str) -> str:
    """Return a descriptive message pointing to the first point of divergence between two strings."""
    min_len = min(len(str1), len(str2))
    for i in range(min_len):
        if str1[i] != str2[i]:
            ctx_start = max(0, i - 15)
            ctx_end = min(i + 25, max(len(str1), len(str2)))
            return (
                f"Divergence at position {i}: expected '...{str2[ctx_start:ctx_end]}...' "
                f"but got '...{str1[ctx_start:ctx_end]}...'"
            )
    if len(str1) < len(str2):
        return f"Joined narration ends early at character {min_len}: missing '{str2[min_len:min_len+30]}...'"
    elif len(str1) > len(str2):
        return f"Joined narration has extra text after character {min_len}: '{str1[min_len:min_len+30]}...'"
    return "No difference detected."


def validate_storyboard_narrative_and_beats(
    scenes: list[Any],
    script_narration: str,
    require_motion: bool = False,
) -> None:
    """Strictly validate storyboard scenes and visual beats against authoritative script narration.

    Enforces:
    1. scenes must be a non-empty list of valid scenes.
    2. Every scene must have non-empty narration (str) and non-empty visual_beats (list with >= 1 beat).
    3. Every beat in visual_beats must be a valid dict or VisualBeat with a non-empty 'id'.
    4. Combined scene narration must reproduce authoritative script_narration verbatim and in exact order.
    5. If visual beats define narration_text fragments:
       a. Combined beat narrations within each scene must reproduce that scene's narration verbatim.
       b. Combined beat narrations across all scenes must reproduce authoritative script_narration verbatim and in order.

    Raises:
        PipelineError: If any condition is violated.
    """
    if not isinstance(scenes, list) or len(scenes) == 0:
        raise PipelineError("Storyboard must contain a non-empty list of scenes.")

    norm_script = normalize_for_comparison(script_narration)
    if not norm_script:
        raise PipelineError("Authoritative script narration is empty.")

    scene_narrations: list[str] = []
    all_beat_narrations: list[str] = []
    has_any_beat_narration = False

    for idx, raw_scene in enumerate(scenes, start=1):
        if not isinstance(raw_scene, (dict, SceneInput)):
            raise PipelineError(f"Scene {idx} is malformed (expected dict or SceneInput).")

        sc_dict = raw_scene.model_dump() if hasattr(raw_scene, "model_dump") else raw_scene
        sc_narration = str(sc_dict.get("narration") or "").strip()
        if not sc_narration:
            raise PipelineError(f"Scene {idx} has missing or empty narration.")
        scene_narrations.append(sc_narration)

        beats = sc_dict.get("visual_beats")
        if not isinstance(beats, list) or len(beats) == 0:
            raise PipelineError(f"Scene {idx} has missing or empty visual_beats array.")

        scene_beat_narrations: list[str] = []
        for b_idx, raw_beat in enumerate(beats, start=1):
            if not isinstance(raw_beat, (dict, VisualBeat)):
                raise PipelineError(f"Scene {idx} beat {b_idx} is malformed (expected dict or VisualBeat).")
            b_dict = raw_beat.model_dump() if hasattr(raw_beat, "model_dump") else raw_beat
            b_id = b_dict.get("id")
            if not b_id or not str(b_id).strip():
                raise PipelineError(f"Scene {idx} beat {b_idx} is missing required 'id'.")

            b_narration = str(b_dict.get("narration_text") or "").strip()
            if b_narration:
                has_any_beat_narration = True
                scene_beat_narrations.append(b_narration)
                all_beat_narrations.append(b_narration)

        # If this scene's beats define narration_text fragments, verify their combination matches scene narration
        if scene_beat_narrations:
            joined_sc_beats = " ".join(scene_beat_narrations)
            norm_sc_beats = normalize_for_comparison(joined_sc_beats)
            norm_sc = normalize_for_comparison(sc_narration)
            if norm_sc_beats != norm_sc:
                diff = find_first_difference(norm_sc_beats, norm_sc)
                raise PipelineError(
                    f"Scene {idx} beat narrations do not reproduce scene narration verbatim. {diff}"
                )

    # Validate combined scene narration against authoritative script
    joined_scenes = " ".join(scene_narrations)
    norm_scenes = normalize_for_comparison(joined_scenes)
    if norm_scenes != norm_script:
        diff = find_first_difference(norm_scenes, norm_script)
        raise PipelineError(
            f"Combined scene narrations do not reproduce authoritative script narration verbatim. {diff}"
        )

    # Validate combined beat narration against authoritative script
    if has_any_beat_narration:
        joined_beats = " ".join(all_beat_narrations)
        norm_beats = normalize_for_comparison(joined_beats)
        if norm_beats != norm_script:
            diff = find_first_difference(norm_beats, norm_script)
            raise PipelineError(
                f"Combined beat narrations do not reproduce authoritative script narration verbatim. {diff}"
            )

    # Validate motion plans across all beats
    for idx, raw_scene in enumerate(scenes, start=1):
        sc_dict = raw_scene.model_dump() if hasattr(raw_scene, "model_dump") else raw_scene
        beats = sc_dict.get("visual_beats") or []
        for b_idx, raw_beat in enumerate(beats, start=1):
            b_dict = raw_beat.model_dump() if hasattr(raw_beat, "model_dump") else raw_beat
            raw_motion = b_dict.get("motion")
            if require_motion and raw_motion is None:
                raise PipelineError(
                    f"Scene {idx} beat {b_idx} is missing required 'motion' plan. "
                    "Every visual beat must explicitly specify movement and intensity."
                )
            if raw_motion is not None:
                if not isinstance(raw_motion, (dict, BeatMotionPlan)):
                    raise PipelineError(
                        f"Scene {idx} beat {b_idx} has invalid motion plan (expected dict or BeatMotionPlan)."
                    )
                try:
                    BeatMotionPlan.model_validate(raw_motion)
                except Exception as e:
                    raise PipelineError(
                        f"Scene {idx} beat {b_idx} has invalid motion plan: {e}"
                    ) from e


def classify_storyboard_changes(
    old_output: dict[str, Any] | None,
    new_output: dict[str, Any] | None,
) -> Literal["no_op", "motion_only", "audio_only", "motion_and_audio_only", "non_motion"]:
    """Classify the scope of changes between two storyboard output payloads.

    Returns:
        - "no_op": Outputs are semantically identical; no changes detected.
        - "motion_only": Modifications affect only VisualBeat.motion.
          Images, voiceover, narration alignment, and audio remain valid; only render/subtitles invalidate.
        - "audio_only": Modifications affect only audio_intentions or resolved_audio_plan.
          Script, images, voiceover, narration alignment, and visual motion remain valid.
        - "motion_and_audio_only": Modifications affect both VisualBeat.motion and audio planning,
          while images, voiceover, narration alignment, and visual prompts remain completely valid.
        - "non_motion": Changes affect narration, prompts, framing, timing, scene/beat count,
          or visual style presets, requiring full downstream invalidation.
    """
    if old_output is None and new_output is None:
        return "no_op"
    if old_output is None or new_output is None:
        return "non_motion"

    def _extract_scenes(output: dict[str, Any]) -> list[dict[str, Any]] | None:
        if not isinstance(output, dict):
            return None
        sb = output.get("storyboard")
        if isinstance(sb, dict) and "scenes" in sb and isinstance(sb["scenes"], list):
            return sb["scenes"]
        if "scenes" in output and isinstance(output["scenes"], list):
            return output["scenes"]
        return None

    def _extract_style_info(output: dict[str, Any]) -> tuple[Any, Any]:
        if not isinstance(output, dict):
            return None, None
        sb = output.get("storyboard")
        if isinstance(sb, dict):
            return sb.get("visual_style_id"), sb.get("visual_style_snapshot")
        return output.get("visual_style_id"), output.get("visual_style_snapshot")

    # If visual style changed, images must regenerate
    old_style_id, old_style_snap = _extract_style_info(old_output)
    new_style_id, new_style_snap = _extract_style_info(new_output)
    if (new_style_id is not None or new_style_snap is not None) and (
        old_style_id != new_style_id or old_style_snap != new_style_snap
    ):
        return "non_motion"

    old_scenes = _extract_scenes(old_output)
    new_scenes = _extract_scenes(new_output)

    if old_scenes is None and new_scenes is None:
        return "no_op" if old_output == new_output else "non_motion"
    if old_scenes is None or new_scenes is None:
        return "non_motion"
    if len(old_scenes) != len(new_scenes):
        return "non_motion"

    def _normalize_motion(m: Any) -> dict[str, Any] | None:
        if m is None:
            return None
        if isinstance(m, BeatMotionPlan):
            return m.model_dump()
        if isinstance(m, dict):
            try:
                return BeatMotionPlan.model_validate(m).model_dump()
            except Exception:
                return m
        return None

    has_motion_change = False

    for s_idx, (s_old, s_new) in enumerate(zip(old_scenes, new_scenes)):
        if not isinstance(s_old, (dict, SceneInput)) or not isinstance(s_new, (dict, SceneInput)):
            return "non_motion"
        so = s_old.model_dump() if hasattr(s_old, "model_dump") else dict(s_old)
        sn = s_new.model_dump() if hasattr(s_new, "model_dump") else dict(s_new)

        # Compare scene-level non-beat fields
        ignored_scene_keys = {"visual_beats", "beats", "total_visual_beats"}
        all_scene_keys = (set(so.keys()) | set(sn.keys())) - ignored_scene_keys
        for k in all_scene_keys:
            if so.get(k) != sn.get(k):
                return "non_motion"

        # Compare visual beats within the scene
        beats_old = so.get("visual_beats") or so.get("beats") or []
        beats_new = sn.get("visual_beats") or sn.get("beats") or []
        if not isinstance(beats_old, list) or not isinstance(beats_new, list):
            return "non_motion"
        if len(beats_old) != len(beats_new):
            return "non_motion"

        for b_idx, (b_old, b_new) in enumerate(zip(beats_old, beats_new)):
            if not isinstance(b_old, (dict, VisualBeat)) or not isinstance(b_new, (dict, VisualBeat)):
                return "non_motion"
            bo = b_old.model_dump() if hasattr(b_old, "model_dump") else dict(b_old)
            bn = b_new.model_dump() if hasattr(b_new, "model_dump") else dict(b_new)

            # Compare non-motion fields of the beat
            ignored_beat_keys = {"motion", "camera"}
            all_beat_keys = (set(bo.keys()) | set(bn.keys())) - ignored_beat_keys
            for k in all_beat_keys:
                val_old = bo.get(k)
                val_new = bn.get(k)
                # If final_prompt is omitted in bn but visual_description is identical, treat as unchanged
                if k == "final_prompt" and val_new is None and val_old is not None:
                    if bo.get("visual_description") == bn.get("visual_description"):
                        continue
                if val_old != val_new:
                    return "non_motion"

            # Compare motion
            m_old = _normalize_motion(bo.get("motion"))
            m_new = _normalize_motion(bn.get("motion"))
            if m_old != m_new:
                has_motion_change = True

    def _normalize_audio_plan_for_diff(plan: Any) -> Any:
        if not isinstance(plan, dict):
            return plan
        # Ignore volatile bookkeeping fields (resolved_at, reused_previous_selection, selection_rationale)
        # so deterministic reuse of the exact same asset/checksum/playback plan classifies as no_op.
        norm = {k: v for k, v in plan.items() if k != "resolved_at"}
        if isinstance(norm.get("items"), list):
            norm["items"] = [
                {
                    ik: iv
                    for ik, iv in it.items()
                    if ik not in ("reused_previous_selection", "selection_rationale", "selected_asset_summary")
                }
                if isinstance(it, dict)
                else it
                for it in norm["items"]
            ]
        return norm

    def _extract_audio_fields(output: dict[str, Any]) -> tuple[Any, Any]:
        if not isinstance(output, dict):
            return None, None
        sb = output.get("storyboard")
        if isinstance(sb, dict):
            return sb.get("audio_intentions"), _normalize_audio_plan_for_diff(sb.get("resolved_audio_plan"))
        return output.get("audio_intentions"), _normalize_audio_plan_for_diff(output.get("resolved_audio_plan"))

    old_audio_intents, old_audio_plan = _extract_audio_fields(old_output)
    new_audio_intents, new_audio_plan = _extract_audio_fields(new_output)
    has_audio_change = (old_audio_intents != new_audio_intents) or (old_audio_plan != new_audio_plan)

    if has_motion_change and has_audio_change:
        return "motion_and_audio_only"
    if has_motion_change:
        return "motion_only"
    if has_audio_change:
        return "audio_only"
    return "no_op"


def validate_storyboard_soft_checks(
    scenes: list[SceneInput | dict[str, Any]],
    script_narration: str,
    subject_anchor: str = "",
    visual_style: str = "",
    environment_anchor: str = "",
    target_duration: float | int | None = None,
) -> list[str]:
    """Execute code-side soft checks on the generated storyboard scenes.

    Returns a list of warning messages for any failed checks.
    """
    warnings: list[str] = []

    if not scenes:
        warnings.append("Storyboard contains zero scenes.")
        return warnings

    # Helper to extract scene fields uniformly
    def get_field(scene: SceneInput | dict[str, Any], field: str) -> Any:
        if isinstance(scene, dict):
            return scene.get(field, "")
        return getattr(scene, field, "")

    # 1. Narration equality check: joined scene narrations must equal script narration
    scene_narrations = [get_field(s, "narration") for s in scenes]
    joined_narration = " ".join(n.strip() for n in scene_narrations if n.strip())
    norm_joined = normalize_for_comparison(joined_narration)
    norm_script = normalize_for_comparison(script_narration)

    if norm_joined != norm_script:
        diff_info = find_first_difference(norm_joined, norm_script)
        warnings.append(
            f"Scene narrations joined do not reproduce the script narration exactly. {diff_info}"
        )

    # 3. Subject anchor checks
    if not subject_anchor or not subject_anchor.strip():
        warnings.append("Subject anchor is empty.")
    else:
        anchor_str = subject_anchor.strip()
        if len(anchor_str) > 250:
            warnings.append(
                f"Subject anchor length is {len(anchor_str)} chars (target: at most 250 chars)."
            )

        # Lenient sentence count (split on terminal punctuation followed by space + capital letter)
        anchor_sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", anchor_str)
            if s.strip()
        ]
        if len(anchor_sentences) > 2:
            warnings.append(
                f"Subject anchor has {len(anchor_sentences)} sentences (target: at most 2 sentences)."
            )

        # Forbidden words in subject_anchor (whole words only)
        forbidden_anchor = detect_forbidden_prompt_words(anchor_str)
        if forbidden_anchor:
            warnings.append(
                f"Subject anchor contains forbidden whole words: {forbidden_anchor}."
            )

    # 3b. Environment anchor checks (optional)
    if environment_anchor and environment_anchor.strip():
        env_str = environment_anchor.strip()
        if len(env_str) > 250:
            warnings.append(
                f"Environment anchor length is {len(env_str)} chars (target: at most 250 chars)."
            )
        forbidden_env = detect_forbidden_prompt_words(env_str)
        if forbidden_env:
            warnings.append(
                f"Environment anchor contains forbidden whole words: {forbidden_env}."
            )

    # 4. Check that at least one scene uses the subject anchor
    has_anchor = any(bool(get_field(s, "uses_anchor")) for s in scenes)
    if not has_anchor:
        warnings.append("No scenes have uses_anchor set to true (target: at least one scene).")

    # 5. Overall storyboard shot diversity check
    if len(scenes) >= 8:
        unique_shots = set()
        for s in scenes:
            st = get_field(s, "shot_type")
            if st:
                unique_shots.add(st)
            else:
                s_beats = get_field(s, "visual_beats")
                if s_beats and isinstance(s_beats, list) and len(s_beats) > 0:
                    b0 = s_beats[0]
                    b0_st = b0.get("shot_type") if isinstance(b0, dict) else getattr(b0, "shot_type", None)
                    if b0_st:
                        unique_shots.add(b0_st)
        if len(unique_shots) < 4:
            warnings.append(
                f"[Advisory] Storyboard uses only {len(unique_shots)} distinct shot types across {len(scenes)} scenes "
                f"(target: at least 4 distinct shot types for visual diversity)."
            )

    # 6. Per-scene duration, image_prompt, shot_type, diversity, and final_prompt checks
    prev_shot_type: str | None = None
    prev_scene: SceneInput | dict[str, Any] | None = None
    prev_prompt_val: str | None = None
    prev_fp_val: str | None = None

    for idx, s in enumerate(scenes, start=1):
        narr = get_field(s, "narration")
        beats = get_field(s, "visual_beats")
        first_b = beats[0] if isinstance(beats, list) and len(beats) > 0 else None
        first_b_dict = first_b if isinstance(first_b, dict) else (first_b.model_dump() if hasattr(first_b, "model_dump") else {})

        img_prompt = get_field(s, "image_prompt") or first_b_dict.get("visual_description") or first_b_dict.get("image_prompt", "")
        shot_type = get_field(s, "shot_type") or first_b_dict.get("shot_type", "")
        final_prompt = get_field(s, "final_prompt") or first_b_dict.get("final_prompt", "")
        camera_angle = get_field(s, "camera_angle") or first_b_dict.get("camera_angle", "")
        focal_point = get_field(s, "focal_point") or first_b_dict.get("focal_point", "")
        visual_technique = get_field(s, "visual_technique") or first_b_dict.get("visual_technique", "")
        sc_intent = get_field(s, "visual_intent") or first_b_dict.get("visual_intent", "")
        uses_anchor_flag = bool(get_field(s, "uses_anchor"))

        # Image prompt checks (scene-level backwards compatibility)
        if img_prompt is not None and str(img_prompt).strip() == "":
            warnings.append(f"Scene {idx} image prompt is empty.")
        elif img_prompt and len(str(img_prompt)) > MAX_IMAGE_PROMPT_LENGTH:
            warnings.append(
                f"Scene {idx} image prompt length is {len(str(img_prompt))} chars (target: at most {MAX_IMAGE_PROMPT_LENGTH} chars)."
            )
        if img_prompt:
            forbidden = detect_forbidden_prompt_words(str(img_prompt))
            if forbidden:
                warnings.append(
                    f"Scene {idx} image prompt contains forbidden whole words: {forbidden}."
                )

        # Visual intent check: explicit and valid
        if not sc_intent or sc_intent not in ALLOWED_VISUAL_INTENTS:
            warnings.append(
                f"Scene {idx} has missing or invalid visual_intent '{sc_intent}'. Must be one of: {ALLOWED_VISUAL_INTENTS}."
            )

        # Visual technique check: explicit and valid
        if visual_technique and visual_technique not in ALLOWED_VISUAL_TECHNIQUES:
            warnings.append(
                f"Scene {idx} has missing or invalid visual_technique '{visual_technique}'. Must be one of: {ALLOWED_VISUAL_TECHNIQUES}."
            )

        # Natural grammatical boundary checks
        word_count = len(narr.split())
        narr_str = str(narr).strip()
        if narr_str:
            if word_count < 3 and len(scenes) > 1:
                warnings.append(
                    f"Scene {idx} narration has only {word_count} words ({narr_str!r}), creating an awkward fragment. Keep clauses complete."
                )

            # Check for dangling words at the end of the scene (e.g. "and", "or", "of", "to")
            if idx < len(scenes):
                last_m = re.search(r"\b([a-zA-Z]+)[^\w\s]*$", narr_str)
                if last_m:
                    last_w = last_m.group(1).lower()
                    if last_w in DANGLING_BOUNDARY_WORDS:
                        warnings.append(
                            f"Scene {idx} narration ends on dangling word '{last_w}'. Split narration at natural grammatical boundaries."
                        )

        # Shot type variety check: neighbouring scenes advisory
        if prev_shot_type is not None and shot_type == prev_shot_type:
            warnings.append(
                f"[Advisory] Scenes {idx-1} and {idx} have identical shot type '{shot_type}'."
            )
        prev_shot_type = shot_type

        # Visual diversity check: neighbouring scenes advisory
        if prev_scene is not None:
            prev_prompt = str(prev_prompt_val or "")
            curr_prompt = str(img_prompt or "")

            prev_words = {
                w.lower()
                for w in re.findall(r"\b[A-Za-z]{4,}\b", prev_prompt)
                if w.lower() not in DIVERSITY_STOPWORDS
            }
            curr_words = {
                w.lower()
                for w in re.findall(r"\b[A-Za-z]{4,}\b", curr_prompt)
                if w.lower() not in DIVERSITY_STOPWORDS
            }

            if prev_words and curr_words:
                common_words = prev_words & curr_words
                union_words = prev_words | curr_words
                jaccard = len(common_words) / len(union_words) if union_words else 0.0

                if len(common_words) >= 4 and jaccard >= 0.5:
                    sorted_common = sorted(list(common_words))
                    warnings.append(
                        f"[Advisory] Scenes {idx-1} and {idx} have suspiciously repetitive visual subjects "
                        f"({', '.join(sorted_common[:6])}). Vary the visual subject, perspective, or technique."
                    )

            prev_fp = str(prev_fp_val or "").strip().lower()
            curr_fp = str(focal_point or "").strip().lower()
            if prev_fp and curr_fp and prev_fp == curr_fp:
                warnings.append(
                    f"[Advisory] Scenes {idx-1} and {idx} have identical visual focal point '{curr_fp}'. "
                    f"Advance the visual beat to a new subject or detail."
                )

        prev_scene = s
        prev_prompt_val = str(img_prompt or "")
        prev_fp_val = str(focal_point or "")

        # Final prompt check: non-empty and sensible length limit (compose if missing)
        resolved_final_prompt = final_prompt
        if not resolved_final_prompt:
            resolved_final_prompt = compose_final_prompt(
                scene=s,
                subject_anchor=subject_anchor,
                visual_style=visual_style,
                environment_anchor=environment_anchor,
            )

        if not resolved_final_prompt or not str(resolved_final_prompt).strip():
            warnings.append(f"Scene {idx} final prompt is empty.")
        elif len(str(resolved_final_prompt)) > MAX_FINAL_PROMPT_LENGTH:
            warnings.append(
                f"Scene {idx} final prompt length is {len(str(resolved_final_prompt))} chars (target: at most {MAX_FINAL_PROMPT_LENGTH} chars)."
            )

        # Visual beats checks: mandatory and canonical
        beats = get_field(s, "visual_beats")
        if not beats or not isinstance(beats, list) or len(beats) == 0:
            warnings.append(
                f"Scene {idx} has missing or empty visual_beats array. Every scene must contain at least one visual beat."
            )
        else:
            if len(beats) > 6:
                warnings.append(
                    f"[Advisory] Scene {idx} contains {len(beats)} visual beats."
                )
            for b_idx, b in enumerate(beats, start=1):
                b_order = b.get("order") if isinstance(b, dict) else getattr(b, "order", b_idx)
                if b_order != b_idx:
                    warnings.append(
                        f"Scene {idx} visual beat {b_idx} has non-sequential order {b_order} (expected {b_idx})."
                    )
                b_desc = b.get("visual_description") or b.get("image_prompt") if isinstance(b, dict) else (getattr(b, "visual_description", "") or getattr(b, "image_prompt", ""))
                if not b_desc or not str(b_desc).strip():
                    warnings.append(f"Scene {idx} visual beat {b_idx} has an empty visual_description.")
                elif len(str(b_desc)) > MAX_IMAGE_PROMPT_LENGTH:
                    warnings.append(
                        f"Scene {idx} visual beat {b_idx} description length is {len(str(b_desc))} chars (target: at most {MAX_IMAGE_PROMPT_LENGTH} chars)."
                    )
                b_intent = b.get("visual_intent") if isinstance(b, dict) else getattr(b, "visual_intent", None)
                if not b_intent or b_intent not in ALLOWED_VISUAL_INTENTS:
                    warnings.append(
                        f"Scene {idx} visual beat {b_idx} has missing or invalid visual_intent '{b_intent}'. Must be one of: {ALLOWED_VISUAL_INTENTS}."
                    )
                b_tech = b.get("visual_technique") if isinstance(b, dict) else getattr(b, "visual_technique", None)
                if b_tech and b_tech not in ALLOWED_VISUAL_TECHNIQUES:
                    warnings.append(
                        f"Scene {idx} visual beat {b_idx} has missing or invalid visual_technique '{b_tech}'. Must be one of: {ALLOWED_VISUAL_TECHNIQUES}."
                    )
                b_strat = b.get("image_strategy") if isinstance(b, dict) else getattr(b, "image_strategy", "")
                if b_strat and b_strat not in ALLOWED_IMAGE_STRATEGIES:
                    warnings.append(
                        f"Scene {idx} visual beat {b_idx} has invalid image_strategy '{b_strat}'."
                    )
                b_narr = b.get("narration_text") if isinstance(b, dict) else getattr(b, "narration_text", "")
                if b_narr:
                    b_wc = len(str(b_narr).split())
                    if b_wc > 18:
                        warnings.append(
                            f"[Advisory] Scene {idx} visual beat {b_idx} narration has {b_wc} words (~{round(b_wc/WORDS_PER_SECOND, 1)}s hold); consider adding an additional visual beat."
                        )

                # Objective structured-output motion verification
                b_motion = b.get("motion") if isinstance(b, dict) else getattr(b, "motion", None)
                if b_motion is None:
                    warnings.append(
                        f"Scene {idx} visual beat {b_idx} is missing explicit camera motion plan. Must specify canonical motion with movement and intensity."
                    )
                elif isinstance(b_motion, dict):
                    if not b_motion.get("movement") or not b_motion.get("intensity"):
                        warnings.append(
                            f"Scene {idx} visual beat {b_idx} motion plan is missing required movement or intensity."
                        )
                elif isinstance(b_motion, BeatMotionPlan):
                    if not b_motion.movement or not b_motion.intensity:
                        warnings.append(
                            f"Scene {idx} visual beat {b_idx} motion plan is missing required movement or intensity."
                        )

    # Cross-beat distinctness & uniqueness checks across consecutive visual beats
    all_storyboard_beats: list[tuple[int, int, Any]] = []
    for s_idx, s in enumerate(scenes, start=1):
        s_beats = get_field(s, "visual_beats")
        if isinstance(s_beats, list):
            for b_idx, b in enumerate(s_beats, start=1):
                all_storyboard_beats.append((s_idx, b_idx, b))

    for i in range(len(all_storyboard_beats) - 1):
        s_idx_1, b_idx_1, b1 = all_storyboard_beats[i]
        s_idx_2, b_idx_2, b2 = all_storyboard_beats[i + 1]

        def _b_get(beat: Any, key: str, default: Any = "") -> Any:
            if isinstance(beat, dict):
                return beat.get(key, default)
            return getattr(beat, key, default)

        sid1 = _b_get(b1, "source_image_id")
        sid2 = _b_get(b2, "source_image_id")

        # Flag repeated image IDs between consecutive visual beats
        if sid1 and sid2 and str(sid1).strip() == str(sid2).strip():
            warnings.append(
                f"Consecutive visual beats (scene {s_idx_1} beat {b_idx_1} and scene {s_idx_2} beat {b_idx_2}) "
                f"share the same image ID '{sid1}'. Visual beats must not reuse the same image."
            )

        # Check prompt distinctness between consecutive beats
        desc1 = str(_b_get(b1, "visual_description", "")).strip().lower()
        desc2 = str(_b_get(b2, "visual_description", "")).strip().lower()
        if desc1 and desc2 and desc1 == desc2:
            warnings.append(
                f"[Advisory] Consecutive visual beats (scene {s_idx_1} beat {b_idx_1} and scene {s_idx_2} beat {b_idx_2}) "
                "have identical visual descriptions. Vary perspective, camera angle, composition, and action."
            )

    return warnings


# Narrative visual beats used for deterministic mock storyboard generation
MOCK_VISUAL_BEATS: tuple[dict[str, Any], ...] = (
    {
        "purpose": "Establish subject and scale",
        "shot_type": "aerial",
        "camera_angle": "high-angle aerial",
        "technique": "cinematic_illustration",
        "focal_point": "subject soaring above cloudscape",
        "prompt": "Wide aerial establishing shot capturing the primary subject high above rolling sunset clouds",
        "uses_anchor": False,
        "motion": {
            "movement": "push_in",
            "intensity": "subtle",
            "focal_x": 0.50,
            "focal_y": 0.40,
        },
    },
    {
        "purpose": "Direct attention to specific focus",
        "shot_type": "medium",
        "camera_angle": "exterior 45-degree angle",
        "technique": "cinematic_illustration",
        "focal_point": "highlighted passenger window array",
        "prompt": "Exterior medium framing directing viewer focus towards the key component with focused illumination",
        "uses_anchor": True,
        "motion": {
            "movement": "push_in",
            "intensity": "subtle",
            "focal_x": 0.50,
            "focal_y": 0.42,
        },
    },
    {
        "purpose": "Reveal tiny detail and texture",
        "shot_type": "macro",
        "camera_angle": "extreme close-up 90-degree",
        "technique": "physical_close_up",
        "focal_point": "miniature bleed opening and texture",
        "prompt": "Macro extreme close-up revealing fine physical detail and miniature circular opening in clear material",
        "uses_anchor": True,
        "motion": {
            "movement": "pull_out",
            "intensity": "moderate",
            "focal_x": 0.50,
            "focal_y": 0.45,
        },
    },
    {
        "purpose": "Interior passenger perspective",
        "shot_type": "interior",
        "camera_angle": "passenger-perspective eye-level",
        "technique": "cinematic_illustration",
        "focal_point": "cabin frame looking outward",
        "prompt": "First-person passenger perspective from inside cabin looking past contoured bezel to distant sky",
        "uses_anchor": False,
        "motion": {
            "movement": "push_in",
            "intensity": "subtle",
            "focal_x": 0.50,
            "focal_y": 0.42,
        },
    },
    {
        "purpose": "Explain construction and layers",
        "shot_type": "cutaway",
        "camera_angle": "isometric technical cutaway",
        "technique": "cutaway",
        "focal_point": "three distinct separated layer assembly",
        "prompt": "Exploded technical cutaway diagram illustrating the three distinct structural layers in separation",
        "uses_anchor": False,
        "motion": {
            "movement": "static",
            "intensity": "subtle",
            "focal_x": 0.50,
            "focal_y": 0.42,
        },
    },
    {
        "purpose": "Schematic diagram of functional forces",
        "shot_type": "diagram",
        "camera_angle": "side cross-section schematic",
        "technique": "diagram",
        "focal_point": "directional flow arrows balancing pressure",
        "prompt": "Cross-section schematic diagram illustrating dynamic pressure balance with directional flow arrows",
        "uses_anchor": False,
        "motion": {
            "movement": "static",
            "intensity": "subtle",
            "focal_x": 0.50,
            "focal_y": 0.42,
        },
    },
    {
        "purpose": "Proof of real-world operation",
        "shot_type": "close-up",
        "camera_angle": "low-angle close-up",
        "technique": "cinematic_illustration",
        "focal_point": "crystal clear surface resisting frost",
        "prompt": "Detailed close-up demonstrating clear unblemished surface remaining free of frost in subzero air",
        "uses_anchor": True,
        "motion": {
            "movement": "push_in",
            "intensity": "subtle",
            "focal_x": 0.50,
            "focal_y": 0.42,
        },
    },
    {
        "purpose": "Visual closure and resolution",
        "shot_type": "wide",
        "camera_angle": "wide cinematic horizon",
        "technique": "cinematic_illustration",
        "focal_point": "peaceful horizon in twilight sunset",
        "prompt": "Cinematic wide composition with warm twilight rim lighting bringing elegant visual closure",
        "uses_anchor": False,
        "motion": {
            "movement": "push_in",
            "intensity": "subtle",
            "focal_x": 0.50,
            "focal_y": 0.40,
        },
    },
)


def _has_unnegated_hazard(text: str) -> bool:
    """Check whether text contains a hazard/danger term that is not negated by 'not', 'never', 'no', etc."""
    hazard_terms = (
        "danger",
        "dangerous",
        "warning",
        "fatal",
        "risk",
        "risky",
        "caution",
        "hazard",
        "hazardous",
        "disaster",
        "critical",
    )
    for match in re.finditer(r"\b(" + "|".join(hazard_terms) + r")\b", text):
        start = match.start()
        preceding = text[max(0, start - 30) : start].strip()
        # If preceded by negation (e.g. "not", "never", "no", "is not", "was not", "isn't", "aren't")
        if re.search(r"\b(not|never|no|isn't|isnt|aren't|arent|wasn't|weren't)\b(?:\s+\w+){0,2}\s*$", preceding):
            continue
        return True
    return False


def _generate_mock_visual_beats_for_scene(
    chunk: str, scene_idx: int, beat: dict[str, Any]
) -> list[VisualBeat]:
    """Break scene narration into meaningful, emotion-aware visual beats (2–5 seconds pacing)."""
    words = chunk.split()
    total_words = len(words)

    # 1. Determine slices
    slices: list[str] = []
    if total_words <= 6:
        slices = [chunk]
    elif total_words <= 13:
        # Split into 2 beats around mid
        mid = total_words // 2
        punct_match = None
        for m in re.finditer(r"([,;:—–?!])\s+", chunk):
            idx = len(chunk[: m.end()].split())
            if 3 <= idx <= total_words - 3:
                punct_match = m
                break
        if punct_match:
            split_pos = punct_match.end()
            p1 = chunk[:split_pos].strip()
            p2 = chunk[split_pos:].strip()
            if p1 and p2:
                slices = [p1, p2]
        if not slices:
            p1 = " ".join(words[:mid])
            p2 = " ".join(words[mid:])
            slices = [p1, p2]
    else:
        # 14+ words: split into 2 or 3 beats
        punct_matches = list(re.finditer(r"([,;:—–?!])\s+", chunk))
        valid_puncts = [
            m for m in punct_matches
            if 4 <= len(chunk[: m.end()].split()) <= total_words - 4
        ]
        if len(valid_puncts) >= 2:
            m1 = valid_puncts[0]
            m2 = valid_puncts[-1]
            p1 = chunk[: m1.end()].strip()
            p2 = chunk[m1.end() : m2.end()].strip()
            p3 = chunk[m2.end() :].strip()
            if p1 and p2 and p3:
                slices = [p1, p2, p3]
        elif len(valid_puncts) == 1:
            m = valid_puncts[0]
            p1 = chunk[: m.end()].strip()
            p2 = chunk[m.end() :].strip()
            slices = [p1, p2]
        else:
            third = total_words // 3
            if total_words >= 16:
                p1 = " ".join(words[:third])
                p2 = " ".join(words[third : 2 * third])
                p3 = " ".join(words[2 * third :])
                slices = [p1, p2, p3]
            else:
                mid = total_words // 2
                slices = [" ".join(words[:mid]), " ".join(words[mid:])]

    # 2. Assign emotion-aware and varied visual attributes to each beat
    beats_out: list[VisualBeat] = []
    focal_base = beat.get("focal_point", "key subject")
    raw_tech_base = beat.get("technique") or "cinematic_illustration"
    technique_base: VisualTechniqueType = raw_tech_base if raw_tech_base in ALLOWED_VISUAL_TECHNIQUES else "cinematic_illustration"

    for b_idx, p_text in enumerate(slices, start=1):
        p_lower = p_text.lower()

        # Emotion-aware storytelling detection
        if "?" in p_text or any(k in p_lower for k in ("why", "how", "what if", "ever wonder", "mystery", "puzzling", "what happens next")):
            purpose = "Question curiosity: explore the puzzle"
            if b_idx == 1:
                shot = "medium"
                angle = "eye-level"
                focal = "curious thinking character with glowing question mark"
                prompt = f"Stylized thinking character with curious expression looking upward toward glowing question mark iconography in atmospheric lighting, exploring {focal_base}"
            elif b_idx == 2:
                shot = "close-up"
                angle = "low-angle hero"
                focal = "curious character tilting head examining puzzle"
                prompt = f"Close-up of curious character tilting head with glowing question mark reflection, intently examining {focal_base}"
            else:
                shot = "top-down"
                angle = "top-down flat lay"
                focal = "thinking silhouette surrounded by question cues"
                prompt = f"Top-down isometric view of thinking character silhouette surrounded by glowing curiosity question marks around {focal_base}"
            tech = "cinematic_illustration"
        elif any(k in p_lower for k in ("actually", "shocking", "surprising", "unexpected", "suddenly", "unbelievable", "twist", "jaw-drop", "won't believe", "wont believe", "believe it or not")):
            purpose = "Surprise reaction: sudden dramatic reveal"
            if b_idx == 1:
                shot = "close-up"
                angle = "low-angle hero"
                focal = "surprised character with wide eyes in dramatic lighting"
                prompt = f"Close-up of stylized character with wide eyes and shocked expression, dramatic reveal with high contrast rim lighting highlighting {focal_base}"
            elif b_idx == 2:
                shot = "extreme-close-up"
                angle = "eye-level"
                focal = "astonished reaction revealing unexpected truth"
                prompt = f"Extreme close-up of astonished character reaction with dramatic spotlight reveal uncovering {focal_base}"
            else:
                shot = "wide"
                angle = "low-angle"
                focal = "dramatic wide perspective of sudden reveal"
                prompt = f"Wide dramatic perspective of astonished character stepping back in surprise from {focal_base}"
            tech = "cinematic_illustration"
        elif any(k in p_lower for k in ("wrong", "myth", "mistake", "assume", "assumed", "lie", "false", "misconception", "fail")):
            purpose = "Misconception contrast: highlight the mistake"
            if b_idx == 1:
                shot = "medium"
                angle = "top-down flat lay"
                focal = "confused character with prominent red cross symbol"
                prompt = f"Confused stylized character scratching head beside a prominent red cross wrong-answer symbol, contrasting assumption with reality of {focal_base}"
            elif b_idx == 2:
                shot = "close-up"
                angle = "eye-level"
                focal = "confused expression pointing at false belief indicator"
                prompt = f"Close-up of confused character pointing toward glowing red X indicator questioning flawed assumption of {focal_base}"
            else:
                shot = "in-context"
                angle = "isometric 45-degree"
                focal = "split comparison showing mistaken belief crossed out"
                prompt = f"Split-screen comparison layout showing the common mistaken belief crossed out in red next to {focal_base}"
            tech = "in_scene_cue"
        elif any(k in p_lower for k in ("discovered", "turns out", "secret", "reveal", "reveals", "found", "eureka", "breakthrough", "solution")):
            purpose = "Discovery reveal: breakthrough eureka moment"
            if b_idx == 1:
                shot = "close-up"
                angle = "isometric 45-degree"
                focal = "excited character with glowing lightbulb moment"
                prompt = f"Excited stylized character with a glowing lightbulb reveal and triumphant breakthrough expression in warm luminous lighting on {focal_base}"
            elif b_idx == 2:
                shot = "medium"
                angle = "low-angle hero"
                focal = "triumphant character pointing at breakthrough lightbulb"
                prompt = f"Medium hero shot of character enthusiastically pointing up at brilliant illuminated breakthrough lightbulb over {focal_base}"
            else:
                shot = "macro"
                angle = "eye-level"
                focal = "glowing filament radiating golden eureka glow"
                prompt = f"Macro detail of glowing filament within lightbulb radiating warm golden eureka glow onto {focal_base}"
            tech = "cinematic_illustration"
        elif _has_unnegated_hazard(p_lower):
            purpose = "Hazard warning: emphasize risk and consequences"
            if b_idx == 1:
                shot = "close-up"
                angle = "low-angle dutch"
                focal = "bold caution hazard badge with alert illumination"
                prompt = f"Bold caution hazard warning badge with glowing amber alert lighting and dramatic shadows indicating impending consequence for {focal_base}"
            elif b_idx == 2:
                shot = "medium"
                angle = "eye-level"
                focal = "concerned character reacting to flashing hazard symbol"
                prompt = f"Medium shot of concerned character reacting to flashing hazard triangle symbols warning against {focal_base}"
            else:
                shot = "macro"
                angle = "low-angle"
                focal = "caution barrier stripes and pulsating warning beacon"
                prompt = f"Macro view of caution barrier stripes and pulsating warning beacon illuminating {focal_base}"
            tech = "in_scene_cue"
        elif any(k in p_lower for k in ("works", "because", "mechanism", "process", "system", "structure", "airflow", "pressure")):
            purpose = "Mechanism demonstration: clear technical explanation"
            if b_idx == 1:
                shot = "cutaway"
                angle = "isometric technical cutaway"
                focal = "detailed cross-section with directional flow arrows"
                prompt = f"Clean technical cutaway diagram revealing internal structure and dynamic directional flow vectors demonstrating the physical mechanism of {focal_base}"
            elif b_idx == 2:
                shot = "cross-section"
                angle = "side cross-section"
                focal = "pressure balance channels and internal components"
                prompt = f"Detailed cross-section view showing pressure balance channels and internal components of {focal_base}"
            else:
                shot = "diagram"
                angle = "isometric 45-degree"
                focal = "schematic diagram tracking airflow pathways"
                prompt = f"Schematic diagram tracking energy transfer vectors and operational airflow pathways through {focal_base}"
            tech = "cutaway"
        else:
            # Fallback contextual progression ensuring variety across beats
            if b_idx == 1:
                purpose = beat.get("purpose", "Establish visual context")
                shot = beat.get("shot_type", "medium")
                angle = beat.get("camera_angle", "eye-level")
                focal = focal_base
                prompt = beat.get("prompt", f"Clear cinematic composition showing {focal_base}")
                tech = technique_base
            elif b_idx == 2:
                purpose = f"Advance visual narrative on {focal_base}"
                shot = "close-up" if beat.get("shot_type") != "close-up" else "macro"
                angle = "top-down" if beat.get("camera_angle") != "top-down" else "isometric 45-degree"
                focal = f"{focal_base} dynamic detail"
                prompt = f"Distinct angle showing {focal_base} in active motion with dynamic framing and high contrast"
                tech = technique_base
            else:
                purpose = f"In-depth perspective of {focal_base}"
                shot = "macro" if beat.get("shot_type") != "macro" else "wide"
                angle = "low-angle hero" if beat.get("camera_angle") != "low-angle hero" else "eye-level"
                focal = f"{focal_base} intricate texture"
                prompt = f"Detailed macro composition revealing intricate texture and physical depth of {focal_base}"
                tech = "physical_close_up" if technique_base != "physical_close_up" else "cinematic_illustration"

        # Visual intent mapping
        p_lower = p_text.lower()
        if "?" in p_text or any(k in p_lower for k in ("why", "how", "what if", "ever wonder", "mystery", "puzzling")):
            intent: VisualIntentType = "establishing" if b_idx == 1 else "human_experience"
        elif any(k in p_lower for k in ("actually", "shocking", "surprising", "suddenly", "twist", "erupt", "burst", "exploded")):
            intent = "action_event"
        elif any(k in p_lower for k in ("wrong", "mistake", "myth", "not true", "misconception", "instead", "mechanism", "diagram", "schematic")):
            intent = "mechanism_explanation"
        elif any(k in p_lower for k in ("tiny", "detail", "close", "macro", "texture", "seedling", "hole")):
            intent = "detail_focus"
        elif any(k in p_lower for k in ("felt", "chill", "starved", "famine", "people", "human", "farmer", "passenger", "community")):
            intent = "human_experience"
        elif b_idx == len(slices) and scene_idx >= 8:
            intent = "narrative_resolution"
        elif b_idx == 1 and scene_idx == 1:
            intent = "establishing"
        else:
            intent = "environmental_context"

        chosen_shot = shot if shot in ALLOWED_SHOT_TYPES else "medium"
        if chosen_shot in ("diagram", "cutaway", "cross-section"):
            b_motion = BeatMotionPlan(movement="static", intensity="subtle", focal_x=0.5, focal_y=0.42)
        elif chosen_shot in ("close-up", "extreme-close-up", "macro"):
            b_motion = BeatMotionPlan(movement="pull_out", intensity="subtle", focal_x=0.5, focal_y=0.42)
        else:
            b_motion = BeatMotionPlan(movement="push_in", intensity="subtle", focal_x=0.5, focal_y=0.42)

        beats_out.append(
            VisualBeat(
                id=f"beat_{scene_idx}_{b_idx}",
                scene_id=str(scene_idx),
                order=b_idx,
                narration_text=p_text,
                visual_description=prompt,
                visual_intent=intent,
                visual_purpose=purpose,
                shot_type=chosen_shot,
                camera_angle=angle,
                focal_point=focal,
                visual_technique=tech,
                image_strategy="new_image",
                source_image_id=f"img_{scene_idx}_{b_idx}",
                motion=b_motion,
            )
        )

    return beats_out


def split_script_for_mock(
    narration: str,
    video_bible_data: dict[str, Any] | None = None,
    creative_direction_data: dict[str, Any] | None = None,
) -> tuple[list[SceneInput], str]:
    """Deterministically split script narration into scenes along sentence/clause boundaries.

    Aims for 8-12 scenes. If fewer than 8 sentences, splits long sentences at commas.
    If the text is too short (<8), produces as many valid scenes as possible without crashing.
    Assigns rotating shot types, clean placeholder image prompts, and sets uses_anchor by scene index
    membership (false for scenes 2 and 5, true for all others).

    When video_bible_data is provided, binds entities, camera directions, and character states.

    Returns:
        tuple of (scenes, subject_anchor)
    """
    raw_text = narration.strip()
    if not raw_text:
        return [], ""

    # Step 1: Split into initial sentences along sentence-ending punctuation
    sentence_matches = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw_text) if s.strip()]
    if not sentence_matches:
        sentence_matches = [raw_text]

    chunks = list(sentence_matches)

    # Step 2: If fewer than 8 chunks (or any chunk exceeds 17 words while < 12 chunks),
    # iteratively split long chunks at natural grammatical clause/phrase boundaries
    while len(chunks) < 8 or (len(chunks) < 12 and any(len(c.split()) > 17 for c in chunks)):
        best_idx = -1
        best_score = -1.0
        best_split_parts: tuple[str, str] | None = None
        need_more_scenes = len(chunks) < 8

        for idx, chunk in enumerate(chunks):
            words = chunk.split()
            min_words_to_split = 8 if need_more_scenes else 18
            if len(words) < min_words_to_split:
                continue

            candidates: list[tuple[float, str, str]] = []
            # Primary candidates: explicit clause punctuation (, ; : — –)
            for match in re.finditer(r"([,;:—–])\s+", chunk):
                split_pos = match.end()
                p1 = chunk[:split_pos].strip()
                p2 = chunk[split_pos:].strip()
                w1 = p1.split()
                w2 = p2.split()
                if len(w1) < 4 or len(w2) < 4:
                    continue

                last_m = re.search(r"\b([a-zA-Z]+)[^\w\s]*$", p1)
                last_w = last_m.group(1).lower() if last_m else ""
                if last_w in DANGLING_BOUNDARY_WORDS:
                    continue

                punct = match.group(1)
                bonus = 10.0 if punct in (";", ":", "—", "–") else 0.0
                if p2.lower().startswith(("and ", "but ", "while ", "because ", "so ", "though ", "which ", "where ")):
                    bonus += 8.0

                balance_penalty = abs(len(w1) - len(w2))
                length_bonus = max(0, len(words) - 16) * 2.0
                score = 50.0 + bonus + length_bonus - balance_penalty
                candidates.append((score, p1, p2))

            # Secondary candidates: unpunctuated clause transitions (e.g. before "while", "because", "until")
            if not candidates:
                for match in re.finditer(
                    r"\s+(?=(?:while|because|until|before|after|where|which|allowing|preventing)\b)",
                    chunk,
                    flags=re.IGNORECASE,
                ):
                    p1 = chunk[: match.start()].strip()
                    p2 = chunk[match.end() :].strip()
                    w1 = p1.split()
                    w2 = p2.split()
                    if len(w1) < 5 or len(w2) < 5:
                        continue
                    last_m = re.search(r"\b([a-zA-Z]+)[^\w\s]*$", p1)
                    last_w = last_m.group(1).lower() if last_m else ""
                    if last_w in DANGLING_BOUNDARY_WORDS:
                        continue
                    balance_penalty = abs(len(w1) - len(w2))
                    score = 35.0 + max(0, len(words) - 16) * 2.0 - balance_penalty
                    candidates.append((score, p1, p2))

            if candidates:
                candidates.sort(key=lambda c: c[0], reverse=True)
                top_score, top_p1, top_p2 = candidates[0]
                if top_score > best_score:
                    best_score = top_score
                    best_idx = idx
                    best_split_parts = (top_p1, top_p2)

        if best_idx != -1 and best_split_parts:
            chunks = (
                chunks[:best_idx]
                + [best_split_parts[0], best_split_parts[1]]
                + chunks[best_idx + 1:]
            )
        else:
            # Cannot find any more natural grammatical splits with >= 4 words on each side
            break

    # Step 3: Merge micro-chunks if any chunk has fewer than 4 words
    merged_any = True
    while merged_any and len(chunks) > 1:
        merged_any = False
        for idx in range(len(chunks)):
            if len(chunks[idx].split()) < 4:
                target_neighbor = idx + 1 if idx < len(chunks) - 1 else idx - 1
                first_i, second_i = min(idx, target_neighbor), max(idx, target_neighbor)
                merged = f"{chunks[first_i]} {chunks[second_i]}"
                chunks = chunks[:first_i] + [merged] + chunks[second_i + 1:]
                merged_any = True
                break

    # Resolve Video Bible entities if available
    char_id = None
    env_id = None
    obj_id = None
    concept_id = None
    if video_bible_data:
        entities = video_bible_data.get("entities") or {}
        if hasattr(entities, "model_dump"):
            entities = entities.model_dump()
        chars = entities.get("characters") or []
        envs = entities.get("environments") or []
        objs = entities.get("objects") or entities.get("objects_and_props") or []
        concepts = entities.get("concepts") or entities.get("concepts_and_diagrams") or []

        allow_char = True
        if creative_direction_data:
            p_cfg = creative_direction_data.get("protagonist_config") or {}
            if hasattr(p_cfg, "model_dump"):
                p_cfg = p_cfg.model_dump()
            if p_cfg.get("human_presence") == "none":
                allow_char = False

        if allow_char and chars:
            char_id = str(chars[0].get("id"))
        if envs:
            env_id = str(envs[0].get("id"))
        if objs:
            obj_id = str(objs[0].get("id"))
        if concepts:
            concept_id = str(concepts[0].get("id"))

    # Step 4: Construct scenes with rotating story beats, shot types, and distinct visual purposes
    scenes: list[SceneInput] = []
    for i, chunk in enumerate(chunks):
        scene_idx = i + 1
        beat = MOCK_VISUAL_BEATS[i % len(MOCK_VISUAL_BEATS)]
        uses_anchor = scene_idx not in (2, 5)

        mock_beats = _generate_mock_visual_beats_for_scene(chunk, scene_idx, beat)

        # Entity binding
        scene_bindings: EntityBindings | None = None
        scene_char_state: CharacterState | None = None
        scene_trans: str = "establishing" if scene_idx == 1 else "same_scene_reframe"
        scene_tech: VisualTechniqueType = beat["technique"]

        if video_bible_data:
            if concept_id and scene_idx == 4:
                # Scene 4 represents a standalone conceptual diagram beat
                scene_tech = "diagram"
                scene_bindings = EntityBindings(
                    character_id=None,
                    environment_id=None,
                    object_ids=[],
                    concept_id=concept_id,
                )
                scene_char_state = None
                scene_trans = "explanatory_cutaway"
            else:
                bound_objs = [obj_id] if (obj_id and scene_idx % 2 == 1) else []
                scene_bindings = EntityBindings(
                    character_id=char_id,
                    environment_id=env_id,
                    object_ids=bound_objs,
                    concept_id=None,
                )
                scene_char_state = (
                    CharacterState(
                        pose_description="Resting in bed with eyes half-closed",
                        expression_description="Drowsy and relaxed",
                        action_in_progress="Drifting off to sleep",
                    )
                    if char_id
                    else None
                )
                if scene_idx == 1:
                    scene_trans = "establishing"
                elif scene_idx == 5 and concept_id:
                    scene_trans = "resolution_return"
                elif scene_idx % 2 == 0:
                    scene_trans = "action_reaction"
                else:
                    scene_trans = "same_scene_reframe"

            for mb in mock_beats:
                mb.entity_bindings = scene_bindings
                mb.character_state = scene_char_state
                mb.transition_from_previous = scene_trans
                if concept_id and scene_idx == 4:
                    mb.visual_technique = "diagram"
                    mb.motion = BeatMotionPlan(movement="static", intensity="subtle")

        scenes.append(
            SceneInput(
                narration=chunk,
                visual_intent=mock_beats[0].visual_intent,
                visual_purpose=mock_beats[0].visual_purpose or beat["purpose"],
                environment=beat.get("environment", ""),
                uses_anchor=uses_anchor,
                visual_beats=mock_beats,
                entity_bindings=scene_bindings,
                character_state=scene_char_state,
                transition_from_previous=scene_trans,
            )
        )

    return scenes, DEFAULT_MOCK_SUBJECT_ANCHOR


def build_storyboard_prompt(
    rules_text: str,
    topic: str,
    script_data: dict[str, Any],
    visual_style: str,
    channel_name: str | None = None,
    channel_niche: str | None = None,
    previous_storyboard: dict[str, Any] | None = None,
    revision_instruction: str | None = None,
    creative_direction_data: dict[str, Any] | None = None,
    video_bible_data: dict[str, Any] | None = None,
) -> str:
    """Assemble the comprehensive prompt including script context, visual style, Video Bible, and revision details."""
    sections: list[str] = [rules_text.strip(), "\n## Video Script to Storyboard"]

    sections.append(f"- **Video Topic**: {topic}")
    title = script_data.get("title")
    if title:
        sections.append(f"- **Title**: {title}")
    hook = script_data.get("hook")
    if hook:
        sections.append(f"- **Opening Hook**: {hook}")

    narration = script_data.get("narration", "")
    sections.append(f"\n### Spoken Script Narration to Split (Reproduce Verbatim):\n{narration}")

    if creative_direction_data:
        sections.append("\n### Approved Creative Direction")
        sections.append(f"- **Format Archetype**: {creative_direction_data.get('format_archetype', '')}")
        sections.append(f"- **Narrative Angle**: {creative_direction_data.get('storytelling_angle', '')}")
        sections.append(f"- **Central Thesis**: {creative_direction_data.get('central_thesis', '')}")
        sections.append(f"- **Tone**: {creative_direction_data.get('tone', '')}")
        protagonist = creative_direction_data.get("protagonist_config", {})
        if isinstance(protagonist, dict):
            sections.append(f"- **Human Presence**: {protagonist.get('human_presence', 'none')}")
            if protagonist.get("archetype_summary"):
                sections.append(f"- **Character Archetype**: {protagonist.get('archetype_summary')}")
        constraints = creative_direction_data.get("creative_constraints", [])
        if constraints:
            sections.append("- **Creative Constraints**:\n  " + "\n  ".join(f"- {c}" for c in constraints))

    if video_bible_data:
        sections.append("\n### Approved Video Bible (Single Source of Truth)")
        entities = video_bible_data.get("entities") or {}
        if hasattr(entities, "model_dump"):
            entities = entities.model_dump()
        art_dir = video_bible_data.get("art_direction") or {}
        if hasattr(art_dir, "model_dump"):
            art_dir = art_dir.model_dump()

        chars = entities.get("characters") or []
        envs = entities.get("environments") or []
        objs = entities.get("objects") or entities.get("objects_and_props") or []
        concepts = entities.get("concepts") or entities.get("concepts_and_diagrams") or []

        sections.append("#### Available Entity Catalog:")
        if chars:
            sections.append("- **Characters**:")
            for c in chars:
                c_anchor = c.get("visual_anchor") or c.get("visual_summary") or c.get("role") or ""
                c_apparel = c.get("apparel_anchor") or c.get("clothing_and_style") or ""
                details = f"{c_anchor}, wearing {c_apparel}" if c_apparel and c_anchor else (c_anchor or c_apparel)
                details_str = f" ({details})" if details else ""
                sections.append(f"  - `{c.get('id')}`: {c.get('name')}{details_str}")
        else:
            sections.append("- **Characters**: None (human_presence is none)")

        if envs:
            sections.append("- **Environments**:")
            for e in envs:
                e_layout = e.get("spatial_layout") or e.get("description") or ""
                layout_str = f" - {e_layout}" if e_layout else ""
                sections.append(f"  - `{e.get('id')}`: {e.get('name')}{layout_str}")

        if objs:
            sections.append("- **Objects & Props**:")
            for o in objs:
                o_desc = o.get("visual_description") or o.get("visual_details") or ""
                o_mat = o.get("material_and_finish") or ""
                details = f"{o_desc}, {o_mat}" if o_mat and o_desc else (o_desc or o_mat)
                details_str = f" ({details})" if details else ""
                sections.append(f"  - `{o.get('id')}`: {o.get('name')}{details_str}")

        if concepts:
            sections.append("- **Concepts & Diagrams**:")
            for cp in concepts:
                cp_analogy = cp.get("visual_analogy") or cp.get("diagram_style") or ""
                cp_expl = cp.get("concept_explained") or ""
                details = f"{cp_analogy}: {cp_expl}" if cp_expl and cp_analogy and cp_analogy != cp_expl else (cp_analogy or cp_expl)
                details_str = f" ({details})" if details else ""
                sections.append(f"  - `{cp.get('id')}`: {cp.get('name')}{details_str}")

        sections.append("\n#### Art Direction:")
        sections.append(f"- **Visual Genre**: {art_dir.get('visual_genre')}")
        sections.append(f"- **Lighting Philosophy**: {art_dir.get('lighting_philosophy')}")
        sections.append(f"- **Rendering Texture**: {art_dir.get('rendering_texture')}")
        sections.append(f"- **Color Palette**: {', '.join(str(p) for p in (art_dir.get('primary_palette_hex') or []))}")
        sections.append(f"- **Negative Anchors**: {', '.join(str(n) for n in (art_dir.get('negative_anchors') or []))}")

        sections.append(
            "\n#### Directorial Intent Instructions:\n"
            "- Bind entities using exact catalog IDs in `entity_bindings`.\n"
            "- Set `camera` framing, angle, and focal point.\n"
            "- If characters exist, specify `character_state` (pose, expression, action).\n"
            "- Motivate transitions using `transition_from_previous`.\n"
            "- For standalone conceptual diagrams, set `concept_id` and leave `character_id` and `environment_id` as null.\n"
            "- You do NOT need to write an `image_prompt`. Application code composes the final prompt from the Video Bible."
        )

        cd_human_presence = (
            creative_direction_data.get("protagonist_config", {}).get("human_presence")
            if creative_direction_data and isinstance(creative_direction_data.get("protagonist_config"), dict)
            else None
        )
        if (not chars) or (str(cd_human_presence).lower() == "none"):
            sections.append(
                "\n> **CRITICAL CHARACTER RULE:** Human presence is NONE. No characters exist in the Video Bible.\n"
                "> You MUST NOT introduce, invent, or name any protagonist, person, or character.\n"
                "> `character_id` and `character_state` must be `null` across all beats.\n"
                "> Use other visual approaches instead: first-person POV, environment details, object close-ups, macro photography, physical phenomena, or conceptual diagrams."
            )

        sections.append(
            "\n> **SCIENTIFIC ACCURACY & UNCERTAINTY RULE:**\n"
            "> Preserve scientific uncertainty from the approved script.\n"
            "> If the script frames an explanation as a hypothesis, leading theory, or possibility (e.g. 'one leading theory', 'scientists believe', 'might be', 'could be', 'we don't fully know yet'), "
            "> DO NOT turn it into an established, absolute fact. Keep visual metaphors and diagram descriptions aligned with the script's epistemic status (e.g. theoretical model, illustrative hypothesis)."
        )

    if channel_name or channel_niche:
        sections.append("\n### Channel Context")
        if channel_name:
            sections.append(f"- **Channel Name**: {channel_name}")
        if channel_niche:
            sections.append(f"- **Niche**: {channel_niche}")

    if visual_style:
        sections.append("\n### Target Visual Style (Context Only)")
        sections.append(
            f"The visual style applied during rendering will be:\n\"{visual_style}\"\n"
            "IMPORTANT: Do NOT include these style descriptors in your image prompts. "
            "Describe ONLY the physical subject, mechanism, or action."
        )

    if previous_storyboard and revision_instruction:
        sections.append("\n## REVISION MODE")
        sections.append(
            "A previous draft of the storyboard exists. Modify ONLY what the revision instruction requests. "
            "Never alter the narration text or scene wording. Keep subject_anchor and every uses_anchor flag "
            "unchanged unless the revision instruction explicitly asks to change them. Preserve scene continuity, "
            "timing, and shot types unless the revision explicitly requests a change."
        )
        sections.append(f"- **Revision Instruction**: {revision_instruction}")
        sections.append(f"- **Previous Storyboard**: {json.dumps(previous_storyboard, indent=2)}")

    sections.append(
        "\n## Instructions\n"
        "Generate a structured storyboard that strictly conforms to the StoryboardLLMOutput schema."
    )

    return "\n".join(sections)


def generate_storyboard_step(
    video: Video,
    prev: dict[str, Any],
    step: VideoStep,
    audio_catalog: Any | None = None,
) -> dict[str, Any]:
    """Pipeline step handler for generating structured video storyboards.

    Signature conforms to pipeline handler interface: (video, prev, step) -> dict.
    """
    # 0. Phase 3F.1 Dedicated AI Audio-Only Planning Regeneration Fast-Path
    if (
        step is not None
        and isinstance(step.output, dict)
        and isinstance(step.output.get("_pending_audio_plan_regeneration"), dict)
    ):
        from app.audio.ai_planner import generate_audio_plan_only

        return generate_audio_plan_only(
            video=video,
            prev=prev,
            step=step,
            pending_request=step.output["_pending_audio_plan_regeneration"],
            audio_catalog=audio_catalog,
        )

    # 1. Acquire DB session if bound to model (clean fallback for CLI)
    db = None
    try:
        db = object_session(video)
    except Exception:
        db = None

    # 2. Extract previous script output (nested shape: prev["script"]["script"])
    script_step = prev.get("script")
    if not isinstance(script_step, dict):
        raise PipelineError("Script step must be completed before generating a storyboard")

    script_data = script_step.get("script")
    if not isinstance(script_data, dict) or not script_data.get("narration"):
        raise PipelineError("Script step must be completed before generating a storyboard")

    script_narration: str = script_data["narration"]

    # Read the Creative Direction projection and Video Bible from upstream pipeline outputs.
    cd_step = prev.get("creative_direction")
    cd_data = cd_step.get("creative_direction") if isinstance(cd_step, dict) else None

    vb_step = prev.get("video_bible")
    vb_data = vb_step.get("video_bible") if isinstance(vb_step, dict) else None

    # 3. Resolve Visual Style & Style Source
    channel = getattr(video, "channel", None)
    channel_settings = getattr(channel, "settings", None) if channel else None
    channel_name = getattr(channel, "name", None) if channel else None
    channel_niche = getattr(channel, "niche", None) if channel else None

    # Authoritative fail-closed visual style resolution:
    # 1. video.visual_style_snapshot (authoritative if valid; raises VisualStyleResolutionError if malformed)
    # 2. video.visual_style_id (safe, version-aware fallback; raises VisualStyleResolutionError if unknown/incompatible)
    # 3. Both NULL: preserve historical Clean 3D behavior (active_preset = None)
    # Note: Never dynamically inherits channel.default_visual_style_id for an existing video.
    from app.styles.registry import canonical_snapshot_hash

    initial_style_id = getattr(video, "visual_style_id", None)
    initial_snapshot_hash = canonical_snapshot_hash(getattr(video, "visual_style_snapshot", None))

    active_preset = resolve_visual_style_preset(
        snapshot=getattr(video, "visual_style_snapshot", None),
        style_id=getattr(video, "visual_style_id", None),
        style_version=getattr(video, "visual_style_version", None),
    )

    visual_style: str
    style_source: Literal["channel", "default", "preset"]
    if active_preset is not None and active_preset.id != "legacy_default":
        anchors_str = ", ".join(active_preset.permanent_prompt_anchors)
        rules_str = (
            f"Linework: {active_preset.rules.linework_and_outlines}. "
            f"Shading: {active_preset.rules.color_and_shading}."
        )
        visual_style = f"{active_preset.display_name}: {anchors_str}. {rules_str}"
        style_source = "preset"
    else:
        raw_style = None
        if isinstance(channel_settings, dict):
            raw_style = (
                channel_settings.get("visual_style")
                or channel_settings.get("style_prompt")
                or channel_settings.get("visual_direction")
            )
        if isinstance(raw_style, str) and raw_style.strip():
            visual_style = raw_style.strip()
            style_source = "channel"
        else:
            visual_style = load_default_visual_style()
            style_source = "default"

    # 4. Check Revision Mode (previous storyboard comes ONLY from step.output["storyboard"])
    is_revision = False
    previous_storyboard = None
    if step.user_prompt and isinstance(step.output, dict) and step.output.get("storyboard"):
        is_revision = True
        previous_storyboard = step.output["storyboard"]

    # 5. Load prompt rules template and version hash
    rules_text, prompt_version = load_prompt_template()

    # 6. Build prompt
    prompt = build_storyboard_prompt(
        rules_text=rules_text,
        topic=getattr(video, "topic", "Video Topic"),
        script_data=script_data,
        visual_style=visual_style,
        channel_name=channel_name,
        channel_niche=channel_niche,
        previous_storyboard=previous_storyboard,
        revision_instruction=step.user_prompt,
        creative_direction_data=cd_data,
        video_bible_data=vb_data,
    )

    # 7. Route LLM
    llm = get_llm(task="storyboard")
    canonical_dur = resolve_video_target_duration(video, cd_data, require_resolved=True)

    # A revision is an explicit request to regenerate the visual Storyboard and therefore
    # bypasses the checkpoint. The dedicated audio-only fast path above has its own scope.
    visual_identity = checkpoint_identity("visual", {
        "prompt": prompt,
        "prompt_version": prompt_version,
        "schema": StoryboardLLMOutput.model_json_schema(),
        "validation_version": 1,
        "provider": llm.provider_name,
        "model": llm.model,
        "temperature": getattr(llm, "temperature", None),
        "max_output_tokens": getattr(llm, "max_output_tokens", None),
        "reasoning_effort": getattr(llm, "reasoning_effort", None),
        "timeout_seconds": getattr(llm, "timeout_seconds", None),
        "script": script_step,
        "creative_direction": cd_data,
        "video_bible": vb_data,
        "visual_style": visual_style,
        "visual_style_id": getattr(video, "visual_style_id", None),
        "visual_style_version": getattr(video, "visual_style_version", None),
        "visual_style_snapshot_hash": initial_snapshot_hash,
        "duration": canonical_dur,
        # A new revision job gets a fresh identity; retries of that same job can recover it.
        "execution_job": str(getattr(step, "_job_id", "") or ""),
    })
    with operation_scope("storyboard.checkpoint.read_visual", timeout_seconds=10.0, persist_state=True):
        cached_visual = read_checkpoint(step, "visual", visual_identity)
    visual_checkpoint_reused = False

    total_in_tokens = 0
    total_out_tokens = 0
    last_attempt_out_tokens = 0
    total_think_tokens: int | None = None
    total_latency = 0.0
    attempts = 1
    raw_scenes: list[SceneInput | StoryboardLLMScene]
    subject_anchor: str = ""
    environment_anchor: str = ""

    if cached_visual is not None:
        try:
            output_obj = StoryboardLLMOutput.model_validate(cached_visual["raw_output"])
            raw_scenes = output_obj.scenes
            subject_anchor = output_obj.subject_anchor or ""
            environment_anchor = getattr(output_obj, "environment_anchor", "") or ""
            attempts = 0
            visual_checkpoint_reused = True
            warnings = validate_storyboard_soft_checks(
                raw_scenes, script_narration, subject_anchor=subject_anchor,
                visual_style=visual_style, environment_anchor=environment_anchor,
                target_duration=canonical_dur,
            )
        except Exception:
            logger.warning("Storyboard visual checkpoint rejected: payload validation failed")
            cached_visual = None

    if cached_visual is not None:
        # Metering for this attempt remains zero: the original call is not charged again.
        pass
    elif llm.provider_name == "mock":
        # Deterministic local splitter for mock provider with zero AI cost
        raw_scenes, subject_anchor = split_script_for_mock(
            script_narration,
            video_bible_data=vb_data,
            creative_direction_data=cd_data,
        )
        environment_anchor = DEFAULT_MOCK_ENVIRONMENT_ANCHOR
        total_in_tokens = max(1, len(prompt.split()))
        total_out_tokens = max(25, 20 * len(raw_scenes))
        total_latency = 0.001
        warnings = validate_storyboard_soft_checks(
            raw_scenes,
            script_narration,
            subject_anchor=subject_anchor,
            visual_style=visual_style,
            environment_anchor=environment_anchor,
            target_duration=canonical_dur,
        )
    else:
        try:
            result = llm.generate_structured(
                prompt=prompt,
                response_model=StoryboardLLMOutput,
                task="storyboard",
            )
        except Exception as exc:
            raise PipelineError(f"Storyboard generation failed: {exc}") from exc

        output_obj: StoryboardLLMOutput = result.output
        raw_scenes = output_obj.scenes
        subject_anchor = output_obj.subject_anchor or ""
        environment_anchor = getattr(output_obj, "environment_anchor", "") or ""
        total_in_tokens += result.input_tokens or 0
        total_out_tokens += result.output_tokens or 0
        last_attempt_out_tokens = result.output_tokens or 0
        if result.thinking_tokens is not None:
            total_think_tokens = (total_think_tokens or 0) + result.thinking_tokens
        total_latency += result.latency_seconds

        # Soft checks on Attempt 1
        warnings = validate_storyboard_soft_checks(
            raw_scenes,
            script_narration,
            subject_anchor=subject_anchor,
            visual_style=visual_style,
            environment_anchor=environment_anchor,
            target_duration=canonical_dur,
        )

        initial_warnings = list(warnings)
        temp_scenes_for_check = [
            {
                "index": s_i,
                "narration": s_obj.narration,
                "focal_point": getattr(s_obj, "focal_point", "") or "",
                "environment": getattr(s_obj, "environment", "") or "",
                "visual_description": getattr(s_obj, "image_prompt", "") or "",
                "entity_bindings": getattr(s_obj, "entity_bindings", None),
                "shot_type": getattr(s_obj, "shot_type", "medium"),
                "visual_technique": getattr(s_obj, "visual_technique", "cinematic_illustration"),
                "visual_beats": [
                    b.model_dump() if hasattr(b, "model_dump") else b
                    for b in getattr(s_obj, "visual_beats", []) or []
                ],
            }
            for s_i, s_obj in enumerate(raw_scenes, start=1)
        ]
        if vb_data:
            conn_warns = validate_connected_storyboard(temp_scenes_for_check, vb_data, cd_data)
            initial_warnings.extend(conn_warns)

        actionable_issues = [w for w in initial_warnings if not w.startswith("[Advisory]")]

        # Retry once if actionable issues exist
        if actionable_issues:
            retry_budget = remaining_timeout(llm.timeout_seconds)
            if retry_budget < MIN_LLM_REQUEST_BUDGET_SECONDS:
                execution = current_execution()
                log_operation_event(
                    "retry_skipped",
                    video_id=getattr(video, "id", None),
                    job_id=execution.job_id if execution else None,
                    stage="storyboard",
                    attempt=execution.attempt if execution else None,
                    operation="storyboard.quality_correction",
                    reason="insufficient_request_budget",
                    remaining_budget_seconds=round(retry_budget, 3),
                )
            else:
                attempts = 2
                retry_prompt = (
                    f"{prompt}\n\n"
                    f"[IMPORTANT FEEDBACK: Your previous output had the following soft-check issues:\n"
                    + "\n".join(f"- {w}" for w in actionable_issues)
                    + "\nPlease regenerate the structured output, strictly fixing these issues while maintaining the StoryboardLLMOutput schema.]"
                )
                try:
                    retry_result = llm.generate_structured(
                        prompt=retry_prompt,
                        response_model=StoryboardLLMOutput,
                        task="storyboard",
                    )
                    output_obj = retry_result.output
                    raw_scenes = output_obj.scenes
                    subject_anchor = output_obj.subject_anchor or subject_anchor
                    environment_anchor = getattr(output_obj, "environment_anchor", "") or environment_anchor
                    total_in_tokens += retry_result.input_tokens or 0
                    total_out_tokens += retry_result.output_tokens or 0
                    last_attempt_out_tokens = retry_result.output_tokens or 0
                    if retry_result.thinking_tokens is not None:
                        total_think_tokens = (total_think_tokens or 0) + retry_result.thinking_tokens
                    total_latency += retry_result.latency_seconds
                    # Re-evaluate warnings for Attempt 2
                    warnings = validate_storyboard_soft_checks(
                        raw_scenes,
                        script_narration,
                        subject_anchor=subject_anchor,
                        visual_style=visual_style,
                        environment_anchor=environment_anchor,
                        target_duration=canonical_dur,
                    )
                except Exception:
                    # If retry fails, retain original output and warnings
                    pass

    if not raw_scenes:
        raise PipelineError("Storyboard generation produced no scenes")

    # 8. Compute scene indices, estimated duration, and code-composed final prompts
    final_scenes: list[dict[str, Any]] = []
    accumulated_seconds = 0.0
    for idx, s in enumerate(raw_scenes, start=1):
        words = s.narration.split()
        est_sec = round(len(words) / WORDS_PER_SECOND, 1)
        accumulated_seconds += est_sec

        prev_s = raw_scenes[idx - 2] if idx > 1 else None
        next_s = raw_scenes[idx] if idx < len(raw_scenes) else None

        # Extract and normalize visual beats for this scene (canonical source of shots)
        raw_beats = getattr(s, "visual_beats", None) or []
        normalized_beats = normalize_scene_visual_beats(
            raw_beats=raw_beats,
            scene_index=idx,
            fallback_scene=s,
            require_motion=True,
        )
        if not normalized_beats:
            raise PipelineError(f"Scene {idx} has missing or empty visual_beats array.")

        # Extract directorial intent fields from scene context
        raw_eb = getattr(s, "entity_bindings", None)
        eb_dict = raw_eb.model_dump() if hasattr(raw_eb, "model_dump") else (dict(raw_eb) if isinstance(raw_eb, dict) else None)

        raw_cs = getattr(s, "character_state", None)
        cs_dict = raw_cs.model_dump() if hasattr(raw_cs, "model_dump") else (dict(raw_cs) if isinstance(raw_cs, dict) else None)

        # Process every visual beat uniformly through canonical prompt composition
        for b_order, b in enumerate(normalized_beats, start=1):
            b_ctx = {
                "index": idx,
                "scene_index": idx,
                "order": b.order or b_order,
                "id": b.id or f"beat_{idx}_{b_order}",
                "narration": b.narration_text or s.narration,
                "visual_description": b.visual_description or b.image_prompt or "",
                "visual_purpose": b.visual_purpose or getattr(s, "visual_purpose", "") or "",
                "shot_type": b.shot_type,
                "camera_angle": b.camera_angle or getattr(s, "camera_angle", "eye-level") or "eye-level",
                "focal_point": b.focal_point or getattr(s, "focal_point", "") or "",
                "visual_technique": b.visual_technique or getattr(s, "visual_technique", "cinematic_illustration") or "cinematic_illustration",
                "image_prompt": b.visual_description or b.image_prompt or "",
                "visual_intent": b.visual_intent,
                "uses_anchor": bool(s.uses_anchor),
                "entity_bindings": b.entity_bindings or eb_dict,
                "character_state": b.character_state or cs_dict,
                "environment_state_override": b.environment_state_override or getattr(s, "environment_state_override", None),
                "transition_from_previous": b.transition_from_previous or (getattr(s, "transition_from_previous", "establishing") if b_order == 1 else "same_scene_reframe"),
                "continuity_intent": b.continuity_intent or getattr(s, "continuity_intent", ""),
                "environment": getattr(s, "environment", "") or "",
            }
            b.final_prompt = compose_final_prompt(
                scene=b_ctx,
                subject_anchor=subject_anchor,
                visual_style=visual_style,
                environment_anchor=environment_anchor,
                video_topic=getattr(video, "topic", None),
                video_title=getattr(video, "title", None),
                prev_scene=prev_s,
                next_scene=next_s,
                video_bible=vb_data,
                creative_direction=cd_data,
                preset=active_preset,
            )

        final_scenes.append(
            {
                "index": idx,
                "narration": s.narration,
                "visual_purpose": getattr(s, "visual_purpose", "") or normalized_beats[0].visual_purpose,
                "shot_type": normalized_beats[0].shot_type,
                "camera_angle": normalized_beats[0].camera_angle,
                "focal_point": normalized_beats[0].focal_point,
                "visual_technique": normalized_beats[0].visual_technique,
                "environment": getattr(s, "environment", "") or "",
                "image_prompt": normalized_beats[0].visual_description or normalized_beats[0].image_prompt or "",
                "uses_anchor": bool(s.uses_anchor),
                "final_prompt": normalized_beats[0].final_prompt or "",
                "est_seconds": est_sec,
                "visual_beats": [b.model_dump() for b in normalized_beats],
                "entity_bindings": eb_dict,
                "character_state": cs_dict,
                "environment_state_override": getattr(s, "environment_state_override", None),
                "transition_from_previous": getattr(s, "transition_from_previous", "establishing") or "establishing",
                "continuity_intent": getattr(s, "continuity_intent", "") or "",
            }
        )
    total_seconds = round(accumulated_seconds, 1)
    total_visual_beats = sum(len(sc["visual_beats"]) for sc in final_scenes)

    # 8b. Construct flat typed StoryboardBeat models for connected storyboard
    flat_beats: list[dict[str, Any]] = []
    for sc in final_scenes:
        for b in sc.get("visual_beats", []):
            eb_raw = b.get("entity_bindings") or sc.get("entity_bindings") or {}
            eb_obj = EntityBindings.model_validate(eb_raw) if eb_raw else EntityBindings()
            motion_raw = b.get("motion")
            if not motion_raw:
                raise PipelineError(f"Beat {b.get('id')} is missing required motion plan.")
            motion_obj = BeatMotionPlan.model_validate(motion_raw)

            cs_raw = b.get("character_state") or sc.get("character_state")
            cs_obj = CharacterState.model_validate(cs_raw) if cs_raw else None

            valid_transitions = (
                "establishing",
                "same_scene_reframe",
                "action_reaction",
                "spatial_cutaway",
                "location_change",
                "explanatory_cutaway",
                "surreal_metaphor",
                "resolution_return",
            )
            raw_trans = str(b.get("transition_from_previous") or sc.get("transition_from_previous") or "same_scene_reframe")
            trans_clean = raw_trans if raw_trans in valid_transitions else "same_scene_reframe"

            raw_intent = b.get("visual_intent") or sc.get("visual_intent") or "environmental_context"
            intent_clean: VisualIntentType = raw_intent if raw_intent in ALLOWED_VISUAL_INTENTS else "environmental_context"

            sb_beat = StoryboardBeat(
                beat_id=b.get("id") or f"beat_{sc['index']}_{b.get('order', 1)}",
                scene_index=sc["index"],
                order=b.get("order", 1),
                narration_slice=b.get("narration_text") or sc.get("narration", ""),
                duration_est_seconds=float(b.get("duration_seconds") or sc.get("est_seconds", 3.0)),
                visual_intent=intent_clean,
                entity_bindings=eb_obj,
                transition_from_previous=trans_clean,
                continuity_intent=b.get("continuity_intent") or sc.get("continuity_intent", ""),
                motion=motion_obj,
                character_state=cs_obj,
                environment_state_override=b.get("environment_state_override") or sc.get("environment_state_override"),
                final_prompt=b.get("final_prompt") or sc.get("final_prompt"),
            )
            flat_beats.append(sb_beat.model_dump())

    # 8c. Run Pre-Image Connected Continuity & Progression Validation
    if vb_data:
        continuity_warnings = validate_connected_storyboard(
            scenes=final_scenes,
            video_bible=vb_data,
            creative_direction=cd_data,
        )
        warnings.extend(continuity_warnings)

    # 9. Return structured payload
    validate_storyboard_narrative_and_beats(final_scenes, script_narration)

    if not visual_checkpoint_reused:
        raw_dump = output_obj.model_dump(mode="json") if llm.provider_name != "mock" else StoryboardLLMOutput(
            scenes=raw_scenes, subject_anchor=subject_anchor, environment_anchor=environment_anchor
        ).model_dump(mode="json")
        with operation_scope("storyboard.checkpoint.save_visual", timeout_seconds=15.0, persist_state=True):
            save_checkpoint(
                video=video, step=step, kind="visual", identity=visual_identity,
                payload={
                    "raw_output": raw_dump,
                    "generation": {
                        "attempts": attempts,
                        "input_tokens": total_in_tokens,
                        "output_tokens": total_out_tokens,
                        "reasoning_tokens": total_think_tokens,
                        "latency_seconds": round(total_latency, 4),
                    },
                },
            )

    # 9b. Stage 2 — Canonical Dedicated AI Audio Planning & Local-First Asset Resolution (Phase 3G.1C)
    # Runs ONLY after visual storyboard scenes, beats, narration slices, and motion plans are finalized.
    from app.audio.ai_planner import (
        AudioPlanningLLMOutput,
        build_audio_plan_prompt,
        get_available_sound_lines,
        check_step_execution_active,
        compute_audio_direction_hash,
        compute_storyboard_visual_context_hash,
        plan_and_resolve_audio_for_storyboard,
    )
    from app.audio.remux import compute_audio_plan_identity_hash
    from app.audio.variety import load_recent_music_usage

    prev_resolved_plan = (
        previous_storyboard.get("resolved_audio_plan")
        if isinstance(previous_storyboard, dict)
        else None
    )
    voiceover_step = prev.get("voiceover")
    voiceover_data = voiceover_step if isinstance(voiceover_step, dict) else None

    audio_prompt, audio_prompt_version = build_audio_plan_prompt(
        topic=getattr(video, "topic", None) or getattr(video, "title", None) or "Video Topic",
        script_narration=script_narration,
        scenes=final_scenes,
        video_bible_data=vb_data,
        creative_direction_data=cd_data,
        voiceover_data=voiceover_data,
        user_prompt=step.user_prompt if is_revision else None,
        available_sounds=(
            None if settings.audio_catalog_aware_planning_enabled
            else get_available_sound_lines(audio_catalog)
        ),
        catalog_aware=settings.audio_catalog_aware_planning_enabled,
        audio_catalog=audio_catalog,
    )
    audio_identity = checkpoint_identity("audio_plan", {
        "prompt": audio_prompt,
        "prompt_version": audio_prompt_version,
        "schema": AudioPlanningLLMOutput.model_json_schema(),
        "validation_version": 1,
        "provider": llm.provider_name,
        "model": llm.model,
        "temperature": getattr(llm, "temperature", None),
        "max_output_tokens": getattr(llm, "max_output_tokens", None),
        "reasoning_effort": getattr(llm, "reasoning_effort", None),
        "timeout_seconds": getattr(llm, "timeout_seconds", None),
        "visual_identity": visual_identity,
        "video_bible_audio_direction": (vb_data or {}).get("audio_direction"),
        "execution_job": str(getattr(step, "_job_id", "") or ""),
    })
    with operation_scope("storyboard.checkpoint.read_audio_plan", timeout_seconds=10.0, persist_state=True):
        cached_audio = read_checkpoint(step, "audio_plan", audio_identity)
    cached_audio_plan = cached_audio.get("plan") if isinstance(cached_audio, dict) else None
    if cached_audio_plan is not None:
        try:
            cached_audio_plan = AudioPlanningLLMOutput.model_validate(cached_audio_plan).model_dump(mode="json")
        except Exception:
            cached_audio_plan = None

    has_worker_lease = bool(getattr(step, "_job_id", None) and getattr(step, "_lease_token", None))
    audio_plan_res = plan_and_resolve_audio_for_storyboard(
        topic=getattr(video, "topic", None) or getattr(video, "title", None) or "Video Topic",
        script_narration=script_narration,
        scenes=final_scenes,
        video_bible_data=vb_data,
        creative_direction_data=cd_data,
        voiceover_data=voiceover_data,
        previous_resolved_plan=prev_resolved_plan,
        user_prompt=step.user_prompt if is_revision else None,
        force_refresh=False,
        strict_mode=False,
        cancellation_check=lambda: check_step_execution_active(
            video=video,
            step=step,
            initial_style_id=initial_style_id,
            initial_snapshot_hash=initial_snapshot_hash,
        ),
        llm=llm,
        audio_catalog=audio_catalog,
        allow_auto_discovery=has_worker_lease,
        recent_music_usage=load_recent_music_usage(video),
        catalog_aware=settings.audio_catalog_aware_planning_enabled,
        validated_checkpoint=cached_audio_plan,
        on_validated_plan=lambda payload: _save_audio_checkpoint(
            video, step, audio_identity, payload
        ),
    )
    effective_audio_intentions = audio_plan_res.effective_intentions
    resolved_audio_plan = audio_plan_res.resolved_plan
    warnings.extend(audio_plan_res.warnings)

    resolved_audio_plan_dict = resolved_audio_plan.model_dump(mode="json")
    output_storyboard: dict[str, Any] = {
        "visual_style": visual_style,
        "style_source": style_source,
        "subject_anchor": subject_anchor,
        "environment_anchor": environment_anchor,
        "scenes": final_scenes,
        "beats": flat_beats,
        "audio_intentions": [it.model_dump(mode="json") for it in effective_audio_intentions],
        "resolved_audio_plan": resolved_audio_plan_dict,
        "unmatched_sound_opportunities": [
            opportunity.model_dump(mode="json")
            for opportunity in audio_plan_res.unmatched_sound_opportunities
        ],
        "video_bible": vb_data,
        "total_seconds": total_seconds,
        "total_visual_beats": total_visual_beats,
    }
    if active_preset is not None:
        output_storyboard["visual_style_id"] = active_preset.id
        output_storyboard["visual_style_snapshot"] = (
            active_preset.model_dump()
            if hasattr(active_preset, "model_dump")
            else dict(active_preset)
        )

    combined_in_tokens = total_in_tokens + audio_plan_res.input_tokens
    combined_out_tokens = total_out_tokens + audio_plan_res.output_tokens
    combined_think_tokens: int | None = None
    if total_think_tokens is not None or audio_plan_res.reasoning_tokens is not None:
        combined_think_tokens = (total_think_tokens or 0) + (audio_plan_res.reasoning_tokens or 0)
    combined_latency = round(total_latency + audio_plan_res.latency_seconds, 4)

    return {
        "storyboard": output_storyboard,
        "warnings": warnings,
        "meta": {
            "prompt_version": prompt_version,
            "provider": llm.provider_name,
            "model": llm.model,
            "task": "storyboard",
            "input_tokens": combined_in_tokens,
            "output_tokens": combined_out_tokens,
            "last_attempt_output_tokens": last_attempt_out_tokens,
            "reasoning_tokens": combined_think_tokens,
            "latency_seconds": combined_latency,
            "attempts": attempts,
            "revision": is_revision,
            # Per-stage Visual Storyboard telemetry
            "visual_storyboard_prompt_version": prompt_version,
            "visual_storyboard_provider": llm.provider_name,
            "visual_storyboard_model": llm.model,
            "visual_storyboard_attempts": attempts,
            "visual_storyboard_input_tokens": total_in_tokens,
            "visual_storyboard_output_tokens": total_out_tokens,
            "visual_storyboard_reasoning_tokens": total_think_tokens,
            "visual_storyboard_latency_seconds": round(total_latency, 4),
            "visual_storyboard_checkpoint_reused": visual_checkpoint_reused,
            "visual_storyboard_generation_attempts_current_attempt": 0 if visual_checkpoint_reused else attempts,
            # Per-stage Dedicated AI Audio Planning telemetry
            "audio_plan_source": "ai_planner",
            "audio_plan_catalog_aware": audio_plan_res.catalog_aware,
            "audio_plan_outcome": audio_plan_res.outcome,
            "audio_plan_music_decision": audio_plan_res.music_decision,
            "audio_plan_sound_design_decision": audio_plan_res.sound_design_decision,
            "audio_plan_fallback_reason": audio_plan_res.fallback_reason,
            "audio_plan_prompt_version": audio_plan_res.prompt_version,
            "audio_plan_provider": audio_plan_res.provider,
            "audio_plan_model": audio_plan_res.model,
            "audio_plan_attempts": audio_plan_res.attempts,
            "audio_plan_input_tokens": audio_plan_res.input_tokens,
            "audio_plan_output_tokens": audio_plan_res.output_tokens,
            "audio_plan_reasoning_tokens": audio_plan_res.reasoning_tokens,
            "audio_plan_latency_seconds": audio_plan_res.latency_seconds,
            "audio_plan_checkpoint_reused": audio_plan_res.checkpoint_reused,
            "audio_plan_generation_requests_current_attempt": audio_plan_res.generation_requests,
            # Authoritative hashes & staleness tracking
            "audio_direction_stale": False,
            "audio_direction_hash": compute_audio_direction_hash(vb_step),
            "storyboard_visual_context_hash": compute_storyboard_visual_context_hash(output_storyboard, script_step),
            "audio_plan_identity_hash": compute_audio_plan_identity_hash(output_storyboard),
        },
    }
