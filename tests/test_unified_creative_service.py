"""Deterministic contract tests for unified creative package generation."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.llm.base import BaseLLM
from app.llm.exceptions import LLMValidationError
from app.schemas import CreativeDirectionOutput, ProtagonistConfig
from app.steps.creative import (
    CreativeGenerationError,
    CreativeGenerationResponse,
    CreativePackage,
    build_creative_prompt,
    generate_creative_package,
    load_creative_prompt_template,
)
from app.steps.duration import MAX_ALLOWED_DURATION_SECONDS, MIN_ALLOWED_DURATION_SECONDS
from app.steps.script import ScriptOutput, estimate_spoken_duration_seconds
from app.steps.storyboard import build_storyboard_prompt, load_prompt_template as load_storyboard_prompt
from app.steps.video_bible import build_video_bible_prompt, load_prompt_template as load_video_bible_prompt


def _script(word_count: int, hook: str = "The silver door opened at noon.") -> ScriptOutput:
    remaining = max(0, word_count - len(hook.split()))
    narration = hook + " " + " ".join(f"detail{index}" for index in range(remaining))
    return ScriptOutput(
        title="The Silver Door",
        hook=hook,
        narration=narration,
        claims_to_verify=["The narration makes a checkable claim."],
    )


def _direction(recommended: int = 60) -> CreativeDirectionOutput:
    return CreativeDirectionOutput(
        format_archetype="narrative_story",
        storytelling_angle="A door opens and changes the town's plans.",
        central_thesis="A small discovery changes what people expect.",
        tone="curious and warm",
        protagonist_config=ProtagonistConfig(
            human_presence="single", archetype_summary="A curious resident who finds the door."
        ),
        creative_constraints=["Keep the narration's events and visuals aligned."],
        recommended_duration_seconds=recommended,
        resolved_target_duration=recommended,
        duration_rationale="A short story has room for discovery and payoff.",
    )


class CountingLLM(BaseLLM):
    def __init__(self, response: CreativeGenerationResponse):
        super().__init__(model="test-model", max_output_tokens=2048)
        self.response = response
        self.calls = 0
        self.last_prompt = ""

    @property
    def provider_name(self) -> str:
        return "mock"

    def _execute_text(self, prompt, system_prompt):  # pragma: no cover - not used
        raise AssertionError("unified creative service must use structured output")

    def _execute_structured(self, prompt, response_model, system_prompt):
        self.calls += 1
        self.last_prompt = prompt
        return self.response, 123, 456, 78, "stop"


def _llm(word_count: int = 145, recommended: int = 60, hook: str = "The silver door opened at noon.") -> CountingLLM:
    return CountingLLM(
        CreativeGenerationResponse(script=_script(word_count, hook), creative_direction=_direction(recommended))
    )


def test_v4_prompt_includes_new_references_once_and_preserves_boundaries_and_user_notes():
    template, version = load_creative_prompt_template()
    legacy_visual = "LEGACY_VISUAL_RULES_MUST_NOT_REACH_CREATIVE"
    private_render_rule = "PRIVATE_RENDER_ANATOMY_RULE"
    references = Path("app/prompts/creative_v4_references.md").read_text(encoding="utf-8").rstrip()
    prompt = build_creative_prompt(
        template,
        topic="A village receives letters from tomorrow",
        description="Make the mystery funny, but keep the science accurate.",
        channel_name="Curious Stories",
        channel_niche="Everyday mysteries",
        channel_settings={
            "voice_speed": 1.1,
            "voice": "am_adam",
            "subtitle_style": "clean_cinematic",
            "image_budget_usd": 100,
            "visual_style": legacy_visual,
            "storytelling_preferences": "Keep explanations curious and accessible.",
        },
        visual_style_id="stylized_2d_narrative",
        visual_style_snapshot={
            "id": "stylized_2d_narrative",
            "category": "illustrated_2d",
            "rules": {"character_anatomy": private_render_rule},
            "assets": {"style_benchmark": "/private/reference.png"},
            "render_profile": {"default_transition": "private-transition"},
        },
        duration_mode="auto",
        voice_speed=1.1,
    )
    assert version.startswith("creative-v4:")
    assert prompt.count(references) == 1
    for reference_title in (
        "The Town Where Things Warn You Before Breaking",
        "The Door in the Middle of Nowhere",
        "Why Metal Feels Colder Than Wood",
    ):
        assert prompt.count(reference_title) == 1
    for retired_title in (
        "Every Time Someone Says Your Name, You Get $1",
        "The Ocean Pulls Back",
        "The Stairs to Heaven",
        "Capture the Flag vs. Forest Things",
        "Every Tuesday at Noon, the Floor Turns Into Lava",
        "The Stairs That Catch Thieves",
    ):
        assert retired_title not in prompt
    assert "makes interesting ideas come alive through natural spoken narration" in prompt
    assert "meaningful new question" in prompt
    assert "When written signs, messages, receipts, or labels matter" in prompt
    assert "logical consistency, and first-listen comprehension" in prompt
    assert "Fiction may invent characters and events" in prompt
    assert "keep its factual explanations accurate" in prompt
    assert "Make the mystery funny" in prompt
    assert "30 through 180 seconds" in prompt
    assert "Voice speed for the application's spoken-duration estimate: 1.1" in prompt
    assert "Keep explanations curious and accessible." in prompt
    assert '"selected_visual_medium": "2D illustrated visuals"' in prompt
    assert legacy_visual not in prompt
    assert private_render_rule not in prompt
    for excluded in ("visual_style_snapshot", "subtitle_style", "image_budget_usd", "voice\": \"am_adam"):
        assert excluded not in prompt
    assert "{{" not in prompt


def test_narration_schema_descriptions_support_first_listen_comprehension():
    assert "understandable" in ScriptOutput.model_fields["hook"].description
    narration_description = ScriptOutput.model_fields["narration"].description
    assert "natural spoken language" in narration_description
    assert "understandable progression" in narration_description
    assert "Must begin verbatim with hook" in narration_description
    narrative_plan_description = CreativeDirectionOutput.model_fields["narrative_plan"].description
    assert "backstage description" in narrative_plan_description
    assert "consistent with the narration" in narrative_plan_description


def test_one_structured_call_returns_valid_package_and_shared_metadata():
    llm = _llm()
    package = generate_creative_package(
        topic="The silver door",
        description="An original fictional mystery.",
        llm=llm,
    )
    assert llm.calls == 1
    assert isinstance(package, CreativePackage)
    assert isinstance(package.script, ScriptOutput)
    assert isinstance(package.creative_direction, CreativeDirectionOutput)
    assert package.script.narration.startswith(package.script.hook)
    assert package.meta["attempts"] == 1
    assert package.meta["provider"] == "mock"
    assert package.meta["model"] == "test-model"
    assert package.meta["input_tokens"] == 123
    assert package.meta["output_tokens"] == 456
    assert package.meta["reasoning_tokens"] == 78
    assert package.meta["estimated_duration_seconds"] == estimate_spoken_duration_seconds(
        package.script.narration
    )
    assert package.meta["resolved_duration_seconds"] == package.creative_direction.resolved_target_duration
    assert package.meta["validation_status"] == "passed"


def test_automatic_duration_is_resolved_after_narration_and_updates_existing_fields():
    llm = _llm(word_count=175, recommended=60)
    package = generate_creative_package(topic="An original fictional story", llm=llm)
    estimate = package.meta["estimated_duration_seconds"]
    assert MIN_ALLOWED_DURATION_SECONDS <= estimate <= MAX_ALLOWED_DURATION_SECONDS
    assert package.meta["resolved_duration_seconds"] == round(estimate)
    assert package.creative_direction.recommended_duration_seconds == round(estimate)
    assert package.creative_direction.resolved_target_duration == round(estimate)
    assert "completed narration" in package.creative_direction.duration_rationale


@pytest.mark.parametrize("word_count", [20, 500])
def test_automatic_duration_rejects_narration_outside_supported_bounds(word_count):
    llm = _llm(word_count=word_count)
    with pytest.raises(CreativeGenerationError, match="outside the supported 30–180"):
        generate_creative_package(topic="A story", llm=llm)
    assert llm.calls == 1


def test_manual_duration_is_authoritative_and_retains_existing_tolerance():
    llm = _llm(word_count=145, recommended=120)
    package = generate_creative_package(
        topic="A short story",
        duration_mode="manual",
        target_duration=60,
        llm=llm,
    )
    assert package.creative_direction.resolved_target_duration == 60
    assert package.meta["target_duration_seconds"] == 60
    assert package.meta["estimated_duration_seconds"] != 60
    assert package.meta["resolved_duration_seconds"] == 60
    assert llm.calls == 1


def test_manual_duration_rejects_invalid_target_before_call():
    llm = _llm()
    with pytest.raises(CreativeGenerationError, match="between 30 and 180"):
        generate_creative_package(topic="A story", duration_mode="manual", target_duration=20, llm=llm)
    assert llm.calls == 0


def test_hook_mismatch_fails_without_retry_or_second_generation():
    llm = _llm(hook="A completely different opening.")
    llm.response.script.narration = "The silver door opened at noon. The town gathered."
    with pytest.raises(CreativeGenerationError, match="begin with the complete hook"):
        generate_creative_package(topic="A story", llm=llm)
    assert llm.calls == 1


def test_structured_validation_failure_does_not_trigger_schema_retry():
    class InvalidCountingLLM(CountingLLM):
        def _execute_structured(self, prompt, response_model, system_prompt):
            self.calls += 1
            return {"script": {"title": "missing required fields"}}, 10, 5, None, "stop"

    llm = InvalidCountingLLM(_llm().response)
    with pytest.raises(LLMValidationError, match="failed validation"):
        generate_creative_package(topic="A story", llm=llm)
    assert llm.calls == 1


def test_package_projects_unchanged_downstream_script_and_direction_shapes():
    package = generate_creative_package(topic="The silver door", llm=_llm())
    projected = package.downstream_inputs()
    script_data = projected["script"]["script"]
    direction_data = projected["creative_direction"]["creative_direction"]
    vb_rules, _ = load_video_bible_prompt()
    vb_prompt = build_video_bible_prompt(
        rules_text=vb_rules,
        topic="The silver door",
        script_data=script_data,
        creative_direction_data=direction_data,
    )
    sb_rules, _ = load_storyboard_prompt()
    sb_prompt = build_storyboard_prompt(
        rules_text=sb_rules,
        topic="The silver door",
        script_data=script_data,
        creative_direction_data=direction_data,
        visual_style="stylized_2d_narrative",
    )
    assert package.script.narration in vb_prompt
    assert package.script.narration in sb_prompt
    assert script_data["narration"] == package.script.narration
    assert direction_data["protagonist_config"]["human_presence"] == "single"
    assert projected["script"]["meta"] == package.meta
    assert projected["creative_direction"]["meta"] == package.meta
