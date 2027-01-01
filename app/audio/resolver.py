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

import inspect
import logging
import re
from typing import Any, Callable, Literal, Protocol, runtime_checkable

from app.audio.catalog import (
    AudioLibraryCatalog,
    _extract_query_tokens,
    _extract_tokens,
    _normalize_token,
    split_positive_and_negated_terms,
)
from app.audio.discovery.http_client import DiscoveryHttpError
from app.audio.discovery.types import (
    DiscoveryAttemptResult,
    DiscoveryBudget,
    DiscoverySessionTracker,
)
from app.audio.planning import (
    AudioCandidateDiagnostic,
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
from app.audio.variety import recent_use_penalty
from app.config import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Future Online Discovery Extension Point (No Provider Implemented in Phase 3C)
# ---------------------------------------------------------------------------


@runtime_checkable
class AudioDiscoveryProvider(Protocol):
    """Protocol for approved local-first automatic audio discovery providers.

    When `AUDIO_AUTO_DISCOVERY_ENABLED=true` and an authorized background provider is
    supplied, `discover_and_register` may search, strictly license-verify, download into
    private staging, inspect, and atomically register a new local asset into
    `AudioLibraryCatalog`. The caller `AudioResolver` always re-runs canonical local
    resolution afterward rather than bypassing scoring, contextual, or playback checks.
    """

    provider_name: str

    def discover_and_register(
        self,
        intention: AudioIntention,
        catalog: AudioLibraryCatalog,
        *,
        global_constraints: list[str] | None = None,
        session: DiscoverySessionTracker | None = None,
        fit_check: Callable[[AudioAsset], tuple[bool, str | None]] | None = None,
        cancellation_check: Callable[[], None] | None = None,
    ) -> DiscoveryAttemptResult | AudioAsset | None:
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
    "early_20th_century",
    "1915",
    "1916",
    "sailing",
    "sail",
    "wooden_cabin",
    "no_modern",
    "no_modern_traffic",
    "no_modern_machinery",
    "no_electricity",
    "period",
})

_PROHIBITABLE_MUSIC_CONCEPTS: frozenset[str] = frozenset({
    "vocal",
    "voice",
    "choir",
    "singer",
    "sing",
    "percussion",
    "drum",
    "brass",
    "synthesizer",
    "synth",
    "electronic",
    "guitar",
    "piano",
    "orchestral",
    "classical",
    "rock",
    "jazz",
    "lofi",
})

_MUSIC_PROSE_NON_IDENTITY_TOKENS: frozenset[str] = frozenset({
    "story", "account", "narrative", "narration", "voiceover",
    "video", "scene", "beat", "section", "chapter",
    "open", "opening", "middle", "end", "ending", "resolution", "rescue", "survival",
    "journey", "expedition", "viewer", "audience", "throughout",
    "entire", "overall", "gradual", "gradually", "lift", "shift",
    "progression", "pacing", "pace", "pac", "measure", "measur",
    "support", "overpower", "compete", "leave", "space", "brief", "moment",
    "hard", "won", "tone", "score", "underscore", "soundtrack",
    "piece", "composition", "character", "characteristic", "texture", "feel", "style",
    "explain", "explanation", "educational", "documentary", "historical",
    "scientific", "science", "everyday", "human", "life",
})

_GENERIC_MUSIC_TOKENS: frozenset[str] = frozenset({
    "instrumental", "minimal", "low", "high", "slow", "fast",
    "soft", "subtle", "gentle", "simple", "modern", "classic", "sustain", "steady",
})

_EXPLICIT_GENRE_OR_INSTRUMENT_TOKENS: frozenset[str] = frozenset({
    "jazz", "funk", "funky", "rock", "metal", "hiphop", "rap", "reggae",
    "ukulele", "banjo", "saxophone", "sax", "trumpet", "violin", "harp",
    "accordion", "bagpipe", "dubstep", "techno", "house", "edm", "country",
    "salsa", "flamenco", "samba", "opera", "choral", "disco", "blues",
    "punk", "bluegrass", "mariachi", "trap", "bossa", "tropical",
    "piano", "cello", "guitar", "orchestral", "classical", "baroque",
    "synthesizer", "synth", "electronic", "lofi", "drone",
})

_STRICT_UNSUPPORTED_GENRE_TOKENS: frozenset[str] = frozenset({
    "jazz", "funk", "funky", "rock", "metal", "hiphop", "rap", "reggae",
    "ukulele", "banjo", "saxophone", "sax", "dubstep", "techno", "edm",
    "country", "salsa", "flamenco", "samba", "opera", "disco", "blues",
    "punk", "bluegrass", "mariachi", "trap", "bossa", "tropical", "piano",
})

_MOOD_FAMILIES: tuple[frozenset[str], ...] = (
    frozenset({
        "tense", "tension", "suspense", "suspens", "ominous", "dark",
        "brood", "eerie", "cautious", "dramat", "intense", "investigative",
        "mysterious", "myster", "haunt", "somber", "melanchol", "grim", "bleak",
    }),
    frozenset({
        "calm", "reflective", "contemplative", "peace", "serene", "gentle",
        "thought", "quiet", "melanchol", "nostalgic", "emotional", "warm",
        "hopeful", "hope", "reliev", "ethereal", "focus", "somber",
    }),
    frozenset({
        "curious", "curiosity", "wondrous", "wonder", "investigative",
        "mysterious", "myster", "focus", "contemplative", "ethereal",
        "thought", "atmospheric", "calm",
    }),
    frozenset({
        "uplift", "hopeful", "hope", "warm", "emotional", "reliev",
        "resolute", "triumphant", "inspir", "gentle",
    }),
    frozenset({
        "upbeat", "joy", "happy", "play", "cheer", "party",
        "funk", "funky", "comedy", "comedic", "comic", "festive", "celebratory",
    }),
)

_UPBEAT_MOOD_TOKENS: frozenset[str] = frozenset({
    "upbeat", "joy", "happy", "play", "cheer", "party", "funk", "funky",
    "comedy", "comedic", "comic", "festive", "celebratory", "bubbly",
})

_DARK_TENSE_MOOD_TOKENS: frozenset[str] = frozenset({
    "dark", "ominous", "tense", "tension", "suspense", "suspens",
    "eerie", "brood", "haunt", "grim", "bleak", "horror", "dread",
})

_SERENE_BRIGHT_MOOD_TOKENS: frozenset[str] = frozenset({
    "serene", "peace", "uplift", "cheer", "joy", "happy", "play", "warm", "bright",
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
    "open_ocean",
    "coast",
    "polar",
    "polar_environment",
    "antarctic",
    "arctic",
    "glacier",
    "tundra",
    "floe",
    "pack_ice",
    "desert",
    "open_field",
    "plains",
})

_NON_WOODLAND_CONTEXT_TOKENS: frozenset[str] = frozenset({
    "polar",
    "polar_environment",
    "antarctic",
    "arctic",
    "glacier",
    "tundra",
    "ice",
    "floe",
    "pack_ice",
    "open_ocean",
    "open_sea",
    "deep_sea",
    "desert",
    "barren",
    "arid",
    "volcanic",
    "lunar",
    "space",
})

_WOODLAND_OR_TEMPERATE_WILDLIFE_TOKENS: frozenset[str] = frozenset({
    "forest",
    "woodland",
    "woods",
    "trees",
    "countryside",
    "garden",
    "park",
    "meadow",
    "cricket",
    "crickets",
    "bird",
    "birds",
    "birdsong",
    "crow",
    "crows",
    "wrens",
})

_ENCLOSED_UNDERGROUND_OR_WINDOW_ASSET_TOKENS: frozenset[str] = frozenset({
    "cavern",
    "cave",
    "dungeon",
    "underground",
    "vault",
    "basement",
    "indoor",
    "large_indoor",
    "interior",
    "window",
    "room",
    "hall",
    "corridor",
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

_PHYSICAL_MATERIAL_FAMILIES: dict[str, frozenset[str]] = {
    "wood": frozenset({"wood", "wooden", "timber", "plank", "log", "branch", "twig", "bamboo"}),
    "ice": frozenset({"ice", "glacial", "glacier", "icicle", "frost"}),
    "glass": frozenset({"glass", "crystal", "windowpane", "mirror", "bottle"}),
    "metal": frozenset({"metal", "metallic", "iron", "steel", "brass", "copper", "bronze", "aluminum", "tin", "chain"}),
    "stone": frozenset({"stone", "rock", "boulder", "gravel", "brick", "concrete", "marble"}),
    "paper": frozenset({"paper", "parchment", "page", "book", "cardboard"}),
    "fire": frozenset({"fire", "flame", "blaze", "ember", "campfire", "hearth"}),
    "water": frozenset({"water", "ocean", "sea", "wave", "waves", "river", "stream", "brook", "rain", "splash", "surf", "waterfall", "drip"}),
}

_AMBIENCE_SOURCE_MECHANISM_TOKENS: frozenset[str] = frozenset({
    "appliance", "compressor", "cooker", "dishwasher", "exhaust", "fan", "fridge",
    "hvac", "microwave", "refrigerator", "vent", "ventilation",
})

_SFX_TRANSFER_ACTION_TOKENS: frozenset[str] = frozenset({
    "exchange", "give", "grasp", "grab", "handoff", "pass", "pickup", "receive", "take",
})

_SFX_CORK_ACTION_TOKENS: frozenset[str] = frozenset({
    "cork", "corkscrew", "uncork", "uncorking",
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

_FOOTSTEP_ACTION_TOKENS: frozenset[str] = frozenset({
    "footstep", "footsteps", "step", "steps", "walking", "walk", "stride", "strides",
})
_GROUND_SLIDE_ACTION_TOKENS: frozenset[str] = frozenset({
    "slide", "slides", "sliding", "slid", "landslide", "soil_slide", "dirt_slide",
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


def _explicit_action_conflict(intention: AudioIntention, asset: AudioAsset) -> str | None:
    """Reject known mutually exclusive physical actions for direct planner selections."""
    requested = _extract_tokens(" ".join([
        intention.description, *intention.identity_tags, *intention.events,
    ]))
    recorded = _extract_tokens(" ".join([
        asset.name, asset.description, *asset.tags, *asset.events,
    ]))
    conflicts = (
        ({"grasp", "take", "takes", "pickup", "hold", "handoff", "handle"}, {"open", "opening", "opened", "uncork", "cork", "twist", "twisting"},
         "A bottle grasp or handoff cannot be represented as opening or twisting a cork."),
        ({"write", "writing", "pen", "stroke"}, {"page", "turn", "flip", "book"},
         "Writing strokes cannot be represented as turning or flipping a page."),
        ({"footstep", "walk", "step"}, {"slide", "sliding", "drag"},
         "Footsteps cannot be represented as a slide or drag."),
    )
    for requested_actions, recorded_actions, message in conflicts:
        if requested & requested_actions and recorded & recorded_actions:
            return message
    return None


def _creative_use_supports_intention(asset: AudioAsset, intention: AudioIntention) -> bool:
    """Require curated creative-use metadata to support a non-literal substitution."""
    if not asset.creative_uses:
        return False
    requested = _extract_tokens(" ".join([
        intention.sound_role or "",
        intention.narrative_purpose,
        intention.description,
    ]))
    curated = _extract_tokens(" ".join(asset.creative_uses))
    ignored = {"sound", "effect", "effects", "audio", "story", "use", "uses", "for", "the"}
    return bool((requested - ignored) & curated)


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
    req_texts = (
        [intention.description]
        + list(intention.identity_tags or [])
        + list(intention.events or [])
        + list(intention.environments or [])
    )
    pos_req_list, neg_req_terms = split_positive_and_negated_terms(
        req_texts,
        strip_media_filler=False,
    )
    _, neg_ctx_terms = split_positive_and_negated_terms(
        list(global_constraints or []) + list(intention.context_constraints or []),
        strip_media_filler=False,
    )
    all_negated = neg_req_terms | neg_ctx_terms
    req_raw = set(pos_req_list) | _raw_tokens(
        [t for t in (intention.events or []) + (intention.environments or []) if t]
    ) - all_negated

    asset_factual_raw = _raw_tokens(
        [asset.name, asset.description]
        + list(asset.tags or [])
        + list(asset.environments or [])
        + list(asset.events or [])
    )
    asset_factual_norm = _extract_tokens(
        " ".join(
            [asset.name, asset.description]
            + list(asset.tags or [])
            + list(asset.environments or [])
            + list(asset.events or [])
        )
    )
    region_limit_notes: list[str] = []
    if asset.technical.usable_region:
        region_limit_notes.extend(asset.technical.usable_region.quality_limitations or [])
    for ur in asset.technical.usable_regions or []:
        region_limit_notes.extend(ur.quality_limitations or [])
    asset_notes_raw = _raw_tokens(list(asset.technical.quality_notes or []) + region_limit_notes)
    asset_all_raw = asset_factual_raw | asset_notes_raw

    # 1. Human voices / vocals / chatter / crowd incompatibility (negation-safe!)
    notes_lower = " ".join(list(asset.technical.quality_notes or []) + region_limit_notes).lower()
    asset_has_voices = bool(asset_all_raw & _ASSET_VOICE_TOKENS) or (
        "people talking" in notes_lower
        or "background muttering" in notes_lower
        or "human voices" in notes_lower
    )
    explicitly_forbids_vocals = bool(
        all_negated & {"vocal", "vocals", "voice", "voices", "choir", "sing", "singer", "lyric", "dialogue", "speech"}
    )
    user_wants_voices = (
        not explicitly_forbids_vocals
        and bool(set(pos_req_list) & {"voice", "crowd", "people", "talk", "choir", "walla", "vocal", "singer", "sing"})
    )
    if asset_has_voices and not user_wants_voices:
        if asset.asset_type == "music":
            return False, "Music candidate contains vocals/choir that compete with spoken narration or violate no-vocals restriction."
        if ctx_raw & _NO_VOICES_CONTEXT_TOKENS or "no_voices" in ctx_raw or explicitly_forbids_vocals:
            return False, "Candidate contains background human voices incompatible with uninhabited/no-voices context."

    # 1b. Explicit negative musical/instrumentation restrictions (e.g. 'no drums', 'no brass', 'without percussion')
    if asset.asset_type == "music":
        prohibited_music = {
            _normalize_token(t) for t in all_negated
        } & _PROHIBITABLE_MUSIC_CONCEPTS
        if prohibited_music:
            violated = prohibited_music & asset_factual_norm
            if violated:
                return (
                    False,
                    f"Music candidate violates explicit negative restriction(s): {', '.join(sorted(violated))}.",
                )

    # 2. Modern mechanical / motorized / electric artifacts in pre-modern or historical settings
    # Checks asset_all_raw (factual metadata + quality_notes) so noted artifacts like 'distant motorboat'
    # or 'overhead planes' are caught for historical/no-modern contexts without globally excluding the asset.
    if asset.asset_type in ("ambience", "sfx"):
        is_pre_modern = bool(ctx_raw & _PRE_MODERN_CONTEXT_TOKENS)
        explicit_no_modern = bool(
            ctx_raw & {"no_modern", "no_modern_traffic", "no_modern_machinery", "no_electricity"}
        ) or bool(all_negated & {"modern", "traffic", "machinery"})
        if is_pre_modern or explicit_no_modern:
            modern_hits = asset_all_raw & _ASSET_MODERN_ARTIFACT_TOKENS
            if not explicit_no_modern:
                modern_hits = modern_hits - req_raw
            if modern_hits:
                return (
                    False,
                    f"Candidate contains modern artifacts ({', '.join(sorted(modern_hits))}) incompatible with historical/pre-modern setting.",
                )

    # 3. Enclosed indoor vs. outdoor / biome / weather acoustic compatibility
    if asset.asset_type == "ambience":
        asset_env_raw = _raw_tokens(list(asset.environments or []))
        asset_name_event_raw = _raw_tokens([asset.name] + list(asset.events or []))

        # A location match must not turn a named machine recording into generic room air.
        # Allow it only when the intention explicitly requests that sound source.
        request_core = _raw_tokens(
            [intention.description]
            + list(intention.identity_tags or [])
            + list(intention.events or [])
        )
        request_says_room_tone = bool(
            {"room", "tone"} <= request_core
            or {"interior", "room"} <= request_core and "tone" in request_core
        )
        asset_mechanisms = asset_factual_raw & _AMBIENCE_SOURCE_MECHANISM_TOKENS
        if request_says_room_tone and asset_mechanisms and not (request_core & _AMBIENCE_SOURCE_MECHANISM_TOKENS):
            return (
                False,
                f"Specific machinery ambience ({', '.join(sorted(asset_mechanisms))}) cannot substitute for generic room tone.",
            )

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
        wants_enclosed_or_window = bool(
            req_raw & (_ENCLOSED_UNDERGROUND_OR_WINDOW_ASSET_TOKENS | _INDOOR_APPLIANCE_ASSET_TOKENS)
        )
        if is_pure_outdoor and not wants_enclosed_or_window:
            indoor_app_hits = asset_factual_raw & _INDOOR_APPLIANCE_ASSET_TOKENS
            if indoor_app_hits:
                return (
                    False,
                    f"Indoor appliance/interior candidate ({', '.join(sorted(indoor_app_hits))}) incompatible with outdoor/maritime setting.",
                )
            # Reject strictly underground/enclosed/indoor-window recordings (not tagged outdoor) for open outdoor settings
            enclosed_hits = (asset_env_raw | _raw_tokens(asset.name)) & _ENCLOSED_UNDERGROUND_OR_WINDOW_ASSET_TOKENS
            if enclosed_hits and ("outdoor" not in asset_env_raw or "window" in enclosed_hits):
                return (
                    False,
                    f"Underground/enclosed or indoor-window candidate ({', '.join(sorted(enclosed_hits))}) incompatible with open outdoor setting.",
                )

        # 3b. Reject prominent rain/storm recordings for unrelated dry wind/airflow requests
        rain_storm_hits = asset_name_event_raw & {"rain", "storm", "thunder"}
        wants_precipitation = bool(
            req_raw & {"rain", "storm", "thunder", "drizzle", "downpour", "wet", "shower", "monsoon", "tempest"}
        )
        wants_wind_only = bool(req_raw & {"wind", "breeze", "air", "airflow"}) and not wants_precipitation
        if rain_storm_hits and wants_wind_only:
            return (
                False,
                f"Precipitation/storm candidate ({', '.join(sorted(rain_storm_hits))}) incompatible with dry wind/airflow request.",
            )

        # 3c. Reject woodland/forest/temperate-wildlife recordings in barren/polar/open-sea contexts
        # unless the intention explicitly requests birds, wildlife, forest, or trees.
        is_non_woodland = bool(ctx_raw & _NON_WOODLAND_CONTEXT_TOKENS) and not bool(
            ctx_raw & {"forest", "woodland", "woods", "countryside", "garden", "park", "meadow"}
        )
        wants_woodland_or_wildlife = bool(
            req_raw & (
                _WOODLAND_OR_TEMPERATE_WILDLIFE_TOKENS
                | {"wildlife", "seagull", "seagulls", "seabird", "seabirds", "animal", "animals", "jungle", "tree"}
            )
        )
        if is_non_woodland and not wants_woodland_or_wildlife:
            woodland_hits = asset_all_raw & _WOODLAND_OR_TEMPERATE_WILDLIFE_TOKENS
            if woodland_hits:
                return (
                    False,
                    f"Woodland/temperate-wildlife candidate ({', '.join(sorted(woodland_hits))}) incompatible with non-woodland/open environment.",
                )

    # 4. Physical scale & explicit material compatibility for SFX
    if asset.asset_type == "sfx":
        if req_raw & _LARGE_SCALE_EVENT_TOKENS:
            small_hits = (asset_factual_raw & _SMALL_DELICATE_ASSET_TOKENS) - req_raw
            if small_hits and not (asset_factual_raw & _LARGE_SCALE_EVENT_TOKENS):
                return (
                    False,
                    f"Small/lightweight SFX ({', '.join(sorted(small_hits))}) is scale-incompatible with large-scale event.",
                )

        # 4b. Reject incompatible explicit physical material substitution (e.g., wood breaking
        # for an ice fracture or glass shatter SFX) unless creative substitution is enabled.
        if not intention.allow_creative_substitution:
            req_primary_raw = _raw_tokens(
                [intention.description]
                + list(intention.identity_tags or [])
                + list(intention.events or [])
            )
            asset_core_raw = _raw_tokens(
                [asset.name]
                + list(asset.tags or [])
                + list(asset.events or [])
            )
            req_materials = {
                fam for fam, toks in _PHYSICAL_MATERIAL_FAMILIES.items() if req_primary_raw & toks
            }
            asset_materials = {
                fam for fam, toks in _PHYSICAL_MATERIAL_FAMILIES.items() if asset_core_raw & toks
            }
            if req_materials and asset_materials and not (req_materials & asset_materials):
                return (
                    False,
                    f"SFX physical material mismatch: candidate is {', '.join(sorted(asset_materials))} "
                    f"but intention specifies {', '.join(sorted(req_materials))}.",
                )

        # Object overlap alone is insufficient when a cue specifies a different physical
        # action. A bottle being handed over is not evidence of a cork being removed.
        request_action_context = _raw_tokens(
            [intention.description]
            + list(intention.identity_tags or [])
            + list(intention.events or [])
        )
        candidate_sound_identity = _raw_tokens(
            [asset.name, asset.description]
            + list(asset.tags or [])
            + list(asset.events or [])
        )
        if (
            request_action_context & _SFX_TRANSFER_ACTION_TOKENS
            and candidate_sound_identity & _SFX_CORK_ACTION_TOKENS
            and not request_action_context & _SFX_CORK_ACTION_TOKENS
        ):
            return (
                False,
                "SFX action mismatch: cork manipulation cannot stand in for bottle grasping or handoff.",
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
        recent_music_usage: dict[str, int] | None = None,
    ) -> None:
        self.recent_music_usage = recent_music_usage or {}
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
        intentional_silence: bool | None = None,
        cancellation_check: Callable[[], None] | None = None,
        discovery_budget: DiscoveryBudget | None = None,
    ) -> ResolvedAudioPlan:
        """Resolve a list of AudioIntentions into a canonical ResolvedAudioPlan."""
        constraints = [c.strip() for c in (global_constraints or []) if c and c.strip()]
        prev_by_fp: dict[str, ResolvedAudioItem] = {}
        prev_obj: ResolvedAudioPlan | None = None

        if previous_plan is not None:
            prev_obj = (
                previous_plan
                if isinstance(previous_plan, ResolvedAudioPlan)
                else ResolvedAudioPlan.model_validate(previous_plan)
            )
            if not force_refresh:
                for item in prev_obj.items:
                    if item.status == "resolved" and item.selected_asset_id:
                        fp = intention_fingerprint(item.intention, prev_obj.context_constraints)
                        prev_by_fp[fp] = item

        if self.auto_discovery_enabled and self.discovery_provider is not None:
            mode: Literal["local_only", "local_first_no_provider", "local_first_auto_discovery"] = (
                "local_first_auto_discovery"
            )
            active_provider_name: str | None = getattr(self.discovery_provider, "provider_name", None)
        elif self.auto_discovery_enabled and self.discovery_provider is None:
            mode = "local_first_no_provider"
            active_provider_name = None
        else:
            mode = "local_only"
            active_provider_name = None

        plan_warnings: list[str] = []
        if self.auto_discovery_enabled and self.discovery_provider is None:
            plan_warnings.append(
                "AUDIO_AUTO_DISCOVERY_ENABLED is true, but no online discovery provider is configured; "
                "operating local-only without external requests."
            )

        # Shared job-scoped discovery budget across all unresolved intentions in this plan
        effective_budget = discovery_budget or getattr(self.discovery_provider, "budget", None) or DiscoveryBudget.from_settings()
        discovery_session = DiscoverySessionTracker(budget=effective_budget)

        resolved_items: list[ResolvedAudioItem] = []
        for intention in intentions:
            if cancellation_check is not None:
                cancellation_check()
            fp = intention_fingerprint(intention, constraints)
            prev_item = prev_by_fp.get(fp)
            item, item_warnings = self.resolve_intention(
                intention=intention,
                global_constraints=constraints,
                previous_item=prev_item,
                force_refresh=force_refresh,
                cancellation_check=cancellation_check,
                discovery_session=discovery_session,
            )
            plan_warnings.extend(item_warnings)
            resolved_items.append(item)

        # Canonical intentional_silence ownership:
        # 1. Any active non-silent intention ALWAYS invalidates intentional_silence -> False.
        # 2. Non-empty plans where every item is explicitly behavior="silence" -> True.
        # 3. Empty intention list []:
        #    - Honor explicit intentional_silence argument when provided.
        #    - Otherwise preserve prior explicit empty intentional_silence across re-resolution/refresh
        #      ONLY when previous_plan also had items == [] and intentional_silence == True.
        #    - Never infer intentional_silence merely from an empty intention list.
        has_active_non_silent = any(it.status != "omitted_silence" for it in resolved_items)
        if has_active_non_silent:
            resolved_intentional_silence = False
        elif resolved_items:
            resolved_intentional_silence = True
        elif intentional_silence is not None:
            resolved_intentional_silence = bool(intentional_silence)
        elif prev_obj is not None and not prev_obj.items and prev_obj.intentional_silence:
            resolved_intentional_silence = True
        else:
            resolved_intentional_silence = False

        return ResolvedAudioPlan(
            schema_version=1,
            resolution_mode=mode,
            auto_discovery_enabled=self.auto_discovery_enabled,
            discovery_provider=active_provider_name,
            context_constraints=constraints,
            intentional_silence=resolved_intentional_silence,
            items=resolved_items,
            warnings=plan_warnings,
        )

    def resolve_intention(
        self,
        intention: AudioIntention,
        global_constraints: list[str] | None = None,
        previous_item: ResolvedAudioItem | None = None,
        force_refresh: bool = False,
        cancellation_check: Callable[[], None] | None = None,
        discovery_session: DiscoverySessionTracker | None = None,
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
                fresh, fresh_warnings = self._resolve_fresh(
                    intention,
                    constraints,
                    cancellation_check=cancellation_check,
                    discovery_session=discovery_session,
                )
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
        fresh, fresh_warnings = self._resolve_fresh(
            intention,
            constraints,
            cancellation_check=cancellation_check,
            discovery_session=discovery_session,
        )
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
                candidate_diagnostics=previous_item.candidate_diagnostics,
            ),
            None,
        )

    def _evaluate_single_candidate_fit(
        self,
        asset: AudioAsset,
        intention: AudioIntention,
        constraints: list[str],
    ) -> tuple[bool, str | None]:
        """Evaluate one candidate asset against the canonical local scoring, contextual, and playback rules.

        For auto-discovered assets without curated `creative_uses`, enforces strict physical
        material compatibility even when `allow_creative_substitution=True`.
        """
        if asset.asset_type != intention.asset_type:
            return False, f"Asset type '{asset.asset_type}' does not match '{intention.asset_type}'."
        if not asset.is_eligible_for_production:
            return False, "Asset is not eligible for automated production."

        score_info = self._score_candidate(asset, intention)
        if score_info is None:
            return False, "Candidate did not meet lexical/factual relevance threshold."

        # Auto-discovered assets without verified creative_uses must never bypass physical material checks
        effective_intention = intention
        if (
            asset.license.acquisition_method == "auto_discovery"
            and not asset.creative_uses
            and intention.allow_creative_substitution
        ):
            effective_intention = intention.model_copy(update={"allow_creative_substitution": False})

        suitable, incompat_reason = check_contextual_suitability(asset, effective_intention, constraints)
        if not suitable:
            return False, incompat_reason or "Contextually incompatible."

        _playback_plan, _qw, region_error = self._build_playback_plan(asset, intention)
        if region_error is not None:
            return False, region_error

        return True, None

    def _resolve_explicit_asset_candidate(
        self,
        intention: AudioIntention,
        asset_id: str,
        constraints: list[str],
    ) -> tuple[ResolvedAudioItem | None, AudioCandidateDiagnostic, str | None]:
        """Validate a planner-selected ID without imposing the lexical score threshold."""
        asset = self.catalog.get(asset_id)
        if asset is None:
            reason = "Selected asset ID is not present in the current local catalog."
            return None, AudioCandidateDiagnostic(asset_id=asset_id, name=asset_id, status="rejected_integrity", rejection_reason=reason), reason
        if asset.asset_type != intention.asset_type:
            reason = f"Asset type '{asset.asset_type}' does not match '{intention.asset_type}'."
            return None, AudioCandidateDiagnostic(asset_id=asset.id, name=asset.name, status="rejected_context", rejection_reason=reason), reason
        if not asset.is_eligible_for_production:
            reason = "Asset is not eligible for automated production."
            return None, AudioCandidateDiagnostic(asset_id=asset.id, name=asset.name, status="rejected_integrity", rejection_reason=reason), reason

        validation = self.catalog.validator.validate_asset(asset, check_file_on_disk=True)
        if not validation.is_valid:
            reason = "; ".join(validation.errors)
            return None, AudioCandidateDiagnostic(asset_id=asset.id, name=asset.name, status="rejected_integrity", rejection_reason=reason), reason

        score_info = self._score_candidate(asset, intention)
        action_conflict = _explicit_action_conflict(intention, asset)
        if action_conflict and not (
            intention.selection_mode == "creative_substitution"
            and intention.sound_role not in (None, "foley")
            and _creative_use_supports_intention(asset, intention)
        ):
            reason = action_conflict
            return None, AudioCandidateDiagnostic(
                asset_id=asset.id, name=asset.name, status="rejected_context",
                matched_terms=score_info["matched_terms"] if score_info else [],
                match_score=score_info["score"] if score_info else None,
                factual_score=score_info["factual_score"] if score_info else None,
                coverage=score_info["coverage"] if score_info else None,
                rejection_reason=reason,
            ), reason
        factual_overlap: set[str] = set()
        if intention.asset_type == "music":
            factual_request = set(_extract_query_tokens(" ".join([*intention.identity_tags, *intention.moods, intention.description])))
            factual_asset = _extract_tokens(" ".join([asset.name, asset.description, *asset.tags, *asset.moods]))
            factual_overlap = factual_request & factual_asset
        else:
            factual_request = set(_extract_query_tokens(" ".join([*intention.identity_tags, *intention.events])))
            factual_asset = _extract_tokens(" ".join([asset.name, *asset.tags, *asset.events]))
            factual_overlap = factual_request & factual_asset

        effective_intention = intention
        if intention.selection_mode == "creative_substitution":
            if not _creative_use_supports_intention(asset, intention):
                reason = "Creative substitution is not supported by curated creative_uses metadata."
                return None, AudioCandidateDiagnostic(asset_id=asset.id, name=asset.name, status="rejected_context", rejection_reason=reason), reason
            effective_intention = intention.model_copy(update={"allow_creative_substitution": True})

        suitable, reason = check_contextual_suitability(asset, effective_intention, constraints)
        if not suitable:
            reason = reason or "Contextually incompatible."
            return None, AudioCandidateDiagnostic(asset_id=asset.id, name=asset.name, status="rejected_context", rejection_reason=reason), reason

        playback_plan, quality_warnings, region_error = self._build_playback_plan(asset, intention)
        if region_error:
            return None, AudioCandidateDiagnostic(asset_id=asset.id, name=asset.name, status="rejected_playback", rejection_reason=region_error), region_error

        diagnostic = AudioCandidateDiagnostic(
            asset_id=asset.id,
            name=asset.name,
            status="selected",
            match_score=score_info["score"] if score_info else None,
            factual_score=score_info["factual_score"] if score_info else None,
            coverage=score_info["coverage"] if score_info else None,
            matched_terms=score_info["matched_terms"] if score_info else sorted(factual_overlap),
        )
        item = ResolvedAudioItem(
            intention=intention,
            status="resolved",
            selected_asset_id=asset.id,
            selected_asset_path=asset.technical.path,
            selected_asset_checksum=asset.technical.checksum,
            selected_asset_duration_seconds=asset.technical.duration_seconds,
            selected_asset_summary=_build_asset_summary(asset),
            selection_rationale=(
                f"Planner selected eligible local asset '{asset.id}' by ID; direct selection passed factual, "
                "context, integrity, and playback validation."
            ),
            match_score=diagnostic.match_score,
            used_creative_substitution=intention.selection_mode == "creative_substitution",
            playback_plan=playback_plan,
            quality_warnings=quality_warnings,
            candidate_diagnostics=[diagnostic],
        )
        return item, diagnostic, None

    def _resolve_local_pool(
        self,
        intention: AudioIntention,
        constraints: list[str],
        excluded_asset_ids: set[str] | None = None,
    ) -> tuple[ResolvedAudioItem | None, list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]], list[str], list[AudioCandidateDiagnostic]]:
        """Run one canonical pass over the eligible local catalog.

        Returns (resolved_item_or_none, context_rejected, region_rejected, integrity_rejected, warnings).
        """
        warnings: list[str] = []
        cat = self.catalog.load_catalog()

        eligible_pool: list[AudioAsset] = []
        for asset in cat.assets:
            if excluded_asset_ids and asset.id in excluded_asset_ids:
                continue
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
        candidate_diagnostics: list[AudioCandidateDiagnostic] = []
        relevance_rejected: list[AudioCandidateDiagnostic] = []
        query_text = " ".join([
            intention.description,
            *intention.identity_tags,
            *intention.events,
            *intention.environments,
            *intention.moods,
        ])
        query_tokens = {token for token in _extract_query_tokens(query_text) if len(token) > 2}

        for asset in eligible_pool:
            score_info = self._score_candidate(asset, intention)
            if score_info is None:
                asset_tokens = (
                    _extract_tokens(asset.name)
                    | _extract_tokens(asset.description)
                    | _extract_tokens(" ".join(asset.tags + asset.events + asset.environments + asset.moods))
                )
                lexical_overlap = sorted(query_tokens & asset_tokens)
                if lexical_overlap:
                    relevance_rejected.append(AudioCandidateDiagnostic(
                        asset_id=asset.id,
                        name=asset.name,
                        status="rejected_relevance",
                        lexical_overlap_terms=lexical_overlap,
                        rejection_reason=(
                            "No resolver score: candidate failed an existing relevance, factual, or action-compatibility gate. "
                            "Overlap terms are diagnostic only and are not resolver-matched terms."
                        ),
                    ))
                continue

            effective_intention = intention
            if (
                asset.license.acquisition_method == "auto_discovery"
                and not asset.creative_uses
                and intention.allow_creative_substitution
            ):
                effective_intention = intention.model_copy(update={"allow_creative_substitution": False})

            suitable, incompat_reason = check_contextual_suitability(asset, effective_intention, constraints)
            if not suitable:
                context_rejected.append((asset.id, incompat_reason or "Contextually incompatible"))
                candidate_diagnostics.append(AudioCandidateDiagnostic(
                    asset_id=asset.id, name=asset.name, status="rejected_context",
                    match_score=round(score_info["score"], 4), factual_score=score_info["factual_score"],
                    coverage=score_info["coverage"], matched_terms=score_info["matched_terms"],
                    rejection_reason=incompat_reason or "Contextually incompatible.",
                ))
                continue

            playback_plan, quality_warnings, region_error = self._build_playback_plan(asset, intention)
            if region_error is not None:
                region_rejected.append((asset.id, region_error))
                candidate_diagnostics.append(AudioCandidateDiagnostic(
                    asset_id=asset.id, name=asset.name, status="rejected_playback",
                    match_score=round(score_info["score"], 4), factual_score=score_info["factual_score"],
                    coverage=score_info["coverage"], matched_terms=score_info["matched_terms"],
                    rejection_reason=region_error,
                ))
                continue

            final_score = score_info["score"]
            structure = classify_recording_structure(asset)
            if intention.playback.behavior in ("one_shot", "repeated_events"):
                if structure == "single_event":
                    final_score += 1.5
                elif structure == "repeated_action":
                    final_score -= 1.0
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

            if asset.asset_type == "music":
                final_score -= recent_use_penalty(asset.id, self.recent_music_usage)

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
            scored.sort(
                key=lambda c: (
                    -c["score"],
                    -c["factual_score"],
                    -c["structure_rank"],
                    c["asset"].id,
                )
            )
            for candidate in scored:
                asset = candidate["asset"]
                val = self.catalog.validator.validate_asset(asset, check_file_on_disk=True)
                if not val.is_valid:
                    err_msg = "; ".join(val.errors)
                    warnings.append(f"Candidate '{asset.id}' failed disk/checksum integrity check: {err_msg}")
                    integrity_rejected.append((asset.id, err_msg))
                    candidate_diagnostics.append(AudioCandidateDiagnostic(
                        asset_id=asset.id, name=asset.name, status="rejected_integrity",
                        match_score=candidate["score"], factual_score=candidate["factual_score"],
                        coverage=candidate["coverage"], matched_terms=candidate["matched_terms"],
                        rejection_reason=err_msg,
                    ))
                    continue

                sub_note = " (with opt-in creative_uses match)" if candidate["used_creative"] else ""
                rationale = (
                    f"Selected local {asset.asset_type} '{asset.id}' ({asset.name}) "
                    f"[score={candidate['score']:.2f}, factual={candidate['factual_score']:.2f}, coverage={candidate['coverage']:.2f}; "
                    f"matched={', '.join(candidate['matched_terms'][:8])}]{sub_note}."
                )
                candidate_diagnostics.append(AudioCandidateDiagnostic(
                    asset_id=asset.id, name=asset.name, status="selected",
                    match_score=candidate["score"], factual_score=candidate["factual_score"],
                    coverage=candidate["coverage"], matched_terms=candidate["matched_terms"],
                ))
                ranked_diagnostics = [
                    AudioCandidateDiagnostic(
                        asset_id=c["asset"].id, name=c["asset"].name,
                        status="selected" if c["asset"].id == asset.id else "ranked",
                        match_score=c["score"], factual_score=c["factual_score"],
                        coverage=c["coverage"], matched_terms=c["matched_terms"],
                    ) for c in scored[:5]
                ]
                by_id = {d.asset_id: d for d in ranked_diagnostics}
                for d in ranked_diagnostics:
                    by_id[d.asset_id] = d
                for d in candidate_diagnostics:
                    by_id.setdefault(d.asset_id, d)
                bounded_diagnostics = list(by_id.values())[:5]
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
                        candidate_diagnostics=bounded_diagnostics,
                    ),
                    context_rejected,
                    region_rejected,
                    integrity_rejected,
                    warnings,
                    bounded_diagnostics,
                )

        by_id = {d.asset_id: d for d in candidate_diagnostics}
        for candidate in sorted(relevance_rejected, key=lambda d: (-len(d.lexical_overlap_terms), d.asset_id))[:5]:
            by_id.setdefault(candidate.asset_id, candidate)
        for candidate in scored[:5]:
            by_id.setdefault(candidate["asset"].id, AudioCandidateDiagnostic(
                asset_id=candidate["asset"].id, name=candidate["asset"].name, status="ranked",
                match_score=candidate["score"], factual_score=candidate["factual_score"],
                coverage=candidate["coverage"], matched_terms=candidate["matched_terms"],
            ))
        bounded_diagnostics = list(by_id.values())[:5]
        return None, context_rejected, region_rejected, integrity_rejected, warnings, bounded_diagnostics

    def _invoke_discovery_provider(
        self,
        *,
        intention: AudioIntention,
        constraints: list[str],
        discovery_session: DiscoverySessionTracker | None,
        cancellation_check: Callable[[], None] | None,
    ) -> DiscoveryAttemptResult:
        """Invoke the configured discovery provider safely without swallowing cancellation or bugs."""
        provider = self.discovery_provider
        assert provider is not None

        fn = provider.discover_and_register
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

        kwargs: dict[str, Any] = {}
        if has_var_kw or "global_constraints" in params:
            kwargs["global_constraints"] = constraints
        if has_var_kw or "session" in params:
            kwargs["session"] = discovery_session
        if has_var_kw or "fit_check" in params:
            kwargs["fit_check"] = lambda cand: self._evaluate_single_candidate_fit(cand, intention, constraints)
        if has_var_kw or "cancellation_check" in params:
            kwargs["cancellation_check"] = cancellation_check

        try:
            raw_res = fn(intention, self.catalog, **kwargs)
        except DiscoveryHttpError as exc:
            return DiscoveryAttemptResult(
                status="provider_unavailable",
                provider=getattr(provider, "provider_name", None),
                provider_request_made=True,
                note=f"Discovery provider failed safely: {exc}",
            )

        if isinstance(raw_res, DiscoveryAttemptResult):
            return raw_res
        if isinstance(raw_res, AudioAsset):
            return DiscoveryAttemptResult(
                status="acquired",
                provider=getattr(provider, "provider_name", None),
                asset_id=raw_res.id,
                provider_request_made=True,
                note=f"Discovered and registered '{raw_res.id}' via '{getattr(provider, 'provider_name', 'provider')}'.",
            )
        return DiscoveryAttemptResult(
            status="no_candidates",
            provider=getattr(provider, "provider_name", None),
            provider_request_made=True,
            note=f"No suitable recording discovered via '{getattr(provider, 'provider_name', 'provider')}'.",
        )

    def _resolve_fresh(
        self,
        intention: AudioIntention,
        constraints: list[str],
        *,
        cancellation_check: Callable[[], None] | None = None,
        discovery_session: DiscoverySessionTracker | None = None,
    ) -> tuple[ResolvedAudioItem, list[str]]:
        """Local-first resolution with optional bounded discovery followed by canonical local re-resolution."""
        explicit_diagnostics: list[AudioCandidateDiagnostic] = []
        explicit_ids: list[str] = []
        for asset_id in [intention.preferred_asset_id, *intention.alternative_asset_ids]:
            candidate_id = (asset_id or "").strip()
            if candidate_id and candidate_id not in explicit_ids:
                explicit_ids.append(candidate_id)

        for asset_id in explicit_ids:
            if cancellation_check is not None:
                cancellation_check()
            explicit_item, diagnostic, rejection = self._resolve_explicit_asset_candidate(
                intention, asset_id, constraints
            )
            explicit_diagnostics.append(diagnostic)
            if explicit_item is not None:
                explicit_item.candidate_diagnostics = explicit_diagnostics[:5]
                return explicit_item, []
            if rejection:
                logger.info(
                    "Explicit audio asset selection rejected for intention %s (%s): %s",
                    intention.intention_id,
                    asset_id,
                    rejection,
                )

        def _attach_explicit_diagnostics(item: ResolvedAudioItem) -> ResolvedAudioItem:
            merged = {d.asset_id: d for d in explicit_diagnostics}
            for d in item.candidate_diagnostics:
                merged.setdefault(d.asset_id, d)
            item.candidate_diagnostics = list(merged.values())[:5]
            return item

        # Pass 1: Local-first canonical resolution
        rejected_explicit_ids = {
            d.asset_id for d in explicit_diagnostics
            if d.status in {"rejected_context", "rejected_integrity", "rejected_playback"}
        }
        local_item, context_rejected, region_rejected, integrity_rejected, warnings, candidate_diagnostics = self._resolve_local_pool(
            intention, constraints, excluded_asset_ids=rejected_explicit_ids
        )
        if local_item is not None:
            return _attach_explicit_diagnostics(local_item), warnings

        if integrity_rejected and not context_rejected and not region_rejected:
            details = "; ".join(f"{aid}: {msg}" for aid, msg in integrity_rejected[:3])
            return (
                ResolvedAudioItem(
                    intention=intention,
                    status="unresolved_asset_unavailable",
                    unresolved_reason=f"All matching local candidate(s) failed disk/checksum integrity validation ({details}).",
                    candidate_diagnostics=_attach_explicit_diagnostics(ResolvedAudioItem(
                        intention=intention, status="unresolved_asset_unavailable",
                        unresolved_reason=f"All matching local candidate(s) failed disk/checksum integrity validation ({details}).",
                        candidate_diagnostics=candidate_diagnostics,
                    )).candidate_diagnostics,
                ),
                warnings,
            )

        # Pass 2: Bounded discovery ONLY when genuinely unresolved locally
        discovery_attempted = False
        discovery_note: str | None = None
        if self.auto_discovery_enabled:
            if self.discovery_provider is not None:
                if cancellation_check is not None:
                    cancellation_check()
                attempt = self._invoke_discovery_provider(
                    intention=intention,
                    constraints=constraints,
                    discovery_session=discovery_session,
                    cancellation_check=cancellation_check,
                )
                discovery_attempted = bool(attempt.provider_request_made)
                discovery_note = attempt.note or None

                if attempt.status in ("rate_limited", "provider_unavailable", "budget_exhausted"):
                    warnings.append(
                        f"[AudioDiscovery][{attempt.status}] {attempt.note or 'External discovery did not complete.'}"
                    )

                # Pass 3: Re-run canonical local resolution (NEVER bypass scoring/context/checksum/playback!)
                if attempt.status in ("acquired", "duplicate_reused"):
                    re_item, re_ctx, re_reg, re_int, re_warns, re_diagnostics = self._resolve_local_pool(intention, constraints)
                    warnings.extend(re_warns)
                    if re_item is not None:
                        re_item.discovery_attempted = discovery_attempted
                        re_item.discovery_note = discovery_note
                        return _attach_explicit_diagnostics(re_item), warnings
                    context_rejected = re_ctx or context_rejected
                    region_rejected = re_reg or region_rejected
                    integrity_rejected = re_int or integrity_rejected
                    candidate_diagnostics = re_diagnostics or candidate_diagnostics
                    discovery_note = (
                        f"{discovery_note or 'Acquired asset'} (re-resolution against canonical local rules rejected candidate)."
                    )
            else:
                discovery_note = (
                    "Automatic audio discovery is enabled, but no online discovery provider is configured; "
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
                    candidate_diagnostics=list({d.asset_id: d for d in [*explicit_diagnostics, *candidate_diagnostics]}.values())[:5],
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
                    candidate_diagnostics=list({d.asset_id: d for d in [*explicit_diagnostics, *candidate_diagnostics]}.values())[:5],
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
                candidate_diagnostics=list({d.asset_id: d for d in [*explicit_diagnostics, *candidate_diagnostics]}.values())[:5],
            ),
            warnings,
        )

    def _score_candidate(self, asset: AudioAsset, intention: AudioIntention) -> dict | None:
        """Compute category-aware structured relevance score across factual identity, environment, event, mood, energy, and opt-in creative_uses."""
        if intention.asset_type == "music":
            return self._score_music_candidate(asset, intention)
        return self._score_non_music_candidate(asset, intention)

    def _score_music_candidate(self, asset: AudioAsset, intention: AudioIntention) -> dict | None:
        """Category-aware music scoring prioritizing mood, energy, and meaningful musical characteristics.

        - Does NOT inflate a mandatory lexical denominator with narrative prose sentences.
        - Supports emotional progressions (does not require every listed mood simultaneously).
        - Respects explicit genre/instrument specificity and prevents unrelated low-energy
          tracks from matching incompatible requests.
        """
        a_name = _extract_tokens(asset.name)
        a_tags = _extract_tokens(" ".join(asset.tags))
        a_moods = _extract_tokens(" ".join(asset.moods))
        a_desc = _extract_tokens(asset.description)
        a_creative = _extract_tokens(" ".join(asset.creative_uses))
        a_mood_and_tags = a_moods | a_tags
        a_identity = a_name | a_tags

        q_mood_list, _ = split_positive_and_negated_terms(
            list(intention.moods or []),
            preserve_tokens={"ambient"},
            strip_media_filler=True,
        )
        q_moods = set(q_mood_list)

        q_id_pos, _ = split_positive_and_negated_terms(
            list(intention.identity_tags or []),
            preserve_tokens={"ambient"},
            strip_media_filler=True,
        )
        q_desc_pos, _ = split_positive_and_negated_terms(
            intention.description or "",
            preserve_tokens={"ambient"},
            strip_media_filler=True,
        )

        # Keep concise meaningful musical characteristics; drop narrative prose from mandatory matching
        q_id_musical = [t for t in q_id_pos if t not in _MUSIC_PROSE_NON_IDENTITY_TOKENS]
        q_desc_musical = [t for t in q_desc_pos if t not in _MUSIC_PROSE_NON_IDENTITY_TOKENS]
        q_musical_all: set[str] = set(q_id_musical) | (
            set(q_desc_musical) if not q_id_musical else (set(q_desc_musical) & _EXPLICIT_GENRE_OR_INSTRUMENT_TOKENS)
        )
        q_creative_terms = set(q_id_pos) | set(q_desc_pos) | q_moods

        if not (q_moods or q_musical_all or q_creative_terms):
            return None

        # 1. Genre / signature instrument specificity check
        req_specific = (q_musical_all | q_moods) & _EXPLICIT_GENRE_OR_INSTRUMENT_TOKENS
        if req_specific:
            specific_hits = req_specific & (a_identity | a_desc)
            if not specific_hits:
                if not intention.allow_creative_substitution:
                    return None
                if req_specific & _STRICT_UNSUPPORTED_GENRE_TOKENS:
                    return None

        # 2. Mood polarity clash guard (prevent dark/tense matching purely cheerful/serene and vice versa)
        if q_moods:
            if q_moods <= _UPBEAT_MOOD_TOKENS and not (q_moods & a_mood_and_tags):
                if not (a_mood_and_tags & _UPBEAT_MOOD_TOKENS):
                    return None
            if q_moods <= _DARK_TENSE_MOOD_TOKENS and not (q_moods & a_mood_and_tags):
                if (a_moods & _SERENE_BRIGHT_MOOD_TOKENS) and not (a_moods & _DARK_TENSE_MOOD_TOKENS):
                    return None

        score = 0.0
        factual_score = 0.0
        matched_terms: list[str] = []
        matched_seen: set[str] = set()
        used_creative = False

        def _add_match(term: str) -> None:
            if term not in matched_seen:
                matched_seen.add(term)
                matched_terms.append(term)

        # 3. Direct mood matching (progression-friendly: 1+ matching mood is strong; multiple rank higher)
        direct_mood_hits = sorted(q_moods & a_mood_and_tags)
        if direct_mood_hits:
            score += 3.5 + 1.8 * (len(direct_mood_hits) - 1)
            factual_score += 3.5 + 1.8 * (len(direct_mood_hits) - 1)
            for m in direct_mood_hits:
                _add_match(m)

        # 4. Related mood-family affinity (only when creative substitution is permitted or reinforcing direct hits)
        related_mood_hits: list[str] = []
        unmatched_q_moods = q_moods - set(direct_mood_hits)
        if unmatched_q_moods and a_mood_and_tags:
            for fam in _MOOD_FAMILIES:
                q_in = unmatched_q_moods & fam
                a_in = a_mood_and_tags & fam
                if q_in and a_in:
                    for m in sorted(a_in):
                        if m not in related_mood_hits and m not in matched_seen:
                            related_mood_hits.append(m)
        if related_mood_hits:
            if direct_mood_hits:
                bonus = min(1.6, 0.8 * len(related_mood_hits))
                score += bonus
                factual_score += bonus * 0.5
            elif intention.allow_creative_substitution:
                score += min(2.4, 1.5 + 0.45 * (len(related_mood_hits) - 1))
                factual_score += 1.5
                used_creative = True
                for m in related_mood_hits[:2]:
                    _add_match(m)

        # 5. Musical characteristics boost (never inflates a mandatory denominator!)
        substantive_char_hits: list[str] = []
        generic_char_bonus = 0.0
        for tok in sorted(q_musical_all - set(direct_mood_hits)):
            in_id = tok in a_identity
            in_desc = tok in a_desc
            if not (in_id or in_desc):
                continue
            if tok in _GENERIC_MUSIC_TOKENS:
                add = 0.8 if in_id else 0.4
                if generic_char_bonus < 2.4:
                    step = min(add, 2.4 - generic_char_bonus)
                    generic_char_bonus += step
                    score += step
                    factual_score += step
                    _add_match(tok)
            else:
                add = 2.5 if in_id else 1.0
                score += add
                factual_score += add
                substantive_char_hits.append(tok)
                _add_match(tok)

        # 6. Opt-in creative_uses alignment (secondary to factual grounding)
        creative_hits = sorted(q_creative_terms & a_creative) if intention.allow_creative_substitution else []
        if creative_hits:
            score += min(2.2, 1.4 + 0.4 * (len(creative_hits) - 1))
            used_creative = True
            for c in creative_hits[:3]:
                _add_match(c)

        # 7. Energy alignment (differentiates suitable tracks; penalizes severe mismatches)
        req_energy = (intention.energy or "").lower().strip()
        asset_energy = (asset.energy or "").lower().strip()
        energy_compatible = True
        if req_energy and asset_energy:
            if req_energy == asset_energy:
                score += 1.6
                factual_score += 1.6
            elif (req_energy == "low" and asset_energy == "high") or (req_energy == "high" and asset_energy == "low"):
                score -= 3.5
                energy_compatible = False
            elif req_energy == "low" and asset_energy == "rising":
                score -= 2.0
                energy_compatible = False
            elif req_energy == "low" and asset_energy == "medium":
                score -= 0.6
            elif req_energy == "medium" and asset_energy == "high":
                score -= 1.5
            elif (req_energy == "medium" and asset_energy in ("low", "rising")) or (
                req_energy == "high" and asset_energy == "rising"
            ):
                score += 0.3

        # 8. Strict anti-false-positive gating (energy or generic descriptors alone NEVER qualify a track!)
        if q_moods:
            has_direct_mood = bool(direct_mood_hits)
            has_strong_char = len(substantive_char_hits) >= 2 and energy_compatible
            has_valid_sub = (
                intention.allow_creative_substitution
                and bool(related_mood_hits)
                and energy_compatible
                and (bool(substantive_char_hits) or bool(creative_hits) or generic_char_bonus >= 0.8)
            )
            if not (has_direct_mood or has_strong_char or has_valid_sub):
                return None
        else:
            # No moods given: require substantive musical characteristics (or explicit creative match with anchor)
            if not substantive_char_hits:
                return None

        if score < 3.5 or factual_score < 2.2:
            return None

        # Compute meaningful normalized signal coverage (progression-aware: 1 mood hit satisfies mood axis)
        axes_total = (1 if q_moods else 0) + (1 if req_energy else 0) + min(3, len([t for t in q_musical_all if t not in _GENERIC_MUSIC_TOKENS]))
        axes_hit = (
            (1.0 if direct_mood_hits else (0.65 if related_mood_hits else 0.0))
            + (1.0 if (req_energy and req_energy == asset_energy) else (0.5 if (req_energy and energy_compatible) else 0.0))
            + min(3, len(substantive_char_hits))
        )
        coverage = min(1.0, axes_hit / max(1, axes_total))

        return {
            "score": round(score, 4),
            "factual_score": round(factual_score, 4),
            "coverage": round(coverage, 4),
            "used_creative": used_creative,
            "matched_terms": matched_terms,
        }

    def _score_non_music_candidate(self, asset: AudioAsset, intention: AudioIntention) -> dict | None:
        """Strict factual identity & environment scoring for ambience and SFX."""
        # Build normalized token sets for asset fields
        a_name = _extract_tokens(asset.name)
        a_tags = _extract_tokens(" ".join(asset.tags))
        a_events = _extract_tokens(" ".join(asset.events))
        a_envs = _extract_tokens(" ".join(asset.environments))
        a_moods = _extract_tokens(" ".join(asset.moods))
        a_desc = _extract_tokens(asset.description)
        a_creative = _extract_tokens(" ".join(asset.creative_uses))
        a_core = a_name | a_tags | a_events | a_envs

        # Build negation-safe, stopword-filtered structured query token buckets
        q_identity = set(split_positive_and_negated_terms(list(intention.identity_tags or []), strip_media_filler=True)[0])
        q_envs = set(split_positive_and_negated_terms(list(intention.environments or []), strip_media_filler=True)[0])
        q_events = set(split_positive_and_negated_terms(list(intention.events or []), strip_media_filler=True)[0])
        q_moods = set(split_positive_and_negated_terms(list(intention.moods or []), strip_media_filler=True)[0])
        q_desc = set(_extract_query_tokens(intention.description or ""))

        # Material overlap alone must not turn a footstep into a ground-slide action
        # (for example, gravel/dirt words on both sides). Keep explicit, curated
        # creative_uses as the opt-in escape hatch for a deliberately approved match.
        if intention.asset_type == "sfx":
            q_action = q_identity | q_events
            asset_action = a_name | a_tags | a_events
            asks_for_slide = bool(q_action & _GROUND_SLIDE_ACTION_TOKENS)
            asks_for_step = bool(q_action & _FOOTSTEP_ACTION_TOKENS)
            asset_is_slide = bool(asset_action & _GROUND_SLIDE_ACTION_TOKENS)
            asset_is_step = bool(asset_action & _FOOTSTEP_ACTION_TOKENS)
            explicit_action_use = bool(a_creative & _GROUND_SLIDE_ACTION_TOKENS)
            if asks_for_slide and asset_is_step and not (
                intention.allow_creative_substitution and explicit_action_use
            ):
                return None
            if asks_for_step and asset_is_slide and not (
                intention.allow_creative_substitution and bool(a_creative & _FOOTSTEP_ACTION_TOKENS)
            ):
                return None

        # Separate primary physical sound identity/events from supporting environment modifiers
        # so verbose geographic/scene environment context boosts ranking without inflating the
        # mandatory factual identity denominator.
        primary_identity = q_identity | q_events
        if primary_identity:
            all_query_terms = primary_identity
            supporting_envs = q_envs - primary_identity
        elif q_envs:
            all_query_terms = q_envs
            supporting_envs = set()
        elif q_moods:
            all_query_terms = q_moods
            supporting_envs = set()
        else:
            all_query_terms = q_desc
            supporting_envs = set()

        if not all_query_terms:
            return None

        if not primary_identity and len(all_query_terms) < 2 and q_desc:
            all_query_terms = all_query_terms | q_desc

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
            if tok in a_moods and (tok in q_moods or tok in q_desc):
                hit_score = max(hit_score, 2.0)
                hit_factual = max(hit_factual, 2.0)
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

        # Supporting environment ranking bonus (never bypasses primary identity grounding)
        if supporting_envs:
            env_direct_hits = sorted(supporting_envs & a_envs)
            env_tag_hits = sorted((supporting_envs - set(env_direct_hits)) & (a_name | a_tags))
            if env_direct_hits:
                score += min(3.2, 1.6 * len(env_direct_hits))
            if env_tag_hits:
                score += min(1.6, 0.8 * len(env_tag_hits))

        # Mild mood/energy alignment bonus ONLY after physical/environmental core grounding
        if intention.asset_type == "ambience" and q_moods and (q_moods & a_moods):
            score += 0.8
        if intention.asset_type == "ambience" and intention.energy and asset.energy and intention.energy.lower() == asset.energy.lower():
            score += 0.8

        coverage = len(matched_terms) / len(all_query_terms)

        # Strict factual grounding: creative_uses can NEVER carry an asset without factual anchor
        if not factual_matched_terms:
            return None
        if len(factual_matched_terms) < len(matched_terms) / 2.0:
            return None

        # Require core identity grounding for SFX and ambience (mood alone cannot match an SFX/ambience)
        if core_hits == 0:
            return None
        key_factual_req = q_identity | q_events
        if key_factual_req:
            factual_identity_hits = key_factual_req & (a_core | (a_creative if intention.allow_creative_substitution else set()))
            if not factual_identity_hits:
                return None
            # Require at least 1 pure factual core hit (not solely creative)
            if not (key_factual_req & a_core) and not (q_envs & a_envs):
                return None

        min_cov = (0.45 if intention.asset_type == "ambience" else 0.50) if len(all_query_terms) >= 3 else 0.60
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
