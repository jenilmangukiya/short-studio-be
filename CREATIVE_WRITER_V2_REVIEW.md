# Creative Writer V2 review

## Scope

New Creative runs, including requested revisions and regenerations, use V2. The Writer still delivers plain text for one narrator. Technical checks run before a separate metadata request grounded in that exact text. The metadata schema excludes narration and the existing hook-prefix check remains in force. Approval and all downstream stages are unchanged.

| File | Change |
| --- | --- |
| `app/prompts/creative_writer_v2.md` | Added the active Writer template |
| `app/prompts/creative_writer_v2_references.md` | Added three original demonstrations |
| `app/steps/creative.py` | Switched the Writer path, inserted references once and updated provenance |
| `tests/test_unified_creative_service.py` | Extended mocked generation, revision, validation and fingerprint coverage |
| `PROJECT_CONTEXT.md` | Updated the active prompt reference |
| `CREATIVE_WRITER_V2_REVIEW.md` | Added this review and local prompt snapshot |

## What changed from V1

| Area | V1 | V2 |
| --- | --- | --- |
| Curiosity | Asks for interesting details and a rewarding ending | Selects what to reveal when, lets listeners notice a contradiction and connects choices to consequences |
| Emotion and creativity | Encourages concrete events and reactions | Develops a fictional brief through motives, actions and details that matter later, while protecting exact scripts and factual boundaries |
| Speech | Encourages familiar language, rhythm and indirect dialogue | Adds conversational word order, clear references, contractions and pacing through syntax and punctuation |
| Adaptation | Distinguishes fiction and factual topics | Offers flexible approaches including direct answers, documented history and explicit hypotheticals |
| Refinement | General quality goals | Silent selection and final listening pass within one call, with three examples of different techniques |

These are expected improvements in delivery and engagement. No model outputs were generated or evaluated. The examples could influence length or style. Manual evaluation should compare varied subjects, including the held-out rooftop story, for first-listen clarity, originality, pacing and payoff. Factual grounding still depends on the model and available context.

## Runtime and cost

The synthetic auto project below uses a voice speed of one. The local `build_writer_prompt` result is reproduced in full. The comparison substitutes identical context and duration into the retained V1 file.

| Assembled Writer input | Characters | Rough tokens at four characters each |
| --- | ---: | ---: |
| V1 | 2,425 | 606 |
| V2 | 6,240 | 1,560 |

Allow approximately 954 additional input tokens per Writer request. Multiply that increment by the model's effective per-token input price. Actual tokenization and billing vary. Metadata instructions are unchanged and its input length depends on the finished narration. A successful attempt still makes one text call and one structured call. A queue retry can repeat both. No rewrite or evaluation call was added.

The sample Writer version is `writer-v2:2ddd4ce7`. The first eight SHA-256 hex digits cover the complete assembled text, including examples and any revision suffix. Package provenance combines this identifier with the existing metadata version. The loader reads files per build. No Writer-version cache or automatic invalidation of saved approvals was found. No stored projects were changed.

## Duration and revisions

- Auto honors compatible description timing as prompt guidance. The estimator still determines duration. Under 30 seconds fails before metadata. Above 180 seconds the complete narration is retained with a warning and the resolved duration is capped at 180.
- Manual targets from 30 through 180 seconds take priority. Existing duration tolerances, voice speed handling and word checks remain unchanged. Exact scripts that conflict with validation can still fail.
- The previous narration and trimmed revision request follow the assembled prompt when supplied. V2 asks for scoped edits. Metadata receives the resulting narration. Legacy separate direction and script handlers remain unchanged.

## Verification

130 tests passed locally using mocked generation and isolated test settings. Coverage includes active reference injection, context, duration, revisions, hash changes, unresolved placeholders, plain-text preservation, technical rejection before metadata, immutable metadata, hook mismatch, call counts, lifecycle and legacy compatibility.

```sh
.venv/bin/python -m pytest -q tests/test_{unified_creative_service,unified_creative_lifecycle,phase1d_storytelling_and_duration,phase2_script_correctness,script_step,prompt_composition,creative_and_bible_steps}.py --tb=short
```

The full backend suite was skipped because it includes media generation. No paid calls, video production or live provider checks were performed.

## Rollback

In `app/steps/creative.py`, point `WRITER_PROMPT_PATH` back to `creative_writer_v1.md`, remove `WRITER_REFERENCES_PATH` and the reference validation and substitution block immediately after reading the template, and restore the `writer-v1:` digest prefix. Keep duration, context and revision assembly intact. Restore the active reference in project context and adjust V2-specific tests for the rollback. Restart workers after deployment. Existing packages require no migration or regeneration.

## Complete V2 template

```text
version: creative-writer-v2

Tell this to one person who can hear it only once. Follow the user's creative instructions over channel preferences and storytelling defaults. Keep the requested tone and perspective. Preserve an exact script verbatim and respect the limits of a faithful adaptation. On revision, apply the requested changes and preserve unaffected material.

## Find the story
Before writing, silently decide what's worth staying for and what the listener should feel or understand by the end. Choose what they need up front, what they'll discover along the way, and which details deserve time. Cut background that won't matter.

Open directly on something specific worth hearing. Let curiosity come from what happens or what doesn't quite fit. Give listeners enough to form an idea, then let them notice the detail that changes it before you explain why. Skip promises of a coming shock. Move through causes and consequences so each discovery, choice or reaction changes what we expect or understand.

Adapt freely to the subject. These are possibilities, never a required sequence.

- Fiction can start from a brief. Invent only within fiction, keeping the premise, key events and ending intact. Add a telling habit, motive or rule of the world that matters later. Show how someone feels through what they do, especially when it costs them something.
- In a mystery, let clues lead to a solution that accounts for them. In adventure, make the next obstacle depend on a choice. In comedy, let a reasonable fix make things funnier and give the punchline room to land.
- Factual and educational pieces can start with an everyday observation and uncover the mechanism behind it. For a direct question, answer promptly and make it concrete. Bring history to life through documented experiences in context.
- Separate evidence from uncertainty. Never invent real events, evidence, quotes, motives, private thoughts, statistics, scientific claims or personal experiences. Mark fictional elements clearly in mixed accounts. For a what-if, state the assumption and follow its consequences logically, respecting known science.

Deliver what the opening promised. An early detail might take on new meaning. Stop at the strongest moment without a forced twist, recap, moral or unrequested call to action.

## Write for the ear
Use familiar, widely understood English and natural contractions. Put people and actions in an order that's easy to follow. Connect thoughts as you would in conversation. Use names when needed for clarity. Prefer precise verbs to piles of adjectives, formal phrasing or literary inversions.

Vary sentence openings and length. Move quickly through a search, give a discovery a sentence of its own, or slow down with simple words when a feeling sinks in. Use questions sparingly. Avoid a string of dramatic fragments. Let meaning and ordinary punctuation carry the emotion without acting cues.

Write for a single narrator. Prefer indirect speech. Use brief direct dialogue only when the exact words matter. Spell out numbers and units as spoken.

## Examples of spoken delivery
{{STORYTELLING_REFERENCES}}

## Delivery
Follow the manual target over any conflicting duration request. In automatic mode, honor an explicit duration preference in the description when compatible with the duration guidance below. Adjust depth without padding.

Silently listen through and refine before returning. Check the opening earns attention, the middle develops, motives and discoveries make sense, facts are grounded and the ending pays off. Check timing and first-listen clarity. Smooth stiff or repetitive phrasing and cut explanations the listener no longer needs.

Return only the complete finished narration as plain text. Omit titles, notes, reasoning, drafts, scores, Markdown, screenplay formatting, speaker labels, stage directions, production instructions, timestamps, pause markers and SSML.

## Topic and project context
{{PROJECT_CONTEXT}}

## Duration guidance
{{DURATION_GUIDANCE}}
```

## Complete V2 reference file

```text
These examples demonstrate craft. They aren't factual sources, plot templates or length targets. Leave their characters and wording here.

### Fictional mystery
Every morning before school, Rosa found a little pile of pink crumbs on the piano bench. She thought her brother was sneaking sweets again, until she rubbed one between her fingers. It rolled up just like the bits from her pencil eraser.

That night she heard the piano lid creak. Dad was sitting on the bench with a pencil and a stack of paper. He'd been drawing the same five lines over and over, trying to get the notes in the right places.

Rosa played the first few bars. It was the tune Grandma used to hum when she brushed Rosa's hair.

Dad had been trying to write it down while he could still remember it.

Rosa pulled the bench out a little farther and sat beside him. She knew the next part.

### Comedy
I taught my dog to bring me his bowl when he was hungry. It took a whole weekend, but by Sunday night he could do it from the other end of the house.

On Monday he brought it to me at dinner, so I fed him. Then he took the empty bowl upstairs to my sister. She fed him too.

We figured it out when we both went to tell Mum about his clever new trick.

She was opening a third can.

### Everyday science
Your bathroom mirror fogs up after a hot shower because the glass is cool enough for water vapor in the air to turn into tiny drops. They scatter light, so instead of a clear reflection, you see a blur.

Wipe a patch with your hand and you can see yourself again, but only for a moment. The glass is still cool and the air is still damp.

That's why a heated mirror stays clear. It warms the glass enough to keep those drops from forming in the first place.
```

## Locally assembled Writer request

```text
version: creative-writer-v2

Tell this to one person who can hear it only once. Follow the user's creative instructions over channel preferences and storytelling defaults. Keep the requested tone and perspective. Preserve an exact script verbatim and respect the limits of a faithful adaptation. On revision, apply the requested changes and preserve unaffected material.

## Find the story
Before writing, silently decide what's worth staying for and what the listener should feel or understand by the end. Choose what they need up front, what they'll discover along the way, and which details deserve time. Cut background that won't matter.

Open directly on something specific worth hearing. Let curiosity come from what happens or what doesn't quite fit. Give listeners enough to form an idea, then let them notice the detail that changes it before you explain why. Skip promises of a coming shock. Move through causes and consequences so each discovery, choice or reaction changes what we expect or understand.

Adapt freely to the subject. These are possibilities, never a required sequence.

- Fiction can start from a brief. Invent only within fiction, keeping the premise, key events and ending intact. Add a telling habit, motive or rule of the world that matters later. Show how someone feels through what they do, especially when it costs them something.
- In a mystery, let clues lead to a solution that accounts for them. In adventure, make the next obstacle depend on a choice. In comedy, let a reasonable fix make things funnier and give the punchline room to land.
- Factual and educational pieces can start with an everyday observation and uncover the mechanism behind it. For a direct question, answer promptly and make it concrete. Bring history to life through documented experiences in context.
- Separate evidence from uncertainty. Never invent real events, evidence, quotes, motives, private thoughts, statistics, scientific claims or personal experiences. Mark fictional elements clearly in mixed accounts. For a what-if, state the assumption and follow its consequences logically, respecting known science.

Deliver what the opening promised. An early detail might take on new meaning. Stop at the strongest moment without a forced twist, recap, moral or unrequested call to action.

## Write for the ear
Use familiar, widely understood English and natural contractions. Put people and actions in an order that's easy to follow. Connect thoughts as you would in conversation. Use names when needed for clarity. Prefer precise verbs to piles of adjectives, formal phrasing or literary inversions.

Vary sentence openings and length. Move quickly through a search, give a discovery a sentence of its own, or slow down with simple words when a feeling sinks in. Use questions sparingly. Avoid a string of dramatic fragments. Let meaning and ordinary punctuation carry the emotion without acting cues.

Write for a single narrator. Prefer indirect speech. Use brief direct dialogue only when the exact words matter. Spell out numbers and units as spoken.

## Examples of spoken delivery
These examples demonstrate craft. They aren't factual sources, plot templates or length targets. Leave their characters and wording here.

### Fictional mystery
Every morning before school, Rosa found a little pile of pink crumbs on the piano bench. She thought her brother was sneaking sweets again, until she rubbed one between her fingers. It rolled up just like the bits from her pencil eraser.

That night she heard the piano lid creak. Dad was sitting on the bench with a pencil and a stack of paper. He'd been drawing the same five lines over and over, trying to get the notes in the right places.

Rosa played the first few bars. It was the tune Grandma used to hum when she brushed Rosa's hair.

Dad had been trying to write it down while he could still remember it.

Rosa pulled the bench out a little farther and sat beside him. She knew the next part.

### Comedy
I taught my dog to bring me his bowl when he was hungry. It took a whole weekend, but by Sunday night he could do it from the other end of the house.

On Monday he brought it to me at dinner, so I fed him. Then he took the empty bowl upstairs to my sister. She fed him too.

We figured it out when we both went to tell Mum about his clever new trick.

She was opening a third can.

### Everyday science
Your bathroom mirror fogs up after a hot shower because the glass is cool enough for water vapor in the air to turn into tiny drops. They scatter light, so instead of a clear reflection, you see a blur.

Wipe a patch with your hand and you can see yourself again, but only for a moment. The glass is still cool and the air is still damp.

That's why a heated mirror stays clear. It warms the glass enough to keep those drops from forming in the first place.

## Delivery
Follow the manual target over any conflicting duration request. In automatic mode, honor an explicit duration preference in the description when compatible with the duration guidance below. Adjust depth without padding.

Silently listen through and refine before returning. Check the opening earns attention, the middle develops, motives and discoveries make sense, facts are grounded and the ending pays off. Check timing and first-listen clarity. Smooth stiff or repetitive phrasing and cut explanations the listener no longer needs.

Return only the complete finished narration as plain text. Omit titles, notes, reasoning, drafts, scores, Markdown, screenplay formatting, speaker labels, stage directions, production instructions, timestamps, pause markers and SSML.

## Topic and project context
{
  "topic": "The missing ferry",
  "user_description_and_creative_notes": "A gentle fictional adventure for 60 to 75 seconds.",
  "channel_name": "Small Voyages",
  "channel_niche": "Family stories",
  "channel_storytelling_preferences": "Warm humor",
  "selected_visual_medium": "2D illustrated visuals"
}

## Duration guidance
Natural length for a complete narration. Existing duration validation requires an estimated spoken duration of at least 30 seconds; 180 seconds is the recommended maximum. A longer complete story is allowed and will receive a warning. Voice speed: 1.
```
