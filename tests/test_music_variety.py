"""Background music should not repeat from video to video when another track fits as well."""

import wave
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.audio.catalog import AudioLibraryCatalog
from app.audio.planning import AudioIntention, AudioPlaybackIntent, AudioTimingAnchor
from app.audio.resolver import AudioResolver
from app.audio.types import AudioAsset, AudioLicense
from app.audio.variety import load_recent_music_usage
from app.db import Base
from app.models import Channel, Video, VideoStep


def _add_track(catalog, asset_id, moods):
    path = catalog.library_dir / "music" / f"{asset_id}.wav"
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(asset_id.encode().ljust(32, b"x") * 2000)
    catalog.register_asset(AudioAsset(
        id=asset_id, name=asset_id, asset_type="music", tags=["strings"], moods=moods, energy="low",
        technical=catalog.inspector.inspect_file(path, relative_to=catalog.library_dir, measure_loudness=False),
        license=AudioLicense(source_provider="fixture", original_asset_id=asset_id, license_id="CC0-1.0"),
    ))


def _pick(catalog, usage=None, previous=None, tags=("strings",)):
    intention = AudioIntention(
        intention_id="music_main", asset_type="music", description="Quiet strings",
        identity_tags=list(tags), moods=["mysterious", "calm"], energy="low",
        anchor=AudioTimingAnchor(kind="entire_video"),
        playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor", allow_looping=True),
    )
    resolver = AudioResolver(catalog=catalog, auto_discovery_enabled=False, recent_music_usage=usage)
    return resolver.resolve_plan([intention], previous_plan=previous)


@pytest.fixture
def catalog(tmp_path):
    cat = AudioLibraryCatalog(library_dir=tmp_path / "library")
    _add_track(cat, "music_best", ["mysterious", "calm"])
    _add_track(cat, "music_second", ["mysterious"])
    return cat


def test_best_match_wins_when_nothing_was_used(catalog):
    assert _pick(catalog).items[0].selected_asset_id == "music_best"


def test_recently_used_track_gives_way_to_a_close_match(catalog):
    assert _pick(catalog, {"music_best": 2}).items[0].selected_asset_id == "music_second"


def test_recently_used_track_is_still_used_when_nothing_else_fits(tmp_path):
    cat = AudioLibraryCatalog(library_dir=tmp_path / "library")
    _add_track(cat, "music_only", ["mysterious", "calm"])
    assert _pick(cat, {"music_only": 20}).items[0].selected_asset_id == "music_only"


def test_a_saved_choice_does_not_change_when_the_plan_is_checked_again(catalog):
    saved = _pick(catalog)
    assert _pick(catalog, {"music_best": 8}, previous=saved).items[0].selected_asset_id == "music_best"


def _storyboard(asset_id, asset_type="music"):
    return {"storyboard": {"resolved_audio_plan": {
        "items": [{"selected_asset_id": asset_id, "intention": {"asset_type": asset_type}}],
    }}}


def test_usage_counts_only_music_in_the_latest_other_videos():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        channel = Channel(name="Channel", user_id=uuid4())
        db.add(channel)
        db.flush()

        def add(output, minutes_ago):
            video = Video(channel_id=channel.id, topic="Topic")
            db.add(video)
            db.flush()
            db.add(VideoStep(video_id=video.id, name="storyboard", position=1, output=output,
                             finished_at=now - timedelta(minutes=minutes_ago)))
            return video

        current = add(_storyboard("music_current"), 0)
        add(_storyboard("music_a"), 1)
        add(_storyboard("music_a"), 2)
        add(_storyboard("sfx_door", "sfx"), 3)
        add({"storyboard": {"scenes": []}}, 4)
        add(_storyboard("music_old"), 5)
        db.commit()

        assert load_recent_music_usage(current, limit=4) == {"music_a": 2}


def test_usage_is_empty_for_a_video_outside_the_database():
    assert load_recent_music_usage(SimpleNamespace(id=None)) == {}
