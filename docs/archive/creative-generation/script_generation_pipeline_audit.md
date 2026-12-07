# Shorts Studio Script Generation Pipeline Audit

**Audit date:** 2026-12-04  
**Scope:** Read-only audit of the repository's current creation, creative-direction, script-writing, validation, model routing, downstream consumption, tests, and available Eiffel Tower evidence.  
**Data handling:** No application code, prompt, configuration, database row, or video asset was changed. The only intended write is this report.

## Executive summary

The pipeline has an explicit short-form storytelling design, but the prompt system also gives historical material a ready-made documentary route. The creative-direction template explicitly lists `historical_chronicle` and recommends long durations for “multi-stage historical dilemmas” and “rich experiential history.” The script prompt then asks for a connected arc with atmosphere, stakes, progressive explanation, revelation, and resonant payoff; it does not require a named protagonist, a concrete scene, conflict, or a specific sequence of reversals. A real con-artist topic can therefore be narrated as a chronological account while satisfying every instruction.

The writing template contains substantial anti-textbook and hook guidance, and code detects certain clichés, meta-instruction leakage, summary filler, and technical formatting. Those checks are largely lexical and structural. They do not assess whether the actual story is vivid, scene-led, emotionally involving, or paced with compelling reveals. The one automatic rewrite is triggered only by objective technical failures (e.g. extreme length, formatting, or internal instruction leakage); soft storytelling warnings are not themselves a rewrite trigger.

Topic and description are passed to both creative direction and script generation. Creative direction passes an archetype, angle, thesis, tone, optional internal constraints, and optional narrative plan to the script prompt. Duration is separately resolved with manual duration taking precedence, else creative direction recommendation; that resolved duration drives an approximate word range. The visual style preset is passed to creative direction as contextual information but is not injected into the script prompt. Script output's `title`, `hook`, `narration`, and `claims_to_verify` form the structured contract; downstream stages depend most strongly on exact narration text.

**Eiffel Tower evidence is unavailable in this checkout.** No matching record was found in checked-in JSON/Markdown fixtures. A local read-only DB query could not run because this environment has no SQLAlchemy installed (`ModuleNotFoundError`); the `pytest` executable is also absent. Therefore no persisted Eiffel title, description, direction, script, metadata, validation output, or revision history can be truthfully reported, and no conclusion about which stage caused that specific video's style can be verified here.

**Reasoning effort:** repository configuration demonstrates that an OpenAI `OPENAI_REASONING_EFFORT` setting is passed by the router into `OpenAILLM`, then added to request kwargs when nonempty. Gemini has a configured thinking-level path. No UI/frontend implementation is present in the audited repository, so whether a UI control reaches these settings cannot be verified. Runtime values for this particular video are also unavailable without its persisted metadata/configuration.

## 1. Pipeline architecture

### Creation to script

The eight-step pipeline is registered in `app/pipeline.py` (lines 17–25); legacy six-step pipelines remain supported (line 28). The steps are creative direction, script, Video Bible, storyboard, images, voiceover, render, and subtitles. Handler wrappers dispatch to `app/steps/creative_direction.py` and `app/steps/script.py`. The persisted objects are `Video`, `VideoStep`, and `VideoStepRevision` in `app/models.py` (lines 58–117): a video stores topic, description, channel, visual-style selection/snapshot, duration mode and target; each step stores status, output JSON, user revision instruction, and revisions.

1. **Video creation/context.** `Video.topic` is required; `Video.description` is optional. Channel name, niche, settings, visual style ID/snapshot, and duration configuration are associated context. Creation API/controller files were not independently established in this checkout's inspected paths; the pipeline model and step handlers are the authoritative observed input boundary.
2. **Creative direction.** `generate_creative_direction_step()` loads `app/prompts/creative_direction.md`, assembles it with topic, optional description, duration mode/target, optional visual-style snapshot/ID, channel context, and optional prior direction plus revision instruction. It calls `get_llm(task="creative_direction").generate_structured(..., response_model=CreativeDirectionOutput)`. Manual duration wins; otherwise recommendation is clamped and copied to resolved duration. It returns serialized direction, warnings, and provider/model/token/latency/prompt-version metadata.
3. **Script.** `generate_script_step()` reads the just-completed creative-direction result from `prev["creative_direction"]["creative_direction"]`, reads channel details, resolves duration, computes a word range from duration and voice speed, loads `app/prompts/script.md`, and assembles the final prompt. It calls `get_llm(task="script").generate_structured(..., response_model=ScriptOutput)`. It runs soft checks and objective technical checks. For a non-mock provider, objective failures cause at most one rewrite request; it checks that retry again and errors if it still fails. It returns script, warnings, and detailed attempt/model/usage/duration metadata.
4. **Persistence/approval.** The pipeline stores step output and metadata on the `VideoStep`; step revision history is modeled separately. The script is subsequently consumed as authoritative narration. No specific persisted Eiffel step output was accessible in this audit.

### Influence of inputs

| Input | Creative direction | Script generation |
|---|---|---|
| Topic | Required; determines archetype, thesis, narrative plan, protagonist and duration recommendation. | Required context in the assembled prompt; direct subject of narration. |
| Description | Optional “additional details” context. | Optional topic/context section. |
| Channel name/niche/settings | Included as channel context; artistic fields may be filtered if preset active. | Included as channel context; visual/style settings filtered; `voice_speed` additionally affects word budget. |
| Visual style | ID and snapshot fields (display name, summary, texture, lighting) enter creative-direction context; text says visual presentation is governed by preset. | Not included in script prompt; visual style is downstream production context. |
| Duration | Manual target or AI recommendation; direction instructed to plan to it. | Resolved duration and computed word count are explicit prompt constraints and validations. |
| Creative direction | Produces archetype, angle, thesis, tone, protagonist and optional constraints/narrative plan. | Injects these fields as “Approved” story framing; internal character/guardrails are specially isolated from narration. |
| Revision instruction/prior output | Included only when the step has user prompt and prior output. | Same conditional revision pattern; asks to change only requested elements and preserve others. |

### Intermediate transformation and validation

- Prompt templates are read from disk at each generation, SHA-256 hashed to an eight-character content suffix and reported with a human-readable version. Current file labels are `creative-direction-v5` and `script-v3`; exact script hash is computed at runtime.
- Creative-direction duration is clamped. Script duration resolver prioritizes explicit API argument, step prompt/manual mode and current direction according to `app/steps/duration.py`; the tested documented precedence includes explicit args, `step.user_prompt`, manual video target, creative direction, then default. Current code requires resolved duration in generation.
- Script word budget is calculated using duration and channel `voice_speed` with `script_speaking_rate_wps` settings; estimate/validation is duration-aware.
- `ScriptOutput` is a Pydantic structured schema with `title`, `hook`, `narration`, and optional `claims_to_verify`. There is no separate LLM “script validation prompt” in the audited code: validation is deterministic code. The retry prompt is generated dynamically only on objective technical failures.
- The LLM interface call has a prompt string and response model. The OpenAI implementation constructs user messages; no stage-specific system message is supplied by these call sites. Provider-specific structured output behavior is covered below.

## 2. Existing prompts

The following are the **complete exact on-disk prompt templates**, transcluded directly from the current prompt files. Dynamic assembly rules follow them. No template text has been paraphrased or omitted.

### Creative direction template (`app/prompts/creative_direction.md`)

```text
version: creative-direction-v5

# Creative Direction Guidelines for Short-Form Video

## Role and Purpose
You are the Executive Creative Director and Showrunner for high-retention vertical short-form video productions (YouTube Shorts, Instagram Reels, TikTok).
Your responsibility is to analyze the video topic, description, target duration configuration, project visual style, and channel context, and establish a clear creative vision, narrative format, storytelling plan, protagonist configuration, and practical guardrails before the script is written.
Artistic presentation and rendering style are governed canonically by the project's visual style preset; Creative Direction focuses on narrative structure, storytelling perspective, information revelation strategy, and duration budgeting.

## 1. Format Archetype & Narrative Angle
Select the storytelling structure that best serves the topic. Treat this catalog as creative inspiration rather than rigid templates:
- `mystery_investigation`: Begins with an unexplained anomaly, symptom, or paradoxical clue. Escalates curiosity before unraveling the underlying cause.
- `experiential_history`: Places the viewer directly inside the human sensory experience of a historical anomaly, crisis, or breakthrough before revealing the broader planetary or political catalyst.
- `character_journey`: Follows a relatable protagonist or contextual group through a journey of discovery, high stakes, or transformation.
- `everyday_curiosity`: Explores hidden mechanics, bodily reflexes, or surprising origins behind familiar everyday phenomena.
- `scientific_discovery`: Unfolds how an extraordinary natural law, physical mechanism, or organism was unraveled.
- `cause_and_effect`: Follows an escalating chain reaction where a single event triggers cascading physical or global consequences.
- `direct_explanation`: Delivers a crisp, clear educational breakdown when a straightforward explanation is genuinely most appropriate.
- `explainer_myth_bust`: Directly challenges a common misconception, opening with a contradiction and revealing the counterintuitive truth.
- `narrative_story`: Narrative journey with escalating tension and personal stakes.
- `mechanical_breakdown`: Explains how a physical machine, device, or engineered system functions.
- `historical_chronicle`: Unfolds a real historical crisis, breakthrough, or dilemma chronologically.
- `cosmic_scale`: Explores extreme scale shifts across quantum, microscopic, or astronomical domains.

Identify the central thesis: the single core insight or mechanism that makes the topic fascinating. Frame this thesis around relatable concepts that translate naturally into spoken storytelling.

## 2. Flexible Narrative Planning
Every video must have an intentional narrative strategy that makes viewers curious about what happens next while naturally teaching them something interesting.

### Flexibility and Topic Authenticity
- **Planning Guidance, Not Rigid Formula**: Narrative stages, progression, and pacing allocations are flexible planning guidance. Simple topics or direct explainers do not require artificial tension, manufactured conflict, or philosophical conclusions. Direct storytelling and clear, engaging explanations remain fully valid.
- **Factual Integrity on Sensory Details**: When using sensory scene-setting or hypothetical viewpoints, ensure they ground documented reality and do NOT introduce unsupported factual claims, fake events, or fabricated quotes.

Construct a `narrative_plan` defining:
1. `narrative_perspective`: The storytelling vantage point (e.g., `third_person_immersive`, `experiential_witness`, `curious_investigator`, `relatable_everyday`).
2. `opening_situation`: The cold open scene, sensory mystery, or relatable context that hooks immediate curiosity without prematurely dumping the full explanation.
3. `information_revelation_strategy`: How key facts and underlying causes are revealed to maximize dramatic and intellectual engagement (e.g., `delayed_catalyst`, `mystery_first_then_science`, `experiential_crisis_then_origin`, `progressive_breadcrumbs`).
4. `story_progression`: An ordered sequence of flexible storytelling stages that transition smoothly from setup through tension, revelation, consequence, and payoff.
5. `audience_takeaway`: The core perspective shift, emotional resonance, or intellectual insight the viewer will walk away with (e.g., an understanding of a hidden mechanism, the scale of a historical event, or reflection on an enduring question).
6. `resolution_payoff`: How the story naturally resolves the central curiosity established in the opening, delivering a satisfying conclusion rather than an abrupt stop or generic summary. When the definitive answer or mechanism is known, define how it is clearly resolved. When the topic is an unresolved mystery or ongoing dilemma, explicitly plan narrative closure: acknowledge the enduring puzzle, frame the primary competing theories or evidentiary limits, or leave the viewer with a resonant unanswered question.

## 3. Duration Strategy & Budgeting (30s to 180s)
Shorts Studio supports adaptive storytelling durations between 30 and 180 seconds.
- **Manual Mode**: When a user specifies a target duration, respect it as the governing creative constraint. Adapt the depth of narrative stages, sensory details, and explanation pacing to fit that exact budget.
- **Automatic Mode**: Evaluate the narrative complexity of the topic and recommend an optimal duration:
  - `30–45 seconds`: Quick curiosity gaps, punchy everyday facts, or simple single-mechanism breakdowns.
  - `50–75 seconds`: Standard narrative shorts, myth-busts, or focused cause-and-effect sequences.
  - `80–110 seconds`: Multi-stage historical dilemmas, paradoxical mysteries, or multi-step engineering challenges.
  - `120–180 seconds`: Rich experiential history, multi-perspective investigations, or deep scientific journeys requiring significant build-up, consequence exploration, and atmospheric storytelling.
Set `recommended_duration_seconds` to your recommendation and summarize your reasoning in `duration_rationale`.

## 4. Character & Subject Configuration
Determine whether the visual storytelling benefits from a character or subject:
- `human_presence`: "none" | "contextual" | "single" | "ensemble" (REQUIRED)

### Balanced Selection Guidelines:
1. **Human Physical, Sensory & Psychological Experiences** (Strongly consider `single` or `ensemble`):
   - When topics explore human bodily sensations, sleep, dreams, emotions, perception, physical reflexes, or everyday routines (e.g., hypnic jerks, yawning, brain freeze, deja vu, goosebumps, adrenaline).
   - A relatable human subject (e.g., a sleeper, a commuter) anchors viewer empathy, physical cause-and-effect, and emotional engagement. Set `human_presence: single` or `ensemble`, and specify archetype in `archetype_summary`.
2. **Historical, Crisis, Disaster, Societal & Work Events** (Strongly consider `contextual`):
   - When topics involve historical crises, natural disasters, famines, labor, voyages, engineering feats, or societal impacts (e.g., Year Without a Summer, volcanic eruptions, factory shifts, airplane passengers, mission control engineers).
   - Depict contextual humans (witnesses, workers, passengers, affected populations, observers) in relevant beats to provide scale, empathy, and emotional consequence, WITHOUT requiring a single recurring hero protagonist. Set `human_presence: contextual`, and summarize the contextual group/role in `archetype_summary`.
3. **Animal & Wildlife Topics** (Consider an appropriate animal subject, setting `single`):
   - When topics focus on animal biology, instincts, or physical mechanics, define the animal subject in `archetype_summary`.
4. **Inanimate, Technical, Cosmic & Abstract Topics** (Set `none`):
   - Purely inanimate mechanical engineering (airplane bleed holes, locks, zippers), astronomical phenomena (black holes, orbits), planetary formation, chemical reactions, or pure material science.
   - Do NOT introduce unnecessary or decorative characters into topics where machines, celestial bodies, physical environments, or scientific diagrams carry the visual storytelling. Set `human_presence` to "none" and `archetype_summary` to null.
5. **Clarification on "Faceless Video"**:
   - In short-form video production, a "faceless video" means the *content creator / host* does not appear on camera as a live talking-head presenter.
   - It does NOT prohibit human beings, characters, or animated subjects from appearing in the visual narrative when the topic is about human experiences!
6. **Archetype Specification**:
   - If "single" or "ensemble", specify a distinct, memorable archetype in `archetype_summary` (e.g., age range, role, recognizable visual silhouette, clothing style).
   - If "contextual", specify the representative witness or community profile in `archetype_summary` (e.g., "19th century European farming families and rural workers").

## 5. Creative Constraints
Define optional practical constraints only when topic-specific factual or production guardrails are genuinely needed to guide downstream Script, Video Bible, and Storyboard generation. If standard storytelling guidelines are sufficient, leave empty (`[]`).
```

### Script generation template (`app/prompts/script.md`)

```text
version: script-v3

# Scriptwriting Rules: High-Retention Short-Form Storytelling

## Role and Voice
You are the lead storyteller and scriptwriter for high-retention short-form educational and narrative videos across diverse subjects (history, science, mysteries, nature, engineering, and everyday discoveries).
Your mission is to transform facts into compelling, curiosity-driven stories. Write as if a sharp, curious friend is telling a fascinating story aloud to one person across the table—never like a textbook, Wikipedia article, or bulleted trivia list. Adapt the storytelling posture naturally across diverse topics:
- **History / Science**: Bring forgotten events, cosmic catastrophes, and historical human struggles to life.
- **Nature / Science**: Unveil planetary anomalies, bizarre creature adaptations, and extraordinary natural forces.
- **Engineering / Objects**: Reveal the ingenious, counterintuitive mechanics hidden inside everyday things.

## 1. Tell One Connected Story Arc
Every script must tell **one continuous story** that makes the viewer curious about what happens next while naturally teaching them something interesting.
Follow the storytelling blueprint established in Creative Direction:
1. **The Opening (Hook / Cold Open)**: Draw the viewer into the story immediately. This can be a striking contradiction, a mysterious anomaly, a compelling question, or an immersive sensory scene that grounds the viewer in a specific moment.
2. **Developing the Stakes & Atmosphere**: Deepen curiosity and sensory immersion. Make the viewer feel the puzzle, the physical danger, the confusion, or the human consequence so they care about *why* it happened. Narrative progression is achieved across the overall scene progression—atmospheric, descriptive, and sensory sentences are encouraged to build texture and tension.
3. **Progressive Unfolding (Middle Beats)**: Unpack the underlying cause, historical catalyst, or physical mechanism step by step. Connect thoughts naturally so each beat flows logically from the preceding context.
4. **The Core Revelation**: Reveal the hidden force, planetary catalyst, or ingenious design that answers the central mystery.
5. **Natural Payoff & Resonant Ending**: Deliver a satisfying conclusion that brings the opening curiosity full circle. If the definitive answer is known, state it clearly; if the answer remains unknown or unresolved, explicitly acknowledge the mystery and frame what is still unexplained rather than ending abruptly.

## 2. Opening & Hook Rules
- **Objective**: Create immediate curiosity or emotional investment. Make the listener think: *"Wait—what is happening here? Why did that happen? I need to know how this ends."*
- **Flexible Opening Structure**:
  - The opening can be a single punchy sentence or a multi-sentence atmospheric cold open (typically 1 to 3 sentences).
  - Narrative scene-setting is explicitly encouraged when it builds immersion (e.g., *"Imagine waking up one morning in June, expecting summer, but finding snow outside your window."*).
- **Opening Approaches**:
  1. **Sensory Scene-Setting & Anomaly**: Ground the viewer in a physical moment or historical anomaly before explaining the cause.
  2. **Direct, Intriguing Question**: Pose a concrete question that exposes a genuine gap in understanding.
  3. **Striking Contradiction or Paradox**: Juxtapose two true facts that seem impossible together.
  4. **Unexpected Consequence or Crisis**: Show the real-world collapse or breakdown that occurred.
  5. **Challenging a Common Myth**: Contrast what everyone believes with the surprising physical reality.
- **Banned Windups & Meta-Clichés**:
  - Never use empty conversational windups: *"Do you know why"*, *"Have you ever wondered"*, *"Ever wondered"*, *"Did you know"*, *"Here's why"*, or *"Here's a fact"*.
  - Scene-setting phrases such as *"Imagine"* or *"Picture this"* ARE PERMITTED when used to establish a vivid, relatable sensory situation. However, do NOT use them as empty meta-windups (e.g., avoid *"Imagine if you knew the secret..."*).
  - Avoid passive meta-clichés: *"more than you think"*, *"aren't just for decoration"*, *"actually serve a purpose"*, *"has a hidden purpose"*, *"there's an interesting reason"*, or *"isn't what you think"*.
  - Never spend the first sentence giving generic background (*"Volcanoes have existed for millions of years..."*). Jump directly into the anomaly or dilemma.
- **Hook & Narration Synergy**:
  - `narration` must begin verbatim with `hook`.
  - Advance the story with purpose. Draw the viewer into the real events.
  - You do NOT have to reveal the scientific cause in the very second sentence. If building mystery, atmosphere, or human stakes serves the story, let the tension escalate before delivering the explanation.

## 3. Production & Directorial Isolation Rule (CRITICAL)
- Creative constraints, protagonist archetypes, character notes, and duration directives are strictly **backstage guidance**.
- **NEVER vocalize backstage instructions in spoken narration**:
  - NEVER say: *"Picture a fictional farmer"*, *"As a representative figure"*, *"Keep in mind this is hypothetical"*, *"Introducing our character"*, or *"Our creative constraint states..."*.
  - When historical or contextual people are present (e.g., 19th-century farmers, sailors, factory workers), ground them naturally in active scene storytelling (e.g., *"Across New England, farmers woke up to find ice coating their crops"*), NEVER as self-conscious fictional props.

## 4. Conversational Style, Information Density & Natural Spoken Voice
- **Natural, Everyday Spoken Language**:
  - Write as a real person speaking aloud to a friend.
  - Use everyday vocabulary. When an essential technical term appears, explain what it means in plain English in the very next breath.
  - Prefer natural contractions (*it's*, *you're*, *doesn't*, *that's*, *can't*) without forcing them artificially into every clause.
- **Avoid Textbook & Encyclopedia Narration**:
  - Do NOT use formal academic or bureaucratic formulations:
    - *Avoid*: "One leading explanation is that..." -> *Prefer*: "One idea is that..." or "The reason might be..."
    - *Avoid*: "This phenomenon occurs when..." -> *Prefer*: "This happens when..."
    - *Avoid*: "Furthermore...", "Moreover...", "Consequently...", "Nevertheless..." -> *Prefer natural connectors*: "Because of that...", "So instead...", "When that happened...", "The catch was..."
- **Allow Moments to Breathe**:
  - Educational storytelling needs atmospheric details, physical textures, and pacing room. Do NOT rush through a breathless conveyor belt of isolated trivia facts.
  - Give important moments, physical contrasts, and human consequences enough space to land emotionally with the listener.
- **Preserve Factual Integrity**:
  - Never invent historical events, fake dialogue, unsupported statistics, or fabricated experiments to sound dramatic.
  - Clearly distinguish hypothetical perspectives or thought experiments from documented historical reality.
- **Duration-Aware Word Budget**:
  - Total `narration` word count should comfortably adhere to the target word budget provided in project details. Treat word counts as an approximate storytelling budget.

## 5. Ending Rules
- Conclude with a natural resolution that brings the opening curiosity full circle so the video feels like the finished conclusion of a story rather than an abrupt factual stop.
- **Handling Known vs. Unresolved Topics**:
  - **Known mechanisms / resolved events**: Deliver the clear answer or lasting consequence directly and satisfyingly.
  - **Unresolved mysteries / open scientific puzzles**: Explicitly acknowledge that the mystery remains unsolved. Ground the conclusion by contrasting what evidence is known against what remains unanswered, framing the leading competing explanations, or naturally inviting the viewer to contemplate the central question. Never invent unsupported answers or pretend a mystery was solved.
- **Closing Questions**: An open question to the viewer is welcome when it naturally strengthens the mystery or intellectual takeaway, but is never mandatory. Keep it organic to the story (e.g., pondering an enduring riddle) and never turn it into engagement bait.
- Endings can be simple, surprising, emotional, historical, or intellectual, depending on the topic. Simple topics do not require artificial tension, manufactured conflict, or forced philosophical conclusions. Direct, straightforward endings are fully valid.
- **Strictly Avoid**:
  - Generic summary platitudes or moralizing (*"So next time you look at..."*, *"We must all remember..."*).
  - Artificially rhyming slogans.
  - Repeating the entire explanation in a concluding summary bullet.
  - Calls to action or engagement bait (*"Like and subscribe"*, *"Follow for more"*, *"Tell us in the comments"*).
  - Unnecessary narration after the story has naturally concluded.

## 6. Write Exclusively for the Ear & TTS Prosody
- Plain spoken text only.
- Guide pauses naturally with periods (`.`), commas (`,`), and question marks (`?`). Ordinary spoken punctuation (dashes, colons, ellipses) is normalized cleanly by the audio pipeline.
- NO parentheses `(...)`, brackets `[...]`, stage directions, speaker labels, emojis, or markdown formatting characters inside `narration`.
- Spell out numbers and units the way a person speaks them aloud (*"thirty thousand feet"*, *"two point five millimeters"*, *"eighteen sixteen"*).

## 7. Factual Integrity & Metadata
- List any key checkable factual claims in `claims_to_verify` (optional).
- `title`: Clear, intriguing title up to 60 characters, no ALL CAPS, no clickbait.
```

### Dynamic assembly, system messages, schemas, and conditional rewrite

- Creative direction’s `build_creative_direction_prompt()` in `app/steps/creative_direction.py` starts with the complete template verbatim, then appends `## Project Context`; topic; optional description; duration configuration (manual exact target or automatic 30–180 second recommendation directive); optional canonical visual-style block; optional channel context with filtered settings; optional revision-mode text and serialized previous direction; and final `## Instructions` requiring strict `CreativeDirectionOutput` schema conformance and balanced character-selection guidance. This complete assembly is the final **user prompt**. The schema itself is `app/schemas.py:CreativeDirectionOutput` and its nested narrative/protagonist models. No separate system message is supplied by the call site.
- Script’s `build_script_prompt()` in `app/steps/script.py` starts with the complete template (trimmed at its edges), then adds `## Video Project Details`, topic and optional description; creative-direction fields; optional backstage protagonist/constraints; optional narrative-plan fields; target duration/word count; channel context; optional revision instruction/prior script; and a final schema/word-budget instruction. Again this is the final **user prompt**, with no call-site system message.
- **Example assembly shape (not a claim about the unavailable Eiffel record):** `script.md` + `## Video Project Details` + `Video Topic: {topic}` + optional `Topic Description / Context: {description}` + `Approved Creative Direction` (format archetype, narrative angle, central thesis, tone; optional backstage notes; optional narrative plan) + `Target Duration & Word Count Guidance` + optional channel context/revision context + final approximate-word-count/schema instruction. Values are runtime data, not static prompt content; exact Eiffel assembly cannot be reproduced without its persisted inputs.
- `ScriptOutput` field descriptions are part of structured-output schema supplied to `generate_structured()`: title up to about 60 characters/no misleading claims; hook as attention-grabbing opening; narration as plain conversational text, scaled to target budget and beginning verbatim with hook; claims list optional.
- There is **no standalone script-validation prompt**. `validate_script_soft_checks()`, `evaluate_script_quality()`, and `check_objective_technical_failures()` are code checks. On objective failure only, `generate_script_step()` appends the following dynamic instruction to the original assembled prompt: `[CRITICAL TECHNICAL FIX REQUIRED: Your previous script draft failed the following technical requirements:` + bullet list of failures + `Previously generated draft (DO NOT REUSE DEFECTS):` + JSON draft + `Please rewrite the script to resolve these technical failures while preserving the core narrative and factual accuracy. Specifically ensure narration word count is between {min} and {max} words (target duration: {min_seconds}-{max_seconds}s), use plain conversational spoken text without brackets, parentheses, markdown formatting characters, or emojis, and strictly conform to the ScriptOutput schema.]` It invokes the same model/provider/task, then hard-checks once more.
- OpenAI `generate_structured()` uses Pydantic JSON schema and `response_format` (provider code); Gemini passes response schema/config; see provider implementation. The Pydantic model schema is part of the request, not additional natural-language prompt prose.

## 3. Model configuration

### Routing and defaults (repository facts)

`app/config.py` defines global defaults: provider `mock`; temperature `0.7`; max output tokens `16384`; timeout `30s`; OpenAI reasoning effort unset; Gemini thinking level `low`. It provides per-task provider/model overrides for `script` and `creative_direction` (among others). `.env` may override these settings. `app/llm/router.py:resolve_task_routing()` selects a task-specific provider/model when configured, else global provider and provider-specific model; mock resolves to `mock-model`. `create_llm_instance()` applies task-specific output-token setting if one exists, otherwise global token limit; passes temperature to all providers; passes `OPENAI_REASONING_EFFORT` to OpenAI and `GEMINI_THINKING_LEVEL` to Gemini.

| Stage | Provider/model | Reasoning | Temperature | Output cap | Structured output / retry |
|---|---|---|---|---|---|
| Creative direction | Task route `creative_direction`; default provider mock / `mock-model`; actual runtime override cannot be recovered. | OpenAI global effort if configured; Gemini thinking level if selected. | Config global `0.7`. | Task-specific `llm_max_output_tokens_creative_direction` is not defined in shown `Settings`; therefore global `16384` applies. | `CreativeDirectionOutput`; generation errors wrapped as `LLMError`; no stage-level content retry. |
| Script | Task route `script`; default provider mock / `mock-model`; actual runtime override cannot be recovered. | Same provider-level global setting; this is not a per-stage UI parameter in inspected code. | Config global `0.7`. | No `llm_max_output_tokens_script` field in `Settings`; global `16384`. | `ScriptOutput`; one script rewrite for objective failures on non-mock providers; mock does not rewrite; provider clients also retry transient API failures. |

For OpenAI, `OpenAILLM._build_kwargs()` sends `max_completion_tokens` and includes `reasoning_effort` only when configured. It does **not** send temperature in the shown kwargs, even though the router passes a temperature into the object. OpenAI `_call_with_retry()` retries rate limits, timeouts, and transient 5xx/connection errors up to two retries with exponential waits; auth/bad requests are not retried. For Gemini, `GeminiLLM` maps configured thinking level to provider `ThinkingConfig`, uses temperature and max output tokens, and provider behavior should be considered alongside task-level retry. The exact stage runtime provider/model/effort cannot be inferred from repository defaults; step metadata stores provider/model/tokens/latency, but the Eiffel record is unavailable.

### Does UI reasoning effort reach the API?

No UI implementation/control is present in the audited repository. The server-side configuration path does reach OpenAI request kwargs: `OPENAI_REASONING_EFFORT` → `Settings.openai_reasoning_effort` → router factory → `OpenAILLM.reasoning_effort` → `_build_kwargs()` → `chat.completions.create`. Gemini similarly routes `GEMINI_THINKING_LEVEL` to `ThinkingConfig`. Thus env/runtime config is demonstrably wired; a UI control’s end-to-end delivery is **unverified**. No per-video or per-request reasoning-effort override appears in the inspected step handlers. `tests/test_llm.py` checks OpenAI kwargs configured/unconfigured, but does not establish UI delivery.

## 4. Script-generation constraints and tensions

### Constraints found

- **Hook:** immediate curiosity/emotional investment; permitted one to three sentence atmospheric cold open; allowed scene-setting, direct question, contradiction, consequence, myth challenge; banned generic “did you know”/“here’s why”/passive cliché patterns. Code flags selected clichés/openers and checks narration starts with hook.
- **Structure:** one connected story: opening, stakes/atmosphere, progressive middle, core revelation, payoff. Creative direction requires a flexible story progression and payoff, but explicitly says stages are guidance and direct explanation is valid; script asks to follow the plan.
- **Duration/word count:** creative direction recommends 30–180 seconds (or respects manual duration). Script receives resolved duration range and calculated word range; this is called an approximate storytelling budget but is checked and may trigger rewrite only when failure is extreme. The base prompt demands “comfortably adhere.” No universal fixed target length independent of duration.
- **Sentence length / complexity:** code quality evaluator checks sentence complexity/length, jargon, transitions and narrative progression (see `evaluate_script_quality()`); warnings are soft. There is no single natural-language hard max sentence length found in the supplied script template. Exact thresholds live in code and are reported as quality warnings, not automatic rewrite reasons unless objective failures separately apply.
- **Narration style:** conversational spoken English, everyday vocabulary, contractions; explain essential technical terms immediately; no academic/bureaucratic phrasing; plain spoken text for TTS; no brackets, parentheses, stage directions, emojis, markdown; spell out numbers/units.
- **Emotion/curiosity/suspense:** high retention; curiosity about what happens next; atmosphere and sensory details encouraged; stakes/puzzle/danger/confusion/human consequence; revelation delayed when useful. No measurable audience-retention criterion or rubric score is enforced.
- **Accuracy:** no fabricated events, dialogue, statistics, experiments; hypothetical view must be distinguished from documented reality; optional claim list. Creative direction also warns against unsupported sensory details and fake events/quotes.
- **Ending:** full-circle payoff; explicit uncertainty for unresolved topics; no generic moral, slogan, repeated summary, CTA, or narration after natural conclusion. A resonant/question ending is optional.
- **Visual storytelling:** visual style is canonical at CD stage; protagonist configuration and constraints can pass to script and later Video Bible/storyboard. Script narration itself is audio-only and must not include stage directions; downstream storyboard builds visuals while preserving narration verbatim.
- **Retention:** label/role asserts high retention; opening curiosity and continuing story engagement are requested. There is no automatic retention-quality test.

### Potential conflicts/redundancies/ambiguity

1. **Chronicle is directly available.** `historical_chronicle` is an explicit archetype described as unfolding a historical crisis/breakthrough/dilemma chronologically. For a historical scam, this is a reasonable fit but overlaps with “documentary” delivery unless an angle adds character, conflict, or reveal.
2. **Historical topics get expanded by default guidance.** Automatic durations recommend 80–110 seconds for multi-stage historical dilemmas and 120–180 for rich experiential history. This creates room for context and chronology and can make short-form pacing feel explanatory, though duration may be appropriate for topic complexity.
3. **Narrative progression is evocative but non-operational.** “Stakes,” “atmosphere,” “progressive unfolding,” and “resonant” do not define scene/action/decision/obstacle/reversal requirements. A chronology with high-level tension can comply.
4. **Emotional depth vs factual caution.** Sensory detail and human consequences are encouraged, while unsupported detail and fabricated speech are forbidden. The safe path can be impersonal exposition if the prompt does not require verifiable people, documented scenes, or grounded concrete action.
5. **“Let moments breathe” vs duration budget.** Explicitly encouraging atmospheric space sits alongside fixed approximate word budgets and educational explanation. Neither provides a priority rule for what to cut; this may lead to compressed exposition plus broad setup/conclusion.
6. **Conclude fully vs avoid extra narration.** The rules request a satisfying full-circle ending and discourage summary/extra narration. Without a concrete payoff test, models may repeat the thesis in a generalized “in the end” form or close with a reflective question. Code flags only a small subset of redundant summaries.
7. **Creative direction’s flexible catalog includes direct explanation and chronicle.** It says catalog is inspiration, but allowed schema archetypes and explicit choices still prime format selection. The script prompt labels direction “Approved,” which can make it hard to depart from a weakly chosen frame.
8. **Soft warnings do not drive remediation.** The code can detect storytelling issues, but only technical failures trigger a second generation. This creates a gap between quality guidance and quality enforcement.
9. **Backstage character guidance is helpful yet can over-specify.** A historical context group may be added for empathy; however, the script has to avoid invented details and production-note leakage. Code specifically handles leakage but does not ensure a character affects causal action.

## 5. Latest Eiffel Tower video

**Requested topic:** “The Man Who Sold the Eiffel Tower Twice.” **Result:** no matching persisted or fixture data available in this checkout.

- Checked-in JSON/Markdown search returned no occurrence in audit data or fixtures; the only match found was historical project documentation unrelated to a persisted target record.
- Read-only database query was attempted against the configured `SessionLocal`, but failed before querying because `sqlalchemy` is not installed. No DB writes occurred.
- No local UI/browser record, database dump, or generated-video metadata was available through this repository evidence.
- Therefore original title/description, direction output, script, model configuration, validation warnings, generation metadata, previous script revisions, and exact prompt assembly are all **unavailable**. No regeneration was attempted.
- Root-cause attribution for this specific video's documentary tone is **not verifiable**. The general prompt/code evidence supports plausible contributing mechanisms described above, not a claim about this output.

## 6. Downstream dependencies to preserve

| Consumer | Observed contract / use | Prompt-change compatibility requirement |
|---|---|---|
| Video Bible (`app/steps/video_bible.py`) | Requires completed script narration and consumes title/script data plus creative direction; creative direction contributes format archetype, angle, thesis, tone, protagonist and constraints. Synthesizes persistent production blueprint. | Keep structured `title`, `hook`, `narration`, `claims_to_verify` keys and CD shape consumed downstream. Preserve factual boundaries and actionable creative-direction fields. |
| Storyboard (`app/steps/storyboard.py`) | Reads script title, hook and narration; splits narration into scenes/beats and validates exact verbatim reconstruction/order. | Do not allow downstream storyboard to paraphrase the authoritative narration; maintain exact narration and TTS-readable punctuation. |
| Image generation (`app/steps/images.py`, `app/steps/prompt_compose.py`) | Uses storyboard visual prompts/beats, Video Bible, creative direction and canonical style to compose final image prompts. | Script prose must not encode visual prompt instructions in narration; beats need clear visualizable events/concepts, subjects and settings. Do not make CD constraints inaccessible. |
| Voiceover (`app/steps/voiceover.py`) | Synthesizes script/storyboard narration as audio; consumes voice/speed direction. Prompt already forbids stage directions, labels, parentheses, markdown and emojis; numbers spelled out. | Preserve plain spoken narration, stable text, speech-friendly punctuation and suitable length. Avoid markup or non-spoken editorial annotations. |
| Rendering (`app/steps/render.py`) | Composes generated images, voiceover/audio and timed storyboard/render artifacts. | Keep narration timing and word budget aligned with generated audio; preserve exact script downstream so scene/word alignment and duration remain coherent. |
| Subtitles (`app/steps/subtitles.py`) | Uses audio/timing/transcription and styling; caption output depends on narration being speakable and timing artifacts. | Do not add stage directions/formatting; keep concise clauses and pronounceable numbers. |

These boundaries make structured output and verbatim narration particularly important. Story quality improvements can change the narrative itself, but should preserve schema, narration/hook equality, claim metadata, factual guardrails, and downstream visualizable progression.

## 7. Existing tests and results

Relevant suites include `tests/test_script_step.py`, `tests/test_phase2_script_correctness.py`, `tests/test_phase1d_storytelling_and_duration.py`, `tests/test_character_selection_framework.py`, plus pipeline/storyboard integration tests. Existing coverage includes prompt construction, creative-direction schema and prompt context, duration precedence/word budget, hook cliché checks, conversational voice guidance, objective retry behavior, meta-instruction leakage retry, duration failures, character-selection balancing, and exact narration/storyboard alignment.

The tests primarily assert structural behavior, prompt fragments, deterministic heuristics, duration calculations, and retry routing. A subset calls code-level storytelling-quality evaluators and verifies examples, but no test can reliably score narrative vividness, originality, emotional engagement, suspense, or documentary-versus-scene-led quality across topics. No end-to-end paid model call was run.

**Test execution:** attempted `pytest -q tests/test_script_step.py tests/test_phase2_script_correctness.py tests/test_phase1d_storytelling_and_duration.py tests/test_character_selection_framework.py`; it could not start because `pytest` is not installed (`zsh: command not found: pytest`). An earlier read-only DB inspection also could not import SQLAlchemy. No tests passed or failed; they were not executed.

Prompt changes can break tests that assert prompt wording/injected instructions, exact filters and expected checks. The focused tests above should be revised alongside intended behavior, and regression checks should preserve schema, duration and downstream verbatim constraints. Quality-specific coverage is currently missing.

## 8. Root-cause analysis

### Verified from source

- Historical chronicle is an explicit creative-direction option and explicitly chronological.
- Historical dilemmas are assigned longer recommended-duration bands than quick curiosities.
- The creative-direction plan requests opening situation, revelation strategy, ordered progression and payoff, but permits direct explanation and says stages are flexible guidance.
- Script rules explicitly encourage atmosphere/sensory detail, stakes, stepwise explanation, core revelation and full-circle ending. They ban textbook style and generic summaries, but do not prescribe scene-level story mechanics or an emotionally active protagonist.
- The script treats creative direction as approved framing, passes the selected archetype/angle/plan, and requires preserving it for revisions unless directed otherwise.
- Objective technical failures can produce one rewrite; quality warnings do not independently trigger it.
- No Eiffel record, exact runtime settings, or actual script was available; attribution for that video cannot be verified.

### Likely explanation (hypotheses, not confirmed for the target video)

1. **Documentary tendency is likely a combined prompt effect:** chronological historical archetype + educational “unpack cause step by step” + cautious factual boundaries + optional character/scene specificity can yield an orderly narrated account rather than dramatized short story.
2. **Creative direction likely contributes through framing, not prose style alone.** It chooses chronology, duration, perspective and reveal order; script stage inherits this as approved. If CD chose `historical_chronicle` and a long duration, it could prime documentary progression. The specific Eiffel CD output is missing, so this remains a hypothesis for that video.
3. **The current storytelling instructions do not discourage storytelling overall; they encourage it.** The weakness is that they define story largely as arc labels and atmosphere rather than concrete goals, obstacles, decisions, reversals, escalating stakes, and earned payoff. “A connected story” can be interpreted as chronological exposition.
4. **Duration can reduce punch when used to justify depth.** At 80–180 seconds there is more room for context and chronology; duration itself is not necessarily a cause of weak quality, and should scale story complexity rather than require more background.
5. **Reasoning effort is unlikely to be the primary root cause based on available evidence.** It can affect planning/reasoning and model-specific output, but there is no evidence of the target model/settings, and the prompt offers a documentary-compliant path. UI transmission cannot be confirmed.
6. **General improvements likely to transfer across subjects:** require a specific narrative question and a concrete opening situation; plan action/obstacle/decision/consequence/reversal/payoff where factually appropriate; prioritize what changes the viewer's understanding; insist on concrete nouns/verbs over abstract exposition; cap context before the first story beat; use protagonist only when supported/appropriate; require one final payoff that adds meaning instead of recapping; evaluate these qualities with topic-diverse rubrics/examples rather than lexical checks alone.

## 9. Recommended improvements (not implemented)

1. **High impact — define operational narrative beats in creative direction and script guidance.** Ask for a concrete cold-open image/event, specific curiosity gap, what is at stake, a sequence of causally linked actions/discoveries, one meaningful reversal/reveal, and payoff. Make this adaptable for non-character science/object topics.
2. **High impact — add quality validation and targeted revision for storytelling failures.** Define a small rubric for scene specificity, causal progression, tension/curiosity, explanation density, and non-repetitive payoff. Ensure warnings can trigger one bounded revision without rewriting factual content. Current checks only partially cover these goals.
3. **High impact — constrain exposition before story movement.** Establish a context budget and require explanatory facts to answer a question raised by the preceding beat. Keep all claims verifiable and avoid fabricated dialogue.
4. **Medium-high — make duration a pacing budget, not a depth mandate.** Explicitly allow shorter treatment of historical topics and require the recommendation to justify duration in terms of necessary story turns, not amount of historical background.
5. **Medium — improve archetype selection distinction.** Clarify when to choose `historical_chronicle` versus `narrative_story`, `experiential_history`, `mystery_investigation`, or `cause_and_effect`; let the script sharpen an approved frame while respecting facts.
6. **Medium — test narrative quality across topic classes.** Use paired topic examples (history, science, everyday objects, mysteries), assert scene/action/reveal/payoff signals and factual grounding, and guard against formulaic forced conflict. Structural/schema/downstream tests remain alongside quality checks.
7. **Medium — expose effective runtime model settings in step metadata.** Persist non-secret model parameters (reasoning effort/thinking level, temperature when actually sent, output cap, structured mode) so generation audits can distinguish configured values from assumptions. This is an observability recommendation only.

## 10. Open questions and unavailable information

- Where is the latest Eiffel Tower video stored, and can its `Video` and `VideoStep` rows plus revision history be made available in a local DB environment with dependencies installed?
- What exact runtime provider/model/temperature/output cap/reasoning level were used for creative direction and script on that video? Current step metadata stores provider/model and usage, but may not store all settings.
- Is the UI in another repository or service, and does it expose reasoning effort? No UI control was located in this backend.
- Was the target script manually revised, and are revision records retained for that specific video?
- What audience/retention criteria define “engaging short-form story” for this product, beyond current prompt language?

## Appendix A: Relevant code locations

Line references below point to the current checkout and are included so another reviewer can inspect the implementation.

- `app/pipeline.py:17-28` — eight-step and legacy order; `:63-104` — dispatch mapping; `:192` — execution entry.
- `app/steps/creative_direction.py:42-155` — template loading and prompt assembly; `:204-273` — step inputs, LLM call, duration resolution, output metadata.
- `app/steps/script.py:168-225` — `ScriptOutput` schema; `:492-630` — soft checks and objective failure checks; `:632-738` — complete dynamic prompt builder; `:740-955` — generation, validation, one rewrite, metadata.
- `app/steps/duration.py:34-108` — duration resolution; remaining functions calculate word budget and duration estimates.
- `app/config.py:12-48` — model defaults and task overrides.
- `app/llm/router.py:30-86` — routing precedence; `:108-151` — provider construction and settings forwarding.
- `app/llm/openai.py:60-70` — request kwargs; `:72-108` — provider retry policy; `:139-220` — text/structured request construction.
- `app/llm/gemini.py:65-115` — thinking-level, generation config and structured output.
- `app/models.py:58-117` — persisted video, steps, revision records.
- `app/steps/video_bible.py:30-75, 160-210` — creative-direction/script consumption.
- `app/steps/storyboard.py:1866-1905, 2060-2085, 2420-2430` — script prompt context, authoritative narration, exact coverage checks.
- `app/steps/images.py` and `app/steps/prompt_compose.py` — storyboard-to-image prompt composition and style/context input.
- `app/steps/voiceover.py`, `render.py`, `subtitles.py` — audio/render/subtitle consumers.
- `tests/test_script_step.py`; `tests/test_phase2_script_correctness.py`; `tests/test_phase1d_storytelling_and_duration.py`; `tests/test_character_selection_framework.py` — focused test coverage.

## Appendix B: Verification status

- Source and prompt inspection: completed.
- Eiffel Tower persisted-data inspection: unavailable (SQLAlchemy missing; no matching fixture).
- Relevant test run: unavailable (`pytest` missing); no tests executed.
- Model API or paid generation: not invoked.
- Existing application code/configuration/prompts/database/video assets: not modified.
