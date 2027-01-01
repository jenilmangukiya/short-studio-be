"""Keep background music varied across videos."""

from collections import Counter
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import object_session
from sqlalchemy.orm.exc import UnmappedInstanceError

from app.models import VideoStep

RECENT_VIDEO_LIMIT = 8
PENALTY_PER_USE = 1.5
MAX_PENALTY = 4.5


def load_recent_music_usage(video: Any, limit: int = RECENT_VIDEO_LIMIT) -> dict[str, int]:
    """Count how many of the latest other videos use each music asset."""
    try:
        session = object_session(video)
    except UnmappedInstanceError:
        return {}
    if session is None:
        return {}
    query = (
        select(VideoStep.output)
        .where(
            VideoStep.name == "storyboard",
            VideoStep.output.is_not(None),
            VideoStep.video_id != video.id,
        )
        .order_by(VideoStep.finished_at.desc().nulls_last(), VideoStep.id)
        .limit(limit)
    )
    with session.no_autoflush:
        outputs = session.scalars(query).all()

    usage: Counter[str] = Counter()
    for output in outputs:
        usage.update(_music_assets_in(output))
    return dict(usage)


def _music_assets_in(output: Any) -> set[str]:
    storyboard = output.get("storyboard", output) if isinstance(output, dict) else None
    plan = storyboard.get("resolved_audio_plan") if isinstance(storyboard, dict) else None
    items = plan.get("items") if isinstance(plan, dict) else None
    return {
        str(item["selected_asset_id"])
        for item in items or []
        if isinstance(item, dict)
        and item.get("selected_asset_id")
        and (item.get("intention") or {}).get("asset_type") == "music"
    }


def recent_use_penalty(asset_id: str, usage: Mapping[str, int]) -> float:
    """Score to subtract from a recently used track. It lowers the rank but never excludes the track."""
    return min(MAX_PENALTY, PENALTY_PER_USE * usage.get(asset_id, 0))
