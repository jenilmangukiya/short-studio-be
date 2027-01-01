import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = None


class UserOut(ORM):
    id: uuid.UUID
    email: EmailStr
    full_name: str | None


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


MAX_VISUAL_STYLE_LENGTH: int = 2000
STYLE_PROMPT_KEYS: tuple[str, ...] = ("visual_style", "style_prompt", "visual_direction")


def validate_visual_style_length(val: str | None) -> str | None:
    """Validate that visual direction / style prompt text does not exceed 2,000 characters."""
    if val is not None and isinstance(val, str) and len(val) > MAX_VISUAL_STYLE_LENGTH:
        raise ValueError(
            f"Style prompt / visual direction exceeds maximum allowed length of {MAX_VISUAL_STYLE_LENGTH} characters (got {len(val)})"
        )
    return val


class ChannelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    platform: Literal["youtube", "instagram"] = "youtube"
    niche: str | None = None
    handle: str | None = None
    settings: dict = {}
    default_visual_style_id: str | None = None

    @field_validator("default_visual_style_id")
    @classmethod
    def validate_default_visual_style(cls, v: str | None) -> str | None:
        if v is None:
            return None
        norm = v.strip().lower()
        if not norm:
            return None
        from .styles.registry import STYLES_REGISTRY, is_valid_style_id
        if not is_valid_style_id(norm):
            valid_ids = sorted(STYLES_REGISTRY.keys())
            raise ValueError(f"Unknown visual style '{v}'. Valid styles: {valid_ids}")
        return norm

    @field_validator("settings")
    @classmethod
    def validate_settings(cls, v: dict) -> dict:
        if isinstance(v, dict):
            for key in STYLE_PROMPT_KEYS:
                if key in v:
                    validate_visual_style_length(v[key])
        return v


class ChannelUpdate(BaseModel):
    name: str | None = None
    niche: str | None = None
    handle: str | None = None
    settings: dict | None = None
    default_visual_style_id: str | None = None

    @field_validator("default_visual_style_id")
    @classmethod
    def validate_default_visual_style(cls, v: str | None) -> str | None:
        if v is None:
            return None
        norm = v.strip().lower()
        if not norm:
            return None
        from .styles.registry import STYLES_REGISTRY, is_valid_style_id
        if not is_valid_style_id(norm):
            valid_ids = sorted(STYLES_REGISTRY.keys())
            raise ValueError(f"Unknown visual style '{v}'. Valid styles: {valid_ids}")
        return norm

    @field_validator("settings")
    @classmethod
    def validate_settings(cls, v: dict | None) -> dict | None:
        if v is not None and isinstance(v, dict):
            for key in STYLE_PROMPT_KEYS:
                if key in v:
                    validate_visual_style_length(v[key])
        return v


class ChannelOut(ORM):
    id: uuid.UUID
    name: str
    platform: str
    niche: str | None
    handle: str | None
    settings: dict
    default_visual_style_id: str | None = None
    created_at: datetime


class VideoCreate(BaseModel):
    topic: str = Field(min_length=3, max_length=300)
    description: str | None = None
    visual_style_id: str = Field(..., min_length=1, description="Explicit catalog visual style ID")
    duration_mode: Literal["auto", "manual"] = "auto"
    target_duration: int | None = Field(
        default=None,
        ge=30,
        le=180,
        description="Target duration in seconds (30 to 180), required when duration_mode is 'manual'",
    )

    @field_validator("visual_style_id")
    @classmethod
    def validate_visual_style(cls, v: str) -> str:
        if v is None:
            raise ValueError("visual_style_id is required")
        norm = v.strip().lower()
        if not norm:
            raise ValueError("visual_style_id must not be empty")
        from .styles.registry import STYLES_REGISTRY, is_valid_style_id
        if not is_valid_style_id(norm):
            valid_ids = sorted(STYLES_REGISTRY.keys())
            raise ValueError(f"Unknown visual style '{v}'. Valid styles: {valid_ids}")
        return norm

    @model_validator(mode="after")
    def validate_duration_configuration(self) -> "VideoCreate":
        if self.duration_mode == "manual":
            if self.target_duration is None:
                raise ValueError("target_duration is required when duration_mode is 'manual'")
        return self


class VideoStyleUpdate(BaseModel):
    visual_style_id: str

    @field_validator("visual_style_id")
    @classmethod
    def validate_visual_style(cls, v: str) -> str:
        norm = v.strip().lower()
        from .styles.registry import STYLES_REGISTRY, is_valid_style_id
        if not is_valid_style_id(norm):
            valid_ids = sorted(STYLES_REGISTRY.keys())
            raise ValueError(f"Unknown visual style '{v}'. Valid styles: {valid_ids}")
        return norm


class VisualStyleSummaryOut(BaseModel):
    id: str
    name: str
    version: int
    category: str
    description: str
    preview_image_path: str
    is_default: bool = False


class VisualStylesListOut(BaseModel):
    default_style_id: str
    styles: list[VisualStyleSummaryOut]


class SubtitleStyleOut(BaseModel):
    id: str
    name: str
    description: str
    is_default: bool = False


class StepOut(ORM):
    name: str
    position: int
    status: str
    output: dict | None
    user_prompt: str | None
    error: str | None
    started_at: datetime | None
    finished_at: datetime | None
    revisions_count: int = 0

    @field_validator("output", mode="after")
    @classmethod
    def ensure_subtitles_style(cls, v: dict | None) -> dict | None:
        # Worker recovery checkpoints share the step's existing JSON column but are private
        # execution artifacts. They are never part of the public or approved step result.
        if isinstance(v, dict) and "_recovery_checkpoints" in v:
            v = {key: value for key, value in v.items() if key != "_recovery_checkpoints"}
        if isinstance(v, dict) and "subtitles" in v and isinstance(v["subtitles"], dict):
            if not v["subtitles"].get("style"):
                new_v = dict(v)
                new_sub = dict(new_v["subtitles"])
                new_sub["style"] = "clean_cinematic"
                new_v["subtitles"] = new_sub
                return new_v
        return v


class StepRevisionOut(ORM):
    id: uuid.UUID
    step_id: uuid.UUID
    version: int
    output: dict | None
    user_prompt: str | None
    change_summary: str | None
    created_at: datetime

    @field_validator("output", mode="after")
    @classmethod
    def hide_recovery_checkpoint(cls, value: dict | None) -> dict | None:
        if isinstance(value, dict) and "_recovery_checkpoints" in value:
            return {key: item for key, item in value.items() if key != "_recovery_checkpoints"}
        return value


class StepApproveBody(BaseModel):
    auto_advance: bool = False


class StepContentUpdate(BaseModel):
    output: dict
    change_summary: str | None = None

    @field_validator("output")
    @classmethod
    def validate_output(cls, v: dict) -> dict:
        if isinstance(v, dict):
            for key in STYLE_PROMPT_KEYS:
                if key in v:
                    validate_visual_style_length(v[key])
        return v


class JobOut(ORM):
    id: uuid.UUID
    video_id: uuid.UUID
    step_name: str
    status: str
    run_all: bool
    attempts: int
    max_attempts: int
    scheduled_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    worker_id: str | None
    error: str | None
    attempt_state: str | None = None
    current_operation: str | None = None
    attempt_started_at: datetime | None = None
    operation_started_at: datetime | None = None
    attempt_elapsed_seconds: float | None = None
    operation_elapsed_seconds: float | None = None
    remaining_deadline_seconds: float | None = None
    progress_current: int | None = None
    progress_total: int | None = None
    progress_label: str | None = None
    last_progress_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None
    heartbeat_age_seconds: float | None = None
    heartbeat_fresh: bool = False
    retry_scheduled_at: datetime | None = None
    failure_code: str | None = None
    previous_failure_code: str | None = None
    attempt_error: str | None = None
    previous_attempt_error: str | None = None
    operation_kind: str | None = None
    target_beat_id: str | None = None


class ImageEditBody(BaseModel):
    feedback: str = Field(min_length=1, max_length=2000)
    expected_image_revision: str | None = Field(default=None, max_length=128)
    disable_retries: bool = False

    @field_validator("feedback")
    @classmethod
    def feedback_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Feedback cannot be blank")
        return value.strip()


class ImageRestoreBody(BaseModel):
    revision_id: str = Field(min_length=1, max_length=128)
    expected_image_revision: str | None = Field(default=None, max_length=128)



class VideoSummary(ORM):
    id: uuid.UUID
    channel_id: uuid.UUID
    topic: str
    description: str | None
    status: str
    visual_style_id: str | None = None
    visual_style_version: int | None = None
    duration_mode: str = "auto"
    target_duration: int | None = None
    created_at: datetime


class VideoListOut(BaseModel):
    """One page of a channel's videos."""

    items: list[VideoSummary]
    total: int  # videos matching the search and status filter
    page: int  # the page returned; the last one when a later page was asked for
    page_count: int
    status_counts: dict[str, int]  # all videos in the channel, whatever the filters


class VideoDetail(VideoSummary):
    visual_style_snapshot: dict | None = None
    steps: list[StepOut] = []


class RerunBody(BaseModel):
    prompt: str | None = None  # "make the hook more dramatic", etc.
    subtitle_style: str | None = None

    @field_validator("subtitle_style")
    @classmethod
    def validate_subtitle_style(cls, v: str | None) -> str | None:
        if v is None:
            return None
        norm = v.strip().lower()
        from .subtitles.styles import SUBTITLE_STYLES
        if norm not in SUBTITLE_STYLES:
            valid_ids = sorted(SUBTITLE_STYLES.keys())
            raise ValueError(f"Unknown subtitle style '{v}'. Valid styles: {valid_ids}")
        return norm


# ============================================================================
# Creative Direction & Video Director Schemas (Phase 1)
# ============================================================================

class EmotionalBeat(BaseModel):
    phase: Literal["hook", "setup", "complication", "reveal", "resolution"]
    target_emotion: str = Field(description="Target emotional tone, e.g. curiosity, drowsiness, abrupt vertigo, relief")
    visual_intent: str = Field(description="Directorial note on how visuals evoke this emotion")


class ProtagonistConfig(BaseModel):
    human_presence: Literal["none", "contextual", "single", "ensemble"] = Field(
        description="Human presence level: 'none' (purely inanimate/scientific), 'contextual' (witnesses/workers/communities without recurring hero), 'single' (featured recurring protagonist), 'ensemble' (featured recurring ensemble).",
    )
    archetype_summary: str | None = Field(
        default=None,
        description="Summary of character or contextual witness role; None if human_presence is none",
    )


class NarrativeStage(BaseModel):
    stage_name: str = Field(description="Name or label for this storytelling beat")
    description: str = Field(description="Narrative action and information revealed in this stage")


class NarrativePlan(BaseModel):
    narrative_perspective: str = Field(
        default="curious_observer",
        description="Narrative perspective, e.g. 'third_person_immersive', 'experiential_witness', 'curious_investigator', 'everyday_relatable'",
    )
    opening_situation: str = Field(
        default="",
        description="Opening scene, sensory mystery, or relatable situation that hooks the viewer",
    )
    information_revelation_strategy: str = Field(
        default="progressive_reveal",
        description="Strategy for revealing key facts and underlying causes, e.g. 'delayed_catalyst', 'mystery_first_then_science', 'experiential_crisis_then_origin'",
    )
    story_progression: list[NarrativeStage] = Field(
        default_factory=list,
        description="Ordered storytelling progression stages from setup to payoff",
    )
    audience_takeaway: str = Field(
        default="",
        description="Intended emotional, historical, or intellectual takeaway",
    )
    resolution_payoff: str = Field(
        default="",
        description="Natural resolution and ending payoff that answers the opening curiosity",
    )


class CreativeDirectionOutput(BaseModel):
    format_archetype: str = Field(
        description="Story format archetype, e.g. experiential_history, mystery_investigation, character_journey, everyday_curiosity, scientific_discovery, cause_and_effect, direct_explanation, explainer_myth_bust, narrative_story",
    )
    storytelling_angle: str
    central_thesis: str
    tone: str
    protagonist_config: ProtagonistConfig
    creative_constraints: list[str] = Field(default_factory=list)
    narrative_plan: NarrativePlan | None = Field(
        default=None,
        description=(
            "Brief backstage description of the completed narration's progression and payoff, consistent with the narration."
        ),
    )
    recommended_duration_seconds: int = Field(
        default=60,
        ge=30,
        le=180,
        description="AI recommended target duration based on topic depth and storytelling pacing (30-180s)",
    )
    resolved_target_duration: int = Field(
        default=60,
        ge=30,
        le=180,
        description="Canonical resolved duration for downstream steps (manual target if manual mode, else recommended duration)",
    )
    duration_rationale: str = Field(
        default="",
        description="Rationale for the chosen duration budget",
    )


class CharacterEntity(BaseModel):
    id: str
    name: str
    role: str
    visual_anchor: str = Field(description="Physical appearance: age, face, hair, body, materials")
    apparel_anchor: str = Field(description="Exact clothing items, colors, and textures")
    forbidden_mutations: list[str] = Field(default_factory=list, description="Specific elements that must never change")


class EnvironmentEntity(BaseModel):
    id: str
    name: str
    spatial_layout: str = Field(description="Stable macro spatial layout, boundary, and landscape/architectural geometry")
    lighting_setup: str = Field(description="Key light source, ambient color temperature, atmospheric mood")
    persistent_props: list[str] = Field(default_factory=list, description="Permanent world props associated with this environment")
    surface_colors: str = Field(
        default="",
        description=(
            "Exact fixed color and material of every large surface, so this place looks the same in every shot "
            "(e.g. 'warm beige plaster walls, thin gold trim, honey-brown wooden floor')"
        ),
    )
    time_of_day: str = "unspecified"
    environment_type: Literal["exterior", "interior", "atmospheric", "macro_surface", "conceptual_void"] = "exterior"


class ObjectEntity(BaseModel):
    id: str
    name: str
    visual_description: str
    material_and_finish: str


class ConceptEntity(BaseModel):
    id: str
    name: str
    concept_explained: str
    visual_analogy: str
    graphical_elements: list[str] = Field(default_factory=list)


class EntityCatalog(BaseModel):
    characters: list[CharacterEntity] = Field(default_factory=list)
    environments: list[EnvironmentEntity] = Field(default_factory=list)
    objects: list[ObjectEntity] = Field(default_factory=list)
    concepts: list[ConceptEntity] = Field(default_factory=list)


class ArtDirection(BaseModel):
    style_family: str
    rendering_engine_flavor: str = "default"
    primary_palette_hex: list[str] = Field(default_factory=list)
    negative_prompt_tokens: str = ""
    visual_genre: str = "photorealistic_cinematic"
    lighting_philosophy: str = ""
    rendering_texture: str = ""
    negative_anchors: list[str] = Field(default_factory=list)


from app.audio.planning import AudioDirection, AudioIntention, MusicCueDirection


class CinematographyProfile(BaseModel):
    aspect_ratio: str = "9:16 vertical"
    subject_safe_zone: str = "upper 55% of viewport"
    caption_safe_zone: str = "lower 35% of viewport"


class SubtitleProfile(BaseModel):
    font_family: str = "Montserrat ExtraBold"
    font_size_pt: int = 52
    primary_color_hex: str = "#FFFFFF"
    highlight_color_hex: str = "#F7931E"
    margin_vertical_px: int = 280


class VideoBibleOutput(BaseModel):
    bible_id: str
    topic_summary: str
    entities: EntityCatalog = Field(default_factory=EntityCatalog)
    art_direction: ArtDirection = Field(default_factory=lambda: ArtDirection(style_family="cinematic"))
    cinematography: CinematographyProfile = Field(default_factory=CinematographyProfile)
    audio_direction: AudioDirection = Field(default_factory=AudioDirection)
    subtitle_direction: SubtitleProfile = Field(default_factory=SubtitleProfile)


class EntityBindings(BaseModel):
    character_id: str | None = None
    secondary_character_ids: list[str] = Field(default_factory=list)
    environment_id: str | None = None
    object_ids: list[str] = Field(default_factory=list)
    machine_ids: list[str] = Field(default_factory=list)
    concept_id: str | None = None


MotionMovementType = Literal[
    "push_in",
    "pull_out",
    "pan_left",
    "pan_right",
    "pan_up",
    "pan_down",
    "drift",
    "static",
]

MotionIntensity = Literal[
    "subtle",
    "moderate",
    "dramatic",
]


class BeatMotionPlan(BaseModel):
    """Canonical camera motion plan attached directly to a VisualBeat."""

    movement: MotionMovementType = Field(
        description="Camera movement direction or type: push_in, pull_out, pan_left, pan_right, pan_up, pan_down, drift, static",
    )
    intensity: MotionIntensity = Field(
        description="Movement magnitude: subtle, moderate, dramatic",
    )
    focal_x: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional planned normalized horizontal focal coordinate (0.0=left, 0.5=center, 1.0=right)",
    )
    focal_y: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional planned normalized vertical focal coordinate (0.0=top, 1.0=bottom)",
    )

    @property
    def safe_focal_y(self) -> float | None:
        """Clamped vertical coordinate respecting operational bounds (0.05 <= y <= 0.95) when provided."""
        if self.focal_y is None:
            return None
        return round(max(0.05, min(0.95, float(self.focal_y))), 3)

    @model_validator(mode="before")
    @classmethod
    def _coerce_motion_data(cls, data: Any) -> Any:
        if isinstance(data, dict):
            coords = data.get("focal_coords")
            if isinstance(coords, (list, tuple)) and len(coords) >= 2:
                try:
                    data["focal_x"] = float(coords[0])
                    data["focal_y"] = float(coords[1])
                except (ValueError, TypeError):
                    pass
            raw_mv = data.get("movement") or data.get("movement_type") or data.get("animation_type")
            if raw_mv:
                norm_mv = str(raw_mv).lower().replace("-", "_").strip()
                aliases = {
                    "zoom_in": "push_in",
                    "zoom": "push_in",
                    "zoom_out": "pull_out",
                    "subtle_drift": "drift",
                    "hold": "static",
                    "still": "static",
                }
                data["movement"] = aliases.get(norm_mv, norm_mv)
            raw_int = data.get("intensity")
            if raw_int:
                data["intensity"] = str(raw_int).lower().strip()
        return data


class CameraDirection(BaseModel):
    shot_type: Literal[
        "extreme_close_up",
        "close_up",
        "medium_close_up",
        "medium",
        "wide",
        "extreme_wide",
    ] = "medium"
    camera_angle: Literal[
        "eye_level",
        "low_angle",
        "high_angle",
        "top_down",
        "side_profile",
        "dutch_angle",
    ] = "eye_level"
    focal_point_description: str = ""
    movement_type: Literal[
        "static",
        "push_in",
        "pull_out",
        "pan_left",
        "pan_right",
        "drift",
    ] = "static"


class CharacterState(BaseModel):
    pose_description: str
    expression_description: str
    action_in_progress: str


VisualIntentType = Literal[
    "establishing",
    "action_event",
    "environmental_context",
    "mechanism_explanation",
    "human_experience",
    "detail_focus",
    "abstract_visualization",
    "narrative_resolution",
]

VisualTechniqueType = Literal[
    "cinematic_illustration",
    "physical_close_up",
    "in_scene_cue",
    "cutaway",
    "diagram",
]


class StoryboardBeat(BaseModel):
    beat_id: str
    scene_index: int
    order: int
    narration_slice: str
    duration_est_seconds: float
    visual_intent: VisualIntentType = Field(description="Required structured visual intent")
    visual_technique: VisualTechniqueType = Field(
        default="cinematic_illustration",
        description="Canonical visual presentation technique",
    )
    entity_bindings: EntityBindings
    transition_from_previous: Literal[
        "establishing",
        "same_scene_reframe",
        "action_reaction",
        "spatial_cutaway",
        "location_change",
        "explanatory_cutaway",
        "surreal_metaphor",
        "resolution_return",
    ] = "establishing"
    continuity_intent: str = ""
    motion: BeatMotionPlan | None = Field(
        default=None,
        description="Canonical camera motion plan for this visual beat",
    )
    character_state: CharacterState | None = None
    environment_state_override: str | None = None
    final_prompt: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_camera(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "motion" not in data and "camera" in data:
                cam = data.get("camera")
                if isinstance(cam, dict):
                    mv = cam.get("movement_type") or cam.get("movement") or "push_in"
                    intensity = cam.get("intensity") or "subtle"
                    data["motion"] = {"movement": mv, "intensity": intensity}
                elif hasattr(cam, "movement_type"):
                    mv = getattr(cam, "movement_type", "push_in")
                    intensity = getattr(cam, "intensity", "subtle")
                    data["motion"] = {"movement": mv, "intensity": intensity}
        return data


class StoryboardOutput(BaseModel):
    beats: list[StoryboardBeat] = Field(default_factory=list)
    audio_intentions: list[AudioIntention] = Field(default_factory=list)


class AudioRegenerateBody(BaseModel):
    """Request payload for POST /videos/{video_id}/audio/regenerate (Phase 3E)."""

    mode: Literal["remix", "re_resolve", "update_intentions"] = "remix"
    audio_intentions: list[dict[str, Any]] | None = None
    force_refresh: bool = False
    change_summary: str | None = None

    @model_validator(mode="after")
    def _validate_mode_payload(self) -> "AudioRegenerateBody":
        if self.mode == "update_intentions" and self.audio_intentions is None:
            raise ValueError("audio_intentions is required when mode='update_intentions'.")
        if self.mode != "update_intentions" and self.audio_intentions is not None:
            raise ValueError(f"audio_intentions is only valid for mode='update_intentions', not '{self.mode}'.")
        return self


class AudioPlanRegenerateBody(BaseModel):
    """Request payload for POST /videos/{video_id}/audio/plan/regenerate (Phase 3F.1)."""

    prompt: str | None = Field(
        default=None,
        max_length=1000,
        description="Optional creative revision guidance for regenerating storyboard audio intentions only.",
    )
    force_refresh: bool = Field(
        default=False,
        description="When True, re-resolves all generated intentions fresh against the local audio library.",
    )
    change_summary: str | None = Field(default=None, max_length=300)


class AudioLibraryRegionOut(BaseModel):
    start_sec: float
    end_sec: float
    description: str | None = None
    event_identity: str | None = None
    quality_limitations: list[str] = Field(default_factory=list)
    verification_status: str = "technical_candidate"


class AudioLibraryLoopPointsOut(BaseModel):
    start_sec: float
    end_sec: float


class AudioLibraryLoudnessOut(BaseModel):
    integrated_lufs: float | None = None
    true_peak_dbtp: float | None = None
    sample_peak_dbfs: float | None = None
    rms_dbfs: float | None = None


class AudioLibraryLicenseOut(BaseModel):
    source_provider: str
    original_asset_id: str | None = None
    source_url: str | None = None
    creator: str | None = None
    license_id: str
    license_url: str | None = None
    commercial_use_allowed: bool = True
    attribution_required: bool = False
    attribution_text: str | None = None
    verification_status: str = "verified"
    verification_date: str | None = None
    license_evidence: str | None = None


class AudioLibraryAssetOut(BaseModel):
    """Read-only authenticated audio library metadata (never exposes absolute filesystem paths)."""

    id: str
    name: str
    description: str = ""
    asset_type: Literal["music", "ambience", "sfx"]
    tags: list[str] = Field(default_factory=list)
    moods: list[str] = Field(default_factory=list)
    environments: list[str] = Field(default_factory=list)
    events: list[str] = Field(default_factory=list)
    energy: str | None = None
    creative_uses: list[str] = Field(default_factory=list)
    duration_seconds: float
    format: str
    sample_rate: int
    channels: int
    file_size_bytes: int
    checksum: str
    loudness: AudioLibraryLoudnessOut | None = None
    loop_suitable: bool = False
    loop_verified: bool = False
    loop_points: AudioLibraryLoopPointsOut | None = None
    usable_regions: list[AudioLibraryRegionOut] = Field(default_factory=list)
    quality_notes: list[str] = Field(default_factory=list)
    license: AudioLibraryLicenseOut
    eligible_for_production: bool
    exclusion_reason: str | None = None
    available_on_disk: bool = True
    preview_url: str


class AudioLibraryListOut(BaseModel):
    total: int
    eligible_count: int
    excluded_count: int
    auto_discovery_enabled: bool
    items: list[AudioLibraryAssetOut] = Field(default_factory=list)




