"""Wikimedia Commons automatic audio discovery provider (Phase 3H.2).

Uses strictly official MediaWiki Action API (`https://commons.wikimedia.org/w/api.php`)
and direct original media files (`https://upload.wikimedia.org/`).

Enforces:
- Strict CC0-1.0-only fail-closed license verification across Wikimedia `extmetadata` & categories.
- Mandatory descriptive operator User-Agent (never invented or generic).
- Privacy-safe factual query construction (never sends scripts, narration, or visual prompts).
- Spoken-word / pronunciation / multi-take pre-filtering.
- Zero metadata fabrication (asset identity comes strictly from verified provider metadata).
- SSRF-safe streaming download into private 0o700 staging, provider SHA-1 verification,
  local FFprobe/FFmpeg protocol-restricted inspection, silence rejection, pre-commit
  resolver suitability gating, and atomic lock-safe catalog registration.
- Context-aware negative caching and cross-process pacing/cooldown state.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import html
import logging
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, Callable
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from app.audio.catalog import (
    AudioLibraryCatalog,
    _extract_tokens,
    split_positive_and_negated_terms,
)
from app.audio.discovery.http_client import (
    DiscoveryBudgetExceededError,
    DiscoveryHttpError,
    DiscoveryRateLimitError,
    DiscoveryTimeoutOrOutageError,
    SafeDiscoveryHttpClient,
    UnsafeDiscoveryUrlError,
    validate_https_url,
)
from app.audio.discovery.types import (
    DISCOVERY_POLICY_VERSION,
    DiscoveryAttemptResult,
    DiscoveryBudget,
    DiscoverySessionTracker,
    ExternalAudioCandidate,
    FileBackedNegativeCache,
    SharedProviderRateState,
)
from app.audio.exceptions import (
    AudioValidationError,
    CorruptedAudioError,
    DuplicateAssetIdError,
    DuplicateContentError,
    DuplicateProviderAssetError,
)
from app.audio.inspector import compute_file_checksum
from app.audio.planning import AudioIntention
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioTechnicalMetadata,
    SUPPORTED_AUDIO_EXTENSIONS,
)

logger = logging.getLogger(__name__)

WIKIMEDIA_PROVIDER_NAME = "wikimedia_commons"
WIKIMEDIA_API_URL = "https://commons.wikimedia.org/w/api.php"
WIKIMEDIA_ALLOWED_HOSTS: frozenset[str] = frozenset({
    "commons.wikimedia.org",
    "upload.wikimedia.org",
})

_CC0_ALLOWED_SHORT_NAMES: frozenset[str] = frozenset({
    "cc0",
    "cc0 1.0",
    "cc0 1.0 universal",
    "cc-zero",
})

_CC0_URL_PATH_RE = re.compile(
    r"^/publicdomain/zero/1\.0(?:/(?:deed|legalcode)(?:\.[a-z]{2,3}(?:-[a-z0-9]{2,4})?)?)?$"
)

_SHA1_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")

_GENERIC_UA_MARKERS: tuple[str, ...] = (
    "python-requests",
    "python-urllib",
    "python-httpx",
    "httpx/",
    "curl/",
    "wget/",
    "mozilla/5.0",
)

# Whole-token license conflict indicators (never matched as arbitrary substrings inside words like 'wind'/'silence')
_CONFLICTING_LICENSE_TOKENS: frozenset[str] = frozenset({
    "by",
    "sa",
    "nc",
    "nd",
    "gpl",
    "lgpl",
    "agpl",
    "fal",
    "oal",
    "copyvio",
    "copyrighted",
    "disputed",
    "unverified",
    "noncommercial",
    "noderivatives",
    "sharealike",
})

_CONFLICTING_LICENSE_PHRASES: tuple[str, ...] = (
    "cc by",
    "cc-by",
    "by-sa",
    "by-nc",
    "by-nd",
    "non-commercial",
    "no-derivatives",
    "share-alike",
    "fair use",
    "copyright violation",
    "deletion request",
    "speedy deletion",
    "unknown license",
    "license review",
    "missing permission",
    "permission pending",
    "not in the public domain",
    "copyrighted free use",
)

# Spoken-word / pronunciation / non-sound-design indicators on Wikimedia Commons
_SPOKEN_WORD_TITLE_RE = re.compile(r"^(?:file:)?ll-q\d+", re.IGNORECASE)
_SPOKEN_WORD_PHRASES: tuple[str, ...] = (
    "pronunciation",
    "spoken wikipedia",
    "spoken article",
    "librivox",
    "audiobook",
    "audiobooks",
    "audio files of spoken",
    "speeches by",
    "interviews with",
    "podcasts",
    "oral history",
    "dictation",
)

_MULTI_TAKE_PHRASES: tuple[str, ...] = (
    "multi-take",
    "multi take",
    "multiple takes",
    "sound pack",
    "compilation",
    "collection of",
    "various sounds",
)

_MAINTENANCE_CATEGORY_PREFIXES: tuple[str, ...] = (
    "cc-zero",
    "cc0",
    "files ",
    "media ",
    "audio files ",
    "ogg ",
    "wav ",
    "flac ",
    "mp3 ",
    "opus ",
    "uploaded ",
    "self-published",
    "items with ",
    "pages ",
    "commons ",
    "wikimedia ",
    "all ",
    "structured data",
    "license ",
    "public domain",
    "creative commons",
    "featured sounds",
    "quality ",
    "pd-",
)

_MIME_TO_EXTENSION: dict[str, str] = {
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "application/ogg": ".ogg",
    "audio/vorbis": ".ogg",
    "audio/opus": ".ogg",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
}

_REJECTED_CONTENT_TYPE_PREFIXES: tuple[str, ...] = (
    "text/",
    "image/",
    "application/json",
    "application/xml",
    "application/xhtml",
    "application/javascript",
)

_GENERIC_DESC_STOPWORDS: frozenset[str] = frozenset({
    "file", "audio", "sound", "recording", "effect", "sfx", "ambience", "ambient",
    "music", "track", "clip", "ogg", "wav", "flac", "mp3", "oga", "opus",
    "cc0", "commons", "wikimedia", "recorded", "sample", "free", "public", "domain",
})


class CandidateFitRejectedError(Exception):
    """Internal sentinel raised in pre_commit_check when an inspected asset fails AudioResolver fit."""


def validate_operator_user_agent(user_agent: str | None) -> tuple[bool, str | None]:
    """Validate operator User-Agent per Wikimedia Foundation User-Agent Policy.

    Never invents contact information; fails closed if missing, generic, or lacking contact info.
    """
    ua = (user_agent or "").strip()
    if len(ua) < 12:
        return False, "AUDIO_DISCOVERY_USER_AGENT must be set to a descriptive User-Agent with operator contact info."
    ua_low = ua.lower()
    if any(ua_low.startswith(m) for m in _GENERIC_UA_MARKERS):
        return False, "AUDIO_DISCOVERY_USER_AGENT cannot use a generic HTTP client User-Agent."
    has_contact = ("@" in ua and "." in ua.split("@", 1)[1]) or ("http://" in ua_low) or ("https://" in ua_low)
    if not has_contact:
        return False, "AUDIO_DISCOVERY_USER_AGENT must include an operator contact URL or email address."
    if any(ord(ch) < 32 or ch in ("\r", "\n") for ch in ua):
        return False, "AUDIO_DISCOVERY_USER_AGENT contains invalid control characters."
    return True, None


def _strip_html(raw: Any) -> str:
    if raw is None:
        return ""
    text = html.unescape(str(raw))
    text = _HTML_TAG_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def _extmeta_value(extmetadata: dict[str, Any], key: str) -> str:
    entry = extmetadata.get(key)
    if isinstance(entry, dict):
        return _strip_html(entry.get("value"))
    if entry is None:
        return ""
    return _strip_html(entry)


def is_canonical_cc0_license_url(url: str) -> bool:
    """Strictly verify a Wikimedia LicenseUrl points exclusively to CC0 1.0 Universal."""
    cleaned = (url or "").strip()
    if not cleaned:
        return False
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None or parsed.port is not None:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host not in ("creativecommons.org", "www.creativecommons.org"):
        return False
    if parsed.query or parsed.fragment:
        return False
    path = (parsed.path or "").strip().lower()
    if ".." in path.split("/"):
        return False
    norm_path = path.rstrip("/")
    return bool(_CC0_URL_PATH_RE.match(norm_path))


def verify_wikimedia_cc0_license(
    extmetadata: dict[str, Any],
    categories: list[str] | None = None,
) -> tuple[bool, str, dict[str, str]]:
    """Fail-closed CC0-1.0 verification over Wikimedia Commons `extmetadata` and categories.

    Returns (is_valid, reason_or_evidence, parsed_fields).
    Note: Verifies provider metadata consistency only; cannot guarantee freedom from third-party claims.
    """
    if not isinstance(extmetadata, dict) or not extmetadata:
        return False, "Missing Wikimedia extmetadata.", {}

    short_name = _extmeta_value(extmetadata, "LicenseShortName")
    license_url = _extmeta_value(extmetadata, "LicenseUrl")
    usage_terms = _extmeta_value(extmetadata, "UsageTerms")
    attr_req = _extmeta_value(extmetadata, "AttributionRequired").lower()
    copyrighted = _extmeta_value(extmetadata, "Copyrighted").lower()
    non_free = _extmeta_value(extmetadata, "NonFree").lower()
    restrictions = _extmeta_value(extmetadata, "Restrictions")

    parsed = {
        "LicenseShortName": short_name,
        "LicenseUrl": license_url,
        "UsageTerms": usage_terms,
        "AttributionRequired": attr_req,
        "Copyrighted": copyrighted,
        "NonFree": non_free,
        "Restrictions": restrictions,
    }

    if short_name.lower() not in _CC0_ALLOWED_SHORT_NAMES:
        return False, f"LicenseShortName '{short_name}' is not strict CC0-1.0.", parsed

    if not is_canonical_cc0_license_url(license_url):
        return False, f"LicenseUrl '{license_url}' is not an exact canonical CC0-1.0 URL.", parsed

    if attr_req != "false":
        return False, f"AttributionRequired must be explicitly 'false', got '{attr_req or '<missing>'}'.", parsed

    if copyrighted != "false":
        return False, f"Copyrighted must be explicitly 'false', got '{copyrighted or '<missing>'}'.", parsed

    if non_free and non_free != "false":
        return False, f"NonFree flag indicates restricted media ('{non_free}').", parsed

    if restrictions:
        return False, f"Non-empty Wikimedia Restrictions present: '{restrictions[:120]}'.", parsed

    # Word-boundary & phrase conflict checks across UsageTerms, LicenseShortName, and Categories
    conflict_texts = [short_name, usage_terms] + [str(c) for c in (categories or []) if c]
    for txt in conflict_texts:
        low = txt.lower()
        for phrase in _CONFLICTING_LICENSE_PHRASES:
            if phrase in low:
                return False, f"Conflicting license/dispute indicator '{phrase}' in '{txt[:100]}'.", parsed
        tokens = set(_WORD_TOKEN_RE.findall(low))
        # Exclude benign 'zero' / 'cc0' / 'public' / 'domain'; check whole-word conflict tokens
        # Only inspect license/deletion categories for bare tokens like 'by'/'nc'/'nd'/'sa' to avoid
        # false positives on descriptive categories such as 'Sounds recorded by X' unless license-related.
        is_license_field = txt in (short_name, usage_terms)
        is_license_or_maint_cat = any(
            kw in low
            for kw in ("cc-", "cc ", "license", "licence", "copyright", "deletion", "copyvio", "gpl", "fdl", "pd-")
        )
        if is_license_field or is_license_or_maint_cat:
            hit_tokens = tokens & _CONFLICTING_LICENSE_TOKENS
            if hit_tokens:
                return (
                    False,
                    f"Conflicting license token(s) {sorted(hit_tokens)} in '{txt[:100]}'.",
                    parsed,
                )

    evidence = (
        f"Wikimedia Commons API extmetadata verified CC0-1.0 "
        f"(LicenseShortName='{short_name}', LicenseUrl='{license_url}', "
        f"AttributionRequired=false, Copyrighted=false, NonFree='{non_free or 'absent'}', Restrictions=empty)."
    )
    return True, evidence, parsed


def build_wikimedia_queries(
    intention: AudioIntention,
    global_constraints: list[str] | None = None,
    max_queries: int = 2,
) -> list[str]:
    """Construct concise, deterministic, privacy-safe MediaWiki CirrusSearch queries.

    Never sends complete scripts, narration paragraphs, visual prompts, or private identifiers.
    Never splits compound intentions automatically.
    """
    # Collect negated terms so prohibited concepts are never emitted as positive search keywords
    negated: set[str] = set()
    for src in (
        list(global_constraints or [])
        + list(intention.context_constraints or [])
        + [intention.description]
    ):
        _, neg = split_positive_and_negated_terms(src)
        negated.update(neg)

    def _clean_positive(items: list[str], limit: int) -> list[str]:
        pos, _ = split_positive_and_negated_terms(items, strip_media_filler=True)
        out: list[str] = []
        for tok in pos:
            if tok in negated or tok in _GENERIC_DESC_STOPWORDS or len(tok) < 3:
                continue
            if tok not in out:
                out.append(tok)
            if len(out) >= limit:
                break
        return out

    primary_terms: list[str] = []
    if intention.asset_type == "music":
        char_terms = _clean_positive(list(intention.identity_tags or []), limit=3)
        mood_terms = _clean_positive(list(intention.moods or []), limit=2)
        primary_terms = char_terms + [m for m in mood_terms if m not in char_terms]
        if not primary_terms:
            primary_terms = _clean_positive([intention.description], limit=3)
        primary_terms = primary_terms[:4]
    else:
        id_terms = _clean_positive(list(intention.identity_tags or []), limit=3)
        ev_terms = _clean_positive(list(intention.events or []), limit=2)
        primary_terms = id_terms + [e for e in ev_terms if e not in id_terms]
        if intention.asset_type == "ambience" and len(primary_terms) < 3:
            env_terms = _clean_positive(list(intention.environments or []), limit=1)
            primary_terms.extend([e for e in env_terms if e not in primary_terms])
        if not primary_terms:
            primary_terms = _clean_positive([intention.description], limit=3)
        primary_terms = primary_terms[:4]

    if not primary_terms:
        return []

    term_str = " ".join(primary_terms)
    queries: list[str] = [f"filetype:audio haswbstatement:P275=Q6938433 {term_str}"]

    if max_queries >= 2:
        # Bounded fallback without Structured Data statement (still strictly CC0-verified via extmetadata)
        fallback_terms = " ".join(primary_terms[:3])
        q2 = f"filetype:audio {fallback_terms}"
        if q2 not in queries:
            queries.append(q2)

    return queries[: max(1, int(max_queries))]


def _is_spoken_word_or_unsuitable_title(candidate: ExternalAudioCandidate, intention: AudioIntention) -> str | None:
    title_low = (candidate.canonical_title or candidate.title or "").lower()
    if _SPOKEN_WORD_TITLE_RE.match(title_low):
        return "Rejected Lingua Libre / spoken-word pronunciation recording."

    blob = " ".join(
        [title_low, (candidate.description or "").lower()] + [c.lower() for c in candidate.categories]
    )
    for phrase in _SPOKEN_WORD_PHRASES:
        if phrase in blob:
            return f"Rejected spoken-word/pronunciation candidate ('{phrase}')."

    if intention.playback.behavior in ("one_shot", "repeated_events"):
        for phrase in _MULTI_TAKE_PHRASES:
            if phrase in blob:
                return f"Rejected multi-take/compilation candidate ('{phrase}') for discrete playback."

    return None


def _clean_title_to_name(canonical_title: str) -> str:
    stem = canonical_title
    if stem.lower().startswith("file:"):
        stem = stem[5:]
    stem = Path(stem).stem
    stem = stem.replace("_", " ").replace("-", " ")
    stem = _WS_RE.sub(" ", stem).strip()
    return stem[:120] or "Wikimedia Commons Audio"


def extract_factual_candidate_metadata(candidate: ExternalAudioCandidate) -> dict[str, Any]:
    """Extract factual metadata strictly from verified Wikimedia fields (ZERO intention fabrication)."""
    name = _clean_title_to_name(candidate.canonical_title or candidate.title)
    desc = (candidate.description or "").strip()[:400]

    descriptive_cats: list[str] = []
    for raw_cat in candidate.categories:
        cat = raw_cat
        if cat.lower().startswith("category:"):
            cat = cat[9:]
        cat = cat.strip()
        if not cat:
            continue
        low = cat.lower()
        if any(low.startswith(pref) for pref in _MAINTENANCE_CATEGORY_PREFIXES):
            continue
        if any(phrase in low for phrase in _CONFLICTING_LICENSE_PHRASES):
            continue
        descriptive_cats.append(cat)

    tag_tokens: list[str] = []
    for tok in sorted(_extract_tokens(f"{name} {' '.join(descriptive_cats)}")):
        if tok in _GENERIC_DESC_STOPWORDS or len(tok) < 3:
            continue
        tag_tokens.append(tok)
        if len(tag_tokens) >= 16:
            break

    return {
        "name": name,
        "description": desc or name,
        "tags": tag_tokens,
        "environments": [],
        "events": [],
        "moods": [],
        "descriptive_categories": descriptive_cats[:10],
    }


def _resolve_safe_extension(candidate: ExternalAudioCandidate) -> str | None:
    for raw_url_or_title in (candidate.download_url, candidate.canonical_title, candidate.title):
        if not raw_url_or_title:
            continue
        path_part = urlsplit(raw_url_or_title).path if "://" in raw_url_or_title else raw_url_or_title
        ext = Path(path_part).suffix.lower()
        if ext in SUPPORTED_AUDIO_EXTENSIONS:
            return ext
    if candidate.mime_type:
        mime_base = candidate.mime_type.split(";", 1)[0].strip().lower()
        return _MIME_TO_EXTENSION.get(mime_base)
    return None


def _compute_file_sha1(path: Path, chunk_size: int = 65536) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            h.update(chunk)
    return h.hexdigest().lower()


def parse_wikimedia_search_response(
    payload: dict[str, Any], rejection_reasons: list[str] | None = None,
) -> list[ExternalAudioCandidate]:
    """Parse official MediaWiki Action API `formatversion=2` (or v1 dict) `query.pages` safely."""
    query_obj = payload.get("query")
    if not isinstance(query_obj, dict):
        return []
    raw_pages = query_obj.get("pages")
    pages: list[dict[str, Any]] = []
    if isinstance(raw_pages, list):
        pages = [p for p in raw_pages if isinstance(p, dict)]
    elif isinstance(raw_pages, dict):
        pages = [p for p in raw_pages.values() if isinstance(p, dict)]

    # Preserve deterministic relevance order (`index` field emitted by generator=search)
    pages.sort(key=lambda p: (int(p.get("index", 999999)), int(p.get("pageid", 0))))

    candidates: list[ExternalAudioCandidate] = []
    for page in pages:
        pageid = page.get("pageid")
        if pageid is None or int(pageid) <= 0:
            continue
        ii_list = page.get("imageinfo")
        if not isinstance(ii_list, list) or not ii_list or not isinstance(ii_list[0], dict):
            continue
        ii = ii_list[0]
        dl_url = str(ii.get("url") or "").strip()
        src_url = str(ii.get("descriptionurl") or "").strip()
        if not dl_url or not src_url:
            continue

        extmeta = ii.get("extmetadata") if isinstance(ii.get("extmetadata"), dict) else {}
        cats: list[str] = []
        raw_cats = page.get("categories")
        if isinstance(raw_cats, list):
            for c in raw_cats:
                if isinstance(c, dict) and c.get("title"):
                    cats.append(str(c["title"]))
                elif isinstance(c, str):
                    cats.append(c)
        # Also include pipe-delimited extmetadata.Categories if present
        ext_cats_raw = _extmeta_value(extmeta, "Categories")
        if ext_cats_raw:
            for part in ext_cats_raw.split("|"):
                cleaned = part.strip()
                if cleaned and cleaned not in cats and f"Category:{cleaned}" not in cats:
                    cats.append(cleaned)

        size_val = ii.get("size")
        parsed_size = int(size_val) if isinstance(size_val, (int, float)) and size_val > 0 else None

        dur_val = ii.get("duration")
        parsed_dur: float | None = None
        if isinstance(dur_val, (int, float)) and float(dur_val) > 0.0:
            parsed_dur = float(dur_val)
        elif isinstance(dur_val, str):
            try:
                fv = float(dur_val)
                if fv > 0.0:
                    parsed_dur = fv
            except ValueError:
                pass

        sha1_hex = None
        if "sha1" in ii:
            supplied = ii["sha1"]
            if not isinstance(supplied, str) or not _SHA1_HEX_RE.fullmatch(supplied.lower()):
                if rejection_reasons is not None:
                    rejection_reasons.append(f"pageid={pageid}: malformed Wikimedia SHA-1.")
                continue
            sha1_hex = supplied.lower()

        creator = _extmeta_value(extmeta, "Artist")[:160] or None
        desc = _extmeta_value(extmeta, "ImageDescription") or _extmeta_value(extmeta, "ObjectName")

        candidates.append(
            ExternalAudioCandidate(
                provider=WIKIMEDIA_PROVIDER_NAME,
                provider_asset_id=str(int(pageid)),
                title=str(page.get("title") or ""),
                canonical_title=str(ii.get("canonicaltitle") or page.get("title") or ""),
                description=desc,
                categories=cats,
                download_url=dl_url,
                source_url=src_url,
                mime_type=str(ii.get("mime") or "").strip().lower() or None,
                media_type=str(ii.get("mediatype") or "").strip().upper() or None,
                file_size_bytes=parsed_size,
                duration_seconds=parsed_dur,
                sha1_hex=sha1_hex,
                creator=creator,
                extmetadata=extmeta,
            )
        )
    return candidates


class WikimediaCommonsDiscoveryProvider:
    """Local-first automatic audio discovery provider backed by Wikimedia Commons CC0-1.0."""

    provider_name: str = WIKIMEDIA_PROVIDER_NAME

    def __init__(
        self,
        *,
        user_agent: str,
        budget: DiscoveryBudget | None = None,
        cache_dir: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        ok, err = validate_operator_user_agent(user_agent)
        if not ok:
            raise ValueError(err)
        self.user_agent = user_agent.strip()
        self.budget = budget or DiscoveryBudget.from_settings()
        self._cache_dir = cache_dir
        self._transport = transport
        self._sleep_fn = sleep_fn

    def _get_caches(self, catalog: AudioLibraryCatalog) -> tuple[FileBackedNegativeCache, SharedProviderRateState]:
        base = self._cache_dir or catalog.cache_dir
        neg_cache = FileBackedNegativeCache(
            base / "discovery_negative_cache.json",
            ttl_seconds=self.budget.negative_cache_ttl_seconds,
        )
        rate_state = SharedProviderRateState(base / "discovery_provider_state.json")
        return neg_cache, rate_state

    def discover_and_register(
        self,
        intention: AudioIntention,
        catalog: AudioLibraryCatalog,
        *,
        global_constraints: list[str] | None = None,
        session: DiscoverySessionTracker | None = None,
        fit_check: Callable[[AudioAsset], tuple[bool, str | None]] | None = None,
        cancellation_check: Callable[[], None] | None = None,
    ) -> DiscoveryAttemptResult:
        """Search Wikimedia Commons, strictly verify CC0-1.0 & media quality, and register atomically.

        Returns a structured `DiscoveryAttemptResult` (never directly constructs a `ResolvedAudioItem`;
        the caller `AudioResolver` always re-runs canonical local resolution afterward).
        """
        active_session = session or DiscoverySessionTracker(budget=self.budget)
        constraints = [c.strip() for c in (global_constraints or []) if c and c.strip()]

        if cancellation_check is not None:
            cancellation_check()

        if active_session.provider_unavailable_reason:
            return DiscoveryAttemptResult(
                status="provider_unavailable",
                provider=self.provider_name,
                provider_request_made=False,
                note=f"Skipped discovery: {active_session.provider_unavailable_reason}",
            )

        if active_session.deadline_exceeded() or not active_session.can_attempt_download():
            return DiscoveryAttemptResult(
                status="budget_exhausted",
                provider=self.provider_name,
                provider_request_made=False,
                note="Job discovery budget or deadline exhausted before search.",
            )

        queries = build_wikimedia_queries(
            intention,
            global_constraints=constraints,
            max_queries=self.budget.max_searches_per_intention,
        )
        if not queries:
            return DiscoveryAttemptResult(
                status="no_candidates",
                provider=self.provider_name,
                provider_request_made=False,
                note="No safe factual query terms could be constructed from intention.",
            )

        neg_cache, rate_state = self._get_caches(catalog)
        in_cd, rem_cd, cd_reason = rate_state.check_cooldown(self.provider_name)
        if in_cd:
            return DiscoveryAttemptResult(
                status="rate_limited",
                provider=self.provider_name,
                provider_request_made=False,
                note=f"Provider cooldown active ({rem_cd:.0f}s remaining): {cd_reason}",
            )

        provider_request_made = False
        searches_used = 0
        candidates_inspected = 0
        downloads_this_intention = 0
        rejection_reasons: list[str] = []
        saw_any_candidate = False
        seen_page_ids: set[str] = set()
        max_dur = self.budget.max_duration_for_asset_type(intention.asset_type)

        with SafeDiscoveryHttpClient(
            provider_name=self.provider_name,
            allowed_hosts=WIKIMEDIA_ALLOWED_HOSTS,
            user_agent=self.user_agent,
            budget=self.budget,
            rate_state=rate_state,
            transport=self._transport,
            sleep_fn=self._sleep_fn,
        ) as http_client:
            for query_str in queries:
                if cancellation_check is not None:
                    cancellation_check()
                if active_session.deadline_exceeded():
                    return DiscoveryAttemptResult(
                        status="budget_exhausted",
                        provider=self.provider_name,
                        provider_request_made=provider_request_made,
                        searches_used=searches_used,
                        candidates_inspected=candidates_inspected,
                        downloads_attempted=downloads_this_intention,
                        note="Job discovery deadline reached during search.",
                        rejection_reasons=rejection_reasons[:6],
                    )

                # Check negative caches BEFORE making any network call
                no_cand_key = FileBackedNegativeCache.build_key(
                    provider=self.provider_name,
                    asset_type=intention.asset_type,
                    query=query_str,
                    kind="no_candidates",
                    policy_version=DISCOVERY_POLICY_VERSION,
                )
                if neg_cache.get(no_cand_key) is not None:
                    rejection_reasons.append("Cached zero-candidate miss for query.")
                    continue

                ctx_key = FileBackedNegativeCache.build_key(
                    provider=self.provider_name,
                    asset_type=intention.asset_type,
                    query=query_str,
                    kind="context_rejected",
                    policy_version=DISCOVERY_POLICY_VERSION,
                    constraints=constraints + list(intention.context_constraints or []),
                    playback_behavior=intention.playback.behavior,
                    allow_creative_substitution=intention.allow_creative_substitution,
                )
                if neg_cache.get(ctx_key) is not None:
                    rejection_reasons.append("Cached context-specific rejection for query.")
                    continue

                # Execute official MediaWiki Action API query
                api_params = {
                    "action": "query",
                    "format": "json",
                    "formatversion": "2",
                    "maxlag": "5",
                    "generator": "search",
                    "gsrnamespace": "6",
                    "gsrlimit": str(self.budget.max_candidates_per_search),
                    "gsrsearch": query_str,
                    "prop": "imageinfo|categories",
                    "iiprop": "url|size|mime|mediatype|sha1|extmetadata|canonicaltitle",
                    "iiextmetadatafilter": (
                        "LicenseShortName|LicenseUrl|UsageTerms|AttributionRequired|"
                        "Copyrighted|NonFree|Restrictions|Artist|ImageDescription|ObjectName|Categories"
                    ),
                    "cllimit": "50",
                }
                try:
                    provider_request_made = True
                    searches_used += 1
                    active_session.record_search()
                    payload = http_client.get_json(
                        WIKIMEDIA_API_URL,
                        params=api_params,
                        session=active_session,
                        cancellation_check=cancellation_check,
                    )
                except DiscoveryRateLimitError as exc:
                    active_session.provider_unavailable_reason = str(exc)
                    return DiscoveryAttemptResult(
                        status="rate_limited",
                        provider=self.provider_name,
                        provider_request_made=True,
                        searches_used=searches_used,
                        candidates_inspected=candidates_inspected,
                        downloads_attempted=downloads_this_intention,
                        note=str(exc),
                        rejection_reasons=rejection_reasons[:6],
                    )
                except DiscoveryBudgetExceededError as exc:
                    return DiscoveryAttemptResult(
                        status="budget_exhausted",
                        provider=self.provider_name,
                        provider_request_made=provider_request_made,
                        searches_used=searches_used,
                        candidates_inspected=candidates_inspected,
                        downloads_attempted=downloads_this_intention,
                        note=str(exc),
                        rejection_reasons=rejection_reasons[:6],
                    )
                except DiscoveryHttpError as exc:
                    active_session.provider_unavailable_reason = str(exc)
                    return DiscoveryAttemptResult(
                        status="provider_unavailable",
                        provider=self.provider_name,
                        provider_request_made=True,
                        searches_used=searches_used,
                        candidates_inspected=candidates_inspected,
                        downloads_attempted=downloads_this_intention,
                        note=str(exc),
                        rejection_reasons=rejection_reasons[:6],
                    )

                # MediaWiki API-level maxlag/error response handling
                if isinstance(payload.get("error"), dict):
                    err_code = str(payload["error"].get("code") or "api_error")
                    err_info = str(payload["error"].get("info") or "Wikimedia API error")
                    if err_code in ("maxlag", "ratelimited"):
                        rate_state.record_failure(
                            self.provider_name,
                            reason=f"MediaWiki {err_code}: {err_info}",
                            cooldown_seconds=self.budget.cooldown_seconds,
                            force_cooldown=True,
                        )
                        active_session.provider_unavailable_reason = f"MediaWiki {err_code}"
                        return DiscoveryAttemptResult(
                            status="rate_limited",
                            provider=self.provider_name,
                            provider_request_made=True,
                            searches_used=searches_used,
                            candidates_inspected=candidates_inspected,
                            downloads_attempted=downloads_this_intention,
                            note=f"Wikimedia API throttled ({err_code}).",
                        )
                    active_session.provider_unavailable_reason = f"MediaWiki {err_code}"
                    return DiscoveryAttemptResult(
                        status="provider_unavailable",
                        provider=self.provider_name,
                        provider_request_made=True,
                        searches_used=searches_used,
                        candidates_inspected=candidates_inspected,
                        downloads_attempted=downloads_this_intention,
                        note=f"Wikimedia API error ({err_code}).",
                    )

                rejection_count = len(rejection_reasons)
                candidates = parse_wikimedia_search_response(payload, rejection_reasons)
                saw_any_candidate |= len(rejection_reasons) > rejection_count
                if not candidates and len(rejection_reasons) > rejection_count:
                    continue
                if not candidates:
                    neg_cache.set(
                        no_cand_key,
                        kind="no_candidates",
                        reason="Wikimedia search returned 0 audio candidates.",
                    )
                    continue

                saw_any_candidate = True
                query_had_transient_failure = False
                query_budget_stopped = False

                for cand in candidates[: self.budget.max_candidates_per_search]:
                    if cancellation_check is not None:
                        cancellation_check()
                    if cand.provider_asset_id in seen_page_ids:
                        continue
                    seen_page_ids.add(cand.provider_asset_id)
                    candidates_inspected += 1

                    # 1. Deduplicate already-registered provider asset ID BEFORE downloading
                    existing_prov = catalog.find_by_provider_asset(self.provider_name, cand.provider_asset_id)
                    if existing_prov is not None:
                        rejection_reasons.append(
                            f"pageid={cand.provider_asset_id}: already in local catalog as '{existing_prov.id}'."
                        )
                        continue

                    # 2. Pre-download URL, media type, extension, size, duration checks
                    try:
                        validate_https_url(cand.download_url, WIKIMEDIA_ALLOWED_HOSTS)
                        validate_https_url(cand.source_url, WIKIMEDIA_ALLOWED_HOSTS)
                    except UnsafeDiscoveryUrlError as exc:
                        rejection_reasons.append(f"pageid={cand.provider_asset_id}: {exc}")
                        continue

                    if cand.media_type and cand.media_type != "AUDIO":
                        rejection_reasons.append(
                            f"pageid={cand.provider_asset_id}: non-AUDIO mediatype '{cand.media_type}'."
                        )
                        continue

                    ext = _resolve_safe_extension(cand)
                    if ext is None:
                        rejection_reasons.append(
                            f"pageid={cand.provider_asset_id}: unsupported audio format/MIME '{cand.mime_type}'."
                        )
                        continue

                    if cand.file_size_bytes is not None and cand.file_size_bytes > self.budget.max_file_size_bytes:
                        rejection_reasons.append(
                            f"pageid={cand.provider_asset_id}: file size {cand.file_size_bytes} exceeds cap."
                        )
                        continue

                    if cand.duration_seconds is not None and cand.duration_seconds > max_dur:
                        rejection_reasons.append(
                            f"pageid={cand.provider_asset_id}: duration {cand.duration_seconds:.1f}s exceeds {max_dur:.1f}s."
                        )
                        continue

                    # 3. Spoken-word & multi-take pre-filter
                    spoken_err = _is_spoken_word_or_unsuitable_title(cand, intention)
                    if spoken_err:
                        rejection_reasons.append(f"pageid={cand.provider_asset_id}: {spoken_err}")
                        continue

                    # 4. Strict CC0-1.0 license verification BEFORE downloading
                    lic_ok, lic_detail, _parsed_lic = verify_wikimedia_cc0_license(
                        cand.extmetadata, cand.categories
                    )
                    if not lic_ok:
                        rejection_reasons.append(f"pageid={cand.provider_asset_id}: license rejected ({lic_detail})")
                        continue

                    # 5. Pre-download factual metadata fit check (ZERO fabricated intention tags!)
                    factual = extract_factual_candidate_metadata(cand)
                    asset_id = f"wm_{intention.asset_type}_{cand.provider_asset_id}"
                    provisional_dur = cand.duration_seconds if (cand.duration_seconds and cand.duration_seconds > 0) else 5.0
                    provisional_license = AudioLicense(
                        acquisition_method="auto_discovery",
                        source_provider=self.provider_name,
                        original_asset_id=cand.provider_asset_id,
                        source_url=cand.source_url,
                        creator=cand.creator,
                        license_id="CC0-1.0",
                        license_url="https://creativecommons.org/publicdomain/zero/1.0/",
                        commercial_use_allowed=True,
                        attribution_required=False,
                        verification_status="verified",
                        verification_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                        license_evidence=lic_detail,
                    )
                    if fit_check is not None:
                        provisional_asset = AudioAsset(
                            id=asset_id,
                            name=factual["name"],
                            asset_type=intention.asset_type,
                            description=factual["description"],
                            tags=factual["tags"],
                            moods=factual["moods"],
                            environments=factual["environments"],
                            events=factual["events"],
                            technical=AudioTechnicalMetadata(
                                path=f"{intention.asset_type}/{asset_id}{ext}",
                                format=ext.lstrip("."),
                                duration_seconds=provisional_dur,
                                sample_rate=44100,
                                channels=2,
                                file_size_bytes=cand.file_size_bytes or 1024,
                                checksum="0" * 64,
                                loop_suitable=(intention.asset_type in ("music", "ambience")),
                                loop_verified=False,
                            ),
                            license=provisional_license,
                        )
                        pre_fit_ok, pre_fit_reason = fit_check(provisional_asset)
                        if not pre_fit_ok:
                            rejection_reasons.append(
                                f"pageid={cand.provider_asset_id}: metadata rejected ({pre_fit_reason})"
                            )
                            continue

                    # 6. Check per-intention & shared per-video download budgets
                    if downloads_this_intention >= self.budget.max_downloads_per_intention:
                        query_budget_stopped = True
                        rejection_reasons.append("Per-intention download limit reached.")
                        break
                    if not active_session.consume_download_attempt():
                        return DiscoveryAttemptResult(
                            status="budget_exhausted",
                            provider=self.provider_name,
                            provider_request_made=True,
                            searches_used=searches_used,
                            candidates_inspected=candidates_inspected,
                            downloads_attempted=downloads_this_intention,
                            note="Job download limit or deadline reached.",
                            rejection_reasons=rejection_reasons[:6],
                        )
                    downloads_this_intention += 1

                    # 7. Download into private 0o700 staging directory with unconditional cleanup
                    stage_dir = catalog.staging_dir / f"discovery_{uuid4().hex}"
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        os.chmod(stage_dir, 0o700)
                    except OSError:
                        pass
                    staged_dl = stage_dir / f"{asset_id}{ext}"

                    try:
                        dl_headers = http_client.download_to_file(
                            cand.download_url,
                            dest_file=staged_dl,
                            session=active_session,
                            cancellation_check=cancellation_check,
                        )

                        ct = (dl_headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                        if ct and any(ct.startswith(bad) for bad in _REJECTED_CONTENT_TYPE_PREFIXES):
                            rejection_reasons.append(
                                f"pageid={cand.provider_asset_id}: non-audio Content-Type '{ct}'."
                            )
                            continue

                        # Validate provider SHA-1 checksum against downloaded bytes when provided
                        if cand.sha1_hex is not None:
                            actual_sha1 = _compute_file_sha1(staged_dl)
                            if actual_sha1 != cand.sha1_hex:
                                rejection_reasons.append(
                                    f"pageid={cand.provider_asset_id}: provider SHA-1 mismatch "
                                    f"(expected {cand.sha1_hex[:12]}, got {actual_sha1[:12]})."
                                )
                                continue

                        # Fast content SHA-256 deduplication BEFORE inspection/registration
                        actual_sha256 = compute_file_checksum(staged_dl)
                        existing_sha = catalog.find_by_checksum(actual_sha256)
                        if existing_sha is not None:
                            return DiscoveryAttemptResult(
                                status="duplicate_reused",
                                provider=self.provider_name,
                                asset_id=existing_sha.id,
                                provider_request_made=True,
                                searches_used=searches_used,
                                candidates_inspected=candidates_inspected,
                                downloads_attempted=downloads_this_intention,
                                note=f"Downloaded bytes matched existing local asset '{existing_sha.id}' (SHA-256 deduplicated).",
                            )

                        if cancellation_check is not None:
                            cancellation_check()
                        if active_session.deadline_exceeded():
                            return DiscoveryAttemptResult(
                                status="budget_exhausted",
                                provider=self.provider_name,
                                provider_request_made=True,
                                searches_used=searches_used,
                                candidates_inspected=candidates_inspected,
                                downloads_attempted=downloads_this_intention,
                                note="Job discovery deadline reached before media inspection.",
                            )

                        inspect_timeout = self.budget.read_timeout_seconds

                        sha1_note = f"; provider_sha1={cand.sha1_hex}" if cand.sha1_hex else ""
                        final_license = provisional_license.model_copy(
                            update={"license_evidence": f"{lic_detail}{sha1_note}"}
                        )

                        def _pre_commit(inspected_asset: AudioAsset) -> None:
                            if cancellation_check is not None:
                                cancellation_check()
                            if active_session.deadline_exceeded():
                                raise DiscoveryBudgetExceededError(
                                    "Job discovery deadline reached before catalog publication."
                                )
                            if fit_check is not None:
                                ok_fit, fit_reason = fit_check(inspected_asset)
                                if not ok_fit:
                                    raise CandidateFitRejectedError(fit_reason or "Failed resolver suitability check.")

                        registered = catalog.stage_and_register_file(
                            src_file=staged_dl,
                            asset_id=asset_id,
                            name=factual["name"],
                            asset_type=intention.asset_type,
                            license_info=final_license,
                            description=factual["description"],
                            tags=factual["tags"],
                            moods=factual["moods"],
                            environments=factual["environments"],
                            events=factual["events"],
                            loop_suitable=(intention.asset_type in ("music", "ambience")),
                            quality_notes=[
                                "Auto-discovered from Wikimedia Commons (CC0-1.0); inspected via local ffprobe/ffmpeg."
                            ],
                            measure_loudness=True,
                            strict_licensing=True,
                            reject_silent=True,
                            max_duration_seconds=max_dur,
                            max_sample_rate=self.budget.max_sample_rate_hz,
                            inspect_timeout_seconds=inspect_timeout,
                            inspect_deadline_monotonic=active_session.deadline_monotonic,
                            pre_commit_check=_pre_commit,
                        )
                        active_session.record_acquisition(registered.id)
                        return DiscoveryAttemptResult(
                            status="acquired",
                            provider=self.provider_name,
                            asset_id=registered.id,
                            provider_request_made=True,
                            searches_used=searches_used,
                            candidates_inspected=candidates_inspected,
                            downloads_attempted=downloads_this_intention,
                            note=f"Acquired and registered CC0-1.0 asset '{registered.id}' from Wikimedia Commons (pageid={cand.provider_asset_id}).",
                        )

                    except (DuplicateContentError, DuplicateProviderAssetError) as dup_exc:
                        existing_id = getattr(dup_exc, "existing_asset_id", None)
                        return DiscoveryAttemptResult(
                            status="duplicate_reused",
                            provider=self.provider_name,
                            asset_id=existing_id,
                            provider_request_made=True,
                            searches_used=searches_used,
                            candidates_inspected=candidates_inspected,
                            downloads_attempted=downloads_this_intention,
                            note=f"Concurrent/existing duplicate reused: '{existing_id}'.",
                        )
                    except DuplicateAssetIdError as dup_id_exc:
                        rejection_reasons.append(f"pageid={cand.provider_asset_id}: {dup_id_exc}")
                        continue
                    except CandidateFitRejectedError as fit_exc:
                        rejection_reasons.append(
                            f"pageid={cand.provider_asset_id}: post-inspection fit rejected ({fit_exc})"
                        )
                        continue
                    except (CorruptedAudioError, AudioValidationError) as media_exc:
                        if active_session.deadline_exceeded():
                            return DiscoveryAttemptResult(
                                status="budget_exhausted",
                                provider=self.provider_name,
                                provider_request_made=True,
                                searches_used=searches_used,
                                candidates_inspected=candidates_inspected,
                                downloads_attempted=downloads_this_intention,
                                note="Job discovery deadline reached during media inspection.",
                                rejection_reasons=rejection_reasons[:6],
                            )
                        rejection_reasons.append(
                            f"pageid={cand.provider_asset_id}: media validation rejected ({media_exc})"
                        )
                        continue
                    except DiscoveryRateLimitError as rl_exc:
                        active_session.provider_unavailable_reason = str(rl_exc)
                        return DiscoveryAttemptResult(
                            status="rate_limited",
                            provider=self.provider_name,
                            provider_request_made=True,
                            searches_used=searches_used,
                            candidates_inspected=candidates_inspected,
                            downloads_attempted=downloads_this_intention,
                            note=str(rl_exc),
                            rejection_reasons=rejection_reasons[:6],
                        )
                    except DiscoveryBudgetExceededError as bud_exc:
                        # Oversized single candidate file -> skip candidate; job deadline -> stop search
                        if "deadline" in str(bud_exc).lower():
                            return DiscoveryAttemptResult(
                                status="budget_exhausted",
                                provider=self.provider_name,
                                provider_request_made=True,
                                searches_used=searches_used,
                                candidates_inspected=candidates_inspected,
                                downloads_attempted=downloads_this_intention,
                                note=str(bud_exc),
                                rejection_reasons=rejection_reasons[:6],
                            )
                        rejection_reasons.append(f"pageid={cand.provider_asset_id}: {bud_exc}")
                        continue
                    except UnsafeDiscoveryUrlError as ssrf_exc:
                        rejection_reasons.append(f"pageid={cand.provider_asset_id}: {ssrf_exc}")
                        continue
                    except DiscoveryTimeoutOrOutageError as net_exc:
                        query_had_transient_failure = True
                        rejection_reasons.append(f"pageid={cand.provider_asset_id}: {net_exc}")
                        continue
                    except DiscoveryHttpError as http_exc:
                        query_had_transient_failure = True
                        rejection_reasons.append(f"pageid={cand.provider_asset_id}: {http_exc}")
                        continue
                    finally:
                        shutil.rmtree(stage_dir, ignore_errors=True)

                # Cache context-specific rejection ONLY when all candidates were genuinely unsuitable
                # (never cache transient network failures or budget stops!)
                if not query_had_transient_failure and not query_budget_stopped:
                    neg_cache.set(
                        ctx_key,
                        kind="context_rejected",
                        reason="; ".join(rejection_reasons[-3:]) or "All candidates rejected for context/license.",
                    )

        if saw_any_candidate:
            return DiscoveryAttemptResult(
                status="candidates_rejected",
                provider=self.provider_name,
                provider_request_made=provider_request_made,
                searches_used=searches_used,
                candidates_inspected=candidates_inspected,
                downloads_attempted=downloads_this_intention,
                note=(
                    f"Inspected {candidates_inspected} Wikimedia candidate(s); none passed strict CC0-1.0, "
                    f"media validation, and resolver suitability checks."
                ),
                rejection_reasons=rejection_reasons[:6],
            )

        return DiscoveryAttemptResult(
            status="no_candidates",
            provider=self.provider_name,
            provider_request_made=provider_request_made,
            searches_used=searches_used,
            candidates_inspected=0,
            downloads_attempted=downloads_this_intention,
            note="No eligible CC0-1.0 audio candidates found on Wikimedia Commons.",
            rejection_reasons=rejection_reasons[:6],
        )
