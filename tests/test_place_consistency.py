"""Scenes set in the same place must share one look, without extra paid regeneration."""

import copy
import uuid

import pytest

from app.config import settings
from app.images.mock import MockImageProvider
from app.models import Video, VideoStep
from app.steps.images import generate_images_step
from app.steps.prompt_compose import recompute_final_prompts
from app.styles import get_style

STYLE = "stylized_2d_narrative"
BEIGE = "warm beige plaster walls, thin gold trim"
SAME_PLACE = "shows this same place"


def _beat(beat_id, place, **extra):
    return {
        "id": beat_id,
        "image_strategy": "new_image",
        "shot_type": "wide",
        "visual_technique": "cinematic_illustration",
        "visual_description": f"A quiet moment for {beat_id} in the frame.",
        "entity_bindings": {"environment_id": place},
        **extra,
    }


def _prev(beats, gallery_colors=BEIGE, scene_environment=None):
    bible = {
        "entities": {
            "environments": [
                {"id": "env_gallery", "name": "Gallery", "spatial_layout": "Broad display wall",
                 "lighting_setup": "Soft light", "environment_type": "interior", "surface_colors": gallery_colors},
                {"id": "env_office", "name": "Office", "spatial_layout": "Small square office",
                 "lighting_setup": "Lamp light", "environment_type": "interior", "surface_colors": "green walls"},
                {"id": "env_valley", "name": "Valley", "spatial_layout": "Open valley with fields",
                 "lighting_setup": "Sun", "environment_type": "exterior", "surface_colors": "dry yellow grass"},
            ],
            "concepts": [{"id": "concept_x", "name": "X", "concept_explained": "x", "visual_analogy": "y"}],
        },
        "art_direction": {},
    }
    scenes = [
        {"index": i, "narration": "Words.", "environment": scene_environment, "visual_beats": [beat]}
        for i, beat in enumerate(beats, start=1)
    ]
    storyboard = {"scenes": scenes}
    recompute_final_prompts(storyboard, video_bible=bible, preset=get_style(STYLE))
    return {"storyboard": {"storyboard": storyboard}, "video_bible": {"video_bible": bible}}


def _prompts(prev):
    scenes = prev["storyboard"]["storyboard"]["scenes"]
    return {b["id"]: b["final_prompt"] for s in scenes for b in s["visual_beats"]}


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    default_id = uuid.uuid4()

    def _run(prev, output=None, video_id=default_id, style=STYLE):
        preset = get_style(style)
        video = Video(id=video_id, topic="t", visual_style_id=preset.id, visual_style_version=preset.version,
                      visual_style_snapshot=preset.model_dump())
        provider = MockImageProvider()
        step = VideoStep(name="images", position=4, output=copy.deepcopy(output))
        result = generate_images_step(video=video, prev=prev, step=step, image_provider=provider)
        return result, provider

    return _run


def _sources(result):
    items = result["images"]["items"]
    by_file = {it["file"]: it["beat_id"] for it in items}
    return {it["beat_id"]: [by_file.get(f, f) for f in it.get("reference_images") or []] for it in items}


def test_each_place_shares_its_own_first_picture(run):
    result, provider = run(_prev([
        _beat("a1", "env_gallery"), _beat("b1", "env_office"), _beat("a2", "env_gallery"),
        _beat("none", None), _beat("b2", "env_office"),
    ]))
    assert _sources(result) == {"a1": [], "b1": [], "a2": ["a1"], "none": [], "b2": ["b1"]}
    assert [SAME_PLACE in c["prompt"] for c in provider.call_history] == [False, False, True, False, True]
    # The saved prompt stays the storyboard's own prompt.
    assert all(SAME_PLACE not in it["prompt"] for it in result["images"]["items"])


def test_nothing_is_shared_between_videos(run):
    prev = _prev([_beat("a1", "env_gallery")])
    run(prev, video_id=uuid.uuid4())
    result, _ = run(prev, video_id=uuid.uuid4())
    assert _sources(result) == {"a1": []}


def test_close_ups_diagrams_and_rooms_inside_outdoor_places_are_not_sources(run):
    result, _ = run(_prev([
        _beat("close", "env_gallery", shot_type="close-up"),
        _beat("wide", "env_gallery"),
        _beat("later", "env_gallery"),
        _beat("cabin", "env_valley", visual_description="Two people wait inside the cabin together."),
        _beat("valley", "env_valley"),
        _beat("diagram", "env_valley", visual_technique="diagram",
              entity_bindings={"environment_id": "env_valley", "concept_id": "concept_x"}),
    ]))
    assert _sources(result) == {
        "close": [], "wide": [], "later": ["wide"], "cabin": [], "valley": [], "diagram": [],
    }


def test_rerun_and_single_change_do_not_regenerate_other_pictures(run):
    prev = _prev([_beat("a1", "env_gallery"), _beat("a2", "env_gallery"), _beat("a3", "env_gallery")])
    first, _ = run(prev)
    _, provider = run(prev, output=first)
    assert provider.call_history == []

    changed = copy.deepcopy(prev)
    changed["storyboard"]["storyboard"]["scenes"][0]["visual_beats"][0]["final_prompt"] += " Changed."
    second, provider = run(changed, output=first)
    assert len(provider.call_history) == 1
    kept = first["images"]["items"][1]["file"]
    assert second["images"]["items"][0]["reference_images"] == [kept]


def test_new_colors_do_not_copy_an_outdated_picture(run):
    beats = [_beat("a1", "env_gallery"), _beat("a2", "env_gallery")]
    first, _ = run(_prev(beats))
    second, provider = run(_prev(beats, gallery_colors="dark blue walls"), output=first)
    assert len(provider.call_history) == 2
    assert _sources(second) == {"a1": [], "a2": ["a1"]}


def test_style_without_reference_support_stays_unchanged(run):
    result, provider = run(_prev([_beat("a1", "env_gallery"), _beat("a2", "env_gallery")]), style="legacy_default")
    assert all(c["reference_images"] is None for c in provider.call_history)
    assert not any("sample picture" in w for w in result["warnings"])


def test_missing_style_sample_is_reported_until_it_exists(run, tmp_path):
    prev = _prev([_beat("a1", "env_gallery")])
    result, _ = run(prev)
    assert any("sample picture is missing" in w for w in result["warnings"])

    sample = tmp_path / get_style(STYLE).assets.style_benchmark
    sample.parent.mkdir(parents=True)
    sample.write_bytes(b"sample")
    result, _ = run(prev)
    assert not any("sample picture is missing" in w for w in result["warnings"])


@pytest.mark.parametrize("style", [STYLE, "legacy_default"])
def test_fixed_colors_are_in_every_shot_and_palette_is_accent_only(style):
    prev = _prev([_beat("wide", "env_gallery"), _beat("close", "env_gallery", shot_type="close-up"), _beat("none", None)])
    storyboard = prev["storyboard"]["storyboard"]
    bible = prev["video_bible"]["video_bible"]
    bible["art_direction"]["primary_palette_hex"] = ["#E91E63"]
    recompute_final_prompts(storyboard, video_bible=bible, preset=get_style(style))
    prompts = _prompts(prev)
    for beat_id in ("wide", "close"):
        assert BEIGE in prompts[beat_id]
        assert "never for walls" in prompts[beat_id]
    assert "never for walls" not in prompts["none"]


def test_the_pictures_own_place_wins_over_scene_text():
    beats = [_beat("office", "env_office"), _beat("gallery", "env_gallery")]
    text = "Office interior, followed by a flashback to the museum."
    prompts = _prompts(_prev(beats, scene_environment=text))
    assert "green walls" in prompts["office"] and "beige" not in prompts["office"]
    assert BEIGE in prompts["gallery"] and "followed by" not in prompts["gallery"]


def test_places_without_fixed_colors_keep_their_old_prompt():
    prompt = _prompts(_prev([_beat("a1", "env_gallery")], gallery_colors=""))["a1"]
    assert "Fixed colors" not in prompt
    assert "Color palette: #FFFFFF" in prompt
