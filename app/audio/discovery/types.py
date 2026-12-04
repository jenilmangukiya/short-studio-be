"""Canonical types, budgets, cross-process pacing, and negative caching for audio discovery (Phase 3H.2)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.audio.types import AssetType
from app.config import settings

DiscoveryOutcomeStatus = Literal[
    "disabled",
    "acquired",
    "duplicate_reused",
    "no_candidates",
    "candidates_rejected",
    "rate_limited",
    "provider_unavailable",
    "budget_exhausted",
]

DISCOVERY_POLICY_VERSION = "cc0-strict-v1"


def _clamp_int(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(val)))


def _clamp_float(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


class DiscoveryBudget(BaseModel):
    """Configurable conservative resource safety limits for automatic audio discovery.

    These are acquisition & provider-etiquette safety controls, never creative sound-effect quotas.
    Hard safety bounds clamp misconfigured environment values safely.
    """

    model_config = ConfigDict(extra="ignore")

    max_searches_per_intention: int = Field(default=2, ge=1, le=4)
    max_candidates_per_search: int = Field(default=10, ge=1, le=20)
    max_downloads_per_intention: int = Field(default=2, ge=1, le=4)
    max_downloads_per_video: int = Field(default=4, ge=1, le=12)
    max_total_seconds_per_job: float = Field(default=45.0, ge=5.0, le=120.0)
    connect_timeout_seconds: float = Field(default=5.0, ge=1.0, le=15.0)
    read_timeout_seconds: float = Field(default=15.0, ge=2.0, le=30.0)
    max_file_size_bytes: int = Field(default=20_000_000, ge=65_536, le=50_000_000)
    max_api_response_bytes: int = Field(default=2_000_000, ge=65_536, le=5_000_000)
    max_duration_seconds_sfx: float = Field(default=30.0, ge=1.0, le=60.0)
    max_duration_seconds_ambience: float = Field(default=180.0, ge=5.0, le=300.0)
    max_duration_seconds_music: float = Field(default=300.0, ge=10.0, le=600.0)
    max_sample_rate_hz: int = Field(default=192_000, ge=8_000, le=192_000)
    min_request_interval_seconds: float = Field(default=1.0, ge=0.0, le=10.0)
    negative_cache_ttl_seconds: int = Field(default=86400, ge=60, le=604_800)
    cooldown_seconds: int = Field(default=300, ge=15, le=3600)

    def max_duration_for_asset_type(self, asset_type: AssetType) -> float:
        if asset_type == "sfx":
            return self.max_duration_seconds_sfx
        if asset_type == "ambience":
            return self.max_duration_seconds_ambience
        return self.max_duration_seconds_music

    @classmethod
    def from_settings(cls, cfg: Any = None) -> "DiscoveryBudget":
        s = cfg or settings
        return cls(
            max_searches_per_intention=_clamp_int(getattr(s, "audio_discovery_max_searches_per_intention", 2), 1, 4),
            max_candidates_per_search=_clamp_int(getattr(s, "audio_discovery_max_candidates_per_search", 10), 1, 20),
            max_downloads_per_intention=_clamp_int(getattr(s, "audio_discovery_max_downloads_per_intention", 2), 1, 4),
            max_downloads_per_video=_clamp_int(getattr(s, "audio_discovery_max_downloads_per_video", 4), 1, 12),
            max_total_seconds_per_job=_clamp_float(getattr(s, "audio_discovery_max_total_seconds_per_job", 45.0), 5.0, 120.0),
            connect_timeout_seconds=_clamp_float(getattr(s, "audio_discovery_connect_timeout_seconds", 5.0), 1.0, 15.0),
            read_timeout_seconds=_clamp_float(getattr(s, "audio_discovery_read_timeout_seconds", 15.0), 2.0, 30.0),
            max_file_size_bytes=_clamp_int(getattr(s, "audio_discovery_max_file_size_bytes", 20_000_000), 65_536, 50_000_000),
            max_duration_seconds_sfx=_clamp_float(getattr(s, "audio_discovery_max_duration_seconds_sfx", 30.0), 1.0, 60.0),
            max_duration_seconds_ambience=_clamp_float(getattr(s, "audio_discovery_max_duration_seconds_ambience", 180.0), 5.0, 300.0),
            max_duration_seconds_music=_clamp_float(getattr(s, "audio_discovery_max_duration_seconds_music", 300.0), 10.0, 600.0),
            min_request_interval_seconds=_clamp_float(getattr(s, "audio_discovery_min_request_interval_seconds", 1.0), 0.5, 10.0),
            negative_cache_ttl_seconds=_clamp_int(getattr(s, "audio_discovery_negative_cache_ttl_seconds", 86400), 60, 604_800),
            cooldown_seconds=_clamp_int(getattr(s, "audio_discovery_cooldown_seconds", 300), 15, 3600),
        )


@dataclass
class DiscoverySessionTracker:
    """Shared job-scoped discovery budget covering all searches, pacing, downloads, and inspection."""

    budget: DiscoveryBudget
    started_monotonic: float = field(default_factory=time.monotonic)
    searches_executed: int = 0
    downloads_attempted: int = 0
    downloads_succeeded: int = 0
    acquired_asset_ids: list[str] = field(default_factory=list)
    provider_unavailable_reason: str | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def deadline_monotonic(self) -> float:
        return self.started_monotonic + self.budget.max_total_seconds_per_job

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_monotonic - time.monotonic())

    def deadline_exceeded(self) -> bool:
        return self.remaining_seconds() <= 0.0

    def can_attempt_download(self) -> bool:
        with self._lock:
            return (
                not self.deadline_exceeded()
                and self.downloads_attempted < self.budget.max_downloads_per_video
            )

    def consume_download_attempt(self) -> bool:
        with self._lock:
            if self.deadline_exceeded() or self.downloads_attempted >= self.budget.max_downloads_per_video:
                return False
            self.downloads_attempted += 1
            return True

    def record_search(self) -> None:
        with self._lock:
            self.searches_executed += 1

    def record_acquisition(self, asset_id: str) -> None:
        with self._lock:
            self.downloads_succeeded += 1
            if asset_id not in self.acquired_asset_ids:
                self.acquired_asset_ids.append(asset_id)


class ExternalAudioCandidate(BaseModel):
    """Normalized metadata for one candidate returned by an external audio provider."""

    model_config = ConfigDict(extra="ignore")

    provider: str
    provider_asset_id: str
    title: str
    canonical_title: str = ""
    description: str = ""
    categories: list[str] = Field(default_factory=list)
    download_url: str
    source_url: str
    mime_type: str | None = None
    media_type: str | None = None
    file_size_bytes: int | None = None
    duration_seconds: float | None = None
    sha1_hex: str | None = None
    creator: str | None = None
    extmetadata: dict[str, Any] = Field(default_factory=dict)


class DiscoveryAttemptResult(BaseModel):
    """Structured diagnostic result of one discovery attempt for an unresolved AudioIntention."""

    model_config = ConfigDict(extra="ignore")

    status: DiscoveryOutcomeStatus
    provider: str | None = None
    asset_id: str | None = None
    provider_request_made: bool = False
    searches_used: int = 0
    candidates_inspected: int = 0
    downloads_attempted: int = 0
    note: str = ""
    rejection_reasons: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# File-Locked Cross-Process Negative Cache & Provider Pacing/Cooldown State
# ---------------------------------------------------------------------------


@contextmanager
def _exclusive_file_lock(lock_path: Path, thread_lock: threading.RLock):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with thread_lock:
        with open(lock_path, "a", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{uuid4().hex}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class FileBackedNegativeCache:
    """Bounded, atomic, flock-protected negative cache for genuine discovery misses.

    Never caches transient provider outages, rate limits, budget exhaustion, or cancellations.
    Context-specific rejections include constraints, playback behavior, and substitution flags
    in the cache key so a rejection in one context never suppresses acquisition in another.
    """

    MAX_ENTRIES = 500
    _THREAD_LOCK = threading.RLock()

    def __init__(self, cache_path: Path, ttl_seconds: int = 86400) -> None:
        self.cache_path = cache_path
        self.lock_path = cache_path.with_name(f".{cache_path.name}.lock")
        self.ttl_seconds = max(60, int(ttl_seconds))

    @staticmethod
    def build_key(
        *,
        provider: str,
        asset_type: str,
        query: str,
        kind: Literal["no_candidates", "context_rejected"],
        policy_version: str = DISCOVERY_POLICY_VERSION,
        constraints: list[str] | None = None,
        playback_behavior: str | None = None,
        allow_creative_substitution: bool | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "provider": provider.strip().lower(),
            "asset_type": asset_type.strip().lower(),
            "policy": policy_version,
            "kind": kind,
            "query": " ".join(query.lower().split()),
        }
        if kind == "context_rejected":
            payload["constraints"] = sorted({c.strip().lower() for c in (constraints or []) if c and c.strip()})
            payload["playback_behavior"] = playback_behavior or ""
            payload["allow_creative_substitution"] = bool(allow_creative_substitution)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def get(self, key: str, *, now: float | None = None) -> dict[str, Any] | None:
        now_ts = time.time() if now is None else float(now)
        with _exclusive_file_lock(self.lock_path, self._THREAD_LOCK):
            data = _read_json_safe(self.cache_path)
            entry = data.get(key)
            if not isinstance(entry, dict):
                return None
            expires_at = float(entry.get("expires_at", 0.0))
            if expires_at <= now_ts:
                return None
            return entry

    def set(
        self,
        key: str,
        *,
        kind: Literal["no_candidates", "context_rejected"],
        reason: str,
        now: float | None = None,
    ) -> None:
        now_ts = time.time() if now is None else float(now)
        with _exclusive_file_lock(self.lock_path, self._THREAD_LOCK):
            data = _read_json_safe(self.cache_path)
            # Evict expired entries
            pruned = {
                k: v
                for k, v in data.items()
                if isinstance(v, dict) and float(v.get("expires_at", 0.0)) > now_ts
            }
            pruned[key] = {
                "kind": kind,
                "reason": str(reason)[:240],
                "cached_at": round(now_ts, 3),
                "expires_at": round(now_ts + self.ttl_seconds, 3),
            }
            # Bound cache growth deterministically (oldest cached_at evicted first)
            if len(pruned) > self.MAX_ENTRIES:
                ordered = sorted(
                    pruned.items(),
                    key=lambda kv: float(kv[1].get("cached_at", 0.0)),
                    reverse=True,
                )[: self.MAX_ENTRIES]
                pruned = dict(ordered)
            _atomic_write_json(self.cache_path, pruned)


class SharedProviderRateState:
    """Cross-process, flock-protected pacing and cooldown state per external provider.

    Ensures minimum request intervals and rate-limit/outage cooldowns remain effective across
    concurrent threads and independent worker processes sharing the same storage directory.
    """

    _THREAD_LOCK = threading.RLock()

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.lock_path = state_path.with_name(f".{state_path.name}.lock")

    def check_cooldown(self, provider: str, *, now: float | None = None) -> tuple[bool, float, str | None]:
        """Return (is_in_cooldown, remaining_seconds, reason)."""
        now_ts = time.time() if now is None else float(now)
        prov = provider.strip().lower()
        with _exclusive_file_lock(self.lock_path, self._THREAD_LOCK):
            data = _read_json_safe(self.state_path)
            st = data.get(prov)
            if not isinstance(st, dict):
                return False, 0.0, None
            cd_until = float(st.get("cooldown_until", 0.0))
            if cd_until > now_ts:
                return True, round(cd_until - now_ts, 3), str(st.get("cooldown_reason") or "Provider cooldown active")
            return False, 0.0, None

    def reserve_request_slot(
        self,
        provider: str,
        *,
        min_interval_seconds: float,
        max_wait_seconds: float,
        now: float | None = None,
    ) -> tuple[bool, float]:
        """Atomically reserve the next sequential provider request slot across workers.

        Returns (allowed, sleep_seconds). Does NOT sleep while holding the file lock.
        If required wait exceeds `max_wait_seconds`, returns (False, required_wait).
        """
        now_ts = time.time() if now is None else float(now)
        prov = provider.strip().lower()
        interval = max(0.0, float(min_interval_seconds))
        with _exclusive_file_lock(self.lock_path, self._THREAD_LOCK):
            data = _read_json_safe(self.state_path)
            st = dict(data.get(prov)) if isinstance(data.get(prov), dict) else {}
            next_allowed = float(st.get("next_allowed_at", 0.0))
            wait_sec = max(0.0, next_allowed - now_ts)
            if wait_sec > max_wait_seconds:
                return False, wait_sec
            scheduled_at = max(now_ts, next_allowed)
            st["next_allowed_at"] = round(scheduled_at + interval, 4)
            st["last_request_at"] = round(scheduled_at, 4)
            data[prov] = st
            _atomic_write_json(self.state_path, data)
            return True, wait_sec

    def record_success(self, provider: str, *, now: float | None = None) -> None:
        now_ts = time.time() if now is None else float(now)
        prov = provider.strip().lower()
        with _exclusive_file_lock(self.lock_path, self._THREAD_LOCK):
            data = _read_json_safe(self.state_path)
            st = dict(data.get(prov)) if isinstance(data.get(prov), dict) else {}
            st["consecutive_failures"] = 0
            if float(st.get("cooldown_until", 0.0)) <= now_ts:
                st["cooldown_until"] = 0.0
                st["cooldown_reason"] = None
            data[prov] = st
            _atomic_write_json(self.state_path, data)

    def record_failure(
        self,
        provider: str,
        *,
        reason: str,
        cooldown_seconds: float,
        force_cooldown: bool = False,
        failure_threshold: int = 2,
        now: float | None = None,
    ) -> None:
        now_ts = time.time() if now is None else float(now)
        prov = provider.strip().lower()
        with _exclusive_file_lock(self.lock_path, self._THREAD_LOCK):
            data = _read_json_safe(self.state_path)
            st = dict(data.get(prov)) if isinstance(data.get(prov), dict) else {}
            fails = int(st.get("consecutive_failures", 0)) + 1
            st["consecutive_failures"] = fails
            if force_cooldown or fails >= failure_threshold:
                new_until = now_ts + max(1.0, float(cooldown_seconds))
                st["cooldown_until"] = round(max(float(st.get("cooldown_until", 0.0)), new_until), 3)
                st["cooldown_reason"] = str(reason)[:240]
            data[prov] = st
            _atomic_write_json(self.state_path, data)
