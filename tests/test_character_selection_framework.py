"""Tests for balanced character and subject selection framework in Creative Direction."""

import pytest
from app.schemas import CreativeDirectionOutput, EmotionalBeat, ProtagonistConfig
from app.steps.creative_direction import (
    HUMAN_SENSORY_TOPIC_REGEX,
    PROMPT_FILE_PATH,
    build_creative_direction_prompt,
    load_prompt_template,
    validate_creative_direction,
)


def _make_sample_cd(
    human_presence="single",
    archetype_summary="A relatable adult sleeper",
    topic_summary="Explaining the hypnic jerk during sleep onset",
) -> CreativeDirectionOutput:
    return CreativeDirectionOutput(
        format_archetype="explainer_myth_bust",
        storytelling_angle="Contrasting the fear of falling with the brain's sleep onset reflex",
        central_thesis=topic_summary,
        tone="Curious, reassuring, and engaging",
        visual_genre="styled_3d",
        protagonist_config=ProtagonistConfig(
            human_presence=human_presence,
            archetype_summary=archetype_summary if human_presence != "none" else None,
        ),
        emotional_progression=[
            EmotionalBeat(phase="hook", target_emotion="Curiosity and recognition", visual_intent="Show the sudden jolt"),
            EmotionalBeat(phase="setup", target_emotion="Calmness", visual_intent="Show settling in bed"),
            EmotionalBeat(phase="complication", target_emotion="Sudden surprise", visual_intent="Show falling sensation"),
            EmotionalBeat(phase="reveal", target_emotion="Clarity", visual_intent="Show brain mechanism"),
            EmotionalBeat(phase="resolution", target_emotion="Reassurance", visual_intent="Show peaceful sleeper"),
        ],
        creative_constraints=["Keep consistent bedroom lighting", "No supernatural imagery"],
    )


# ==============================================================================
# 1. Advisory Soft-Check Warnings
# ==============================================================================

def test_advisory_warning_triggers_on_human_sensory_topic_with_no_character():
    """When a topic involves human sleep/sensory reflexes but human_presence='none', emit advisory warning."""
    sensory_topics = [
        "Why Do We Sometimes Feel Like We're Falling Just Before Falling Asleep?",
        "What Causes a Hypnic Jerk?",
        "Why Do People Yawn When Someone Else Yawns?",
        "Why do we dream every night?",
        "What causes sleep paralysis?",
        "Why do you get an intense brain freeze from ice cream?",
        "Why do we get goosebumps when we are cold or scared?",
    ]

    cd_none = _make_sample_cd(human_presence="none")

    for topic in sensory_topics:
        warnings = validate_creative_direction(cd_none, topic=topic)
        assert any("human physical or sensory experience" in w.lower() for w in warnings), (
            f"Expected advisory warning for topic '{topic}' with human_presence='none'"
        )


def test_advisory_warning_does_not_trigger_when_character_is_provided():
    """When human_presence is 'single' with archetype summary, no advisory warning is produced."""
    topic = "Why Do We Sometimes Feel Like We're Falling Just Before Falling Asleep?"
    cd_single = _make_sample_cd(human_presence="single", archetype_summary="A relatable adult sleeper in simple sleepwear")

    warnings = validate_creative_direction(cd_single, topic=topic)
    assert not any("human physical or sensory experience" in w.lower() for w in warnings)


def test_advisory_warning_does_not_trigger_on_non_sensory_topics_with_no_character():
    """Mechanical, cosmic, chemical, and animal topics with human_presence='none' must NOT trigger sensory warnings."""
    non_sensory_topics = [
        "Why Do Airplane Windows Have a Tiny Hole?",
        "5 Mind Blowing Facts About Black Holes",
        "Why Honey Never Spoils in Ancient Tombs",
        "How a Mechanical Watch Escapement Works",
        "Why Ice Is Actually Slippery",
        "Why Do Cats Always Land on Their Feet?",
    ]

    for topic in non_sensory_topics:
        cd_none = _make_sample_cd(
            human_presence="none",
            topic_summary=f"Scientific principles behind {topic}",
        )
        warnings = validate_creative_direction(cd_none, topic=topic)
        assert not any("human physical or sensory experience" in w.lower() for w in warnings), (
            f"False positive advisory warning on non-sensory topic: '{topic}'"
        )


# ==============================================================================
# 2. Balanced Selection Prompt Guidance & Faceless Video Clarification
# ==============================================================================

def test_creative_direction_prompt_template_contains_balanced_framework():
    """Verify creative_direction.md contains the positive guidelines and faceless video clarification."""
    rules_text, _ = load_prompt_template()
    assert rules_text.startswith("version: creative-direction-v11")
    assert "Creative Reference Examples" in rules_text

    # 1. Balanced character selection guidelines
    assert "Decide from the subject or fictional premise, not from topic category alone" in rules_text
    assert "Use a person or group when their actions, choices, or experience" in rules_text
    assert "Use an animal subject when the animal's behavior or body is central" in rules_text
    assert "Use no human character when objects, systems, environments, or scientific concepts" in rules_text

    # 2. Faceless video clarification
    assert "A faceless video means the creator or host does not appear as a live talking-head presenter" in rules_text
    assert "It does not prohibit relevant people or animals" in rules_text

    # Historical and other topic categories do not force a character or archetype.
    assert "For factual subjects, do not invent people or unsupported biographical details" in rules_text
    assert "fictional treatments may use invented characters" in rules_text
    assert "If no character is useful, set `archetype_summary` to null" in rules_text
    assert "recommend a natural duration" in rules_text
    assert "natural duration that gives the most engaging version of this subject" in rules_text
    assert "Do not stretch a simple topic or compress a rich one into a bare summary" in rules_text
    assert "engaging viewer experience through meaningful progression and a worthwhile payoff" in rules_text
    assert "meaningful facts, discoveries, actions, or consequences" in rules_text
    assert "what deserves time" in rules_text
    assert "A broad topic label alone is not a creative decision" in rules_text
    assert "central thesis as internal planning context, not a required line or conclusion" in rules_text
    assert "curiosity, amazement, an emotional experience, or narrative satisfaction" in rules_text
    assert "descriptions are a flexible vocabulary, not topic-category rules or templates" in rules_text


def test_build_creative_direction_prompt_uses_template_character_guidance_only():
    """Character selection rules stay canonical in the prompt template, not duplicated at runtime."""
    rules_text, _ = load_prompt_template()
    prompt = build_creative_direction_prompt(
        rules_text=rules_text,
        topic="Why Do We Yawn When We See Others Yawn?",
        description="A faceless video about contagious yawning.",
    )

    assert "Use a person or group when their actions, choices, or experience" in prompt
    assert "Apply the balanced character and subject selection guidelines" not in prompt
    assert "strongly consider defining a relatable human character/subject" not in prompt
    assert "Return a CreativeDirectionOutput that conforms to the schema." in prompt


def test_creative_direction_resolves_shared_storytelling_references():
    rules_text, prompt_id = load_prompt_template()
    references = PROMPT_FILE_PATH.with_name("storytelling_references.md").read_text(encoding="utf-8").rstrip()

    assert "{{STORYTELLING_REFERENCES}}" not in rules_text
    assert references in rules_text
    assert prompt_id.startswith("cd-rules-")
    assert "creative quality benchmarks, not templates or factual sources" in rules_text
    assert "Follow the approved treatment and keep the story, characters, setting, and wording original." in rules_text
    for title in (
        "Every Time Someone Says Your Name, You Get $1",
        "The Ocean Pulls Back",
        "The Stairs to Heaven",
        "Capture the Flag vs. Forest Things",
        "Every Tuesday at Noon, the Floor Turns Into Lava",
        "The Stairs That Catch Thieves",
    ):
        assert f"### {title}" in rules_text


def test_creative_direction_runtime_builder_has_no_educational_or_category_duration_injection():
    rules_text, _ = load_prompt_template()
    prompt = build_creative_direction_prompt(
        rules_text=rules_text,
        topic="A historical con artist",
        description="Tell it as a suspenseful story.",
        channel_name="History Facts",
    )

    assert "educational depth" not in prompt
    assert "30-45s for quick curious facts" not in prompt
    assert "80-110s for multi-stage dilemmas" not in prompt
    assert "natural duration for the requested treatment" in prompt
    assert "priority over adaptive defaults" in prompt
    assert "descriptive; user creative notes take priority" in prompt


# ==============================================================================
# 3. Topic Category Representation Tests
# ==============================================================================

@pytest.mark.parametrize(
    "topic,expected_char_count,expected_archetype",
    [
        (
            "Why Do We Sometimes Feel Like We're Falling Just Before Falling Asleep?",
            "single",
            "A relatable adult sleeper",
        ),
        (
            "Why Do Cats Always Land on Their Feet?",
            "single",
            "An agile domestic cat demonstrating the righting reflex",
        ),
        (
            "Why Do Airplane Windows Have a Tiny Hole?",
            "none",
            None,
        ),
        (
            "5 Mind Blowing Facts About Black Holes",
            "none",
            None,
        ),
        (
            "Why Honey Never Spoils in Ancient Tombs",
            "none",
            None,
        ),
    ],
)
def test_topic_category_model_conformance(topic, expected_char_count, expected_archetype):
    """Verify that CreativeDirectionOutput parses and validates cleanly across all topic archetypes."""
    cd = _make_sample_cd(
        human_presence=expected_char_count,
        archetype_summary=expected_archetype,
        topic_summary=f"Core explanation for: {topic}",
    )
    assert cd.protagonist_config.human_presence == expected_char_count
    if expected_char_count != "none":
        assert cd.protagonist_config.archetype_summary == expected_archetype
    else:
        assert cd.protagonist_config.archetype_summary is None

    warnings = validate_creative_direction(cd, topic=topic)
    assert len(warnings) == 0
