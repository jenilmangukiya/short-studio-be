"""Deterministic contract tests for unified creative package generation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.llm.base import BaseLLM
from app.llm.exceptions import LLMValidationError
from app.llm.openai import OpenAILLM
from app.schemas import CreativeDirectionOutput, ProtagonistConfig
from app.steps.creative import (
    CreativeGenerationError,
    CreativeGenerationResponse,
    CreativeMetadataResponse,
    CreativePackage,
    build_creative_prompt,
    build_writer_prompt,
    generate_creative_package,
    creative_components_from_steps,
    project_pipeline_outputs,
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
        self.text_calls = 0
        self.metadata_calls = 0
        self.last_prompt = ""
        self.fail_metadata = False

    @property
    def provider_name(self) -> str:
        return "mock"

    def _execute_text(self, prompt, system_prompt):
        self.calls += 1
        self.text_calls += 1
        self.writer_prompt = prompt
        return self.response.script.narration, 111, 222, 9, "stop"

    def _execute_structured(self, prompt, response_model, system_prompt):
        self.calls += 1
        self.metadata_calls += 1
        self.last_prompt = prompt
        if self.fail_metadata:
            raise RuntimeError("metadata call failed")
        return CreativeMetadataResponse(
            title=self.response.script.title,
            hook=self.response.script.hook,
            claims_to_verify=self.response.script.claims_to_verify,
            creative_direction=self.response.creative_direction,
        ), 123, 456, 78, "stop"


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
    assert version.startswith("creative-v5:")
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
    assert "180 seconds is the recommended maximum" in prompt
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


def test_unified_writer_prompt_prefers_indirect_dialogue_but_preserves_impactful_lines():
    prompt, version = load_creative_prompt_template()

    assert "assume one narrator delivers the entire piece" in prompt
    assert "Prefer indirect speech" in prompt
    assert "Keep a short line of direct dialogue" in prompt
    assert "Do not flatten a scene into an event summary" in prompt
    assert "first-person, third-person, or other perspective" in prompt
    assert version.startswith("creative-v5:")


def test_writer_v2_active_prompt_context_revision_and_provenance():
    llm = _llm()
    previous = "The bell rang twice.\nNobody moved."
    request = "Keep the opening but change the last line."
    package = generate_creative_package(
        topic="The bell", description="Aim for 60 to 75 seconds.",
        channel_name="After School", channel_niche="Mysteries",
        channel_settings={"storytelling_preferences": "Quiet humor", "voice_speed": 1.1},
        visual_style_snapshot={"category": "illustrated_2d", "prompt": "private style rules"},
        previous_package={"script": {"narration": previous}, "meta": {"writer_prompt_version": "writer-v1:old"}},
        revision_instruction=request, llm=llm,
    )
    prompt = llm.writer_prompt
    references = Path("app/prompts/creative_writer_v2_references.md").read_text(encoding="utf-8").rstrip()
    assert prompt.startswith("version: creative-writer-v2")
    assert references and prompt.count(references) == 1
    assert "{{" not in prompt and "}}" not in prompt
    assert "private style rules" not in prompt
    for value in ("The bell", "Aim for 60 to 75 seconds.", "After School", "Mysteries",
                  "Quiet humor", "2D illustrated visuals", "1.1", "30 seconds", "180 seconds",
                  previous, request):
        assert value in prompt
    assert previous not in llm.last_prompt and request not in llm.last_prompt
    version = "writer-v2:" + hashlib.sha256(prompt.encode()).hexdigest()[:8]
    assert package.meta["writer_prompt_version"] == version
    assert package.meta["prompt_version"].startswith(version + "+creative-metadata-v1:")
    assert llm.text_calls == llm.metadata_calls == 1


def test_writer_reference_changes_affect_fingerprint_and_reject_placeholders(tmp_path, monkeypatch):
    path = tmp_path / "references.md"
    monkeypatch.setattr("app.steps.creative.WRITER_REFERENCES_PATH", path)
    path.write_text("First example.")
    _, first = build_writer_prompt(topic="The bell")
    path.write_text("Edited example.")
    prompt, second = build_writer_prompt(topic="The bell")
    assert "Edited example." in prompt and first != second
    path.write_text("{{UNRESOLVED}}")
    with pytest.raises(CreativeGenerationError, match="unresolved"):
        build_writer_prompt(topic="The bell")


def test_writer_format_failure_stops_before_metadata():
    llm = _llm()
    llm.response.script.narration += " [Pause]"
    with pytest.raises(CreativeGenerationError, match="technical validation"):
        generate_creative_package(topic="The bell", llm=llm)
    assert llm.text_calls == 1 and llm.metadata_calls == 0


def test_two_pass_generation_returns_verbatim_narration_and_shared_metadata():
    llm = _llm()
    llm.response.script.narration += "\n"
    package = generate_creative_package(
        topic="The silver door",
        description="An original fictional mystery.",
        llm=llm,
    )
    assert llm.calls == 2
    assert llm.text_calls == 1 and llm.metadata_calls == 1
    assert isinstance(package, CreativePackage)
    assert isinstance(package.script, ScriptOutput)
    assert isinstance(package.creative_direction, CreativeDirectionOutput)
    assert package.script.narration.startswith(package.script.hook)
    assert package.script.narration == llm.response.script.narration
    assert package.meta["attempts"] == 2
    assert package.meta["provider"] == "mock"
    assert package.meta["model"] == "test-model"
    assert package.meta["input_tokens"] == 234
    assert package.meta["output_tokens"] == 678
    assert package.meta["reasoning_tokens"] == 87
    assert package.meta["writer_reasoning_tokens"] == 9
    assert package.meta["writer_input_tokens"] == 111
    assert package.meta["metadata_input_tokens"] == 123
    assert package.meta["estimated_duration_seconds"] == estimate_spoken_duration_seconds(package.script.narration)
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


def test_automatic_duration_still_rejects_narration_below_minimum():
    llm = _llm(word_count=20)
    with pytest.raises(CreativeGenerationError, match="below the supported 30-second minimum"):
        generate_creative_package(topic="A story", llm=llm)
    assert llm.text_calls == 1 and llm.metadata_calls == 0


def test_automatic_duration_over_180_preserves_script_and_warns_without_regeneration():
    llm = _llm(word_count=500)
    package = generate_creative_package(topic="A story", llm=llm)

    assert package.meta["estimated_duration_seconds"] > 180
    assert package.script.narration == llm.response.script.narration
    assert package.creative_direction.resolved_target_duration == 180
    assert any("recommended 180-second limit" in warning and "continue with this script" in warning
               for warning in package.warnings)
    assert llm.text_calls == 1 and llm.metadata_calls == 1


def test_manual_duration_is_authoritative_and_retains_existing_tolerance():
    llm = _llm(word_count=145, recommended=120)
    package = generate_creative_package(
        topic="A short story",
        duration_mode="manual",
        target_duration=60,
        llm=llm,
    )
    assert "manual target of 60 seconds" in llm.writer_prompt
    assert package.creative_direction.resolved_target_duration == 60
    assert package.meta["target_duration_seconds"] == 60
    assert package.meta["estimated_duration_seconds"] != 60
    assert package.meta["resolved_duration_seconds"] == 60
    assert llm.calls == 2


def test_manual_duration_rejects_invalid_target_before_call():
    llm = _llm()
    with pytest.raises(CreativeGenerationError, match="between 30 and 180"):
        generate_creative_package(topic="A story", duration_mode="manual", target_duration=20, llm=llm)
    assert llm.calls == 0


def test_hook_mismatch_fails_without_retry_or_second_generation():
    llm = _llm(hook="A completely different opening.")
    llm.response.script.hook = "The narration does not begin this way."
    with pytest.raises(CreativeGenerationError, match="begin with the complete hook"):
        generate_creative_package(topic="A story", llm=llm)
    assert llm.text_calls == 1 and llm.metadata_calls == 1


def test_metadata_failure_stops_without_package_and_exposes_retry_repeats_writer_cost():
    llm = _llm()
    llm.fail_metadata = True
    with pytest.raises(RuntimeError, match="metadata call failed"):
        generate_creative_package(topic="A story", llm=llm)
    # The stage returns no package; a normal queue retry re-enters it and reruns Writer.
    assert llm.text_calls == 1
    assert llm.metadata_calls == 1


def test_retry_after_metadata_failure_repeats_writer_request_and_cost():
    llm = _llm()
    llm.fail_metadata = True
    with pytest.raises(RuntimeError):
        generate_creative_package(topic="A story", llm=llm)
    llm.fail_metadata = False
    package = generate_creative_package(topic="A story", llm=llm)
    assert package.script.narration == llm.response.script.narration
    assert llm.text_calls == 2
    assert llm.metadata_calls == 2


def test_invalid_metadata_schema_fails_without_correction_call():
    class InvalidCountingLLM(CountingLLM):
        def _execute_structured(self, prompt, response_model, system_prompt):
            self.calls += 1
            self.metadata_calls += 1
            return {"title": "missing required fields"}, 10, 5, None, "stop"

    llm = InvalidCountingLLM(_llm().response)
    with pytest.raises(LLMValidationError, match="failed validation"):
        generate_creative_package(topic="A story", llm=llm)
    assert llm.text_calls == 1 and llm.metadata_calls == 1


def test_metadata_schema_rejects_attempt_to_return_or_rewrite_narration():
    class NarrationReturningLLM(CountingLLM):
        def _execute_structured(self, prompt, response_model, system_prompt):
            self.calls += 1
            self.metadata_calls += 1
            return {
                "title": "Title", "hook": "The silver door opened at noon.",
                "claims_to_verify": [], "creative_direction": _direction().model_dump(),
                "narration": "rewritten text",
            }, 10, 5, None, "stop"

    llm = NarrationReturningLLM(_llm().response)
    with pytest.raises(LLMValidationError, match="extra_forbidden"):
        generate_creative_package(topic="A story", llm=llm)
    assert llm.text_calls == 1 and llm.metadata_calls == 1


def test_openai_adapter_sends_strict_metadata_schema_without_narration_field():
    import httpx
    from openai import OpenAI

    response_content = json.dumps({
        "title": "The Silver Door",
        "hook": "The silver door opened at noon.",
        "claims_to_verify": [],
        "creative_direction": _direction().model_dump(mode="json"),
    })
    captured = {}

    def handle(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "chatcmpl-test", "object": "chat.completion", "created": 1,
            "model": "test-model",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": response_content,
            }}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46},
        }, request=request)

    transport = httpx.MockTransport(handle)
    client = OpenAI(
        api_key="unit-test-only", base_url="https://api.openai.com/v1",
        http_client=httpx.Client(transport=transport), max_retries=0,
    )
    llm = OpenAILLM("test-model", api_key="unit-test-only", max_output_tokens=2048)
    llm._client = client
    try:
        result = llm.generate_structured_once(
            prompt="metadata-only test prompt", response_model=CreativeMetadataResponse,
            task="creative_direction",
        )
    finally:
        client.close()

    body = captured["body"]
    response_format = body["response_format"]
    schema = response_format["json_schema"]["schema"]
    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["strict"] is True
    assert "narration" not in schema["properties"]
    assert "title" in schema["required"] and "hook" in schema["required"]
    assert body["messages"][-1]["content"] == "metadata-only test prompt"
    assert result.output.title == "The Silver Door"
    assert result.input_tokens == 12 and result.output_tokens == 34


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


@pytest.mark.parametrize("topic,description", [
    ("A fictional town where nobody can sleep", "Reveal an earned cause and resolution."),
    ("Why metal feels colder than wood", "Explain the real mechanism and distinguish uncertainty."),
])
def test_writer_prompt_adapts_fiction_and_factual_topics(topic, description):
    llm = _llm()
    generate_creative_package(topic=topic, description=description, llm=llm)
    assert "Fiction" in llm.writer_prompt
    assert "Factual and educational" in llm.writer_prompt
    assert topic in llm.writer_prompt
    assert description in llm.writer_prompt


def test_metadata_prompt_contains_finished_narration_and_forbids_rewriting():
    llm = _llm()
    package = generate_creative_package(topic="A story", llm=llm)
    assert package.script.narration == llm.response.script.narration
    assert package.script.narration in llm.last_prompt
    assert "Do not return or rewrite the full narration" in llm.last_prompt
    assert "hook must copy the narration's opening verbatim" in llm.last_prompt
    assert "hook is the only narration excerpt to include" in llm.last_prompt
    assert "Do not return, quote, edit, or rewrite the narration" not in llm.last_prompt
    assert "narration" not in CreativeMetadataResponse.model_fields


def test_legacy_eight_stage_script_and_direction_rows_remain_readable():
    script = _script(145).model_dump()
    direction = _direction().model_dump()
    steps = [
        SimpleNamespace(name="script", output={"script": script}),
        SimpleNamespace(name="creative_direction", output={"creative_direction": direction}),
    ]
    legacy_script, legacy_direction = creative_components_from_steps(steps)
    assert legacy_script == script
    assert legacy_direction == direction
    outputs = {"script": {"legacy": True}, "creative_direction": {"legacy": True}}
    assert project_pipeline_outputs(outputs) == outputs
