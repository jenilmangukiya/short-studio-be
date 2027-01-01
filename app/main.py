from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from . import models  # noqa: F401  (register tables)
from .config import settings
from .routers import audio, auth, channels, publishing, styles, videos, story_to_speech


@asynccontextmanager
async def lifespan(app: FastAPI):
    Path(settings.storage_dir).mkdir(parents=True, exist_ok=True)
    yield


app = FastAPI(title="Shorts Studio", lifespan=lifespan)
app.include_router(audio.router)
app.include_router(auth.router)
app.include_router(channels.router)
app.include_router(publishing.router)
app.include_router(styles.router)
app.include_router(story_to_speech.router)
app.include_router(videos.router)


@app.get("/health")
def health():
    return {"ok": True}
