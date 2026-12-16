"""Tests for Phase 2: Image prompt composition, context integration, and adaptive visual style."""

import re
from app.steps.prompt_compose import (
    COMPOSITION_RULES,
    MAX_FINAL_PROMPT_LENGTH,
    adapt_visual_style,
    compose_final_prompt,
    recompute_final_prompts,
)


def test_all_metadata_fields_incorporated():
    """Verify that shot_type, camera_angle, focal_point, visual_technique, environment,

    and visual_purpose are not dropped when composing the final prompt.
    """
    scene = {
        "image_prompt": "An advanced silicon processor chip mounted on a circuit board.",
        "uses_anchor": False,
        "shot_type": "close-up",
        "camera_angle": "45-degree angle",
        "focal_point": "intricate copper heat pipes and microscopic circuit traces",
        "visual_technique": "macro-photo",
        "visual_purpose": "Explain high-performance computing hardware requirements",
        "narration": "Because the answer takes powerful computer chips,",
        "environment": "inside an open enterprise server blade chassis",
    }
    style = "Clean 3D render, smooth matte materials"

    prompt = compose_final_prompt(scene, visual_style=style)

    # 1. Subject description present
    assert "An advanced silicon processor chip mounted on a circuit board." in prompt

    # 2. Environment present and not dropped
    assert "Environment: inside an open enterprise server blade chassis." in prompt

    # 3. Visual purpose / concept present
    assert "Visual concept: Explain high-performance computing hardware requirements." in prompt

    # 4. Camera direction with framing and angle present
    assert "Camera direction: close-up shot, 45-degree angle." in prompt

    # 5. Primary focal point present
    assert "Primary focal point: intricate copper heat pipes and microscopic circuit traces." in prompt

    # 6. Visual technique present
    assert "Visual technique: macro-photo." in prompt

    # 7. Style present
    assert "Clean 3D render, smooth matte materials." in prompt

    # 8. Safe vertical framing rules present
    assert COMPOSITION_RULES in prompt

    # 9. Length within budget
    assert len(prompt) <= MAX_FINAL_PROMPT_LENGTH


def test_adaptive_visual_style_removes_pastel_for_real_environment():
    """Verify that generic pastel gradient background is stripped when a real environment is specified."""
    default_style = (
        "Clean 3D render, soft studio lighting, smooth matte materials, "
        "simple pastel gradient background, shallow depth of field"
    )

    # Data center scene
    adapted = adapt_visual_style(
        visual_style=default_style,
        environment="modern data center server hall with blue LED racks",
        shot_type="wide",
        visual_technique="cinematic-photo",
    )

    assert "pastel gradient background" not in adapted
    assert "shallow depth of field" not in adapted
    assert "Clean 3D render" in adapted
    assert "smooth matte materials" in adapted


def test_adaptive_visual_style_preserves_studio_for_abstract_scene():
    """Verify that studio lighting and pastel backdrop are preserved for abstract standalone objects."""
    default_style = (
        "Clean 3D render, soft studio lighting, smooth matte materials, "
        "simple pastel gradient background, shallow depth of field"
    )

    adapted = adapt_visual_style(
        visual_style=default_style,
        environment="",
        shot_type="close-up",
        visual_technique="cinematic-photo",
    )

    assert "simple pastel gradient background" in adapted
    assert "shallow depth of field" in adapted
    assert "Clean 3D render" in adapted


def test_connected_prompt_includes_primary_and_secondary_character_identity_once():
    bible = {
        "art_direction": {"style_family": "illustrated", "visual_genre": "graphic_novel"},
        "entities": {
            "characters": [
                {
                    "id": "rosa",
                    "name": "Rosa",
                    "role": "mother",
                    "visual_anchor": "Adult woman in her thirties with dark hair in a low bun.",
                    "apparel_anchor": "Deep brown coat over a cream top.",
                    "forbidden_mutations": ["Keep her dark low bun", "Do not add glasses"],
                },
                {
                    "id": "ben",
                    "name": "Ben",
                    "role": "young son",
                    "visual_anchor": "Small young boy with short dark hair and childlike limbs.",
                    "apparel_anchor": "Warm yellow coat and charcoal trousers.",
                    "forbidden_mutations": ["Do not age him into a teenager or adult"],
                },
            ],
        },
    }
    beat = {
        "visual_description": "Rosa walks with Ben beside her.",
        "character_state": {"pose_description": "Walking", "action_in_progress": "Leaving town"},
        "entity_bindings": {
            "character_id": "rosa",
            "secondary_character_ids": ["ben", "ben", "missing-character"],
        },
    }

    prompt = compose_final_prompt(beat, video_bible=bible, preset="stylized_2d_narrative")

    assert prompt.count("Rosa (mother)") == 1
    assert prompt.count("Ben (young son)") == 1
    assert "dark hair in a low bun" in prompt
    assert "Deep brown coat over a cream top" in prompt
    assert "short dark hair and childlike limbs" in prompt
    assert "Warm yellow coat and charcoal trousers" in prompt
    assert "Rosa: Keep her dark low bun" in prompt
    assert "Rosa: Do not add glasses" in prompt
    assert "Ben: Do not age him into a teenager or adult" in prompt
    assert "Character state: pose: Walking, action: Leaving town" in prompt
    assert "missing-character" not in prompt


def test_connected_prompt_tolerates_missing_secondary_character_records():
    bible = {
        "entities": {
            "characters": [
                {"id": "known", "name": "Known", "role": "", "visual_anchor": "Recognizable red cap."}
            ]
        }
    }
    beat = {
        "visual_description": "Known stands beside an older friend.",
        "entity_bindings": {
            "character_id": "known",
            "secondary_character_ids": ["absent", "known", "absent"],
        },
    }

    prompt = compose_final_prompt(beat, video_bible=bible)

    assert prompt.count("Subject: Known") == 1
    assert "Recognizable red cap." in prompt
    assert "Subject: absent" not in prompt


def test_connected_prompt_omits_unavailable_primary_record_but_keeps_known_secondary():
    bible = {
        "entities": {
            "characters": [
                {
                    "id": "secondary",
                    "name": "Secondary",
                    "role": "friend",
                    "visual_anchor": "Blue scarf.",
                    "apparel_anchor": "Green jacket.",
                }
            ]
        }
    }
    beat = {
        "entity_bindings": {"character_id": "removed", "secondary_character_ids": ["secondary"]}
    }

    prompt = compose_final_prompt(beat, video_bible=bible, preset="stylized_2d_narrative")

    assert "Secondary" in prompt
    assert "Blue scarf." in prompt
    assert "Green jacket." in prompt
    assert "removed" not in prompt


def test_style_aware_prompt_preserves_partial_legacy_character_fields():
    bible = {
        "entities": {
            "characters": [
                {
                    "id": "legacy",
                    "name": "Legacy character",
                    "visual_summary": "Older saved appearance with a blue scarf.",
                }
            ]
        }
    }

    prompt = compose_final_prompt(
        {"entity_bindings": {"character_id": "legacy"}},
        video_bible=bible,
        preset="stylized_2d_narrative",
    )

    assert "Older saved appearance with a blue scarf." in prompt
    assert "Wearing ." not in prompt


def test_environment_anchor_used_when_scene_environment_is_empty():
    """Verify that environment_anchor provides fallback background context."""
    scene = {
        "image_prompt": "Rows of glowing server blades.",
        "uses_anchor": False,
        "shot_type": "medium",
        "environment": "",  # Empty on scene
    }
    env_anchor = "High-density enterprise data center with cool blue ambient glow."
    style = "Clean 3D render, smooth matte materials"

    prompt = compose_final_prompt(
        scene,
        visual_style=style,
        environment_anchor=env_anchor,
    )

    assert "Environment setting: High-density enterprise data center with cool blue ambient glow." in prompt


def test_recompute_final_prompts_integrates_environment_anchor():
    """Verify recompute_final_prompts updates scenes in-place with environment_anchor."""
    storyboard = {
        "storyboard": {
            "visual_style": "Clean 3D render",
            "subject_anchor": "A glowing quantum processor.",
            "environment_anchor": "Futuristic subterranean laboratory facility.",
            "scenes": [
                {
                    "index": 1,
                    "image_prompt": "Processor resting on testing pedestal.",
                    "uses_anchor": True,
                    "shot_type": "medium",
                    "camera_angle": "eye-level",
                    "focal_point": "quantum processor chip",
                    "visual_technique": "cinematic-photo",
                    "environment": "",
                },
                {
                    "index": 2,
                    "image_prompt": "Overview of lab control consoles.",
                    "uses_anchor": False,
                    "shot_type": "wide",
                    "camera_angle": "high-angle",
                    "focal_point": "monitoring screens",
                    "visual_technique": "cinematic-photo",
                    "environment": "laboratory control room",
                },
            ],
        }
    }

    updated = recompute_final_prompts(storyboard)
    scenes = updated["storyboard"]["scenes"]

    # Scene 1 uses environment_anchor
    assert "Environment setting: Futuristic subterranean laboratory facility." in scenes[0]["final_prompt"]
    assert "A glowing quantum processor." in scenes[0]["final_prompt"]

    # Scene 2 uses explicit environment
    assert "Environment: laboratory control room." in scenes[1]["final_prompt"]
    assert "A glowing quantum processor." not in scenes[1]["final_prompt"]


def test_three_scenes_from_ai_cost_storyboard():
    """Demonstrate actual final prompts produced for three distinct scenes from the AI question cost project."""
    style = "Clean 3D render, soft studio lighting, smooth matte materials, simple pastel gradient background, shallow depth of field"
    env_anchor = "Modern enterprise data center infrastructure with dark metallic surfaces and cool LED status glow."
    subj_anchor = "High-performance enterprise AI accelerator processor with exposed silicon die and copper heat spreader."

    # Scene 1: Hook - AI Query Interface
    scene_1 = {
        "index": 1,
        "narration": "Why does answering one AI question cost so much?",
        "visual_purpose": "Establish curiosity gap with luminous query interface in dark computing space",
        "shot_type": "medium",
        "camera_angle": "slightly low angle",
        "focal_point": "luminous digital prompt query box",
        "visual_technique": "cinematic-photo",
        "environment": "dark modern computing environment with soft blue status illumination",
        "image_prompt": "A glowing holographic query interface floating in a sleek minimalist tech space with subtle computational light pulses",
        "uses_anchor": False,
    }

    prompt_1 = compose_final_prompt(
        scene_1,
        subject_anchor=subj_anchor,
        visual_style=style,
        environment_anchor=env_anchor,
        video_topic="Why AI Questions Cost So Much",
    )

    # Scene 2: Payoff - Powerful Computer Chips
    scene_2 = {
        "index": 2,
        "narration": "Because the answer takes powerful computer chips,",
        "visual_purpose": "Reveal dedicated silicon processor hardware executing massive matrix calculations",
        "shot_type": "close-up",
        "camera_angle": "45-degree angle",
        "focal_point": "intricate copper heat spreader and silicon core",
        "visual_technique": "macro-photo",
        "environment": "open server blade chassis with dense circuit board traces",
        "image_prompt": "An advanced silicon processor chip mounted on a multi-layer server motherboard with copper heat pipes",
        "uses_anchor": True,
    }

    prompt_2 = compose_final_prompt(
        scene_2,
        subject_anchor=subj_anchor,
        visual_style=style,
        environment_anchor=env_anchor,
        video_topic="Why AI Questions Cost So Much",
    )

    # Scene 4: Infrastructure Scale - Data Centers
    scene_4 = {
        "index": 4,
        "narration": "That’s only the start. Companies also pay to build data centers,",
        "visual_purpose": "Show vast physical scale and investment of enterprise data center halls",
        "shot_type": "wide",
        "camera_angle": "low-angle wide perspective",
        "focal_point": "towering server cabinets receding into infinity",
        "visual_technique": "cinematic-photo",
        "environment": "vast enterprise data center facility with endless server rack aisles and overhead cable trays",
        "image_prompt": "Wide architectural view of an expansive data center hall with rows of illuminated server racks and fiber optic cable trays",
        "uses_anchor": False,
    }

    prompt_4 = compose_final_prompt(
        scene_4,
        subject_anchor=subj_anchor,
        visual_style=style,
        environment_anchor=env_anchor,
        video_topic="Why AI Questions Cost So Much",
    )

    # Verifications for Scene 1
    assert "pastel gradient background" not in prompt_1
    assert "Environment: dark modern computing environment with soft blue status illumination." in prompt_1
    assert "Visual concept: Establish curiosity gap with luminous query interface in dark computing space." in prompt_1
    assert "Camera direction: medium shot, slightly low angle." in prompt_1
    assert "Primary focal point: luminous digital prompt query box." in prompt_1
    assert subj_anchor not in prompt_1  # uses_anchor is False

    # Verifications for Scene 2
    assert "pastel gradient background" not in prompt_2
    assert subj_anchor in prompt_2  # uses_anchor is True
    assert "Environment: open server blade chassis with dense circuit board traces." in prompt_2
    assert "Camera direction: close-up shot, 45-degree angle." in prompt_2
    assert "Visual technique: macro-photo." in prompt_2

    # Verifications for Scene 4
    assert "pastel gradient background" not in prompt_4
    assert "shallow depth of field" not in prompt_4  # Wide shot must have deep focus
    assert "Environment: vast enterprise data center facility with endless server rack aisles and overhead cable trays." in prompt_4
    assert "Camera direction: wide shot, low-angle wide perspective." in prompt_4
    assert "Primary focal point: towering server cabinets receding into infinity." in prompt_4
    assert COMPOSITION_RULES in prompt_4


def test_standalone_conceptual_beat_excludes_physical_scene_details():
    """Verify standalone conceptual beats do not inherit physical-scene details like bedding or specific sleeper."""
    bible = {
        "art_direction": {
            "style_family": "cinematic",
            "visual_genre": "styled_3d_cinematic_explainer",
            "rendering_texture": "Tactile cotton weave, softly rumpled bedding, natural skin shading, finely tousled hair, and subtle filmic grain",
            "lighting_philosophy": "Warm bedside key light at 2700K balanced by cool moonlight",
            "primary_palette_hex": ["#263445", "#50677A", "#D8B98A"],
            "negative_anchors": [
                "Keep the same sleeper and bedroom throughout",
                "Keep falling imagery restrained and clearly metaphorical",
                "Do not depict supernatural causes or a stopped heart",
            ],
        },
        "entities": {
            "characters": [
                {
                    "id": "char_sleeper",
                    "name": "The Sleeper",
                    "visual_anchor": "Young adult with tousled dark brown hair",
                    "apparel_anchor": "Simple slate-blue cotton sleep shirt",
                    "forbidden_mutations": ["Never change the slate-blue sleep shirt", "No glasses"],
                }
            ],
            "environments": [
                {
                    "id": "env_bedroom",
                    "name": "Quiet Bedroom",
                    "spatial_layout": "Compact bedroom with bed against wall",
                    "persistent_props": ["Low bed with neutral bedding", "Bedside lamp"],
                }
            ],
            "concepts": [
                {
                    "id": "concept_falling_reflex",
                    "name": "Relaxation Mistaken for Falling",
                    "visual_analogy": "The sleeper gently settles into the bed while a restrained, translucent downward drift suggests falling; a brief pulse of light travels through a simple body silhouette and resolves in a small muscular twitch.",
                    "concept_explained": "As the sleeper drifts off and muscles relax, the brain may briefly interpret the sudden change in bodily sensation as a loss of balance.",
                }
            ],
        },
    }

    # Standalone conceptual beat (concept_id set, char_id and env_id are None)
    beat = {
        "transition_from_previous": "explanatory_cutaway",
        "visual_description": "A translucent downward visual metaphor drifting through abstract space",
        "camera": {
            "shot_type": "medium",
            "camera_angle": "eye_level",
            "focal_point_description": "Translucent downward drift",
        },
        "entity_bindings": {
            "character_id": None,
            "environment_id": None,
            "concept_id": "concept_falling_reflex",
            "object_ids": [],
        },
    }

    prompt = compose_final_prompt(beat, video_bible=bible)

    # 1. Physical bedding, hair, and specific character must be absent
    assert "cotton weave" not in prompt
    assert "rumpled bedding" not in prompt
    assert "tousled hair" not in prompt
    assert "The Sleeper" not in prompt
    assert "slate-blue sleep shirt" not in prompt
    assert "settles into the bed" not in prompt

    # 2. Approved visual style and abstract conceptual elements must be present
    assert "Styled 3d cinematic explainer visual style" in prompt
    assert "subtle filmic grain" in prompt
    assert "single body silhouette" in prompt
    assert "translucent downward drift" in prompt
    assert "no bedroom setting" in prompt

    # 3. Bedroom continuity rule must be omitted from conceptual scene
    assert "Keep the same sleeper and bedroom throughout" not in prompt
    assert "Keep falling imagery restrained and clearly metaphorical" in prompt
