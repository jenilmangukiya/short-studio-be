"""The channel's video list is paged, searched, filtered and sorted by the backend."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models import Channel, User, Video
from app.pipeline import init_steps
from app.security import create_access_token

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        app.dependency_overrides[get_db] = lambda: session
        yield session
    app.dependency_overrides.clear()


@pytest.fixture
def channel(db):
    user = User(email="owner@example.com", password_hash="x")
    db.add(user)
    db.flush()
    channel = Channel(user_id=user.id, name="Mine")
    db.add(channel)
    db.commit()
    return channel


def _add(db, channel, *topics, status="draft", description=None, minute=0):
    for index, topic in enumerate(topics):
        created_at = START + timedelta(minutes=minute + index)
        db.add(Video(channel_id=channel.id, topic=topic, status=status, description=description, created_at=created_at))
    db.commit()


def _get(channel, user_id=None, **params):
    headers = {"Authorization": f"Bearer {create_access_token(str(user_id or channel.user_id))}"}
    return TestClient(app).get(f"/channels/{channel.id}/videos", params=params, headers=headers)


def _topics(channel, **params):
    response = _get(channel, **params)
    assert response.status_code == 200
    return [video["topic"] for video in response.json()["items"]]


def test_pages_hold_every_video_once(db, channel):
    _add(db, channel, *[f"v{n:02}" for n in range(30)])
    first = _get(channel).json()
    assert [v["topic"] for v in first["items"]] == [f"v{n:02}" for n in range(29, 17, -1)]
    assert (first["total"], first["page"], first["page_count"]) == (30, 1, 3)
    seen = [topic for page in (1, 2, 3) for topic in _topics(channel, page=page)]
    assert seen == [f"v{n:02}" for n in range(29, -1, -1)]


def test_pages_stay_stable_when_creation_times_are_equal(db, channel):
    for n in range(9):
        _add(db, channel, f"same {n}")
    seen = [topic for page in (1, 2, 3) for topic in _topics(channel, page=page, page_size=3)]
    assert sorted(seen) == [f"same {n}" for n in range(9)]


def test_a_page_past_the_end_returns_the_last_page(db, channel):
    _add(db, channel, "a", "b", "c")
    body = _get(channel, page=9, page_size=2).json()
    assert body["page"] == 2 and [v["topic"] for v in body["items"]] == ["a"]


def test_empty_channel(channel):
    assert _get(channel, page=4).json() == {
        "items": [], "total": 0, "page": 1, "page_count": 1, "status_counts": {}
    }


def test_search_filter_and_counts_cover_all_pages(db, channel):
    _add(db, channel, "Deep SEA", "100% true", "100 things", status="completed")
    _add(db, channel, "Space", status="draft", description="Not the sea", minute=10)
    _add(db, channel, "Seaside", status="failed", minute=20)

    assert _topics(channel, q=" sea ") == ["Seaside", "Space", "Deep SEA"]
    assert _topics(channel, q="100%") == ["100% true"]  # search characters are plain text
    assert _topics(channel, q="sea", status="completed") == ["Deep SEA"]
    body = _get(channel, q="sea", status="completed", page_size=1).json()
    assert body["total"] == 1
    assert body["status_counts"] == {"completed": 3, "draft": 1, "failed": 1}


def test_sort_orders(db, channel):
    _add(db, channel, "banana", "Apple", "cherry")
    assert _topics(channel, sort="newest") == ["cherry", "Apple", "banana"]
    assert _topics(channel, sort="oldest") == ["banana", "Apple", "cherry"]
    assert _topics(channel, sort="title") == ["Apple", "banana", "cherry"]


@pytest.mark.parametrize(
    "params", [{"page": 0}, {"page_size": 0}, {"page_size": 101}, {"status": "nope"}, {"sort": "nope"}]
)
def test_bad_values_are_refused(channel, params):
    assert _get(channel, **params).status_code == 422


def test_only_this_channel_and_only_its_owner(db, channel):
    stranger = User(email="stranger@example.com", password_hash="x")
    other = Channel(user_id=channel.user_id, name="Other")
    db.add_all([stranger, other])
    db.commit()
    _add(db, other, "elsewhere")
    assert _topics(channel) == []
    assert _get(channel, user_id=stranger.id).status_code == 404


def test_the_list_does_not_load_steps(db, channel):
    _add(db, channel, "a")
    init_steps(db, db.query(Video).one())
    db.expunge_all()
    statements = []
    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", lambda _c, _cur, sql, *_: statements.append(sql))
    assert _get(db.query(Channel).one()).status_code == 200
    assert not any("video_steps" in sql or "visual_style_snapshot" in sql for sql in statements)
