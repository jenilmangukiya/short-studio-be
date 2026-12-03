"""Local-first intelligent AudioResolver for Shorts Studio (Phase 3C).

Resolves canonical AudioIntention objects against the shared local AudioLibraryCatalog:
- Strict asset_type and production-eligibility gating (zero unverified/ineligible assets).
- Structured multi-signal scoring across factual identity, environments, events, moods,
  energy, and opt-in creative_uses (never allowing creative uses to override incompatible
  factual identity).
- General contextual suitability checks (era/modern artifacts, human voices, indoor/outdoor
  acoustics, physical scale mismatch).
- Playback-behavior and usable-region awareness (one-shot decay preservation, non-destructive
  partial excerpts independent of final timeline placement, conservative handling of complex
  multi-take recordings without verified regions, honest loop_verified tracking).
- Deterministic reuse when inputs remain unchanged, with explicit detection of missing,
  modified, or newly ineligible previously selected files.
- Clean automatic-discovery boundary (local-first; zero external requests when disabled or
  when no online discovery provider is implemented).
"""

from __future__ import annotations

import logging
import re
from typing import Literal, Protocol, runtime_checkable

from app.audio.catalog import AudioLibraryCatalog, _extract_query_tokens, _extract_tokens
from app.audio.planning import (
    AudioIntention,
    AudioProminence,
    ResolvedAssetSummary,
    ResolvedAudioItem,
    ResolvedAudioPlan,
    ResolvedPlaybackPlan,
    SourceRegionSelection,
    intention_fingerprint,
)
from app.audio.types import AudioAsset, AudioTimeRegion
from app.config import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Future Online Discovery Extension Point (No Provider Implemented in Phase 3C)
# ---------------------------------------------------------------------------


@runtime_checkable
class AudioDiscoveryProvider(Protocol):
    """Protocol for future approved online audio discovery providers.

    Not implemented in Phase 3C. When `AUDIO_AUTO_DISCOVERY_ENABLED=true` and a provider
    is supplied, it may search, license-verify, download, and register a new local asset
    into `AudioLibraryCatalog` for permanent reuse.
    """

    provider_name: str

    def discover_and_register(
        self,
        intention: AudioIntention,
        catalog: AudioLibraryCatalog,
    ) -> AudioAsset | None:
        ...


# ---------------------------------------------------------------------------
# General Contextual Suitability Signal Vocabularies (Not Topic-to-Asset Maps)
# ---------------------------------------------------------------------------

_NO_VOICES_CONTEXT_TOKENS: frozenset[str] = frozenset({
    "abandoned",
    "deserted",
    "uninhabited",
    "empty",
    "solitary",
    "no_voices",
    "no_people",
    "no_speech",
    "no_crowd",
    "silent_human",
    "isolated",
})

_ASSET_VOICE_TOKENS: frozenset[str] = frozenset({
    "voice",
    "voices",
    "talking",
    "speech",
    "walla",
    "muttering",
    "crowd",
    "children",
    "choir",
    "vocal",
    "vocals",
    "singer",
    "singing_human",
    "chatter",
    "conversation",
    "conversations",
    "announcement",
    "yelling",
})

_PRE_MODERN_CONTEXT_TOKENS: frozenset[str] = frozenset({
    "historical",
    "pre_industrial",
    "preindustrial",
    "ancient",
    "medieval",
    "antique",
    "17th",
    "18th",
    "19th",
    "sailing",
    "sail",
    "wooden_cabin",
    "no_modern",
    "no_modern_traffic",
    "no_electricity",
    "period",
})

_ASSET_MODERN_ARTIFACT_TOKENS: frozenset[str] = frozenset({
    "car",
    "cars",
    "traffic",
    "van",
    "vans",
    "moped",
    "mopeds",
    "plane",
    "planes",
    "airplane",
    "helicopter",
    "siren",
    "police",
    "refrigerator",
    "fridge",
    "convenience",
    "microwave",
    "dishwasher",
    "appliance",
    "motorboat",
    "subway",
    "tram",
    "highway",
    "jet",
    "automobile",
})

_INDOOR_ENCLOSED_CONTEXT_TOKENS: frozenset[str] = frozenset({
    "indoor",
    "indoor_enclosed",
    "interior",
    "enclosed",
    "room",
    "cabin",
    "basement",
    "cellar",
    "warehouse",
    "archive",
    "library",
    "laboratory",
    "factory",
    "hall",
    "corridor",
    "study",
    "office",
    "vault",
})

_OUTDOOR_WILDLIFE_ASSET_TOKENS: frozenset[str] = frozenset({
    "bird",
    "birds",
    "birdsong",
    "crow",
    "crows",
    "forest",
    "woodland",
    "woods",
    "countryside",
    "garden",
    "cricket",
    "crickets",
    "seagull",
    "seagulls",
    "pigeon",
    "pigeons",
    "meadow",
    "beach",
})

_OUTDOOR_ONLY_CONTEXT_TOKENS: frozenset[str] = frozenset({
    "ocean",
    "sea",
    "maritime",
    "outdoor",
    "outdoors",
    "forest",
    "wilderness",
    "mountain",
    "beach",
    "ship",
    "deck",
    "open_sea",
    "coast",
})

_INDOOR_APPLIANCE_ASSET_TOKENS: frozenset[str] = frozenset({
    "refrigerator",
    "fridge",
    "cooker",
    "kitchen",
    "dishwasher",
    "microwave",
    "store",
    "convenience",
    "shop",
    "office",
    "cabinet",
    "cellar",
})

_LARGE_SCALE_EVENT_TOKENS: frozenset[str] = frozenset({
    "collapse",
    "explosion",
    "rupture",
    "catastrophic",
    "massive",
    "huge",
    "structural_collapse",
    "thunder",
    "demolition",
    "eruption",
    "crash",
})

_SMALL_DELICATE_ASSET_TOKENS: frozenset[str] = frozenset({
    "click",
    "clink",
    "tack",
    "lid",
    "small",
    "light",
    "tiny",
    "page",
    "flip",
    "wrapper",
    "tick",
    "splinter",
    "button",
    "switch",
})

RecordingStructure = Literal[
    "single_event",
    "continuous",
    "repeated_action",
    "multi_take_compilation",
]

_MULTI_TAKE_NOTE_PATTERNS: tuple[str, ...] = (
    "multi-take",
    "multi take",
    "multiple takes",
    "multiple door",
    "multiple strikes",
    "multiple separate",
    "separate bell strikes",
    "separate knock",
    "separate strikes",
    "bursts",
    "assorted",
    "compilation",
    "trim individual take",
    "internal silence gaps",
    "50% silence",
    "3 times",
    "contains full open-and-close",
)

_REPEATED_ACTION_TOKENS: frozenset[str] = frozenset({
    "walking",
    "footsteps",
    "steps",
    "marching",
    "running",
    "chuffing",
    "typing",
    "ticking",
    "clapping",
    "dripping",
})

_SINGLE_EVENT_TOKENS: frozenset[str] = frozenset({
    "single",
    "isolated",
    "one_shot",
    "click",
    "clink",
    "hit",
    "impact",
    "thud",
    "thump",
    "snap",
    "crack",
    "shatter",
    "flip",
    "drop",
    "ting",
    "bong",
    "swish",
    "swell",
})


def _raw_tokens(items: list[str] | str) -> set[str]:
    """Extract lowercase raw word/snake tokens without stripping underscores completely."""
    if isinstance(items, str):
        text = items.lower()
    else:
        text = " ".join(str(x).lower() for x in items if x)
    toks = set(re.findall(r"[a-z0-9_]+", text))
    # Also add sub-tokens split on underscore
    expanded = set(toks)
    for t in toks:
        if "_" in t:
            expanded.update(p for p in t.split("_") if p)
    return expanded


def classify_recording_structure(asset: AudioAsset) -> RecordingStructure:
    """Classify recording structure from factual metadata rather than duration cutoffs alone.

    Distinguishes:
    - `multi_take_compilation`: Explicit multi-take, separate bursts, or silence-fragmented takes
      (regardless of whether the file is 4s or 60s).
    - `continuous`: Music, ambience, or steady sustained soundscapes without take fragmentation.
    - `repeated_action`: Continuous physical action sequences (e.g., walking footsteps, ticking,
      chuffing) suitable for bounded partial excerpts without being a multi-take compilation.
    - `single_event`: Isolated individual physical sound or transient.
    """
    notes_lower = " ".join(asset.technical.quality_notes or []).lower()
    desc_lower = f"{asset.name} {asset.description}".lower()
    combined_lower = f"{notes_lower} {desc_lower}"

    if any(pat in combined_lower for pat in _MULTI_TAKE_NOTE_PATTERNS):
        return "multi_take_compilation"

    if asset.asset_type in ("music", "ambience"):
        return "continuous"

    factual_raw = _raw_tokens([asset.name, asset.description] + list(asset.tags or []) + list(asset.events or []))
    if ("continuous" in combined_lower or "steady" in combined_lower) and not (factual_raw & _SINGLE_EVENT_TOKENS):
        if factual_raw & _REPEATED_ACTION_TOKENS:
            return "repeated_action"
        return "continuous"

    # Walking / footsteps sequence (plural or walking action, without 'single'/'isolated')
    if (factual_raw & _REPEATED_ACTION_TOKENS) and not ({"single", "isolated"} & factual_raw):
        if asset.technical.duration_seconds >= 2.0:
            return "repeated_action"

    return "single_event"


def is_complex_multi_take_asset(asset: AudioAsset) -> bool:
    """Return True when objective metadata indicates a multi-take compilation or multi-event sequence."""
    return classify_recording_structure(asset) == "multi_take_compilation"


def _get_verified_regions(asset: AudioAsset) -> list[AudioTimeRegion]:
    """Return explicitly verified non-destructive usable regions on an asset (never invents regions)."""
    regions: list[AudioTimeRegion] = []
    for ur in asset.technical.usable_regions or []:
        if ur.verification_status == "verified" and 0.0 <= ur.start_sec < ur.end_sec <= asset.technical.duration_seconds + 0.05:
            regions.append(ur)
    if asset.technical.usable_region is not None:
        ur = asset.technical.usable_region
        if ur.verification_status == "verified" and 0.0 <= ur.start_sec < ur.end_sec <= asset.technical.duration_seconds + 0.05:
            if not any(abs(r.start_sec - ur.start_sec) < 0.01 and abs(r.end_sec - ur.end_sec) < 0.01 for r in regions):
                regions.append(ur)
    return regions


def _select_matching_verified_region(
    asset: AudioAsset,
    intention: AudioIntention,
) -> tuple[AudioTimeRegion | None, bool]:
    """Select a verified region matching the intention's sound identity when region identities exist.

    Returns (matched_region, had_identity_mismatch).
    If verified regions declare `event_identity` and NONE match the intention, returns (None, True)
    rather than selecting an unrelated event's verified region.
    """
    verified = _get_verified_regions(asset)
    if not verified:
        return None, False

    req_tokens = (
        _extract_tokens(" ".join(intention.identity_tags or []))
        | _extract_tokens(" ".join(intention.events or []))
        | set(_extract_query_tokens(intention.description))
    )
    best_region: AudioTimeRegion | None = None
    best_overlap = -1
    any_explicit_identity = False

    for ur in verified:
        if ur.event_identity:
            any_explicit_identity = True
            id_tokens = _extract_tokens(ur.event_identity)
            desc_tokens = _extract_tokens(ur.description or "")
            if id_tokens and req_tokens:
                id_overlap = len(req_tokens & id_tokens)
                # Require strong identity agreement (e.g. 'door_slam' requires both 'door' and 'slam',
                # preventing 'door_screech' from falsely matching a 'door_slam' verified region)
                min_id_ratio = 1.0 if len(id_tokens) <= 2 else 0.75
                if (id_overlap / len(id_tokens)) < min_id_ratio:
                    continue
                total_overlap = id_overlap * 2 + len(req_tokens & desc_tokens)
            else:
                total_overlap = 0
            if total_overlap > best_overlap:
                best_overlap = total_overlap
                best_region = ur
        elif ur.description:
            desc_tokens = _extract_tokens(ur.description)
            overlap = len(req_tokens & desc_tokens) if req_tokens else 0
            if overlap > best_overlap:
                best_overlap = overlap
                best_region = ur
        elif best_region is None:
            best_region = ur
            best_overlap = 0

    if best_region is None and any_explicit_identity:
        return None, True
    return best_region, False


def _get_any_annotated_region(asset: AudioAsset) -> AudioTimeRegion | None:
    """Return the primary annotated usable region (verified preferred over technical_candidate)."""
    verified = _get_verified_regions(asset)
    if verified:
        return verified[0]
    if asset.technical.usable_region is not None:
        ur = asset.technical.usable_region
        if 0.0 <= ur.start_sec < ur.end_sec <= asset.technical.duration_seconds + 0.05:
            return ur
    for ur in asset.technical.usable_regions or []:
        if 0.0 <= ur.start_sec < ur.end_sec <= asset.technical.duration_seconds + 0.05:
            return ur
    return None


def check_contextual_suitability(
    asset: AudioAsset,
    intention: AudioIntention,
    global_constraints: list[str] | None = None,
) -> tuple[bool, str | None]:
    """Evaluate general acoustic and contextual suitability between an intention and a candidate asset.

    Inspects BOTH factual identity metadata (`name`, `description`, `tags`, `environments`, `events`)
    and recorded acoustic content notes (`quality_notes` + region `quality_limitations`) so known
    contextual incompatibilities (e.g., distant motorboat or background talking) are enforced
    per-intention without globally excluding an otherwise valid asset.

    Returns (is_suitable, incompatibility_reason).
    """
    ctx_raw = _raw_tokens(
        list(global_constraints or [])
        + list(intention.context_constraints or [])
        + list(intention.environments or [])
    )
    req_raw = _raw_tokens(
        [intention.description]
        + list(intention.identity_tags or [])
        + list(intention.events or [])
        + list(intention.environments or [])
    )

    asset_factual_raw = _raw_tokens(
        [asset.name, asset.description]
        + list(asset.tags or [])
        + list(asset.environments or [])
        + list(asset.events or [])
    )
    region_limit_notes: list[str] = []
    if asset.technical.usable_region:
        region_limit_notes.extend(asset.technical.usable_region.quality_limitations or [])
    for ur in asset.technical.usable_regions or []:
        region_limit_notes.extend(ur.quality_limitations or [])
    asset_notes_raw = _raw_tokens(list(asset.technical.quality_notes or []) + region_limit_notes)
    asset_all_raw = asset_factual_raw | asset_notes_raw

    # 1. Human voices / chatter / crowd incompatibility
    notes_lower = " ".join(list(asset.technical.quality_notes or []) + region_limit_notes).lower()
    asset_has_voices = bool(asset_all_raw & _ASSET_VOICE_TOKENS) or (
        "people talking" in notes_lower
        or "background muttering" in notes_lower
        or "human voices" in notes_lower
    )
    user_wants_voices = bool(req_raw & {"voice", "voices", "crowd", "people", "talking", "choir", "walla"})
    if asset_has_voices and not user_wants_voices:
        if asset.asset_type == "music":
            return False, "Music candidate contains vocals/choir that compete with spoken narration."
        if ctx_raw & _NO_VOICES_CONTEXT_TOKENS or "no_voices" in ctx_raw:
            return False, "Candidate contains background human voices incompatible with uninhabited/no-voices context."

    # 2. Modern mechanical / motorized / electric artifacts in pre-modern or historical settings
    # Checks asset_all_raw (factual metadata + quality_notes) so noted artifacts like 'distant motorboat'
    # or 'overhead planes' are caught for historical/no-modern contexts without globally excluding the asset.
    if asset.asset_type in ("ambience", "sfx"):
        is_pre_modern = bool(ctx_raw & _PRE_MODERN_CONTEXT_TOKENS)
        explicit_no_modern = bool(ctx_raw & {"no_modern", "no_modern_traffic", "no_electricity"})
        if is_pre_modern or explicit_no_modern:
            modern_hits = asset_all_raw & _ASSET_MODERN_ARTIFACT_TOKENS
            if not explicit_no_modern:
                modern_hits = modern_hits - req_raw
            if modern_hits:
                return (
                    False,
                    f"Candidate contains modern artifacts ({', '.join(sorted(modern_hits))}) incompatible with historical/pre-modern setting.",
                )

    # 3. Enclosed indoor vs. outdoor wildlife mismatch
    if asset.asset_type == "ambience":
        wants_outdoor_cue = bool(req_raw & (_OUTDOOR_WILDLIFE_ASSET_TOKENS | {"window", "outside", "exterior", "rain", "storm", "wind"}))
        is_enclosed_indoor = bool(ctx_raw & _INDOOR_ENCLOSED_CONTEXT_TOKENS) and not bool(ctx_raw & _OUTDOOR_ONLY_CONTEXT_TOKENS)
        if is_enclosed_indoor and not wants_outdoor_cue:
            outdoor_hits = asset_all_raw & _OUTDOOR_WILDLIFE_ASSET_TOKENS
            if outdoor_hits:
                return (
                    False,
                    f"Outdoor wildlife/nature candidate ({', '.join(sorted(outdoor_hits))}) incompatible with enclosed indoor setting.",
                )

        is_pure_outdoor = bool(ctx_raw & _OUTDOOR_ONLY_CONTEXT_TOKENS) and not bool(ctx_raw & _INDOOR_ENCLOSED_CONTEXT_TOKENS)
        wants_appliance = bool(req_raw & _INDOOR_APPLIANCE_ASSET_TOKENS)
        if is_pure_outdoor and not wants_appliance:
            indoor_app_hits = asset_factual_raw & _INDOOR_APPLIANCE_ASSET_TOKENS
            if indoor_app_hits:
                return (
                    False,
                    f"Indoor appliance/interior candidate ({', '.join(sorted(indoor_app_hits))}) incompatible with outdoor/maritime setting.",
                )

    # 4. Physical scale mismatch for SFX (e.g., tiny click/clink for massive structural collapse)
    if asset.asset_type == "sfx":
        if req_raw & _LARGE_SCALE_EVENT_TOKENS:
            small_hits = (asset_factual_raw & _SMALL_DELICATE_ASSET_TOKENS) - req_raw
            if small_hits and not (asset_factual_raw & _LARGE_SCALE_EVENT_TOKENS):
                return (
                    False,
                    f"Small/lightweight SFX ({', '.join(sorted(small_hits))}) is scale-incompatible with large-scale event.",
                )

    return True, None


def _build_asset_summary(asset: AudioAsset) -> ResolvedAssetSummary:
    """Build compact server-authored display & license summary for a resolved audio asset."""
    return ResolvedAssetSummary(
        id=asset.id,
        name=asset.name,
        description=asset.description or "",
        asset_type=asset.asset_type,
        duration_seconds=asset.technical.duration_seconds,
        license_id=asset.license.license_id,
        source_provider=asset.license.source_provider,
        creator=asset.license.creator,
        commercial_use_allowed=asset.license.commercial_use_allowed,
        attribution_required=asset.license.attribution_required,
        attribution_text=asset.license.attribution_text,
        eligible_for_production=asset.is_eligible_for_production,
        preview_url=f"/audio-library/assets/{asset.id}/preview",
    )


class AudioResolver:
    """Deterministic local-first audio asset resolver backed by AudioLibraryCatalog."""

    def __init__(
        self,
        catalog: AudioLibraryCatalog | None = None,
        auto_discovery_enabled: bool | None = None,
        discovery_provider: AudioDiscoveryProvider | None = None,
    ) -> None:
        self.catalog = catalog or AudioLibraryCatalog(settings.resolved_audio_library_dir)
        self.auto_discovery_enabled = (
            settings.audio_auto_discovery_enabled
            if auto_discovery_enabled is None
            else bool(auto_discovery_enabled)
        )
        self.discovery_provider = discovery_provider

    def resolve_plan(
        self,
        intentions: list[AudioIntention],
        global_constraints: list[str] | None = None,
        previous_plan: ResolvedAudioPlan | dict | None = None,
        force_refresh: bool = False,
    ) -> ResolvedAudioPlan:
        """Resolve a list of AudioIntentions into a canonical ResolvedAudioPlan."""
        constraints = [c.strip() for c in (global_constraints or []) if c and c.strip()]
        prev_by_fp: dict[str, ResolvedAudioItem] = {}

        if not force_refresh and previous_plan is not None:
            prev_obj = (
                previous_plan
                if isinstance(previous_plan, ResolvedAudioPlan)
                else ResolvedAudioPlan.model_validate(previous_plan)
            )
            for item in prev_obj.items:
                if item.status == "resolved" and item.selected_asset_id:
                    fp = intention_fingerprint(item.intention, prev_obj.context_constraints)
                    prev_by_fp[fp] = item

        mode = (
            "local_first_no_provider"
            if (self.auto_discovery_enabled and self.discovery_provider is None)
            else "local_only"
        )
        plan_warnings: list[str] = []
        if self.auto_discovery_enabled and self.discovery_provider is None:
            plan_warnings.append(
                "AUDIO_AUTO_DISCOVERY_ENABLED is true, but no online discovery provider is implemented; "
                "operating local-only without external requests."
            )

        resolved_items: list[ResolvedAudioItem] = []
        for intention in intentions:
            fp = intention_fingerprint(intention, constraints)
            prev_item = prev_by_fp.get(fp)
            item, item_warnings = self.resolve_intention(
                intention=intention,
                global_constraints=constraints,
                previous_item=prev_item,
                force_refresh=force_refresh,
            )
            plan_warnings.extend(item_warnings)
            resolved_items.append(item)

        return ResolvedAudioPlan(
            schema_version=1,
            resolution_mode=mode,
            auto_discovery_enabled=self.auto_discovery_enabled,
            context_constraints=constraints,
            items=resolved_items,
            warnings=plan_warnings,
        )

    def resolve_intention(
        self,
        intention: AudioIntention,
        global_constraints: list[str] | None = None,
        previous_item: ResolvedAudioItem | None = None,
        force_refresh: bool = False,
    ) -> tuple[ResolvedAudioItem, list[str]]:
        """Resolve one AudioIntention deterministically against the local library."""
        warnings: list[str] = []
        constraints = [c.strip() for c in (global_constraints or []) if c and c.strip()]

        # 1. Explicit intentional silence
        if intention.playback.behavior == "silence":
            return (
                ResolvedAudioItem(
                    intention=intention,
                    status="omitted_silence",
                    selection_rationale="Intentional creative silence preserved; no audio asset attached.",
                ),
                warnings,
            )

        # 2. Deterministic reuse check when inputs are unchanged
        if not force_refresh and previous_item is not None and previous_item.selected_asset_id:
            reused, reuse_issue = self._try_reuse_previous_asset(intention, previous_item, constraints)
            if reused is not None:
                return reused, warnings
            if reuse_issue:
                warnings.append(reuse_issue)
                # Try fresh local resolution; if nothing valid exists, report explicit unavailable status
                fresh, fresh_warnings = self._resolve_fresh(intention, constraints)
                warnings.extend(fresh_warnings)
                if fresh.status != "resolved":
                    return (
                        ResolvedAudioItem(
                            intention=intention,
                            status="unresolved_asset_unavailable",
                            unresolved_reason=f"{reuse_issue} No valid local replacement asset was found.",
                            discovery_attempted=fresh.discovery_attempted,
                            discovery_note=fresh.discovery_note,
                        ),
                        warnings,
                    )
                fresh.selection_rationale = f"Re-resolved after prior asset became invalid ({reuse_issue}). {fresh.selection_rationale}"
                return fresh, warnings

        # 3. Fresh local-first resolution
        fresh, fresh_warnings = self._resolve_fresh(intention, constraints)
        warnings.extend(fresh_warnings)
        return fresh, warnings

    def _try_reuse_previous_asset(
        self,
        intention: AudioIntention,
        previous_item: ResolvedAudioItem,
        constraints: list[str],
    ) -> tuple[ResolvedAudioItem | None, str | None]:
        """Validate a previously selected asset on disk (existence, checksum, eligibility, context)."""
        prev_id = previous_item.selected_asset_id
        if not prev_id:
            return None, None

        asset = self.catalog.get(prev_id)
        if asset is None:
            return None, f"Previously selected asset '{prev_id}' is no longer in the audio catalog."

        if asset.asset_type != intention.asset_type:
            return None, f"Previously selected asset '{prev_id}' changed type to '{asset.asset_type}'."

        if not asset.is_eligible_for_production:
            return None, f"Previously selected asset '{prev_id}' is no longer eligible for production."

        val = self.catalog.validator.validate_asset(asset, check_file_on_disk=True)
        if not val.is_valid:
            return None, f"Previously selected asset '{prev_id}' failed disk/checksum validation: {'; '.join(val.errors)}"

        if previous_item.selected_asset_checksum and asset.technical.checksum != previous_item.selected_asset_checksum:
            return (
                None,
                f"Previously selected asset '{prev_id}' checksum changed "
                f"(expected {previous_item.selected_asset_checksum[:12]}, got {asset.technical.checksum[:12]}).",
            )

        suitable, reason = check_contextual_suitability(asset, intention, constraints)
        if not suitable:
            return None, f"Previously selected asset '{prev_id}' is contextually incompatible: {reason}"

        playback_plan, quality_warnings, region_error = self._build_playback_plan(asset, intention)
        if region_error is not None:
            return None, f"Previously selected asset '{prev_id}' lacks a valid usable region: {region_error}"

        return (
            ResolvedAudioItem(
                intention=intention,
                status="resolved",
                selected_asset_id=asset.id,
                selected_asset_path=asset.technical.path,
                selected_asset_checksum=asset.technical.checksum,
                selected_asset_duration_seconds=asset.technical.duration_seconds,
                selected_asset_summary=_build_asset_summary(asset),
                selection_rationale=f"Deterministically reused verified local asset '{asset.id}' (unchanged inputs & checksum).",
                match_score=previous_item.match_score,
                used_creative_substitution=previous_item.used_creative_substitution,
                playback_plan=playback_plan,
                quality_warnings=quality_warnings,
                reused_previous_selection=True,
            ),
            None,
        )

    def _resolve_fresh(
        self,
        intention: AudioIntention,
        constraints: list[str],
    ) -> tuple[ResolvedAudioItem, list[str]]:
        """Score all eligible local candidates matching asset_type and pick the best suitable match."""
        warnings: list[str] = []
        cat = self.catalog.load_catalog()

        eligible_pool: list[AudioAsset] = []
        for asset in cat.assets:
            if asset.asset_type != intention.asset_type:
                continue
            if not asset.is_eligible_for_production:
                continue
            if not self.catalog.verify_asset_disk_state(asset):
                continue
            eligible_pool.append(asset)

        scored: list[dict] = []
        context_rejected: list[tuple[str, str]] = []
        region_rejected: list[tuple[str, str]] = []

        for asset in eligible_pool:
            score_info = self._score_candidate(asset, intention)
            if score_info is None:
                continue

            suitable, incompat_reason = check_contextual_suitability(asset, intention, constraints)
            if not suitable:
                context_rejected.append((asset.id, incompat_reason or "Contextually incompatible"))
                continue

            playback_plan, quality_warnings, region_error = self._build_playback_plan(asset, intention)
            if region_error is not None:
                region_rejected.append((asset.id, region_error))
                continue

            # Playback-fit adjustments grounded in recording structure (duration is supporting signal only)
            final_score = score_info["score"]
            structure = classify_recording_structure(asset)
            if intention.playback.behavior in ("one_shot", "repeated_events"):
                if structure == "single_event":
                    final_score += 1.5
                elif structure == "repeated_action":
                    final_score -= 1.0  # prefer isolated event over continuous sequence for single hits
                elif structure == "multi_take_compilation":
                    final_score -= 2.5
            elif intention.playback.behavior == "partial_excerpt":
                if structure in ("continuous", "repeated_action"):
                    final_score += 1.0
                if intention.playback.target_duration_seconds:
                    if asset.technical.duration_seconds >= intention.playback.target_duration_seconds:
                        final_score += 0.5
            elif intention.playback.behavior in ("continuous", "loop_or_extend"):
                if structure == "continuous":
                    final_score += 1.0
                if intention.playback.target_duration_seconds:
                    target_d = intention.playback.target_duration_seconds
                    if asset.technical.duration_seconds >= target_d:
                        final_score += 0.5
                    elif asset.technical.loop_verified:
                        final_score += 0.4

            # Mild penalty for quality caveats (voices / clipping / hot level)
            notes_low = " ".join(asset.technical.quality_notes or []).lower()
            if "people talking" in notes_low or "muttering" in notes_low:
                final_score -= 1.0
            if asset.technical.loudness and asset.technical.loudness.true_peak_dbtp is not None:
                if asset.technical.loudness.true_peak_dbtp > 0.3:
                    final_score -= 0.75

            scored.append(
                {
                    "asset": asset,
                    "score": round(final_score, 4),
                    "factual_score": score_info["factual_score"],
                    "coverage": score_info["coverage"],
                    "used_creative": score_info["used_creative"],
                    "matched_terms": score_info["matched_terms"],
                    "structure_rank": 1 if structure == "single_event" else (0 if structure in ("continuous", "repeated_action") else -1),
                    "playback_plan": playback_plan,
                    "quality_warnings": quality_warnings,
                }
            )

        integrity_rejected: list[tuple[str, str]] = []
        if scored:
            # Deterministic ranking & tie-break by asset.id ascending
            scored.sort(
                key=lambda c: (
                    -c["score"],
                    -c["factual_score"],
                    -c["structure_rank"],
                    c["asset"].id,
                )
            )
            # Full SHA-256 checksum & disk validation on ranked candidates; fall through if top candidate is tampered!
            for candidate in scored:
                asset = candidate["asset"]
                val = self.catalog.validator.validate_asset(asset, check_file_on_disk=True)
                if not val.is_valid:
                    err_msg = "; ".join(val.errors)
                    warnings.append(f"Candidate '{asset.id}' failed disk/checksum integrity check: {err_msg}")
                    integrity_rejected.append((asset.id, err_msg))
                    continue

                sub_note = " (with opt-in creative_uses match)" if candidate["used_creative"] else ""
                rationale = (
                    f"Selected local {asset.asset_type} '{asset.id}' ({asset.name}) "
                    f"[score={candidate['score']:.2f}, factual={candidate['factual_score']:.2f}, coverage={candidate['coverage']:.2f}; "
                    f"matched={', '.join(candidate['matched_terms'][:8])}]{sub_note}."
                )
                return (
                    ResolvedAudioItem(
                        intention=intention,
                        status="resolved",
                        selected_asset_id=asset.id,
                        selected_asset_path=asset.technical.path,
                        selected_asset_checksum=asset.technical.checksum,
                        selected_asset_duration_seconds=asset.technical.duration_seconds,
                        selected_asset_summary=_build_asset_summary(asset),
                        selection_rationale=rationale,
                        match_score=candidate["score"],
                        used_creative_substitution=candidate["used_creative"],
                        playback_plan=candidate["playback_plan"],
                        quality_warnings=candidate["quality_warnings"],
                    ),
                    warnings,
                )

            details = "; ".join(f"{aid}: {msg}" for aid, msg in integrity_rejected[:3])
            return (
                ResolvedAudioItem(
                    intention=intention,
                    status="unresolved_asset_unavailable",
                    unresolved_reason=f"All matching local candidate(s) failed disk/checksum integrity validation ({details}).",
                ),
                warnings,
            )

        # No suitable local asset found — check discovery boundary honestly (never fabricate!)
        discovery_attempted = False
        discovery_note: str | None = None
        if self.auto_discovery_enabled:
            if self.discovery_provider is not None:
                discovery_attempted = True
                discovered = self.discovery_provider.discover_and_register(intention, self.catalog)
                if discovered is not None and discovered.is_eligible_for_production:
                    playback_plan, quality_warnings, region_error = self._build_playback_plan(discovered, intention)
                    if region_error is None:
                        return (
                            ResolvedAudioItem(
                                intention=intention,
                                status="resolved",
                                selected_asset_id=discovered.id,
                                selected_asset_path=discovered.technical.path,
                                selected_asset_checksum=discovered.technical.checksum,
                                selected_asset_duration_seconds=discovered.technical.duration_seconds,
                                selected_asset_summary=_build_asset_summary(discovered),
                                selection_rationale=f"Discovered and registered via '{self.discovery_provider.provider_name}'.",
                                playback_plan=playback_plan,
                                quality_warnings=quality_warnings,
                                discovery_attempted=True,
                            ),
                            warnings,
                        )
            else:
                discovery_note = (
                    "Automatic audio discovery is enabled, but no online discovery provider is implemented; "
                    "omitting cue gracefully without external requests."
                )

        if region_rejected and not context_rejected:
            details = "; ".join(f"{aid}: {msg}" for aid, msg in region_rejected[:3])
            return (
                ResolvedAudioItem(
                    intention=intention,
                    status="unresolved_no_verified_region",
                    unresolved_reason=f"Matching recording(s) lack verified usable regions for requested playback ({details}).",
                    discovery_attempted=discovery_attempted,
                    discovery_note=discovery_note,
                ),
                warnings,
            )

        if context_rejected:
            details = "; ".join(f"{aid}: {msg}" for aid, msg in context_rejected[:3])
            return (
                ResolvedAudioItem(
                    intention=intention,
                    status="unresolved_context_incompatible",
                    unresolved_reason=f"All lexically matching local assets were contextually incompatible ({details}).",
                    discovery_attempted=discovery_attempted,
                    discovery_note=discovery_note,
                ),
                warnings,
            )

        return (
            ResolvedAudioItem(
                intention=intention,
                status="unresolved_no_match",
                unresolved_reason=(
                    f"No eligible local {intention.asset_type} asset met relevance threshold for "
                    f"'{intention.description}'."
                ),
                discovery_attempted=discovery_attempted,
                discovery_note=discovery_note,
            ),
            warnings,
        )

    def _score_candidate(self, asset: AudioAsset, intention: AudioIntention) -> dict | None:
        """Compute structured relevance score across factual identity, environment, event, mood, and opt-in creative_uses."""
        # Build normalized token sets for asset fields
        a_name = _extract_tokens(asset.name)
        a_tags = _extract_tokens(" ".join(asset.tags))
        a_events = _extract_tokens(" ".join(asset.events))
        a_envs = _extract_tokens(" ".join(asset.environments))
        a_moods = _extract_tokens(" ".join(asset.moods))
        a_desc = _extract_tokens(asset.description)
        a_creative = _extract_tokens(" ".join(asset.creative_uses))
        a_core = a_name | a_tags | a_events | a_envs
        a_factual_all = a_core | a_moods

        # Build structured query token buckets from intention
        q_identity = _extract_tokens(" ".join(intention.identity_tags))
        q_envs = _extract_tokens(" ".join(intention.environments))
        q_events = _extract_tokens(" ".join(intention.events))
        q_moods = _extract_tokens(" ".join(intention.moods))
        q_desc = set(_extract_query_tokens(intention.description))

        structured_terms = q_identity | q_envs | q_events | q_moods
        all_query_terms = structured_terms if structured_terms else q_desc
        if not all_query_terms:
            return None

        # Also include up to core descriptive nouns if structured tags are sparse
        if len(structured_terms) < 2 and q_desc:
            all_query_terms = structured_terms | q_desc

        score = 0.0
        factual_score = 0.0
        matched_terms: list[str] = []
        factual_matched_terms: set[str] = set()
        core_hits = 0
        used_creative = False

        for tok in sorted(all_query_terms):
            hit_score = 0.0
            hit_factual = 0.0

            if tok in a_name:
                hit_score = max(hit_score, 4.0)
                hit_factual = max(hit_factual, 4.0)
                core_hits += 1
            if tok in a_tags:
                hit_score = max(hit_score, 3.5)
                hit_factual = max(hit_factual, 3.5)
                core_hits += 1
            if tok in a_events and (tok in q_events or tok in q_identity or tok in q_desc):
                hit_score = max(hit_score, 3.5)
                hit_factual = max(hit_factual, 3.5)
                core_hits += 1
            if tok in a_envs and (tok in q_envs or tok in q_identity or tok in q_desc):
                hit_score = max(hit_score, 3.2)
                hit_factual = max(hit_factual, 3.2)
                core_hits += 1
            if tok in a_moods and (tok in q_moods or intention.asset_type == "music" or tok in q_desc):
                hit_score = max(hit_score, 2.8 if intention.asset_type == "music" else 2.2)
                hit_factual = max(hit_factual, 2.8 if intention.asset_type == "music" else 2.2)
            if hit_score == 0.0 and tok in a_desc:
                hit_score = 1.0
            if hit_score == 0.0 and intention.allow_creative_substitution and tok in a_creative:
                hit_score = 1.6
                used_creative = True

            if hit_score > 0.0:
                score += hit_score
                matched_terms.append(tok)
                if hit_factual > 0.0:
                    factual_score += hit_factual
                    factual_matched_terms.add(tok)

        if not matched_terms:
            return None

        # Energy alignment bonus for music/ambience
        if intention.energy and asset.energy and intention.energy.lower() == asset.energy.lower():
            score += 1.2
            factual_score += 1.2

        coverage = len(matched_terms) / len(all_query_terms)

        # Strict factual grounding: creative_uses can NEVER carry an asset without factual anchor
        if not factual_matched_terms:
            return None
        if len(factual_matched_terms) < len(matched_terms) / 2.0:
            return None

        # Require core identity grounding for SFX and ambience (mood alone cannot match an SFX/ambience)
        if intention.asset_type in ("sfx", "ambience"):
            if core_hits == 0:
                return None
            # If explicit identity_tags or events were given, require at least one factual hit on them
            key_factual_req = q_identity | q_events
            if key_factual_req:
                factual_identity_hits = key_factual_req & (a_core | (a_creative if intention.allow_creative_substitution else set()))
                if not factual_identity_hits:
                    return None
                # Also require at least 1 pure factual core hit (not solely creative)
                if not (key_factual_req & a_core) and not (q_envs & a_envs):
                    return None
            min_cov = 0.50 if len(all_query_terms) >= 3 else 0.60
            if coverage < min_cov:
                return None
        else:
            # Music relies heavily on moods + musical characteristics
            min_cov = 0.45 if (q_moods and (q_moods & (a_moods | a_tags))) else 0.60
            if coverage < min_cov:
                return None

        # Multi-term guard: reject single incidental token match on >= 3-term query
        if len(all_query_terms) >= 3 and len(matched_terms) < 2:
            return None

        return {
            "score": round(score, 4),
            "factual_score": round(factual_score, 4),
            "coverage": round(coverage, 4),
            "used_creative": used_creative,
            "matched_terms": matched_terms,
        }

    def _build_playback_plan(
        self,
        asset: AudioAsset,
        intention: AudioIntention,
    ) -> tuple[ResolvedPlaybackPlan | None, list[str], str | None]:
        """Compute non-destructive source extraction region and Phase 3D playback instructions.

        Returns (playback_plan, quality_warnings, blocking_region_error).
        """
        pb = intention.playback
        dur = asset.technical.duration_seconds
        structure = classify_recording_structure(asset)
        is_multi = structure == "multi_take_compilation"
        matched_verified, region_id_mismatch = _select_matching_verified_region(asset, intention)
        any_region = matched_verified or (_get_any_annotated_region(asset) if not region_id_mismatch else None)

        quality_warnings: list[str] = list(asset.technical.quality_notes or [])

        # Add loudness/headroom advisories without modifying source files or imposing fixed mixing gains
        if asset.technical.loudness is not None:
            tp = asset.technical.loudness.true_peak_dbtp
            lufs = asset.technical.loudness.integrated_lufs
            if tp is not None and tp > -0.5:
                quality_warnings.append(
                    f"High true peak ({tp:+.1f} dBTP); Phase 3D mixer should apply headroom protection."
                )
            if asset.asset_type == "ambience" and lufs is not None and lufs > -16.0:
                quality_warnings.append(
                    f"Hot ambience source level ({lufs:.1f} LUFS); Phase 3D mixer should balance relative to narration."
                )

        # Determine non-destructive source region conservatively without inventing regions
        # or falsely marking unverified/technical_candidate spans as semantically verified.
        source_region: SourceRegionSelection | None = None
        # Only honor target_duration_seconds for bounded_seconds; for match_anchor defer exact
        # extraction length to Phase 3D once actual Vosk-aligned anchor duration is known.
        bounded_target_dur = (
            pb.target_duration_seconds if pb.duration_mode == "bounded_seconds" else None
        )

        if pb.behavior in ("one_shot", "repeated_events"):
            if is_multi:
                if matched_verified is not None:
                    source_region = SourceRegionSelection(
                        start_sec=matched_verified.start_sec,
                        end_sec=matched_verified.end_sec,
                        region_kind="verified_region",
                        verification_status="verified",
                        notes=matched_verified.description or "Using verified single-event region from multi-take recording.",
                    )
                else:
                    reason_detail = (
                        "none of its verified usable regions match the requested sound identity"
                        if region_id_mismatch
                        else f"has no verified usable region for clean {pb.behavior} playback"
                    )
                    return (
                        None,
                        quality_warnings,
                        f"Complex multi-take recording '{asset.id}' ({dur:.1f}s) {reason_detail}.",
                    )
            else:
                # Preserve full transient attack, body, and natural decay (never arbitrarily cut mid-transient!)
                if matched_verified is not None:
                    source_region = SourceRegionSelection(
                        start_sec=matched_verified.start_sec,
                        end_sec=matched_verified.end_sec,
                        region_kind="verified_region",
                        verification_status="verified",
                        notes=matched_verified.description or "Verified active transient region preserving full decay.",
                    )
                elif any_region is not None:
                    source_region = SourceRegionSelection(
                        start_sec=any_region.start_sec,
                        end_sec=any_region.end_sec,
                        region_kind="continuous_excerpt",
                        verification_status=any_region.verification_status,
                        notes=any_region.description or "Technical candidate active region (not semantically verified).",
                    )
                else:
                    source_region = SourceRegionSelection(
                        start_sec=0.0,
                        end_sec=round(dur, 4),
                        region_kind="full_asset",
                        verification_status="technical_candidate",
                        notes="Complete individual recording preserved to maintain natural attack, body, and decay.",
                    )

        elif pb.behavior == "partial_excerpt":
            if is_multi:
                if matched_verified is not None:
                    region_end = matched_verified.end_sec
                    if bounded_target_dur is not None:
                        region_end = min(matched_verified.end_sec, matched_verified.start_sec + bounded_target_dur)
                    source_region = SourceRegionSelection(
                        start_sec=matched_verified.start_sec,
                        end_sec=round(region_end, 4),
                        region_kind="verified_region",
                        verification_status="verified",
                        notes=matched_verified.description or "Bounded excerpt within verified usable region (independent of final timeline placement).",
                    )
                else:
                    reason_detail = (
                        "verified usable region identities do not match the requested sound"
                        if region_id_mismatch
                        else "has no verified usable region; refusing to assume its opening seconds contain the requested event"
                    )
                    return (
                        None,
                        quality_warnings,
                        f"Complex recording '{asset.id}' ({dur:.1f}s) {reason_detail}.",
                    )
            else:
                # Continuous or repeated-action recording: respect verified/annotated boundaries
                if region_id_mismatch:
                    return (
                        None,
                        quality_warnings,
                        f"Recording '{asset.id}' verified region identities do not match the requested sound.",
                    )
                base_start = any_region.start_sec if any_region is not None else 0.0
                base_end = any_region.end_sec if any_region is not None else dur
                avail = base_end - base_start
                is_ver = matched_verified is not None
                ver_status = "verified" if is_ver else (any_region.verification_status if any_region else "technical_candidate")

                if bounded_target_dur is not None and bounded_target_dur < avail:
                    end_sec = round(base_start + bounded_target_dur, 4)
                    source_region = SourceRegionSelection(
                        start_sec=round(base_start, 4),
                        end_sec=end_sec,
                        region_kind="verified_region" if is_ver else "continuous_excerpt",
                        verification_status=ver_status,
                        notes="Bounded excerpt independent of final timeline placement.",
                    )
                else:
                    source_region = SourceRegionSelection(
                        start_sec=round(base_start, 4),
                        end_sec=round(base_end, 4),
                        region_kind="verified_region" if is_ver else "full_asset",
                        verification_status=ver_status,
                        notes=(
                            "Full eligible source span preserved; Phase 3D determines final excerpt length from aligned anchor."
                            if pb.duration_mode == "match_anchor"
                            else "Full usable span of continuous source recording."
                        ),
                    )

        else:
            # continuous / loop_or_extend
            if is_multi and matched_verified is None:
                return (
                    None,
                    quality_warnings,
                    f"Multi-take recording '{asset.id}' is unsuitable for continuous playback without a matching verified continuous region.",
                )
            base_start = matched_verified.start_sec if matched_verified is not None else 0.0
            base_end = matched_verified.end_sec if matched_verified is not None else dur
            is_ver = matched_verified is not None
            ver_status = "verified" if is_ver else "technical_candidate"

            if bounded_target_dur is not None and bounded_target_dur < (base_end - base_start):
                source_region = SourceRegionSelection(
                    start_sec=round(base_start, 4),
                    end_sec=round(base_start + bounded_target_dur, 4),
                    region_kind="verified_region" if is_ver else "continuous_excerpt",
                    verification_status=ver_status,
                    notes="Continuous source bounded to requested target playback duration with fades.",
                )
            else:
                source_region = SourceRegionSelection(
                    start_sec=round(base_start, 4),
                    end_sec=round(base_end, 4),
                    region_kind="verified_region" if is_ver else "full_asset",
                    verification_status=ver_status,
                    notes=(
                        "Full continuous source span available; Phase 3D resolves final trim/extension against aligned anchor duration."
                        if pb.duration_mode == "match_anchor"
                        else "Full continuous source span available for playback."
                    ),
                )

        # Loop / extension strategy (honest loop_verified tracking — never auto-loop one-shots!)
        loop_strategy = "none"
        crossfade_sec = pb.crossfade_seconds
        usable_dur = source_region.duration_seconds if source_region else dur
        needs_extension = (
            pb.behavior == "loop_or_extend"
            or (pb.allow_looping and bounded_target_dur is not None and usable_dur < bounded_target_dur)
            or (pb.allow_looping and pb.duration_mode == "match_anchor" and asset.asset_type in ("music", "ambience"))
        )

        if needs_extension:
            if asset.asset_type in ("music", "ambience") and structure == "continuous" and usable_dur >= 3.0:
                loop_strategy = "crossfade_loop"
                if crossfade_sec is None:
                    crossfade_sec = round(min(1.5, usable_dur * 0.15), 2)
                if not asset.technical.loop_verified:
                    if asset.technical.loop_suitable:
                        quality_warnings.append(
                            "Creator-labeled loopable asset has not been verified for seamless looping; "
                            f"Phase 3D should apply {crossfade_sec:.2f}s crossfade if extended."
                        )
                    else:
                        quality_warnings.append(
                            f"Asset is not verified as a seamless loop; Phase 3D should apply {crossfade_sec:.2f}s crossfade if extended."
                        )
            else:
                loop_strategy = "shorter_playback"
                quality_warnings.append(
                    "Asset cannot be naturally looped/extended; falling back to shorter single playback."
                )

        # Default gentle fades for continuous/partial playback; 0.0 for crisp one-shot attacks
        default_fi = 0.5 if pb.behavior in ("continuous", "loop_or_extend", "partial_excerpt") else 0.0
        default_fo = 0.8 if pb.behavior in ("continuous", "loop_or_extend", "partial_excerpt") else 0.0
        fade_in = pb.fade_in_seconds if pb.fade_in_seconds is not None else default_fi
        fade_out = pb.fade_out_seconds if pb.fade_out_seconds is not None else default_fo

        # Intended playback duration:
        # - match_anchor -> None (deferred to Phase 3D actual aligned anchor duration!)
        # - bounded_seconds -> pb.target_duration_seconds (or usable_dur for one_shot preserving decay)
        # - one_shot natural -> full usable_dur preserving transient attack/body/decay
        if pb.duration_mode == "match_anchor":
            intended_dur = None
        elif pb.behavior == "one_shot" and pb.preserve_transient_decay:
            intended_dur = round(usable_dur, 4)
        else:
            intended_dur = bounded_target_dur

        plan = ResolvedPlaybackPlan(
            behavior=pb.behavior,
            duration_mode=pb.duration_mode,
            source_region=source_region,
            intended_duration_seconds=intended_dur,
            loop_strategy=loop_strategy,
            loop_verified=bool(asset.technical.loop_verified),
            preserve_transient_decay=pb.preserve_transient_decay,
            repeat_count=pb.repeat_count,
            repeat_anchors=list(pb.repeat_anchors),
            fade_in_seconds=fade_in,
            fade_out_seconds=fade_out,
            crossfade_seconds=crossfade_sec if loop_strategy == "crossfade_loop" else None,
            prominence=intention.prominence,
        )
        return plan, quality_warnings, None
