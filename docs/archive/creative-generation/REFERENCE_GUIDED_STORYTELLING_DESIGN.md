# Reference-Guided Storytelling Design

**Status:** Analysis and proposed implementation plan; no implementation performed.  
**Scope:** Creative Direction and Script prompt architecture, schemas, runtime prompt assembly, and the six reconstructed reference stories in `STORYTELLING_REFERENCE_ANALYSIS.md`.

## Executive summary

Shorts Studio already has the basic architecture needed to adapt its creative treatment to a subject. Creative Direction chooses an angle, a flexible archetype label, a human-presence configuration, narrative strategy, guardrails, and duration. Script then uses that strategy to select and sequence narration. The archetype field is a free string rather than an enum, the narrative plan is optional in the schema, and both prompts say to adapt to the actual subject and user notes. These contracts can support fiction, factual storytelling, educational fables, comedy, mystery, and direct explanation without new modes or fields.

The main restriction is a mismatch between that flexibility and broad factual-protection instructions. Script says, without limiting the rule to factual subjects, “Never invent events, dialogue, motives, statistics, experiments, or personal details for drama.” Creative Direction similarly says not to invent a scene and not to invent a named individual. Those are valuable constraints for real history, but they can make a clearly fictional story or fictional frame around a real concept feel disallowed. Script’s `narration` schema description also says the narration must “unfold as one connected story,” even though the prompt explicitly supports direct explanations.

The best place for full reference narrations is the existing Script prompt. The six examples demonstrate narration-level choices—how to introduce a premise, develop consequences, sequence discoveries, and pay off earlier details. Creative Direction has a different job: choose which treatment fits this topic and what information deserves emphasis. Feeding full narrations into both stages would duplicate a large body of content and could make planning imitate the sample plots.

The simplest approach is to keep the existing pipeline and schemas, embed a small, stable reference set in `app/prompts/script.md`, and adjust a few global factuality statements so their scope depends on whether the treatment is factual, fictional, or a clearly framed blend. The references should calibrate craft, never serve as evidence or override the approved treatment. Preserve the current hook, narration, claim metadata, duration, word-count, and TTS contracts.

## Current architecture and effective inputs

### Creative Direction

`generate_creative_direction_step` reads the current prompt template from disk, gathers the video topic and description, duration configuration, visual style snapshot, and channel context, then calls the task-routed LLM with `CreativeDirectionOutput`. The runtime builder prepends the entire prompt template and appends:

- Topic and optional description/user creative notes.
- Manual duration and target, or an automatic-duration directive.
- Optional frozen visual-style identity and relevant presentation fields.
- Optional channel name, niche, and filtered settings.
- Previous direction and revision notes when revising.
- A structured-output instruction.

The runtime builder does not inject a second archetype-selection framework or educational-depth guidance. The prompt file itself currently contains the creative instructions. The template version is `creative-direction-v9`; `load_prompt_template` computes a content hash for the runtime ID (`cd-rules-<hash>`). See [`creative_direction.md`](../../../app/prompts/creative_direction.md#L5-L60) and [`creative_direction.py`](../../../app/steps/creative_direction.py#L43-L50), [`#L79-L167`](../../../app/steps/creative_direction.py#L79).

The structured result includes `format_archetype`, `storytelling_angle`, `central_thesis`, `tone`, `protagonist_config`, `creative_constraints`, optional `narrative_plan`, recommended and resolved duration, and rationale. `NarrativePlan` includes perspective, opening situation, information-revelation strategy, ordered progression, audience takeaway, and resolution payoff. `format_archetype` is a string, not a closed enum; `NarrativePlan` is optional. These are planning outputs, not a prescribed set of story stages. See [`schemas.py`](../../../app/schemas.py#L309-L365).

The Creative Direction instructions already state that user notes outrank adaptive defaults and channel description, and that a topic may call for a story, mystery, discovery, lively explanation, or another treatment. They ask the model to choose or blend archetypes, plan important reveals and payoffs, and recommend natural duration based on the actual material. This is a strong foundation for automatic treatment selection. See [`creative_direction.md`](../../../app/prompts/creative_direction.md#L5-L48).

### Script

`generate_script_step` loads `script.md`, resolves duration from manual settings or the approved Creative Direction, calculates the target word range using duration and voice speed, and builds a prompt from:

- The full Script template, topic, and optional description/user creative notes.
- Approved Creative Direction: archetype, angle, backstage thesis, tone, optional character notes and guardrails, and narrative strategy.
- Duration range and approximate target word range.
- Descriptive channel name, niche, and filtered settings.
- Prior script and revision note when revising.
- A structured-output instruction.

It calls the LLM with `ScriptOutput`. The runtime template version is `script-v7:<content-hash>`. See [`script.py`](../../../app/steps/script.py#L194-L215), [`#L632-L729`](../../../app/steps/script.py#L632), and [`#L767-L827`](../../../app/steps/script.py#L767).

`ScriptOutput` contains `title`, `hook`, `narration`, and optional `claims_to_verify`; it does not contain scene-by-scene visual, sound, or pacing fields. The pipeline expects a narration-first script, with the hook repeated verbatim at the start of the narration. The model receives the Pydantic field descriptions along with the schema. The narration description currently ends with “unfold as one connected story,” which is a needless constraint for a direct explanation. See [`script.py`](../../../app/steps/script.py#L169-L191).

The Script template says to respect the approved treatment, adapt to story/investigation/discovery/explanation, and choose what to foreground and reveal. It also requires plain spoken English, first-listen comprehension, a payoff, factual calibration, and TTS-safe narration. See [`script.md`](../../../app/prompts/script.md#L5-L38).

### Runtime validation and production contracts

The Script step checks hook consistency, target words and estimated duration, claims of certainty, repeated phrases, academic phrasing, production-note leakage, and narration formatting. Warnings are returned; objective technical failures can cause one targeted rewrite attempt. This is not a creative-quality validator or reference-copy checker. Do not turn reference matching into a new validation stage.

The existing production contracts worth preserving are:

- `ScriptOutput` remains structured with title, hook, narration, and factual claim metadata.
- Narration begins verbatim with the hook.
- Duration and word range continue to come from the current duration resolver and voice-speed calculation.
- Narration contains spoken words only, with no stage directions or markdown, and remains compatible with TTS.
- Creative Direction continues to resolve duration and provide planning data to Script.

These are handled by the schema and existing code paths, rather than requiring reference-specific output fields. See [`script.py`](../../../app/steps/script.py#L492-L629), [`#L778-L803`](../../../app/steps/script.py#L778), and [`#L830-L920`](../../../app/steps/script.py#L830).

## What the reference stories demonstrate

The report explicitly labels these as independently worded narration reconstructions, not verbatim scripts. Their value is in narrative behavior, not as a factual knowledge base.

| Reconstructed story | Creative behavior it demonstrates |
|---|---|
| **Every Time Someone Says Your Name, You Get $1** | Clear speculative rule; the protagonist’s disadvantage creates the problem; failed plans lead to an unexpected use of the rule; the ending returns to the premise. |
| **The Ocean Pulls Back** | Wonder and small warnings precede a danger reveal; a character’s unusual interest becomes useful; urgency produces consequential action and a communal payoff. |
| **The Stairs to Heaven** | Repeated clues change meaning after an identity reversal; withheld information is paid off through an earlier physical detail. |
| **Capture the Flag vs. Forest Things** | A simple game rule creates stakes; a character trait becomes a clue; the apparent victory exposes the real danger. |
| **Every Tuesday at Noon, the Floor Turns Into Lava** | A high-concept rule supports quick comic escalation; a newcomer’s mundane observation reframes the entire premise. |
| **The Stairs That Catch Thieves** | A concrete action leads into a factual explanation, then the explanation drives an ironic story payoff. |

This is useful breadth in premise and payoff, but it is not balanced coverage of the full product objective. Five examples lean on fictional or speculative narrative; one is an educational fable built around a real human-factors claim. None is a clean example of a concise direct explanation, a real historical story, or a mystery resolved by documented evidence. Treating all six as default templates could therefore bias direct explanations toward characters, dramatic reveals, or invented premises. The reference block should be described as a varied craft benchmark, and the approved treatment should remain authoritative.

## Assessment: creative freedom and current constraints

### What already supports the objective

1. **Treatment can adapt automatically.** Creative Direction reads topic, description, notes, duration, visual style, and channel context. The prompt explicitly asks it to choose or blend treatments that fit the subject. No objective selector is necessary.
2. **Archetypes are descriptive, not schema-enforced modes.** The schema uses a free-string `format_archetype`; the prompt says labels are flexible vocabulary, not templates. The category names overlap somewhat (`everyday_curiosity`, `scientific_discovery`, `cause_and_effect`, `mechanical_breakdown`, `explainer_myth_bust`), but this is not a hard restriction. Adding more labels would add taxonomy without adding expressive power.
3. **The narrative plan is already flexible.** It can describe opening, information order, key developments, and payoff. The prompt explicitly calls for connected events only when facts support them and permits a clear explanation as the best treatment.
4. **Script already receives the intended strategy.** It receives the angle, perspective, opening situation, reveal plan, progression and payoff, while retaining responsibility for wording and delivery. The prompt tells it to treat the plan as guidance.
5. **Backstage thesis and takeaway are correctly isolated.** Runtime labels say these should not become narrated conclusions. This helps avoid forced thesis restatements and does not block story or explanation.
6. **Technical output is flexible enough.** A single narration string can express dialogue, comedy, mystery, factual storytelling, a fable, or direct explanation without adding scene fields.

### Confirmed restrictions and likely contributors

| Evidence | Effect | Assessment |
|---|---|---|
| Script prompt: “Never invent events, dialogue, motives, statistics, experiments, or personal details for drama” ([`script.md`](../../../app/prompts/script.md#L20-L22)). | Read literally, this prohibits inventing the events and dialogue needed for an original fictional story. It also discourages an invented character who acts out a real scientific mechanism, even when the framing is openly fictional. | **Confirmed constraint; highest priority to correct.** Preserve it for factual claims and historical scenes, but scope it to factual treatments. |
| Creative Direction says “Do not invent a scene to make the topic feel dramatic” and says not to invent named individuals or unsupported biographical details ([`creative_direction.md`](../../../app/prompts/creative_direction.md#L32-L42), [`#L50-L57`](../../../app/prompts/creative_direction.md#L50)). | These statements are appropriate for evidence-led topics, but are unconditional. A topic or description requesting original fiction could be interpreted as prohibited. | **Confirmed conflict for fiction requests.** Add a factual-versus-fictional distinction without adding a mode or field. |
| `ScriptOutput.narration` schema description requires the narration to “unfold as one connected story” ([`script.py`](../../../app/steps/script.py#L181-L186)). | A direct explanation can be coherent without being a story. This wording may push even direct explainers into a narrative structure. | **Confirmed schema-prompt constraint.** Change only the description text; retain schema shape. |
| The Script prompt says “Use a factual scene” when it helps and says suspense/emotion should grow from “the real material” ([`script.md`](../../../app/prompts/script.md#L14-L21)). | This works for real stories but may anchor creative narration to documentary evidence even after Creative Direction has selected fiction. | **Potential contributor.** Qualify it by treatment rather than remove factual grounding. |
| Script says any hypothetical perspective must be clear enough not to be mistaken for a documented event, while the quality-check failure text says “Never vocalize … fictional disclaimers” ([`script.md`](../../../app/prompts/script.md#L20-L22); [`script.py`](../../../app/steps/script.py#L471-L478)). | Correctly prevents backstage instructions from leaking, but the guidance can be read as opposing the need to distinguish a factual explanation from fictional framing. | **Ambiguous instruction.** Clarify the boundary once: fictional events may be narrated immersively, while factual claims and any hybrid frame remain identifiable as such. Do not expose production notes in narration. |
| The prompt lists many archetype examples, several of which overlap ([`creative_direction.md`](../../../app/prompts/creative_direction.md#L12-L27)). | This can encourage classification effort or make the model select the nearest label. But it is a free string, and the prompt already says labels are flexible and blendable. | **Potential minor contributor, not a confirmed constraint.** Do not expand or turn it into an enum. A small trim could be optional, but is not necessary for reference integration. |
| `ScriptOutput` requires a hook and narration prefix consistency; duration and word bounds are calculated at runtime ([`script.py`](../../../app/steps/script.py#L169-L191), [`#L778-L803`](../../../app/steps/script.py#L778), [`#L530-L545`](../../../app/steps/script.py#L530)). | These constrain format and length, not the creative treatment. | **Production contracts; preserve.** |

### Overall conclusion

The architecture can support both educational explainers and entertainment-first storytelling, but current instructions do not fully allow original fiction. The root issue is not a lack of creative mode fields. It is that factual-story safeguards are written broadly enough to govern fictional treatments too. Fixing their scope is more important than adding reference examples. Once that distinction is clear, Script can use examples to improve execution while Creative Direction continues to choose the treatment from the topic and notes.

## Recommended integration

### Assign references to Script, not both stages

Use the reconstructed narrations in the existing Script template as examples of finished narration craft. They show how to make a premise legible, sequence information, create consequences, and resolve or reframe an opening question. Those are Script-level decisions.

Keep Creative Direction responsible for selecting the treatment and planning its information sequence. It should not need full scripts to perform this job. Adding the same examples there would duplicate prompt content, increase anchoring risk, and blur the distinction between planning and narration. Its existing flexible schema and adaptive instructions are adequate once fictional invention is explicitly permitted for fiction-led requests.

### Keep the reference mechanism static and small

The lowest-complexity implementation is a reference section in `app/prompts/script.md`, which is already loaded and hashed on every generation. This avoids a new file loader, runtime selector, database field, user control, or AI stage. The existing prompt-version hash naturally changes when examples are added.

The prior standalone request containing the six examples used 2,377 prompt tokens in total, with the examples making up most of that input. That is manageable, but it is a recurring input cost and a strong stylistic signal. A practical first version can include the six reconstructed examples as a clearly labeled, static benchmark with one short instruction that they illustrate different ways to engage and pay off attention—not required beats or plot templates. If subsequent evaluations show unwanted story-first bias on explainers, trim to a shorter, more balanced set rather than adding dynamic retrieval or mode logic.

Keep the reference block separate from the factual project context. Explicitly state in a single concise sentence that the examples demonstrate narrative craft and are not evidence about the current subject. This matters especially for the educational fable: its staircase claim must not be imported as scientific support for an unrelated topic.

### Scope factuality by the chosen treatment

Replace, rather than layer onto, the conflicting blanket instructions:

- For factual history, real people, and established events, do not invent events, dialogue, motives, statistics, or personal details. Keep uncertainty calibrated.
- For clearly fictional treatments, invent characters, events, dialogue, and consequences freely within the requested premise.
- For hybrids such as educational fables, allow fictional scenes and characters while keeping the real scientific or historical explanation accurate and making the distinction clear in the narration where needed.

Creative Direction should pass this boundary through its existing storytelling angle and creative constraints; do not add an `objective`, `mode`, `is_fiction`, or reference-selection field. Script should follow the approved treatment while keeping freedom over narration and delivery.

### Preserve broad treatment selection

Do not add archetypes. Continue to use the existing open-string `format_archetype` as a short description of the decision. The existing list can remain a vocabulary aid, but no category should determine treatment from topic type alone. The Script prompt should say the chosen treatment and subject outrank the reference examples. That permits:

- Entertainment-first original fiction when the topic or user notes request it.
- Mystery or historical storytelling when evidence supports a real sequence or unresolved question.
- Educational fables with a clear factual core and fictional frame.
- Comedy or discovery-led narration when that is the natural fit.
- Direct explanations when story characters or plot would add unnecessary machinery.

## Minimal implementation plan

### Necessary

1. **Revise the Creative Direction accuracy clauses** in `creative_direction.md` so the no-invention requirements apply to evidence-led history and real people, while fictional requests can use invented scenes and characters. Keep user notes as the source of creative intent and retain automatic subject-based treatment selection.
2. **Revise the Script factual-grounding section** in `script.md` to distinguish factual, fictional, and hybrid treatments. Keep scientific/historical claims accurate, but do not prohibit invented plot events when the chosen treatment is fiction.
3. **Add a compact reference section to `script.md`** containing the selected reconstructed narrations (or a deliberate short set from them), labeled as craft examples rather than factual sources. Keep the guidance short: learn from varied creative execution, do not reuse distinctive plots or wording, and follow the approved treatment.
4. **Adjust the `ScriptOutput.narration` field description** to require coherent narration appropriate to the chosen treatment, rather than requiring every output to “unfold as one connected story.” Keep all field names, types, hook-prefix behavior, claim metadata, and downstream contracts unchanged.
5. **Update focused tests** that currently require the absolute “Never invent…” instruction. Add cases for original fictional story permission, factual history remaining grounded, and an educational fable separating invented scenes from factual claims. Keep tests for schema shape, hook consistency, duration/word limits, TTS formatting, and backstage-note leakage.

### Optional after evaluation

- If references make direct explainers too story-heavy, shorten the static sample set to a smaller representative selection. Do not add reference retrieval or topic-to-example routing until a measured problem justifies it.
- If Creative Direction begins producing formulaic progression lists, simplify prose in its plan guidance. Do not add archetype labels or fixed beat schemas.
- A lightweight prompt review may check for repeated phrases or plot details against the static references, but avoid a new LLM validation stage or automated similarity gate unless real outputs show a concrete copying issue.

## Evidence and verification limits

- Current active context describes Creative Direction `creative-direction-v9` and Script `script-v7:<hash>` and says they automatically adapt to topic and notes ([`PROJECT_CONTEXT.md`](../../../PROJECT_CONTEXT.md#L13-L21)). Prompt files and implementations were inspected directly for this report.
- The analysis report says the narrations are independently worded reconstructions, and flags compilation gaps rather than inventing missing material. These examples are suitable as craft references but not as factual sources.
- Existing tests cover diverse factual genres, user-note precedence, thesis/takeaway backstage handling, hook/payoff checks, and production-instruction leakage. However, `test_prompt_template_supports_diverse_genres` currently asserts the blanket “Never invent events…” wording ([`test_phase2_script_correctness.py`](../../../tests/test_phase2_script_correctness.py#L185-L204)), so that test needs to change with the policy. The Creative Direction tests already assert adaptive treatment and flexible archetype guidance ([`test_character_selection_framework.py`](../../../tests/test_character_selection_framework.py#L99-L126)).
- No tests were run and no generation calls were made for this design audit. No application code, prompt, schema, configuration, database record, or project context file was changed. The only authorized write is this report.
