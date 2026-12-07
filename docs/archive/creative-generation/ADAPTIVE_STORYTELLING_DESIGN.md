# Adaptive Storytelling Design: Phase B Proposal

Date: 2026-12-04  
Status: Analysis and proposal only. No code, prompts, schemas, data, frontend, or downstream visual instructions were changed. No generation calls or tests were run.

## Executive summary

Shorts Studio does not need a Creative Objective selector, new user input, separate mode, or additional schema field to adapt its creative treatment. The existing request already gives Creative Direction a topic, optional description/creative notes, channel context, visual style, and duration configuration. The current Creative Direction schema and Script builder can represent an explanation, mystery, event narrative, character-centered account, or a blend.

The main limitation is not missing data or a rigid schema. It is the way existing data is used:

1. Creative Direction receives a long archetype menu and several overlapping planning fields. The output can spend tokens labeling or restating the subject instead of making a small number of strong decisions about what to foreground, what to reveal, what to leave out, and where the payoff belongs.
2. Script receives the selected archetype, angle, tone, opening, reveal strategy, ordered beats, constraints, thesis, takeaway, and payoff. The prompt asks it to follow the plan “where useful,” but does not make the angle and progression concrete controls for information selection, pacing, and payoff. This leaves room for a chronological, fact-by-fact retelling even when Creative Direction made a narrative choice.
3. The current Phase A prompt wording is already broadly adaptive and factual. Residual explanatory or documentary cadence is more likely to come from the planning structure and weak transfer of decisions than from a remaining mandatory education instruction. The old audit’s Eiffel Tower record was generated with earlier prompt versions, so it is historical evidence of the failure mode, not a test of the current Phase A prompts.

**Recommendation:** Keep the current schemas, fields, duration resolution, user inputs, and downstream contracts. Make focused replacements within the existing Creative Direction and Script prompts: reduce taxonomy emphasis; ask CD to make a few specific, evidence-grounded creative decisions; and tell Script how those decisions should shape what it includes and how it unfolds. Keep educational explanation available when the subject or notes call for it. Do not create new modes or require drama.

## Evidence scope and current architecture

This assessment uses the repository instructions and relevant project context, the current Phase A prompts/builders, the schemas and integration call sites, and the persisted Eiffel Tower, Mary Celeste, and hypnic jerk examples recorded in `docs/CREATIVE_GENERATION_AUDIT.md`. The stored generations in that audit use `creative-direction-v7` / `script-v5`; they predate Phase A’s current `creative-direction-v8` / `script-v6` templates. No new records were generated for this proposal.

### Input and handoff

- Video creation already supplies `topic`, optional `description`, style, and duration (`app/schemas.py:116-147`). The description is used as the user’s creative notes.
- Channel `name`, `niche`, and generic settings are available as contextual signals (`app/models.py:44-75`; builder inputs in `app/steps/creative_direction.py:79-98` and `app/steps/script.py:632-650`). Current Phase A prompts explicitly put user notes ahead of adaptive defaults and treat channel context as descriptive.
- Creative Direction outputs `format_archetype`, `storytelling_angle`, `central_thesis`, `tone`, protagonist/subject config, factual/creative constraints, narrative plan and recommended/resolved durations (`app/schemas.py:341-366`).
- Script reads CD output from the prior step and passes the angle, thesis, tone, staging, constraints, narrative perspective, opening, reveal strategy, progression, takeaway, and resolution into its assembled prompt (`app/steps/script.py:652-692`). It computes its duration and word range from the canonical resolved duration and voice speed (`app/steps/script.py:772-805`).
- Video Bible and Storyboard also consume the free-string archetype, angle, thesis, tone, subjects and constraints (`app/steps/video_bible.py:55-70`; `app/steps/storyboard.py:1889-1902`). These fields therefore have downstream users and should remain compatible in this minimal proposal.

## Are the schema and archetypes sufficient?

### Schema: sufficient, but the prompt uses too many fields as simultaneous assignments

The schema is flexible enough to carry adaptive decisions. In particular:

- `format_archetype` is a `str`, not a closed enum (`app/schemas.py:341-344`). The schema does not prevent a new or descriptive label.
- `storytelling_angle` can describe the actual creative approach without a dedicated objective field.
- `NarrativePlan` can represent a direct explanation as well as a suspenseful, investigative, or event-led progression (`app/schemas.py:314-338`). Its fields have defaults, and the overall plan is optional on `CreativeDirectionOutput`.
- `ScriptOutput` does not enforce a genre or narrative formula. Its narration is structured text consumed downstream, with existing hook, word budget, and TTS requirements.

So the architecture can produce adaptive behavior without additional fields. The question is whether the prompts ask the model to use this representational capacity decisively.

### Overlapping classifications and planning fields

| Existing fields/labels | Overlap | Minimal treatment |
|---|---|---|
| `format_archetype` and `narrative_perspective` | Both label how the piece is framed (for example, `mystery_investigation` plus `curious_investigator`). One says form, one says vantage, but they are easy to fill with near-synonyms. | Keep fields for compatibility; avoid treating labels as independent creative decisions. Let the archetype be a short descriptor and make the angle/perspective specific only when useful. |
| Archetype examples: `experiential_history`, `character_journey`, `narrative_story`, `historical_chronicle` | Several overlap around historical or event narratives. `mystery_investigation`, `scientific_discovery`, `everyday_curiosity`, `cause_and_effect`, and `direct_explanation` also mix genre, subject, and information structure. | Reduce or remove the long prompt taxonomy. Do not replace it with another closed list. The schema field can remain free text for existing consumers. |
| `opening_situation`, `information_revelation_strategy`, `story_progression` | The opening and the first progression beat can duplicate one another; a detailed sequence can repeat the reveal strategy. | Ask for the opening only when distinct, and make progression describe changes in understanding, evidence, action, or consequence rather than paraphrase the topic. |
| `central_thesis` and `audience_takeaway` | Both can become a summary or lesson. The current Eiffel and Mary Celeste outputs contain closely related central summaries and takeaways. | Retain for compatibility and backstage use. Treat takeaway as optional-in-practice when it adds nothing beyond the thesis; avoid reiterating either in narration. |
| Final progression stage and `resolution_payoff` | Both can prescribe the ending and duplicate the same resolution. | Let the progression describe the final turn if needed; keep payoff as a concise answer/remaining uncertainty, not a second ending. |

The archetype taxonomy is descriptive, not a schema constraint. Its size and mixed categories can nevertheless bias the model toward choosing a label before it has identified the interesting question. Since the field is passed downstream but not used for branching in Script, there is little value in maintaining a large controlled-feeling menu.

## Does Creative Direction make meaningful decisions?

**Yes, it can; the evidence shows both useful decisions and summary behavior.**

- In the persisted Eiffel Tower example, CD selected a story-led angle around the repeat attempt, set up the impossible offer, instructed the reveal of the disguise and pretext, delayed the second attempt’s outcome, and identified the reversal as the payoff. That is more than a topic summary. The plan also preserved uncertainty about the commonly retold story.
- In the Mary Celeste example, CD chose a clue-led investigation, moved from discovery to evidence to competing theories, and made the missing lifeboat the unresolved question. This is an appropriate treatment for an evidence-limited mystery.
- In the hypnic jerk example, a direct, explanatory path was appropriate because the description explicitly requested the mechanism, triggers, falling sensation, and reassurance.

At the same time, the required top-level thesis and broadly prescribed plan fields encourage a polished summary. A `story_progression` list can become a chronological outline: it says what happened at each stage but not necessarily which fact changes the viewer’s understanding, what question stays open, why a moment should be given time, or which background can be omitted. The current prompt asks those questions in some form, but distributes them across multiple instructions and fields.

**Finding:** CD has sufficient expressive capacity and can make meaningful decisions. The weakness is consistency and specificity: the prompt should elicit a small set of operative decisions rather than a complete taxonomy plus parallel summaries.

## Does Script adapt to Creative Direction?

Script receives almost all available CD choices. The assembler prints the archetype, angle, thesis, tone, internal notes, and each nonempty narrative-plan field (`app/steps/script.py:652-692`). It also supplies explicit user notes, duration and word range. The current rules say to develop interesting details, use curiosity and emotion where appropriate, support direct explanation, and use the plan where useful (`app/prompts/script.md:17-18`).

This is a viable interface, but it does not reliably turn CD’s choices into writing behavior:

- The format/archetype is named, but Script is not clearly asked to use it to choose which facts belong, which background to compress, or what kind of pacing best fits the subject.
- The plan arrives as a list of labeled fields, including thesis and takeaway. Even though these are labeled backstage, they can make the output feel like it must cover a summary, several stages, and a conclusion.
- “Follow the narrative plan where useful” gives Script permission to ignore or flatten its most useful decisions. Conversely, a detailed list can invite beat-by-beat transcription if treated as a checklist. The prompt warns against checklist behavior, but does not state the positive alternative clearly enough.
- Script’s final instructions primarily demand a schema-compliant answer within the budget. The existing validation is stronger on objective constraints than on whether the chosen framing, reveal order, or payoff survived into the narration (`app/steps/script.py:832-849`). No additional validation stage is warranted for this proposal.

The Eiffel example is a strong historical illustration: CD chose delayed revelation and a failed second attempt, but the stored narration gave successive factual setup and repeated “Once more” before ending with two closure statements. Since that record used earlier prompts, it does not establish a defect in current v8/v6 output. It does show why the handoff needs to describe how the selected framing changes narration, not merely list the framing and plan.

## Remaining sources of documentary-style uniformity

### Confirmed current signals

1. **The plan’s shape favors an outline.** `NarrativePlan.story_progression` is described as “Ordered storytelling progression stages from setup to payoff” (`app/schemas.py:327-330`), and the prompt asks for several fields in a numbered list (`app/prompts/creative_direction.md:29-38`). This is useful structure, but it can lead to a sequence of explained beats even when a scene, contrast, or one revealing fact would work better.
2. **Explanatory summaries remain prominent.** `central_thesis` is required at the top level (`app/schemas.py:345-346`), and the prompt asks for both thesis and audience takeaway. Script sees both (`app/steps/script.py:656,689-690`). They are now correctly labeled backstage, but their duplication can still cue summary-shaped planning.
3. **Story is described as the default organizing unit.** The CD role says a treatment may be an educational explanation, story, mystery, entertainment, or blend, and the schema calls the plan a “detailed narrative storytelling plan.” Current wording is not a mandatory educational frame, but a richer choice of explanatory structures could prevent every topic from being forced into staged chronology.
4. **Script’s story instruction is general rather than decision-linked.** It recommends development and curiosity but leaves selection and pacing implicit (`app/prompts/script.md:17-18`).

### Not a direct source of narration style

- Current Creative Direction v8 does **not** inject “educational depth” or duration-category examples; Phase A removed them. Current CD/Script templates explicitly support explanatory and narrative treatments and give user notes priority.
- Factual accuracy and uncertainty rules are necessary production safeguards. Mary Celeste’s incomplete evidence naturally produces cautious narration; this is not itself an educational bias.
- Duration calculation and word budgets can make dense writing more likely when a story is compressed, but the Eiffel example had roughly 95 seconds. Duration is a constraint to preserve and tune to the material, not the primary identified architectural cause.
- Video Bible’s explanatory-concept section and Storyboard’s documentary/educational role (`app/prompts/video_bible.md:45-48`; `app/prompts/storyboard.md:5`) can shape visuals. They run after Script and preserve locked narration, so they do not explain the text itself. They are out of scope and should remain unchanged here.
- Plain language, immediate comprehension, hook clarity, and TTS rules do not require a documentary structure. Keep them.

## Proposed minimal Phase B solution

The smallest meaningful change is a coordinated refinement of the **existing two prompt files**, with no new schema or application flow.

### 1. Reduce classification overhead in Creative Direction

- Keep `format_archetype` in the schema for persisted compatibility and downstream readers, but remove the long category menu or present it only as a few nonbinding examples. Do not create a new enum or a parallel objective field.
- Ask CD to decide, from topic + description + channel context: what is the most compelling supported question or feature; what treatment best serves it; which details or actions make that treatment work; what order reveals them; and what should be omitted or kept brief.
- Treat angle, opening, reveal strategy, progression and payoff as complementary only when each adds a distinct decision. If the subject is best served by a direct explanation, let the plan be concise and avoid invented conflict or unnecessary stages.
- Keep factual uncertainty, supported-character guidance, visual production constraints and natural duration recommendation intact.

### 2. Make the Script handoff operational

Replace generic exhortations with one compact instruction that maps CD choices into narration:

- Use the angle and opening to establish the right question or event immediately.
- Select only the facts and background needed for the chosen treatment.
- Make each reveal add information, change the stakes/interpretation, or answer part of the question; give the most revealing moment room to land.
- Use a connected action-and-consequence progression when the facts offer one; for explanatory subjects, build from the listener’s question to a clear mechanism or answer without pretending there is a drama.
- Carry through the planned payoff once, then stop; thesis/takeaway stay internal, and factual uncertainty remains explicit.

This is not a new script mode. It is a clearer mapping from fields already passed to the script model. User notes remain higher priority than adaptive defaults and descriptive channel context.

### 3. Remove repetition, not safeguards

Keep one source instruction for each of these responsibilities: accurate claims and uncertainty; human-character evidence boundaries; hook and first-listen clarity; length/TTS; ending payoff. Avoid restating these once in the template and again in runtime builder. Preserve the existing schema and runtime insertion of user notes, CD context, duration, and word range.

### 4. Test the interface without a generation call

Update focused tests to verify assembled prompts, not just template fragments:

- Creative notes take priority over neutral or education-coded channel niche text.
- CD asks for a specific treatment and meaningful reveal choices without requiring an archetype formula or multiple stages.
- Script receives and uses angle, reveal/progression, factual constraints, and payoff as guidance; thesis and takeaway remain backstage.
- A direct explanatory path and a connected narrative path both remain possible from the same schema.
- Manual/auto duration and word-count calculations, hook consistency, factual uncertainty constraints, TTS text rules, and downstream narration identity remain unchanged.

These tests cannot prove that every generated script is compelling. They can protect the handoff behavior and production contracts without a new paid validator or additional AI call.

## What should remain unchanged

- No Creative Objective selector, separate mode, new request field, migration, or new pipeline stage.
- No schema changes in this minimal solution. Keep free-string `format_archetype`, current duration fields, claims metadata and narrative-plan fields so stored outputs and downstream readers remain compatible.
- No change to manual/automatic duration precedence, clamping, word budget formula, ScriptOutput shape, verbatim hook-at-start requirement, plain-text/TTS requirements, or factual caveats.
- No frontend copy changes and no Video Bible/Storyboard prompt changes in this Phase B approach.
- No change to rendering, voiceover, subtitles, or the downstream requirement that narration remain authoritative and verbatim.

## Prioritization and conclusion

**Priority 1:** Improve CD decision quality and simplify the archetype taxonomy within the current prompt. This reduces label-first planning and encourages a selected creative treatment grounded in the actual material.

**Priority 2:** Improve Script’s use of the existing plan by connecting the selected angle and reveal sequence to fact selection, pacing, and one clear payoff. This targets the gap observed in the Eiffel record.

**Priority 3:** Add assembled-prompt regression assertions for adaptive flexibility and preserved contracts. Keep them local and deterministic; do not add an AI quality gate.

The current architecture can support the requested adaptive behavior. The smallest effective solution is to simplify the prompts and strengthen the CD-to-Script handoff. A new objective field or selector would add product and persistence complexity without resolving the demonstrated problem: the system already receives creative notes and already generates detailed narrative plans, but it does not consistently convert those plans into the Script’s choice and pacing of information.
