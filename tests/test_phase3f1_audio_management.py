"""Phase 3F.1 regression tests: Complete Audio Management Backend Capabilities.

Covers:
1. Authenticated read-only Audio Library APIs (listing, filtering, batch ids, metadata, preview + HTTP Range,
   path traversal/symlink escape protection, missing & excluded assets, zero absolute path leakage).
2. Resolved asset metadata (`selected_asset_summary` server-side authority, no catalog duplication).
3. Canonical ExecutedAudioTimeline (mixed placements, repeated SFX occurrences, omissions, fallback narration-only,
   identical contract across full render and audio-only remux, zero temp paths / waveforms).
4. Dedicated AI audio-only planning regeneration (`POST /videos/{id}/audio/plan/regenerate` + QueueWorker flow):
   - Mocked LLM valid generation, bounded retry on invalid intentions, failure preserving previous stale plan,
     intentionally empty audio plan `[]`, deterministic reuse vs `force_refresh=True`, separation from remuxing,
     exact preservation of visual storyboard/images/voiceover/subtitles visual_provenance.
5. Phase 3E integrity checks:
   - `audio_direction_stale` cannot be spoofed or bypassed via approve, enqueue, render, remux, or download.
   - Concurrent Video Bible edit rejects superseded AI audio planning job in `complete_job`.
   - Revision history & rollback safety.
   - Authoritative generation artifact serving in `/videos/{id}/download` over outdated convenience files.
   - Accurate remaining AAC overshoot reporting after bounded single retry.
"""

from __future__ import annotations

import copy
import math
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any, Type, TypeVar

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import BaseModel
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.audio.ai_planner import (
    AudioPlanningLLMOutput,
    build_audio_plan_prompt,
    compute_audio_direction_hash,
    generate_audio_plan_only,
)
from app.audio.catalog import AudioLibraryCatalog
from app.audio.inspector import compute_file_checksum
from app.audio.planning import (
    AudioIntention,
    AudioPlaybackIntent,
    AudioTimingAnchor,
    ResolvedAudioPlan,
)
from app.audio.remux import (
    AAC_TRUE_PEAK_CEILING_DBTP,
    AudioRemuxService,
    compute_encoded_stream_hash,
)
from app.audio.resolver import AudioResolver
from app.audio.types import AudioAsset, AudioLicense, AudioTechnicalMetadata, AudioTimeRegion
from app.config import settings
from app.db import Base, get_db
from app.deps import current_user
from app.exceptions import PipelineError
from app.llm.base import BaseLLM
from app.main import app
from app.models import Channel, PipelineJob, User, Video, VideoStep
from app.pipeline import (
    approve_step,
    request_audio_plan_regeneration,
    request_audio_regeneration,
    rollback_step,
    update_step_content,
)
from app.queue.engine import (
    claim_next_job,
    complete_job,
    enqueue_step_job,
    fail_job,
)
from app.steps.render import generate_render_step
from app.steps.storyboard import generate_storyboard_step
from app.steps.subtitles import _compute_alignment_hash, generate_subtitles_step
from app.styles import get_style_by_id
from app.subtitles import get_subtitle_provider

T = TypeVar("T", bound=BaseModel)


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------


def _write_wav(path: Path, duration: float = 2.0, freq: float = 260.0, amp: float = 0.25, sr: int = 44100) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    env = 0.5 + 0.5 * np.sin(2.0 * math.pi * 2.5 * t)
    sig = (amp * env * np.sin(2.0 * math.pi * freq * t)).astype(np.float32)
    sf.write(str(path), np.stack([sig, sig], axis=1), sr, subtype="PCM_16")
    return path


def _write_png(path: Path, color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (320, 480), color=color).save(str(path), format="PNG")
    return path


def _make_test_catalog(root: Path) -> AudioLibraryCatalog:
    lib_dir = root / "audio_lib"
    cat = AudioLibraryCatalog(lib_dir)

    mus_wav = _write_wav(lib_dir / "music" / "dark_drone.wav", duration=4.0, freq=110.0, amp=0.18)
    amb_wav = _write_wav(lib_dir / "ambience" / "cold_wind.wav", duration=4.0, freq=180.0, amp=0.12)
    sfx_wav = _write_wav(lib_dir / "sfx" / "wood_knock.wav", duration=0.4, freq=140.0, amp=0.45)
    excl_wav = _write_wav(lib_dir / "music" / "excluded_track.wav", duration=3.0, freq=220.0, amp=0.2)

    entries = [
        (
            "mus_dark_drone", "music", "Dark Documentary Drone", "Low ominous strings",
            "music/dark_drone.wav", mus_wav, ["dark", "tension", "documentary", "drone"],
            ["dark", "tense"], [], [], True, True, None,
            [AudioTimeRegion(start_sec=0.0, end_sec=4.0, label="full_bed", verification_status="verified")],
        ),
        (
            "amb_cold_wind", "ambience", "Cold Harbor Wind", "Steady winter breeze",
            "ambience/cold_wind.wav", amb_wav, ["wind", "outdoor", "harbor", "cold"],
            ["eerie", "tense"], ["outdoor", "harbor", "wind"], [], True, True, None,
            [],
        ),
        (
            "sfx_wood_knock", "sfx", "Heavy Wood Knock", "Single wooden hull knock",
            "sfx/wood_knock.wav", sfx_wav, ["knock", "wood", "impact", "thud"],
            ["tense"], [], ["knock", "impact"], False, True, None,
            [AudioTimeRegion(start_sec=0.0, end_sec=0.4, label="single_knock", event_identity="wood knock", verification_status="verified")],
        ),
        (
            "mus_excluded_nc", "music", "Excluded Non-Commercial Track", "Not allowed for commercial use",
            "music/excluded_track.wav", excl_wav, ["dramatic", "piano"],
            ["dramatic"], [], [], False, False, "CC-BY-NC non-commercial license",
            [],
        ),
    ]
    for (
        aid, atype, name, desc, rel, path, tags, moods, envs, evs, loop_ok, eligible, excl_reason, regions
    ) in entries:
        info = sf.info(str(path))
        asset = AudioAsset(
            id=aid,
            name=name,
            asset_type=atype,
            description=desc,
            tags=tags,
            moods=moods,
            environments=envs,
            events=evs,
            energy="low" if atype != "sfx" else "high",
            eligible_for_production=eligible,
            exclusion_reason=excl_reason,
            technical=AudioTechnicalMetadata(
                path=rel,
                format="wav",
                duration_seconds=round(float(info.duration), 4),
                sample_rate=int(info.samplerate),
                channels=int(info.channels),
                file_size_bytes=path.stat().st_size,
                checksum=compute_file_checksum(path),
                loop_suitable=loop_ok,
                loop_verified=loop_ok,
                usable_regions=regions,
                quality_notes=["Light tape hiss"] if aid == "amb_cold_wind" else [],
            ),
            license=AudioLicense(
                source_provider="test_provider",
                creator="Test Composer",
                license_id="CC0-1.0" if eligible else "CC-BY-NC-4.0",
                commercial_use_allowed=eligible,
                attribution_required=not eligible,
                attribution_text=None if eligible else "Credit Test Composer",
                verification_status="verified" if eligible else "ineligible",
                license_evidence=excl_reason,
            ),
        )
        cat.register_asset(asset, strict_licensing=False)
    return cat


class _QueuedMockLLM(BaseLLM):
    """Deterministic scripted LLM returning preconfigured AudioPlanningLLMOutput responses."""

    def __init__(self, responses: list[AudioPlanningLLMOutput]):
        super().__init__(model="scripted-audio-planner-v1")
        self._responses = list(responses)
        self.calls: list[str] = []

    @property
    def provider_name(self) -> str:
        return "scripted_mock"

    def _execute_text(self, prompt: str, system_prompt: str | None):
        return "", 10, 5, None, "stop"

    def _execute_structured(self, prompt: str, response_model: Type[T], system_prompt: str | None):
        self.calls.append(prompt)
        if not self._responses:
            raise RuntimeError("No scripted LLM responses remaining")
        out = self._responses.pop(0)
        return out, max(10, len(prompt.split())), 45, None, "stop"


@pytest.fixture()
def db_session():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(bind=eng)
    with SessionLocal() as sess:
        yield sess


def _seed_completed_video(
    db,
    storage_root: Path,
    catalog: AudioLibraryCatalog,
    monkeypatch: pytest.MonkeyPatch,
    *,
    intentions: list[AudioIntention] | None = None,
) -> tuple[User, Video, dict[str, VideoStep]]:
    monkeypatch.setattr(settings, "storage_dir", str(storage_root))
    monkeypatch.setattr(settings, "audio_library_dir", str(catalog.library_dir))
    monkeypatch.setattr(settings, "render_width", 320)
    monkeypatch.setattr(settings, "render_height", 480)
    monkeypatch.setattr(settings, "render_fps", 15)
    monkeypatch.setattr(settings, "subtitles_provider", "mock")

    preset = get_style_by_id("stylized_2d_narrative")
    user = User(id=uuid.uuid4(), email=f"u_{uuid.uuid4().hex[:6]}@test.local", password_hash="x")
    channel = Channel(
        id=uuid.uuid4(),
        user_id=user.id,
        name="AudioMgmtCh",
        settings={"require_approval": True},
    )
    video = Video(
        id=uuid.uuid4(),
        channel_id=channel.id,
        topic="Harbor Mystery",
        status="completed",
        visual_style_id=preset.id,
        visual_style_version=preset.version,
        visual_style_snapshot=preset.model_dump(),
    )
    db.add_all([user, channel, video])
    db.flush()

    vid_dir = storage_root / str(video.id)
    _write_png(vid_dir / "images" / "scene_1.png", (30, 60, 100))
    narr_wav = _write_wav(vid_dir / "audio" / "narration.wav", duration=2.4, freq=260.0, amp=0.25)

    narration_text = "Cold wind swept across the empty wooden harbor pier at dusk."
    scene_obj = {
        "index": 1,
        "narration": narration_text,
        "environment": "Empty wooden harbor pier at dusk",
        "visual_prompt": "Wooden harbor pier in winter twilight",
        "shot_type": "medium",
        "visual_beats": [
            {
                "id": "beat_1_1",
                "order": 1,
                "start_word_index": 0,
                "end_word_index": 9,
                "start_time": 0.0,
                "end_time": 2.4,
                "duration_seconds": 2.4,
                "narration_text": narration_text,
                "visual_description": "Wooden pier planks with dark waves below",
                "visual_intent": "establishing",
                "visual_purpose": "Establish setting",
                "shot_type": "medium",
                "focal_point": "pier",
                "final_prompt": "STYLIZED_FINAL_PROMPT_UNCHANGED",
                "motion": {"movement": "static", "intensity": "subtle"},
            }
        ],
    }

    vb_out = {
        "video_bible": {
            "entities": {
                "environments": [{"id": "env_harbor", "name": "Harbor Pier", "description": "Wooden pier in winter"}],
                "objects": [{"id": "obj_hull", "name": "Wooden Hull", "material_and_finish": "aged oak"}],
                "characters": [],
            },
            "audio_direction": {
                "voice_identifier": "am_adam",
                "default_speech_speed": 1.0,
                "use_background_music": True,
                "ambience_approach": "Steady cold harbor wind",
                "sound_design_preferences": "Restrained wooden knocks",
                "context_constraints": ["historical_19th_century"],
                "music_cues": [{"section": "entire_video", "description": "Dark tension drone"}],
            },
        }
    }

    if intentions is None:
        intentions = [
            AudioIntention(
                intention_id="mus_bed",
                asset_type="music",
                description="dark tension documentary drone",
                identity_tags=["dark", "tension", "drone"],
                moods=["dark", "tense"],
                energy="low",
                anchor=AudioTimingAnchor(kind="entire_video"),
                playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
                prominence="background",
                allow_creative_substitution=True,
            ),
            AudioIntention(
                intention_id="sfx_knocks",
                asset_type="sfx",
                description="heavy wooden knock on hull",
                identity_tags=["knock", "wood", "impact"],
                events=["knock", "impact"],
                anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=0.3),
                playback=AudioPlaybackIntent(
                    behavior="repeated_events",
                    duration_mode="natural",
                    repeat_count=2,
                    repeat_motivation="Two distinct knocks on the pier",
                    repeat_anchors=[
                        AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=0.3),
                        AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=1.1),
                    ],
                ),
                prominence="moderate",
            ),
            AudioIntention(
                intention_id="sfx_missing_unmatched",
                asset_type="sfx",
                description="laser plasma cannon zap",
                identity_tags=["laser", "plasma", "zap"],
                events=["laser"],
                anchor=AudioTimingAnchor(kind="scene_start", scene_index=1, offset_seconds=0.5),
                playback=AudioPlaybackIntent(behavior="one_shot", duration_mode="natural"),
                prominence="subtle",
            ),
        ]

    plan = AudioResolver(catalog).resolve_plan(
        intentions,
        global_constraints=["historical_19th_century"],
    )
    sb_out = {
        "storyboard": {
            "subject_anchor": "Weathered oak pier",
            "environment_anchor": "Winter harbor at dusk",
            "scenes": [scene_obj],
            "audio_intentions": [i.model_dump(mode="json") for i in intentions],
            "resolved_audio_plan": plan.model_dump(mode="json"),
        },
        "meta": {
            "audio_direction_stale": False,
            "audio_direction_hash": compute_audio_direction_hash(vb_out),
        },
    }

    sub_prov = get_subtitle_provider()
    align_hash = _compute_alignment_hash(
        sorted_scenes=[{"index": 1, "narration": narration_text}],
        narration_script=narration_text,
        continuous_audio_abs=narr_wav,
        audio_hash=None,
        provider=sub_prov,
    )
    vo_out = {
        "audio_file": f"{video.id}/audio/narration.wav",
        "narration_script": narration_text,
        "alignment_hash": align_hash,
        "voiceover": {
            "audio_file": f"{video.id}/audio/narration.wav",
            "narration_script": narration_text,
            "timing_type": "aligned",
            "alignment_hash": align_hash,
            "total_duration_seconds": 2.4,
            "items": [
                {
                    "index": 1,
                    "status": "ok",
                    "timing_type": "aligned",
                    "narration": narration_text,
                    "start_time": 0.0,
                    "end_time": 2.4,
                    "duration_seconds": 2.4,
                    "visual_beats": [
                        {"id": "beat_1_1", "order": 1, "start_time": 0.0, "end_time": 2.4, "duration_seconds": 2.4}
                    ],
                }
            ],
        },
        "meta": {"provider": "mock"},
    }
    img_out = {
        "images": {
            "items": [{"index": 1, "status": "ok", "file": f"{video.id}/images/scene_1.png"}]
        }
    }

    steps: dict[str, VideoStep] = {}
    for pos, (name, out) in enumerate([
        ("creative_direction", {"creative_direction": {"tone": "somber mystery", "central_thesis": "Unexplained emptiness"}}),
        ("script", {"script": {"narration": narration_text, "scenes": [{"index": 1, "narration": narration_text}]}}),
        ("video_bible", vb_out),
        ("storyboard", sb_out),
        ("images", img_out),
        ("voiceover", vo_out),
        ("render", None),
        ("subtitles", None),
    ]):
        st = VideoStep(
            video_id=video.id,
            name=name,
            position=pos,
            status="done" if out is not None else "pending",
            output=out,
        )
        db.add(st)
        steps[name] = st
    db.commit()
    db.refresh(video)

    prev = {k: steps[k].output for k in ("storyboard", "images", "voiceover")}
    render_out = generate_render_step(video=video, prev=prev, step=steps["render"], audio_catalog=catalog)
    steps["render"].output = render_out
    steps["render"].status = "done"
    video.output_path = render_out["video_path"]
    db.commit()

    sub_out = generate_subtitles_step(
        video=video,
        prev={**prev, "script": steps["script"].output, "render": render_out},
        step=steps["subtitles"],
    )
    steps["subtitles"].output = sub_out
    steps["subtitles"].status = "done"
    video.status = "completed"
    db.commit()
    db.refresh(video)
    return user, video, steps


# ---------------------------------------------------------------------------
# 1. Authenticated Read-Only Audio Library APIs & Security Tests
# ---------------------------------------------------------------------------


def test_audio_library_auth_listing_filtering_metadata_and_preview_ranges(db_session, tmp_path, monkeypatch):
    catalog = _make_test_catalog(tmp_path)
    monkeypatch.setattr(settings, "audio_library_dir", str(catalog.library_dir))

    user = User(id=uuid.uuid4(), email="lib@test.local", password_hash="x")
    db_session.add(user)
    db_session.commit()

    client = TestClient(app)

    # Unauthenticated requests MUST be rejected (HTTP 401)
    assert client.get("/audio-library/assets").status_code == 401
    assert client.get("/audio-library/assets/mus_dark_drone").status_code == 401
    assert client.get("/audio-library/assets/mus_dark_drone/preview").status_code == 401

    app.dependency_overrides[current_user] = lambda: user
    try:
        # 1. Full listing includes eligible & excluded clearly distinguished, zero absolute paths!
        r_all = client.get("/audio-library/assets")
        assert r_all.status_code == 200
        body = r_all.json()
        assert body["total"] == 4
        assert body["eligible_count"] == 3
        assert body["excluded_count"] == 1
        assert body["auto_discovery_enabled"] is False
        assert str(catalog.library_dir) not in r_all.text  # Never expose absolute filesystem path!

        by_id = {it["id"]: it for it in body["items"]}
        assert by_id["mus_excluded_nc"]["eligible_for_production"] is False
        assert "non-commercial" in by_id["mus_excluded_nc"]["exclusion_reason"].lower()
        assert by_id["mus_dark_drone"]["eligible_for_production"] is True
        assert by_id["mus_dark_drone"]["usable_regions"][0]["verification_status"] == "verified"
        assert by_id["amb_cold_wind"]["quality_notes"] == ["Light tape hiss"]

        # 2. Filtering by category, eligibility, search query, and batch ids
        r_sfx = client.get("/audio-library/assets", params={"asset_type": "sfx", "eligible_only": True})
        assert r_sfx.status_code == 200
        assert [i["id"] for i in r_sfx.json()["items"]] == ["sfx_wood_knock"]

        r_excl = client.get("/audio-library/assets", params={"eligible_only": False})
        assert r_excl.status_code == 200
        assert [i["id"] for i in r_excl.json()["items"]] == ["mus_excluded_nc"]

        r_search = client.get("/audio-library/assets", params={"q": "harbor wind"})
        assert r_search.status_code == 200
        assert r_search.json()["items"][0]["id"] == "amb_cold_wind"

        r_ids = client.get("/audio-library/assets", params={"ids": "mus_dark_drone,sfx_wood_knock"})
        assert r_ids.status_code == 200
        assert {i["id"] for i in r_ids.json()["items"]} == {"mus_dark_drone", "sfx_wood_knock"}

        # 3. Single asset metadata + missing 404
        r_one = client.get("/audio-library/assets/sfx_wood_knock")
        assert r_one.status_code == 200
        one = r_one.json()
        assert one["name"] == "Heavy Wood Knock"
        assert one["license"]["license_id"] == "CC0-1.0"
        assert one["preview_url"] == "/audio-library/assets/sfx_wood_knock/preview"
        assert client.get("/audio-library/assets/nonexistent_asset_xyz").status_code == 404

        # 4. Preview full stream + HTTP Range request (206 Partial Content) + invalid Range (416)
        r_full = client.get("/audio-library/assets/mus_dark_drone/preview")
        assert r_full.status_code == 200
        assert r_full.headers["content-type"].startswith("audio/wav")
        assert r_full.headers.get("accept-ranges") == "bytes"
        assert r_full.headers.get("x-audio-asset-eligible") == "true"
        full_len = len(r_full.content)
        assert full_len > 2048

        r_range = client.get("/audio-library/assets/mus_dark_drone/preview", headers={"Range": "bytes=0-1023"})
        assert r_range.status_code == 206
        assert len(r_range.content) == 1024
        assert r_range.content == r_full.content[:1024]
        assert r_range.headers["content-range"] == f"bytes 0-1023/{full_len}"

        r_bad_range = client.get(
            "/audio-library/assets/mus_dark_drone/preview",
            headers={"Range": f"bytes={full_len + 100}-{full_len + 200}"},
        )
        assert r_bad_range.status_code == 416

        # Excluded asset preview clearly reports X-Audio-Asset-Eligible: false
        r_ex_prev = client.get("/audio-library/assets/mus_excluded_nc/preview")
        assert r_ex_prev.status_code == 200
        assert r_ex_prev.headers.get("x-audio-asset-eligible") == "false"
    finally:
        app.dependency_overrides.clear()


def test_audio_library_path_traversal_symlink_and_missing_file_protection(db_session, tmp_path, monkeypatch):
    catalog = _make_test_catalog(tmp_path)
    monkeypatch.setattr(settings, "audio_library_dir", str(catalog.library_dir))

    user = User(id=uuid.uuid4(), email="sec@test.local", password_hash="x")
    db_session.add(user)
    db_session.commit()

    # Create a secret file outside the library and a symlink inside pointing to it
    outside_secret = tmp_path / "outside_secret.wav"
    outside_secret.write_bytes(b"RIFFSECRET")
    evil_link = catalog.library_dir / "sfx" / "evil_escape.wav"
    os.symlink(str(outside_secret), str(evil_link))

    # Manually tamper catalog JSON with a symlink-escaping entry and a missing-file entry
    raw_cat = catalog.load_catalog()
    evil_asset = copy.deepcopy(raw_cat.assets[0])
    evil_asset.id = "evil_symlink_asset"
    evil_asset.technical.path = "sfx/evil_escape.wav"
    missing_asset = copy.deepcopy(raw_cat.assets[0])
    missing_asset.id = "missing_disk_asset"
    missing_asset.technical.path = "sfx/does_not_exist.wav"
    raw_cat.assets.extend([evil_asset, missing_asset])
    catalog._save_catalog(raw_cat)

    app.dependency_overrides[current_user] = lambda: user
    try:
        client = TestClient(app)

        # Invalid asset IDs / traversal patterns rejected cleanly (400 or 404)
        for bad_id in ("a..b", "bad id with spaces", "../secret", "x"):
            resp = client.get(f"/audio-library/assets/{bad_id}/preview")
            assert resp.status_code in (400, 404), f"Unexpected {resp.status_code} for {bad_id}"

        # Symlink escape MUST be forbidden (403)
        r_sym = client.get("/audio-library/assets/evil_symlink_asset/preview")
        assert r_sym.status_code == 403
        assert b"RIFFSECRET" not in r_sym.content

        # Missing file on disk returns 404 on preview and available_on_disk=False on metadata
        r_miss_prev = client.get("/audio-library/assets/missing_disk_asset/preview")
        assert r_miss_prev.status_code == 404
        r_miss_meta = client.get("/audio-library/assets/missing_disk_asset")
        assert r_miss_meta.status_code == 200
        assert r_miss_meta.json()["available_on_disk"] is False
        assert r_miss_meta.json()["eligible_for_production"] is False
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 2. Resolved Asset Metadata & Executed Audio Timeline Contract Tests
# ---------------------------------------------------------------------------


def test_resolved_asset_summary_and_executed_timeline_full_render_remux_and_fallback(
    db_session, tmp_path, monkeypatch
):
    catalog = _make_test_catalog(tmp_path)
    _, video, steps = _seed_completed_video(db_session, tmp_path / "storage", catalog, monkeypatch)

    # 1. Resolved asset metadata populated server-side (compact, zero absolute paths)
    plan_items = {
        it["intention"]["intention_id"]: it
        for it in steps["storyboard"].output["storyboard"]["resolved_audio_plan"]["items"]
    }
    mus_summary = plan_items["mus_bed"]["selected_asset_summary"]
    assert mus_summary["id"] == "mus_dark_drone"
    assert mus_summary["name"] == "Dark Documentary Drone"
    assert mus_summary["license_id"] == "CC0-1.0"
    assert mus_summary["commercial_use_allowed"] is True
    assert mus_summary["eligible_for_production"] is True
    assert mus_summary["preview_url"] == "/audio-library/assets/mus_dark_drone/preview"
    assert plan_items["sfx_missing_unmatched"]["selected_asset_summary"] is None

    # 2. Executed timeline on FULL RENDER accurately captures music, 2 repeated SFX occurrences, and 1 omission!
    full_audio_mix = steps["render"].output["render"]["audio_mix"]
    full_tl = full_audio_mix["executed_timeline"]
    assert full_tl["status"] == "mixed"
    assert full_tl["planned_count"] == 3
    assert full_tl["resolved_count"] == 2
    assert full_tl["mixed_count"] == 3  # 1 music + 2 repeated SFX occurrences!
    assert full_tl["omitted_count"] == 1
    assert full_tl["fallback_used"] is False

    mixed_p = [p for p in full_tl["placements"] if p["status"] == "mixed"]
    omitted_p = [p for p in full_tl["placements"] if p["status"] == "omitted"]
    assert len(mixed_p) == 3
    assert len(omitted_p) == 1

    # Repeated SFX occurrences have distinct occurrence IDs and actual timestamps
    sfx_occ = [p for p in mixed_p if p["intention_id"] == "sfx_knocks"]
    assert len(sfx_occ) == 2
    assert len({p["occurrence_id"] for p in sfx_occ}) == 2
    assert sfx_occ[0]["timeline_start_seconds"] == pytest.approx(0.3, abs=0.05)
    assert sfx_occ[1]["timeline_start_seconds"] == pytest.approx(1.1, abs=0.05)
    assert all(p["applied_gain_db"] is not None for p in sfx_occ)

    # Omitted item never fabricates timestamps or gain
    assert omitted_p[0]["intention_id"] == "sfx_missing_unmatched"
    assert omitted_p[0]["omission_reason_code"] == "unresolved_in_plan"
    assert omitted_p[0]["timeline_start_seconds"] is None
    assert omitted_p[0]["applied_gain_db"] is None

    # Zero temporary paths or waveform blobs persisted
    raw_json = str(full_tl)
    assert "shorts_audio_" not in raw_json
    assert "waveform" not in raw_json

    # 3. Audio-only REMUX exposes the EXACT SAME canonical executed_timeline schema!
    render_st = steps["render"]
    render_st.status = "running"
    db_session.commit()
    prev = {k: steps[k].output for k in ("storyboard", "images", "voiceover")}
    remux_out = generate_render_step(video=video, prev=prev, step=render_st, audio_catalog=catalog)
    assert remux_out["render"]["render_execution_mode"] == "audio_only_remux"
    remux_tl = remux_out["render"]["audio_mix"]["executed_timeline"]
    assert remux_tl["status"] == "mixed"
    assert remux_tl["mixed_count"] == full_tl["mixed_count"]
    assert remux_tl["omitted_count"] == full_tl["omitted_count"]
    assert [p["placement_id"] for p in remux_tl["placements"]] == [p["placement_id"] for p in full_tl["placements"]]

    # 4. Fallback to narration-only MUST NOT report optional sounds as mixed!
    from app.audio.mixer import AudioMixer

    monkeypatch.setattr(AudioMixer, "mix_soundtrack", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom mixer")))
    # Force full render fallback path by clearing visual_provenance
    render_st.output = {"render": {"video_path": render_st.output["video_path"]}}
    render_st.status = "running"
    db_session.commit()
    fb_out = generate_render_step(video=video, prev=prev, step=render_st, audio_catalog=catalog)
    fb_mix = fb_out["render"]["audio_mix"]
    fb_tl = fb_mix["executed_timeline"]
    assert fb_mix["status"] == "fallback_narration_only"
    assert fb_tl["status"] == "fallback_narration_only"
    assert fb_tl["fallback_used"] is True
    assert fb_tl["mixed_count"] == 0
    assert all(p["status"] == "omitted" for p in fb_tl["placements"])
    assert all(p["timeline_start_seconds"] is None for p in fb_tl["placements"])


# ---------------------------------------------------------------------------
# 3. Dedicated AI Audio-Only Planning Regeneration, Staleness & Queue Safety
# ---------------------------------------------------------------------------


def test_ai_audio_plan_regeneration_staleness_guards_and_separation_from_remux(
    db_session, tmp_path, monkeypatch
):
    catalog = _make_test_catalog(tmp_path)
    user, video, steps = _seed_completed_video(db_session, tmp_path / "storage", catalog, monkeypatch)

    orig_scenes_snapshot = copy.deepcopy(steps["storyboard"].output["storyboard"]["scenes"])
    orig_uncap_vhash = compute_encoded_stream_hash(Path(steps["render"].output["video_path"]), stream_kind="video")
    orig_cap_vhash = compute_encoded_stream_hash(Path(steps["subtitles"].output["captioned_video_path"]), stream_kind="video")

    # 1. Edit Video Bible audio_direction ONLY -> storyboard becomes stale with audio_direction_stale=True
    vb_edit = copy.deepcopy(steps["video_bible"].output)
    vb_edit["video_bible"]["audio_direction"]["ambience_approach"] = "Howling cold winter wind across the empty harbor"
    update_step_content(db_session, video, "video_bible", vb_edit, "Update audio direction")
    db_session.refresh(video)
    st_map = {s.name: s for s in video.steps}

    assert st_map["script"].status == "done"
    assert st_map["images"].status == "done"
    assert st_map["voiceover"].status == "done"
    assert st_map["storyboard"].status == "stale"
    assert st_map["storyboard"].output["meta"]["audio_direction_stale"] is True

    # 2. Phase 3E/3F.1 Staleness Guards: CANNOT bypass via PATCH spoof, approve, enqueue render, remux, or download!
    spoof_sb = copy.deepcopy(st_map["storyboard"].output)
    spoof_sb["meta"]["audio_direction_stale"] = False
    update_step_content(db_session, video, "storyboard", spoof_sb, "Attempt spoof clear")
    db_session.refresh(video)
    st_map = {s.name: s for s in video.steps}
    assert st_map["storyboard"].output["meta"]["audio_direction_stale"] is True  # Server kept True!

    st_map["storyboard"].status = "awaiting_approval"
    db_session.commit()
    with pytest.raises(PipelineError, match="audio intentions are stale"):
        approve_step(db_session, video, "storyboard")

    st_map["storyboard"].status = "stale"
    db_session.commit()
    with pytest.raises(PipelineError, match="audio intentions are stale"):
        enqueue_step_job(db_session, video.id, "render", run_all=False)
    with pytest.raises(PipelineError, match="audio intentions are stale"):
        request_audio_regeneration(db_session, video, mode="remix")

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: user
    try:
        client = TestClient(app)
        assert client.get(f"/videos/{video.id}/download?captioned=false").status_code == 409
        assert client.get(f"/videos/{video.id}/download?captioned=true").status_code == 409

        # 3. Enqueue dedicated AI audio-only planning via API (HTTP 202)
        resp_plan = client.post(
            f"/videos/{video.id}/audio/plan/regenerate",
            json={"prompt": "Add cold harbor wind while keeping dark tension bed", "force_refresh": False},
        )
        assert resp_plan.status_code == 202, resp_plan.text

        # Claim & execute queued storyboard job via scripted LLM (Attempt 1 invalid beat_id -> Attempt 2 valid!)
        invalid_resp = AudioPlanningLLMOutput(
            audio_intentions=[
                AudioIntention(
                    intention_id="bad_beat",
                    asset_type="sfx",
                    description="knock",
                    identity_tags=["knock"],
                    anchor=AudioTimingAnchor(kind="beat_start", beat_id="nonexistent_beat_99"),
                    playback=AudioPlaybackIntent(behavior="one_shot"),
                )
            ]
        )
        valid_resp = AudioPlanningLLMOutput(
            audio_intentions=[
                AudioIntention(
                    intention_id="mus_bed",
                    asset_type="music",
                    description="dark tension documentary drone",
                    identity_tags=["dark", "tension", "drone"],
                    moods=["dark", "tense"],
                    energy="low",
                    anchor=AudioTimingAnchor(kind="entire_video"),
                    playback=AudioPlaybackIntent(behavior="continuous", duration_mode="match_anchor"),
                    prominence="background",
                    allow_creative_substitution=True,
                ),
                AudioIntention(
                    intention_id="amb_harbor",
                    asset_type="ambience",
                    description="cold harbor wind",
                    identity_tags=["wind", "harbor", "outdoor"],
                    environments=["outdoor", "harbor"],
                    anchor=AudioTimingAnchor(kind="scene_duration", scene_index=1),
                    playback=AudioPlaybackIntent(behavior="loop_or_extend", duration_mode="match_anchor", allow_looping=True),
                    prominence="subtle",
                ),
            ]
        )
        scripted_llm = _QueuedMockLLM([invalid_resp, valid_resp])
        monkeypatch.setattr("app.audio.ai_planner.get_llm", lambda task="storyboard": scripted_llm)

        claimed = claim_next_job(db_session, worker_id="test-worker")
        assert claimed is not None
        job, lease_token = claimed
        assert job.step_name == "storyboard"

        db_session.refresh(video)
        sb_st = next(s for s in video.steps if s.name == "storyboard")
        prev_map = {s.name: s.output for s in video.steps if s.status in ("done", "awaiting_approval") and s.output}
        new_sb_out = generate_storyboard_step(video, prev_map, sb_st)

        # Bounded retry triggered (2 calls), and prompt NEVER leaked the catalog filenames!
        assert len(scripted_llm.calls) == 2
        assert "dark_drone.wav" not in scripted_llm.calls[0]
        assert new_sb_out["meta"]["audio_plan_only"] is True
        assert new_sb_out["meta"]["audio_direction_stale"] is False
        assert new_sb_out["meta"]["audio_plan_attempts"] == 2

        # ALL visual scenes, beats, prompts, and motion remain 100% IDENTICAL!
        assert new_sb_out["storyboard"]["scenes"] == orig_scenes_snapshot

        # Deterministic reuse of unchanged music bed!
        new_items = {
            it["intention"]["intention_id"]: it
            for it in new_sb_out["storyboard"]["resolved_audio_plan"]["items"]
        }
        assert new_items["mus_bed"]["reused_previous_selection"] is True
        assert new_items["amb_harbor"]["selected_asset_id"] == "amb_cold_wind"

        # Complete job -> pauses at awaiting_approval, NEVER auto-enqueues render, preserves images/voiceover/subtitles provenance!
        assert complete_job(db_session, job.id, lease_token, new_sb_out) is True
        db_session.refresh(video)
        st_map = {s.name: s for s in video.steps}
        assert st_map["storyboard"].status == "awaiting_approval"
        assert st_map["images"].status == "done"
        assert st_map["voiceover"].status == "done"
        assert st_map["render"].status == "stale"
        assert st_map["subtitles"].status == "stale"
        assert isinstance(st_map["subtitles"].output["subtitles"].get("visual_provenance"), dict)
        assert st_map["storyboard"].revisions_count >= 2

        # No automatic render job was enqueued!
        active_render_jobs = db_session.scalars(
            select(PipelineJob).where(PipelineJob.video_id == video.id, PipelineJob.status.in_(["queued", "running"]))
        ).all()
        assert active_render_jobs == []

        # 4. User reviews & approves storyboard, then explicitly triggers lossless audio-only remux!
        approve_step(db_session, video, "storyboard")
        resp_remux = client.post(f"/videos/{video.id}/audio/regenerate", json={"mode": "remix"})
        assert resp_remux.status_code == 202

        claimed_r = claim_next_job(db_session, worker_id="test-worker")
        assert claimed_r is not None
        r_job, r_lease = claimed_r
        db_session.refresh(video)
        r_st = next(s for s in video.steps if s.name == "render")
        r_st._job_id = r_job.id
        r_st._lease_token = r_lease
        prev_r = {s.name: s.output for s in video.steps if s.status in ("done", "awaiting_approval") and s.output}
        remux_res = generate_render_step(video=video, prev=prev_r, step=r_st, audio_catalog=catalog)
        assert remux_res["render"]["render_execution_mode"] == "audio_only_remux"
        assert remux_res["render"]["audio_remux"]["reused_captioned"] is True
        assert complete_job(db_session, r_job.id, r_lease, remux_res) is True

        # Both H.264 streams remain bit-exact after Video Bible edit -> AI audio replan -> lossless remux!
        db_session.refresh(video)
        st_map = {s.name: s for s in video.steps}
        assert compute_encoded_stream_hash(Path(st_map["render"].output["video_path"]), stream_kind="video") == orig_uncap_vhash
        assert compute_encoded_stream_hash(Path(st_map["subtitles"].output["captioned_video_path"]), stream_kind="video") == orig_cap_vhash

        # 5. Authoritative generation serving check on /download (even if convenience final_video.mp4 is tampered/outdated!)
        convenience_mp4 = tmp_path / "storage" / str(video.id) / "final_video.mp4"
        convenience_mp4.write_bytes(b"OUTDATED_CONVENIENCE_STUB")
        dl_resp = client.get(f"/videos/{video.id}/download?captioned=false")
        assert dl_resp.status_code == 200
        assert dl_resp.content != b"OUTDATED_CONVENIENCE_STUB"
        assert dl_resp.content == Path(st_map["render"].output["video_path"]).read_bytes()
    finally:
        app.dependency_overrides.clear()


def test_ai_audio_plan_empty_plan_failure_preservation_and_concurrent_edit_rejection(
    db_session, tmp_path, monkeypatch
):
    catalog = _make_test_catalog(tmp_path)
    _, video, steps = _seed_completed_video(db_session, tmp_path / "storage", catalog, monkeypatch)

    # 1. Intentionally empty audio plan `[]` is valid!
    vb_edit = copy.deepcopy(steps["video_bible"].output)
    vb_edit["video_bible"]["audio_direction"]["use_background_music"] = False
    vb_edit["video_bible"]["audio_direction"]["music_cues"] = []
    vb_edit["video_bible"]["audio_direction"]["ambience_approach"] = "Complete silence"
    update_step_content(db_session, video, "video_bible", vb_edit, "Prefer complete silence")
    db_session.refresh(video)

    job = request_audio_plan_regeneration(db_session, video, prompt="Use intentional silence")
    claimed = claim_next_job(db_session, worker_id="w1")
    assert claimed is not None
    c_job, c_lease = claimed

    empty_llm = _QueuedMockLLM([AudioPlanningLLMOutput(audio_intentions=[])])
    monkeypatch.setattr("app.audio.ai_planner.get_llm", lambda task="storyboard": empty_llm)

    db_session.refresh(video)
    sb_st = next(s for s in video.steps if s.name == "storyboard")
    prev_map = {s.name: s.output for s in video.steps if s.status in ("done", "awaiting_approval") and s.output}
    empty_out = generate_storyboard_step(video, prev_map, sb_st)
    assert empty_out["storyboard"]["audio_intentions"] == []
    assert empty_out["storyboard"]["resolved_audio_plan"]["items"] == []
    assert empty_out["meta"]["audio_direction_stale"] is False
    assert complete_job(db_session, c_job.id, c_lease, empty_out) is True

    # 2. Planning failure preserves previous plan AND keeps audio_direction_stale=True!
    vb_edit2 = copy.deepcopy(steps["video_bible"].output)
    vb_edit2["video_bible"]["audio_direction"]["ambience_approach"] = "Stormy rain"
    update_step_content(db_session, video, "video_bible", vb_edit2, "Rain direction")
    db_session.refresh(video)

    prev_plan_before_fail = copy.deepcopy(
        next(s for s in video.steps if s.name == "storyboard").output["storyboard"]["resolved_audio_plan"]
    )
    job2 = request_audio_plan_regeneration(db_session, video)
    job2.max_attempts = 1
    db_session.commit()
    claimed2 = claim_next_job(db_session, worker_id="w1")
    assert claimed2 is not None
    c_job2, c_lease2 = claimed2

    bad_intent = AudioIntention(
        intention_id="bad_anchor",
        asset_type="sfx",
        description="invalid",
        identity_tags=["knock"],
        anchor=AudioTimingAnchor(kind="narration_phrase", narration_phrase="phrase that never existed anywhere"),
        playback=AudioPlaybackIntent(behavior="one_shot"),
    )
    bad_llm = _QueuedMockLLM([AudioPlanningLLMOutput(audio_intentions=[bad_intent]), AudioPlanningLLMOutput(audio_intentions=[bad_intent])])
    monkeypatch.setattr("app.audio.ai_planner.get_llm", lambda task="storyboard": bad_llm)

    db_session.refresh(video)
    sb_st = next(s for s in video.steps if s.name == "storyboard")
    prev_map2 = {s.name: s.output for s in video.steps if s.status in ("done", "awaiting_approval") and s.output}
    with pytest.raises(PipelineError, match="invalid audio intention"):
        generate_storyboard_step(video, prev_map2, sb_st)

    assert fail_job(db_session, c_job2.id, c_lease2, "AI audio planning failed validation") is True
    db_session.refresh(video)
    sb_after_fail = next(s for s in video.steps if s.name == "storyboard")
    assert sb_after_fail.status == "stale"
    assert sb_after_fail.output["meta"]["audio_direction_stale"] is True
    assert "_pending_audio_plan_regeneration" not in sb_after_fail.output
    assert sb_after_fail.output["storyboard"]["resolved_audio_plan"] == prev_plan_before_fail

    # 3. Concurrent Video Bible edit while AI audio planning job is in flight -> complete_job rejects superseded output!
    job3 = request_audio_plan_regeneration(db_session, video)
    claimed3 = claim_next_job(db_session, worker_id="w1")
    assert claimed3 is not None
    c_job3, c_lease3 = claimed3

    ok_llm = _QueuedMockLLM([AudioPlanningLLMOutput(audio_intentions=[])])
    monkeypatch.setattr("app.audio.ai_planner.get_llm", lambda task="storyboard": ok_llm)

    db_session.refresh(video)
    sb_st = next(s for s in video.steps if s.name == "storyboard")
    prev_map3 = {s.name: s.output for s in video.steps if s.status in ("done", "awaiting_approval") and s.output}
    in_flight_out = generate_storyboard_step(video, prev_map3, sb_st)

    # Simulate concurrent Video Bible audio_direction mutation BEFORE worker calls complete_job!
    vb_st = next(s for s in video.steps if s.name == "video_bible")
    vb_mut = copy.deepcopy(vb_st.output)
    vb_mut["video_bible"]["audio_direction"]["ambience_approach"] = "Desert windstorm"
    vb_st.output = vb_mut
    db_session.commit()

    assert complete_job(db_session, c_job3.id, c_lease3, in_flight_out) is False
    db_session.refresh(c_job3)
    assert c_job3.status == "cancelled"


def test_aac_remaining_overshoot_accurately_reported_after_bounded_retry(tmp_path):
    """When input exceeds -1.0 dBTP by more than the 3.0 dB bounded single retry clamp, remaining overshoot is reported accurately."""
    sr = 44100
    t = np.arange(sr * 2, dtype=np.float32) / float(sr)
    # Full-scale square wave overshoots AAC by > 3.5 dB even after bounded -3.0 dB single retry
    sig = np.clip(0.99 * np.sign(np.sin(2.0 * math.pi * 440.0 * t)) + 0.3 * np.sin(2.0 * math.pi * 3100.0 * t), -0.99, 0.99).astype(np.float32)
    hot_wav = tmp_path / "very_hot.wav"
    sf.write(str(hot_wav), np.stack([sig, sig], axis=1), sr, subtype="PCM_16")

    svc = AudioRemuxService()
    aac_out = tmp_path / "very_hot.m4a"
    meas, corr_db, attempts, warnings = svc._encode_aac_with_overshoot_guard(
        input_wav=hot_wav,
        output_m4a=aac_out,
        target_duration_seconds=2.0,
        is_mixed=True,
    )
    assert attempts == 2
    assert corr_db == -3.0
    assert meas.true_peak_dbtp is not None and meas.true_peak_dbtp > AAC_TRUE_PEAK_CEILING_DBTP
    assert any("remained slightly above" in w for w in warnings)
    rem_overshoot = round(meas.true_peak_dbtp - AAC_TRUE_PEAK_CEILING_DBTP, 2)
    assert rem_overshoot > 0.0
