"""Comprehensive unit and integration tests for the self-expanding audio library foundation.

Covers:
- Environment configuration parsing and defaults.
- Audio inspector with synthetic audio, caching, and error handling.
- Path traversal, symlink escape, and format validation.
- Technical metadata bounds and loop point validation.
- Licensing completeness and commercial production eligibility.
- Catalog atomic persistence, file locking, and concurrency.
- Duplicate detection by asset ID, checksum, and provider identity.
- Stage-and-register atomic lifecycle and cleanup.
- Search and semantic tagging.
- Preservation of narration-only pipeline functionality.
"""

from __future__ import annotations

import math
import os
import struct
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.audio import (
    AssetNotFoundError,
    AudioAsset,
    AudioCatalog,
    AudioInspector,
    AudioLibraryCatalog,
    AudioLibraryError,
    AudioLicense,
    AudioLoopPoints,
    AudioLoudness,
    AudioSearchResult,
    AudioTechnicalMetadata,
    AudioTimeRegion,
    AudioValidationError,
    AudioValidator,
    CorruptedAudioError,
    DuplicateAssetIdError,
    DuplicateContentError,
    DuplicateProviderAssetError,
    UnsafePathError,
    compute_file_checksum,
)
from app.config import Settings


def create_synthetic_wav(
    file_path: Path,
    duration_seconds: float = 1.0,
    sample_rate: int = 44100,
    channels: int = 1,
    frequency: float = 440.0,
) -> Path:
    """Generates a valid PCM 16-bit sine wave audio file for test fixtures."""
    file_path.parent.mkdir(parents=True, exist_ok=True)
    num_frames = int(duration_seconds * sample_rate)
    with wave.open(str(file_path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # 16-bit PCM
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(num_frames):
            val = int(32767.0 * 0.5 * math.sin(2.0 * math.pi * frequency * (i / sample_rate)))
            packed = struct.pack("<h", val)
            if channels == 1:
                frames.extend(packed)
            else:
                frames.extend(packed * channels)
        wf.writeframes(frames)
    return file_path


# -----------------------------------------------------------------------------
# 1. Environment Configuration Tests
# -----------------------------------------------------------------------------

def test_env_audio_auto_discovery_defaults():
    s = Settings()
    assert s.audio_auto_discovery_enabled is False
    assert s.resolved_audio_library_dir.is_absolute()
    assert "audio_library" in str(s.resolved_audio_library_dir)


def test_env_audio_auto_discovery_explicit_values(monkeypatch):
    monkeypatch.setenv("AUDIO_AUTO_DISCOVERY_ENABLED", "true")
    monkeypatch.setenv("AUDIO_LIBRARY_DIR", "/tmp/custom_audio_lib")
    s = Settings()
    assert s.audio_auto_discovery_enabled is True
    assert s.resolved_audio_library_dir == Path("/tmp/custom_audio_lib").resolve()

    monkeypatch.setenv("AUDIO_AUTO_DISCOVERY_ENABLED", "false")
    s2 = Settings()
    assert s2.audio_auto_discovery_enabled is False


# -----------------------------------------------------------------------------
# 2. Audio Inspector Tests
# -----------------------------------------------------------------------------

def test_audio_inspector_synthetic_wav(tmp_path):
    wav_path = tmp_path / "test_tone.wav"
    create_synthetic_wav(wav_path, duration_seconds=1.5, sample_rate=44100, channels=2, frequency=520.0)

    cache_file = tmp_path / ".cache" / "probe_cache.json"
    inspector = AudioInspector(cache_file=cache_file)
    meta = inspector.inspect_file(wav_path, relative_to=tmp_path, measure_loudness=True)

    assert meta.duration_seconds == pytest.approx(1.5, rel=1e-2)
    assert meta.sample_rate == 44100
    assert meta.channels == 2
    assert meta.format == "wav"
    assert meta.file_size_bytes == wav_path.stat().st_size
    assert meta.checksum == compute_file_checksum(wav_path)
    assert meta.path == "test_tone.wav"
    assert meta.loudness is not None
    assert meta.loudness.integrated_lufs is not None
    assert meta.loudness.true_peak_dbtp is not None

    # Verify cache was written
    assert cache_file.exists()

    # Second inspection should hit cache
    meta_cached = inspector.inspect_file(wav_path, relative_to=tmp_path, use_cache=True)
    assert meta_cached.checksum == meta.checksum
    assert meta_cached.duration_seconds == meta.duration_seconds


def test_audio_inspector_corrupted_and_missing(tmp_path):
    inspector = AudioInspector()

    # Missing file
    with pytest.raises(CorruptedAudioError, match="does not exist"):
        inspector.inspect_file(tmp_path / "non_existent.wav")

    # Empty file
    empty_file = tmp_path / "empty.wav"
    empty_file.touch()
    with pytest.raises(CorruptedAudioError, match="empty"):
        inspector.inspect_file(empty_file)

    # Garbage file
    corrupt_file = tmp_path / "corrupt.wav"
    corrupt_file.write_bytes(b"NOT_A_VALID_AUDIO_HEADER_XYZ")
    with pytest.raises(CorruptedAudioError):
        inspector.inspect_file(corrupt_file)


# -----------------------------------------------------------------------------
# 3. Audio Validator & Security Tests
# -----------------------------------------------------------------------------

def test_audio_validator_safe_paths(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    lib_dir.mkdir()
    validator = AudioValidator(lib_dir)

    # Valid relative path
    valid_path = validator.verify_safe_path("music/song.wav")
    assert valid_path == (lib_dir / "music/song.wav").resolve()

    # Absolute path
    with pytest.raises(UnsafePathError, match="must be relative"):
        validator.verify_safe_path("/etc/passwd")

    # Traversal escape with '..'
    with pytest.raises(UnsafePathError, match="Path traversal"):
        validator.verify_safe_path("../outside.wav")

    with pytest.raises(UnsafePathError, match="Path traversal"):
        validator.verify_safe_path("music/../../outside.wav")


def test_audio_validator_symlink_escape(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    outside_dir = tmp_path / "outside"
    lib_dir.mkdir()
    outside_dir.mkdir()

    secret_file = outside_dir / "secret.wav"
    create_synthetic_wav(secret_file, duration_seconds=0.5)

    # Create symlink pointing outside library dir
    symlink_file = lib_dir / "escaped.wav"
    symlink_file.symlink_to(secret_file)

    validator = AudioValidator(lib_dir)
    with pytest.raises(UnsafePathError, match="Path escape detected"):
        validator.verify_safe_path("escaped.wav")


def test_audio_validator_technical_and_loop_bounds(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    lib_dir.mkdir()
    wav_path = lib_dir / "test.wav"
    create_synthetic_wav(wav_path, duration_seconds=2.0)
    checksum = compute_file_checksum(wav_path)
    file_size = wav_path.stat().st_size

    validator = AudioValidator(lib_dir)

    # Valid asset
    asset = AudioAsset(
        id="test_track_01",
        name="Test Track",
        asset_type="music",
        tags=["cinematic", "drone"],
        technical=AudioTechnicalMetadata(
            path="test.wav",
            format="wav",
            duration_seconds=2.0,
            sample_rate=44100,
            channels=1,
            file_size_bytes=file_size,
            checksum=checksum,
            loop_suitable=True,
            loop_points=AudioLoopPoints(start_sec=0.2, end_sec=1.8),
        ),
        license=AudioLicense(
            source_provider="freepd",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            verification_status="verified",
        ),
    )
    res = validator.validate_asset(asset)
    assert res.is_valid is True
    assert res.is_eligible_for_production is True
    assert len(res.errors) == 0

    # Invalid loop points (end <= start)
    asset_bad_loop = asset.model_copy(deep=True)
    asset_bad_loop.technical.loop_points = AudioLoopPoints(start_sec=1.5, end_sec=1.0)
    res_bad_loop = validator.validate_asset(asset_bad_loop)
    assert res_bad_loop.is_valid is False
    assert any("strictly greater" in err for err in res_bad_loop.errors)

    # Invalid loop points (end > duration)
    asset_bad_loop2 = asset.model_copy(deep=True)
    asset_bad_loop2.technical.loop_points = AudioLoopPoints(start_sec=0.0, end_sec=5.0)
    res_bad_loop2 = validator.validate_asset(asset_bad_loop2)
    assert res_bad_loop2.is_valid is False
    assert any("exceeds duration" in err for err in res_bad_loop2.errors)


def test_audio_validator_licensing_and_production_eligibility(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    lib_dir.mkdir()
    wav_path = lib_dir / "sfx.wav"
    create_synthetic_wav(wav_path, duration_seconds=1.0)
    checksum = compute_file_checksum(wav_path)
    size = wav_path.stat().st_size
    validator = AudioValidator(lib_dir)

    # Missing license_id
    asset_missing_lic = AudioAsset(
        id="sfx_01",
        name="SFX One",
        asset_type="sfx",
        technical=AudioTechnicalMetadata(
            path="sfx.wav",
            format="wav",
            duration_seconds=1.0,
            sample_rate=44100,
            channels=1,
            file_size_bytes=size,
            checksum=checksum,
        ),
        license=AudioLicense(
            source_provider="custom",
            license_id="unknown",
            commercial_use_allowed=True,
            verification_status="verified",
        ),
    )
    res = validator.validate_asset(asset_missing_lic)
    assert res.is_valid is False
    assert any("Invalid or missing license_id" in err for err in res.errors)

    # Commercial use false -> valid metadata but NOT eligible for automatic production selection
    asset_non_commercial = asset_missing_lic.model_copy(deep=True)
    asset_non_commercial.license.license_id = "CC-BY-NC-4.0"
    asset_non_commercial.license.commercial_use_allowed = False
    asset_non_commercial.license.verification_status = "verified"
    res_nc = validator.validate_asset(asset_non_commercial)
    assert res_nc.is_valid is True
    assert res_nc.is_eligible_for_production is False
    assert asset_non_commercial.is_eligible_for_production is False

    # Unverified license status -> not eligible
    asset_unverified = asset_missing_lic.model_copy(deep=True)
    asset_unverified.license.license_id = "CC0-1.0"
    asset_unverified.license.commercial_use_allowed = True
    asset_unverified.license.verification_status = "unverified"
    res_unv = validator.validate_asset(asset_unverified)
    assert res_unv.is_valid is True
    assert res_unv.is_eligible_for_production is False
    assert asset_unverified.is_eligible_for_production is False


# -----------------------------------------------------------------------------
# 4. Catalog Persistence, Registration & Duplicates Tests
# -----------------------------------------------------------------------------

def test_empty_catalog_loads_cleanly(tmp_path):
    catalog_mgr = AudioLibraryCatalog(library_dir=tmp_path / "empty_lib")
    cat = catalog_mgr.load_catalog()
    assert cat.version == 1
    assert cat.assets == []
    assert catalog_mgr.get("non_existent") is None
    assert catalog_mgr.search() == []


def test_catalog_register_and_lookup(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)

    wav_path = lib_dir / "music/dark_ambient_01.wav"
    create_synthetic_wav(wav_path, duration_seconds=2.0)
    meta = cat_mgr.inspector.inspect_file(wav_path, relative_to=lib_dir)

    asset = AudioAsset(
        id="music_dark_ambient_01",
        name="Dark Ambient Pad",
        asset_type="music",
        description="Low resonant drone for historical tension",
        tags=["drone", "dark", "historical"],
        moods=["tense", "mysterious"],
        energy="low",
        environments=["interior", "submerged"],
        events=["ominous_calm"],
        technical=meta,
        license=AudioLicense(
            acquisition_method="manual",
            source_provider="freepd",
            original_asset_id="fpd_dark_01",
            source_url="https://freepd.com/test",
            creator="Test Composer",
            license_id="CC0-1.0",
            commercial_use_allowed=True,
            attribution_required=False,
            verification_status="verified",
        ),
    )

    reg = cat_mgr.register_asset(asset)
    assert reg.id == "music_dark_ambient_01"

    # Lookup by ID
    found = cat_mgr.get("music_dark_ambient_01")
    assert found is not None
    assert found.name == "Dark Ambient Pad"

    # Lookup by checksum
    found_checksum = cat_mgr.find_by_checksum(meta.checksum)
    assert found_checksum is not None
    assert found_checksum.id == "music_dark_ambient_01"

    # Lookup by provider asset ID
    found_prov = cat_mgr.find_by_provider_asset("freepd", "fpd_dark_01")
    assert found_prov is not None
    assert found_prov.id == "music_dark_ambient_01"


def test_duplicate_rejection(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)

    wav1 = lib_dir / "music/track1.wav"
    create_synthetic_wav(wav1, duration_seconds=1.0, frequency=440.0)
    meta1 = cat_mgr.inspector.inspect_file(wav1, relative_to=lib_dir)

    asset1 = AudioAsset(
        id="track_01",
        name="Track One",
        asset_type="music",
        technical=meta1,
        license=AudioLicense(
            source_provider="sonniss",
            original_asset_id="sonniss_100",
            license_id="Sonniss-GDC",
        ),
    )
    cat_mgr.register_asset(asset1)

    # 1. Duplicate Asset ID
    wav2 = lib_dir / "music/track2.wav"
    create_synthetic_wav(wav2, duration_seconds=1.2, frequency=660.0)
    meta2 = cat_mgr.inspector.inspect_file(wav2, relative_to=lib_dir)

    asset_dup_id = AudioAsset(
        id="track_01",  # duplicate ID
        name="Track One Duplicate",
        asset_type="music",
        technical=meta2,
        license=AudioLicense(
            source_provider="sonniss",
            original_asset_id="sonniss_101",
            license_id="Sonniss-GDC",
        ),
    )
    with pytest.raises(DuplicateAssetIdError, match="already exists"):
        cat_mgr.register_asset(asset_dup_id)

    # 2. Duplicate Content Checksum
    asset_dup_content = AudioAsset(
        id="track_02",
        name="Track Two Same Audio",
        asset_type="music",
        technical=meta1,  # same audio content / checksum
        license=AudioLicense(
            source_provider="sonniss",
            original_asset_id="sonniss_102",
            license_id="Sonniss-GDC",
        ),
    )
    with pytest.raises(DuplicateContentError, match="already registered") as exc_info:
        cat_mgr.register_asset(asset_dup_content)
    assert exc_info.value.existing_asset_id == "track_01"

    # 3. Duplicate Provider Asset ID
    asset_dup_prov = AudioAsset(
        id="track_03",
        name="Track Three",
        asset_type="music",
        technical=meta2,
        license=AudioLicense(
            source_provider="sonniss",
            original_asset_id="sonniss_100",  # duplicate provider ID
            license_id="Sonniss-GDC",
        ),
    )
    with pytest.raises(DuplicateProviderAssetError, match="already registered") as exc_info2:
        cat_mgr.register_asset(asset_dup_prov)
    assert exc_info2.value.existing_asset_id == "track_01"


def test_stage_and_register_atomic_workflow(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)

    raw_file = tmp_path / "raw_download.wav"
    create_synthetic_wav(raw_file, duration_seconds=1.8, frequency=330.0)

    asset = cat_mgr.stage_and_register_file(
        src_file=raw_file,
        asset_id="amb_harbor_fog",
        name="Harbor Fog Ambience",
        asset_type="ambience",
        description="Gentle water lapping against wooden piers with distant foghorn",
        tags=["water", "fog", "harbor", "maritime"],
        moods=["somber", "calm"],
        energy="low",
        environments=["harbor", "coastal", "docks"],
        license_info=AudioLicense(
            acquisition_method="manual",
            source_provider="sonniss",
            original_asset_id="gdc_harbor_09",
            license_id="Sonniss-GDC",
            commercial_use_allowed=True,
            verification_status="verified",
        ),
    )

    assert asset.id == "amb_harbor_fog"
    dest_path = lib_dir / "ambience/amb_harbor_fog.wav"
    assert dest_path.exists()
    assert not (lib_dir / ".staging").iterdir().__next__().exists() if (lib_dir / ".staging").exists() and any((lib_dir / ".staging").iterdir()) else True

    # Attempting to stage identical file again triggers DuplicateContentError and cleans up
    with pytest.raises(DuplicateContentError):
        cat_mgr.stage_and_register_file(
            src_file=raw_file,
            asset_id="amb_harbor_fog_copy",
            name="Harbor Fog Ambience Copy",
            asset_type="ambience",
            license_info=AudioLicense(
                source_provider="sonniss",
                original_asset_id="gdc_harbor_10",
                license_id="Sonniss-GDC",
            ),
        )


def test_search_filtering(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)

    # Register 3 assets
    for i, (aid, atype, tags, moods, envs, lic_status) in enumerate([
        ("track_mystery", "music", ["mystery", "investigation"], ["curious"], ["study"], "verified"),
        ("sfx_explosion", "sfx", ["impact", "heavy"], ["tense"], ["industrial"], "verified"),
        ("amb_rain", "ambience", ["weather", "rain"], ["melancholy"], ["city"], "unverified"),
    ]):
        w = lib_dir / f"{atype}/{aid}.wav"
        create_synthetic_wav(w, duration_seconds=1.0 + i * 0.5, frequency=300.0 + i * 100.0)
        meta = cat_mgr.inspector.inspect_file(w, relative_to=lib_dir)
        cat_mgr.register_asset(
            AudioAsset(
                id=aid,
                name=aid.replace("_", " ").title(),
                asset_type=atype,
                tags=tags,
                moods=moods,
                environments=envs,
                technical=meta,
                license=AudioLicense(
                    source_provider="freepd",
                    license_id="CC0-1.0",
                    verification_status=lic_status,
                ),
            )
        )

    # Search by query token
    res_q = cat_mgr.search(query="mystery", eligible_only=True)
    assert len(res_q) == 1
    assert res_q[0].id == "track_mystery"

    # Search by asset_type
    res_sfx = cat_mgr.search(asset_type="sfx", eligible_only=True)
    assert len(res_sfx) == 1
    assert res_sfx[0].id == "sfx_explosion"

    # Search unverified asset: excluded when eligible_only=True, found when eligible_only=False
    res_amb_elig = cat_mgr.search(asset_type="ambience", eligible_only=True)
    assert len(res_amb_elig) == 0

    res_amb_all = cat_mgr.search(asset_type="ambience", eligible_only=False)
    assert len(res_amb_all) == 1
    assert res_amb_all[0].id == "amb_rain"


def test_update_asset_metadata(tmp_path):
    lib_dir = tmp_path / "audio_lib"
    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)

    w = lib_dir / "music/m1.wav"
    create_synthetic_wav(w, duration_seconds=3.0)
    meta = cat_mgr.inspector.inspect_file(w, relative_to=lib_dir)

    asset = AudioAsset(
        id="music_track_upd",
        name="Original Name",
        asset_type="music",
        tags=["initial"],
        technical=meta,
        license=AudioLicense(
            source_provider="freepd",
            license_id="CC0-1.0",
        ),
    )
    cat_mgr.register_asset(asset)

    # Update metadata
    updated = cat_mgr.update_asset_metadata(
        asset_id="music_track_upd",
        name="Updated Name",
        tags=["initial", "orchestral", "tense"],
        loop_suitable=True,
        loop_points=AudioLoopPoints(start_sec=0.5, end_sec=2.5),
    )

    assert updated.name == "Updated Name"
    assert "orchestral" in updated.tags
    assert updated.technical.loop_suitable is True
    assert updated.technical.loop_points.start_sec == 0.5

    # Reload and verify persistence
    reloaded = cat_mgr.get("music_track_upd")
    assert reloaded.name == "Updated Name"
    assert reloaded.technical.loop_points.end_sec == 2.5


def test_concurrent_catalog_registration(tmp_path):
    """Verifies that multiple concurrent registrations do not corrupt the catalog file."""
    lib_dir = tmp_path / "audio_lib"
    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)

    num_workers = 8

    def register_worker(index: int):
        w = lib_dir / f"sfx/sfx_worker_{index}.wav"
        create_synthetic_wav(w, duration_seconds=0.5 + index * 0.1, frequency=200.0 + index * 50.0)
        meta = cat_mgr.inspector.inspect_file(w, relative_to=lib_dir, measure_loudness=False)
        asset = AudioAsset(
            id=f"sfx_worker_{index}",
            name=f"Worker SFX {index}",
            asset_type="sfx",
            tags=[f"tag_{index}"],
            technical=meta,
            license=AudioLicense(
                source_provider="custom",
                license_id="CC0-1.0",
                original_asset_id=f"worker_orig_{index}",
            ),
        )
        cat_mgr.register_asset(asset)
        return index

    with ThreadPoolExecutor(max_workers=num_workers) as executor:
        results = list(executor.map(register_worker, range(num_workers)))

    assert len(results) == num_workers
    cat = cat_mgr.load_catalog()
    assert len(cat.assets) == num_workers
    asset_ids = {a.id for a in cat.assets}
    assert asset_ids == {f"sfx_worker_{i}" for i in range(num_workers)}


def test_symlink_internal_allowed(tmp_path):
    """Verifies that symlinks within the library root are permitted, while external symlinks fail."""
    lib_dir = tmp_path / "audio_lib"
    lib_dir.mkdir()
    target_wav = lib_dir / "music/original.wav"
    create_synthetic_wav(target_wav, duration_seconds=1.0)

    symlink_internal = lib_dir / "music/alias.wav"
    symlink_internal.symlink_to(target_wav)

    validator = AudioValidator(lib_dir)
    resolved = validator.verify_safe_path("music/alias.wav")
    assert resolved == target_wav.resolve()


def test_tamper_detection_checksum_and_size(tmp_path):
    """Verifies that disk file modifications trigger validation errors."""
    lib_dir = tmp_path / "audio_lib"
    lib_dir.mkdir()
    wav_path = lib_dir / "sfx/click.wav"
    create_synthetic_wav(wav_path, duration_seconds=0.5)

    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)
    meta = cat_mgr.inspector.inspect_file(wav_path, relative_to=lib_dir, measure_loudness=False)
    asset = AudioAsset(
        id="sfx_click",
        name="Click",
        asset_type="sfx",
        technical=meta,
        license=AudioLicense(source_provider="custom", license_id="CC0-1.0"),
    )

    validator = AudioValidator(lib_dir)
    res_before = validator.validate_asset(asset, check_file_on_disk=True)
    assert res_before.is_valid is True

    # Tamper with file size and contents
    wav_path.write_bytes(wav_path.read_bytes() + b"\x00\x00\x00\x00")
    res_after = validator.validate_asset(asset, check_file_on_disk=True)
    assert res_after.is_valid is False
    assert any("File size mismatch" in e for e in res_after.errors)
    assert any("Checksum mismatch" in e for e in res_after.errors)


def test_corrupted_catalog_file_raises_error(tmp_path):
    """Verifies that malformed JSON in catalog.json raises AudioLibraryError."""
    lib_dir = tmp_path / "audio_lib"
    lib_dir.mkdir()
    cat_file = lib_dir / "catalog.json"
    cat_file.write_text("NOT_VALID_JSON{", encoding="utf-8")

    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)
    with pytest.raises(AudioLibraryError, match="Failed to load audio catalog"):
        cat_mgr.load_catalog()


def test_narration_video_pipeline_independence():
    """Verifies that continuous narration script collection and scene timings remain unaffected by audio library state."""
    from app.voiceover.continuous import collect_narration_script, estimate_scene_timings

    scenes = [
        {"index": 1, "narration": "In nineteen nineteen, a massive storage tank burst in Boston."},
        {"index": 2, "narration": "A two-million-gallon wave of thick molasses flooded the streets."},
    ]
    script, scene_map = collect_narration_script(scenes)
    assert "In nineteen nineteen" in script
    assert "two-million-gallon wave" in script
    assert len(scene_map) == 2

    timings = estimate_scene_timings(scenes, total_duration=10.0)
    assert len(timings) == 2
    assert timings[0]["timing_type"] == "estimated"
    assert timings[0]["duration_seconds"] > 0.0
    assert timings[1]["duration_seconds"] > 0.0


# -----------------------------------------------------------------------------
# 5. Phase 3B.2.1 Regression Tests: Provenance, Quality & Search Relevance
# -----------------------------------------------------------------------------

def test_license_eligibility_token_boundaries_and_copyleft_exclusion(tmp_path):
    """Verifies strict token-boundary license gating without false substring blocks."""
    lib_dir = tmp_path / "audio_lib"
    wav_path = lib_dir / "music/sample.wav"
    create_synthetic_wav(wav_path, duration_seconds=1.0)
    meta = AudioInspector().inspect_file(wav_path, relative_to=lib_dir, measure_loudness=False)

    def make_asset(lic_id: str, commercial: bool = True, attr: bool = False, status: str = "verified") -> AudioAsset:
        return AudioAsset(
            id="test_lic_asset",
            name="Sample Track",
            asset_type="music",
            technical=meta,
            license=AudioLicense(
                source_provider="wikimedia_commons",
                license_id=lic_id,
                commercial_use_allowed=commercial,
                attribution_required=attr,
                verification_status=status,
            ),
        )

    # Eligible licenses (including names containing 'nd' substring like Standard-Commercial)
    assert make_asset("CC0-1.0").is_eligible_for_production is True
    assert make_asset("Public-Domain-Dedication").is_eligible_for_production is True
    assert make_asset("Standard-Commercial").is_eligible_for_production is True
    assert make_asset("Sound-Commercial-License").is_eligible_for_production is True

    # Ineligible even if attribution_required were misconfigured as False
    for blocked_id in (
        "CC-BY-SA-4.0",
        "CC-BY-4.0",
        "CC-BY-NC-4.0",
        "CC-BY-ND-4.0",
        "EFF-OAL-1.0",
        "PD-EU-Audio-Only",
        "Unverified-Recording-Rights",
        "NPS-Pending-Rights-Verification",
        "GPL-3.0",
    ):
        assert make_asset(blocked_id, commercial=True, attr=False, status="verified").is_eligible_for_production is False, (
            f"Expected license_id '{blocked_id}' to be excluded from automated production"
        )


def test_short_clip_ebur128_floor_handling_and_rms(tmp_path):
    """Verifies sub-400ms transients do not emit misleading -70.0 LUFS and do populate RMS."""
    wav_path = tmp_path / "short_click.wav"
    create_synthetic_wav(wav_path, duration_seconds=0.25, sample_rate=44100, channels=2, frequency=1000.0)

    inspector = AudioInspector()
    meta = inspector.inspect_file(wav_path, relative_to=tmp_path, measure_loudness=True, use_cache=False)

    assert meta.duration_seconds == pytest.approx(0.25, abs=0.02)
    assert meta.loudness is not None
    # Sub-400ms EBU R128 floor (-70.0) must be suppressed to None
    assert meta.loudness.integrated_lufs is None
    # RMS and peak must accurately reflect the actual full-level signal (~ -9 dBFS RMS, ~ -6 dBFS peak)
    assert meta.loudness.rms_dbfs is not None
    assert -15.0 < meta.loudness.rms_dbfs < -3.0
    assert meta.loudness.true_peak_dbtp is not None
    assert -10.0 < meta.loudness.true_peak_dbtp < 0.0


def test_usable_region_validation_bounds(tmp_path):
    """Verifies usable_region start/end bounds are strictly validated."""
    lib_dir = tmp_path / "audio_lib"
    wav_path = lib_dir / "sfx/clip.wav"
    create_synthetic_wav(wav_path, duration_seconds=2.0)
    meta = AudioInspector().inspect_file(wav_path, relative_to=lib_dir, measure_loudness=False)
    validator = AudioValidator(lib_dir)

    asset = AudioAsset(
        id="sfx_region_test",
        name="Region Clip",
        asset_type="sfx",
        technical=meta,
        license=AudioLicense(source_provider="custom", license_id="CC0-1.0"),
    )

    asset.technical.usable_region = AudioTimeRegion(start_sec=0.2, end_sec=1.8)
    assert validator.validate_asset(asset).is_valid is True

    asset.technical.usable_region = AudioTimeRegion(start_sec=1.5, end_sec=1.0)
    res_bad = validator.validate_asset(asset)
    assert res_bad.is_valid is False
    assert any("Usable region end_sec" in e for e in res_bad.errors)

    asset.technical.usable_region = AudioTimeRegion(start_sec=0.0, end_sec=4.0)
    res_oob = validator.validate_asset(asset)
    assert res_oob.is_valid is False
    assert any("exceeds duration" in e for e in res_oob.errors)


def test_search_word_boundary_no_substring_false_positives(tmp_path):
    """Verifies lexical search uses word boundaries so 'rain' never matches 'strain' or 'train'."""
    lib_dir = tmp_path / "audio_lib"
    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)

    w = lib_dir / "sfx/strain.wav"
    create_synthetic_wav(w, duration_seconds=1.0)
    meta = cat_mgr.inspector.inspect_file(w, relative_to=lib_dir, measure_loudness=False)
    cat_mgr.register_asset(
        AudioAsset(
            id="sfx_metal_strain",
            name="Metal Beam Strain and Train Whistle",
            asset_type="sfx",
            description="Straining metal in a woodland mushroom cellar.",
            tags=["strain", "train", "woodland", "mushroom"],
            technical=meta,
            license=AudioLicense(source_provider="custom", license_id="CC0-1.0"),
        )
    )

    assert cat_mgr.search(query="rain") == []
    assert cat_mgr.search(query="room") == []
    assert cat_mgr.search(query="wood") == []
    assert len(cat_mgr.search(query="strain")) == 1


def test_search_coverage_gating_and_ranking(tmp_path):
    """Verifies multi-term queries reject weak single-word overlap and rank stronger matches first."""
    lib_dir = tmp_path / "audio_lib"
    cat_mgr = AudioLibraryCatalog(library_dir=lib_dir)

    fixtures = [
        ("amb_forest", "ambience", "Gentle Forest Birdsong", "Quiet birds in a forest.", ["forest", "birds", "gentle"], ["quiet", "peaceful"], ["forest"], ["birdsong"], []),
        ("sfx_forest_steps", "sfx", "Footsteps on Wet Dirt Forest Trail", "Walking on dirt and gravel.", ["footsteps", "dirt", "gravel", "forest"], ["quiet"], ["forest", "trail"], ["walking"], []),
        ("sfx_wood_hit", "sfx", "Hitting Wooden Pole", "Striking a wooden pole.", ["wood", "pole", "impact"], ["forceful"], ["outdoor"], ["wood_impact"], []),
        ("sfx_click", "sfx", "Mechanical Switch Click", "Tiny switch click.", ["mechanical", "switch", "click"], ["crisp"], ["interior"], ["button_click"], []),
        ("sfx_chair_creak", "sfx", "Assorted Office Chair Creaking", "Office chair creaking.", ["office_chair", "chair", "creak", "wood"], ["tense"], ["office"], ["creaking"], ["wooden_structure_creak"]),
        ("sfx_door_creak", "sfx", "Wooden Door Creaking", "Wooden door creaking slowly.", ["wood", "door", "creak"], ["tense"], ["interior"], ["door_opening", "creaking"], []),
    ]

    for idx, (aid, atype, name, desc, tags, moods, envs, events, cuses) in enumerate(fixtures):
        w = lib_dir / f"{atype}/{aid}.wav"
        create_synthetic_wav(w, duration_seconds=1.0 + idx * 0.2, frequency=220.0 + idx * 55.0)
        meta = cat_mgr.inspector.inspect_file(w, relative_to=lib_dir, measure_loudness=False)
        cat_mgr.register_asset(
            AudioAsset(
                id=aid,
                name=name,
                asset_type=atype,
                description=desc,
                tags=tags,
                moods=moods,
                environments=envs,
                events=events,
                creative_uses=cuses,
                technical=meta,
                license=AudioLicense(source_provider="custom", license_id="CC0-1.0"),
            )
        )

    # Weak single-word overlaps MUST return empty
    assert cat_mgr.search(query="Indoor quiet room tone", asset_type="ambience") == []
    assert cat_mgr.search(query="Footsteps on a wooden deck", asset_type="sfx") == []
    assert cat_mgr.search(query="Mechanical metal impact", asset_type="sfx") == []
    assert cat_mgr.search(query="Ocean waves on a wooden sailing ship", asset_type="ambience") == []

    # Strong match works with media-filler stripping ('ambience')
    forest_res = cat_mgr.search(query="Gentle forest ambience", asset_type="ambience")
    assert [a.id for a in forest_res] == ["amb_forest"]

    # Ranked retrieval: factual name+tags match ('sfx_door_creak') outranks lower factual match
    creak_res = cat_mgr.search_ranked(query="Wooden structure creaking", asset_type="sfx", include_creative_uses=False)
    assert len(creak_res) == 2
    assert creak_res[0].asset.id == "sfx_door_creak"
    assert creak_res[0].factual_score > creak_res[1].factual_score

    # Opt-in include_creative_uses allows secondary creative_uses to boost coverage while keeping factual anchor
    creak_creative = cat_mgr.search_ranked(query="Wooden structure creaking", asset_type="sfx", include_creative_uses=True)
    assert creak_creative[0].asset.id == "sfx_chair_creak"
    assert creak_creative[0].coverage == 1.0


def test_real_catalog_provenance_integrity_and_eligibility():
    """Verifies the real repository audio catalog passes disk/checksum validation and eligibility boundaries.

    Asserts structural invariants rather than brittle hardcoded asset counts so future library
    expansions remain green automatically.
    """
    from app.config import settings

    assert settings.audio_auto_discovery_enabled is False

    catalog = AudioLibraryCatalog(settings.resolved_audio_library_dir)
    cat = catalog.load_catalog()
    assert len(cat.assets) > 0

    eligible_ids = []
    excluded_ids = []
    eligible_by_type = {"music": 0, "ambience": 0, "sfx": 0}
    for asset in cat.assets:
        res = catalog.validator.validate_asset(asset, check_file_on_disk=True)
        assert res.is_valid is True, f"Asset '{asset.id}' failed validation: {res.errors}"
        if asset.is_eligible_for_production:
            eligible_ids.append(asset.id)
            eligible_by_type[asset.asset_type] += 1
        else:
            excluded_ids.append(asset.id)

    assert len(eligible_ids) >= 23
    assert len(excluded_ids) >= 19
    assert eligible_by_type["music"] >= 10
    assert eligible_by_type["ambience"] >= 10
    assert eligible_by_type["sfx"] >= 20

    # Verify specifically excluded music/NPS items never appear in default eligible search
    all_eligible_search = {a.id for a in catalog.search(eligible_only=True)}
    assert all_eligible_search == set(eligible_ids)
    assert "music_satie_gymnopedie_2" not in all_eligible_search
    assert "music_beethoven_symphony_5" not in all_eligible_search
    assert "music_mozart_lacrimosa" not in all_eligible_search
    assert "music_saint_saens_danse_macabre" not in all_eligible_search
    assert "sfx_nps_steam_geyser_hiss" not in all_eligible_search
    assert "sfx_nps_river_rapid_rush" not in all_eligible_search

    # Verify newly acquired coverage is retrievable without false positives
    assert len(catalog.search(query="Dark ambient mystery", asset_type="music", eligible_only=True)) >= 3
    assert len(catalog.search(query="Ocean waves beach", asset_type="ambience", eligible_only=True)) >= 1
    assert len(catalog.search(query="Footsteps on wood", asset_type="sfx", eligible_only=True)) >= 1
    assert len(catalog.search(query="Heavy metal impact", asset_type="sfx", eligible_only=True)) >= 2
    assert len(catalog.search(query="Steam release hiss", asset_type="sfx", eligible_only=True)) >= 1
    assert len(catalog.search(query="Book page turn", asset_type="sfx", eligible_only=True)) >= 1
    assert catalog.search(query="Alien laser plasma teleportation", asset_type="sfx", eligible_only=True) == []


