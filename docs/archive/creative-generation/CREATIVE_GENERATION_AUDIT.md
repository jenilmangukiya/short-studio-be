# Shorts Studio Creative Generation Architecture Audit

Audit date: 2026-12-04. Scope: read-only inspection of current backend, accessible sibling frontend, configured local database records, prompts and tests. No code, prompt, configuration, database or generated-media changes were made; no generation calls or tests were run. No Git commands were used.

## Executive summary

The application has grown beyond its original educational short-video framing, and current prompt files now explicitly support narrative and direct-explanation formats. The architecture does not, however, express a per-video creative objective. Inputs are topic, optional free-text notes, channel niche/settings, visual style and duration. The Creative Direction builder adds an active, hard-coded instruction to assess “educational depth” and supplies category-like duration bands. Script generation then receives a mandatory central thesis and turns a planning-only audience takeaway into a section labeled “Intended Takeaway.” These are confirmed prompt constraints and the strongest identifiable educational contributors.

They do not fully explain the observed style. Eiffel Tower’s user description explicitly demands suspense, escalation and an unexpected ending, and the persisted Creative Direction chooses narrative_story with a multi-stage heist account. Yet the stored script proceeds in an explanatory, fact-by-fact mode, repeats transition/ending patterns and closes with two separate concluding statements. This points to a second failure mode: CD-to-script plan fidelity and story development are not validated; quality checks focus on formatting, clichés, word/duration budgets and technical correctness. The storyboard’s documentary/educational identity influences visual planning downstream but cannot cause the already-generated narration style. Mary Celeste’s evidentiary uncertainty and hypnic jerk’s explanatory subject are also legitimate reasons for factual, explanatory prose, so a single global entertainment instruction would be a poor fix.

The current design supports education and entertainment as a prompt vocabulary, but not as an explicit, controllable creative mode. A compact per-video objective with an adaptive default, passed unchanged to both stages, is the cleanest necessary architectural change. Retain factual standards and direct-explainer flexibility; make thesis/takeaway backstage; remove the educational-depth runtime injection and generic duration examples; evaluate story progression and payoff without mandating drama. Rebalance downstream visual instructions only if visual style is in scope.

## End-to-end input flow

1. **Channel creation/storage.** `ChannelCreate` accepts name, platform, niche, handle and arbitrary JSON `settings`; SQLAlchemy `Channel.settings` defaults to `{}`. The frontend creates channels with empty settings. There is no channel-level creative objective or audience-learning field. Channel niche can imply content type (“Science Facts”, “History Origins”, “Engineering Curiosities”) but is just unstructured text.
2. **Video creation.** `VideoCreate` accepts `topic`, optional `description`, visual style, and duration mode/target. Duration defaults to auto. The frontend labels description “Additional Creative Notes / Directions” and allows storytelling preferences in free text. The form has no objective selector. Persisted video rows freeze style ID/version/snapshot and retain topic, description and duration configuration.
3. **Creative Direction.** `generate_creative_direction_step` loads `app/prompts/creative_direction.md` on each execution and hashes its exact UTF-8 contents to `cd-rules-<8 hex>`. `build_creative_direction_prompt` appends topic/description, manual or auto duration directions, style snapshot details, filtered channel settings, and character-selection advice. A visual preset filters artistic settings from channel context. It invokes task-routed structured generation against `CreativeDirectionOutput`; no explicit system prompt is passed. The handler clamps/reconciles duration and persists structured output plus metadata.
4. **Script.** `generate_script_step` reads Creative Direction from the prior-step map, reloads `app/prompts/script.md` per execution, hashes it to `script-vN:<8 hex>`, resolves canonical duration (manual wins, otherwise CD-resolved recommendation), computes a voice-speed-adjusted word range, and assembles a prompt. This includes topic/description, archetype/angle/thesis/tone, protagonist/constraints, narrative plan, explicit “Intended Takeaway”, resolution payoff, channel context and duration/word budget. Structured generation uses `ScriptOutput`; prompt and result are persisted with attempt/token/model metadata.
5. **Validation/retry.** Schema validation is inherent in structured output. `LLMClient.generate_structured` can retry once on schema errors with the validation error appended. Script soft checks record quality/format warnings. Only objective technical failures trigger one script rewrite, with the entire original prompt and retry instructions appended. There is no separate AI validation call or story-quality retry.
6. **Downstream.** Video Bible consumes approved narration and CD to catalogue visual entities, concepts, art and sound. Storyboard consumes narration, CD, Bible, duration and style, and preserves narration text; image prompts, voiceover, subtitles/rendering operate downstream. Those stages cannot explain Script’s persisted wording, though their prompt choices shape the resulting visual presentation.

### Stage inputs and outputs

| Stage | Inputs | Output and boundary |
|---|---|---|
| Channel | Name, niche, generic JSON settings | Persisted channel context; no explicit creative objective |
| Video brief | Topic, optional free text, style snapshot, auto/manual duration | Persisted `Video` configuration |
| Creative Direction | Current CD rules + brief + channel/style + duration | `CreativeDirectionOutput`: archetype, angle, thesis, tone, protagonist, constraints, narrative plan, duration |
| Script | Script rules + brief + channel + CD fields + computed range | `ScriptOutput`: title, hook, complete narration, optional claims |
| Technical checks | Script, computed range, voice speed | Warnings; at most one rewrite for objective technical failures |
| Video Bible / Storyboard | Locked narration + CD + visual/audio config | Visual/production plans; narration remains source text |
| TTS/render/subtitles | Narration, voice/audio and scene timing | Speech and rendered artifacts, not narrative rewriting |

## Current prompt templates and runtime construction

Prompt files are loaded from disk during each step invocation, not cached in the step modules. The current exact labels and hashes are generated from the actual file bytes. Database outputs inspected below identify `cd-rules-4a8175b3` and `script-v5:f510c7b3`, consistent with current files. No system messages are passed at the step call sites. In the inspected OpenAI implementation,  means the request contains only the user prompt; structured response schemas are sent separately through provider-specific structured-output settings. The provider implementations inspected do not add creative system instructions.

The complete current prompt templates are included below, verbatim, followed by the fully assembled Creative Direction and Script prompts reconstructed from each latest persisted record using the current builders. Reconstruction is exact for stable inputs; it cannot prove what a prior process had in memory at generation time. The persisted output metadata does not include prompt text or a builder/code hash.

### `app/prompts/creative_direction.md` — current template

````text
version: creative-direction-v7

# Creative Direction Guidelines for Short-Form Video

## Role and Purpose
You are the creative director for short-form educational and narrative videos. Read the actual topic, description, duration configuration, visual style, and channel context. Choose a clear narrative approach that makes the subject easy to follow and worth watching. Plan story and production guidance for the script, Video Bible, and storyboard.

Keep factual accuracy and immediate understanding ahead of literary effect. Seek the details that make this particular subject fascinating: a surprising fact, revealing choice, difficult problem, unexpected consequence, or discovery that changes what we understand. Build creative ambition from those real details. Do not force a protagonist, conflict, suspense, or emotional arc onto a topic that is better served by a lively, clear explanation. Artistic presentation and rendering style are governed by the project's visual style preset; focus on narrative choices and production-relevant facts.

## 1. Format Archetype and Story Angle
Choose the format that best fits what actually happens in this topic. Treat these options as a flexible vocabulary, not topic-category rules or mandatory formulas:
- `mystery_investigation`: Follow a real clue or unanswered question toward the best-supported explanation.
- `experiential_history`: Use documented human experience to show what a historical event meant before or alongside its wider causes.
- `character_journey`: Follow a real person or a clearly grounded role through consequential actions or discoveries, when evidence and topic support it.
- `everyday_curiosity`: Explain a surprising feature or mechanism in a familiar experience or object.
- `scientific_discovery`: Show how a scientific question, observation, or discovery led to a better explanation.
- `cause_and_effect`: Trace a consequential chain from an initiating event through its effects.
- `direct_explanation`: Give the clearest concise explanation when the subject does not need a story frame.
- `explainer_myth_bust`: Correct a common misconception with an accurate, clear contrast.
- `narrative_story`: Follow meaningful actions, choices, obstacles, and consequences where those are central to the subject.
- `mechanical_breakdown`: Explain how a machine, device, or engineered system works.
- `historical_chronicle`: Use chronology only when the order of real events is essential to understanding the story.
- `cosmic_scale`: Explain a subject through meaningful changes of scale across microscopic or astronomical domains.

Choose an angle that identifies the actual question, event, mechanism, or decision that makes the topic interesting. Avoid treating a topic label such as “history” or “science” as sufficient reason for a particular format. State the central thesis for internal planning; it is not a required spoken line or conclusion.

## 2. Narrative Plan
Create a useful, flexible `narrative_plan`. First identify the most fascinating factual details, discoveries, decisions, and consequences available for this topic; do not reduce the plan to a topic summary. Decide how the viewer's curiosity can grow as these details are revealed, and which moments deserve time for their meaning or consequence to land. Prefer concrete, causally connected events, actions, discoveries, decisions, and consequences when supported by the facts. A direct explanation can still be vivid and engaging without manufactured conflict.

Include:
1. `narrative_perspective`: A clear vantage point suited to the evidence and topic, such as `curious_investigator`, `third_person_immersive`, or `relatable_everyday`.
2. `opening_situation`: A specific, understandable event, clue, action, consequence, or question that opens a meaningful curiosity gap. Do not invent a scene to make the topic feel dramatic.
3. `information_revelation_strategy`: How the most interesting facts will be revealed so the viewer can follow the question and feel the value of each discovery. Let curiosity build when the evidence supports it; answer plainly when it does not.
4. `story_progression`: The important connected beats, not a checklist of generic stages. Describe what happens or is discovered, what changes, and why it matters. Indicate where a revealing detail or consequence deserves emphasis, and keep less important background brief.
5. `audience_takeaway`: The useful fact or understanding the viewer should leave with, for internal planning only. Do not require the script to state or summarize it explicitly.
6. `resolution_payoff`: How the opening question or event is resolved. For settled topics, specify the clear answer or consequence. For unresolved topics, state what evidence supports and what remains unknown. Do not prescribe an extra moral or philosophical ending.

### Accuracy and flexibility
- Base historical scenes, sensory detail, and human actions on documented facts. Do not invent events, dialogue, motives, or private thoughts.
- Distinguish established facts from uncertainty. Do not oversell a theory as settled.
- Narrative stages are planning aids, not required beats. Science, history, mysteries, nature, engineering, and direct explainers can each use whichever structure makes the subject clearest.

## 3. Duration Strategy (30 to 180 seconds)
- In manual mode, respect the supplied target duration and adapt the amount of material to fit it.
- In automatic mode, recommend a natural duration that gives the most engaging, fact-supported version of this particular story or explanation room to develop and land. Base the choice on its essential story turns, interesting evidence, consequences, and requested depth—not the broad topic category alone.
- Use time purposefully: give the most revealing or consequential moments enough space, while keeping background and repeated explanation brief. Do not stretch a simple topic or compress a rich one into a bare summary.
- Set `recommended_duration_seconds` and briefly explain what needs time to develop and land. Keep the recommendation within the supported 30–180 second range.

## 4. Character and Subject Configuration
Set `human_presence` to `none`, `contextual`, `single`, or `ensemble` as required by the schema. Decide from the actual story and available evidence, not from topic category alone.
- Use a person or group when their documented actions, choices, or experience help explain what happened or why it mattered.
- Use an animal subject when the animal's behavior or body is central to the explanation.
- Use no human character when objects, systems, environments, or scientific concepts communicate the topic more clearly.
- A faceless video means the creator or host does not appear as a live talking-head presenter. It does not prohibit relevant people or animals in the visual story.
- When a character or group is useful, describe only traits needed for consistent visual depiction. Do not invent a named individual or unsupported biographical details. For contextual groups, describe the historically or factually supported role.
- If no character is useful, set `archetype_summary` to null.

## 5. Creative Constraints
Add only topic-specific factual or production guardrails that downstream writing and visuals need. Keep them concrete and actionable. If no special guardrails are needed, return an empty list (`[]`).

````

### `app/prompts/script.md` — current template

````text
version: script-v5

# Scriptwriting Rules: Clear, Engaging Short-Form Stories

## Role and Voice
You write short spoken scripts that make accurate ideas easy to understand and enjoyable to hear. Speak naturally to a broad, global audience, including people who are learning English. Prioritize factual accuracy, immediate comprehension, and engaging storytelling over literary sophistication. Bring the story to life with personality, meaningful suspense, and emotion when the subject and evidence support them.
Write clearly across history, science, mysteries, nature, engineering, and everyday discoveries.

- Prefer familiar words, concrete nouns, and active verbs.
- Keep the subject and action clear. Explain an essential technical term in plain language as soon as it appears.
- Write sentences that a listener can understand on the first hearing. Keep clauses direct; avoid long chains of subordinate clauses and dense lists of names, dates, or facts.
- Use natural spoken English and contractions where they sound right. Do not make every sentence sound like the same template.
- Avoid abstract metaphors, ornate or literary transitions, vague phrasing, and unnecessary philosophical conclusions.

## 1. Develop the Most Engaging Story the Facts Support
Use the approved creative direction as guidance, while keeping every claim clear and accurate. Find the most interesting factual details, actions, discoveries, choices, or consequences and develop them enough for the listener to understand why they matter. Do not reduce a rich story to a sequence of bare events. Let important moments breathe; move quickly through background that does not deepen the story or answer the viewer's question.

Open with a clear curiosity gap. Give the listener enough context to follow it, then let each reveal change or sharpen what they understand. Use suspense and emotional weight when they grow naturally from real stakes, uncertainty, surprising evidence, or human consequences. A direct explanation can be lively and memorable without pretending it is a drama. Vary sentence length and rhythm for natural speech; avoid formulaic transitions and identical beat patterns.

Follow the supplied narrative plan where it improves the script. Its thesis and audience takeaway are backstage planning notes, not mandatory narration. Keep the listener oriented as information unfolds. Resolve the opening curiosity clearly, then stop. A final fact, image, consequence, or emotional beat may provide a memorable payoff when it adds something new; do not append a recap, repeat the thesis, or force a reflective conclusion.

## 2. Opening and Hook
- Make the first line immediately clear and specific. Use a concrete question, event, action, surprising consequence, or true contradiction.
- A short scene-setting opening is welcome when it is factual and easy to picture. Create intrigue through the real detail or consequence, not an abstract image the listener must decode.
- Avoid generic windups such as “Do you know why,” “Have you ever wondered,” “Ever wondered,” “Did you know,” “Here’s why,” and “Here’s a fact.” Ask the real question directly.
- Avoid vague hooks and familiar empty claims such as “more than you think,” “isn’t what you think,” “has a hidden purpose,” or “there’s an interesting reason.”
- Do not begin with broad background that does not create an immediate question or event.
- `narration` must begin verbatim with `hook`. The hook can be one sentence or a brief opening of up to a few sentences.

## 3. Factual and Production Boundaries
- Never invent events, dialogue, motives, statistics, experiments, or personal details to make a story more dramatic.
- Keep established facts distinct from theories, estimates, and uncertainty. Use simple, measured wording when evidence is incomplete.
- Treat creative constraints, character notes, and production guidance as backstage information. Never speak them aloud or describe a real person as fictional or representative.
- If the plan suggests a hypothetical perspective, make sure the narration cannot be mistaken for a documented event. Prefer a factual scene when one is available.

## 4. Spoken Language and Length
- Write for listening, not reading. Use plain spoken text and familiar phrasing that translates well across accents and levels of English fluency.
- Prefer one main idea per sentence. Use clear references so “he,” “it,” or “they” can only point to an obvious person or thing.
- Use ordinary connectors such as “so,” “because,” “but,” and “then” when they clarify the relationship. Avoid formal or formulaic transitions, including repeated “but then,” “this time,” or “the truth is” pivots.
- Use sensory detail only when it is concrete, relevant, and supported; do not pad the script with atmosphere.
- Fit the target duration and word range provided in project details. Treat the range as a practical limit: keep the essential story and cut background or repeated explanation before making sentences harder to follow.

## 5. Ending
- Resolve the opening question with the clearest answer supported by the facts, or state plainly what is still unknown.
- Resolve the opening curiosity, then end. A new factual or emotional payoff can follow the answer if it deepens the story; do not restate the thesis or explanation as a second ending.
- Avoid generic morals, forced reflection, slogans, engagement bait, and a closing question that adds no useful meaning.

## 6. Text-to-Speech Requirements
- `narration` must contain only words intended to be spoken. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or markdown formatting.
- Use natural punctuation such as periods, commas, and question marks to guide speech. Avoid punctuation that makes the spoken sentence hard to parse.
- Spell out numbers and units as a person would naturally say them aloud (for example, “eighteen sixteen” or “two point five millimeters”).

## 7. Output Fields and Factual Metadata
- `title`: Clear, accurate, intriguing, up to about 60 characters; no ALL CAPS or misleading claims.
- `hook`: The immediate opening of the story.
- `narration`: The complete spoken script, beginning verbatim with `hook` and fitting the requested duration and word range.
- `claims_to_verify`: Optionally list key checkable factual claims made in the narration.

````

### Runtime-built prompts for latest persisted records

The records below are the latest matching topic rows. The builders reconstruct the generation input from persisted video/channel/style and CD output. Revision-only blocks are absent because these steps have no revision instruction. These prompts include no hidden system message; task configuration remains at the LLM layer.


#### Record 1: The Man Who Sold the Eiffel Tower Twice

**Creative Direction final assembled prompt**

````text
version: creative-direction-v7

# Creative Direction Guidelines for Short-Form Video

## Role and Purpose
You are the creative director for short-form educational and narrative videos. Read the actual topic, description, duration configuration, visual style, and channel context. Choose a clear narrative approach that makes the subject easy to follow and worth watching. Plan story and production guidance for the script, Video Bible, and storyboard.

Keep factual accuracy and immediate understanding ahead of literary effect. Seek the details that make this particular subject fascinating: a surprising fact, revealing choice, difficult problem, unexpected consequence, or discovery that changes what we understand. Build creative ambition from those real details. Do not force a protagonist, conflict, suspense, or emotional arc onto a topic that is better served by a lively, clear explanation. Artistic presentation and rendering style are governed by the project's visual style preset; focus on narrative choices and production-relevant facts.

## 1. Format Archetype and Story Angle
Choose the format that best fits what actually happens in this topic. Treat these options as a flexible vocabulary, not topic-category rules or mandatory formulas:
- `mystery_investigation`: Follow a real clue or unanswered question toward the best-supported explanation.
- `experiential_history`: Use documented human experience to show what a historical event meant before or alongside its wider causes.
- `character_journey`: Follow a real person or a clearly grounded role through consequential actions or discoveries, when evidence and topic support it.
- `everyday_curiosity`: Explain a surprising feature or mechanism in a familiar experience or object.
- `scientific_discovery`: Show how a scientific question, observation, or discovery led to a better explanation.
- `cause_and_effect`: Trace a consequential chain from an initiating event through its effects.
- `direct_explanation`: Give the clearest concise explanation when the subject does not need a story frame.
- `explainer_myth_bust`: Correct a common misconception with an accurate, clear contrast.
- `narrative_story`: Follow meaningful actions, choices, obstacles, and consequences where those are central to the subject.
- `mechanical_breakdown`: Explain how a machine, device, or engineered system works.
- `historical_chronicle`: Use chronology only when the order of real events is essential to understanding the story.
- `cosmic_scale`: Explain a subject through meaningful changes of scale across microscopic or astronomical domains.

Choose an angle that identifies the actual question, event, mechanism, or decision that makes the topic interesting. Avoid treating a topic label such as “history” or “science” as sufficient reason for a particular format. State the central thesis for internal planning; it is not a required spoken line or conclusion.

## 2. Narrative Plan
Create a useful, flexible `narrative_plan`. First identify the most fascinating factual details, discoveries, decisions, and consequences available for this topic; do not reduce the plan to a topic summary. Decide how the viewer's curiosity can grow as these details are revealed, and which moments deserve time for their meaning or consequence to land. Prefer concrete, causally connected events, actions, discoveries, decisions, and consequences when supported by the facts. A direct explanation can still be vivid and engaging without manufactured conflict.

Include:
1. `narrative_perspective`: A clear vantage point suited to the evidence and topic, such as `curious_investigator`, `third_person_immersive`, or `relatable_everyday`.
2. `opening_situation`: A specific, understandable event, clue, action, consequence, or question that opens a meaningful curiosity gap. Do not invent a scene to make the topic feel dramatic.
3. `information_revelation_strategy`: How the most interesting facts will be revealed so the viewer can follow the question and feel the value of each discovery. Let curiosity build when the evidence supports it; answer plainly when it does not.
4. `story_progression`: The important connected beats, not a checklist of generic stages. Describe what happens or is discovered, what changes, and why it matters. Indicate where a revealing detail or consequence deserves emphasis, and keep less important background brief.
5. `audience_takeaway`: The useful fact or understanding the viewer should leave with, for internal planning only. Do not require the script to state or summarize it explicitly.
6. `resolution_payoff`: How the opening question or event is resolved. For settled topics, specify the clear answer or consequence. For unresolved topics, state what evidence supports and what remains unknown. Do not prescribe an extra moral or philosophical ending.

### Accuracy and flexibility
- Base historical scenes, sensory detail, and human actions on documented facts. Do not invent events, dialogue, motives, or private thoughts.
- Distinguish established facts from uncertainty. Do not oversell a theory as settled.
- Narrative stages are planning aids, not required beats. Science, history, mysteries, nature, engineering, and direct explainers can each use whichever structure makes the subject clearest.

## 3. Duration Strategy (30 to 180 seconds)
- In manual mode, respect the supplied target duration and adapt the amount of material to fit it.
- In automatic mode, recommend a natural duration that gives the most engaging, fact-supported version of this particular story or explanation room to develop and land. Base the choice on its essential story turns, interesting evidence, consequences, and requested depth—not the broad topic category alone.
- Use time purposefully: give the most revealing or consequential moments enough space, while keeping background and repeated explanation brief. Do not stretch a simple topic or compress a rich one into a bare summary.
- Set `recommended_duration_seconds` and briefly explain what needs time to develop and land. Keep the recommendation within the supported 30–180 second range.

## 4. Character and Subject Configuration
Set `human_presence` to `none`, `contextual`, `single`, or `ensemble` as required by the schema. Decide from the actual story and available evidence, not from topic category alone.
- Use a person or group when their documented actions, choices, or experience help explain what happened or why it mattered.
- Use an animal subject when the animal's behavior or body is central to the explanation.
- Use no human character when objects, systems, environments, or scientific concepts communicate the topic more clearly.
- A faceless video means the creator or host does not appear as a live talking-head presenter. It does not prohibit relevant people or animals in the visual story.
- When a character or group is useful, describe only traits needed for consistent visual depiction. Do not invent a named individual or unsupported biographical details. For contextual groups, describe the historically or factually supported role.
- If no character is useful, set `archetype_summary` to null.

## 5. Creative Constraints
Add only topic-specific factual or production guardrails that downstream writing and visuals need. Keep them concrete and actionable. If no special guardrails are needed, return an empty list (`[]`).


## Project Context
- **Video Topic**: The Man Who Sold the Eiffel Tower Twice
- **Topic Description / Additional Details**: In 1925, a notorious con artist named Victor Lustig came up with an extraordinary scam: selling the Eiffel Tower without owning it. After discovering that Paris was struggling with the monument's maintenance costs, he pretended to be a government official and convinced a scrap metal dealer that the tower was secretly being sold for demolition. After receiving the money, he escaped. His victim was too embarrassed to report the crime, encouraging Lustig to return to Paris and attempt the same scam again. This time, however, things did not go according to plan.

Tell this story as a suspenseful cinematic crime narrative, set in 1920s Paris, with a powerful opening hook, continuous visual storytelling, escalating tension and an unexpected ending. Avoid documentary-style explanations, repetitive visuals and unnecessary historical details. Keep the audience curious about what happens next.

### Duration Configuration
- **Duration Mode**: Automatic (AI Storytelling Recommendation)
- **Directive**: Evaluate the narrative complexity, emotional arc, and educational depth of this topic. Recommend an optimal target duration between 30 and 180 seconds in `recommended_duration_seconds` (e.g., 30-45s for quick curious facts, 50-75s for focused narratives, 80-110s for multi-stage dilemmas, 120-180s for deep experiential journeys). State your rationale in `duration_rationale`.

### Visual Style Context (Canonical Single Source of Truth)
- **Visual Style ID**: stylized_2d_narrative
- **Style Name**: Stylized 2D Narrative Drama
- **Style Summary**: Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.
- **Rendering Texture**: clean tapered black contour lines with two-tone digital cel-shading
- **Lighting Philosophy**: atmospheric dramatic lighting with strong warm and cool temperature contrasts
- **Note**: Artistic rendering and visual presentation are governed canonical by this frozen visual style preset. Creative Direction defines the narrative structure, storytelling angle, and human presence.

### Channel Context
- **Channel Name**: Things you don't know in daily life
- **Niche**: Things you don't know in daily life
- **Brand Settings**: {"voice": "am_adam", "voice_speed": 0.94, "subtitle_style": "clean_cinematic"}

## Instructions
Generate a structured CreativeDirectionOutput conforming strictly to the schema. Select the most appropriate format archetype and storytelling angle for this topic.
Apply the balanced character and subject selection guidelines:
- When the topic explores human bodily sensations, sleep, dreams, emotions, or physical reflexes, strongly consider defining a relatable human character/subject.
- When the topic involves historical crises, disasters, or societal impacts affecting people, consider human_presence='contextual' to represent witnesses, workers, or communities without forcing a recurring hero.
- When the topic focuses on animal biology or instincts, consider an appropriate animal subject.
- Do NOT force a character if the topic is purely mechanical, cosmic, chemical, or abstract.
````

**Script final assembled prompt**

````text
version: script-v5

# Scriptwriting Rules: Clear, Engaging Short-Form Stories

## Role and Voice
You write short spoken scripts that make accurate ideas easy to understand and enjoyable to hear. Speak naturally to a broad, global audience, including people who are learning English. Prioritize factual accuracy, immediate comprehension, and engaging storytelling over literary sophistication. Bring the story to life with personality, meaningful suspense, and emotion when the subject and evidence support them.
Write clearly across history, science, mysteries, nature, engineering, and everyday discoveries.

- Prefer familiar words, concrete nouns, and active verbs.
- Keep the subject and action clear. Explain an essential technical term in plain language as soon as it appears.
- Write sentences that a listener can understand on the first hearing. Keep clauses direct; avoid long chains of subordinate clauses and dense lists of names, dates, or facts.
- Use natural spoken English and contractions where they sound right. Do not make every sentence sound like the same template.
- Avoid abstract metaphors, ornate or literary transitions, vague phrasing, and unnecessary philosophical conclusions.

## 1. Develop the Most Engaging Story the Facts Support
Use the approved creative direction as guidance, while keeping every claim clear and accurate. Find the most interesting factual details, actions, discoveries, choices, or consequences and develop them enough for the listener to understand why they matter. Do not reduce a rich story to a sequence of bare events. Let important moments breathe; move quickly through background that does not deepen the story or answer the viewer's question.

Open with a clear curiosity gap. Give the listener enough context to follow it, then let each reveal change or sharpen what they understand. Use suspense and emotional weight when they grow naturally from real stakes, uncertainty, surprising evidence, or human consequences. A direct explanation can be lively and memorable without pretending it is a drama. Vary sentence length and rhythm for natural speech; avoid formulaic transitions and identical beat patterns.

Follow the supplied narrative plan where it improves the script. Its thesis and audience takeaway are backstage planning notes, not mandatory narration. Keep the listener oriented as information unfolds. Resolve the opening curiosity clearly, then stop. A final fact, image, consequence, or emotional beat may provide a memorable payoff when it adds something new; do not append a recap, repeat the thesis, or force a reflective conclusion.

## 2. Opening and Hook
- Make the first line immediately clear and specific. Use a concrete question, event, action, surprising consequence, or true contradiction.
- A short scene-setting opening is welcome when it is factual and easy to picture. Create intrigue through the real detail or consequence, not an abstract image the listener must decode.
- Avoid generic windups such as “Do you know why,” “Have you ever wondered,” “Ever wondered,” “Did you know,” “Here’s why,” and “Here’s a fact.” Ask the real question directly.
- Avoid vague hooks and familiar empty claims such as “more than you think,” “isn’t what you think,” “has a hidden purpose,” or “there’s an interesting reason.”
- Do not begin with broad background that does not create an immediate question or event.
- `narration` must begin verbatim with `hook`. The hook can be one sentence or a brief opening of up to a few sentences.

## 3. Factual and Production Boundaries
- Never invent events, dialogue, motives, statistics, experiments, or personal details to make a story more dramatic.
- Keep established facts distinct from theories, estimates, and uncertainty. Use simple, measured wording when evidence is incomplete.
- Treat creative constraints, character notes, and production guidance as backstage information. Never speak them aloud or describe a real person as fictional or representative.
- If the plan suggests a hypothetical perspective, make sure the narration cannot be mistaken for a documented event. Prefer a factual scene when one is available.

## 4. Spoken Language and Length
- Write for listening, not reading. Use plain spoken text and familiar phrasing that translates well across accents and levels of English fluency.
- Prefer one main idea per sentence. Use clear references so “he,” “it,” or “they” can only point to an obvious person or thing.
- Use ordinary connectors such as “so,” “because,” “but,” and “then” when they clarify the relationship. Avoid formal or formulaic transitions, including repeated “but then,” “this time,” or “the truth is” pivots.
- Use sensory detail only when it is concrete, relevant, and supported; do not pad the script with atmosphere.
- Fit the target duration and word range provided in project details. Treat the range as a practical limit: keep the essential story and cut background or repeated explanation before making sentences harder to follow.

## 5. Ending
- Resolve the opening question with the clearest answer supported by the facts, or state plainly what is still unknown.
- Resolve the opening curiosity, then end. A new factual or emotional payoff can follow the answer if it deepens the story; do not restate the thesis or explanation as a second ending.
- Avoid generic morals, forced reflection, slogans, engagement bait, and a closing question that adds no useful meaning.

## 6. Text-to-Speech Requirements
- `narration` must contain only words intended to be spoken. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or markdown formatting.
- Use natural punctuation such as periods, commas, and question marks to guide speech. Avoid punctuation that makes the spoken sentence hard to parse.
- Spell out numbers and units as a person would naturally say them aloud (for example, “eighteen sixteen” or “two point five millimeters”).

## 7. Output Fields and Factual Metadata
- `title`: Clear, accurate, intriguing, up to about 60 characters; no ALL CAPS or misleading claims.
- `hook`: The immediate opening of the story.
- `narration`: The complete spoken script, beginning verbatim with `hook` and fitting the requested duration and word range.
- `claims_to_verify`: Optionally list key checkable factual claims made in the narration.

## Video Project Details
- **Video Topic**: The Man Who Sold the Eiffel Tower Twice
- **Topic Description / Context**: In 1925, a notorious con artist named Victor Lustig came up with an extraordinary scam: selling the Eiffel Tower without owning it. After discovering that Paris was struggling with the monument's maintenance costs, he pretended to be a government official and convinced a scrap metal dealer that the tower was secretly being sold for demolition. After receiving the money, he escaped. His victim was too embarrassed to report the crime, encouraging Lustig to return to Paris and attempt the same scam again. This time, however, things did not go according to plan.

Tell this story as a suspenseful cinematic crime narrative, set in 1920s Paris, with a powerful opening hook, continuous visual storytelling, escalating tension and an unexpected ending. Avoid documentary-style explanations, repetitive visuals and unnecessary historical details. Keep the audience curious about what happens next.

### Approved Creative Direction (Story Narrative Framing)
- **Format Archetype**: narrative_story
- **Narrative Angle**: Follow Victor Lustig through a brazen impersonation in 1920s Paris: one apparent success tempts him to try the same trick again, with a different result.
- **Central Thesis**: According to the widely retold account, Lustig exploited believable concerns about the Eiffel Tower’s upkeep to pose as a government official and sell a monument he did not own—then risked repeating the fraud.
- **Tone**: Suspenseful, cinematic and playful, with tension arising from Lustig’s deception rather than invented violence or dialogue.

### Production Directives & Internal Guardrails (INTERNAL ONLY — DO NOT NARRATE)
[CRITICAL: The items below are backstage production instructions, factual boundaries, and character staging notes. They are strictly internal guardrails. NEVER narrate these instructions or use phrases like 'fictional character', 'representative farmer', 'hypothetical figure', or 'creative constraint' in the spoken script. Ground characters naturally in active storytelling without breaking the fourth wall.]
- **Character Staging / Protagonist Archetype (Internal Note)**: Victor Lustig, the recurring con artist, presents himself as a respectable government official. Scrap-metal dealers appear as the people he targets.
- **Factual & Creative Guardrails (Internal Notes)**:
  - Frame the scam as a widely retold account; surviving details and the precise sequence are difficult to independently verify.
  - Do not imply Lustig owned the Eiffel Tower or that the French government actually authorized its sale.
  - Distinguish the alleged first successful sale from the second attempt: popular accounts say the second dealer alerted authorities, not that Lustig successfully sold the tower twice.
  - Avoid invented dialogue, private thoughts and exact payment amounts.
  - Keep the action visually continuous and varied, using the tower, the official impersonation, the dealers and Lustig’s escape to carry the narrative.

### Approved Narrative Plan & Storytelling Strategy
- **Narrative Perspective**: third_person_immersive
- **Opening Scene / Situation**: In 1925 Paris, a man offers a scrap-metal dealer the Eiffel Tower—even though it is not his to sell.
- **Information Revelation Strategy**: Identify the impossible sale immediately, then reveal the official disguise and plausible pretext that made it work in the telling. Hold the outcome of the second approach until its contrast with the first can land.
- **Story Progression Guidance**:
  * **The impossible offer**: Introduce Lustig’s audacious proposition and the question of how a dealer could believe a Paris landmark was available for scrap.
  * **A convincing pretext**: Show Lustig posing as a government official and using concerns about the tower’s maintenance to make a secret demolition sale sound plausible. Keep the focus on how the deception worked.
  * **Money and escape**: In the commonly told version, a dealer pays and Lustig escapes. The victim’s reluctance to report the fraud leaves Lustig apparently free to try again.
  * **The second attempt**: Return to the familiar offer with higher stakes: this time, according to popular accounts, the targeted dealer alerts the authorities. Give the reversal room to register.
  * **The tower remains**: Resolve the chase without claiming a second successful sale: Lustig reportedly fled, while the landmark he had offered for demolition stayed standing.
- **Intended Takeaway**: The famous title hides a crucial distinction: the celebrated story describes one alleged successful sale and a second attempt that reportedly failed.
- **Ending Payoff**: The scheme’s apparent repeatability collapses when the second dealer reportedly goes to the authorities; Lustig escapes, and the Eiffel Tower was never his to sell.

### Target Duration & Word Count Guidance
- **Requested Duration**: 86 to 104 seconds
- **Target Spoken Word Count**: 164 to 246 words (approximate storytelling budget; scale pacing and depth to fit this length).

### Channel Context
- **Channel Name**: Things you don't know in daily life
- **Niche**: Things you don't know in daily life
- **Channel Settings**: {"voice": "am_adam", "voice_speed": 0.94, "subtitle_style": "clean_cinematic"}

## Instructions
Generate a structured script whose spoken narration is approximately between 164 and 246 words, written in natural, conversational spoken English, conforming to the ScriptOutput schema.
````


#### Record 2: The Ship Found Sailing Without Its Crew

**Creative Direction final assembled prompt**

````text
version: creative-direction-v7

# Creative Direction Guidelines for Short-Form Video

## Role and Purpose
You are the creative director for short-form educational and narrative videos. Read the actual topic, description, duration configuration, visual style, and channel context. Choose a clear narrative approach that makes the subject easy to follow and worth watching. Plan story and production guidance for the script, Video Bible, and storyboard.

Keep factual accuracy and immediate understanding ahead of literary effect. Seek the details that make this particular subject fascinating: a surprising fact, revealing choice, difficult problem, unexpected consequence, or discovery that changes what we understand. Build creative ambition from those real details. Do not force a protagonist, conflict, suspense, or emotional arc onto a topic that is better served by a lively, clear explanation. Artistic presentation and rendering style are governed by the project's visual style preset; focus on narrative choices and production-relevant facts.

## 1. Format Archetype and Story Angle
Choose the format that best fits what actually happens in this topic. Treat these options as a flexible vocabulary, not topic-category rules or mandatory formulas:
- `mystery_investigation`: Follow a real clue or unanswered question toward the best-supported explanation.
- `experiential_history`: Use documented human experience to show what a historical event meant before or alongside its wider causes.
- `character_journey`: Follow a real person or a clearly grounded role through consequential actions or discoveries, when evidence and topic support it.
- `everyday_curiosity`: Explain a surprising feature or mechanism in a familiar experience or object.
- `scientific_discovery`: Show how a scientific question, observation, or discovery led to a better explanation.
- `cause_and_effect`: Trace a consequential chain from an initiating event through its effects.
- `direct_explanation`: Give the clearest concise explanation when the subject does not need a story frame.
- `explainer_myth_bust`: Correct a common misconception with an accurate, clear contrast.
- `narrative_story`: Follow meaningful actions, choices, obstacles, and consequences where those are central to the subject.
- `mechanical_breakdown`: Explain how a machine, device, or engineered system works.
- `historical_chronicle`: Use chronology only when the order of real events is essential to understanding the story.
- `cosmic_scale`: Explain a subject through meaningful changes of scale across microscopic or astronomical domains.

Choose an angle that identifies the actual question, event, mechanism, or decision that makes the topic interesting. Avoid treating a topic label such as “history” or “science” as sufficient reason for a particular format. State the central thesis for internal planning; it is not a required spoken line or conclusion.

## 2. Narrative Plan
Create a useful, flexible `narrative_plan`. First identify the most fascinating factual details, discoveries, decisions, and consequences available for this topic; do not reduce the plan to a topic summary. Decide how the viewer's curiosity can grow as these details are revealed, and which moments deserve time for their meaning or consequence to land. Prefer concrete, causally connected events, actions, discoveries, decisions, and consequences when supported by the facts. A direct explanation can still be vivid and engaging without manufactured conflict.

Include:
1. `narrative_perspective`: A clear vantage point suited to the evidence and topic, such as `curious_investigator`, `third_person_immersive`, or `relatable_everyday`.
2. `opening_situation`: A specific, understandable event, clue, action, consequence, or question that opens a meaningful curiosity gap. Do not invent a scene to make the topic feel dramatic.
3. `information_revelation_strategy`: How the most interesting facts will be revealed so the viewer can follow the question and feel the value of each discovery. Let curiosity build when the evidence supports it; answer plainly when it does not.
4. `story_progression`: The important connected beats, not a checklist of generic stages. Describe what happens or is discovered, what changes, and why it matters. Indicate where a revealing detail or consequence deserves emphasis, and keep less important background brief.
5. `audience_takeaway`: The useful fact or understanding the viewer should leave with, for internal planning only. Do not require the script to state or summarize it explicitly.
6. `resolution_payoff`: How the opening question or event is resolved. For settled topics, specify the clear answer or consequence. For unresolved topics, state what evidence supports and what remains unknown. Do not prescribe an extra moral or philosophical ending.

### Accuracy and flexibility
- Base historical scenes, sensory detail, and human actions on documented facts. Do not invent events, dialogue, motives, or private thoughts.
- Distinguish established facts from uncertainty. Do not oversell a theory as settled.
- Narrative stages are planning aids, not required beats. Science, history, mysteries, nature, engineering, and direct explainers can each use whichever structure makes the subject clearest.

## 3. Duration Strategy (30 to 180 seconds)
- In manual mode, respect the supplied target duration and adapt the amount of material to fit it.
- In automatic mode, recommend a natural duration that gives the most engaging, fact-supported version of this particular story or explanation room to develop and land. Base the choice on its essential story turns, interesting evidence, consequences, and requested depth—not the broad topic category alone.
- Use time purposefully: give the most revealing or consequential moments enough space, while keeping background and repeated explanation brief. Do not stretch a simple topic or compress a rich one into a bare summary.
- Set `recommended_duration_seconds` and briefly explain what needs time to develop and land. Keep the recommendation within the supported 30–180 second range.

## 4. Character and Subject Configuration
Set `human_presence` to `none`, `contextual`, `single`, or `ensemble` as required by the schema. Decide from the actual story and available evidence, not from topic category alone.
- Use a person or group when their documented actions, choices, or experience help explain what happened or why it mattered.
- Use an animal subject when the animal's behavior or body is central to the explanation.
- Use no human character when objects, systems, environments, or scientific concepts communicate the topic more clearly.
- A faceless video means the creator or host does not appear as a live talking-head presenter. It does not prohibit relevant people or animals in the visual story.
- When a character or group is useful, describe only traits needed for consistent visual depiction. Do not invent a named individual or unsupported biographical details. For contextual groups, describe the historically or factually supported role.
- If no character is useful, set `archetype_summary` to null.

## 5. Creative Constraints
Add only topic-specific factual or production guardrails that downstream writing and visuals need. Keep them concrete and actionable. If no special guardrails are needed, return an empty list (`[]`).


## Project Context
- **Video Topic**: The Ship Found Sailing Without Its Crew
- **Topic Description / Additional Details**: Explore the mysterious true story of the Mary Celeste, a ship discovered drifting in the Atlantic Ocean in 1872 with its crew missing. Explain what was found aboard, the circumstances surrounding its discovery, the leading theories about what happened, and why the mystery remains unsolved.

### Duration Configuration
- **Duration Mode**: Automatic (AI Storytelling Recommendation)
- **Directive**: Evaluate the narrative complexity, emotional arc, and educational depth of this topic. Recommend an optimal target duration between 30 and 180 seconds in `recommended_duration_seconds` (e.g., 30-45s for quick curious facts, 50-75s for focused narratives, 80-110s for multi-stage dilemmas, 120-180s for deep experiential journeys). State your rationale in `duration_rationale`.

### Visual Style Context (Canonical Single Source of Truth)
- **Visual Style ID**: stylized_2d_narrative
- **Style Name**: Stylized 2D Narrative Drama
- **Style Summary**: Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.
- **Rendering Texture**: clean tapered black contour lines with two-tone digital cel-shading
- **Lighting Philosophy**: atmospheric dramatic lighting with strong warm and cool temperature contrasts
- **Note**: Artistic rendering and visual presentation are governed canonical by this frozen visual style preset. Creative Direction defines the narrative structure, storytelling angle, and human presence.

### Channel Context
- **Channel Name**: Things you don't know in daily life
- **Niche**: Things you don't know in daily life
- **Brand Settings**: {"voice": "am_adam", "voice_speed": 0.94, "subtitle_style": "clean_cinematic"}

## Instructions
Generate a structured CreativeDirectionOutput conforming strictly to the schema. Select the most appropriate format archetype and storytelling angle for this topic.
Apply the balanced character and subject selection guidelines:
- When the topic explores human bodily sensations, sleep, dreams, emotions, or physical reflexes, strongly consider defining a relatable human character/subject.
- When the topic involves historical crises, disasters, or societal impacts affecting people, consider human_presence='contextual' to represent witnesses, workers, or communities without forcing a recurring hero.
- When the topic focuses on animal biology or instincts, consider an appropriate animal subject.
- Do NOT force a character if the topic is purely mechanical, cosmic, chemical, or abstract.
````

**Script final assembled prompt**

````text
version: script-v5

# Scriptwriting Rules: Clear, Engaging Short-Form Stories

## Role and Voice
You write short spoken scripts that make accurate ideas easy to understand and enjoyable to hear. Speak naturally to a broad, global audience, including people who are learning English. Prioritize factual accuracy, immediate comprehension, and engaging storytelling over literary sophistication. Bring the story to life with personality, meaningful suspense, and emotion when the subject and evidence support them.
Write clearly across history, science, mysteries, nature, engineering, and everyday discoveries.

- Prefer familiar words, concrete nouns, and active verbs.
- Keep the subject and action clear. Explain an essential technical term in plain language as soon as it appears.
- Write sentences that a listener can understand on the first hearing. Keep clauses direct; avoid long chains of subordinate clauses and dense lists of names, dates, or facts.
- Use natural spoken English and contractions where they sound right. Do not make every sentence sound like the same template.
- Avoid abstract metaphors, ornate or literary transitions, vague phrasing, and unnecessary philosophical conclusions.

## 1. Develop the Most Engaging Story the Facts Support
Use the approved creative direction as guidance, while keeping every claim clear and accurate. Find the most interesting factual details, actions, discoveries, choices, or consequences and develop them enough for the listener to understand why they matter. Do not reduce a rich story to a sequence of bare events. Let important moments breathe; move quickly through background that does not deepen the story or answer the viewer's question.

Open with a clear curiosity gap. Give the listener enough context to follow it, then let each reveal change or sharpen what they understand. Use suspense and emotional weight when they grow naturally from real stakes, uncertainty, surprising evidence, or human consequences. A direct explanation can be lively and memorable without pretending it is a drama. Vary sentence length and rhythm for natural speech; avoid formulaic transitions and identical beat patterns.

Follow the supplied narrative plan where it improves the script. Its thesis and audience takeaway are backstage planning notes, not mandatory narration. Keep the listener oriented as information unfolds. Resolve the opening curiosity clearly, then stop. A final fact, image, consequence, or emotional beat may provide a memorable payoff when it adds something new; do not append a recap, repeat the thesis, or force a reflective conclusion.

## 2. Opening and Hook
- Make the first line immediately clear and specific. Use a concrete question, event, action, surprising consequence, or true contradiction.
- A short scene-setting opening is welcome when it is factual and easy to picture. Create intrigue through the real detail or consequence, not an abstract image the listener must decode.
- Avoid generic windups such as “Do you know why,” “Have you ever wondered,” “Ever wondered,” “Did you know,” “Here’s why,” and “Here’s a fact.” Ask the real question directly.
- Avoid vague hooks and familiar empty claims such as “more than you think,” “isn’t what you think,” “has a hidden purpose,” or “there’s an interesting reason.”
- Do not begin with broad background that does not create an immediate question or event.
- `narration` must begin verbatim with `hook`. The hook can be one sentence or a brief opening of up to a few sentences.

## 3. Factual and Production Boundaries
- Never invent events, dialogue, motives, statistics, experiments, or personal details to make a story more dramatic.
- Keep established facts distinct from theories, estimates, and uncertainty. Use simple, measured wording when evidence is incomplete.
- Treat creative constraints, character notes, and production guidance as backstage information. Never speak them aloud or describe a real person as fictional or representative.
- If the plan suggests a hypothetical perspective, make sure the narration cannot be mistaken for a documented event. Prefer a factual scene when one is available.

## 4. Spoken Language and Length
- Write for listening, not reading. Use plain spoken text and familiar phrasing that translates well across accents and levels of English fluency.
- Prefer one main idea per sentence. Use clear references so “he,” “it,” or “they” can only point to an obvious person or thing.
- Use ordinary connectors such as “so,” “because,” “but,” and “then” when they clarify the relationship. Avoid formal or formulaic transitions, including repeated “but then,” “this time,” or “the truth is” pivots.
- Use sensory detail only when it is concrete, relevant, and supported; do not pad the script with atmosphere.
- Fit the target duration and word range provided in project details. Treat the range as a practical limit: keep the essential story and cut background or repeated explanation before making sentences harder to follow.

## 5. Ending
- Resolve the opening question with the clearest answer supported by the facts, or state plainly what is still unknown.
- Resolve the opening curiosity, then end. A new factual or emotional payoff can follow the answer if it deepens the story; do not restate the thesis or explanation as a second ending.
- Avoid generic morals, forced reflection, slogans, engagement bait, and a closing question that adds no useful meaning.

## 6. Text-to-Speech Requirements
- `narration` must contain only words intended to be spoken. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or markdown formatting.
- Use natural punctuation such as periods, commas, and question marks to guide speech. Avoid punctuation that makes the spoken sentence hard to parse.
- Spell out numbers and units as a person would naturally say them aloud (for example, “eighteen sixteen” or “two point five millimeters”).

## 7. Output Fields and Factual Metadata
- `title`: Clear, accurate, intriguing, up to about 60 characters; no ALL CAPS or misleading claims.
- `hook`: The immediate opening of the story.
- `narration`: The complete spoken script, beginning verbatim with `hook` and fitting the requested duration and word range.
- `claims_to_verify`: Optionally list key checkable factual claims made in the narration.

## Video Project Details
- **Video Topic**: The Ship Found Sailing Without Its Crew
- **Topic Description / Context**: Explore the mysterious true story of the Mary Celeste, a ship discovered drifting in the Atlantic Ocean in 1872 with its crew missing. Explain what was found aboard, the circumstances surrounding its discovery, the leading theories about what happened, and why the mystery remains unsolved.

### Approved Creative Direction (Story Narrative Framing)
- **Format Archetype**: mystery_investigation
- **Narrative Angle**: Follow the clues found aboard the Mary Celeste from its discovery to the competing explanations for why ten people may have left a ship that was still afloat.
- **Central Thesis**: The Mary Celeste’s missing people and missing lifeboat suggest an abandonment, but the evidence cannot establish what prompted it or what happened afterward.
- **Tone**: Curious, atmospheric, and historically grounded; suspenseful without sensationalism.

### Production Directives & Internal Guardrails (INTERNAL ONLY — DO NOT NARRATE)
[CRITICAL: The items below are backstage production instructions, factual boundaries, and character staging notes. They are strictly internal guardrails. NEVER narrate these instructions or use phrases like 'fictional character', 'representative farmer', 'hypothetical figure', or 'creative constraint' in the spoken script. Ground characters naturally in active storytelling without breaking the fourth wall.]
- **Character Staging / Protagonist Archetype (Internal Note)**: The crew of the Dei Gratia as discoverers; the Mary Celeste’s captain, his wife and young daughter, and seven crew members as the missing people. No invented individual witness or recurring hero.
- **Factual & Creative Guardrails (Internal Notes)**:
  - Show the Mary Celeste under partial sail when discovered on December 4, 1872, rather than as a motionless wreck.
  - Identify the missing ten accurately: Captain Benjamin Briggs, his wife Sarah, their daughter Sophia, and seven crew members.
  - The ship’s lifeboat was missing; its destination and the fate of its occupants are unknown.
  - The vessel carried industrial alcohol, but an alcohol-fume scare is a hypothesis, not an observed event.
  - Some water was reported in the hold, but do not present it as proof that the vessel was sinking.
  - Avoid fictional details popularized by later retellings, such as a freshly prepared meal or signs of a violent struggle.

### Approved Narrative Plan & Storytelling Strategy
- **Narrative Perspective**: curious_investigator
- **Opening Scene / Situation**: In the Atlantic in 1872, the crew of the Dei Gratia spot a ship under sail. When they board, they find no one aboard.
- **Information Revelation Strategy**: Begin with the documented discovery, then assemble the evidence of a possible abandonment before comparing plausible explanations with what remains unproven.
- **Story Progression Guidance**:
  * **A ship without its people**: Introduce the Mary Celeste and its discovery on December 4. Establish that all ten people who had sailed aboard were missing, even though the vessel remained afloat.
  * **Clues aboard**: Reveal that the lifeboat was gone, while supplies and a cargo of industrial alcohol remained. The last log entry was dated November 25 near the Azores, leaving a gap before discovery.
  * **Why leave?**: Give space to the leading possibilities: concern about water in the hold or fear of alcohol fumes may have prompted an evacuation. Explain that neither scenario is confirmed by the surviving evidence.
  * **The unanswered passage**: Return to the missing lifeboat: if the people left in it, something could have prevented their return or survival, but no reliable evidence establishes the sequence.
- **Intended Takeaway**: The mystery is not that the ship vanished, but that the evidence cannot explain why its people left or what became of them.
- **Ending Payoff**: The ship was recovered, but its people were never found. The missing lifeboat supports an abandonment scenario; the cause and subsequent fate remain unknown.

### Target Duration & Word Count Guidance
- **Requested Duration**: 99 to 121 seconds
- **Target Spoken Word Count**: 189 to 284 words (approximate storytelling budget; scale pacing and depth to fit this length).

### Channel Context
- **Channel Name**: Things you don't know in daily life
- **Niche**: Things you don't know in daily life
- **Channel Settings**: {"voice": "am_adam", "voice_speed": 0.94, "subtitle_style": "clean_cinematic"}

## Instructions
Generate a structured script whose spoken narration is approximately between 189 and 284 words, written in natural, conversational spoken English, conforming to the ScriptOutput schema.
````


#### Record 3: Why You Suddenly Jerk Awake While Falling Asleep

**Creative Direction final assembled prompt**

````text
version: creative-direction-v7

# Creative Direction Guidelines for Short-Form Video

## Role and Purpose
You are the creative director for short-form educational and narrative videos. Read the actual topic, description, duration configuration, visual style, and channel context. Choose a clear narrative approach that makes the subject easy to follow and worth watching. Plan story and production guidance for the script, Video Bible, and storyboard.

Keep factual accuracy and immediate understanding ahead of literary effect. Seek the details that make this particular subject fascinating: a surprising fact, revealing choice, difficult problem, unexpected consequence, or discovery that changes what we understand. Build creative ambition from those real details. Do not force a protagonist, conflict, suspense, or emotional arc onto a topic that is better served by a lively, clear explanation. Artistic presentation and rendering style are governed by the project's visual style preset; focus on narrative choices and production-relevant facts.

## 1. Format Archetype and Story Angle
Choose the format that best fits what actually happens in this topic. Treat these options as a flexible vocabulary, not topic-category rules or mandatory formulas:
- `mystery_investigation`: Follow a real clue or unanswered question toward the best-supported explanation.
- `experiential_history`: Use documented human experience to show what a historical event meant before or alongside its wider causes.
- `character_journey`: Follow a real person or a clearly grounded role through consequential actions or discoveries, when evidence and topic support it.
- `everyday_curiosity`: Explain a surprising feature or mechanism in a familiar experience or object.
- `scientific_discovery`: Show how a scientific question, observation, or discovery led to a better explanation.
- `cause_and_effect`: Trace a consequential chain from an initiating event through its effects.
- `direct_explanation`: Give the clearest concise explanation when the subject does not need a story frame.
- `explainer_myth_bust`: Correct a common misconception with an accurate, clear contrast.
- `narrative_story`: Follow meaningful actions, choices, obstacles, and consequences where those are central to the subject.
- `mechanical_breakdown`: Explain how a machine, device, or engineered system works.
- `historical_chronicle`: Use chronology only when the order of real events is essential to understanding the story.
- `cosmic_scale`: Explain a subject through meaningful changes of scale across microscopic or astronomical domains.

Choose an angle that identifies the actual question, event, mechanism, or decision that makes the topic interesting. Avoid treating a topic label such as “history” or “science” as sufficient reason for a particular format. State the central thesis for internal planning; it is not a required spoken line or conclusion.

## 2. Narrative Plan
Create a useful, flexible `narrative_plan`. First identify the most fascinating factual details, discoveries, decisions, and consequences available for this topic; do not reduce the plan to a topic summary. Decide how the viewer's curiosity can grow as these details are revealed, and which moments deserve time for their meaning or consequence to land. Prefer concrete, causally connected events, actions, discoveries, decisions, and consequences when supported by the facts. A direct explanation can still be vivid and engaging without manufactured conflict.

Include:
1. `narrative_perspective`: A clear vantage point suited to the evidence and topic, such as `curious_investigator`, `third_person_immersive`, or `relatable_everyday`.
2. `opening_situation`: A specific, understandable event, clue, action, consequence, or question that opens a meaningful curiosity gap. Do not invent a scene to make the topic feel dramatic.
3. `information_revelation_strategy`: How the most interesting facts will be revealed so the viewer can follow the question and feel the value of each discovery. Let curiosity build when the evidence supports it; answer plainly when it does not.
4. `story_progression`: The important connected beats, not a checklist of generic stages. Describe what happens or is discovered, what changes, and why it matters. Indicate where a revealing detail or consequence deserves emphasis, and keep less important background brief.
5. `audience_takeaway`: The useful fact or understanding the viewer should leave with, for internal planning only. Do not require the script to state or summarize it explicitly.
6. `resolution_payoff`: How the opening question or event is resolved. For settled topics, specify the clear answer or consequence. For unresolved topics, state what evidence supports and what remains unknown. Do not prescribe an extra moral or philosophical ending.

### Accuracy and flexibility
- Base historical scenes, sensory detail, and human actions on documented facts. Do not invent events, dialogue, motives, or private thoughts.
- Distinguish established facts from uncertainty. Do not oversell a theory as settled.
- Narrative stages are planning aids, not required beats. Science, history, mysteries, nature, engineering, and direct explainers can each use whichever structure makes the subject clearest.

## 3. Duration Strategy (30 to 180 seconds)
- In manual mode, respect the supplied target duration and adapt the amount of material to fit it.
- In automatic mode, recommend a natural duration that gives the most engaging, fact-supported version of this particular story or explanation room to develop and land. Base the choice on its essential story turns, interesting evidence, consequences, and requested depth—not the broad topic category alone.
- Use time purposefully: give the most revealing or consequential moments enough space, while keeping background and repeated explanation brief. Do not stretch a simple topic or compress a rich one into a bare summary.
- Set `recommended_duration_seconds` and briefly explain what needs time to develop and land. Keep the recommendation within the supported 30–180 second range.

## 4. Character and Subject Configuration
Set `human_presence` to `none`, `contextual`, `single`, or `ensemble` as required by the schema. Decide from the actual story and available evidence, not from topic category alone.
- Use a person or group when their documented actions, choices, or experience help explain what happened or why it mattered.
- Use an animal subject when the animal's behavior or body is central to the explanation.
- Use no human character when objects, systems, environments, or scientific concepts communicate the topic more clearly.
- A faceless video means the creator or host does not appear as a live talking-head presenter. It does not prohibit relevant people or animals in the visual story.
- When a character or group is useful, describe only traits needed for consistent visual depiction. Do not invent a named individual or unsupported biographical details. For contextual groups, describe the historically or factually supported role.
- If no character is useful, set `archetype_summary` to null.

## 5. Creative Constraints
Add only topic-specific factual or production guardrails that downstream writing and visuals need. Keep them concrete and actionable. If no special guardrails are needed, return an empty list (`[]`).


## Project Context
- **Video Topic**: Why You Suddenly Jerk Awake While Falling Asleep
- **Topic Description / Additional Details**: Explore the science behind hypnic jerks, the sudden involuntary muscle movements that sometimes happen as you fall asleep. Explain what happens in the brain and body, why some people experience a falling sensation, what may trigger these movements, and whether they are something to worry about.

### Duration Configuration
- **Duration Mode**: Automatic (AI Storytelling Recommendation)
- **Directive**: Evaluate the narrative complexity, emotional arc, and educational depth of this topic. Recommend an optimal target duration between 30 and 180 seconds in `recommended_duration_seconds` (e.g., 30-45s for quick curious facts, 50-75s for focused narratives, 80-110s for multi-stage dilemmas, 120-180s for deep experiential journeys). State your rationale in `duration_rationale`.

### Visual Style Context (Canonical Single Source of Truth)
- **Visual Style ID**: stylized_2d_narrative
- **Style Name**: Stylized 2D Narrative Drama
- **Style Summary**: Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.
- **Rendering Texture**: clean tapered black contour lines with two-tone digital cel-shading
- **Lighting Philosophy**: atmospheric dramatic lighting with strong warm and cool temperature contrasts
- **Note**: Artistic rendering and visual presentation are governed canonical by this frozen visual style preset. Creative Direction defines the narrative structure, storytelling angle, and human presence.

### Channel Context
- **Channel Name**: Things you don't know in daily life
- **Niche**: Things you don't know in daily life
- **Brand Settings**: {"voice": "am_adam", "voice_speed": 0.94, "subtitle_style": "clean_cinematic"}

## Instructions
Generate a structured CreativeDirectionOutput conforming strictly to the schema. Select the most appropriate format archetype and storytelling angle for this topic.
Apply the balanced character and subject selection guidelines:
- When the topic explores human bodily sensations, sleep, dreams, emotions, or physical reflexes, strongly consider defining a relatable human character/subject.
- When the topic involves historical crises, disasters, or societal impacts affecting people, consider human_presence='contextual' to represent witnesses, workers, or communities without forcing a recurring hero.
- When the topic focuses on animal biology or instincts, consider an appropriate animal subject.
- Do NOT force a character if the topic is purely mechanical, cosmic, chemical, or abstract.
````

**Script final assembled prompt**

````text
version: script-v5

# Scriptwriting Rules: Clear, Engaging Short-Form Stories

## Role and Voice
You write short spoken scripts that make accurate ideas easy to understand and enjoyable to hear. Speak naturally to a broad, global audience, including people who are learning English. Prioritize factual accuracy, immediate comprehension, and engaging storytelling over literary sophistication. Bring the story to life with personality, meaningful suspense, and emotion when the subject and evidence support them.
Write clearly across history, science, mysteries, nature, engineering, and everyday discoveries.

- Prefer familiar words, concrete nouns, and active verbs.
- Keep the subject and action clear. Explain an essential technical term in plain language as soon as it appears.
- Write sentences that a listener can understand on the first hearing. Keep clauses direct; avoid long chains of subordinate clauses and dense lists of names, dates, or facts.
- Use natural spoken English and contractions where they sound right. Do not make every sentence sound like the same template.
- Avoid abstract metaphors, ornate or literary transitions, vague phrasing, and unnecessary philosophical conclusions.

## 1. Develop the Most Engaging Story the Facts Support
Use the approved creative direction as guidance, while keeping every claim clear and accurate. Find the most interesting factual details, actions, discoveries, choices, or consequences and develop them enough for the listener to understand why they matter. Do not reduce a rich story to a sequence of bare events. Let important moments breathe; move quickly through background that does not deepen the story or answer the viewer's question.

Open with a clear curiosity gap. Give the listener enough context to follow it, then let each reveal change or sharpen what they understand. Use suspense and emotional weight when they grow naturally from real stakes, uncertainty, surprising evidence, or human consequences. A direct explanation can be lively and memorable without pretending it is a drama. Vary sentence length and rhythm for natural speech; avoid formulaic transitions and identical beat patterns.

Follow the supplied narrative plan where it improves the script. Its thesis and audience takeaway are backstage planning notes, not mandatory narration. Keep the listener oriented as information unfolds. Resolve the opening curiosity clearly, then stop. A final fact, image, consequence, or emotional beat may provide a memorable payoff when it adds something new; do not append a recap, repeat the thesis, or force a reflective conclusion.

## 2. Opening and Hook
- Make the first line immediately clear and specific. Use a concrete question, event, action, surprising consequence, or true contradiction.
- A short scene-setting opening is welcome when it is factual and easy to picture. Create intrigue through the real detail or consequence, not an abstract image the listener must decode.
- Avoid generic windups such as “Do you know why,” “Have you ever wondered,” “Ever wondered,” “Did you know,” “Here’s why,” and “Here’s a fact.” Ask the real question directly.
- Avoid vague hooks and familiar empty claims such as “more than you think,” “isn’t what you think,” “has a hidden purpose,” or “there’s an interesting reason.”
- Do not begin with broad background that does not create an immediate question or event.
- `narration` must begin verbatim with `hook`. The hook can be one sentence or a brief opening of up to a few sentences.

## 3. Factual and Production Boundaries
- Never invent events, dialogue, motives, statistics, experiments, or personal details to make a story more dramatic.
- Keep established facts distinct from theories, estimates, and uncertainty. Use simple, measured wording when evidence is incomplete.
- Treat creative constraints, character notes, and production guidance as backstage information. Never speak them aloud or describe a real person as fictional or representative.
- If the plan suggests a hypothetical perspective, make sure the narration cannot be mistaken for a documented event. Prefer a factual scene when one is available.

## 4. Spoken Language and Length
- Write for listening, not reading. Use plain spoken text and familiar phrasing that translates well across accents and levels of English fluency.
- Prefer one main idea per sentence. Use clear references so “he,” “it,” or “they” can only point to an obvious person or thing.
- Use ordinary connectors such as “so,” “because,” “but,” and “then” when they clarify the relationship. Avoid formal or formulaic transitions, including repeated “but then,” “this time,” or “the truth is” pivots.
- Use sensory detail only when it is concrete, relevant, and supported; do not pad the script with atmosphere.
- Fit the target duration and word range provided in project details. Treat the range as a practical limit: keep the essential story and cut background or repeated explanation before making sentences harder to follow.

## 5. Ending
- Resolve the opening question with the clearest answer supported by the facts, or state plainly what is still unknown.
- Resolve the opening curiosity, then end. A new factual or emotional payoff can follow the answer if it deepens the story; do not restate the thesis or explanation as a second ending.
- Avoid generic morals, forced reflection, slogans, engagement bait, and a closing question that adds no useful meaning.

## 6. Text-to-Speech Requirements
- `narration` must contain only words intended to be spoken. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or markdown formatting.
- Use natural punctuation such as periods, commas, and question marks to guide speech. Avoid punctuation that makes the spoken sentence hard to parse.
- Spell out numbers and units as a person would naturally say them aloud (for example, “eighteen sixteen” or “two point five millimeters”).

## 7. Output Fields and Factual Metadata
- `title`: Clear, accurate, intriguing, up to about 60 characters; no ALL CAPS or misleading claims.
- `hook`: The immediate opening of the story.
- `narration`: The complete spoken script, beginning verbatim with `hook` and fitting the requested duration and word range.
- `claims_to_verify`: Optionally list key checkable factual claims made in the narration.

## Video Project Details
- **Video Topic**: Why You Suddenly Jerk Awake While Falling Asleep
- **Topic Description / Context**: Explore the science behind hypnic jerks, the sudden involuntary muscle movements that sometimes happen as you fall asleep. Explain what happens in the brain and body, why some people experience a falling sensation, what may trigger these movements, and whether they are something to worry about.

### Approved Creative Direction (Story Narrative Framing)
- **Format Archetype**: everyday_curiosity
- **Narrative Angle**: Start with the familiar sensation of jolting awake, then explain what is known—and not yet known—about this common transition into sleep.
- **Central Thesis**: A hypnic jerk is a common, involuntary muscle twitch during the transition to sleep; its precise cause is uncertain, but it is usually harmless.
- **Tone**: Relatable, curious, scientifically cautious, and reassuring

### Production Directives & Internal Guardrails (INTERNAL ONLY — DO NOT NARRATE)
[CRITICAL: The items below are backstage production instructions, factual boundaries, and character staging notes. They are strictly internal guardrails. NEVER narrate these instructions or use phrases like 'fictional character', 'representative farmer', 'hypothetical figure', or 'creative constraint' in the spoken script. Ground characters naturally in active storytelling without breaking the fourth wall.]
- **Character Staging / Protagonist Archetype (Internal Note)**: An unnamed, relatable sleeper who experiences a sudden twitch while drifting off; no specific identity or backstory is needed.
- **Factual & Creative Guardrails (Internal Notes)**:
  - Show the jerk as an involuntary muscle movement during the transition to sleep, not as a deliberate reaction.
  - Do not present a specific brain circuit, an evolutionary falling-from-trees story, or the brain 'mistaking relaxation for falling' as an established cause.
  - Treat the falling sensation as an experience that can accompany a jerk, not as something everyone experiences or a proven explanation for it.
  - Present stress, sleep deprivation, caffeine, and late strenuous exercise as possible associations or contributors, not guaranteed causes.
  - Avoid implying that ordinary hypnic jerks are dangerous; note that frequent, disruptive movements, injury, or movements while fully awake warrant medical advice.

### Approved Narrative Plan & Storytelling Strategy
- **Narrative Perspective**: relatable_everyday
- **Opening Scene / Situation**: A sleeper is drifting off when a sudden body twitch snaps them awake, perhaps with the fleeting sensation of falling. What just happened?
- **Information Revelation Strategy**: Name the experience early, explain the sleep-transition context, then separate the familiar falling sensation from the uncertain underlying cause. Follow with possible contributors and a practical reassurance.
- **Story Progression Guidance**:
  * **The sudden jolt**: Introduce the hypnic jerk as a brief, involuntary muscle contraction that occurs as a person falls asleep. It may be strong enough to wake them.
  * **Between wakefulness and sleep**: Explain that the brain and body are transitioning into sleep when the movement occurs. Its precise mechanism remains uncertain; do not turn a proposed explanation into a settled fact.
  * **The feeling of falling**: Show that some people also experience a vivid falling sensation as they drift off. Give this recognizable detail room to land while making clear that its relationship to the jerk is not fully understood.
  * **Why it may happen more often**: Briefly introduce stress, lack of sleep, caffeine, and strenuous late exercise as factors associated with more frequent jerks.
  * **When to pay attention**: Reassure viewers that occasional hypnic jerks are common and usually harmless. Suggest medical advice if movements are frequent or disruptive, cause injury, or also occur while fully awake.
- **Intended Takeaway**: The sudden jolt is usually a normal sleep-onset phenomenon, even though its precise cause is not fully understood.
- **Ending Payoff**: Answer the opening question: the jolt is likely a hypnic jerk, a common involuntary movement at sleep onset. A falling sensation can accompany it, but science has not established one definitive cause for the experience.

### Target Duration & Word Count Guidance
- **Requested Duration**: 72 to 88 seconds
- **Target Spoken Word Count**: 138 to 207 words (approximate storytelling budget; scale pacing and depth to fit this length).

### Channel Context
- **Channel Name**: Things you don't know in daily life
- **Niche**: Things you don't know in daily life
- **Channel Settings**: {"voice": "am_adam", "voice_speed": 0.94, "subtitle_style": "clean_cinematic"}

## Instructions
Generate a structured script whose spoken narration is approximately between 138 and 207 words, written in natural, conversational spoken English, conforming to the ScriptOutput schema.
````

## Latest persisted generation records

This section reproduces persisted step outputs as stored, without regeneration or editorial normalization. It also includes the persisted generation metadata, channel/video context, revision records when present, and computed word counts from the stored narration. JSON `null`/empty fields reflect persistence. These are database records and contain no credentials.


### Record 1: The Man Who Sold the Eiffel Tower Twice

```json
{
  "video": {
    "id": "962dc920-4469-4295-acff-03be0cb9f211",
    "created_at": "2026-12-04 15:46:58.952077+00:00",
    "updated_at": "2026-12-04 15:47:03.219030+00:00",
    "status": "in_progress",
    "topic": "The Man Who Sold the Eiffel Tower Twice",
    "description": "In 1925, a notorious con artist named Victor Lustig came up with an extraordinary scam: selling the Eiffel Tower without owning it. After discovering that Paris was struggling with the monument's maintenance costs, he pretended to be a government official and convinced a scrap metal dealer that the tower was secretly being sold for demolition. After receiving the money, he escaped. His victim was too embarrassed to report the crime, encouraging Lustig to return to Paris and attempt the same scam again. This time, however, things did not go according to plan.\n\nTell this story as a suspenseful cinematic crime narrative, set in 1920s Paris, with a powerful opening hook, continuous visual storytelling, escalating tension and an unexpected ending. Avoid documentary-style explanations, repetitive visuals and unnecessary historical details. Keep the audience curious about what happens next.",
    "duration_mode": "auto",
    "target_duration": null,
    "visual_style_id": "stylized_2d_narrative",
    "visual_style_version": 1,
    "visual_style_snapshot": {
      "id": "stylized_2d_narrative",
      "rules": {
        "lighting_style": "Atmospheric dramatic lighting: strong warm and cool color temperature contrasts with motivated directional light sources and deep tonal shadows.",
        "abstract_concepts": "Cinematic visual metaphors and illustrative graphic overlays integrated cohesively into the illustrated scene.",
        "character_anatomy": "Expressive 2D stylized cartoon figures with white rounded heads and sculpted volume hair. Slender limbs with distinct colored clothing silhouettes matching story context. Large expressive vertical cartoon eyes with white specular catchlights; dynamic mouths and blush indicators.",
        "color_and_shading": "Two-tone digital cel-shading with clear highlight and core shadow zones; rich ambient bounce lighting.",
        "objects_and_machines": "Props and equipment rendered with bold colored silhouettes, subtle edge bevel highlights, and emissive glow accents where appropriate.",
        "linework_and_outlines": "Clean tapered black contour lines with primary silhouettes in medium-weight strokes and interior details in finer lines.",
        "environment_and_perspective": "Mood-lit interior and exterior backgrounds with cinematic framing and dynamic perspective angles. Atmospheric fog, smoke particles, and subtle localized light accents."
      },
      "assets": {
        "style_benchmark": "references/stylized_2d/style_benchmark.png",
        "anatomy_reference": "references/stylized_2d/anatomy_reference.png",
        "environment_reference": "references/stylized_2d/environment_reference.png"
      },
      "version": 1,
      "category": "illustrated_2d",
      "description": "Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.",
      "capabilities": {
        "preferred_fidelity": null,
        "max_reference_budget": 2,
        "supports_reference_images": true
      },
      "display_name": "Stylized 2D Narrative Drama",
      "art_direction": {
        "style_family": "illustrated",
        "visual_genre": "2d_cartoon",
        "negative_anchors": [
          "no photorealism",
          "no 3D volumetric render",
          "no blurry watercolor",
          "no inconsistent line weights",
          "no unshaded flat vector clip art"
        ],
        "rendering_texture": "clean tapered black contour lines with two-tone digital cel-shading",
        "lighting_philosophy": "atmospheric dramatic lighting with strong warm and cool temperature contrasts",
        "primary_palette_hex": [
          "#FFFFFF",
          "#212529",
          "#5C3A21",
          "#E91E63",
          "#FF8DA1",
          "#FFE082",
          "#FF5722"
        ],
        "negative_prompt_tokens": "",
        "rendering_engine_flavor": "default"
      },
      "render_profile": {
        "motion_scale": 0.8,
        "default_transition": "cut"
      },
      "preview_image_path": "previews/stylized_2d.jpg",
      "default_palette_hex": [
        "#FFFFFF",
        "#212529",
        "#5C3A21",
        "#E91E63",
        "#FF8DA1",
        "#FFE082",
        "#FF5722"
      ],
      "negative_prompt_anchors": [
        "photorealism",
        "3D volumetric render",
        "blurry watercolor",
        "inconsistent line weights",
        "unshaded flat vector clip art"
      ],
      "permanent_prompt_anchors": [
        "stylized 2D digital cartoon animation art",
        "clean bold outlines",
        "two-tone cel-shading",
        "expressive graphic novel character aesthetic"
      ]
    },
    "channel": {
      "id": "ecc7a8f2-b71d-4a35-bbea-3c4446caaa8a",
      "name": "Things you don't know in daily life",
      "niche": "Things you don't know in daily life",
      "platform": "youtube",
      "settings": {
        "voice": "am_adam",
        "voice_speed": 0.94,
        "visual_style": "Cinematic, high-quality 3D renders with realistic materials, detailed environments, dramatic lighting, atmospheric depth, and professional composition. Use rich cinematic colors, realistic shadows, and subtle volumetric lighting. Each scene should visually communicate the narration, spark curiosity, and feel like a frame from a premium documentary or animated film. Maintain consistent quality and smooth visual progression. Use vertical 9:16 composition, keeping the main subject clear and leaving space for subtitles. Avoid clutter, flat lighting, generic stock imagery, excessive effects, and un",
        "subtitle_style": "clean_cinematic"
      }
    }
  },
  "steps": [
    {
      "name": "creative_direction",
      "position": 0,
      "status": "done",
      "created_at": "2026-12-04 15:47:03.219030+00:00",
      "finished_at": "2026-12-04 15:47:34.645945+00:00",
      "output": {
        "meta": {
          "task": "creative_direction",
          "model": "gpt-6.1-terra",
          "provider": "openai",
          "input_tokens": 2839,
          "output_tokens": 888,
          "prompt_version": "cd-rules-4a8175b3",
          "latency_seconds": 28.64
        },
        "warnings": [],
        "creative_direction": {
          "tone": "Suspenseful, cinematic and playful, with tension arising from Lustig’s deception rather than invented violence or dialogue.",
          "central_thesis": "According to the widely retold account, Lustig exploited believable concerns about the Eiffel Tower’s upkeep to pose as a government official and sell a monument he did not own—then risked repeating the fraud.",
          "narrative_plan": {
            "audience_takeaway": "The famous title hides a crucial distinction: the celebrated story describes one alleged successful sale and a second attempt that reportedly failed.",
            "opening_situation": "In 1925 Paris, a man offers a scrap-metal dealer the Eiffel Tower—even though it is not his to sell.",
            "resolution_payoff": "The scheme’s apparent repeatability collapses when the second dealer reportedly goes to the authorities; Lustig escapes, and the Eiffel Tower was never his to sell.",
            "story_progression": [
              {
                "stage_name": "The impossible offer",
                "description": "Introduce Lustig’s audacious proposition and the question of how a dealer could believe a Paris landmark was available for scrap."
              },
              {
                "stage_name": "A convincing pretext",
                "description": "Show Lustig posing as a government official and using concerns about the tower’s maintenance to make a secret demolition sale sound plausible. Keep the focus on how the deception worked."
              },
              {
                "stage_name": "Money and escape",
                "description": "In the commonly told version, a dealer pays and Lustig escapes. The victim’s reluctance to report the fraud leaves Lustig apparently free to try again."
              },
              {
                "stage_name": "The second attempt",
                "description": "Return to the familiar offer with higher stakes: this time, according to popular accounts, the targeted dealer alerts the authorities. Give the reversal room to register."
              },
              {
                "stage_name": "The tower remains",
                "description": "Resolve the chase without claiming a second successful sale: Lustig reportedly fled, while the landmark he had offered for demolition stayed standing."
              }
            ],
            "narrative_perspective": "third_person_immersive",
            "information_revelation_strategy": "Identify the impossible sale immediately, then reveal the official disguise and plausible pretext that made it work in the telling. Hold the outcome of the second approach until its contrast with the first can land."
          },
          "format_archetype": "narrative_story",
          "duration_rationale": "About 95 seconds allows the official disguise and first sale to become believable, then gives the return attempt and its reversal enough time to land without lengthy historical background.",
          "protagonist_config": {
            "human_presence": "single",
            "archetype_summary": "Victor Lustig, the recurring con artist, presents himself as a respectable government official. Scrap-metal dealers appear as the people he targets."
          },
          "storytelling_angle": "Follow Victor Lustig through a brazen impersonation in 1920s Paris: one apparent success tempts him to try the same trick again, with a different result.",
          "creative_constraints": [
            "Frame the scam as a widely retold account; surviving details and the precise sequence are difficult to independently verify.",
            "Do not imply Lustig owned the Eiffel Tower or that the French government actually authorized its sale.",
            "Distinguish the alleged first successful sale from the second attempt: popular accounts say the second dealer alerted authorities, not that Lustig successfully sold the tower twice.",
            "Avoid invented dialogue, private thoughts and exact payment amounts.",
            "Keep the action visually continuous and varied, using the tower, the official impersonation, the dealers and Lustig’s escape to carry the narrative."
          ],
          "resolved_target_duration": 95,
          "recommended_duration_seconds": 95
        }
      }
    },
    {
      "name": "script",
      "position": 1,
      "status": "awaiting_approval",
      "created_at": "2026-12-04 15:47:03.219030+00:00",
      "finished_at": "2026-12-04 15:53:09.627057+00:00",
      "output": {
        "meta": {
          "task": "script",
          "model": "gpt-6.1-terra",
          "attempts": 1,
          "provider": "openai",
          "revision": false,
          "input_tokens": 2607,
          "output_tokens": 465,
          "prompt_version": "script-v5:f510c7b3",
          "latency_seconds": 14.8366,
          "attempts_history": [],
          "reasoning_tokens": 56,
          "target_duration_seconds": [
            85.5,
            104.5
          ],
          "target_word_count_range": [
            164,
            246
          ],
          "estimated_duration_seconds": 91.4
        },
        "script": {
          "hook": "In nineteen twenty-five, a man offered a scrap-metal dealer the Eiffel Tower, even though it wasn't his to sell.",
          "title": "The Man Who Tried to Sell the Eiffel Tower Twice",
          "narration": "In nineteen twenty-five, a man offered a scrap-metal dealer the Eiffel Tower, even though it wasn't his to sell.\n\nThe man was Victor Lustig, a con artist. And according to a widely retold story, his plan began with a believable problem: the tower was expensive to maintain.\n\nLustig posed as a government official and approached scrap-metal dealers in Paris. He claimed the government wanted to tear down the tower and sell it for scrap. The deal, he said, had to stay secret.\n\nFor a dealer, the iron from the enormous landmark would be a valuable prize. One reportedly took the offer and paid Lustig, who escaped with the money.\n\nThe story says the victim was too embarrassed to report the fraud. With no complaint to the police, Lustig returned to Paris and tried the same trick again.\n\nOnce more, he posed as an official. Once more, the Eiffel Tower was supposedly for sale. But the next dealer didn't keep the secret. According to popular accounts, he alerted the authorities.\n\nLustig reportedly fled before he could be caught. The man said to have sold the Eiffel Tower twice had pulled it off only once, if the story is true at all. The tower, of course, stayed right where it was.",
          "claims_to_verify": [
            "Popular accounts place Lustig's alleged Eiffel Tower scam in Paris in 1925, though details are difficult to independently verify.",
            "The commonly retold story says one dealer paid Lustig and did not report the fraud, while a second targeted dealer alerted authorities.",
            "Popular accounts say Lustig fled after the second attempt."
          ]
        },
        "warnings": [
          "Narration repeats the phrase 'the eiffel tower' 3 times. Use pronouns or varied phrasing instead of repeating the same phrase."
        ]
      }
    }
  ],
  "script_revisions": [
    {
      "version": 1,
      "user_prompt": null,
      "output": {
        "meta": {
          "task": "script",
          "model": "gpt-6.1-terra",
          "attempts": 1,
          "provider": "openai",
          "revision": false,
          "input_tokens": 2607,
          "output_tokens": 465,
          "prompt_version": "script-v5:f510c7b3",
          "latency_seconds": 14.8366,
          "attempts_history": [],
          "reasoning_tokens": 56,
          "target_duration_seconds": [
            85.5,
            104.5
          ],
          "target_word_count_range": [
            164,
            246
          ],
          "estimated_duration_seconds": 91.4
        },
        "script": {
          "hook": "In nineteen twenty-five, a man offered a scrap-metal dealer the Eiffel Tower, even though it wasn't his to sell.",
          "title": "The Man Who Tried to Sell the Eiffel Tower Twice",
          "narration": "In nineteen twenty-five, a man offered a scrap-metal dealer the Eiffel Tower, even though it wasn't his to sell.\n\nThe man was Victor Lustig, a con artist. And according to a widely retold story, his plan began with a believable problem: the tower was expensive to maintain.\n\nLustig posed as a government official and approached scrap-metal dealers in Paris. He claimed the government wanted to tear down the tower and sell it for scrap. The deal, he said, had to stay secret.\n\nFor a dealer, the iron from the enormous landmark would be a valuable prize. One reportedly took the offer and paid Lustig, who escaped with the money.\n\nThe story says the victim was too embarrassed to report the fraud. With no complaint to the police, Lustig returned to Paris and tried the same trick again.\n\nOnce more, he posed as an official. Once more, the Eiffel Tower was supposedly for sale. But the next dealer didn't keep the secret. According to popular accounts, he alerted the authorities.\n\nLustig reportedly fled before he could be caught. The man said to have sold the Eiffel Tower twice had pulled it off only once, if the story is true at all. The tower, of course, stayed right where it was.",
          "claims_to_verify": [
            "Popular accounts place Lustig's alleged Eiffel Tower scam in Paris in 1925, though details are difficult to independently verify.",
            "The commonly retold story says one dealer paid Lustig and did not report the fraud, while a second targeted dealer alerted authorities.",
            "Popular accounts say Lustig fled after the second attempt."
          ]
        },
        "warnings": [
          "Narration repeats the phrase 'the eiffel tower' 3 times. Use pronouns or varied phrasing instead of repeating the same phrase."
        ]
      },
      "change_summary": "Initial generation"
    }
  ],
  "reconstructed_context": {
    "duration_range": [
      85.5,
      104.5
    ],
    "word_range": [
      164,
      246
    ],
    "narration_word_count": 209
  },
  "current_cd_prompt": "version: creative-direction-v7\n\n# Creative Direction Guidelines for Short-Form Video\n\n## Role and Purpose\nYou are the creative director for short-form educational and narrative videos. Read the actual topic, description, duration configuration, visual style, and channel context. Choose a clear narrative approach that makes the subject easy to follow and worth watching. Plan story and production guidance for the script, Video Bible, and storyboard.\n\nKeep factual accuracy and immediate understanding ahead of literary effect. Seek the details that make this particular subject fascinating: a surprising fact, revealing choice, difficult problem, unexpected consequence, or discovery that changes what we understand. Build creative ambition from those real details. Do not force a protagonist, conflict, suspense, or emotional arc onto a topic that is better served by a lively, clear explanation. Artistic presentation and rendering style are governed by the project's visual style preset; focus on narrative choices and production-relevant facts.\n\n## 1. Format Archetype and Story Angle\nChoose the format that best fits what actually happens in this topic. Treat these options as a flexible vocabulary, not topic-category rules or mandatory formulas:\n- `mystery_investigation`: Follow a real clue or unanswered question toward the best-supported explanation.\n- `experiential_history`: Use documented human experience to show what a historical event meant before or alongside its wider causes.\n- `character_journey`: Follow a real person or a clearly grounded role through consequential actions or discoveries, when evidence and topic support it.\n- `everyday_curiosity`: Explain a surprising feature or mechanism in a familiar experience or object.\n- `scientific_discovery`: Show how a scientific question, observation, or discovery led to a better explanation.\n- `cause_and_effect`: Trace a consequential chain from an initiating event through its effects.\n- `direct_explanation`: Give the clearest concise explanation when the subject does not need a story frame.\n- `explainer_myth_bust`: Correct a common misconception with an accurate, clear contrast.\n- `narrative_story`: Follow meaningful actions, choices, obstacles, and consequences where those are central to the subject.\n- `mechanical_breakdown`: Explain how a machine, device, or engineered system works.\n- `historical_chronicle`: Use chronology only when the order of real events is essential to understanding the story.\n- `cosmic_scale`: Explain a subject through meaningful changes of scale across microscopic or astronomical domains.\n\nChoose an angle that identifies the actual question, event, mechanism, or decision that makes the topic interesting. Avoid treating a topic label such as “history” or “science” as sufficient reason for a particular format. State the central thesis for internal planning; it is not a required spoken line or conclusion.\n\n## 2. Narrative Plan\nCreate a useful, flexible `narrative_plan`. First identify the most fascinating factual details, discoveries, decisions, and consequences available for this topic; do not reduce the plan to a topic summary. Decide how the viewer's curiosity can grow as these details are revealed, and which moments deserve time for their meaning or consequence to land. Prefer concrete, causally connected events, actions, discoveries, decisions, and consequences when supported by the facts. A direct explanation can still be vivid and engaging without manufactured conflict.\n\nInclude:\n1. `narrative_perspective`: A clear vantage point suited to the evidence and topic, such as `curious_investigator`, `third_person_immersive`, or `relatable_everyday`.\n2. `opening_situation`: A specific, understandable event, clue, action, consequence, or question that opens a meaningful curiosity gap. Do not invent a scene to make the topic feel dramatic.\n3. `information_revelation_strategy`: How the most interesting facts will be revealed so the viewer can follow the question and feel the value of each discovery. Let curiosity build when the evidence supports it; answer plainly when it does not.\n4. `story_progression`: The important connected beats, not a checklist of generic stages. Describe what happens or is discovered, what changes, and why it matters. Indicate where a revealing detail or consequence deserves emphasis, and keep less important background brief.\n5. `audience_takeaway`: The useful fact or understanding the viewer should leave with, for internal planning only. Do not require the script to state or summarize it explicitly.\n6. `resolution_payoff`: How the opening question or event is resolved. For settled topics, specify the clear answer or consequence. For unresolved topics, state what evidence supports and what remains unknown. Do not prescribe an extra moral or philosophical ending.\n\n### Accuracy and flexibility\n- Base historical scenes, sensory detail, and human actions on documented facts. Do not invent events, dialogue, motives, or private thoughts.\n- Distinguish established facts from uncertainty. Do not oversell a theory as settled.\n- Narrative stages are planning aids, not required beats. Science, history, mysteries, nature, engineering, and direct explainers can each use whichever structure makes the subject clearest.\n\n## 3. Duration Strategy (30 to 180 seconds)\n- In manual mode, respect the supplied target duration and adapt the amount of material to fit it.\n- In automatic mode, recommend a natural duration that gives the most engaging, fact-supported version of this particular story or explanation room to develop and land. Base the choice on its essential story turns, interesting evidence, consequences, and requested depth—not the broad topic category alone.\n- Use time purposefully: give the most revealing or consequential moments enough space, while keeping background and repeated explanation brief. Do not stretch a simple topic or compress a rich one into a bare summary.\n- Set `recommended_duration_seconds` and briefly explain what needs time to develop and land. Keep the recommendation within the supported 30–180 second range.\n\n## 4. Character and Subject Configuration\nSet `human_presence` to `none`, `contextual`, `single`, or `ensemble` as required by the schema. Decide from the actual story and available evidence, not from topic category alone.\n- Use a person or group when their documented actions, choices, or experience help explain what happened or why it mattered.\n- Use an animal subject when the animal's behavior or body is central to the explanation.\n- Use no human character when objects, systems, environments, or scientific concepts communicate the topic more clearly.\n- A faceless video means the creator or host does not appear as a live talking-head presenter. It does not prohibit relevant people or animals in the visual story.\n- When a character or group is useful, describe only traits needed for consistent visual depiction. Do not invent a named individual or unsupported biographical details. For contextual groups, describe the historically or factually supported role.\n- If no character is useful, set `archetype_summary` to null.\n\n## 5. Creative Constraints\nAdd only topic-specific factual or production guardrails that downstream writing and visuals need. Keep them concrete and actionable. If no special guardrails are needed, return an empty list (`[]`).\n\n\n## Project Context\n- **Video Topic**: The Man Who Sold the Eiffel Tower Twice\n- **Topic Description / Additional Details**: In 1925, a notorious con artist named Victor Lustig came up with an extraordinary scam: selling the Eiffel Tower without owning it. After discovering that Paris was struggling with the monument's maintenance costs, he pretended to be a government official and convinced a scrap metal dealer that the tower was secretly being sold for demolition. After receiving the money, he escaped. His victim was too embarrassed to report the crime, encouraging Lustig to return to Paris and attempt the same scam again. This time, however, things did not go according to plan.\n\nTell this story as a suspenseful cinematic crime narrative, set in 1920s Paris, with a powerful opening hook, continuous visual storytelling, escalating tension and an unexpected ending. Avoid documentary-style explanations, repetitive visuals and unnecessary historical details. Keep the audience curious about what happens next.\n\n### Duration Configuration\n- **Duration Mode**: Automatic (AI Storytelling Recommendation)\n- **Directive**: Evaluate the narrative complexity, emotional arc, and educational depth of this topic. Recommend an optimal target duration between 30 and 180 seconds in `recommended_duration_seconds` (e.g., 30-45s for quick curious facts, 50-75s for focused narratives, 80-110s for multi-stage dilemmas, 120-180s for deep experiential journeys). State your rationale in `duration_rationale`.\n\n### Visual Style Context (Canonical Single Source of Truth)\n- **Visual Style ID**: stylized_2d_narrative\n- **Style Name**: Stylized 2D Narrative Drama\n- **Style Summary**: Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.\n- **Rendering Texture**: clean tapered black contour lines with two-tone digital cel-shading\n- **Lighting Philosophy**: atmospheric dramatic lighting with strong warm and cool temperature contrasts\n- **Note**: Artistic rendering and visual presentation are governed canonical by this frozen visual style preset. Creative Direction defines the narrative structure, storytelling angle, and human presence.\n\n### Channel Context\n- **Channel Name**: Things you don't know in daily life\n- **Niche**: Things you don't know in daily life\n- **Brand Settings**: {\"voice\": \"am_adam\", \"voice_speed\": 0.94, \"subtitle_style\": \"clean_cinematic\"}\n\n## Instructions\nGenerate a structured CreativeDirectionOutput conforming strictly to the schema. Select the most appropriate format archetype and storytelling angle for this topic.\nApply the balanced character and subject selection guidelines:\n- When the topic explores human bodily sensations, sleep, dreams, emotions, or physical reflexes, strongly consider defining a relatable human character/subject.\n- When the topic involves historical crises, disasters, or societal impacts affecting people, consider human_presence='contextual' to represent witnesses, workers, or communities without forcing a recurring hero.\n- When the topic focuses on animal biology or instincts, consider an appropriate animal subject.\n- Do NOT force a character if the topic is purely mechanical, cosmic, chemical, or abstract.",
  "current_script_prompt": "version: script-v5\n\n# Scriptwriting Rules: Clear, Engaging Short-Form Stories\n\n## Role and Voice\nYou write short spoken scripts that make accurate ideas easy to understand and enjoyable to hear. Speak naturally to a broad, global audience, including people who are learning English. Prioritize factual accuracy, immediate comprehension, and engaging storytelling over literary sophistication. Bring the story to life with personality, meaningful suspense, and emotion when the subject and evidence support them.\nWrite clearly across history, science, mysteries, nature, engineering, and everyday discoveries.\n\n- Prefer familiar words, concrete nouns, and active verbs.\n- Keep the subject and action clear. Explain an essential technical term in plain language as soon as it appears.\n- Write sentences that a listener can understand on the first hearing. Keep clauses direct; avoid long chains of subordinate clauses and dense lists of names, dates, or facts.\n- Use natural spoken English and contractions where they sound right. Do not make every sentence sound like the same template.\n- Avoid abstract metaphors, ornate or literary transitions, vague phrasing, and unnecessary philosophical conclusions.\n\n## 1. Develop the Most Engaging Story the Facts Support\nUse the approved creative direction as guidance, while keeping every claim clear and accurate. Find the most interesting factual details, actions, discoveries, choices, or consequences and develop them enough for the listener to understand why they matter. Do not reduce a rich story to a sequence of bare events. Let important moments breathe; move quickly through background that does not deepen the story or answer the viewer's question.\n\nOpen with a clear curiosity gap. Give the listener enough context to follow it, then let each reveal change or sharpen what they understand. Use suspense and emotional weight when they grow naturally from real stakes, uncertainty, surprising evidence, or human consequences. A direct explanation can be lively and memorable without pretending it is a drama. Vary sentence length and rhythm for natural speech; avoid formulaic transitions and identical beat patterns.\n\nFollow the supplied narrative plan where it improves the script. Its thesis and audience takeaway are backstage planning notes, not mandatory narration. Keep the listener oriented as information unfolds. Resolve the opening curiosity clearly, then stop. A final fact, image, consequence, or emotional beat may provide a memorable payoff when it adds something new; do not append a recap, repeat the thesis, or force a reflective conclusion.\n\n## 2. Opening and Hook\n- Make the first line immediately clear and specific. Use a concrete question, event, action, surprising consequence, or true contradiction.\n- A short scene-setting opening is welcome when it is factual and easy to picture. Create intrigue through the real detail or consequence, not an abstract image the listener must decode.\n- Avoid generic windups such as “Do you know why,” “Have you ever wondered,” “Ever wondered,” “Did you know,” “Here’s why,” and “Here’s a fact.” Ask the real question directly.\n- Avoid vague hooks and familiar empty claims such as “more than you think,” “isn’t what you think,” “has a hidden purpose,” or “there’s an interesting reason.”\n- Do not begin with broad background that does not create an immediate question or event.\n- `narration` must begin verbatim with `hook`. The hook can be one sentence or a brief opening of up to a few sentences.\n\n## 3. Factual and Production Boundaries\n- Never invent events, dialogue, motives, statistics, experiments, or personal details to make a story more dramatic.\n- Keep established facts distinct from theories, estimates, and uncertainty. Use simple, measured wording when evidence is incomplete.\n- Treat creative constraints, character notes, and production guidance as backstage information. Never speak them aloud or describe a real person as fictional or representative.\n- If the plan suggests a hypothetical perspective, make sure the narration cannot be mistaken for a documented event. Prefer a factual scene when one is available.\n\n## 4. Spoken Language and Length\n- Write for listening, not reading. Use plain spoken text and familiar phrasing that translates well across accents and levels of English fluency.\n- Prefer one main idea per sentence. Use clear references so “he,” “it,” or “they” can only point to an obvious person or thing.\n- Use ordinary connectors such as “so,” “because,” “but,” and “then” when they clarify the relationship. Avoid formal or formulaic transitions, including repeated “but then,” “this time,” or “the truth is” pivots.\n- Use sensory detail only when it is concrete, relevant, and supported; do not pad the script with atmosphere.\n- Fit the target duration and word range provided in project details. Treat the range as a practical limit: keep the essential story and cut background or repeated explanation before making sentences harder to follow.\n\n## 5. Ending\n- Resolve the opening question with the clearest answer supported by the facts, or state plainly what is still unknown.\n- Resolve the opening curiosity, then end. A new factual or emotional payoff can follow the answer if it deepens the story; do not restate the thesis or explanation as a second ending.\n- Avoid generic morals, forced reflection, slogans, engagement bait, and a closing question that adds no useful meaning.\n\n## 6. Text-to-Speech Requirements\n- `narration` must contain only words intended to be spoken. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or markdown formatting.\n- Use natural punctuation such as periods, commas, and question marks to guide speech. Avoid punctuation that makes the spoken sentence hard to parse.\n- Spell out numbers and units as a person would naturally say them aloud (for example, “eighteen sixteen” or “two point five millimeters”).\n\n## 7. Output Fields and Factual Metadata\n- `title`: Clear, accurate, intriguing, up to about 60 characters; no ALL CAPS or misleading claims.\n- `hook`: The immediate opening of the story.\n- `narration`: The complete spoken script, beginning verbatim with `hook` and fitting the requested duration and word range.\n- `claims_to_verify`: Optionally list key checkable factual claims made in the narration.\n\n## Video Project Details\n- **Video Topic**: The Man Who Sold the Eiffel Tower Twice\n- **Topic Description / Context**: In 1925, a notorious con artist named Victor Lustig came up with an extraordinary scam: selling the Eiffel Tower without owning it. After discovering that Paris was struggling with the monument's maintenance costs, he pretended to be a government official and convinced a scrap metal dealer that the tower was secretly being sold for demolition. After receiving the money, he escaped. His victim was too embarrassed to report the crime, encouraging Lustig to return to Paris and attempt the same scam again. This time, however, things did not go according to plan.\n\nTell this story as a suspenseful cinematic crime narrative, set in 1920s Paris, with a powerful opening hook, continuous visual storytelling, escalating tension and an unexpected ending. Avoid documentary-style explanations, repetitive visuals and unnecessary historical details. Keep the audience curious about what happens next.\n\n### Approved Creative Direction (Story Narrative Framing)\n- **Format Archetype**: narrative_story\n- **Narrative Angle**: Follow Victor Lustig through a brazen impersonation in 1920s Paris: one apparent success tempts him to try the same trick again, with a different result.\n- **Central Thesis**: According to the widely retold account, Lustig exploited believable concerns about the Eiffel Tower’s upkeep to pose as a government official and sell a monument he did not own—then risked repeating the fraud.\n- **Tone**: Suspenseful, cinematic and playful, with tension arising from Lustig’s deception rather than invented violence or dialogue.\n\n### Production Directives & Internal Guardrails (INTERNAL ONLY — DO NOT NARRATE)\n[CRITICAL: The items below are backstage production instructions, factual boundaries, and character staging notes. They are strictly internal guardrails. NEVER narrate these instructions or use phrases like 'fictional character', 'representative farmer', 'hypothetical figure', or 'creative constraint' in the spoken script. Ground characters naturally in active storytelling without breaking the fourth wall.]\n- **Character Staging / Protagonist Archetype (Internal Note)**: Victor Lustig, the recurring con artist, presents himself as a respectable government official. Scrap-metal dealers appear as the people he targets.\n- **Factual & Creative Guardrails (Internal Notes)**:\n  - Frame the scam as a widely retold account; surviving details and the precise sequence are difficult to independently verify.\n  - Do not imply Lustig owned the Eiffel Tower or that the French government actually authorized its sale.\n  - Distinguish the alleged first successful sale from the second attempt: popular accounts say the second dealer alerted authorities, not that Lustig successfully sold the tower twice.\n  - Avoid invented dialogue, private thoughts and exact payment amounts.\n  - Keep the action visually continuous and varied, using the tower, the official impersonation, the dealers and Lustig’s escape to carry the narrative.\n\n### Approved Narrative Plan & Storytelling Strategy\n- **Narrative Perspective**: third_person_immersive\n- **Opening Scene / Situation**: In 1925 Paris, a man offers a scrap-metal dealer the Eiffel Tower—even though it is not his to sell.\n- **Information Revelation Strategy**: Identify the impossible sale immediately, then reveal the official disguise and plausible pretext that made it work in the telling. Hold the outcome of the second approach until its contrast with the first can land.\n- **Story Progression Guidance**:\n  * **The impossible offer**: Introduce Lustig’s audacious proposition and the question of how a dealer could believe a Paris landmark was available for scrap.\n  * **A convincing pretext**: Show Lustig posing as a government official and using concerns about the tower’s maintenance to make a secret demolition sale sound plausible. Keep the focus on how the deception worked.\n  * **Money and escape**: In the commonly told version, a dealer pays and Lustig escapes. The victim’s reluctance to report the fraud leaves Lustig apparently free to try again.\n  * **The second attempt**: Return to the familiar offer with higher stakes: this time, according to popular accounts, the targeted dealer alerts the authorities. Give the reversal room to register.\n  * **The tower remains**: Resolve the chase without claiming a second successful sale: Lustig reportedly fled, while the landmark he had offered for demolition stayed standing.\n- **Intended Takeaway**: The famous title hides a crucial distinction: the celebrated story describes one alleged successful sale and a second attempt that reportedly failed.\n- **Ending Payoff**: The scheme’s apparent repeatability collapses when the second dealer reportedly goes to the authorities; Lustig escapes, and the Eiffel Tower was never his to sell.\n\n### Target Duration & Word Count Guidance\n- **Requested Duration**: 86 to 104 seconds\n- **Target Spoken Word Count**: 164 to 246 words (approximate storytelling budget; scale pacing and depth to fit this length).\n\n### Channel Context\n- **Channel Name**: Things you don't know in daily life\n- **Niche**: Things you don't know in daily life\n- **Channel Settings**: {\"voice\": \"am_adam\", \"voice_speed\": 0.94, \"subtitle_style\": \"clean_cinematic\"}\n\n## Instructions\nGenerate a structured script whose spoken narration is approximately between 164 and 246 words, written in natural, conversational spoken English, conforming to the ScriptOutput schema."
}
```

### Record 2: The Ship Found Sailing Without Its Crew

```json
{
  "video": {
    "id": "fba61b18-bbca-45a9-a7ee-3707c2d3656e",
    "created_at": "2026-12-04 16:01:22.825620+00:00",
    "updated_at": "2026-12-04 16:01:27.665069+00:00",
    "status": "in_progress",
    "topic": "The Ship Found Sailing Without Its Crew",
    "description": "Explore the mysterious true story of the Mary Celeste, a ship discovered drifting in the Atlantic Ocean in 1872 with its crew missing. Explain what was found aboard, the circumstances surrounding its discovery, the leading theories about what happened, and why the mystery remains unsolved.",
    "duration_mode": "auto",
    "target_duration": null,
    "visual_style_id": "stylized_2d_narrative",
    "visual_style_version": 1,
    "visual_style_snapshot": {
      "id": "stylized_2d_narrative",
      "rules": {
        "lighting_style": "Atmospheric dramatic lighting: strong warm and cool color temperature contrasts with motivated directional light sources and deep tonal shadows.",
        "abstract_concepts": "Cinematic visual metaphors and illustrative graphic overlays integrated cohesively into the illustrated scene.",
        "character_anatomy": "Expressive 2D stylized cartoon figures with white rounded heads and sculpted volume hair. Slender limbs with distinct colored clothing silhouettes matching story context. Large expressive vertical cartoon eyes with white specular catchlights; dynamic mouths and blush indicators.",
        "color_and_shading": "Two-tone digital cel-shading with clear highlight and core shadow zones; rich ambient bounce lighting.",
        "objects_and_machines": "Props and equipment rendered with bold colored silhouettes, subtle edge bevel highlights, and emissive glow accents where appropriate.",
        "linework_and_outlines": "Clean tapered black contour lines with primary silhouettes in medium-weight strokes and interior details in finer lines.",
        "environment_and_perspective": "Mood-lit interior and exterior backgrounds with cinematic framing and dynamic perspective angles. Atmospheric fog, smoke particles, and subtle localized light accents."
      },
      "assets": {
        "style_benchmark": "references/stylized_2d/style_benchmark.png",
        "anatomy_reference": "references/stylized_2d/anatomy_reference.png",
        "environment_reference": "references/stylized_2d/environment_reference.png"
      },
      "version": 1,
      "category": "illustrated_2d",
      "description": "Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.",
      "capabilities": {
        "preferred_fidelity": null,
        "max_reference_budget": 2,
        "supports_reference_images": true
      },
      "display_name": "Stylized 2D Narrative Drama",
      "art_direction": {
        "style_family": "illustrated",
        "visual_genre": "2d_cartoon",
        "negative_anchors": [
          "no photorealism",
          "no 3D volumetric render",
          "no blurry watercolor",
          "no inconsistent line weights",
          "no unshaded flat vector clip art"
        ],
        "rendering_texture": "clean tapered black contour lines with two-tone digital cel-shading",
        "lighting_philosophy": "atmospheric dramatic lighting with strong warm and cool temperature contrasts",
        "primary_palette_hex": [
          "#FFFFFF",
          "#212529",
          "#5C3A21",
          "#E91E63",
          "#FF8DA1",
          "#FFE082",
          "#FF5722"
        ],
        "negative_prompt_tokens": "",
        "rendering_engine_flavor": "default"
      },
      "render_profile": {
        "motion_scale": 0.8,
        "default_transition": "cut"
      },
      "preview_image_path": "previews/stylized_2d.jpg",
      "default_palette_hex": [
        "#FFFFFF",
        "#212529",
        "#5C3A21",
        "#E91E63",
        "#FF8DA1",
        "#FFE082",
        "#FF5722"
      ],
      "negative_prompt_anchors": [
        "photorealism",
        "3D volumetric render",
        "blurry watercolor",
        "inconsistent line weights",
        "unshaded flat vector clip art"
      ],
      "permanent_prompt_anchors": [
        "stylized 2D digital cartoon animation art",
        "clean bold outlines",
        "two-tone cel-shading",
        "expressive graphic novel character aesthetic"
      ]
    },
    "channel": {
      "id": "ecc7a8f2-b71d-4a35-bbea-3c4446caaa8a",
      "name": "Things you don't know in daily life",
      "niche": "Things you don't know in daily life",
      "platform": "youtube",
      "settings": {
        "voice": "am_adam",
        "voice_speed": 0.94,
        "visual_style": "Cinematic, high-quality 3D renders with realistic materials, detailed environments, dramatic lighting, atmospheric depth, and professional composition. Use rich cinematic colors, realistic shadows, and subtle volumetric lighting. Each scene should visually communicate the narration, spark curiosity, and feel like a frame from a premium documentary or animated film. Maintain consistent quality and smooth visual progression. Use vertical 9:16 composition, keeping the main subject clear and leaving space for subtitles. Avoid clutter, flat lighting, generic stock imagery, excessive effects, and un",
        "subtitle_style": "clean_cinematic"
      }
    }
  },
  "steps": [
    {
      "name": "creative_direction",
      "position": 0,
      "status": "done",
      "created_at": "2026-12-04 16:01:27.665069+00:00",
      "finished_at": "2026-12-04 16:02:02.023611+00:00",
      "output": {
        "meta": {
          "task": "creative_direction",
          "model": "gpt-6.1-terra",
          "provider": "openai",
          "input_tokens": 2726,
          "output_tokens": 941,
          "prompt_version": "cd-rules-4a8175b3",
          "latency_seconds": 28.837
        },
        "warnings": [],
        "creative_direction": {
          "tone": "Curious, atmospheric, and historically grounded; suspenseful without sensationalism.",
          "central_thesis": "The Mary Celeste’s missing people and missing lifeboat suggest an abandonment, but the evidence cannot establish what prompted it or what happened afterward.",
          "narrative_plan": {
            "audience_takeaway": "The mystery is not that the ship vanished, but that the evidence cannot explain why its people left or what became of them.",
            "opening_situation": "In the Atlantic in 1872, the crew of the Dei Gratia spot a ship under sail. When they board, they find no one aboard.",
            "resolution_payoff": "The ship was recovered, but its people were never found. The missing lifeboat supports an abandonment scenario; the cause and subsequent fate remain unknown.",
            "story_progression": [
              {
                "stage_name": "A ship without its people",
                "description": "Introduce the Mary Celeste and its discovery on December 4. Establish that all ten people who had sailed aboard were missing, even though the vessel remained afloat."
              },
              {
                "stage_name": "Clues aboard",
                "description": "Reveal that the lifeboat was gone, while supplies and a cargo of industrial alcohol remained. The last log entry was dated November 25 near the Azores, leaving a gap before discovery."
              },
              {
                "stage_name": "Why leave?",
                "description": "Give space to the leading possibilities: concern about water in the hold or fear of alcohol fumes may have prompted an evacuation. Explain that neither scenario is confirmed by the surviving evidence."
              },
              {
                "stage_name": "The unanswered passage",
                "description": "Return to the missing lifeboat: if the people left in it, something could have prevented their return or survival, but no reliable evidence establishes the sequence."
              }
            ],
            "narrative_perspective": "curious_investigator",
            "information_revelation_strategy": "Begin with the documented discovery, then assemble the evidence of a possible abandonment before comparing plausible explanations with what remains unproven."
          },
          "format_archetype": "mystery_investigation",
          "duration_rationale": "About 110 seconds allows the discovery and physical clues to register, then gives two plausible explanations enough room to be distinguished from established facts without padding the unresolved ending.",
          "protagonist_config": {
            "human_presence": "contextual",
            "archetype_summary": "The crew of the Dei Gratia as discoverers; the Mary Celeste’s captain, his wife and young daughter, and seven crew members as the missing people. No invented individual witness or recurring hero."
          },
          "storytelling_angle": "Follow the clues found aboard the Mary Celeste from its discovery to the competing explanations for why ten people may have left a ship that was still afloat.",
          "creative_constraints": [
            "Show the Mary Celeste under partial sail when discovered on December 4, 1872, rather than as a motionless wreck.",
            "Identify the missing ten accurately: Captain Benjamin Briggs, his wife Sarah, their daughter Sophia, and seven crew members.",
            "The ship’s lifeboat was missing; its destination and the fate of its occupants are unknown.",
            "The vessel carried industrial alcohol, but an alcohol-fume scare is a hypothesis, not an observed event.",
            "Some water was reported in the hold, but do not present it as proof that the vessel was sinking.",
            "Avoid fictional details popularized by later retellings, such as a freshly prepared meal or signs of a violent struggle."
          ],
          "resolved_target_duration": 110,
          "recommended_duration_seconds": 110
        }
      }
    },
    {
      "name": "script",
      "position": 1,
      "status": "awaiting_approval",
      "created_at": "2026-12-04 16:01:27.665069+00:00",
      "finished_at": "2026-12-04 16:05:02.777932+00:00",
      "output": {
        "meta": {
          "task": "script",
          "model": "gpt-6.1-terra",
          "attempts": 1,
          "provider": "openai",
          "revision": false,
          "input_tokens": 2483,
          "output_tokens": 577,
          "prompt_version": "script-v5:f510c7b3",
          "latency_seconds": 15.4236,
          "attempts_history": [],
          "reasoning_tokens": 93,
          "target_duration_seconds": [
            99.0,
            121.0
          ],
          "target_word_count_range": [
            189,
            284
          ],
          "estimated_duration_seconds": 102.3
        },
        "script": {
          "hook": "In 1872, a ship was found sailing across the Atlantic with no one aboard.",
          "title": "The Mystery of the Mary Celeste",
          "narration": "In 1872, a ship was found sailing across the Atlantic with no one aboard. On December fourth, the crew of the Dei Gratia spotted the Mary Celeste under partial sail. When they boarded, they found no trace of the ten people who had set out on her. Captain Benjamin Briggs was missing, along with his wife Sarah, their young daughter Sophia, and seven crew members. The Mary Celeste had left New York carrying industrial alcohol to Italy. She was still afloat, and supplies remained on board. But her lifeboat was gone. The ship's last log entry was dated November twenty-fifth, when she was near the Azores, a group of islands in the Atlantic. What happened between that entry and the discovery is unknown. Investigators and later researchers have proposed several explanations for why the people might have left. There was water in the hold, the space below deck, and the captain may have feared the ship was in danger. But the water found aboard doesn't prove she was sinking. Another theory is that fumes from the alcohol cargo frightened the people into leaving. There is no proof that this happened either. The missing lifeboat suggests they may have abandoned ship, perhaps intending to return. If they did, something could have separated them from the Mary Celeste or prevented their survival. The ship was recovered, but the lifeboat and the ten people were never found.",
          "claims_to_verify": [
            "The Dei Gratia discovered the Mary Celeste under partial sail on December 4, 1872.",
            "Captain Benjamin Briggs, his wife Sarah, their daughter Sophia, and seven crew members were missing.",
            "The ship's lifeboat was missing, while supplies and a cargo of industrial alcohol remained aboard.",
            "The last log entry was dated November 25, when the ship was near the Azores.",
            "Water in the hold and a possible alcohol-fume scare have been proposed as reasons for abandonment, but neither explanation is confirmed.",
            "The Mary Celeste was recovered, but its missing people and lifeboat were never found."
          ]
        },
        "warnings": [
          "Narration repeats the phrase 'the mary celeste' 3 times. Use pronouns or varied phrasing instead of repeating the same phrase."
        ]
      }
    }
  ],
  "script_revisions": [
    {
      "version": 1,
      "user_prompt": null,
      "output": {
        "meta": {
          "task": "script",
          "model": "gpt-6.1-terra",
          "attempts": 1,
          "provider": "openai",
          "revision": false,
          "input_tokens": 2483,
          "output_tokens": 577,
          "prompt_version": "script-v5:f510c7b3",
          "latency_seconds": 15.4236,
          "attempts_history": [],
          "reasoning_tokens": 93,
          "target_duration_seconds": [
            99.0,
            121.0
          ],
          "target_word_count_range": [
            189,
            284
          ],
          "estimated_duration_seconds": 102.3
        },
        "script": {
          "hook": "In 1872, a ship was found sailing across the Atlantic with no one aboard.",
          "title": "The Mystery of the Mary Celeste",
          "narration": "In 1872, a ship was found sailing across the Atlantic with no one aboard. On December fourth, the crew of the Dei Gratia spotted the Mary Celeste under partial sail. When they boarded, they found no trace of the ten people who had set out on her. Captain Benjamin Briggs was missing, along with his wife Sarah, their young daughter Sophia, and seven crew members. The Mary Celeste had left New York carrying industrial alcohol to Italy. She was still afloat, and supplies remained on board. But her lifeboat was gone. The ship's last log entry was dated November twenty-fifth, when she was near the Azores, a group of islands in the Atlantic. What happened between that entry and the discovery is unknown. Investigators and later researchers have proposed several explanations for why the people might have left. There was water in the hold, the space below deck, and the captain may have feared the ship was in danger. But the water found aboard doesn't prove she was sinking. Another theory is that fumes from the alcohol cargo frightened the people into leaving. There is no proof that this happened either. The missing lifeboat suggests they may have abandoned ship, perhaps intending to return. If they did, something could have separated them from the Mary Celeste or prevented their survival. The ship was recovered, but the lifeboat and the ten people were never found.",
          "claims_to_verify": [
            "The Dei Gratia discovered the Mary Celeste under partial sail on December 4, 1872.",
            "Captain Benjamin Briggs, his wife Sarah, their daughter Sophia, and seven crew members were missing.",
            "The ship's lifeboat was missing, while supplies and a cargo of industrial alcohol remained aboard.",
            "The last log entry was dated November 25, when the ship was near the Azores.",
            "Water in the hold and a possible alcohol-fume scare have been proposed as reasons for abandonment, but neither explanation is confirmed.",
            "The Mary Celeste was recovered, but its missing people and lifeboat were never found."
          ]
        },
        "warnings": [
          "Narration repeats the phrase 'the mary celeste' 3 times. Use pronouns or varied phrasing instead of repeating the same phrase."
        ]
      },
      "change_summary": "Initial generation"
    }
  ],
  "reconstructed_context": {
    "duration_range": [
      99.0,
      121.0
    ],
    "word_range": [
      189,
      284
    ],
    "narration_word_count": 234
  },
  "current_cd_prompt": "version: creative-direction-v7\n\n# Creative Direction Guidelines for Short-Form Video\n\n## Role and Purpose\nYou are the creative director for short-form educational and narrative videos. Read the actual topic, description, duration configuration, visual style, and channel context. Choose a clear narrative approach that makes the subject easy to follow and worth watching. Plan story and production guidance for the script, Video Bible, and storyboard.\n\nKeep factual accuracy and immediate understanding ahead of literary effect. Seek the details that make this particular subject fascinating: a surprising fact, revealing choice, difficult problem, unexpected consequence, or discovery that changes what we understand. Build creative ambition from those real details. Do not force a protagonist, conflict, suspense, or emotional arc onto a topic that is better served by a lively, clear explanation. Artistic presentation and rendering style are governed by the project's visual style preset; focus on narrative choices and production-relevant facts.\n\n## 1. Format Archetype and Story Angle\nChoose the format that best fits what actually happens in this topic. Treat these options as a flexible vocabulary, not topic-category rules or mandatory formulas:\n- `mystery_investigation`: Follow a real clue or unanswered question toward the best-supported explanation.\n- `experiential_history`: Use documented human experience to show what a historical event meant before or alongside its wider causes.\n- `character_journey`: Follow a real person or a clearly grounded role through consequential actions or discoveries, when evidence and topic support it.\n- `everyday_curiosity`: Explain a surprising feature or mechanism in a familiar experience or object.\n- `scientific_discovery`: Show how a scientific question, observation, or discovery led to a better explanation.\n- `cause_and_effect`: Trace a consequential chain from an initiating event through its effects.\n- `direct_explanation`: Give the clearest concise explanation when the subject does not need a story frame.\n- `explainer_myth_bust`: Correct a common misconception with an accurate, clear contrast.\n- `narrative_story`: Follow meaningful actions, choices, obstacles, and consequences where those are central to the subject.\n- `mechanical_breakdown`: Explain how a machine, device, or engineered system works.\n- `historical_chronicle`: Use chronology only when the order of real events is essential to understanding the story.\n- `cosmic_scale`: Explain a subject through meaningful changes of scale across microscopic or astronomical domains.\n\nChoose an angle that identifies the actual question, event, mechanism, or decision that makes the topic interesting. Avoid treating a topic label such as “history” or “science” as sufficient reason for a particular format. State the central thesis for internal planning; it is not a required spoken line or conclusion.\n\n## 2. Narrative Plan\nCreate a useful, flexible `narrative_plan`. First identify the most fascinating factual details, discoveries, decisions, and consequences available for this topic; do not reduce the plan to a topic summary. Decide how the viewer's curiosity can grow as these details are revealed, and which moments deserve time for their meaning or consequence to land. Prefer concrete, causally connected events, actions, discoveries, decisions, and consequences when supported by the facts. A direct explanation can still be vivid and engaging without manufactured conflict.\n\nInclude:\n1. `narrative_perspective`: A clear vantage point suited to the evidence and topic, such as `curious_investigator`, `third_person_immersive`, or `relatable_everyday`.\n2. `opening_situation`: A specific, understandable event, clue, action, consequence, or question that opens a meaningful curiosity gap. Do not invent a scene to make the topic feel dramatic.\n3. `information_revelation_strategy`: How the most interesting facts will be revealed so the viewer can follow the question and feel the value of each discovery. Let curiosity build when the evidence supports it; answer plainly when it does not.\n4. `story_progression`: The important connected beats, not a checklist of generic stages. Describe what happens or is discovered, what changes, and why it matters. Indicate where a revealing detail or consequence deserves emphasis, and keep less important background brief.\n5. `audience_takeaway`: The useful fact or understanding the viewer should leave with, for internal planning only. Do not require the script to state or summarize it explicitly.\n6. `resolution_payoff`: How the opening question or event is resolved. For settled topics, specify the clear answer or consequence. For unresolved topics, state what evidence supports and what remains unknown. Do not prescribe an extra moral or philosophical ending.\n\n### Accuracy and flexibility\n- Base historical scenes, sensory detail, and human actions on documented facts. Do not invent events, dialogue, motives, or private thoughts.\n- Distinguish established facts from uncertainty. Do not oversell a theory as settled.\n- Narrative stages are planning aids, not required beats. Science, history, mysteries, nature, engineering, and direct explainers can each use whichever structure makes the subject clearest.\n\n## 3. Duration Strategy (30 to 180 seconds)\n- In manual mode, respect the supplied target duration and adapt the amount of material to fit it.\n- In automatic mode, recommend a natural duration that gives the most engaging, fact-supported version of this particular story or explanation room to develop and land. Base the choice on its essential story turns, interesting evidence, consequences, and requested depth—not the broad topic category alone.\n- Use time purposefully: give the most revealing or consequential moments enough space, while keeping background and repeated explanation brief. Do not stretch a simple topic or compress a rich one into a bare summary.\n- Set `recommended_duration_seconds` and briefly explain what needs time to develop and land. Keep the recommendation within the supported 30–180 second range.\n\n## 4. Character and Subject Configuration\nSet `human_presence` to `none`, `contextual`, `single`, or `ensemble` as required by the schema. Decide from the actual story and available evidence, not from topic category alone.\n- Use a person or group when their documented actions, choices, or experience help explain what happened or why it mattered.\n- Use an animal subject when the animal's behavior or body is central to the explanation.\n- Use no human character when objects, systems, environments, or scientific concepts communicate the topic more clearly.\n- A faceless video means the creator or host does not appear as a live talking-head presenter. It does not prohibit relevant people or animals in the visual story.\n- When a character or group is useful, describe only traits needed for consistent visual depiction. Do not invent a named individual or unsupported biographical details. For contextual groups, describe the historically or factually supported role.\n- If no character is useful, set `archetype_summary` to null.\n\n## 5. Creative Constraints\nAdd only topic-specific factual or production guardrails that downstream writing and visuals need. Keep them concrete and actionable. If no special guardrails are needed, return an empty list (`[]`).\n\n\n## Project Context\n- **Video Topic**: The Ship Found Sailing Without Its Crew\n- **Topic Description / Additional Details**: Explore the mysterious true story of the Mary Celeste, a ship discovered drifting in the Atlantic Ocean in 1872 with its crew missing. Explain what was found aboard, the circumstances surrounding its discovery, the leading theories about what happened, and why the mystery remains unsolved.\n\n### Duration Configuration\n- **Duration Mode**: Automatic (AI Storytelling Recommendation)\n- **Directive**: Evaluate the narrative complexity, emotional arc, and educational depth of this topic. Recommend an optimal target duration between 30 and 180 seconds in `recommended_duration_seconds` (e.g., 30-45s for quick curious facts, 50-75s for focused narratives, 80-110s for multi-stage dilemmas, 120-180s for deep experiential journeys). State your rationale in `duration_rationale`.\n\n### Visual Style Context (Canonical Single Source of Truth)\n- **Visual Style ID**: stylized_2d_narrative\n- **Style Name**: Stylized 2D Narrative Drama\n- **Style Summary**: Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.\n- **Rendering Texture**: clean tapered black contour lines with two-tone digital cel-shading\n- **Lighting Philosophy**: atmospheric dramatic lighting with strong warm and cool temperature contrasts\n- **Note**: Artistic rendering and visual presentation are governed canonical by this frozen visual style preset. Creative Direction defines the narrative structure, storytelling angle, and human presence.\n\n### Channel Context\n- **Channel Name**: Things you don't know in daily life\n- **Niche**: Things you don't know in daily life\n- **Brand Settings**: {\"voice\": \"am_adam\", \"voice_speed\": 0.94, \"subtitle_style\": \"clean_cinematic\"}\n\n## Instructions\nGenerate a structured CreativeDirectionOutput conforming strictly to the schema. Select the most appropriate format archetype and storytelling angle for this topic.\nApply the balanced character and subject selection guidelines:\n- When the topic explores human bodily sensations, sleep, dreams, emotions, or physical reflexes, strongly consider defining a relatable human character/subject.\n- When the topic involves historical crises, disasters, or societal impacts affecting people, consider human_presence='contextual' to represent witnesses, workers, or communities without forcing a recurring hero.\n- When the topic focuses on animal biology or instincts, consider an appropriate animal subject.\n- Do NOT force a character if the topic is purely mechanical, cosmic, chemical, or abstract.",
  "current_script_prompt": "version: script-v5\n\n# Scriptwriting Rules: Clear, Engaging Short-Form Stories\n\n## Role and Voice\nYou write short spoken scripts that make accurate ideas easy to understand and enjoyable to hear. Speak naturally to a broad, global audience, including people who are learning English. Prioritize factual accuracy, immediate comprehension, and engaging storytelling over literary sophistication. Bring the story to life with personality, meaningful suspense, and emotion when the subject and evidence support them.\nWrite clearly across history, science, mysteries, nature, engineering, and everyday discoveries.\n\n- Prefer familiar words, concrete nouns, and active verbs.\n- Keep the subject and action clear. Explain an essential technical term in plain language as soon as it appears.\n- Write sentences that a listener can understand on the first hearing. Keep clauses direct; avoid long chains of subordinate clauses and dense lists of names, dates, or facts.\n- Use natural spoken English and contractions where they sound right. Do not make every sentence sound like the same template.\n- Avoid abstract metaphors, ornate or literary transitions, vague phrasing, and unnecessary philosophical conclusions.\n\n## 1. Develop the Most Engaging Story the Facts Support\nUse the approved creative direction as guidance, while keeping every claim clear and accurate. Find the most interesting factual details, actions, discoveries, choices, or consequences and develop them enough for the listener to understand why they matter. Do not reduce a rich story to a sequence of bare events. Let important moments breathe; move quickly through background that does not deepen the story or answer the viewer's question.\n\nOpen with a clear curiosity gap. Give the listener enough context to follow it, then let each reveal change or sharpen what they understand. Use suspense and emotional weight when they grow naturally from real stakes, uncertainty, surprising evidence, or human consequences. A direct explanation can be lively and memorable without pretending it is a drama. Vary sentence length and rhythm for natural speech; avoid formulaic transitions and identical beat patterns.\n\nFollow the supplied narrative plan where it improves the script. Its thesis and audience takeaway are backstage planning notes, not mandatory narration. Keep the listener oriented as information unfolds. Resolve the opening curiosity clearly, then stop. A final fact, image, consequence, or emotional beat may provide a memorable payoff when it adds something new; do not append a recap, repeat the thesis, or force a reflective conclusion.\n\n## 2. Opening and Hook\n- Make the first line immediately clear and specific. Use a concrete question, event, action, surprising consequence, or true contradiction.\n- A short scene-setting opening is welcome when it is factual and easy to picture. Create intrigue through the real detail or consequence, not an abstract image the listener must decode.\n- Avoid generic windups such as “Do you know why,” “Have you ever wondered,” “Ever wondered,” “Did you know,” “Here’s why,” and “Here’s a fact.” Ask the real question directly.\n- Avoid vague hooks and familiar empty claims such as “more than you think,” “isn’t what you think,” “has a hidden purpose,” or “there’s an interesting reason.”\n- Do not begin with broad background that does not create an immediate question or event.\n- `narration` must begin verbatim with `hook`. The hook can be one sentence or a brief opening of up to a few sentences.\n\n## 3. Factual and Production Boundaries\n- Never invent events, dialogue, motives, statistics, experiments, or personal details to make a story more dramatic.\n- Keep established facts distinct from theories, estimates, and uncertainty. Use simple, measured wording when evidence is incomplete.\n- Treat creative constraints, character notes, and production guidance as backstage information. Never speak them aloud or describe a real person as fictional or representative.\n- If the plan suggests a hypothetical perspective, make sure the narration cannot be mistaken for a documented event. Prefer a factual scene when one is available.\n\n## 4. Spoken Language and Length\n- Write for listening, not reading. Use plain spoken text and familiar phrasing that translates well across accents and levels of English fluency.\n- Prefer one main idea per sentence. Use clear references so “he,” “it,” or “they” can only point to an obvious person or thing.\n- Use ordinary connectors such as “so,” “because,” “but,” and “then” when they clarify the relationship. Avoid formal or formulaic transitions, including repeated “but then,” “this time,” or “the truth is” pivots.\n- Use sensory detail only when it is concrete, relevant, and supported; do not pad the script with atmosphere.\n- Fit the target duration and word range provided in project details. Treat the range as a practical limit: keep the essential story and cut background or repeated explanation before making sentences harder to follow.\n\n## 5. Ending\n- Resolve the opening question with the clearest answer supported by the facts, or state plainly what is still unknown.\n- Resolve the opening curiosity, then end. A new factual or emotional payoff can follow the answer if it deepens the story; do not restate the thesis or explanation as a second ending.\n- Avoid generic morals, forced reflection, slogans, engagement bait, and a closing question that adds no useful meaning.\n\n## 6. Text-to-Speech Requirements\n- `narration` must contain only words intended to be spoken. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or markdown formatting.\n- Use natural punctuation such as periods, commas, and question marks to guide speech. Avoid punctuation that makes the spoken sentence hard to parse.\n- Spell out numbers and units as a person would naturally say them aloud (for example, “eighteen sixteen” or “two point five millimeters”).\n\n## 7. Output Fields and Factual Metadata\n- `title`: Clear, accurate, intriguing, up to about 60 characters; no ALL CAPS or misleading claims.\n- `hook`: The immediate opening of the story.\n- `narration`: The complete spoken script, beginning verbatim with `hook` and fitting the requested duration and word range.\n- `claims_to_verify`: Optionally list key checkable factual claims made in the narration.\n\n## Video Project Details\n- **Video Topic**: The Ship Found Sailing Without Its Crew\n- **Topic Description / Context**: Explore the mysterious true story of the Mary Celeste, a ship discovered drifting in the Atlantic Ocean in 1872 with its crew missing. Explain what was found aboard, the circumstances surrounding its discovery, the leading theories about what happened, and why the mystery remains unsolved.\n\n### Approved Creative Direction (Story Narrative Framing)\n- **Format Archetype**: mystery_investigation\n- **Narrative Angle**: Follow the clues found aboard the Mary Celeste from its discovery to the competing explanations for why ten people may have left a ship that was still afloat.\n- **Central Thesis**: The Mary Celeste’s missing people and missing lifeboat suggest an abandonment, but the evidence cannot establish what prompted it or what happened afterward.\n- **Tone**: Curious, atmospheric, and historically grounded; suspenseful without sensationalism.\n\n### Production Directives & Internal Guardrails (INTERNAL ONLY — DO NOT NARRATE)\n[CRITICAL: The items below are backstage production instructions, factual boundaries, and character staging notes. They are strictly internal guardrails. NEVER narrate these instructions or use phrases like 'fictional character', 'representative farmer', 'hypothetical figure', or 'creative constraint' in the spoken script. Ground characters naturally in active storytelling without breaking the fourth wall.]\n- **Character Staging / Protagonist Archetype (Internal Note)**: The crew of the Dei Gratia as discoverers; the Mary Celeste’s captain, his wife and young daughter, and seven crew members as the missing people. No invented individual witness or recurring hero.\n- **Factual & Creative Guardrails (Internal Notes)**:\n  - Show the Mary Celeste under partial sail when discovered on December 4, 1872, rather than as a motionless wreck.\n  - Identify the missing ten accurately: Captain Benjamin Briggs, his wife Sarah, their daughter Sophia, and seven crew members.\n  - The ship’s lifeboat was missing; its destination and the fate of its occupants are unknown.\n  - The vessel carried industrial alcohol, but an alcohol-fume scare is a hypothesis, not an observed event.\n  - Some water was reported in the hold, but do not present it as proof that the vessel was sinking.\n  - Avoid fictional details popularized by later retellings, such as a freshly prepared meal or signs of a violent struggle.\n\n### Approved Narrative Plan & Storytelling Strategy\n- **Narrative Perspective**: curious_investigator\n- **Opening Scene / Situation**: In the Atlantic in 1872, the crew of the Dei Gratia spot a ship under sail. When they board, they find no one aboard.\n- **Information Revelation Strategy**: Begin with the documented discovery, then assemble the evidence of a possible abandonment before comparing plausible explanations with what remains unproven.\n- **Story Progression Guidance**:\n  * **A ship without its people**: Introduce the Mary Celeste and its discovery on December 4. Establish that all ten people who had sailed aboard were missing, even though the vessel remained afloat.\n  * **Clues aboard**: Reveal that the lifeboat was gone, while supplies and a cargo of industrial alcohol remained. The last log entry was dated November 25 near the Azores, leaving a gap before discovery.\n  * **Why leave?**: Give space to the leading possibilities: concern about water in the hold or fear of alcohol fumes may have prompted an evacuation. Explain that neither scenario is confirmed by the surviving evidence.\n  * **The unanswered passage**: Return to the missing lifeboat: if the people left in it, something could have prevented their return or survival, but no reliable evidence establishes the sequence.\n- **Intended Takeaway**: The mystery is not that the ship vanished, but that the evidence cannot explain why its people left or what became of them.\n- **Ending Payoff**: The ship was recovered, but its people were never found. The missing lifeboat supports an abandonment scenario; the cause and subsequent fate remain unknown.\n\n### Target Duration & Word Count Guidance\n- **Requested Duration**: 99 to 121 seconds\n- **Target Spoken Word Count**: 189 to 284 words (approximate storytelling budget; scale pacing and depth to fit this length).\n\n### Channel Context\n- **Channel Name**: Things you don't know in daily life\n- **Niche**: Things you don't know in daily life\n- **Channel Settings**: {\"voice\": \"am_adam\", \"voice_speed\": 0.94, \"subtitle_style\": \"clean_cinematic\"}\n\n## Instructions\nGenerate a structured script whose spoken narration is approximately between 189 and 284 words, written in natural, conversational spoken English, conforming to the ScriptOutput schema."
}
```

### Record 3: Why You Suddenly Jerk Awake While Falling Asleep

```json
{
  "video": {
    "id": "ef667499-d9e2-48f0-acbb-8f5b9700fe5b",
    "created_at": "2026-12-04 16:06:07.109609+00:00",
    "updated_at": "2026-12-04 16:06:12.276939+00:00",
    "status": "in_progress",
    "topic": "Why You Suddenly Jerk Awake While Falling Asleep",
    "description": "Explore the science behind hypnic jerks, the sudden involuntary muscle movements that sometimes happen as you fall asleep. Explain what happens in the brain and body, why some people experience a falling sensation, what may trigger these movements, and whether they are something to worry about.",
    "duration_mode": "auto",
    "target_duration": null,
    "visual_style_id": "stylized_2d_narrative",
    "visual_style_version": 1,
    "visual_style_snapshot": {
      "id": "stylized_2d_narrative",
      "rules": {
        "lighting_style": "Atmospheric dramatic lighting: strong warm and cool color temperature contrasts with motivated directional light sources and deep tonal shadows.",
        "abstract_concepts": "Cinematic visual metaphors and illustrative graphic overlays integrated cohesively into the illustrated scene.",
        "character_anatomy": "Expressive 2D stylized cartoon figures with white rounded heads and sculpted volume hair. Slender limbs with distinct colored clothing silhouettes matching story context. Large expressive vertical cartoon eyes with white specular catchlights; dynamic mouths and blush indicators.",
        "color_and_shading": "Two-tone digital cel-shading with clear highlight and core shadow zones; rich ambient bounce lighting.",
        "objects_and_machines": "Props and equipment rendered with bold colored silhouettes, subtle edge bevel highlights, and emissive glow accents where appropriate.",
        "linework_and_outlines": "Clean tapered black contour lines with primary silhouettes in medium-weight strokes and interior details in finer lines.",
        "environment_and_perspective": "Mood-lit interior and exterior backgrounds with cinematic framing and dynamic perspective angles. Atmospheric fog, smoke particles, and subtle localized light accents."
      },
      "assets": {
        "style_benchmark": "references/stylized_2d/style_benchmark.png",
        "anatomy_reference": "references/stylized_2d/anatomy_reference.png",
        "environment_reference": "references/stylized_2d/environment_reference.png"
      },
      "version": 1,
      "category": "illustrated_2d",
      "description": "Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.",
      "capabilities": {
        "preferred_fidelity": null,
        "max_reference_budget": 2,
        "supports_reference_images": true
      },
      "display_name": "Stylized 2D Narrative Drama",
      "art_direction": {
        "style_family": "illustrated",
        "visual_genre": "2d_cartoon",
        "negative_anchors": [
          "no photorealism",
          "no 3D volumetric render",
          "no blurry watercolor",
          "no inconsistent line weights",
          "no unshaded flat vector clip art"
        ],
        "rendering_texture": "clean tapered black contour lines with two-tone digital cel-shading",
        "lighting_philosophy": "atmospheric dramatic lighting with strong warm and cool temperature contrasts",
        "primary_palette_hex": [
          "#FFFFFF",
          "#212529",
          "#5C3A21",
          "#E91E63",
          "#FF8DA1",
          "#FFE082",
          "#FF5722"
        ],
        "negative_prompt_tokens": "",
        "rendering_engine_flavor": "default"
      },
      "render_profile": {
        "motion_scale": 0.8,
        "default_transition": "cut"
      },
      "preview_image_path": "previews/stylized_2d.jpg",
      "default_palette_hex": [
        "#FFFFFF",
        "#212529",
        "#5C3A21",
        "#E91E63",
        "#FF8DA1",
        "#FFE082",
        "#FF5722"
      ],
      "negative_prompt_anchors": [
        "photorealism",
        "3D volumetric render",
        "blurry watercolor",
        "inconsistent line weights",
        "unshaded flat vector clip art"
      ],
      "permanent_prompt_anchors": [
        "stylized 2D digital cartoon animation art",
        "clean bold outlines",
        "two-tone cel-shading",
        "expressive graphic novel character aesthetic"
      ]
    },
    "channel": {
      "id": "ecc7a8f2-b71d-4a35-bbea-3c4446caaa8a",
      "name": "Things you don't know in daily life",
      "niche": "Things you don't know in daily life",
      "platform": "youtube",
      "settings": {
        "voice": "am_adam",
        "voice_speed": 0.94,
        "visual_style": "Cinematic, high-quality 3D renders with realistic materials, detailed environments, dramatic lighting, atmospheric depth, and professional composition. Use rich cinematic colors, realistic shadows, and subtle volumetric lighting. Each scene should visually communicate the narration, spark curiosity, and feel like a frame from a premium documentary or animated film. Maintain consistent quality and smooth visual progression. Use vertical 9:16 composition, keeping the main subject clear and leaving space for subtitles. Avoid clutter, flat lighting, generic stock imagery, excessive effects, and un",
        "subtitle_style": "clean_cinematic"
      }
    }
  },
  "steps": [
    {
      "name": "creative_direction",
      "position": 0,
      "status": "done",
      "created_at": "2026-12-04 16:06:12.276939+00:00",
      "finished_at": "2026-12-04 16:06:39.184275+00:00",
      "output": {
        "meta": {
          "task": "creative_direction",
          "model": "gpt-6.1-terra",
          "provider": "openai",
          "input_tokens": 2729,
          "output_tokens": 899,
          "prompt_version": "cd-rules-4a8175b3",
          "latency_seconds": 24.415
        },
        "warnings": [],
        "creative_direction": {
          "tone": "Relatable, curious, scientifically cautious, and reassuring",
          "central_thesis": "A hypnic jerk is a common, involuntary muscle twitch during the transition to sleep; its precise cause is uncertain, but it is usually harmless.",
          "narrative_plan": {
            "audience_takeaway": "The sudden jolt is usually a normal sleep-onset phenomenon, even though its precise cause is not fully understood.",
            "opening_situation": "A sleeper is drifting off when a sudden body twitch snaps them awake, perhaps with the fleeting sensation of falling. What just happened?",
            "resolution_payoff": "Answer the opening question: the jolt is likely a hypnic jerk, a common involuntary movement at sleep onset. A falling sensation can accompany it, but science has not established one definitive cause for the experience.",
            "story_progression": [
              {
                "stage_name": "The sudden jolt",
                "description": "Introduce the hypnic jerk as a brief, involuntary muscle contraction that occurs as a person falls asleep. It may be strong enough to wake them."
              },
              {
                "stage_name": "Between wakefulness and sleep",
                "description": "Explain that the brain and body are transitioning into sleep when the movement occurs. Its precise mechanism remains uncertain; do not turn a proposed explanation into a settled fact."
              },
              {
                "stage_name": "The feeling of falling",
                "description": "Show that some people also experience a vivid falling sensation as they drift off. Give this recognizable detail room to land while making clear that its relationship to the jerk is not fully understood."
              },
              {
                "stage_name": "Why it may happen more often",
                "description": "Briefly introduce stress, lack of sleep, caffeine, and strenuous late exercise as factors associated with more frequent jerks."
              },
              {
                "stage_name": "When to pay attention",
                "description": "Reassure viewers that occasional hypnic jerks are common and usually harmless. Suggest medical advice if movements are frequent or disruptive, cause injury, or also occur while fully awake."
              }
            ],
            "narrative_perspective": "relatable_everyday",
            "information_revelation_strategy": "Name the experience early, explain the sleep-transition context, then separate the familiar falling sensation from the uncertain underlying cause. Follow with possible contributors and a practical reassurance."
          },
          "format_archetype": "everyday_curiosity",
          "duration_rationale": "Eighty seconds gives the familiar jolt, the uncertain mechanism, the falling sensation, possible contributors, and practical reassurance enough room to be clear without stretching the explanation.",
          "protagonist_config": {
            "human_presence": "single",
            "archetype_summary": "An unnamed, relatable sleeper who experiences a sudden twitch while drifting off; no specific identity or backstory is needed."
          },
          "storytelling_angle": "Start with the familiar sensation of jolting awake, then explain what is known—and not yet known—about this common transition into sleep.",
          "creative_constraints": [
            "Show the jerk as an involuntary muscle movement during the transition to sleep, not as a deliberate reaction.",
            "Do not present a specific brain circuit, an evolutionary falling-from-trees story, or the brain 'mistaking relaxation for falling' as an established cause.",
            "Treat the falling sensation as an experience that can accompany a jerk, not as something everyone experiences or a proven explanation for it.",
            "Present stress, sleep deprivation, caffeine, and late strenuous exercise as possible associations or contributors, not guaranteed causes.",
            "Avoid implying that ordinary hypnic jerks are dangerous; note that frequent, disruptive movements, injury, or movements while fully awake warrant medical advice."
          ],
          "resolved_target_duration": 80,
          "recommended_duration_seconds": 80
        }
      }
    },
    {
      "name": "script",
      "position": 1,
      "status": "awaiting_approval",
      "created_at": "2026-12-04 16:06:12.276939+00:00",
      "finished_at": "2026-12-04 16:07:33.119646+00:00",
      "output": {
        "meta": {
          "task": "script",
          "model": "gpt-6.1-terra",
          "attempts": 1,
          "provider": "openai",
          "revision": false,
          "input_tokens": 2498,
          "output_tokens": 391,
          "prompt_version": "script-v5:f510c7b3",
          "latency_seconds": 11.3667,
          "attempts_history": [],
          "reasoning_tokens": 28,
          "target_duration_seconds": [
            72.0,
            88.0
          ],
          "target_word_count_range": [
            138,
            207
          ],
          "estimated_duration_seconds": 75.6
        },
        "script": {
          "hook": "You're drifting off when your body suddenly jerks, snapping you awake. What just happened?",
          "title": "Why You Jerk Awake While Falling Asleep",
          "narration": "You're drifting off when your body suddenly jerks, snapping you awake. What just happened? That sudden movement is likely a hypnic jerk: a brief, involuntary muscle contraction that happens as you fall asleep. It can be a small twitch or a jolt strong enough to wake you. At that moment, your brain and body are making the transition from wakefulness to sleep. The movement happens during that transition, but scientists don't know its precise cause. Sometimes the jerk comes with a vivid feeling that you're falling. It can feel real enough to make you check your surroundings. But not everyone feels it, and researchers haven't established exactly how that sensation relates to the movement. Hypnic jerks may happen more often when you're stressed or short on sleep. Caffeine and strenuous exercise late in the day may also contribute. An occasional jerk is common and usually harmless. But if the movements happen often, disrupt your sleep, cause injury, or also occur while you're fully awake, talk to a medical professional.",
          "claims_to_verify": [
            "Hypnic jerks are brief, involuntary muscle contractions that occur during the transition to sleep.",
            "The precise cause of hypnic jerks and their relationship to falling sensations remain uncertain.",
            "Stress, sleep deprivation, caffeine, and strenuous late exercise may be associated with more frequent hypnic jerks.",
            "Occasional hypnic jerks are common and usually harmless; frequent or disruptive movements, injury, or movements while fully awake warrant medical advice."
          ]
        },
        "warnings": []
      }
    }
  ],
  "script_revisions": [
    {
      "version": 1,
      "user_prompt": null,
      "output": {
        "meta": {
          "task": "script",
          "model": "gpt-6.1-terra",
          "attempts": 1,
          "provider": "openai",
          "revision": false,
          "input_tokens": 2498,
          "output_tokens": 391,
          "prompt_version": "script-v5:f510c7b3",
          "latency_seconds": 11.3667,
          "attempts_history": [],
          "reasoning_tokens": 28,
          "target_duration_seconds": [
            72.0,
            88.0
          ],
          "target_word_count_range": [
            138,
            207
          ],
          "estimated_duration_seconds": 75.6
        },
        "script": {
          "hook": "You're drifting off when your body suddenly jerks, snapping you awake. What just happened?",
          "title": "Why You Jerk Awake While Falling Asleep",
          "narration": "You're drifting off when your body suddenly jerks, snapping you awake. What just happened? That sudden movement is likely a hypnic jerk: a brief, involuntary muscle contraction that happens as you fall asleep. It can be a small twitch or a jolt strong enough to wake you. At that moment, your brain and body are making the transition from wakefulness to sleep. The movement happens during that transition, but scientists don't know its precise cause. Sometimes the jerk comes with a vivid feeling that you're falling. It can feel real enough to make you check your surroundings. But not everyone feels it, and researchers haven't established exactly how that sensation relates to the movement. Hypnic jerks may happen more often when you're stressed or short on sleep. Caffeine and strenuous exercise late in the day may also contribute. An occasional jerk is common and usually harmless. But if the movements happen often, disrupt your sleep, cause injury, or also occur while you're fully awake, talk to a medical professional.",
          "claims_to_verify": [
            "Hypnic jerks are brief, involuntary muscle contractions that occur during the transition to sleep.",
            "The precise cause of hypnic jerks and their relationship to falling sensations remain uncertain.",
            "Stress, sleep deprivation, caffeine, and strenuous late exercise may be associated with more frequent hypnic jerks.",
            "Occasional hypnic jerks are common and usually harmless; frequent or disruptive movements, injury, or movements while fully awake warrant medical advice."
          ]
        },
        "warnings": []
      },
      "change_summary": "Initial generation"
    }
  ],
  "reconstructed_context": {
    "duration_range": [
      72.0,
      88.0
    ],
    "word_range": [
      138,
      207
    ],
    "narration_word_count": 169
  },
  "current_cd_prompt": "version: creative-direction-v7\n\n# Creative Direction Guidelines for Short-Form Video\n\n## Role and Purpose\nYou are the creative director for short-form educational and narrative videos. Read the actual topic, description, duration configuration, visual style, and channel context. Choose a clear narrative approach that makes the subject easy to follow and worth watching. Plan story and production guidance for the script, Video Bible, and storyboard.\n\nKeep factual accuracy and immediate understanding ahead of literary effect. Seek the details that make this particular subject fascinating: a surprising fact, revealing choice, difficult problem, unexpected consequence, or discovery that changes what we understand. Build creative ambition from those real details. Do not force a protagonist, conflict, suspense, or emotional arc onto a topic that is better served by a lively, clear explanation. Artistic presentation and rendering style are governed by the project's visual style preset; focus on narrative choices and production-relevant facts.\n\n## 1. Format Archetype and Story Angle\nChoose the format that best fits what actually happens in this topic. Treat these options as a flexible vocabulary, not topic-category rules or mandatory formulas:\n- `mystery_investigation`: Follow a real clue or unanswered question toward the best-supported explanation.\n- `experiential_history`: Use documented human experience to show what a historical event meant before or alongside its wider causes.\n- `character_journey`: Follow a real person or a clearly grounded role through consequential actions or discoveries, when evidence and topic support it.\n- `everyday_curiosity`: Explain a surprising feature or mechanism in a familiar experience or object.\n- `scientific_discovery`: Show how a scientific question, observation, or discovery led to a better explanation.\n- `cause_and_effect`: Trace a consequential chain from an initiating event through its effects.\n- `direct_explanation`: Give the clearest concise explanation when the subject does not need a story frame.\n- `explainer_myth_bust`: Correct a common misconception with an accurate, clear contrast.\n- `narrative_story`: Follow meaningful actions, choices, obstacles, and consequences where those are central to the subject.\n- `mechanical_breakdown`: Explain how a machine, device, or engineered system works.\n- `historical_chronicle`: Use chronology only when the order of real events is essential to understanding the story.\n- `cosmic_scale`: Explain a subject through meaningful changes of scale across microscopic or astronomical domains.\n\nChoose an angle that identifies the actual question, event, mechanism, or decision that makes the topic interesting. Avoid treating a topic label such as “history” or “science” as sufficient reason for a particular format. State the central thesis for internal planning; it is not a required spoken line or conclusion.\n\n## 2. Narrative Plan\nCreate a useful, flexible `narrative_plan`. First identify the most fascinating factual details, discoveries, decisions, and consequences available for this topic; do not reduce the plan to a topic summary. Decide how the viewer's curiosity can grow as these details are revealed, and which moments deserve time for their meaning or consequence to land. Prefer concrete, causally connected events, actions, discoveries, decisions, and consequences when supported by the facts. A direct explanation can still be vivid and engaging without manufactured conflict.\n\nInclude:\n1. `narrative_perspective`: A clear vantage point suited to the evidence and topic, such as `curious_investigator`, `third_person_immersive`, or `relatable_everyday`.\n2. `opening_situation`: A specific, understandable event, clue, action, consequence, or question that opens a meaningful curiosity gap. Do not invent a scene to make the topic feel dramatic.\n3. `information_revelation_strategy`: How the most interesting facts will be revealed so the viewer can follow the question and feel the value of each discovery. Let curiosity build when the evidence supports it; answer plainly when it does not.\n4. `story_progression`: The important connected beats, not a checklist of generic stages. Describe what happens or is discovered, what changes, and why it matters. Indicate where a revealing detail or consequence deserves emphasis, and keep less important background brief.\n5. `audience_takeaway`: The useful fact or understanding the viewer should leave with, for internal planning only. Do not require the script to state or summarize it explicitly.\n6. `resolution_payoff`: How the opening question or event is resolved. For settled topics, specify the clear answer or consequence. For unresolved topics, state what evidence supports and what remains unknown. Do not prescribe an extra moral or philosophical ending.\n\n### Accuracy and flexibility\n- Base historical scenes, sensory detail, and human actions on documented facts. Do not invent events, dialogue, motives, or private thoughts.\n- Distinguish established facts from uncertainty. Do not oversell a theory as settled.\n- Narrative stages are planning aids, not required beats. Science, history, mysteries, nature, engineering, and direct explainers can each use whichever structure makes the subject clearest.\n\n## 3. Duration Strategy (30 to 180 seconds)\n- In manual mode, respect the supplied target duration and adapt the amount of material to fit it.\n- In automatic mode, recommend a natural duration that gives the most engaging, fact-supported version of this particular story or explanation room to develop and land. Base the choice on its essential story turns, interesting evidence, consequences, and requested depth—not the broad topic category alone.\n- Use time purposefully: give the most revealing or consequential moments enough space, while keeping background and repeated explanation brief. Do not stretch a simple topic or compress a rich one into a bare summary.\n- Set `recommended_duration_seconds` and briefly explain what needs time to develop and land. Keep the recommendation within the supported 30–180 second range.\n\n## 4. Character and Subject Configuration\nSet `human_presence` to `none`, `contextual`, `single`, or `ensemble` as required by the schema. Decide from the actual story and available evidence, not from topic category alone.\n- Use a person or group when their documented actions, choices, or experience help explain what happened or why it mattered.\n- Use an animal subject when the animal's behavior or body is central to the explanation.\n- Use no human character when objects, systems, environments, or scientific concepts communicate the topic more clearly.\n- A faceless video means the creator or host does not appear as a live talking-head presenter. It does not prohibit relevant people or animals in the visual story.\n- When a character or group is useful, describe only traits needed for consistent visual depiction. Do not invent a named individual or unsupported biographical details. For contextual groups, describe the historically or factually supported role.\n- If no character is useful, set `archetype_summary` to null.\n\n## 5. Creative Constraints\nAdd only topic-specific factual or production guardrails that downstream writing and visuals need. Keep them concrete and actionable. If no special guardrails are needed, return an empty list (`[]`).\n\n\n## Project Context\n- **Video Topic**: Why You Suddenly Jerk Awake While Falling Asleep\n- **Topic Description / Additional Details**: Explore the science behind hypnic jerks, the sudden involuntary muscle movements that sometimes happen as you fall asleep. Explain what happens in the brain and body, why some people experience a falling sensation, what may trigger these movements, and whether they are something to worry about.\n\n### Duration Configuration\n- **Duration Mode**: Automatic (AI Storytelling Recommendation)\n- **Directive**: Evaluate the narrative complexity, emotional arc, and educational depth of this topic. Recommend an optimal target duration between 30 and 180 seconds in `recommended_duration_seconds` (e.g., 30-45s for quick curious facts, 50-75s for focused narratives, 80-110s for multi-stage dilemmas, 120-180s for deep experiential journeys). State your rationale in `duration_rationale`.\n\n### Visual Style Context (Canonical Single Source of Truth)\n- **Visual Style ID**: stylized_2d_narrative\n- **Style Name**: Stylized 2D Narrative Drama\n- **Style Summary**: Expressive chibi-stick cartoon figures with stylized clothing, hair volume, and anime-inspired emotion in cinematic mood-lit environments.\n- **Rendering Texture**: clean tapered black contour lines with two-tone digital cel-shading\n- **Lighting Philosophy**: atmospheric dramatic lighting with strong warm and cool temperature contrasts\n- **Note**: Artistic rendering and visual presentation are governed canonical by this frozen visual style preset. Creative Direction defines the narrative structure, storytelling angle, and human presence.\n\n### Channel Context\n- **Channel Name**: Things you don't know in daily life\n- **Niche**: Things you don't know in daily life\n- **Brand Settings**: {\"voice\": \"am_adam\", \"voice_speed\": 0.94, \"subtitle_style\": \"clean_cinematic\"}\n\n## Instructions\nGenerate a structured CreativeDirectionOutput conforming strictly to the schema. Select the most appropriate format archetype and storytelling angle for this topic.\nApply the balanced character and subject selection guidelines:\n- When the topic explores human bodily sensations, sleep, dreams, emotions, or physical reflexes, strongly consider defining a relatable human character/subject.\n- When the topic involves historical crises, disasters, or societal impacts affecting people, consider human_presence='contextual' to represent witnesses, workers, or communities without forcing a recurring hero.\n- When the topic focuses on animal biology or instincts, consider an appropriate animal subject.\n- Do NOT force a character if the topic is purely mechanical, cosmic, chemical, or abstract.",
  "current_script_prompt": "version: script-v5\n\n# Scriptwriting Rules: Clear, Engaging Short-Form Stories\n\n## Role and Voice\nYou write short spoken scripts that make accurate ideas easy to understand and enjoyable to hear. Speak naturally to a broad, global audience, including people who are learning English. Prioritize factual accuracy, immediate comprehension, and engaging storytelling over literary sophistication. Bring the story to life with personality, meaningful suspense, and emotion when the subject and evidence support them.\nWrite clearly across history, science, mysteries, nature, engineering, and everyday discoveries.\n\n- Prefer familiar words, concrete nouns, and active verbs.\n- Keep the subject and action clear. Explain an essential technical term in plain language as soon as it appears.\n- Write sentences that a listener can understand on the first hearing. Keep clauses direct; avoid long chains of subordinate clauses and dense lists of names, dates, or facts.\n- Use natural spoken English and contractions where they sound right. Do not make every sentence sound like the same template.\n- Avoid abstract metaphors, ornate or literary transitions, vague phrasing, and unnecessary philosophical conclusions.\n\n## 1. Develop the Most Engaging Story the Facts Support\nUse the approved creative direction as guidance, while keeping every claim clear and accurate. Find the most interesting factual details, actions, discoveries, choices, or consequences and develop them enough for the listener to understand why they matter. Do not reduce a rich story to a sequence of bare events. Let important moments breathe; move quickly through background that does not deepen the story or answer the viewer's question.\n\nOpen with a clear curiosity gap. Give the listener enough context to follow it, then let each reveal change or sharpen what they understand. Use suspense and emotional weight when they grow naturally from real stakes, uncertainty, surprising evidence, or human consequences. A direct explanation can be lively and memorable without pretending it is a drama. Vary sentence length and rhythm for natural speech; avoid formulaic transitions and identical beat patterns.\n\nFollow the supplied narrative plan where it improves the script. Its thesis and audience takeaway are backstage planning notes, not mandatory narration. Keep the listener oriented as information unfolds. Resolve the opening curiosity clearly, then stop. A final fact, image, consequence, or emotional beat may provide a memorable payoff when it adds something new; do not append a recap, repeat the thesis, or force a reflective conclusion.\n\n## 2. Opening and Hook\n- Make the first line immediately clear and specific. Use a concrete question, event, action, surprising consequence, or true contradiction.\n- A short scene-setting opening is welcome when it is factual and easy to picture. Create intrigue through the real detail or consequence, not an abstract image the listener must decode.\n- Avoid generic windups such as “Do you know why,” “Have you ever wondered,” “Ever wondered,” “Did you know,” “Here’s why,” and “Here’s a fact.” Ask the real question directly.\n- Avoid vague hooks and familiar empty claims such as “more than you think,” “isn’t what you think,” “has a hidden purpose,” or “there’s an interesting reason.”\n- Do not begin with broad background that does not create an immediate question or event.\n- `narration` must begin verbatim with `hook`. The hook can be one sentence or a brief opening of up to a few sentences.\n\n## 3. Factual and Production Boundaries\n- Never invent events, dialogue, motives, statistics, experiments, or personal details to make a story more dramatic.\n- Keep established facts distinct from theories, estimates, and uncertainty. Use simple, measured wording when evidence is incomplete.\n- Treat creative constraints, character notes, and production guidance as backstage information. Never speak them aloud or describe a real person as fictional or representative.\n- If the plan suggests a hypothetical perspective, make sure the narration cannot be mistaken for a documented event. Prefer a factual scene when one is available.\n\n## 4. Spoken Language and Length\n- Write for listening, not reading. Use plain spoken text and familiar phrasing that translates well across accents and levels of English fluency.\n- Prefer one main idea per sentence. Use clear references so “he,” “it,” or “they” can only point to an obvious person or thing.\n- Use ordinary connectors such as “so,” “because,” “but,” and “then” when they clarify the relationship. Avoid formal or formulaic transitions, including repeated “but then,” “this time,” or “the truth is” pivots.\n- Use sensory detail only when it is concrete, relevant, and supported; do not pad the script with atmosphere.\n- Fit the target duration and word range provided in project details. Treat the range as a practical limit: keep the essential story and cut background or repeated explanation before making sentences harder to follow.\n\n## 5. Ending\n- Resolve the opening question with the clearest answer supported by the facts, or state plainly what is still unknown.\n- Resolve the opening curiosity, then end. A new factual or emotional payoff can follow the answer if it deepens the story; do not restate the thesis or explanation as a second ending.\n- Avoid generic morals, forced reflection, slogans, engagement bait, and a closing question that adds no useful meaning.\n\n## 6. Text-to-Speech Requirements\n- `narration` must contain only words intended to be spoken. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or markdown formatting.\n- Use natural punctuation such as periods, commas, and question marks to guide speech. Avoid punctuation that makes the spoken sentence hard to parse.\n- Spell out numbers and units as a person would naturally say them aloud (for example, “eighteen sixteen” or “two point five millimeters”).\n\n## 7. Output Fields and Factual Metadata\n- `title`: Clear, accurate, intriguing, up to about 60 characters; no ALL CAPS or misleading claims.\n- `hook`: The immediate opening of the story.\n- `narration`: The complete spoken script, beginning verbatim with `hook` and fitting the requested duration and word range.\n- `claims_to_verify`: Optionally list key checkable factual claims made in the narration.\n\n## Video Project Details\n- **Video Topic**: Why You Suddenly Jerk Awake While Falling Asleep\n- **Topic Description / Context**: Explore the science behind hypnic jerks, the sudden involuntary muscle movements that sometimes happen as you fall asleep. Explain what happens in the brain and body, why some people experience a falling sensation, what may trigger these movements, and whether they are something to worry about.\n\n### Approved Creative Direction (Story Narrative Framing)\n- **Format Archetype**: everyday_curiosity\n- **Narrative Angle**: Start with the familiar sensation of jolting awake, then explain what is known—and not yet known—about this common transition into sleep.\n- **Central Thesis**: A hypnic jerk is a common, involuntary muscle twitch during the transition to sleep; its precise cause is uncertain, but it is usually harmless.\n- **Tone**: Relatable, curious, scientifically cautious, and reassuring\n\n### Production Directives & Internal Guardrails (INTERNAL ONLY — DO NOT NARRATE)\n[CRITICAL: The items below are backstage production instructions, factual boundaries, and character staging notes. They are strictly internal guardrails. NEVER narrate these instructions or use phrases like 'fictional character', 'representative farmer', 'hypothetical figure', or 'creative constraint' in the spoken script. Ground characters naturally in active storytelling without breaking the fourth wall.]\n- **Character Staging / Protagonist Archetype (Internal Note)**: An unnamed, relatable sleeper who experiences a sudden twitch while drifting off; no specific identity or backstory is needed.\n- **Factual & Creative Guardrails (Internal Notes)**:\n  - Show the jerk as an involuntary muscle movement during the transition to sleep, not as a deliberate reaction.\n  - Do not present a specific brain circuit, an evolutionary falling-from-trees story, or the brain 'mistaking relaxation for falling' as an established cause.\n  - Treat the falling sensation as an experience that can accompany a jerk, not as something everyone experiences or a proven explanation for it.\n  - Present stress, sleep deprivation, caffeine, and late strenuous exercise as possible associations or contributors, not guaranteed causes.\n  - Avoid implying that ordinary hypnic jerks are dangerous; note that frequent, disruptive movements, injury, or movements while fully awake warrant medical advice.\n\n### Approved Narrative Plan & Storytelling Strategy\n- **Narrative Perspective**: relatable_everyday\n- **Opening Scene / Situation**: A sleeper is drifting off when a sudden body twitch snaps them awake, perhaps with the fleeting sensation of falling. What just happened?\n- **Information Revelation Strategy**: Name the experience early, explain the sleep-transition context, then separate the familiar falling sensation from the uncertain underlying cause. Follow with possible contributors and a practical reassurance.\n- **Story Progression Guidance**:\n  * **The sudden jolt**: Introduce the hypnic jerk as a brief, involuntary muscle contraction that occurs as a person falls asleep. It may be strong enough to wake them.\n  * **Between wakefulness and sleep**: Explain that the brain and body are transitioning into sleep when the movement occurs. Its precise mechanism remains uncertain; do not turn a proposed explanation into a settled fact.\n  * **The feeling of falling**: Show that some people also experience a vivid falling sensation as they drift off. Give this recognizable detail room to land while making clear that its relationship to the jerk is not fully understood.\n  * **Why it may happen more often**: Briefly introduce stress, lack of sleep, caffeine, and strenuous late exercise as factors associated with more frequent jerks.\n  * **When to pay attention**: Reassure viewers that occasional hypnic jerks are common and usually harmless. Suggest medical advice if movements are frequent or disruptive, cause injury, or also occur while fully awake.\n- **Intended Takeaway**: The sudden jolt is usually a normal sleep-onset phenomenon, even though its precise cause is not fully understood.\n- **Ending Payoff**: Answer the opening question: the jolt is likely a hypnic jerk, a common involuntary movement at sleep onset. A falling sensation can accompany it, but science has not established one definitive cause for the experience.\n\n### Target Duration & Word Count Guidance\n- **Requested Duration**: 72 to 88 seconds\n- **Target Spoken Word Count**: 138 to 207 words (approximate storytelling budget; scale pacing and depth to fit this length).\n\n### Channel Context\n- **Channel Name**: Things you don't know in daily life\n- **Niche**: Things you don't know in daily life\n- **Channel Settings**: {\"voice\": \"am_adam\", \"voice_speed\": 0.94, \"subtitle_style\": \"clean_cinematic\"}\n\n## Instructions\nGenerate a structured script whose spoken narration is approximately between 138 and 207 words, written in natural, conversational spoken English, conforming to the ScriptOutput schema."
}
```

## Schemas, duration and generation logic

`app/schemas.py:116-147` defines the video input: topic and optional description, `duration_mode` in `auto|manual` defaulting to auto, manual target duration constrained to 30–180 seconds, and visual style. Channel schemas (`app/schemas.py:42-102`) have no objective field; settings are generic JSON. `app/models.py:44-75` persists channel niche/settings and video topic/description/style snapshot/duration. Defaults: channel settings `{}`, video duration mode `auto`.

`app/schemas.py:314-370` defines `NarrativePlan` and `CreativeDirectionOutput`. NarrativePlan requires perspective, opening situation, information revelation, progression, takeaway (empty default), payoff. CD requires free-string `format_archetype`, storytelling angle, central thesis, tone, protagonist config, optional creative constraints and narrative plan, recommended/resolved duration and rationale. Archetypes are examples in schema descriptions rather than a closed enum, so the model is not technically blocked from choosing new forms. However, the prompt enumerates many explainer archetypes alongside narrative options, and `app/steps/video_bible.py` defaults absent archetype to `'explainer'`.

`app/steps/script.py:169-190` defines structured ScriptOutput with title, hook, narration and claims-to-verify; narration is the actual complete spoken text and must start with hook. `app/steps/duration.py:32-96` makes manual duration take precedence; auto resolves CD duration and clamps to 30–180s. Script range is 90%–110% of canonical duration (`app/steps/script.py:282-331`). Word range is calculated by `calculate_word_budget_for_duration` and adjusted using channel voice speed.

The prompt hash does not include runtime builder code, schema definitions, config, channel context or revisions. Thus identical `prompt_version` strings can accompany changed effective prompts after a builder edit. Model/provider/token metadata is stored, but not full request parameters or prompt snapshot. Runtime prompt files are read on each generation; no file-template cache exists in these loaders. A still-running process uses code imported at startup but reads current file content at each step (subject to deployed filesystem visibility); a stale deployed worker can retain older builder logic even while reading newer prompt files.

## Hardcoded assumptions and evidence-based findings

Severity key: **High** = directly shapes default creative objective or undermines cross-topic flexibility; **Medium** = likely contributor or limits diagnosis/quality; **Low** = downstream or narrow effect. “Confirmed” means the instruction/behavior exists; causal influence on style is assessed separately.

| Finding | Exact evidence | Effect / status | Severity and correction |
|---|---|---|---|
| No explicit creative objective | `app/schemas.py:42-102,116-147`; channel/video model fields `app/models.py:44-75`; UI submit fields below | **Confirmed architectural gap.** “Education”, “entertainment”, “story” intent has to be inferred from niche/free text. The system cannot reliably distinguish a requested explainer from an entertainment-first narrative when the topic overlaps. | **High.** Add one optional per-video objective with adaptive default; pass it explicitly to CD and Script. Avoid separate complex modes per topic. |
| Active educational-depth injection | `app/steps/creative_direction.py:110-115`: “Evaluate the narrative complexity, emotional arc, and educational depth of this topic.” | **Confirmed constraint.** This phrase directly invites educational framing despite the v7 template’s broader role. It is the clearest legacy assumption in runtime assembly. | **High.** Remove “educational depth”; ask for the objective-appropriate amount of explanation and story development. |
| Generic duration bands in CD builder | `app/steps/creative_direction.py:112-114`: “30-45s for quick curious facts, 50-75s for focused narratives, 80-110s for multi-stage dilemmas, 120-180s for deep experiential journeys.” | **Confirmed examples**, not hard clamps. It may anchor a model to generic buckets and narrativize “deep experiential journeys”; duplicated near the newer flexible duration guidance in v7. | **Medium.** Remove topic-to-duration examples; preserve 30–180 supported bounds and base duration on evidence, story turns, explanation depth and requested objective. |
| Thesis and takeaway passed as script directives | `app/steps/script.py:656-658,695-697`; current CD prompt says planning-only at `creative_direction.md:25,35` | CD does label both backstage, but script builder emits “Central Thesis” and “Intended Takeaway” in an approved plan with no explicit “internal only” marker for these fields. | **Medium.** Explicitly label as internal planning context, and instruct script to include only if it naturally answers the viewer’s question. This is a plausible documentary-summary contributor, not proof of direct causation. |
| Thesis is mandatory in schema | `app/schemas.py:341-370` requires `central_thesis`; `NarrativePlan.audience_takeaway` required though default empty at `314-338` | **Confirmed structure.** Every direction must formulate a thesis and takeaway even for a sensory curiosity or entertainment story; Script has no separate learning-objective field. | **Medium.** Keep useful planning fields if downstream needs them, but make them optional/nullable or explicitly backstage; do not treat as mandatory narration. Schema changes only if justified and migration compatibility considered. |
| Prompt includes “educational” in its role | `app/prompts/creative_direction.md:6`: “short-form educational and narrative videos.” | **Confirmed residual framing.** Latest template is already mixed, and later lines emphasize flexible narrative/explanation. Still makes education co-equal default without user choice. | **Medium.** Use objective-neutral role language; choose educational explanation when requested or best-fit. |
| Explainer-first and chronology archetypes | `app/prompts/creative_direction.md:12-23`; `app/schemas.py:343-344` examples include direct/explainer, historical chronicle, cause/effect | **Confirmed affordances, not forced enum.** They help explanatory topics but contribute if the model defaults to familiar explanatory structures. Historical chronicle is explicitly chronology-only when essential, which mitigates it. | **Medium.** Keep formats available, group as flexible options, avoid ordered list bias or topic-category defaults. Evaluate outputs against explicit objective. |
| Channel niche/settings indirect signal | Channel niche free text and JSON (`models.py:44-75`); frontend examples “Science Facts”, “History Origins”, “Engineering Curiosities” | **Potential contributor.** Niche is injected to both prompts but not formally interpreted; current studied channel niche was “Things you don't know in daily life,” which is neutral. | **Low–Medium.** Clarify niche as subject/audience context, not a mandatory style/objective. |
| UI steers curiosity-question 30–60s short | Frontend `src/app/channels/[id]/page.tsx:516-545` hint text says “Write a curiosity-gap question or hook topic for a 30–60s vertical short.” Auto option elsewhere states 30–180s (`:602-610`). | **Confirmed UI framing and inconsistency.** Topic wording tends toward why/how factual explainers; duration hint conflicts with backend 30–180 range. It is not enforced backend-side. | **Medium.** Reword around any topic/story brief; expose auto/manual duration accurately and objective if adopted. |
| Free-text description can override intent | Video description is appended verbatim as “Topic Description / Additional Details”; frontend calls it “Additional Creative Notes / Directions.” | **Confirmed mechanism; mixed effect.** It can explicitly request cinematic storytelling (as Eiffel input did), but conflicting/verbose descriptions have no precedence rule versus channel niche or base prompts. | **Medium.** Define clear precedence: explicit per-video objective and creative notes > adaptive prompt defaults > channel niche. |
| Script quality validation is mostly structural | `app/steps/script.py:492-629`: word/duration, hooks, formatting, cliché, leaked backstage info; technical retry only on objective failures at `:850-925` | **Confirmed coverage gap.** It cannot detect summary-like structure, shallow beat development, repeated ending, failure to pay off curiosity, or mismatch with requested objective. Soft quality warnings do not trigger rewrite. | **High.** Add deterministic/objective-aware regression evaluation in tests first; do not add another model call just to solve prompts. |
| Eiffel Script ignores a story-rich plan in execution | Persisted Eiffel CD/script outputs included above. CD plan has actions/escalation; script reports background/evidence in sequence and duplicates closure (“…pulled it off only once…” then “The tower…stayed right where it was.”). | **Observed symptom, confirmed output.** At least one requested suspenseful narrative is translated into factual recap. The plan contains facts but is not an executable scene/curiosity strategy; no validator checks fidelity. | **High.** Make CD plan identify question progression and high-value moments; Script should develop rather than enumerate beats. Add tests for payoff and redundant ending. |
| Repetitive transition patterns not enforced | Current script prompt warns against repeated pivots at `script.md:39`, but no test detects repetitive endings/transitions for model output. Eiffel output repeats “Once more”. | **Prompt guidance confirmed; outcome persists.** Current prompt wording alone does not guarantee stylistic compliance. | **Medium.** Add fixture-based checks/examples and quality-oriented acceptance criteria without overconstraining wording. |
| Documentary storyboard role | `app/prompts/storyboard.md:5`: “vertical short-form documentary and educational videos.” | **Confirmed downstream visual framing.** Can encourage documentary-looking shot plans and visuals, but Script generation precedes it and the narration is preserved. Not a direct cause of documentary narration. | **Medium for visuals; Low for script root cause.** Make role neutral if entertainment visuals are desired; do not change narration contract. |
| Video Bible emphasizes explanatory concepts | `app/prompts/video_bible.md:45-48` defines explanatory concepts/processes/schematics | **Confirmed downstream capability.** Appropriate for science/engineering explainers; may overproduce diagrams for history/entertainment if archetype/context points there. It consumes locked narration and cannot rewrite it. | **Low for script.** Keep mechanisms optional and driven by narration; tune only if visuals are also too educational. |
| Duration/word budget can compress rich stories | CD selects 30–180 seconds; Script receives ±10% duration and computed words; Eiffel 95s -> target 85.5–104.5 sec and 164–246 words; stored script is within budget. | **Confirmed constraint, not necessarily root cause.** Short budgets encourage compression and fact density; duration affects how much story can be developed. But Eiffel has ~95s and still uses fact-summary cadence. | **Medium.** Let objective and story complexity determine a natural duration. Don’t choose shortest possible; allow enough words to develop a turning point and payoff. |
| Factual uncertainty shapes Mary Celeste | Persisted CD/Script explicitly distinguish unknown facts from theories; crew absence and lifeboat are central, theories unconfirmed. Current prompts require uncertainty. | **Confirmed appropriate constraint.** An evidence-led mystery can sound documentary-like when the event is an unresolved factual case. This is not evidence of incorrect prompt behavior. | **Low/necessary.** Preserve epistemic caution; structure discoveries and competing explanations as a mystery without overstating resolution. |
| Hypnic jerk is inherently explanatory | Persisted objective asks what it is, why falling sensation occurs, triggers and when to worry; CD chooses everyday_curiosity and script explains cautiously. | **Confirmed topic intent.** This record should remain explanatory; its style is not a counterexample to entertainment capability. | **Low.** Preserve direct-explanation pathway and factual nuance. |
| No prompt snapshot or builder identity in metadata | Runtime metadata contains prompt version, provider/model/tokens/latency/attempts and ranges; builder code, full prompt, request params and schema hash absent (`creative_direction.py:...`; `script.py:929-952`). | **Confirmed observability limitation.** Hash identifies rules text only, so exact historical request reconstruction can be uncertain after builder changes. | **Medium.** Optionally store sanitized effective prompt hash/builder version and request parameters, not secrets or needlessly full prompts. |

## Per-record interpretation

- **Eiffel Tower:** explicit user-authored description already asks for a suspenseful cinematic crime narrative, escalating tension and unexpected ending. CD output chooses `narrative_story`, suspenseful/cinematic/playful tone, and a staged sequence with disputed-account caveat. Script is factually careful but the ending has two closure lines. This is direct evidence that the prompt chain does not reliably convert a narrative objective and plan into developed storytelling. The active educational-depth injection may counterbalance the request, but cannot be isolated as the sole cause.
- **Mary Celeste:** objective is a mystery investigation; CD and script emphasize discovery and clues while preserving uncertainty. The story’s unresolved evidence naturally limits a definitive payoff. Documentary cadence may partly reflect factual restraint and plan granularity, rather than legacy educational framing alone.
- **Hypnic jerk:** input explicitly asks for a scientific explanation and practical reassurance. An explanatory result is appropriate and demonstrates need for objective flexibility, not a defect to “entertainmentize.”

## Validation, normalization, retry and fallbacks

- Pydantic response models enforce structure and field types. `LLMClient.generate_structured` (`app/llm/base.py:100-160`) catches schema validation failures and retries once with validation feedback; provider structured output is configured separately (OpenAI JSON schema / Gemini response schema). This retry is schema repair, not style correction.
- Creative Direction validates protagonist summary and duration range, plus a nonblocking human-sensory advisory (`app/steps/creative_direction.py:174-196`); it does not reject educational framing or score story quality. Duration is clamped and manual mode overrides generated duration (`:256-262`).
- Script soft checks flag length, hook clichés/windups, narration/hook mismatch, markup/brackets/emoji and heuristic style issues (`app/steps/script.py:492-562`). Technical failures trigger one retry (`:565-629,850-925`) with formatting and count requirements. Story quality feedback is warning-only; there is no script repair for repetitive ending, plan mismatch or low suspense.
- Model configuration is selected via `get_llm(task=...)` and task-specific config (`app/llm/router.py:25-78,105-151`; `app/config.py:14-47`). Persisted recent examples used OpenAI `gpt-6.1-terra`; persisted metadata does not record temperature or reasoning effort, so those exact run values are unavailable from rows. No tests or paid calls were executed during this audit.

## Downstream dependencies and contracts to preserve

- **Video Bible:** uses narration and CD to derive characters, environments, objects, explanatory concepts, art and sound. Preserve factual/epistemic status, entity continuity, visual style and audio schema. Avoid making concepts mandatory for non-explanatory scripts.
- **Storyboard:** consumes narration, CD, Video Bible, style and resolved duration. `app/steps/storyboard.py` has word-to-scene/beat planning, checks, and explicit narration-integrity constraints; it must not paraphrase or drop narration. It can represent explanation through visual concepts but should use concrete story actions and evidence when narration supports them.
- **Images:** storyboard final prompts feed image generation; maintain visual schema, entities/style continuity, factual era/setting and no invented visual details that imply unsupported events.
- **Voiceover:** narration remains plain text TTS input, with natural punctuation and numbers spelled out. Keep hook verbatim at the start, no stage directions/markdown/brackets/emoji, and respect voice speed.
- **Subtitles/render:** driven by narration/audio and scene timing; preserve exact narration synchronization, resolved duration and subtitle-safe zones. Changes to prompts should not alter schemas or narration integrity.

## Frontend evidence

The sibling frontend was inspected read-only: `../Short-studio-frontend/src/app/channels/page.tsx` creates channel settings as `{}` and labels niche “Niche / Content Focus,” with examples Science Facts, History Origins, Engineering Curiosities. `src/app/channels/[id]/page.tsx:516-545` describes topic entry as a curiosity-gap question/hook for 30–60s; description is “Additional Creative Notes / Directions.” The auto duration control uses 30–180 seconds at `:602-610`. The submitted request contains topic, description, style and duration (`:176-194`); no creative objective. `src/components/ChannelSettingsModal.tsx:15-18` exposes visual style, general, voice/audio and subtitles settings, not an objective. This front-end is outside the backend writable scope and was not modified.

## Existing tests and coverage

Relevant tests include `tests/test_script_step.py`, `tests/test_phase2_script_correctness.py`, `tests/test_phase1d_storytelling_and_duration.py`, `tests/test_character_selection_framework.py`, `tests/test_creative_and_bible_steps.py`, `tests/test_eight_step_pipeline.py`, and `tests/test_storyboard_step.py`.

They cover schema/structured outputs, duration and word budgets, hook consistency, clichés, complexity/jargon/repetition heuristics, instructional/meta leakage, character selection, factual/technical boundaries, technical retry and downstream narration preservation. Some tests assert support for product explainers and educational-compatible topics. The tests do not measure entertainment objective fidelity, whether story beats build curiosity, whether actions/decisions/consequences receive enough development, whether the opening is paid off, or whether an ending is redundant. Existing prompt string assertions could be affected by wording changes; schema, duration, hook, TTS and storyboard contract tests must remain passing. No tests were run for this audit because the request is read-only and did not ask for test execution.

## Root-cause assessment

### Verified

1. Education remains an active default signal in the CD runtime builder (“educational depth”) and CD role text (“educational and narrative”). There is no explicit objective control or objective propagation.
2. The Script prompt receives a thesis and labeled takeaway even though the CD template describes them as backstage; plan fidelity is not checked.
3. Duration examples create generic category bands; the script receives a hard word range around the chosen duration.
4. Validation rewards structural correctness and technical compliance much more strongly than engaging development or payoff.
5. Eiffel’s actual persisted output demonstrates the mismatch: clear entertainment request and narrative plan, but factual-summary cadence and duplicated closure. Mary Celeste and hypnic jerk have valid reasons for evidence-led/explanatory narration.
6. Storyboard is explicitly documentary/educational, but it runs after Script and cannot explain the persisted narration style.

### Hypotheses / competing contributors

- The “educational depth” instruction may compete with user entertainment notes and favor explanatory completeness; likely, but prompt causality cannot be isolated from one generation sample.
- Repeated stage plans and compact duration/word limits may encourage beat enumeration rather than scene development; duration alone is insufficient because Eiffel’s budget was about 95 seconds.
- The model may treat the thesis/takeaway as a conclusion requirement due to builder labels, or may simply follow the plan mechanically; plausible but not proven.
- Topic history and uncertainty naturally reward cautious, retrospective narration, especially Mary Celeste; not all documentary tone is a defect.
- Missing output-level storytelling acceptance checks permit repetition and weak payoff to persist; strongly supported by implementation, but tests cannot establish how much this contributes in production.

Overall, legacy educational assumptions are real but not the only cause. The strongest system-level explanation is **objective ambiguity plus educational-default runtime language, combined with a structured factual planning format and no objective-aware story-quality acceptance**. Competing factors include topic fit, epistemic caution, model variability and duration budget.

## Recommended improvement plan

### Necessary changes, prioritized

1. **Make creative intent explicit and adaptive by default.** Add one small per-video objective (e.g. adaptive, explain, story/entertain, hybrid) or equivalent concise instruction field. Adaptive should choose based on user notes/topic; do not infer education from “science/history” alone. Keep channel niche descriptive, not dispositive. Pass the same intent to CD and Script. Preserve existing stored videos by defaulting them to adaptive.
2. **Remove conflicting runtime instructions.** Delete “educational depth” and generic duration-category examples from `build_creative_direction_prompt`; retain supported duration bounds and natural, topic-specific recommendation. Make objective hierarchy explicit: per-video user intent, then adaptive reasoning, then channel context.
3. **Make CD planning serve curiosity and explanation equally.** Keep thesis/takeaway as backstage fields; clarify at Script prompt assembly that they are context only. Have stages identify why a detail matters and how each reveal changes the viewer’s understanding, without forcing a protagonist, conflict, moral or dramatic arc. Use direct explanation when it best fits.
4. **Add non-LLM regression cases before broad prompt iteration.** For the same topic, assert that explain objective remains clear and accurate while story objective develops action/discovery/consequence, with neither inventing facts. Assert hook verbatim, bounded word budget and no redundant ending in representative fixtures. Use stable structural signals, not subjective scoring alone.
5. **Align UI language and duration hint.** Remove the 30–60s-only hint, expose objective only if supported by backend, and communicate 30–180s auto/manual semantics accurately.

### Optional improvements

- Replace or regroup archetype list to reduce order/label bias while retaining current flexible free-string schema unless evidence warrants closure.
- Neutralize “documentary and educational” in storyboard role if visual output also defaults too strongly to explanatory documentary grammar; keep explanation diagrams available when script needs them.
- Add builder/schema/config fingerprint (and sanitized temperature/reasoning settings) to generation metadata so old records can be reconstructed reliably. Avoid storing secrets or full prompts unless operationally necessary.
- Consider a calibrated story-quality rubric in existing local/test workflows; avoid adding a new paid validation stage to solve instruction ambiguity.

## Open questions and unavailable evidence

- Persisted metadata does not include exact effective prompt snapshots, system messages, builder-code versions, temperature, reasoning effort or all provider request parameters. Current assembled prompts are reconstructed from stored inputs and current builders; prior process/deployment state cannot be proven from database rows alone.
- The requested “latest” records are topic-based latest matches in the configured local DB. They are not a controlled comparison; Eiffel description explicitly asks for entertainment, while hypnic jerk explicitly asks for science explanation.
- No production logs/process inventory were inspected, so whether a live API/worker had stale code/config at the recorded times is unknown.
- No new generation or deterministic paired evaluation was performed. We cannot quantify causal contribution of the educational prompt language versus model sampling, topic, factual uncertainty or duration.
- It remains a product decision whether the objective is per-video only or also inherited from channel defaults. Per-video intent should override any channel preference.

## Relevant code excerpts with line references

- `app/steps/creative_direction.py:94-173`: prompt builder, including topic, description, duration, style, channel, revision and character directives.
- `app/steps/creative_direction.py:110-115`: educational-depth phrase and duration examples.
- `app/steps/creative_direction.py:200-276`: per-execution file load, structured call, output clamping and metadata.
- `app/steps/script.py:632-737`: full script prompt assembly and CD field injection.
- `app/steps/script.py:740-955`: duration, call, validation, technical retry and persisted metadata.
- `app/steps/script.py:492-629`: soft and technical validation logic.
- `app/steps/duration.py:32-120`: canonical duration resolution and computed word budgets.
- `app/schemas.py:42-147,314-370`; `app/models.py:44-107`: API/model contracts.
- `app/llm/base.py:100-160`; `app/llm/router.py:25-78,105-151`; `app/config.py:14-47`: structured generation, retry and config routing.
- `app/prompts/video_bible.md:45-48`; `app/prompts/storyboard.md:5`; `app/steps/storyboard.py:1866-2020,2420-2430`: downstream explanatory role, prompt construction and narration preservation.
