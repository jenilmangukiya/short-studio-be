"""Comprehensive Phase 3H.2 offline regression & lifecycle tests for Local-First Automatic Audio Discovery.

Uses mocked httpx transport, isolated temporary catalogs, SQLite DB sessions, and real local
FFmpeg/FFprobe inspection (ZERO live network requests, ZERO external downloads, ZERO production mutations).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
from threading import Event
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
import uuid
import wave

import httpx
import numpy as np
import pytest
import soundfile as sf
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.audio.ai_planner import (
    AudioPlanningLLMOutput,
    StepExecutionSupersededError,
    check_step_execution_active,
    generate_audio_plan_only,
    plan_and_resolve_audio_for_storyboard,
)
from app.audio.catalog import AudioLibraryCatalog
from app.audio.discovery import (
    DiscoveryBudget,
    DiscoverySessionTracker,
    FileBackedNegativeCache,
    SafeDiscoveryHttpClient,
    SharedProviderRateState,
    UnsafeDiscoveryUrlError,
    WIKIMEDIA_ALLOWED_HOSTS,
    WIKIMEDIA_API_URL,
    WIKIMEDIA_PROVIDER_NAME,
    WikimediaCommonsDiscoveryProvider,
    build_wikimedia_queries,
    extract_factual_candidate_metadata,
    get_configured_discovery_provider,
    is_canonical_cc0_license_url,
    is_public_ip,
    validate_https_url,
    validate_operator_user_agent,
    verify_wikimedia_cc0_license,
)
from app.audio.discovery.http_client import (
    DiscoveryBudgetExceededError,
    _DeadlineStream,
    _PinnedPublicNetworkBackend,
    _REQUEST_DEADLINE,
)
from app.audio.exceptions import (
    AudioLibraryError,
    AudioValidationError,
    CorruptedAudioError,
    DuplicateAssetIdError,
    DuplicateContentError,
    DuplicateProviderAssetError,
)
from app.audio.inspector import AudioInspector, compute_file_checksum
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioPlan,
)
from app.audio.resolver import AudioResolver
from app.audio.types import (
    AudioAsset,
    AudioLicense,
    AudioLoudness,
    AudioTechnicalMetadata,
)
from app.config import settings as app_settings
from app.db import Base
from app.llm.types import LLMResult
from app.models import Channel, PipelineJob, User, Video, VideoStep
from app.pipeline import (
    LEGACY_EIGHT_STEPS,
    init_steps,
    record_revision,
    request_audio_regeneration,
    rollback_step,
    update_step_content,
)
from app.queue.engine import claim_next_job, enqueue_step_job


TEST_UA = "ShortsStudioTest/1.0 (https://example.invalid/shorts-studio; ops@example.invalid)"


# ---------------------------------------------------------------------------
# Helpers: Real Synthetic Audio Bytes & Mocked Wikimedia Payloads
# ---------------------------------------------------------------------------


def _make_wav_bytes(
    *,
    duration_s: float = 1.5,
    freq: float = 280.0,
    amp: float = 0.28,
    sr: int = 44100,
    channels: int = 2,
) -> bytes:
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    if amp <= 0.0:
        sig = np.zeros(n, dtype=np.float32)
    else:
        env = np.minimum(1.0, t / 0.02) * np.exp(-t * 0.8)
        sig = (amp * env * np.sin(2.0 * math.pi * freq * t)).astype(np.float32)
    data = np.column_stack([sig] * channels) if channels > 1 else sig
    buf = io.BytesIO()
    sf.write(buf, data, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _sha1_hex(raw: bytes) -> str:
    return hashlib.sha1(raw).hexdigest().lower()


def _wm_page(
    *,
    pageid: int,
    filename: str,
    audio_bytes: bytes,
    description: str = "Ice cracking loudly across frozen polar floe.",
    categories: list[str] | None = None,
    license_short: str = "CC0",
    license_url: str = "http://creativecommons.org/publicdomain/zero/1.0/deed.en",
    usage_terms: str = "Creative Commons Zero, Public Domain Dedication",
    attribution_required: str | None = "false",
    copyrighted: str | None = "False",
    non_free: str | None = None,
    restrictions: str | None = None,
    artist: str = "Field Recordist",
    mime: str = "audio/wav",
    mediatype: str = "AUDIO",
    duration: float | None = 1.5,
    include_sha1: bool = True,
    override_sha1: str | None = None,
    download_url: str | None = None,
    source_url: str | None = None,
    index: int = 1,
) -> dict[str, Any]:
    dl_url = download_url or f"https://upload.wikimedia.org/wikipedia/commons/a/ab/{filename}"
    src_url = source_url or f"https://commons.wikimedia.org/wiki/File:{filename}"
    extmeta: dict[str, Any] = {
        "LicenseShortName": {"value": license_short},
        "LicenseUrl": {"value": license_url},
        "UsageTerms": {"value": usage_terms},
        "Artist": {"value": artist},
        "ImageDescription": {"value": description},
    }
    if attribution_required is not None:
        extmeta["AttributionRequired"] = {"value": attribution_required}
    if copyrighted is not None:
        extmeta["Copyrighted"] = {"value": copyrighted}
    if non_free is not None:
        extmeta["NonFree"] = {"value": non_free}
    if restrictions is not None:
        extmeta["Restrictions"] = {"value": restrictions}

    ii: dict[str, Any] = {
        "url": dl_url,
        "descriptionurl": src_url,
        "canonicaltitle": f"File:{filename}",
        "size": len(audio_bytes),
        "mime": mime,
        "mediatype": mediatype,
        "extmetadata": extmeta,
    }
    if duration is not None:
        ii["duration"] = duration
    if override_sha1 is not None:
        ii["sha1"] = override_sha1
    elif include_sha1:
        ii["sha1"] = _sha1_hex(audio_bytes)

    cats = [{"title": f"Category:{c}"} if not c.startswith("Category:") else {"title": c} for c in (categories or [])]
    return {
        "pageid": pageid,
        "ns": 6,
        "index": index,
        "title": f"File:{filename}",
        "imageinfo": [ii],
        "categories": cats,
    }


def _ice_fracture_intention(*, allow_sub: bool = False) -> AudioIntention:
    return AudioIntention(
        intention_id="sfx_ice_fracture",
        asset_type="sfx",
        description="Sharp cracking of massive sea ice fracturing under pressure",
        identity_tags=["ice", "crack", "fracture"],
        environments=["polar", "antarctic"],
        events=["ice_crack"],
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
        playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
        prominence="moderate",
        allow_creative_substitution=allow_sub,
    )


def _fast_budget(**overrides: Any) -> DiscoveryBudget:
    base: dict[str, Any] = {
        "min_request_interval_seconds": 0.0,
        "max_total_seconds_per_job": 30.0,
        "connect_timeout_seconds": 5.0,
        "read_timeout_seconds": 10.0,
    }
    base.update(overrides)
    return DiscoveryBudget(**base)


def _make_sqlite_db() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return Session(engine)


# ---------------------------------------------------------------------------
# 1. Disabled Discovery, Local-First Short-Circuit, and User-Agent Validation
# ---------------------------------------------------------------------------


def test_disabled_discovery_makes_zero_provider_calls(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_disabled")
    mock_provider = MagicMock()
    mock_provider.provider_name = WIKIMEDIA_PROVIDER_NAME

    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=False, discovery_provider=mock_provider)
    plan = resolver.resolve_plan([_ice_fracture_intention()])

    assert plan.resolution_mode == "local_only"
    assert plan.auto_discovery_enabled is False
    assert plan.discovery_provider is None
    assert plan.items[0].status == "unresolved_no_match"
    assert plan.items[0].discovery_attempted is False
    mock_provider.discover_and_register.assert_not_called()


def test_local_first_short_circuit_skips_external_discovery(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_local_first")
    wav_path = tmp_path / "local_ice.wav"
    wav_path.write_bytes(_make_wav_bytes(duration_s=1.2, freq=340.0))
    cat.stage_and_register_file(
        src_file=wav_path,
        asset_id="sfx_local_ice_crack",
        name="Sea Ice Crack Fracture",
        asset_type="sfx",
        description="Sharp sea ice cracking and fracturing.",
        tags=["ice", "crack", "fracture"],
        events=["ice_crack"],
        license_info=AudioLicense(
            acquisition_method="manual",
            source_provider="local_test",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            attribution_required=False,
            verification_status="verified",
        ),
        strict_licensing=True,
    )

    mock_provider = MagicMock()
    mock_provider.provider_name = WIKIMEDIA_PROVIDER_NAME
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=mock_provider)
    plan = resolver.resolve_plan([_ice_fracture_intention()])

    assert plan.resolution_mode == "local_first_auto_discovery"
    assert plan.items[0].status == "resolved"
    assert plan.items[0].selected_asset_id == "sfx_local_ice_crack"
    assert plan.items[0].discovery_attempted is False
    mock_provider.discover_and_register.assert_not_called()


def test_user_agent_validation_and_registry_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert validate_operator_user_agent("")[0] is False
    assert validate_operator_user_agent("python-requests/2.31 (a@b.com)")[0] is False
    assert validate_operator_user_agent("ShortsStudio/1.0")[0] is False  # missing contact
    assert validate_operator_user_agent(TEST_UA)[0] is True

    monkeypatch.setattr(app_settings, "audio_auto_discovery_enabled", True)
    monkeypatch.setattr(app_settings, "audio_discovery_user_agent", "")
    # Without background authorization -> None, None
    p0, w0 = get_configured_discovery_provider(allow_network_discovery=False)
    assert p0 is None and w0 is None
    # With authorization but missing User-Agent -> fail closed with warning
    p1, w1 = get_configured_discovery_provider(allow_network_discovery=True)
    assert p1 is None and w1 is not None and "USER_AGENT" in w1


# ---------------------------------------------------------------------------
# 2. Successful Acquisition -> Canonical Local Re-Resolution -> Second-Video Reuse
# ---------------------------------------------------------------------------


def test_successful_wikimedia_acquisition_canonical_reresolution_and_reuse(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_acq")
    wav_bytes = _make_wav_bytes(duration_s=1.4, freq=360.0)
    page = _wm_page(
        pageid=9001,
        filename="Antarctic_Ice_Crack_Fracture.wav",
        audio_bytes=wav_bytes,
        description="Sharp sea ice cracking and fracturing across polar floe.",
        categories=["Ice sounds", "CC-Zero", "Sound effects"],
    )

    seen_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url.host), str(request.url)))
        assert request.headers.get("user-agent") == TEST_UA
        if request.url.host == "commons.wikimedia.org":
            gsr = request.url.params.get("gsrsearch", "")
            # Privacy check: never sends unrelated narration or scripts
            assert "SECRET_SCRIPT_TEXT" not in gsr
            assert "filetype:audio" in gsr
            assert set(request.url.params["iiprop"].split("|")) == {
                "url", "size", "mime", "mediatype", "sha1", "extmetadata", "canonicaltitle",
            }
            return httpx.Response(200, json={"query": {"pages": [page]}})
        if request.url.host == "upload.wikimedia.org":
            return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})
        return httpx.Response(404)

    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    resolver = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=provider)
    intention = _ice_fracture_intention()

    # Video 1: Discovers, validates, registers, and canonically re-resolves locally
    plan1 = resolver.resolve_plan([intention])
    assert plan1.resolution_mode == "local_first_auto_discovery"
    assert plan1.discovery_provider == WIKIMEDIA_PROVIDER_NAME
    item1 = plan1.items[0]
    assert item1.status == "resolved"
    assert item1.selected_asset_id == "wm_sfx_9001"
    assert item1.discovery_attempted is True
    assert item1.match_score is not None and item1.match_score > 0
    assert "Selected local sfx 'wm_sfx_9001'" in item1.selection_rationale
    assert item1.selected_asset_summary is not None
    assert item1.selected_asset_summary.license_id == "CC0-1.0"
    assert len(seen_requests) == 2  # 1 API search + 1 original file download

    # Verify registered asset provenance & clean staging
    reg = cat.get("wm_sfx_9001")
    assert reg is not None
    assert reg.license.acquisition_method == "auto_discovery"
    assert reg.license.source_provider == WIKIMEDIA_PROVIDER_NAME
    assert reg.license.original_asset_id == "9001"
    assert reg.license.license_id == "CC0-1.0"
    assert reg.license.attribution_required is False
    assert reg.license.verification_status == "verified"
    assert _sha1_hex(wav_bytes) in (reg.license.license_evidence or "")
    assert reg.technical.checksum == hashlib.sha256(wav_bytes).hexdigest()
    assert not list(cat.staging_dir.glob("discovery_*"))

    # Video 2 (and force_refresh=True): Resolves locally with ZERO external HTTP calls!
    req_count_before = len(seen_requests)
    plan2 = resolver.resolve_plan([intention])
    plan3 = resolver.resolve_plan([intention], previous_plan=plan2, force_refresh=True)
    assert plan2.items[0].status == "resolved"
    assert plan2.items[0].selected_asset_id == "wm_sfx_9001"
    assert plan2.items[0].discovery_attempted is False
    assert plan3.items[0].status == "resolved"
    assert plan3.items[0].selected_asset_id == "wm_sfx_9001"
    assert plan3.items[0].discovery_attempted is False
    assert len(seen_requests) == req_count_before


def test_missing_optional_provider_metadata_still_succeeds_via_local_inspection(tmp_path: Path) -> None:
    """Wikimedia API does not always return duration, sha1, or Artist; local inspection must fill technical fields."""
    cat = AudioLibraryCatalog(tmp_path / "lib_opt_meta")
    wav_bytes = _make_wav_bytes(duration_s=1.1, freq=310.0)
    page = _wm_page(
        pageid=9002,
        filename="Polar_Ice_Fracture_Crack.wav",
        audio_bytes=wav_bytes,
        duration=None,
        include_sha1=False,
        artist="",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": [page]}})
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    res = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=provider).resolve_plan(
        [_ice_fracture_intention()]
    )
    assert res.items[0].status == "resolved"
    assert res.items[0].selected_asset_duration_seconds == pytest.approx(1.1, abs=0.05)


# ---------------------------------------------------------------------------
# 3. Strict CC0-1.0 Licensing, Word-Boundary Checks, and Exact URL Validation
# ---------------------------------------------------------------------------


def test_strict_cc0_license_verification_and_word_boundary_safety() -> None:
    assert is_canonical_cc0_license_url("https://creativecommons.org/publicdomain/zero/1.0/") is True
    assert is_canonical_cc0_license_url("http://creativecommons.org/publicdomain/zero/1.0/deed.en") is True
    assert is_canonical_cc0_license_url("https://creativecommons.org/publicdomain/zero/1.0/legalcode") is True
    assert is_canonical_cc0_license_url("https://creativecommons.org/licenses/by/4.0/") is False
    assert is_canonical_cc0_license_url("https://creativecommons.org.evil.test/publicdomain/zero/1.0/") is False
    assert is_canonical_cc0_license_url("https://creativecommons.org/publicdomain/zero/1.0/../../licenses/by/4.0/") is False
    assert is_canonical_cc0_license_url("https://creativecommons.org/publicdomain/zero/1.0/?foo=bar") is False

    # Valid CC0 with words containing 'nd'/'nc' substrings ('wind', 'silence', 'sound') MUST pass
    ok, _, _ = verify_wikimedia_cc0_license(
        {
            "LicenseShortName": {"value": "CC0"},
            "LicenseUrl": {"value": "http://creativecommons.org/publicdomain/zero/1.0/deed.en"},
            "UsageTerms": {"value": "Creative Commons Zero, Public Domain Dedication"},
            "AttributionRequired": {"value": "false"},
            "Copyrighted": {"value": "False"},
        },
        categories=["Category:Wind sounds", "Category:Silence recordings", "Category:CC-Zero"],
    )
    assert ok is True

    # Reject non-CC0, missing fields, conflicting categories, restrictions, and NonFree flags
    bad_cases = [
        ({"LicenseShortName": {"value": "CC BY 4.0"}, "LicenseUrl": {"value": "https://creativecommons.org/licenses/by/4.0/"}, "AttributionRequired": {"value": "true"}, "Copyrighted": {"value": "True"}}, []),
        ({"LicenseShortName": {"value": "CC BY-SA 4.0"}, "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0/"}, "AttributionRequired": {"value": "true"}, "Copyrighted": {"value": "True"}}, []),
        ({"LicenseShortName": {"value": "Public domain"}, "LicenseUrl": {"value": "https://creativecommons.org/publicdomain/mark/1.0/"}, "AttributionRequired": {"value": "false"}, "Copyrighted": {"value": "False"}}, []),
        ({"LicenseShortName": {"value": "CC0"}, "LicenseUrl": {"value": "https://creativecommons.org/publicdomain/zero/1.0/"}, "Copyrighted": {"value": "False"}}, []),  # missing AttributionRequired
        ({"LicenseShortName": {"value": "CC0"}, "LicenseUrl": {"value": "https://creativecommons.org/publicdomain/zero/1.0/"}, "AttributionRequired": {"value": "false"}}, []),  # missing Copyrighted
        ({"LicenseShortName": {"value": "CC0"}, "LicenseUrl": {"value": "https://creativecommons.org/publicdomain/zero/1.0/"}, "AttributionRequired": {"value": "false"}, "Copyrighted": {"value": "False"}, "NonFree": {"value": "true"}}, []),
        ({"LicenseShortName": {"value": "CC0"}, "LicenseUrl": {"value": "https://creativecommons.org/publicdomain/zero/1.0/"}, "AttributionRequired": {"value": "false"}, "Copyrighted": {"value": "False"}, "Restrictions": {"value": "trademarked"}}, []),
        ({"LicenseShortName": {"value": "CC0"}, "LicenseUrl": {"value": "https://creativecommons.org/publicdomain/zero/1.0/"}, "AttributionRequired": {"value": "false"}, "Copyrighted": {"value": "False"}}, ["Category:Deletion requests"]),
        ({"LicenseShortName": {"value": "CC0"}, "LicenseUrl": {"value": "https://creativecommons.org/publicdomain/zero/1.0/"}, "AttributionRequired": {"value": "false"}, "Copyrighted": {"value": "False"}}, ["Category:CC-BY-NC-4.0"]),
    ]
    for meta, cats in bad_cases:
        passed, _reason, _ = verify_wikimedia_cc0_license(meta, categories=cats)
        assert passed is False, f"Should have rejected license metadata: {meta} / {cats}"


def test_unlicensed_candidates_rejected_before_download(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_lic_rej")
    wav_bytes = _make_wav_bytes()
    bad_page = _wm_page(
        pageid=9101,
        filename="Ice_Crack_CCBY.wav",
        audio_bytes=wav_bytes,
        license_short="CC BY 4.0",
        license_url="https://creativecommons.org/licenses/by/4.0/",
        attribution_required="true",
        copyrighted="True",
    )
    downloads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal downloads
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": [bad_page]}})
        downloads += 1
        return httpx.Response(200, content=wav_bytes)

    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    res = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=provider).resolve_plan(
        [_ice_fracture_intention()]
    )
    assert res.items[0].status == "unresolved_no_match"
    assert res.items[0].discovery_attempted is True
    assert downloads == 0
    assert cat.load_catalog().assets == []


# ---------------------------------------------------------------------------
# 4. Provider SHA-1 Mismatch, Contextual/Material Mismatch, No Fabricated Tags
# ---------------------------------------------------------------------------


def test_provider_sha1_mismatch_rejected_and_cleaned(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_sha1")
    wav_bytes = _make_wav_bytes()
    bad_sha_page = _wm_page(
        pageid=9201,
        filename="Ice_Crack_Fracture.wav",
        audio_bytes=wav_bytes,
        override_sha1="a" * 40,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": [bad_sha_page]}})
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    res = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=provider).resolve_plan(
        [_ice_fracture_intention()]
    )
    assert res.items[0].status == "unresolved_no_match"
    assert cat.load_catalog().assets == []
    assert not list(cat.staging_dir.glob("discovery_*"))


def test_contextual_material_spoken_word_mismatch_and_no_fabricated_tags(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_ctx_rej")
    wav_bytes = _make_wav_bytes()
    # 1. Spoken-word pronunciation; 2. Wood breaking crack (material mismatch vs ice even with allow_sub=True!)
    pages = [
        _wm_page(
            pageid=9301,
            filename="LL-Q1860_(eng)-Ice_crack.wav",
            audio_bytes=wav_bytes,
            description="English pronunciation of ice crack",
            categories=["English pronunciation"],
            index=1,
        ),
        _wm_page(
            pageid=9302,
            filename="Wood_Timber_Breaking_Crack_Fracture.wav",
            audio_bytes=wav_bytes,
            description="Dry wooden timber snapping and fracturing.",
            categories=["Wood sounds"],
            index=2,
        ),
    ]
    downloads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal downloads
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": pages}})
        downloads += 1
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    # Even with allow_creative_substitution=True, auto-discovered wood MUST NOT match ice fracture!
    res = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=provider).resolve_plan(
        [_ice_fracture_intention(allow_sub=True)]
    )
    assert res.items[0].status == "unresolved_no_match"
    assert downloads == 0
    assert cat.load_catalog().assets == []

    # Verify factual metadata extraction never invents tags from intention
    from app.audio.discovery.wikimedia import parse_wikimedia_search_response
    parsed = parse_wikimedia_search_response({"query": {"pages": [pages[1]]}})[0]
    factual = extract_factual_candidate_metadata(parsed)
    assert "ice" not in factual["tags"]
    assert "polar" not in factual["tags"]
    assert "wood" in factual["tags"]


# ---------------------------------------------------------------------------
# 5. Corrupt, Silent, Oversized, Multi-Channel, and Malicious Protocol Media
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_kind", ["html", "corrupt", "silent", "multichannel", "oversized", "too_long", "malicious_m3u8"])
def test_bad_or_malicious_media_rejected_before_registration(tmp_path: Path, bad_kind: str) -> None:
    cat = AudioLibraryCatalog(tmp_path / f"lib_bad_{bad_kind}")
    if bad_kind == "html":
        payload = b"<html><body>Error</body></html>"
        ct = "text/html"
    elif bad_kind == "corrupt":
        payload = b"RIFF\x00\x00\x00\x00NOT_A_VALID_AUDIO_FILE"
        ct = "audio/wav"
    elif bad_kind == "silent":
        payload = _make_wav_bytes(duration_s=1.0, amp=0.0)
        ct = "audio/wav"
    elif bad_kind == "multichannel":
        payload = _make_wav_bytes(duration_s=0.6, channels=6)
        ct = "audio/wav"
    elif bad_kind == "oversized":
        payload = _make_wav_bytes(duration_s=2.0)  # > 100 KB custom budget cap
        ct = "audio/wav"
    elif bad_kind == "too_long":
        payload = _make_wav_bytes(duration_s=3.0)  # > 1.5s custom sfx max cap
        ct = "audio/wav"
    else:
        payload = (
            b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
            b"#EXTINF:1.0,\nhttp://127.0.0.1:9/evil.ts\n#EXT-X-ENDLIST\n"
        )
        ct = "audio/ogg"

    ext = "ogg" if bad_kind == "malicious_m3u8" else "wav"
    page = _wm_page(
        pageid=9401,
        filename=f"Ice_Crack_Fracture.{ext}",
        audio_bytes=payload,
        mime=ct if ct.startswith("audio/") else "audio/wav",
        duration=1.0,  # deliberately lie in provider metadata to verify local inspection catches actual duration!
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": [page]}})
        return httpx.Response(200, content=payload, headers={"content-type": ct})

    budget_overrides: dict[str, Any] = {}
    if bad_kind == "oversized":
        budget_overrides["max_file_size_bytes"] = 65_536
    if bad_kind == "too_long":
        budget_overrides["max_duration_seconds_sfx"] = 1.5

    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(**budget_overrides),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    res = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=provider).resolve_plan(
        [_ice_fracture_intention()]
    )
    assert res.items[0].status == "unresolved_no_match"
    assert cat.load_catalog().assets == []
    assert not list(cat.staging_dir.glob("discovery_*"))


# ---------------------------------------------------------------------------
# 6. SSRF, Unsafe URLs, Redirects, DNS Rebinding Protection & Untrusted Proxies
# ---------------------------------------------------------------------------


def test_ssrf_url_redirect_dns_rebinding_and_proxy_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. URL validation rules
    assert validate_https_url(WIKIMEDIA_API_URL, WIKIMEDIA_ALLOWED_HOSTS) == WIKIMEDIA_API_URL
    for bad_url in (
        "http://commons.wikimedia.org/w/api.php",
        "https://user:pass@commons.wikimedia.org/w/api.php",
        "https://commons.wikimedia.org:8443/w/api.php",
        "https://evil.example/file.wav",
        "https://127.0.0.1/file.wav",
        "https://commons.wikimedia.org\r\nX-Injected: 1",
    ):
        with pytest.raises(UnsafeDiscoveryUrlError):
            validate_https_url(bad_url, WIKIMEDIA_ALLOWED_HOSTS)

    # 2. Public IP checks (blocking loopback, RFC1918, link-local, CGNAT, IPv4-mapped IPv6)
    assert is_public_ip("198.35.26.96") is True
    assert is_public_ip("2620:0:863:ed1a::1") is True
    for non_public in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ):
        assert is_public_ip(non_public) is False, non_public

    # 3. DNS-rebinding-proof pinned IP connection in _PinnedPublicNetworkBackend
    backend = _PinnedPublicNetworkBackend(WIKIMEDIA_ALLOWED_HOSTS)
    # Non-public resolved IP blocked BEFORE super().connect_tcp
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]):
        with pytest.raises(UnsafeDiscoveryUrlError):
            backend.connect_tcp("commons.wikimedia.org", 443)

    # Valid public IP: getaddrinfo called ONCE and super().connect_tcp receives numeric IP literal!
    dns_calls = 0

    def _rebinding_dns(host: str, port: int, type: int = 0):
        nonlocal dns_calls
        dns_calls += 1
        if dns_calls == 1:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.35.26.96", 443))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    with patch("socket.getaddrinfo", side_effect=_rebinding_dns), patch(
        "httpcore.SyncBackend.connect_tcp", return_value=MagicMock()
    ) as mock_super_tcp:
        backend.connect_tcp("commons.wikimedia.org", 443, timeout=3.0)
        assert dns_calls == 1
        assert mock_super_tcp.call_args.kwargs["host"] == "198.35.26.96"

    # 4. Unsafe redirect target rejected AND untrusted proxy env ignored (trust_env=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        if "loop" in str(request.url):
            return httpx.Response(302, headers={"location": "https://commons.wikimedia.org/w/api.php?loop=1"})
        return httpx.Response(302, headers={"location": "https://evil.example/steal.wav"})

    session = DiscoverySessionTracker(budget=_fast_budget())
    with SafeDiscoveryHttpClient(
        provider_name=WIKIMEDIA_PROVIDER_NAME,
        allowed_hosts=WIKIMEDIA_ALLOWED_HOSTS,
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(redirect_handler),
        sleep_fn=lambda _s: None,
    ) as client:
        assert client._client._trust_env is False
        with pytest.raises(UnsafeDiscoveryUrlError):
            client.get_json(WIKIMEDIA_API_URL, session=session)
        with pytest.raises(UnsafeDiscoveryUrlError):
            client.get_json(f"{WIKIMEDIA_API_URL}?loop=1", session=session)


# ---------------------------------------------------------------------------
# 7. Catalog Concurrency (Threads + OS Processes), Deduplication & Cleanup
# ---------------------------------------------------------------------------


def test_catalog_concurrent_thread_and_process_registration_safety(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_conc")
    wav_bytes = _make_wav_bytes(duration_s=1.0, freq=420.0)
    expected_sha = hashlib.sha256(wav_bytes).hexdigest()

    # 4 threads racing on the EXACT same asset_id & bytes
    def _worker(idx: int) -> tuple[str, str]:
        src = tmp_path / f"src_t{idx}.wav"
        src.write_bytes(wav_bytes)
        try:
            a = cat.stage_and_register_file(
                src_file=src,
                asset_id="wm_sfx_race",
                name="Concurrent Race Sound",
                asset_type="sfx",
                license_info=AudioLicense(
                    acquisition_method="auto_discovery",
                    source_provider=WIKIMEDIA_PROVIDER_NAME,
                    original_asset_id="7777",
                    license_id="CC0-1.0",
                    commercial_use_allowed=True,
                    attribution_required=False,
                    verification_status="verified",
                ),
                strict_licensing=True,
                reject_silent=True,
            )
            return ("ok", a.id)
        except (DuplicateAssetIdError, DuplicateContentError, DuplicateProviderAssetError) as exc:
            return ("dup", type(exc).__name__)

    with ThreadPoolExecutor(max_workers=4) as ex:
        outcomes = list(ex.map(_worker, range(4)))

    assert sum(1 for st, _ in outcomes if st == "ok") == 1
    assert sum(1 for st, _ in outcomes if st == "dup") == 3
    winner = cat.get("wm_sfx_race")
    assert winner is not None
    # Winner's committed file MUST NOT have been deleted by duplicate losers!
    dest_file = cat.library_dir / winner.technical.path
    assert dest_file.is_file()
    assert compute_file_checksum(dest_file) == expected_sha

    # Independent OS processes racing via flock on distinct + colliding files
    wav2 = _make_wav_bytes(duration_s=0.9, freq=510.0)
    src_proc = tmp_path / "proc_race.wav"
    src_proc.write_bytes(wav2)
    helper_code = """
import sys
from pathlib import Path
from threading import Event
from app.audio.catalog import AudioLibraryCatalog
from app.audio.exceptions import DuplicateAssetIdError, DuplicateContentError, DuplicateProviderAssetError
from app.audio.types import AudioLicense

lib_dir = Path(sys.argv[1])
src = Path(sys.argv[2])
cat = AudioLibraryCatalog(lib_dir)
try:
    cat.stage_and_register_file(
        src_file=src,
        asset_id="wm_sfx_proc_race",
        name="Process Race Sound",
        asset_type="sfx",
        license_info=AudioLicense(
            acquisition_method="auto_discovery",
            source_provider="wikimedia_commons",
            original_asset_id="8888",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            attribution_required=False,
            verification_status="verified",
        ),
        strict_licensing=True,
        reject_silent=True,
    )
    print("OK")
except (DuplicateAssetIdError, DuplicateContentError, DuplicateProviderAssetError):
    print("DUP")
"""
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", helper_code, str(cat.library_dir), str(src_proc)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(3)
    ]
    proc_results = []
    for p in procs:
        out, err = p.communicate(timeout=30)
        assert p.returncode == 0, err
        proc_results.append(out.strip())
    assert proc_results.count("OK") == 1
    assert proc_results.count("DUP") == 2
    winner2 = cat.get("wm_sfx_proc_race")
    assert winner2 is not None
    assert (cat.library_dir / winner2.technical.path).is_file()
    assert compute_file_checksum(cat.library_dir / winner2.technical.path) == hashlib.sha256(wav2).hexdigest()


def test_catalog_registration_failure_cleans_new_dest_and_preserves_existing(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_fail_clean")
    wav1 = tmp_path / "w1.wav"
    wav1.write_bytes(_make_wav_bytes(freq=250.0))
    cat.stage_and_register_file(
        src_file=wav1,
        asset_id="existing_ok",
        name="Existing Sound",
        asset_type="sfx",
        license_info=AudioLicense(
            acquisition_method="manual",
            source_provider="local",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            attribution_required=False,
            verification_status="verified",
        ),
    )

    wav2 = tmp_path / "w2.wav"
    wav2.write_bytes(_make_wav_bytes(freq=490.0))
    with patch.object(cat, "_save_catalog", side_effect=AudioLibraryError("Disk full simulated")):
        with pytest.raises(AudioLibraryError):
            cat.stage_and_register_file(
                src_file=wav2,
                asset_id="failed_new",
                name="Failed Sound",
                asset_type="sfx",
                license_info=AudioLicense(
                    acquisition_method="auto_discovery",
                    source_provider=WIKIMEDIA_PROVIDER_NAME,
                    original_asset_id="9999",
                    license_id="CC0-1.0",
                    commercial_use_allowed=True,
                    attribution_required=False,
                    verification_status="verified",
                ),
                strict_licensing=True,
            )

    assert not (cat.library_dir / "sfx" / "failed_new.wav").exists()
    assert cat.get("failed_new") is None
    assert cat.get("existing_ok") is not None


def test_provider_id_and_sha256_deduplication_during_discovery(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_dedupe")
    wav_bytes = _make_wav_bytes(duration_s=1.2, freq=390.0)
    # Pre-register same bytes under different provider/id with mismatched tags so local pass misses first,
    # then discovery downloads and detects SHA-256 duplicate cleanly without creating duplicate catalog entry!
    src = tmp_path / "existing_bytes.wav"
    src.write_bytes(wav_bytes)
    cat.stage_and_register_file(
        src_file=src,
        asset_id="sfx_existing_dup",
        name="Unrelated Old Label",
        asset_type="sfx",
        tags=["unrelated"],
        license_info=AudioLicense(
            acquisition_method="manual",
            source_provider=WIKIMEDIA_PROVIDER_NAME,
            original_asset_id="5001",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            attribution_required=False,
            verification_status="verified",
        ),
    )
    pages = [
        _wm_page(pageid=5001, filename="Ice_Crack_Already_Reg.wav", audio_bytes=wav_bytes, index=1),
        _wm_page(pageid=5002, filename="Ice_Crack_Same_Bytes.wav", audio_bytes=wav_bytes, index=2),
    ]
    dl_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": pages}})
        dl_urls.append(str(request.url))
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    res = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=provider).resolve_plan(
        [_ice_fracture_intention()]
    )
    # pageid=5001 skipped pre-download; pageid=5002 deduplicated by SHA-256 -> catalog still has ONLY 1 asset!
    assert len(dl_urls) == 1 and "Same_Bytes" in dl_urls[0]
    assert len(cat.load_catalog().assets) == 1
    assert "SHA-256 deduplicated" in (res.items[0].discovery_note or "")


# ---------------------------------------------------------------------------
# 8. Rate Limits, Retry-After, Outages, Shared Job Budget & Context-Aware Cache
# ---------------------------------------------------------------------------


def test_rate_limit_retry_after_outage_and_negative_cache_context_awareness(tmp_path: Path) -> None:
    # A. Short Retry-After respected cleanly and succeeds on retry
    cat_rl = AudioLibraryCatalog(tmp_path / "lib_rl")
    wav_bytes = _make_wav_bytes(duration_s=1.2, freq=350.0)
    page = _wm_page(pageid=9501, filename="Ice_Crack_Fracture.wav", audio_bytes=wav_bytes)
    search_calls = 0
    slept: list[float] = []

    def rl_handler(request: httpx.Request) -> httpx.Response:
        nonlocal search_calls
        if request.url.host == "commons.wikimedia.org":
            search_calls += 1
            if search_calls == 1:
                return httpx.Response(429, headers={"retry-after": "1"})
            return httpx.Response(200, json={"query": {"pages": [page]}})
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    prov_rl = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(rl_handler),
        sleep_fn=lambda s: slept.append(s),
    )
    plan_rl = AudioResolver(catalog=cat_rl, auto_discovery_enabled=True, discovery_provider=prov_rl).resolve_plan(
        [_ice_fracture_intention()]
    )
    assert plan_rl.items[0].status == "resolved"
    assert 1.0 in slept

    # B. Provider outage degrades gracefully without failing or caching permanent miss
    cat_out = AudioLibraryCatalog(tmp_path / "lib_outage")

    def outage_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("Simulated provider outage")

    prov_out = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(outage_handler),
        sleep_fn=lambda _s: None,
    )
    plan_out = AudioResolver(catalog=cat_out, auto_discovery_enabled=True, discovery_provider=prov_out).resolve_plan(
        [_ice_fracture_intention()]
    )
    assert plan_out.items[0].status == "unresolved_no_match"
    assert plan_out.items[0].discovery_attempted is True
    assert any("[AudioDiscovery][provider_unavailable]" in w for w in plan_out.warnings)
    # Outage MUST NOT populate negative query cache!
    neg_path = cat_out.cache_dir / "discovery_negative_cache.json"
    assert not neg_path.exists()

    # C. Context-aware negative caching: rejection in pre-modern context does NOT block modern context!
    cat_ctx = AudioLibraryCatalog(tmp_path / "lib_ctx_cache")
    motor_wav = _make_wav_bytes(duration_s=2.0, freq=180.0)
    motor_page = _wm_page(
        pageid=9601,
        filename="Ocean_Waves_Motorboat.wav",
        audio_bytes=motor_wav,
        description="Ocean waves with distant motorboat engine hum.",
        categories=["Ocean waves", "Boats"],
    )
    api_hits = 0

    def ctx_handler(request: httpx.Request) -> httpx.Response:
        nonlocal api_hits
        if request.url.host == "commons.wikimedia.org":
            api_hits += 1
            return httpx.Response(200, json={"query": {"pages": [motor_page]}})
        return httpx.Response(200, content=motor_wav, headers={"content-type": "audio/wav"})

    prov_ctx = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(max_searches_per_intention=1),
        transport=httpx.MockTransport(ctx_handler),
        sleep_fn=lambda _s: None,
    )
    wave_intent = AudioIntention(
        intention_id="amb_ocean",
        asset_type="ambience",
        description="Ocean waves",
        identity_tags=["ocean", "waves"],
        events=["waves"],
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
    )
    # Historical 1915 context rejects motorboat & caches rejection ONLY for that context
    p_hist1 = AudioResolver(catalog=cat_ctx, auto_discovery_enabled=True, discovery_provider=prov_ctx).resolve_plan(
        [wave_intent], global_constraints=["1915", "no_modern_machinery"]
    )
    assert p_hist1.items[0].status == "unresolved_no_match"
    assert api_hits == 1
    # Repeating exact same historical context hits negative cache -> 0 new API calls!
    p_hist2 = AudioResolver(catalog=cat_ctx, auto_discovery_enabled=True, discovery_provider=prov_ctx).resolve_plan(
        [wave_intent], global_constraints=["1915", "no_modern_machinery"]
    )
    assert p_hist2.items[0].discovery_attempted is False
    assert api_hits == 1
    # Modern context (no 1915 constraint) busts context-specific cache and acquires cleanly!
    p_mod = AudioResolver(catalog=cat_ctx, auto_discovery_enabled=True, discovery_provider=prov_ctx).resolve_plan(
        [wave_intent], global_constraints=[]
    )
    assert p_mod.items[0].status == "resolved"
    assert p_mod.items[0].selected_asset_id == "wm_ambience_9601"
    assert api_hits == 2


def test_shared_job_download_budget_caps_total_downloads_across_intentions(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_budget")
    wav1 = _make_wav_bytes(duration_s=1.0, freq=260.0)
    wav2 = _make_wav_bytes(duration_s=1.0, freq=330.0)
    dl_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal dl_count
        if request.url.host == "commons.wikimedia.org":
            q = request.url.params.get("gsrsearch", "")
            if "ice" in q:
                return httpx.Response(200, json={"query": {"pages": [_wm_page(pageid=9701, filename="Ice_Crack_Fracture.wav", audio_bytes=wav1)]}})
            return httpx.Response(200, json={"query": {"pages": [_wm_page(pageid=9702, filename="Thunder_Boom_Crack.wav", audio_bytes=wav2, description="Distant thunder boom")]}})
        dl_count += 1
        return httpx.Response(200, content=(wav1 if "Ice" in str(request.url) else wav2), headers={"content-type": "audio/wav"})

    prov = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(max_downloads_per_video=1),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    thunder_intent = AudioIntention(
        intention_id="sfx_thunder",
        asset_type="sfx",
        description="Distant thunder boom",
        identity_tags=["thunder", "boom"],
        events=["thunder"],
        anchor=AudioTimingAnchor(kind="scene_start", scene_index=1),
        playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
    )
    plan = AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=prov).resolve_plan(
        [_ice_fracture_intention(), thunder_intent]
    )
    assert dl_count == 1
    assert plan.items[0].status == "resolved"
    assert plan.items[1].status == "unresolved_no_match"
    assert plan.items[1].discovery_attempted is False
    assert any("budget_exhausted" in w for w in plan.warnings)


# ---------------------------------------------------------------------------
# 9. Cancellation Propagation & Production-Shaped QueueWorker Lifecycle Tests
# ---------------------------------------------------------------------------


def test_cancellation_propagates_loudly_and_leaves_zero_partial_state(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_cancel")
    wav_bytes = _make_wav_bytes(duration_s=1.0, freq=300.0)
    page = _wm_page(pageid=9801, filename="Ice_Crack_Fracture.wav", audio_bytes=wav_bytes)
    calls = 0

    def cancel_mid_download() -> None:
        nonlocal calls
        calls += 1
        # Abort right when download starts / before commit!
        if calls >= 4:
            raise StepExecutionSupersededError("Lease revoked mid-discovery")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": [page]}})
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    prov = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(StepExecutionSupersededError):
        AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=prov).resolve_plan(
            [_ice_fracture_intention()],
            cancellation_check=cancel_mid_download,
        )
    assert cat.load_catalog().assets == []
    assert not list(cat.staging_dir.glob("discovery_*"))


def test_queue_worker_canonical_planner_uses_discovery_while_sync_http_stays_local_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production-shaped lifecycle verification:
    - Leased QueueWorker `generate_audio_plan_only` invokes discovery when enabled.
    - Non-leased direct call stays local-only (0 HTTP requests).
    - Expired lease aborts cleanly via `check_step_execution_active`.
    - Synchronous HTTP `update_step_content`, `rollback_step`, and `request_audio_regeneration`
      (`re_resolve` / `update_intentions`) NEVER invoke external discovery even when enabled.
    """
    db = _make_sqlite_db()
    cat = AudioLibraryCatalog(tmp_path / "lib_lifecycle")
    monkeypatch.setattr(app_settings, "audio_library_dir", str(cat.library_dir))
    monkeypatch.setattr(app_settings, "audio_auto_discovery_enabled", True)
    monkeypatch.setattr(app_settings, "audio_discovery_user_agent", TEST_UA)

    user = User(email=f"w_{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
    db.add(user)
    db.flush()
    channel = Channel(user_id=user.id, name="Worker Test", settings={"require_approval": False})
    db.add(channel)
    db.flush()
    video = Video(channel_id=channel.id, topic="Polar Ice", status="in_progress")
    db.add(video)
    db.flush()
    init_steps(db, video, steps=LEGACY_EIGHT_STEPS)
    db.flush()
    st_map = {s.name: s for s in video.steps}
    st_map["creative_direction"].status = "done"
    st_map["creative_direction"].output = {"creative_direction": {"tone": "Documentary"}}
    st_map["script"].status = "done"
    st_map["script"].output = {"script": {"narration": "Sea ice fractured beneath the hull."}}
    st_map["video_bible"].status = "done"
    st_map["video_bible"].output = {"video_bible": {"audio_direction": {"use_background_music": False, "music_cues": []}}}
    sb_step = st_map["storyboard"]
    sb_step.status = "done"
    sb_step.output = {
        "storyboard": {
            "scenes": [
                {
                    "index": 1,
                    "narration": "Sea ice fractured beneath the hull.",
                    "visual_beats": [
                        {
                            "id": "beat_1_1",
                            "order": 1,
                            "visual_description": "Cracking sea ice.",
                            "narration_text": "Sea ice fractured beneath the hull.",
                            "est_seconds": 4.0,
                            "motion": {"movement": "static", "intensity": "subtle"},
                        }
                    ],
                }
            ],
            "audio_intentions": [],
            "resolved_audio_plan": ResolvedAudioPlan(schema_version=1, items=[]).model_dump(mode="json"),
        },
        "meta": {},
    }
    record_revision(db, sb_step, sb_step.output)
    db.commit()

    wav_bytes = _make_wav_bytes(duration_s=1.2, freq=370.0)
    page = _wm_page(pageid=9901, filename="Polar_Sea_Ice_Crack_Fracture.wav", audio_bytes=wav_bytes)
    http_calls = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": [page]}})
        return httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})

    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.model = "mock-audio-planner"
    mock_llm.generate_structured.return_value = LLMResult(
        output=AudioPlanningLLMOutput(
            music_decision="omit_music",
            sound_design_decision="planned_cues",
            audio_intentions=[_ice_fracture_intention()],
        ),
        provider="mock",
        model="mock-audio-planner",
        input_tokens=100,
        output_tokens=60,
        latency_seconds=0.05,
    )

    prov = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=_fast_budget(),
        transport=httpx.MockTransport(mock_handler),
        sleep_fn=lambda _s: None,
    )

    # 1. Non-leased direct call to generate_audio_plan_only MUST NOT call external discovery!
    sb_step.status = "running"
    db.commit()
    out_unleased = generate_audio_plan_only(
        video=video,
        prev={"script": st_map["script"].output, "video_bible": st_map["video_bible"].output},
        step=sb_step,
        pending_request={"force_refresh": False},
        llm=mock_llm,
        audio_catalog=cat,
        discovery_provider=prov,
    )
    assert http_calls == 0
    assert out_unleased["storyboard"]["resolved_audio_plan"]["resolution_mode"] == "local_only"
    assert out_unleased["storyboard"]["resolved_audio_plan"]["items"][0]["status"] == "unresolved_no_match"

    # 2. Synchronous HTTP update_step_content, rollback_step, and request_audio_regeneration stay local-only!
    sb_step.status = "done"
    db.commit()
    with patch("app.audio.discovery.registry.get_configured_discovery_provider") as mock_reg:
        upd_sb = copy.deepcopy(sb_step.output["storyboard"])
        upd_sb["audio_intentions"] = [_ice_fracture_intention().model_dump(mode="json")]
        update_step_content(db, video, "storyboard", {"storyboard": upd_sb})
        rollback_step(db, video, "storyboard", 1)

        st_map["images"].status = "done"
        st_map["images"].output = {"images": []}
        st_map["voiceover"].status = "done"
        st_map["voiceover"].output = {"voiceover": {"total_duration_seconds": 4.0}}
        st_map["render"].status = "done"
        st_map["render"].output = {"render": {"file": "dummy.mp4"}}
        db.commit()
        with patch("app.steps.render.check_video_audio_remux_eligibility", return_value=MagicMock(eligible=True)):
            request_audio_regeneration(db, video, mode="re_resolve")
        mock_reg.assert_not_called()
        assert http_calls == 0

    # Cancel that queued render job so we can enqueue a leased storyboard audio-plan job
    for j in db.query(PipelineJob).all():
        j.status = "cancelled"
    db.commit()

    # 3. Leased QueueWorker job DOES authorize discovery and canonically resolves the new CC0 asset!
    job = enqueue_step_job(db, video.id, "storyboard", run_all=False)
    claimed = claim_next_job(db, worker_id="worker-3h2")
    assert claimed is not None
    claimed_job, lease_token = claimed
    db.refresh(sb_step)
    sb_step._job_id = claimed_job.id
    sb_step._lease_token = lease_token

    out_leased = generate_audio_plan_only(
        video=video,
        prev={"script": st_map["script"].output, "video_bible": st_map["video_bible"].output},
        step=sb_step,
        pending_request={"force_refresh": False},
        llm=mock_llm,
        audio_catalog=cat,
        discovery_provider=prov,
    )
    assert http_calls == 2
    rp = out_leased["storyboard"]["resolved_audio_plan"]
    assert rp["resolution_mode"] == "local_first_auto_discovery"
    assert rp["discovery_provider"] == WIKIMEDIA_PROVIDER_NAME
    assert rp["items"][0]["status"] == "resolved"
    assert rp["items"][0]["selected_asset_id"] == "wm_sfx_9901"

    # 4. Expired lease aborts cleanly via check_step_execution_active without calling external provider
    claimed_job.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
    db.commit()
    with pytest.raises(StepExecutionSupersededError):
        generate_audio_plan_only(
            video=video,
            prev={"script": st_map["script"].output, "video_bible": st_map["video_bible"].output},
            step=sb_step,
            pending_request={"force_refresh": True},
            llm=mock_llm,
            audio_catalog=cat,
            discovery_provider=prov,
        )


def test_initial_canonical_planner_registry_wiring_and_remix_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove `plan_and_resolve_audio_for_storyboard` resolves via `get_configured_discovery_provider`
    when leased background authorization + config are active, and that `mode='remix'` never calls discovery."""
    cat = AudioLibraryCatalog(tmp_path / "lib_init_wire")
    monkeypatch.setattr(app_settings, "audio_auto_discovery_enabled", True)
    monkeypatch.setattr(app_settings, "audio_discovery_provider", WIKIMEDIA_PROVIDER_NAME)
    monkeypatch.setattr(app_settings, "audio_discovery_user_agent", TEST_UA)
    monkeypatch.setattr(app_settings, "audio_discovery_min_request_interval_seconds", 0.5)

    wav_bytes = _make_wav_bytes(duration_s=1.1, freq=355.0)
    page = _wm_page(pageid=9910, filename="Polar_Sea_Ice_Crack_Fracture.wav", audio_bytes=wav_bytes)
    mock_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"query": {"pages": [page]}})
        if req.url.host == "commons.wikimedia.org"
        else httpx.Response(200, content=wav_bytes, headers={"content-type": "audio/wav"})
    )

    # Inject only the mock HTTP transport through registry factory while keeping full real factory checks active
    from app.audio.discovery import registry as disc_registry

    orig_factory = disc_registry.get_configured_discovery_provider

    def _patched_factory(*, allow_network_discovery: bool = False, cfg: Any = None, cache_dir: Path | None = None, transport: Any = None):
        return orig_factory(
            allow_network_discovery=allow_network_discovery,
            cfg=cfg,
            cache_dir=cache_dir,
            transport=mock_transport,
        )

    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.model = "mock-planner"
    mock_llm.generate_structured.return_value = LLMResult(
        output=AudioPlanningLLMOutput(
            music_decision="omit_music",
            sound_design_decision="planned_cues",
            audio_intentions=[_ice_fracture_intention()],
        ),
        provider="mock",
        model="mock-planner",
        input_tokens=80,
        output_tokens=50,
        latency_seconds=0.04,
    )

    scenes = [
        {
            "index": 1,
            "narration": "Sea ice fractured beneath the hull.",
            "visual_beats": [
                {
                    "id": "beat_1_1",
                    "order": 1,
                    "visual_description": "Cracking sea ice.",
                    "narration_text": "Sea ice fractured beneath the hull.",
                }
            ],
        }
    ]
    with patch("app.audio.ai_planner.get_configured_discovery_provider", side_effect=_patched_factory):
        res = plan_and_resolve_audio_for_storyboard(
            topic="Polar Ice",
            script_narration="Sea ice fractured beneath the hull.",
            scenes=scenes,
            video_bible_data={"audio_direction": {"use_background_music": False, "music_cues": []}},
            cancellation_check=lambda: None,
            llm=mock_llm,
            audio_catalog=cat,
            allow_auto_discovery=True,
        )
    assert res.resolved_plan.resolution_mode == "local_first_auto_discovery"
    assert res.resolved_plan.items[0].status == "resolved"
    assert res.resolved_plan.items[0].selected_asset_id == "wm_sfx_9910"

    # Verify `request_audio_regeneration(mode='remix')` never calls AudioResolver or discovery!
    db = _make_sqlite_db()
    user = User(email=f"r_{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
    db.add(user)
    db.flush()
    channel = Channel(user_id=user.id, name="Remix Test", settings={"require_approval": False})
    db.add(channel)
    db.flush()
    video = Video(channel_id=channel.id, topic="Polar Ice", status="in_progress")
    db.add(video)
    db.flush()
    init_steps(db, video, steps=LEGACY_EIGHT_STEPS)
    db.flush()
    sm = {s.name: s for s in video.steps}
    for nm in ("creative_direction", "script", "video_bible", "storyboard", "images", "voiceover", "render"):
        sm[nm].status = "done"
        sm[nm].output = {nm: {}}
    sm["storyboard"].output = {
        "storyboard": {
            "scenes": scenes,
            "audio_intentions": [_ice_fracture_intention().model_dump(mode="json")],
            "resolved_audio_plan": res.resolved_plan.model_dump(mode="json"),
        },
        "meta": {},
    }
    db.commit()
    with patch("app.steps.render.check_video_audio_remux_eligibility", return_value=MagicMock(eligible=True)), patch(
        "app.audio.resolver.AudioResolver.resolve_plan"
    ) as mock_resolve:
        request_audio_regeneration(db, video, mode="remix")
        mock_resolve.assert_not_called()


def test_programming_errors_and_catalog_corruption_are_not_swallowed(tmp_path: Path) -> None:
    cat = AudioLibraryCatalog(tmp_path / "lib_err_prop")

    class _BuggyProvider:
        provider_name = "buggy"

        def discover_and_register(self, intention, catalog, **_kwargs):
            raise TypeError("Simulated programming bug in provider")

    with pytest.raises(TypeError, match="Simulated programming bug"):
        AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=_BuggyProvider()).resolve_plan(
            [_ice_fracture_intention()]
        )

    class _CorruptCatalogProvider:
        provider_name = "corrupt"

        def discover_and_register(self, intention, catalog, **_kwargs):
            raise AudioLibraryError("Simulated catalog corruption")

    with pytest.raises(AudioLibraryError, match="Simulated catalog corruption"):
        AudioResolver(catalog=cat, auto_discovery_enabled=True, discovery_provider=_CorruptCatalogProvider()).resolve_plan(
            [_ice_fracture_intention()]
        )


def test_shared_job_deadline_and_cross_worker_pacing_cooldown(tmp_path: Path) -> None:
    # 1. SharedProviderRateState coordinates pacing & cooldown across independent instances (workers)
    state_file = tmp_path / "provider_state.json"
    w1 = SharedProviderRateState(state_file)
    w2 = SharedProviderRateState(state_file)

    now = 1_700_000_000.0
    ok1, wait1 = w1.reserve_request_slot(WIKIMEDIA_PROVIDER_NAME, min_interval_seconds=1.0, max_wait_seconds=5.0, now=now)
    ok2, wait2 = w2.reserve_request_slot(WIKIMEDIA_PROVIDER_NAME, min_interval_seconds=1.0, max_wait_seconds=5.0, now=now + 0.2)
    assert ok1 is True and wait1 == pytest.approx(0.0)
    assert ok2 is True and wait2 == pytest.approx(0.8, abs=0.02)

    w1.record_failure(WIKIMEDIA_PROVIDER_NAME, reason="HTTP 429", cooldown_seconds=120.0, force_cooldown=True, now=now)
    in_cd, rem_cd, reason = w2.check_cooldown(WIKIMEDIA_PROVIDER_NAME, now=now + 10.0)
    assert in_cd is True and rem_cd == pytest.approx(110.0, abs=0.5) and "429" in (reason or "")

    # 2. Expired shared job deadline stops discovery cleanly before making any HTTP call
    cat = AudioLibraryCatalog(tmp_path / "lib_deadline")
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"query": {"pages": []}})

    budget = _fast_budget(max_total_seconds_per_job=5.0)
    prov = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA,
        budget=budget,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    expired_session = DiscoverySessionTracker(budget=budget, started_monotonic=time.monotonic() - 10.0)
    attempt = prov.discover_and_register(_ice_fracture_intention(), cat, session=expired_session)
    assert attempt.status == "budget_exhausted"
    assert attempt.provider_request_made is False
    assert calls == 0


@pytest.mark.parametrize("supplied_sha1", [None, "", "z" * 31, 123, "a" * 41])
def test_malformed_supplied_sha1_is_rejected_before_download(tmp_path, supplied_sha1):
    page = _wm_page(pageid=9450, filename="Ice_Crack_Fracture.wav", audio_bytes=b"")
    page["imageinfo"][0]["sha1"] = supplied_sha1

    def handler(request):
        assert request.url.host == "commons.wikimedia.org"
        return httpx.Response(200, json={"query": {"pages": [page]}})

    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA, budget=_fast_budget(max_searches_per_intention=1),
        transport=httpx.MockTransport(handler),
    )
    result = provider.discover_and_register(_ice_fracture_intention(), AudioLibraryCatalog(tmp_path))
    assert result.status == "candidates_rejected"
    assert result.downloads_attempted == 0
    assert result.rejection_reasons == ["pageid=9450: malformed Wikimedia SHA-1."]


def test_discovery_rejects_nested_local_playlist_at_probe(tmp_path):
    unrelated = tmp_path / "unrelated.wav"
    unrelated.write_bytes(_make_wav_bytes(duration_s=1.0))
    nested = tmp_path / "nested.ffconcat"
    nested.write_text(f"ffconcat version 1.0\nfile '{unrelated}'\n")
    payload = f"ffconcat version 1.0\nfile '{nested}'\n".encode()
    page = _wm_page(pageid=9451, filename="Ice_Crack_Fracture.wav", audio_bytes=payload)

    def handler(request):
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"query": {"pages": [page]}})
        return httpx.Response(200, content=payload, headers={"content-type": "audio/wav"})

    catalog = AudioLibraryCatalog(tmp_path / "library")
    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=TEST_UA, budget=_fast_budget(max_searches_per_intention=1),
        transport=httpx.MockTransport(handler),
    )
    with patch("app.audio.catalog.measure_stereo_audio") as decode:
        result = provider.discover_and_register(_ice_fracture_intention(), catalog)
    decode.assert_not_called()
    assert result.status == "candidates_rejected"
    assert "not on whitelist" in result.rejection_reasons[0]
    assert catalog.load_catalog().assets == []
    assert list(catalog.staging_dir.iterdir()) == []


def test_dns_deadline_discards_late_resolution():
    release = Event()
    started = Event()

    def slow_dns(*args, **kwargs):
        started.set()
        release.wait(2)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.35.26.96", 443))]

    token = _REQUEST_DEADLINE.set(time.monotonic() + 0.1)
    try:
        with patch("socket.getaddrinfo", side_effect=slow_dns), patch(
            "httpcore.SyncBackend.connect_tcp"
        ) as connect, pytest.raises(DiscoveryBudgetExceededError):
            _PinnedPublicNetworkBackend(WIKIMEDIA_ALLOWED_HOSTS).connect_tcp(
                "commons.wikimedia.org", 443, timeout=2,
            )
        assert started.is_set()
        connect.assert_not_called()
    finally:
        release.set()
        _REQUEST_DEADLINE.reset(token)


def test_socket_reads_share_absolute_deadline():
    socket_stream = MagicMock()
    stream = _DeadlineStream(socket_stream)
    token = _REQUEST_DEADLINE.set(105)
    try:
        with patch("app.audio.discovery.http_client.time.monotonic", side_effect=[100, 104, 105]):
            stream.read(1024, 10)
            stream.read(1024, 10)
            with pytest.raises(DiscoveryBudgetExceededError):
                stream.read(1024, 10)
    finally:
        _REQUEST_DEADLINE.reset(token)
    assert [call.args for call in socket_stream.read.call_args_list] == [(1024, 5), (1024, 1)]


def test_inspection_steps_share_absolute_deadline(tmp_path, monkeypatch):
    import app.audio.inspector as inspector
    from app.audio.inspector import _run_media

    path = tmp_path / "input.wav"
    path.touch()
    command = ["ffprobe", "-protocol_whitelist", "file", str(path)]
    ticks = iter([100, 104, 105])
    monkeypatch.setattr(inspector, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with patch("app.audio.inspector.subprocess.run") as run:
        for _ in range(2):
            _run_media(command, path, isolated_input=True, deadline_monotonic=105, timeout=30)
        with pytest.raises(subprocess.TimeoutExpired):
            _run_media(command, path, isolated_input=True, deadline_monotonic=105, timeout=30)
    assert [call.kwargs["timeout"] for call in run.call_args_list] == pytest.approx([5, 1], abs=0.01)
    assert all(call.args[0][-1] == "fd:" for call in run.call_args_list)
