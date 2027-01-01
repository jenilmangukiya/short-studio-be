"""Optional title, description and tags: made on request, kept with the video, outside the pipeline."""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import publishing
from app.config import settings
from app.db import Base, get_db
from app.llm.types import LLMResult
from app.main import app
from app.models import Channel, User, Video
from app.pipeline import init_steps
from app.security import create_access_token

NARRATION = "The Louvre wall was empty. {{SCRIPT}} The Mona Lisa was gone."


def _response(**changes):
    def title(text, score):
        return {"text": text, "score": score, "reason": "Clear."}

    return publishing.PublishDetailsResponse.model_validate({
        "title_curiosity": title("Police Questioned the Mona Lisa Thief", 71),
        "title_search": title("Who Stole the Mona Lisa in 1911", 58),
        "title_story": title("He Walked Out With the Mona Lisa", 84),
        "description": "In 1911 the Mona Lisa vanished.",
        "hashtags": ["#MonaLisa", "art history", "monalisa", "History", "extra"],
        "tags": ["mona lisa", "Mona Lisa", "#louvre, museum", "  "],
        **changes,
    })


class FakeLLM:
    def __init__(self):
        self.prompts = []
        self.result = _response()
        self.before_return = lambda: None

    def generate_structured(self, prompt, response_model, task):
        self.prompts.append(prompt)
        self.before_return()
        if isinstance(self.result, Exception):
            raise self.result
        return LLMResult(self.result, "fake", "fake", 1, 1, 0.0, task, None, "stop")


@pytest.fixture
def llm(monkeypatch, tmp_path):
    fake = FakeLLM()
    monkeypatch.setattr(publishing, "get_llm", lambda task: fake)
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(publishing, "_jobs", {})
    return fake


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        app.dependency_overrides[get_db] = lambda: session
        yield session
    app.dependency_overrides.clear()


@pytest.fixture
def video(db, llm):
    user = User(email="owner@example.com", password_hash="x")
    db.add(user)
    db.flush()
    channel = Channel(user_id=user.id, name="Mine", niche="History")
    db.add(channel)
    db.flush()
    video = Video(channel_id=channel.id, topic="Mona Lisa")
    db.add(video)
    db.flush()
    init_steps(db, video)
    db.commit()
    _set_script(db, video, NARRATION)
    return video


def _set_script(db, video, narration, status="done"):
    step = next(step for step in video.steps if step.name == "creative")
    step.status = status
    step.output = {"script": {"narration": narration}}
    db.commit()


def _call(video, method="GET", user_id=None, **kwargs):
    headers = {"Authorization": f"Bearer {create_access_token(str(user_id or video.channel.user_id))}"}
    return TestClient(app).request(method, f"/videos/{video.id}/publish-details", headers=headers, **kwargs)


def test_nothing_is_made_until_asked(video, llm):
    assert _call(video).json() == {
        "status": "idle", "error": None, "can_create": True, "outdated": False, "details": None,
    }
    assert llm.prompts == []


def test_create_saves_best_title_first_and_leaves_the_pipeline_alone(db, video, llm):
    before = video.status, [(step.name, step.status) for step in video.steps]
    response = _call(video, "POST")
    assert response.status_code == 202
    assert response.json()["status"] == "working"

    body = _call(video).json()
    assert body["status"] == "idle"
    assert [title["score"] for title in body["details"]["titles"]] == [84, 71, 58]
    assert body["details"]["description"] == "In 1911 the Mona Lisa vanished.\n\n#MonaLisa #arthistory #History"
    assert body["details"]["tags"] == ["mona lisa", "louvre museum"]
    db.refresh(video)
    assert (video.status, [(step.name, step.status) for step in video.steps]) == before


def test_prompt_holds_the_script_unchanged_and_no_placeholders(video, llm):
    _call(video, "POST")
    [prompt] = llm.prompts
    assert prompt.endswith(NARRATION + "\n")
    assert '"topic": "Mona Lisa"' in prompt and '"channel_niche": "History"' in prompt
    assert "{{VIDEO_DETAILS}}" not in prompt and prompt.count("{{SCRIPT}}") == 1  # the script's own text


def test_change_request_builds_on_the_saved_version(video, llm):
    _call(video, "POST")
    assert _call(video, "POST", json={"prompt": "  Make the titles shorter  "}).status_code == 202
    fresh, changed = llm.prompts
    assert changed.startswith(fresh)
    assert changed.endswith("\n\nMake the titles shorter\n")
    current = changed.split("## Current version")[1]
    assert "He Walked Out With the Mona Lisa" in current
    assert '"description": "In 1911 the Mona Lisa vanished."' in current  # hashtags are listed apart
    assert '"#MonaLisa"' in current


@pytest.mark.parametrize("body", [None, {}, {"prompt": None}, {"prompt": "   "}])
def test_empty_change_request_starts_fresh(video, llm, body):
    _call(video, "POST")
    assert _call(video, "POST", json=body).status_code == 202
    assert llm.prompts[1] == llm.prompts[0]


def test_too_long_change_request_is_refused(video, llm):
    assert _call(video, "POST", json={"prompt": "x" * 1001}).status_code == 422
    assert llm.prompts == []


@pytest.mark.parametrize("status", ["pending", "running", "stale", "failed"])
def test_needs_a_finished_script(db, video, llm, status):
    _set_script(db, video, NARRATION, status)
    assert _call(video).json()["can_create"] is False
    assert _call(video, "POST").status_code == 409
    assert llm.prompts == []


def test_changed_script_marks_saved_details_outdated(db, video, llm):
    _call(video, "POST")
    assert _call(video).json()["outdated"] is False
    _set_script(db, video, "A new story.")
    assert _call(video).json()["outdated"] is True
    _call(video, "POST")
    assert _call(video).json()["outdated"] is False


def test_second_click_does_not_pay_twice(video, llm):
    assert publishing.claim_job(video.id)
    assert _call(video, "POST").json()["status"] == "working"
    assert llm.prompts == []


def test_failure_is_shown_keeps_the_old_details_and_can_be_retried(video, llm):
    _call(video, "POST")
    good, llm.result = llm.result, RuntimeError("secret provider message")
    _call(video, "POST")
    body = _call(video).json()
    assert body["status"] == "failed"
    assert "secret" not in body["error"]
    assert body["details"]["titles"][0]["score"] == 84
    llm.result = good
    _call(video, "POST")
    assert _call(video).json()["status"] == "idle"


def test_video_deleted_while_waiting_leaves_no_files(db, video, llm, tmp_path):
    def delete():
        db.delete(video)
        db.commit()

    headers_user = video.channel.user_id
    llm.before_return = delete
    _call(video, "POST", user_id=headers_user)
    assert list(tmp_path.iterdir()) == []


def test_other_users_cannot_see_or_create(db, video, llm):
    other = User(email="other@example.com", password_hash="x")
    db.add(other)
    db.commit()
    assert _call(video, user_id=other.id).status_code == 404
    assert _call(video, "POST", user_id=other.id).status_code == 404
    assert llm.prompts == []


def test_unreadable_file_counts_as_none(video, llm, tmp_path):
    (tmp_path / str(video.id)).mkdir()
    (tmp_path / str(video.id) / publishing.FILE_NAME).write_text("{broken")
    assert _call(video).json()["details"] is None


def test_tags_stay_inside_youtubes_limit():
    tags = publishing._clean_tags([f"long search phrase number {index}" for index in range(60)])
    assert len(",".join(f'"{tag}"' for tag in tags)) <= publishing.MAX_TAGS_CHARACTERS
    assert len(tags) > 10


def test_too_long_title_is_rejected():
    with pytest.raises(ValueError):
        publishing.TitleIdea(text="x" * 101, score=50, reason="")


def test_ai_schema_is_accepted_by_openai_strict_mode():
    from openai.lib._parsing._completions import type_to_response_format_param

    schema = type_to_response_format_param(publishing.PublishDetailsResponse)["json_schema"]
    assert schema["strict"] is True
    assert set(schema["schema"]["required"]) == set(publishing.PublishDetailsResponse.model_fields)


def test_mock_provider_returns_usable_details():
    from app.llm.mock import MockLLM

    result = MockLLM().generate_structured("x", publishing.PublishDetailsResponse, task="metadata").output
    assert len(publishing.to_publish_details(result, "hash").titles) == 3


def test_saved_in_the_videos_own_folder(video, llm, tmp_path):
    _call(video, "POST")
    assert [path.name for path in (tmp_path / str(uuid.UUID(str(video.id)))).iterdir()] == [publishing.FILE_NAME]
