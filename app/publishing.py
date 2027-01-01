"""Optional YouTube title, description and tags for a video. Not a pipeline step."""
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from .config import settings
from .db import acquire_video_publication_lock
from .llm import get_llm
from .models import Video

logger = logging.getLogger("shorts_studio.publishing")

PROMPT_PATH = Path(__file__).parent / "prompts" / "publish_details_v1.md"
FILE_NAME = "publish_details.json"  # in the video's own folder, so deleting the video removes it
# YouTube's own limits.
MAX_TITLE_CHARACTERS = 100
MAX_TAGS_CHARACTERS = 500
MAX_HASHTAGS = 3

CHANGE_REQUEST_RULES = """
## Change the creator asked for

Start from the current version, if there is one, and make the change below. Keep every part the request does not touch word for word, and return the complete set. Score any new title again. Where the request differs from the style advice above, follow the request. The video must still deliver everything you write, and the script stays the only source of facts.

"""

# What is being made right now, or failed last, in this server process.
_jobs: dict[str, dict[str, str | None]] = {}
_jobs_lock = threading.Lock()


def _without_angle_brackets(text: str) -> str:
    return text.replace("<", "").replace(">", "").strip()  # YouTube rejects them


class TitleIdea(BaseModel):
    text: str
    score: int = Field(ge=0, le=100)
    reason: str

    @field_validator("text")
    @classmethod
    def fit_youtube(cls, value: str) -> str:
        value = " ".join(_without_angle_brackets(value).split())
        if not 1 <= len(value) <= MAX_TITLE_CHARACTERS:
            raise ValueError(f"A title must have 1 to {MAX_TITLE_CHARACTERS} characters")
        return value


class PublishDetailsResponse(BaseModel):
    """What the AI returns. Three named titles make sure there are always exactly three."""

    title_curiosity: TitleIdea
    title_search: TitleIdea
    title_story: TitleIdea
    description: str
    hashtags: list[str]
    tags: list[str]

    @field_validator("description")
    @classmethod
    def has_text(cls, value: str) -> str:
        value = _without_angle_brackets(value)
        if not 1 <= len(value) <= 4000:
            raise ValueError("The description must have 1 to 4000 characters")
        return value


class PublishDetails(BaseModel):
    """What is saved and shown."""

    titles: list[TitleIdea]  # best first
    description: str  # ends with the hashtags
    tags: list[str]
    created_at: datetime
    script_hash: str


def get_narration(video: Video) -> str | None:
    """The finished script's spoken text, or None while there is no usable script."""
    for step in video.steps:
        if step.name in ("creative", "script") and step.status in ("awaiting_approval", "done"):
            script = (step.output or {}).get("script")
            narration = script.get("narration") if isinstance(script, dict) else None
            if isinstance(narration, str) and narration.strip():
                return narration.strip()
    return None


def hash_script(narration: str) -> str:
    return hashlib.sha256(narration.encode("utf-8")).hexdigest()


def build_prompt(video: Video, narration: str, change_request: str | None = None) -> str:
    """Ask for a fresh set or, with a change request, for the saved set with that change made."""
    details = {"topic": video.topic, "creator_notes": video.description,
               "channel_name": video.channel.name, "channel_niche": video.channel.niche}
    details_json = json.dumps({key: value for key, value in details.items() if value}, ensure_ascii=False, indent=2)
    before, after = PROMPT_PATH.read_text(encoding="utf-8").split("{{VIDEO_DETAILS}}")
    prompt = before + details_json + after.replace("{{SCRIPT}}", narration)
    if not change_request:
        return prompt
    saved = load(video.id)
    if saved:
        prompt += f"\n## Current version\n\n{_describe_for_revision(saved)}\n"
    return prompt + CHANGE_REQUEST_RULES + change_request + "\n"


def _describe_for_revision(details: PublishDetails) -> str:
    description, _, hashtags = details.description.rpartition("\n\n")
    if not hashtags.startswith("#"):
        description, hashtags = details.description, ""
    return json.dumps(
        {"titles": [title.model_dump() for title in details.titles], "description": description,
         "hashtags": hashtags.split(), "tags": details.tags},
        ensure_ascii=False, indent=2,
    )


def _clean_hashtags(hashtags: list[str]) -> list[str]:
    unique: dict[str, str] = {}
    for word in (re.sub(r"\W", "", hashtag) for hashtag in hashtags):
        if word:
            unique.setdefault(word.casefold(), f"#{word}")
    return list(unique.values())[:MAX_HASHTAGS]


def _clean_tags(tags: list[str]) -> list[str]:
    """Drop repeats and stop at YouTube's limit, which counts commas, and quotes around phrases."""
    kept: dict[str, str] = {}
    used = 0
    for raw in tags:
        tag = " ".join(re.sub(r'[<>#,"]', " ", raw).split())
        size = len(tag) + (2 if " " in tag else 0) + (1 if kept else 0)
        if tag and tag.casefold() not in kept and used + size <= MAX_TAGS_CHARACTERS:
            kept[tag.casefold()] = tag
            used += size
    return list(kept.values())


def to_publish_details(response: PublishDetailsResponse, script_hash: str) -> PublishDetails:
    titles = [response.title_curiosity, response.title_search, response.title_story]
    hashtags = " ".join(_clean_hashtags(response.hashtags))
    return PublishDetails(
        titles=sorted(titles, key=lambda title: title.score, reverse=True),
        description="\n\n".join(part for part in (response.description, hashtags) if part),
        tags=_clean_tags(response.tags),
        created_at=datetime.now(timezone.utc),
        script_hash=script_hash,
    )


def _file(video_id: uuid.UUID) -> Path:
    return Path(settings.storage_dir) / str(video_id) / FILE_NAME


def load(video_id: uuid.UUID) -> PublishDetails | None:
    try:
        return PublishDetails.model_validate_json(_file(video_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        logger.warning("Ignoring unreadable publish details for video %s", video_id)
        return None


def _save(db: Session, video_id: uuid.UUID, details: PublishDetails) -> None:
    """Save unless the video was deleted meanwhile. The row lock keeps a delete from running in between."""
    if acquire_video_publication_lock(db, video_id) is None:
        db.rollback()
        return
    path = _file(video_id)
    temporary = path.with_name(f"{FILE_NAME}.{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(details.model_dump_json(indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
        db.rollback()  # nothing to write in the database; this only releases the lock


def get_job(video_id: uuid.UUID) -> dict[str, str | None] | None:
    with _jobs_lock:
        job = _jobs.get(str(video_id))
        return dict(job) if job else None


def claim_job(video_id: uuid.UUID) -> bool:
    """Reserve the one AI request a video may have at a time."""
    with _jobs_lock:
        if (_jobs.get(str(video_id)) or {}).get("status") == "working":
            return False
        _jobs[str(video_id)] = {"status": "working", "error": None}
        return True


def run_job(bind, video_id: uuid.UUID, prompt: str, script_hash: str) -> None:
    """Ask the AI and save the result. Runs after the request has been answered."""
    try:
        response = get_llm(task="metadata").generate_structured(
            prompt=prompt, response_model=PublishDetailsResponse, task="metadata"
        ).output
        with Session(bind) as db:
            _save(db, video_id, to_publish_details(response, script_hash))
    except Exception:
        logger.exception("Could not create publish details for video %s", video_id)
        with _jobs_lock:
            _jobs[str(video_id)] = {
                "status": "failed",
                "error": "The title, description and tags could not be made. Please try again.",
            }
    else:
        with _jobs_lock:
            _jobs.pop(str(video_id), None)
