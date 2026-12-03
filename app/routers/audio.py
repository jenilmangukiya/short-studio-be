"""Authenticated read-only Audio Library APIs (Phase 3F.1).

Exposes:
- GET /audio-library/assets          List, search, filter, and batch-hydrate registered audio assets
- GET /audio-library/assets/{id}     Retrieve individual asset metadata
- GET /audio-library/assets/{id}/preview  Stream audio preview with HTTP Range support

Strictly read-only (no uploads, downloads, deletions, or manual overrides).
Never exposes absolute filesystem paths.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from ..audio.catalog import AudioLibraryCatalog
from ..audio.exceptions import AudioValidationError, UnsafePathError
from ..audio.types import AssetType, AudioAsset
from ..config import settings
from ..deps import current_user
from ..models import User
from ..schemas import (
    AudioLibraryAssetOut,
    AudioLibraryLicenseOut,
    AudioLibraryListOut,
    AudioLibraryLoopPointsOut,
    AudioLibraryLoudnessOut,
    AudioLibraryRegionOut,
)

router = APIRouter(prefix="/audio-library", tags=["audio-library"])

_MEDIA_TYPES: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
}


def _get_catalog() -> AudioLibraryCatalog:
    return AudioLibraryCatalog(settings.resolved_audio_library_dir)


def _compute_exclusion_reason(asset: AudioAsset, *, available_on_disk: bool) -> str | None:
    """Derive a clear human-readable exclusion reason from canonical license & disk state."""
    if not asset.is_eligible_for_production:
        lic = asset.license
        reasons: list[str] = []
        if not lic.commercial_use_allowed:
            reasons.append(f"commercial use not allowed ({lic.license_id})")
        if lic.attribution_required:
            reasons.append("attribution required")
        if lic.verification_status != "verified":
            reasons.append(f"license status: {lic.verification_status}")
        if lic.license_evidence:
            reasons.append(lic.license_evidence)
        return "; ".join(reasons) if reasons else f"Ineligible license ({lic.license_id})"
    if not available_on_disk:
        return "Backing audio file missing or modified on disk"
    return None


def _serialize_asset(asset: AudioAsset, *, available_on_disk: bool) -> AudioLibraryAssetOut:
    """Project an internal AudioAsset to the safe read-only API response without filesystem paths."""
    tech = asset.technical
    lic = asset.license

    # Merge usable_region and usable_regions deduplicated by (start_sec, end_sec, event_identity)
    regions_out: list[AudioLibraryRegionOut] = []
    seen_regions: set[tuple[float, float, str | None]] = set()
    raw_regions = []
    if tech.usable_region is not None:
        raw_regions.append(tech.usable_region)
    raw_regions.extend(tech.usable_regions or [])
    for r in raw_regions:
        key = (round(float(r.start_sec), 4), round(float(r.end_sec), 4), r.event_identity)
        if key in seen_regions:
            continue
        seen_regions.add(key)
        regions_out.append(
            AudioLibraryRegionOut(
                start_sec=r.start_sec,
                end_sec=r.end_sec,
                description=r.description,
                event_identity=r.event_identity,
                quality_limitations=list(r.quality_limitations or []),
                verification_status=r.verification_status,
            )
        )

    loudness_out = None
    if tech.loudness is not None:
        loudness_out = AudioLibraryLoudnessOut(
            integrated_lufs=tech.loudness.integrated_lufs,
            true_peak_dbtp=tech.loudness.true_peak_dbtp,
            sample_peak_dbfs=tech.loudness.sample_peak_dbfs,
            rms_dbfs=tech.loudness.rms_dbfs,
        )

    loop_points_out = None
    if tech.loop_points is not None:
        loop_points_out = AudioLibraryLoopPointsOut(
            start_sec=tech.loop_points.start_sec,
            end_sec=tech.loop_points.end_sec,
        )

    return AudioLibraryAssetOut(
        id=asset.id,
        name=asset.name,
        description=asset.description or "",
        asset_type=asset.asset_type,
        tags=list(asset.tags or []),
        moods=list(asset.moods or []),
        environments=list(asset.environments or []),
        events=list(asset.events or []),
        energy=asset.energy,
        creative_uses=list(asset.creative_uses or []),
        duration_seconds=tech.duration_seconds,
        format=tech.format,
        sample_rate=tech.sample_rate,
        channels=tech.channels,
        file_size_bytes=tech.file_size_bytes,
        checksum=tech.checksum,
        loudness=loudness_out,
        loop_suitable=bool(tech.loop_suitable),
        loop_verified=bool(tech.loop_verified),
        loop_points=loop_points_out,
        usable_regions=regions_out,
        quality_notes=list(tech.quality_notes or []),
        license=AudioLibraryLicenseOut(
            source_provider=lic.source_provider,
            original_asset_id=lic.original_asset_id,
            source_url=lic.source_url,
            creator=lic.creator,
            license_id=lic.license_id,
            license_url=lic.license_url,
            commercial_use_allowed=lic.commercial_use_allowed,
            attribution_required=lic.attribution_required,
            attribution_text=lic.attribution_text,
            verification_status=lic.verification_status,
            verification_date=lic.verification_date,
            license_evidence=lic.license_evidence,
        ),
        eligible_for_production=bool(asset.is_eligible_for_production and available_on_disk),
        exclusion_reason=_compute_exclusion_reason(asset, available_on_disk=available_on_disk),
        available_on_disk=available_on_disk,
        preview_url=f"/audio-library/assets/{asset.id}/preview",
    )


def _validate_asset_id_or_400(catalog: AudioLibraryCatalog, asset_id: str) -> str:
    clean = (asset_id or "").strip()
    try:
        catalog.validator.validate_asset_id(clean)
    except AudioValidationError as exc:
        raise HTTPException(400, str(exc)) from exc
    return clean


@router.get("/assets", response_model=AudioLibraryListOut)
def list_audio_library_assets(
    q: str | None = Query(default=None, max_length=200, description="Optional lexical search query"),
    asset_type: AssetType | None = Query(default=None, description="Filter by 'music', 'ambience', or 'sfx'"),
    eligible_only: bool | None = Query(
        default=None,
        description="True: production-eligible only; False: excluded/ineligible only; omitted: all registered assets",
    ),
    mood: str | None = Query(default=None, max_length=80),
    environment: str | None = Query(default=None, max_length=80),
    tag: str | None = Query(default=None, max_length=80),
    loop_suitable: bool | None = Query(default=None),
    ids: str | None = Query(
        default=None,
        max_length=2000,
        description="Optional comma-separated list of asset IDs for batch metadata lookup",
    ),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _user: User = Depends(current_user),
):
    """List, search, and filter registered local audio library assets (read-only, authenticated)."""
    catalog = _get_catalog()
    cat_obj = catalog.load_catalog()

    id_filter: set[str] | None = None
    if ids is not None and ids.strip():
        parsed_ids: list[str] = []
        for raw_id in ids.split(","):
            tok = raw_id.strip()
            if tok:
                parsed_ids.append(_validate_asset_id_or_400(catalog, tok))
        id_filter = set(parsed_ids)

    # Search ranked if query is supplied; otherwise preserve canonical (asset_type, id) order
    if q and q.strip():
        ranked = catalog.search_ranked(
            query=q.strip(),
            asset_type=asset_type,
            eligible_only=(eligible_only is True),
            verify_disk=False,
            min_coverage=0.5,
            include_creative_uses=True,
        )
        candidates = [r.asset for r in ranked]
    else:
        candidates = sorted(cat_obj.assets, key=lambda a: (a.asset_type, a.id))

    filtered: list[tuple[AudioAsset, bool]] = []
    for asset in candidates:
        if id_filter is not None and asset.id not in id_filter:
            continue
        if asset_type is not None and asset.asset_type != asset_type:
            continue

        on_disk = catalog.verify_asset_disk_state(asset)
        is_elig = bool(asset.is_eligible_for_production and on_disk)
        if eligible_only is True and not is_elig:
            continue
        if eligible_only is False and is_elig:
            continue

        if mood and mood.strip():
            m_low = mood.strip().lower()
            if not any(m.lower() == m_low for m in (asset.moods or [])):
                continue
        if environment and environment.strip():
            e_low = environment.strip().lower()
            if not any(e.lower() == e_low for e in (asset.environments or [])):
                continue
        if tag and tag.strip():
            t_low = tag.strip().lower()
            if not any(t.lower() == t_low for t in (asset.tags or [])):
                continue
        if loop_suitable is not None and bool(asset.technical.loop_suitable) != loop_suitable:
            continue

        filtered.append((asset, on_disk))

    eligible_count = sum(1 for a, on_disk in filtered if (a.is_eligible_for_production and on_disk))
    excluded_count = len(filtered) - eligible_count
    page = filtered[offset : offset + limit]

    return AudioLibraryListOut(
        total=len(filtered),
        eligible_count=eligible_count,
        excluded_count=excluded_count,
        auto_discovery_enabled=bool(settings.audio_auto_discovery_enabled),
        items=[_serialize_asset(a, available_on_disk=on_disk) for a, on_disk in page],
    )


@router.get("/assets/{asset_id}", response_model=AudioLibraryAssetOut)
def get_audio_library_asset(
    asset_id: str,
    _user: User = Depends(current_user),
):
    """Retrieve complete read-only metadata for a single registered audio asset."""
    catalog = _get_catalog()
    clean_id = _validate_asset_id_or_400(catalog, asset_id)
    asset = catalog.get(clean_id)
    if asset is None:
        raise HTTPException(404, f"Audio asset '{clean_id}' not found")
    on_disk = catalog.verify_asset_disk_state(asset)
    return _serialize_asset(asset, available_on_disk=on_disk)


@router.get("/assets/{asset_id}/preview")
def preview_audio_library_asset(
    asset_id: str,
    _user: User = Depends(current_user),
):
    """Stream an individual audio library recording with HTTP Range support and strict path safety."""
    catalog = _get_catalog()
    clean_id = _validate_asset_id_or_400(catalog, asset_id)
    asset = catalog.get(clean_id)
    if asset is None:
        raise HTTPException(404, f"Audio asset '{clean_id}' not found")

    try:
        resolved_path = catalog.validator.verify_safe_path(asset.technical.path)
    except UnsafePathError as exc:
        raise HTTPException(403, "Access to requested audio asset path is forbidden") from exc

    if not resolved_path.is_file() or resolved_path.stat().st_size == 0:
        raise HTTPException(404, f"Audio file for asset '{clean_id}' is unavailable on disk")

    media_type = _MEDIA_TYPES.get(resolved_path.suffix.lower(), "application/octet-stream")
    headers = {
        "ETag": f'"{asset.technical.checksum}"',
        "Cache-Control": "private, max-age=3600",
        "Accept-Ranges": "bytes",
        "X-Audio-Asset-Eligible": "true" if asset.is_eligible_for_production else "false",
    }
    return FileResponse(
        path=str(resolved_path),
        media_type=media_type,
        headers=headers,
    )
