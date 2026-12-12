"""Atomic file-based catalog persistence and management for the shared audio library.

Features:
- Concurrency-safe file locking using fcntl.
- Atomic catalog writes via temp-file replacement.
- Duplicate detection by asset ID, provider asset ID, and SHA-256 content checksum.
- Staging and validation before catalog commitment to prevent invalid/partial assets from becoming selectable.
- Flexible search across tags, moods, environments, and text queries.
- Clean handling of empty libraries without breaking video generation.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.audio.exceptions import (
    AssetNotFoundError,
    AudioLibraryError,
    AudioValidationError,
    DuplicateAssetIdError,
    DuplicateContentError,
    DuplicateProviderAssetError,
)
from app.audio.inspector import AudioInspector, measure_stereo_audio
from app.audio.types import (
    AssetType,
    AudioAsset,
    AudioCatalog,
    AudioLicense,
    AudioLoopPoints,
    AudioLoudness,
    AudioSearchResult,
    AudioTechnicalMetadata,
    AudioTimeRegion,
    SUPPORTED_AUDIO_EXTENSIONS,
)
from app.audio.validator import AudioValidator
from app.config import settings

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "the", "on", "in", "of", "to", "for", "with", "at", "by", "from",
    "and", "or", "as", "is", "are", "was", "were", "be", "into", "over", "under",
    "near", "around", "through", "between", "very", "some", "that", "this", "it",
    "its", "their", "them", "they", "which", "who", "when", "where", "while",
    "but", "than", "then", "also", "just", "only", "more", "most", "much", "many",
    "can", "could", "should", "would", "may", "might", "will", "shall", "must",
    "about", "after", "before", "during", "until", "within", "across", "along", "beneath",
})

_NEGATION_TRIGGERS: frozenset[str] = frozenset({
    "no", "without", "avoid", "avoiding", "never", "not", "exclude", "excluding", "zero",
})

_SINGLE_WORD_NEGATION_TRIGGERS: frozenset[str] = frozenset({
    "non",
})

_NEGATION_BREAK_WORDS: frozenset[str] = frozenset({
    "but", "instead", "with", "using", "prefer", "preferring", "featuring",
    "only", "keep", "keeping", "use", "support", "supporting", "allow",
})

_MEDIA_FILLER_WORDS: frozenset[str] = frozenset({
    "sound", "sounds", "audio", "clip", "clips", "track", "tracks",
    "recording", "recordings", "effect", "effects", "sfx", "noise", "noises",
    "background", "bed", "beds", "music", "ambience", "ambient",
})

_VOWELS = frozenset("aeiouy")

_FACTUAL_IDENTITY_FIELDS: frozenset[str] = frozenset({
    "name", "tags", "events", "environments", "moods", "energy",
})

_CORE_IDENTITY_FIELDS: frozenset[str] = frozenset({
    "name", "tags", "events", "environments",
})

_FIELD_WEIGHTS: dict[str, float] = {
    "name": 4.0,
    "tags": 3.5,
    "events": 3.0,
    "environments": 3.0,
    "moods": 2.5,
    "energy": 1.5,
    "description": 1.2,
    "creative_uses": 1.0,
}


_TOKEN_CANONICAL_OVERRIDES: dict[str, str] = {
    "woods": "woods",   # Lexicalized plural meaning forest/woodland, distinct from material 'wood'
    "moving": "move",   # Avoid broken consonant stem 'mov'
    "moved": "move",
    "curious": "curious",  # Keep this mood-family term intact instead of stemming -ious to "cury".
}


def _normalize_token(token: str) -> str:
    """Applies light, general English inflectional normalization for lexical matching.

    Avoids chained plural->participial over-stemming (e.g., 'strings' -> 'string',
    never 'str') and ensures stripped participial stems retain at least one vowel.
    """
    w = token.lower().strip()
    if w in _TOKEN_CANONICAL_OVERRIDES:
        return _TOKEN_CANONICAL_OVERRIDES[w]
    if len(w) <= 3:
        return w

    # 1. Plurals (do not chain plural noun stripping into participial -ing/-ed/-en stripping)
    was_plural = False
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
        was_plural = True
    elif len(w) > 4 and w.endswith(("shes", "ches", "xes", "zes", "sses")):
        w = w[:-2]
        was_plural = True
    elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is", "os")):
        w = w[:-1]
        was_plural = True

    # 2. Common derivational / participial suffixes (kept conservative to avoid unrelated collisions)
    if len(w) > 7 and w.endswith("ically"):
        w = w[:-4]  # -> ends in -ic
    elif len(w) > 6 and w.endswith("ical"):
        w = w[:-2]  # -> ends in -ic

    if len(w) > 6 and w.endswith("ious"):
        w = w[:-4] + "y"
    elif len(w) > 6 and w.endswith("ial"):
        w = w[:-3] + "y"
    elif len(w) > 6 and w.endswith("atic"):
        w = w[:-4]
    elif len(w) > 6 and w.endswith("lic"):
        w = w[:-2]  # metallic -> metal
        if len(w) > 4 and w[-1] == w[-2] and w[-1] != "s":
            w = w[:-1]
    elif len(w) > 5 and w.endswith("ful"):
        w = w[:-3]
    elif not was_plural and len(w) > 5 and w.endswith("ing"):
        stem = w[:-3]
        if len(stem) >= 3 and any(ch in _VOWELS for ch in stem):
            if len(stem) >= 4 and stem[-1] == stem[-2] and stem[-1] not in ("s", "l"):
                stem = stem[:-1]
            w = stem
    elif not was_plural and len(w) > 5 and w.endswith("ed") and not w.endswith("eed"):
        stem = w[:-2]
        if len(stem) >= 3 and any(ch in _VOWELS for ch in stem):
            if len(stem) >= 4 and stem[-1] == stem[-2] and stem[-1] not in ("s", "l"):
                stem = stem[:-1]
            w = stem
    elif not was_plural and len(w) > 5 and w.endswith("en") and w[-3] in ("d", "l") and w[-3] != w[-4]:
        # wooden -> wood, golden -> gold, woolen -> wool
        w = w[:-2]

    return w


def _extract_tokens(text: str) -> set[str]:
    """Extracts word-boundary normalized tokens from free text or underscore/hyphen-delimited labels."""
    if not text:
        return set()
    return {_normalize_token(tok) for tok in _TOKEN_RE.findall(text.lower()) if tok}


_CLAUSE_SPLIT_RE = re.compile(r"[,;:.()/\n]+")


def split_positive_and_negated_terms(
    texts: list[str] | str,
    *,
    preserve_tokens: frozenset[str] | set[str] | None = None,
    strip_media_filler: bool = True,
) -> tuple[list[str], set[str]]:
    """Parse free text or structured tags into (positive_normalized_tokens, negated_normalized_tokens).

    Preserves negation semantics so phrases such as 'No vocals', 'no_vocals',
    'without percussion', 'non-vocal', or 'avoid modern traffic' NEVER become
    positive search terms and are returned explicitly in `negated_normalized_tokens`.
    """
    items = [texts] if isinstance(texts, str) else [str(t) for t in (texts or []) if t]
    keep = {t.lower() for t in (preserve_tokens or ())}

    pos_ordered: list[str] = []
    pos_seen: set[str] = set()
    neg_terms: set[str] = set()

    for item in items:
        for clause in _CLAUSE_SPLIT_RE.split(item.lower()):
            raw_tokens = _TOKEN_RE.findall(clause)
            if not raw_tokens:
                continue

            neg_budget = 0
            for tok in raw_tokens:
                if tok in _SINGLE_WORD_NEGATION_TRIGGERS:
                    neg_budget = 1
                    continue
                if tok in _NEGATION_TRIGGERS:
                    neg_budget = 3
                    continue

                if neg_budget > 0:
                    if tok in _NEGATION_BREAK_WORDS:
                        neg_budget = 0
                    elif tok in ("and", "or"):
                        # Keep negation active across short prohibited lists ('no vocals or choir')
                        neg_budget = max(neg_budget, 2)
                        continue
                    elif tok in _STOPWORDS:
                        continue
                    else:
                        norm = _normalize_token(tok)
                        if norm:
                            neg_terms.add(norm)
                            neg_terms.add(tok)
                        neg_budget -= 1
                        continue

                if tok in _STOPWORDS:
                    continue
                if strip_media_filler and tok in _MEDIA_FILLER_WORDS and tok not in keep:
                    continue
                norm = _normalize_token(tok)
                if norm and norm not in pos_seen:
                    pos_seen.add(norm)
                    pos_ordered.append(norm)

    # Remove any token from positives if it was explicitly negated in the same text block
    if neg_terms:
        pos_ordered = [t for t in pos_ordered if t not in neg_terms]

    return pos_ordered, neg_terms


def _extract_query_tokens(
    query: str,
    *,
    preserve_tokens: frozenset[str] | set[str] | None = None,
) -> list[str]:
    """Extracts ordered unique substantive normalized positive query tokens.

    Respects negation clauses (e.g. 'no vocals' never becomes a positive query token)
    and removes stopwords and generic media-category filler words when substantive
    terms are present, falling back to non-stopword positive tokens if the entire
    query consists solely of generic media words.
    """
    pos, _ = split_positive_and_negated_terms(
        query,
        preserve_tokens=preserve_tokens,
        strip_media_filler=True,
    )
    if pos:
        return pos

    # Fallback when query consists only of media words (e.g. 'background music')
    pos_with_filler, _ = split_positive_and_negated_terms(
        query,
        preserve_tokens=preserve_tokens,
        strip_media_filler=False,
    )
    return pos_with_filler


class AudioLibraryCatalog:
    """Manages persistence, registration, search, and lookup for the audio library."""

    def __init__(self, library_dir: Path | str | None = None) -> None:
        if library_dir is None:
            self.library_dir = settings.resolved_audio_library_dir
        else:
            self.library_dir = Path(library_dir).resolve()

        self.catalog_file = self.library_dir / "catalog.json"
        self.lock_file = self.library_dir / ".catalog.lock"
        self.staging_dir = self.library_dir / ".staging"
        self.cache_dir = self.library_dir / ".cache"

        self.validator = AudioValidator(self.library_dir)
        self.inspector = AudioInspector(cache_file=self.cache_dir / "inspector_cache.json")
        self._thread_lock = threading.RLock()

    @contextmanager
    def _lock(self, exclusive: bool = True):
        """Acquires a thread-safe POSIX advisory file lock for atomic catalog read/write operations."""
        self.library_dir.mkdir(parents=True, exist_ok=True)
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        with self._thread_lock:
            with open(self.lock_file, "a") as f:
                fcntl.flock(f.fileno(), mode)
                try:
                    yield
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def _read_catalog_file(self) -> AudioCatalog:
        """Reads catalog file directly without acquiring locks (internal helper)."""
        if not self.catalog_file.exists():
            return AudioCatalog(
                version=1,
                updated_at=datetime.now(timezone.utc).isoformat(),
                assets=[],
            )
        try:
            with open(self.catalog_file, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if not content:
                    return AudioCatalog(
                        version=1,
                        updated_at=datetime.now(timezone.utc).isoformat(),
                        assets=[],
                    )
                return AudioCatalog.model_validate_json(content)
        except Exception as e:
            raise AudioLibraryError(f"Failed to load audio catalog from {self.catalog_file}: {e}") from e

    def load_catalog(self) -> AudioCatalog:
        """Loads and returns the catalog under shared lock. Returns an empty catalog if not yet created."""
        with self._lock(exclusive=False):
            return self._read_catalog_file()

    def _save_catalog(self, catalog: AudioCatalog) -> None:
        """Atomically persists catalog to disk via temporary file rename.

        Must be called inside an exclusive lock context.
        """
        catalog.updated_at = datetime.now(timezone.utc).isoformat()
        self.library_dir.mkdir(parents=True, exist_ok=True)

        temp_file = self.library_dir / f"catalog.json.tmp.{uuid4().hex}"
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                f.write(catalog.model_dump_json(indent=2))
                f.flush()
                os.fsync(f.fileno())
            temp_file.replace(self.catalog_file)
        except Exception as e:
            if temp_file.exists():
                try:
                    temp_file.unlink()
                except OSError:
                    pass
            raise AudioLibraryError(f"Failed to atomically persist audio catalog: {e}") from e

    def get(self, asset_id: str) -> AudioAsset | None:
        """Looks up an asset by its stable unique ID."""
        catalog = self.load_catalog()
        for asset in catalog.assets:
            if asset.id == asset_id:
                return asset
        return None

    def find_by_checksum(self, checksum: str) -> AudioAsset | None:
        """Finds an asset by its content SHA-256 checksum."""
        catalog = self.load_catalog()
        for asset in catalog.assets:
            if asset.technical.checksum == checksum:
                return asset
        return None

    def find_by_provider_asset(self, source_provider: str, original_asset_id: str) -> AudioAsset | None:
        """Finds an asset by provider name and original provider asset ID."""
        if not original_asset_id:
            return None
        catalog = self.load_catalog()
        prov_lower = source_provider.strip().lower()
        orig_id_str = str(original_asset_id).strip()
        for asset in catalog.assets:
            if (
                asset.license.source_provider.strip().lower() == prov_lower
                and asset.license.original_asset_id
                and str(asset.license.original_asset_id).strip() == orig_id_str
            ):
                return asset
        return None

    def verify_asset_disk_state(self, asset: AudioAsset) -> bool:
        """Verifies that the asset's backing audio file exists on disk with matching file size."""
        try:
            resolved = self.validator.verify_safe_path(asset.technical.path)
            return resolved.is_file() and resolved.stat().st_size == asset.technical.file_size_bytes
        except Exception:
            return False

    def _asset_field_tokens(self, asset: AudioAsset) -> dict[str, set[str]]:
        """Builds word-boundary normalized token sets per metadata field."""
        return {
            "name": _extract_tokens(asset.name),
            "tags": _extract_tokens(" ".join(asset.tags)),
            "events": _extract_tokens(" ".join(asset.events)),
            "environments": _extract_tokens(" ".join(asset.environments)),
            "moods": _extract_tokens(" ".join(asset.moods)),
            "energy": _extract_tokens(asset.energy or ""),
            "description": _extract_tokens(asset.description),
            "creative_uses": _extract_tokens(" ".join(asset.creative_uses)),
        }

    def search_ranked(
        self,
        query: str | None = None,
        asset_type: AssetType | None = None,
        tags: list[str] | None = None,
        moods: list[str] | None = None,
        environments: list[str] | None = None,
        events: list[str] | None = None,
        eligible_only: bool = True,
        verify_disk: bool = True,
        min_coverage: float = 0.6,
        include_creative_uses: bool = False,
    ) -> list[AudioSearchResult]:
        """Searches and ranks catalog assets with word-boundary lexical relevance gating.

        Prevents arbitrary substring matches (e.g. 'rain' matching 'strain') and
        rejects weak single-word overlaps on multi-term queries unless coverage
        meets `min_coverage` with factual identity grounding.
        """
        catalog = self.load_catalog()
        ranked: list[AudioSearchResult] = []

        query_tokens = _extract_query_tokens(query) if query else []
        active_fields = set(_FIELD_WEIGHTS.keys())
        if not include_creative_uses:
            active_fields.discard("creative_uses")

        for asset in catalog.assets:
            if eligible_only:
                if not asset.is_eligible_for_production:
                    continue
                if verify_disk and not self.verify_asset_disk_state(asset):
                    continue

            if asset_type and asset.asset_type != asset_type:
                continue

            if tags:
                asset_tags_norm = {t.lower() for t in asset.tags} | _extract_tokens(" ".join(asset.tags))
                if not all(
                    (t.lower() in asset_tags_norm or _normalize_token(t) in asset_tags_norm)
                    for t in tags
                ):
                    continue

            if moods:
                asset_moods_norm = {m.lower() for m in asset.moods} | _extract_tokens(" ".join(asset.moods))
                if not all(
                    (m.lower() in asset_moods_norm or _normalize_token(m) in asset_moods_norm)
                    for m in moods
                ):
                    continue

            if environments:
                asset_envs_norm = {e.lower() for e in asset.environments} | _extract_tokens(" ".join(asset.environments))
                if not all(
                    (e.lower() in asset_envs_norm or _normalize_token(e) in asset_envs_norm)
                    for e in environments
                ):
                    continue

            if events:
                asset_events_norm = {ev.lower() for ev in asset.events} | _extract_tokens(" ".join(asset.events))
                if not all(
                    (ev.lower() in asset_events_norm or _normalize_token(ev) in asset_events_norm)
                    for ev in events
                ):
                    continue

            if not query_tokens:
                ranked.append(
                    AudioSearchResult(
                        asset=asset,
                        score=1.0,
                        factual_score=1.0,
                        coverage=1.0,
                    )
                )
                continue

            field_tokens = self._asset_field_tokens(asset)
            matched_tokens: list[str] = []
            factual_matched_tokens: list[str] = []
            core_matched_count = 0
            matched_fields: set[str] = set()
            total_score = 0.0
            factual_score = 0.0

            for qtok in query_tokens:
                hits = [fname for fname in active_fields if qtok in field_tokens[fname]]
                if not hits:
                    continue

                matched_tokens.append(qtok)
                matched_fields.update(hits)

                best_w = max(_FIELD_WEIGHTS[f] for f in hits)
                tok_score = best_w + 0.35 * (len(hits) - 1)
                total_score += tok_score

                factual_hits = [f for f in hits if f in _FACTUAL_IDENTITY_FIELDS]
                if factual_hits:
                    factual_matched_tokens.append(qtok)
                    best_fw = max(_FIELD_WEIGHTS[f] for f in factual_hits)
                    factual_score += best_fw + 0.35 * (len(factual_hits) - 1)

                if any(f in _CORE_IDENTITY_FIELDS for f in hits):
                    core_matched_count += 1

            coverage = len(matched_tokens) / len(query_tokens)
            if coverage < min_coverage:
                continue

            # Require factual identity grounding (prevent pure prose / creative-only false positives)
            if not factual_matched_tokens:
                continue
            if len(factual_matched_tokens) < len(matched_tokens) / 2.0:
                continue

            # For multi-term queries, require at least one hit in a core identity field
            # (name, tags, events, environments) rather than matching only moods/energy/prose
            if len(query_tokens) >= 2 and core_matched_count == 0:
                continue

            ranked.append(
                AudioSearchResult(
                    asset=asset,
                    score=round(total_score, 3),
                    factual_score=round(factual_score, 3),
                    coverage=round(coverage, 3),
                    matched_tokens=matched_tokens,
                    factual_matched_tokens=factual_matched_tokens,
                    matched_fields=sorted(matched_fields),
                )
            )

        if query_tokens:
            ranked.sort(
                key=lambda r: (-r.coverage, -r.factual_score, -r.score, r.asset.id)
            )
        return ranked

    def search(
        self,
        query: str | None = None,
        asset_type: AssetType | None = None,
        tags: list[str] | None = None,
        moods: list[str] | None = None,
        environments: list[str] | None = None,
        events: list[str] | None = None,
        eligible_only: bool = True,
        verify_disk: bool = True,
        min_coverage: float = 0.6,
        include_creative_uses: bool = False,
    ) -> list[AudioAsset]:
        """Searches and returns ranked catalog assets matching filters and lexical relevance."""
        return [
            r.asset
            for r in self.search_ranked(
                query=query,
                asset_type=asset_type,
                tags=tags,
                moods=moods,
                environments=environments,
                events=events,
                eligible_only=eligible_only,
                verify_disk=verify_disk,
                min_coverage=min_coverage,
                include_creative_uses=include_creative_uses,
            )
        ]

    def register_asset(
        self,
        asset: AudioAsset,
        check_file_on_disk: bool = True,
        strict_licensing: bool = False,
    ) -> AudioAsset:
        """Registers a new asset in the catalog under exclusive lock with validation and duplicate checks."""
        with self._lock(exclusive=True):
            catalog = self._read_catalog_file()

            # 1. Duplicate ID check
            if any(a.id == asset.id for a in catalog.assets):
                raise DuplicateAssetIdError(f"Asset with ID '{asset.id}' already exists in catalog")

            # 2. Duplicate content checksum check
            for existing in catalog.assets:
                if existing.technical.checksum == asset.technical.checksum:
                    raise DuplicateContentError(
                        f"Asset content already registered under ID '{existing.id}' with checksum '{asset.technical.checksum}'",
                        existing_asset_id=existing.id,
                    )

            # 3. Duplicate provider asset ID check
            if asset.license.original_asset_id:
                for existing in catalog.assets:
                    if (
                        existing.license.source_provider.strip().lower() == asset.license.source_provider.strip().lower()
                        and existing.license.original_asset_id
                        and str(existing.license.original_asset_id).strip() == str(asset.license.original_asset_id).strip()
                    ):
                        raise DuplicateProviderAssetError(
                            f"Provider '{asset.license.source_provider}' asset '{asset.license.original_asset_id}' "
                            f"already registered under ID '{existing.id}'",
                            existing_asset_id=existing.id,
                        )

            # 4. Comprehensive validation
            res = self.validator.validate_asset(
                asset,
                check_file_on_disk=check_file_on_disk,
                strict_licensing=strict_licensing,
            )
            if not res.is_valid:
                raise AudioValidationError(
                    f"Asset '{asset.id}' failed validation: {'; '.join(res.errors)}",
                    errors=res.errors,
                )

            # 5. Append and commit atomically
            catalog.assets.append(asset)
            self._save_catalog(catalog)
            logger.info(f"Successfully registered audio asset '{asset.id}' ({asset.asset_type})")
            return asset

    def stage_and_register_file(
        self,
        src_file: Path,
        asset_id: str,
        name: str,
        asset_type: AssetType,
        license_info: AudioLicense,
        description: str = "",
        tags: list[str] | None = None,
        moods: list[str] | None = None,
        energy: str | None = None,
        environments: list[str] | None = None,
        events: list[str] | None = None,
        creative_uses: list[str] | None = None,
        loop_suitable: bool = False,
        loop_points: AudioLoopPoints | None = None,
        quality_notes: list[str] | None = None,
        measure_loudness: bool = True,
        strict_licensing: bool = False,
        reject_silent: bool = False,
        max_duration_seconds: float | None = None,
        max_sample_rate: int | None = None,
        inspect_timeout_seconds: float = 30.0,
        pre_commit_check: Any | None = None,
        inspect_deadline_monotonic: float | None = None,
    ) -> AudioAsset:
        """Safely stages an audio file, inspects it outside the lock, validates bounds,
        and atomically promotes + commits it under the exclusive catalog lock.

        Guarantees:
        - Slow media inspection never holds the catalog lock.
        - Concurrent workers cannot overwrite or delete each other's committed files.
        - Partially downloaded, silent, corrupt, or unlicensed files never become selectable.
        """
        if not src_file.exists() or not src_file.is_file():
            raise AudioValidationError(f"Source file does not exist: {src_file}")

        self.validator.validate_asset_id(asset_id)
        suffix = src_file.suffix.lower()
        if suffix not in SUPPORTED_AUDIO_EXTENSIONS:
            raise AudioValidationError(
                f"Unsupported audio file extension '{suffix}'. Supported: {sorted(SUPPORTED_AUDIO_EXTENSIONS)}"
            )

        dest_subpath = f"{asset_type}/{asset_id}{suffix}"
        dest_file = self.validator.verify_safe_path(dest_subpath)

        # 1. Stage in private .staging directory (outside exclusive catalog lock)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.staging_dir, 0o700)
        except OSError:
            pass
        staged_name = f"{uuid4().hex}_{asset_id}{suffix}"
        staged_file = self.staging_dir / staged_name
        moved_dest = False

        try:
            shutil.copy2(src_file, staged_file)
            try:
                os.chmod(staged_file, 0o600)
            except OSError:
                pass

            # 2. Inspect staged file outside the exclusive catalog lock
            technical = self.inspector.inspect_file(
                staged_file,
                relative_to=self.library_dir,
                measure_loudness=measure_loudness and not reject_silent,
                use_cache=not reject_silent,
                max_duration_seconds=max_duration_seconds,
                max_sample_rate=max_sample_rate,
                timeout_seconds=inspect_timeout_seconds,
                isolated_input=reject_silent,
                deadline_monotonic=inspect_deadline_monotonic,
            )

            # Accurate 4x true-peak + silence check for untrusted/auto-discovered media
            if reject_silent:
                try:
                    meas = measure_stereo_audio(
                        staged_file,
                        timeout_seconds=inspect_timeout_seconds,
                        isolated_input=True,
                        deadline_monotonic=inspect_deadline_monotonic,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise AudioValidationError("Staged audio measurement timed out.") from exc
                if meas.is_effectively_silent:
                    raise AudioValidationError(
                        f"Audio file '{asset_id}' is effectively silent (peak={meas.sample_peak_dbfs} dBFS)."
                    )
                if max_duration_seconds is not None and meas.duration_seconds > max_duration_seconds + 0.1:
                    raise AudioValidationError(
                        f"Decoded audio duration ({meas.duration_seconds:.2f}s) exceeds maximum allowed ({max_duration_seconds:.2f}s)."
                    )
                technical.loudness = AudioLoudness(
                    integrated_lufs=meas.integrated_lufs,
                    rms_dbfs=meas.rms_dbfs,
                    sample_peak_dbfs=meas.sample_peak_dbfs,
                    true_peak_dbtp=meas.true_peak_dbtp,
                )

            technical.path = dest_subpath
            technical.loop_suitable = loop_suitable
            technical.loop_points = loop_points
            if quality_notes:
                technical.quality_notes = list(quality_notes)

            # 3. Build canonical asset & validate metadata before acquiring exclusive lock
            asset = AudioAsset(
                id=asset_id,
                name=name,
                asset_type=asset_type,
                description=description,
                tags=tags or [],
                moods=moods or [],
                energy=energy,
                environments=environments or [],
                events=events or [],
                creative_uses=creative_uses or [],
                technical=technical,
                license=license_info,
            )
            pre_val = self.validator.validate_asset(
                asset,
                check_file_on_disk=False,
                strict_licensing=strict_licensing,
            )
            if not pre_val.is_valid:
                raise AudioValidationError(
                    f"Asset '{asset.id}' failed pre-commit validation: {'; '.join(pre_val.errors)}",
                    errors=pre_val.errors,
                )
            if strict_licensing and not asset.is_eligible_for_production:
                raise AudioValidationError(
                    f"Asset '{asset.id}' is not eligible for automated production under strict licensing."
                )

            # 4. Optional pre-commit hook (e.g., cancellation check & resolver suitability check)
            if pre_commit_check is not None:
                pre_commit_check(asset)

            # 5. Atomic critical section: deduplicate, promote file, validate on disk, commit catalog
            with self._lock(exclusive=True):
                catalog = self._read_catalog_file()

                if any(a.id == asset.id for a in catalog.assets):
                    raise DuplicateAssetIdError(f"Asset with ID '{asset.id}' already exists in catalog")

                for existing in catalog.assets:
                    if existing.technical.checksum == asset.technical.checksum:
                        raise DuplicateContentError(
                            f"Asset content already registered under ID '{existing.id}' with checksum '{asset.technical.checksum}'",
                            existing_asset_id=existing.id,
                        )

                if asset.license.original_asset_id:
                    prov_lower = asset.license.source_provider.strip().lower()
                    orig_id_str = str(asset.license.original_asset_id).strip()
                    for existing in catalog.assets:
                        if (
                            existing.license.source_provider.strip().lower() == prov_lower
                            and existing.license.original_asset_id
                            and str(existing.license.original_asset_id).strip() == orig_id_str
                        ):
                            raise DuplicateProviderAssetError(
                                f"Provider '{asset.license.source_provider}' asset '{asset.license.original_asset_id}' "
                                f"already registered under ID '{existing.id}'",
                                existing_asset_id=existing.id,
                            )

                if dest_file.exists():
                    raise DuplicateAssetIdError(
                        f"Destination audio file '{dest_subpath}' already exists on disk; refusing to overwrite."
                    )

                dest_file.parent.mkdir(parents=True, exist_ok=True)
                staged_file.replace(dest_file)
                moved_dest = True

                disk_val = self.validator.validate_asset(
                    asset,
                    check_file_on_disk=True,
                    strict_licensing=strict_licensing,
                )
                if not disk_val.is_valid:
                    raise AudioValidationError(
                        f"Asset '{asset.id}' failed disk validation: {'; '.join(disk_val.errors)}",
                        errors=disk_val.errors,
                    )

                catalog.assets.append(asset)
                self._save_catalog(catalog)
                logger.info(f"Successfully registered audio asset '{asset.id}' ({asset.asset_type})")
                return asset

        except Exception:
            if staged_file.exists():
                try:
                    staged_file.unlink()
                except OSError:
                    pass
            # Only delete dest_file if THIS call exclusively created it inside the lock
            if moved_dest and dest_file.exists():
                try:
                    dest_file.unlink()
                except OSError:
                    pass
            raise

    def update_asset_metadata(
        self,
        asset_id: str,
        name: str | None = None,
        asset_type: AssetType | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        moods: list[str] | None = None,
        energy: str | None = None,
        environments: list[str] | None = None,
        events: list[str] | None = None,
        creative_uses: list[str] | None = None,
        loop_suitable: bool | None = None,
        loop_points: AudioLoopPoints | None = None,
        usable_region: AudioTimeRegion | None = None,
        quality_notes: list[str] | None = None,
        loudness_updates: dict[str, Any] | None = None,
        license_updates: dict[str, Any] | None = None,
    ) -> AudioAsset:
        """Updates asset metadata safely under exclusive lock."""
        with self._lock(exclusive=True):
            catalog = self._read_catalog_file()
            target_asset: AudioAsset | None = None
            for asset in catalog.assets:
                if asset.id == asset_id:
                    target_asset = asset
                    break

            if target_asset is None:
                raise AssetNotFoundError(f"Asset '{asset_id}' not found in catalog")

            if name is not None:
                target_asset.name = name
            if asset_type is not None:
                target_asset.asset_type = asset_type
            if description is not None:
                target_asset.description = description
            if tags is not None:
                target_asset.tags = tags
            if moods is not None:
                target_asset.moods = moods
            if energy is not None:
                target_asset.energy = energy
            if environments is not None:
                target_asset.environments = environments
            if events is not None:
                target_asset.events = events
            if creative_uses is not None:
                target_asset.creative_uses = creative_uses
            if loop_suitable is not None:
                target_asset.technical.loop_suitable = loop_suitable
            if loop_points is not None:
                target_asset.technical.loop_points = loop_points
            if usable_region is not None:
                target_asset.technical.usable_region = usable_region
            if quality_notes is not None:
                target_asset.technical.quality_notes = quality_notes
            if loudness_updates is not None:
                from app.audio.types import AudioLoudness
                ld_dict = target_asset.technical.loudness.model_dump() if target_asset.technical.loudness else {}
                ld_dict.update(loudness_updates)
                target_asset.technical.loudness = AudioLoudness.model_validate(ld_dict)
            if license_updates:
                lic_dict = target_asset.license.model_dump()
                lic_dict.update(license_updates)
                target_asset.license = AudioLicense.model_validate(lic_dict)

                if target_asset.license.original_asset_id:
                    prov_lower = target_asset.license.source_provider.strip().lower()
                    orig_id_str = str(target_asset.license.original_asset_id).strip()
                    for existing in catalog.assets:
                        if existing.id != asset_id:
                            if (
                                existing.license.source_provider.strip().lower() == prov_lower
                                and existing.license.original_asset_id
                                and str(existing.license.original_asset_id).strip() == orig_id_str
                            ):
                                raise DuplicateProviderAssetError(
                                    f"Provider '{target_asset.license.source_provider}' asset '{target_asset.license.original_asset_id}' "
                                    f"already registered under ID '{existing.id}'",
                                    existing_asset_id=existing.id,
                                )

            # Validate updated asset
            res = self.validator.validate_asset(target_asset, check_file_on_disk=True)
            if not res.is_valid:
                raise AudioValidationError(
                    f"Update for asset '{asset_id}' resulted in invalid metadata: {'; '.join(res.errors)}",
                    errors=res.errors,
                )

            self._save_catalog(catalog)
            return target_asset
