from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import publishing
from ..db import get_db
from ..deps import get_owned_video
from ..models import Video

router = APIRouter(tags=["publishing"])


class PublishDetailsOut(BaseModel):
    status: Literal["idle", "working", "failed"]
    error: str | None = None
    can_create: bool  # false until the video has a finished script
    outdated: bool = False  # the script changed after these were made
    details: publishing.PublishDetails | None = None


class PublishDetailsRequest(BaseModel):
    prompt: str | None = Field(default=None, max_length=1000)  # what to change; empty means start fresh


def _describe(video: Video) -> PublishDetailsOut:
    # Read the job first: a job that ends in between has already saved its result.
    job = publishing.get_job(video.id) or {"status": "idle", "error": None}
    details = publishing.load(video.id)
    narration = publishing.get_narration(video)
    return PublishDetailsOut(
        status=job["status"],
        error=job["error"],
        can_create=narration is not None,
        outdated=bool(details and narration and publishing.hash_script(narration) != details.script_hash),
        details=details,
    )


@router.get("/videos/{video_id}/publish-details", response_model=PublishDetailsOut)
def get_publish_details(video: Video = Depends(get_owned_video)):
    return _describe(video)


@router.post("/videos/{video_id}/publish-details", response_model=PublishDetailsOut, status_code=202)
def create_publish_details(
    background_tasks: BackgroundTasks,
    body: PublishDetailsRequest | None = None,
    video: Video = Depends(get_owned_video),
    db: Session = Depends(get_db),
):
    """Make the title ideas, description and tags with one AI request, replacing the saved ones."""
    narration = publishing.get_narration(video)
    if narration is None:
        raise HTTPException(409, "Finish the script first, then create the title, description and tags.")
    prompt = publishing.build_prompt(video, narration, ((body and body.prompt) or "").strip())
    if publishing.claim_job(video.id):  # a second click just keeps waiting for the first
        background_tasks.add_task(
            publishing.run_job, db.get_bind(), video.id, prompt, publishing.hash_script(narration)
        )
    return _describe(video)
