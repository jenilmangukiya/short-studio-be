# Narration-First Creative Architecture: Design Investigation

## Executive summary

The current pipeline asks Creative Direction (CD) to choose a treatment, plan the narrative, and choose duration before Script writes the narration. This gives Script a useful subject angle, progression, character guidance, constraints, and a concrete duration budget. It also creates a plausible creative limitation: the Script model is asked to realize an already articulated plan, so it may elaborate or summarize that plan rather than discover a more engaging concept while writing. The prompt calls the plan “guidance,” so this is a potential contributor, not a proven root cause.

CD is also a production contract. Its resolved duration is required by Script and Storyboard. Its character presence and constraints feed Video Bible, Storyboard, and image prompt composition. A pure “remove CD” change would break or weaken those consumers. A narration-first architecture must either preserve the existing CD data in another form or change several consumers and the duration workflow.

**Recommendation:** do not merge or reorder production stages yet. First run a reversible, non-persisted comparison on a small set of topics at the same manually fixed duration. Compare the current CD→Script path with a narration-first candidate that uses the existing references and returns a complete `ScriptOutput` plus production guidance that can be validated against the existing `CreativeDirectionOutput` schema. Blindly evaluate narrative quality, factual reliability, and whether the resulting guidance can drive the existing Video Bible and Storyboard builders. If the creative improvement is clear and repeatable, then design a persisted architecture change; do not infer from a single topic.

The experiment should separate two questions:

1. Does removing pre-script narrative planning improve the narration?
2. Can production guidance be recovered from or co-created with the finished narration without losing duration, character, and visual continuity contracts?

The first question is cheap to isolate. The second requires a structured candidate output and an in-memory downstream compatibility check. Neither requires a migration, new production stage, or saved experimental records.

## Current architecture and contracts

### Flow

The current eight-step pipeline is declared in `app/pipeline.py:17-26`:

```python
STEPS = [
    "creative_direction",
    "script",
    "video_bible",
    "storyboard",
    "images",
    "voiceover",
    "render",
    "subtitles",
]
```

`init_steps` creates these ordered `VideoStep` records (`app/pipeline.py:161-167`). Execution passes outputs from completed or approval-pending earlier steps to each handler (`app/pipeline.py:192-202`). Unless channel approval settings permit uninterrupted execution, each generated step can pause for approval; the pipeline refuses to advance past an `awaiting_approval` step (`app/pipeline.py:170-189, 271-290`). `approve_step` advances an approved output (`app/pipeline.py:293-301`). The normal channel default is read from `require_approval`, with `strict_approval` affecting `run_all` (`app/pipeline.py:271-279`).

### Creative Direction before Script

`generate_creative_direction_step` reads the video's topic, description, channel context, frozen visual style, and duration settings, loads the current CD prompt, and builds the request (`app/steps/creative_direction.py:198-240`). It calls the task-routed structured LLM with `CreativeDirectionOutput` (`app/steps/creative_direction.py:241-250`). The result is duration-clamped; manual duration overrides the model's recommendation, while automatic mode resolves to the recommendation (`app/steps/creative_direction.py:255-259`). It returns the structured CD data, warnings, and generation metadata (`app/steps/creative_direction.py:261-275`).

The current output schema includes archetype, angle, thesis, tone, protagonist configuration, creative constraints, optional narrative plan, recommended and resolved duration, and duration rationale (`app/schemas.py:341-366`). Its narrative plan includes perspective, opening situation, reveal strategy, ordered progression, audience takeaway, and payoff (`app/schemas.py:314-338`). This is a substantial pre-narration plan, even though prompt guidance treats the plan as adaptable.

### Script consumes CD and duration

`generate_script_step` reads the prior CD result (`app/steps/script.py:754-756`). It resolves duration, requiring an explicit current resolution for the standard pipeline, calculates a word range, and sends the CD data plus those ranges to the structured Script generation call (`app/steps/script.py:768-817`). The assembled Script prompt receives the archetype, angle, thesis, tone, character staging, factual/creative constraints, and narrative strategy (`app/steps/script.py:641-690`). The prompt's references are present in both creative prompts, but the script is still written after these decisions are available.

The duration resolver's precedence is manual video duration first, then current CD resolved/recommended duration; if the standard CD pipeline has no current result, it fails closed rather than silently using a stale recommendation (`app/steps/duration.py:32-91`). `VideoCreate` defaults to automatic mode and requires a target only in manual mode (`app/schemas.py:116-147`); the create route persists those values (`app/routers/videos.py:39-58`). Script converts the resolved duration into a target word range and includes both duration and word-count guidance in its prompt (`app/steps/script.py:776-800`).

### Production guidance after Script

The pipeline already places Video Bible after Script. Video Bible requires valid narration, then also consumes CD for archetype, angle, thesis, tone, human presence, character summary, and constraints (`app/steps/video_bible.py:153-175, 202-220`). Its prompt treats the script as locked ground truth and uses CD to help define entities and art direction (`app/steps/video_bible.py:44-70`). This ordering is an important clue: production preparation already happens after narration, but it is not a replacement for CD because CD currently precedes Script and supplies Script's creative plan and duration.

Storyboard requires script narration and then reads both CD and Video Bible (`app/steps/storyboard.py:2059-2075`). It receives the full narration verbatim, alongside CD's angle, thesis, tone, human presence, character archetype, and constraints (`app/steps/storyboard.py:1876-1902`). It also resolves canonical duration from the video/CD and requires it (`app/steps/storyboard.py:2161`). Strict validation requires scene narration and any beat narration to reproduce the authoritative script verbatim and in order (`app/steps/storyboard.py:627-712`).

Image prompt composition uses Video Bible entities and CD constraints/character presence to maintain visual continuity and enforce character restrictions (`app/steps/prompt_compose.py:546-575, 859-870`; image generation invokes composition at `app/steps/images.py:911`). Voiceover collects narration from the storyboard scenes and creates one continuous narration audio asset (`app/steps/voiceover.py:219-250, 387-410`). Subtitles align to that continuous narration. These later stages do not need a narrative outline, but they do depend on stable narration and production metadata.

## Narration-first alternatives

“Narration-first” can mean several different architectures; their tradeoffs differ.

### A. Script first, then derive CD from the finished narration

This changes order to Script → CD → Video Bible → Storyboard. Script would choose its own treatment while writing from topic, user notes, references, and a duration target. CD would then describe the resulting story and extract the metadata required downstream.

**Benefits**

- Removes the explicit pre-script narrative outline as an anchor.
- Lets premise, information order, character action, and payoff develop together in the narration.
- Gives post-script production planning the actual locked narration as its source, reducing divergence between a plan and the story ultimately written.
- Keeps the generation responsibilities separated: one step creates narration; the next derives production guidance.

**Costs and risks**

- Automatic duration is a circular dependency. Script currently needs CD's resolved duration to calculate its word budget before generation, while post-script CD cannot provide that recommendation until narration exists.
- A duration guessed before Script can make narration too short or long; deriving duration after Script can reveal mismatch only after generation and may require a rewrite or fail validation.
- CD currently makes narrative decisions, not just visual extraction. Asking it to reverse-engineer archetype, tone, protagonist, constraints, and narrative plan from finished narration may create redundant or contradictory summaries.
- A downstream CD step after Script preserves two LLM calls and may increase iteration cost, even if it reduces creative anchoring.
- The public pipeline sequence, approve/revise UI, duration resolver, and test fixtures currently assume CD precedes Script.

### B. Co-create concept, narration, and production guidance in one structured completion

One call would return narration plus fields compatible with the existing CD output. Concept and narration could be developed together; later steps would receive the same two logical outputs. This is closest to the proposal “develop the creative concept and complete narration together, then derive production guidance.”

**Benefits**

- Avoids a separate pre-script outline dictating the narration.
- The same completion can select treatment and write the narration, then provide production direction tied to what it wrote.
- Could reduce one LLM call compared with the current CD and Script calls.
- Can preserve downstream consumers if the response maps to the current `ScriptOutput` and `CreativeDirectionOutput` contracts.

**Costs and risks**

- The current structured outputs are separate schemas. A combined envelope, response parser, or equivalent persistence mapping is needed; that is a new coupling even if it introduces no database column.
- The model must make and use a duration decision while writing. In auto mode there is no existing word budget until a duration is chosen. A combined call can state duration and narration together, but the request cannot supply the existing duration-derived target word range in advance. The prompt/schema must avoid a conflict between the chosen duration and the generated length, or production code must reconcile it.
- A malformed combined response could invalidate both script and production guidance at once. Separate current stages isolate failures and revisions.
- Current approval can pause after CD, allowing a user to approve or revise the treatment before spending a Script call. A combined call moves that decision to a review of both outputs after both have been generated.
- Saving the split outputs to today's step records raises lifecycle questions: which step owns the combined call's metadata/version, how revisions affect the sibling output, and how approving one output affects the other.

### C. Keep CD before Script, but make its plan less prescriptive

This is the least disruptive option. CD remains responsible for duration and useful production constraints, but its narrative plan is treated as a brief creative signal rather than a beat-by-beat outline. Script receives the same existing output contract and can make the story work in its own voice.

This preserves all current interfaces and approval behavior, but it does not test a truly narration-first architecture. It is a useful control or fallback if the observed problem is excessive detail in `narrative_plan`, rather than the order of stages itself.

## Dependencies and compatibility assessment

| Consumer | Current CD dependency | What narration-first must preserve |
| --- | --- | --- |
| Script | Treatment, angle, thesis, tone, character config, constraints, narrative plan, and CD-resolved duration | A duration/word budget before writing, or an explicitly changed generation contract; optionally retain just accuracy and production constraints |
| Video Bible | Archetype, angle, thesis, tone, human presence, character summary, constraints; narration is required | Valid CD-compatible production description plus the exact locked narration |
| Storyboard | Script is authoritative; CD contributes treatment and character/constraint context; canonical duration is required | Same narration, canonical duration, character presence, and applicable creative constraints |
| Image generation | Video Bible entities plus CD constraints and character-presence restrictions | Stable identity/visual restrictions and correct presence state, even if extracted after narration |
| Voiceover | Ordered storyboard narration, not CD | Narration must stay locked and scene concatenation must remain exact |
| Render/subtitles | Storyboard scenes and continuous narration/timing artifacts | Preserve the current scene narration contract and downstream timing integrity |

The rendering and audio stages are largely narration/storyboard driven. The compatibility risk is concentrated in duration resolution, CD-derived human-presence/character policy, visual constraints, and revision/approval records—not in eliminating `narrative_plan` as an input to later audio stages.

## User duration and approval workflow

- Creation supports `duration_mode="auto"` by default or manual duration from 30 to 180 seconds (`app/schemas.py:116-147`).
- Manual duration is authoritative in the canonical resolver and is also set as CD's resolved duration (`app/steps/creative_direction.py:104-119, 255-259`; `app/steps/duration.py:40-65`). This makes manual-duration videos the cleanest way to isolate creative ordering in an experiment.
- In auto mode, CD currently chooses duration before Script. Script and Storyboard require that current resolved duration (`app/steps/script.py:776-800`; `app/steps/storyboard.py:2161`). If CD moves after Script, the experiment must hold duration fixed or explicitly test a new duration-selection contract.
- Default approval policy can pause each step. Today, a user may review CD before Script is generated; with a combined completion, review would occur after both narration and its production guidance are available. A strict staged approval flow cannot be preserved just by reordering records because the generation call itself would already have produced both outputs.
- Existing `run_all` behavior can run without intermediate pauses unless strict approval is enabled (`app/pipeline.py:271-290`). A new combined call would need a coherent mapping onto that behavior and safe retry/revision semantics.

## Smallest reversible experiment

Run a **shadow A/B experiment outside the persisted pipeline**. Do not create videos, update step rows, add a branch, or change prompts in the application.

### Test design

1. Select a small, varied set of topics: one factual human story, one mystery/uncertain case, one science/direct explanation, and one original-fiction prompt. Use user notes and channel context that are already available for each case.
2. Fix the same manual duration for both arms for each topic. This removes auto-duration and word-budget differences from the first creative comparison.
3. **Control:** capture the current CD output and current Script output, or regenerate the current two-prompt path only if a future experiment is explicitly authorized.
4. **Candidate:** make one standalone structured generation call that develops the concept and complete narration together. Return content mapped to the existing `ScriptOutput` and `CreativeDirectionOutput` fields in a temporary envelope; have the narration be the source of the returned production guidance. Do not persist the envelope or introduce it into application code.
5. Validate each nested output against the existing Pydantic models. Compute duration/word count using the current helpers. Check that the returned CD character policy and constraints are consistent with the narration.
6. Feed the candidate's existing-shape outputs through in-memory Video Bible and Storyboard prompt builders or deterministic fixtures. Do not call those models or generate assets. Confirm that character/entity grounding, canonical duration, and exact narration-to-scene preservation can still be satisfied.
7. Blind-review paired narrations against the same criteria: immediate comprehension, premise originality, progression, revealing details, payoff, natural spoken language, factual uncertainty, duration fit, and whether any ending is repetitive. Keep factual and fictional scoring separate. Prefer multiple evaluators and multiple topics; do not use one topic as the decision.
8. Record prompt/model settings, token counts, latency, parse/validation outcomes, and reviewer scores in a temporary experiment artifact, not production records. Compare total call count and cost as well as quality.

This experiment tests whether co-developing narration and concept improves creative quality and whether the resulting existing-shape metadata remains usable. It does **not** establish production behavior for automatic duration or approval. If it wins, a second design/experiment should test auto-duration and the revised user review point explicitly.

### Decision gates

- **Proceed only if** candidate narration quality improves across topics, not just one example; factual accuracy is not worse; and the existing schemas can represent candidate production guidance without invented values or contradictory character policy.
- **Do not merge stages** if the candidate needs a new prompt stage to reconstruct production guidance, extra rewrite calls to fit the duration, or a new schema that is substantially more complex than the current pair.
- **Retain separate outputs/review** if users depend on approving the treatment before narration. A combined generation is still possible, but its approval UX and revision semantics must be an explicit product decision.
- **Prefer keeping CD before Script** if user-approved duration or the pre-script review gate is more valuable than the measured narrative gain.

## Recommendation and minimal implementation path if the experiment succeeds

The current split is not automatically overcomplicated: CD owns decisions needed both by Script and by visual production. The measurable question is whether the full pre-script `narrative_plan` improves or constrains Script enough to justify changing order.

If shadow results are consistently positive, prefer the narrowest architecture that keeps current consumers intact:

1. Keep the current persisted field names, `CreativeDirectionOutput`, `ScriptOutput`, and downstream schemas initially.
2. Prototype co-generation in a single orchestration boundary that returns both existing-shaped results; split and validate them before exposing either output to the normal pipeline. Do not add a new user mode or selector.
3. Keep manual duration semantics unchanged. For auto duration, explicitly decide whether the combined generation chooses a duration and writes to it, or whether a later duration-only reconciliation is needed. Avoid silent defaults and stale CD fallback.
4. Keep a single user-visible review point for the combined creative result, unless product requirements require separate pre-script approval. Preserve revisions so a Script edit cannot silently desynchronize its production direction.
5. Leave Video Bible and Storyboard consuming the same CD fields and locked Script narration until compatibility evidence supports a narrower contract.
6. Only after those conditions are met should stage ordering, pipeline records, approval semantics, and revision invalidation be changed. Reordering alone is not sufficient because it does not resolve the auto-duration dependency.

If a combined call cannot reliably satisfy duration and schema constraints, keep the two-stage architecture and reduce the pre-script plan to what Script and downstream production demonstrably need. That is simpler and safer than adding a post-script CD stage solely to reconstruct a detailed plan.

## Verified findings vs. hypotheses

### Verified from current code

- CD runs before Script and chooses automatic duration; Script calculates its duration-derived word budget from the current CD output.
- Manual target duration takes precedence and can be used to control the first comparison.
- Video Bible requires narration and also consumes CD; Storyboard requires narration and CD-resolved duration, and validates exact narration preservation.
- Image prompt composition consumes CD-derived character policy and creative constraints.
- User approval can pause pipeline advancement after generated steps; the current CD review can happen before Script generation.
- Voiceover consumes storyboard narration as a continuous narration source; the later media path depends on the locked script through storyboard scenes.

### Hypotheses requiring experiment

- Pre-script progression and reveal-strategy fields may anchor Script to a summary-like or documentary-like sequence.
- Joint concept/narration generation may produce more original premises and more naturally motivated payoffs.
- Post-narration production guidance may be more consistent with the actual story than pre-script guidance.
- One combined structured generation may reduce cost and latency, but its larger response and coupled failure mode may offset those gains.
- Users may prefer reviewing a complete story before production planning, or may prefer the existing early treatment approval. The code confirms the gate exists; it does not establish user preference.

## Open questions

- Do users actively approve or revise Creative Direction before Script, and how often does that materially change the final story?
- How often are CD character presence, constraints, or narrative-plan fields needed downstream versus merely passed through?
- Can the current structured LLM client validate a temporary envelope containing both existing output models without brittle nested-schema behavior?
- What auto-duration agreement is acceptable if the model selects duration and narration in one response, given the current target word count calculation occurs before generation?
- How should combined-generation revision, retries, prompt-version metadata, and approval be attributed to the existing two step records?
- Can a compact, post-narration CD extraction reliably infer character presence and visual constraints from fiction, direct explanations, and hybrid stories without adding another paid model call?

## Source references

- `app/pipeline.py:17-28, 161-202, 261-301` — step order, output handoff, approval and advancement.
- `app/schemas.py:116-147, 314-366` — video duration input and CD output schema.
- `app/steps/creative_direction.py:44-54, 83-119, 198-275` — CD template resolution, runtime inputs, generation, duration resolution, and metadata.
- `app/steps/duration.py:32-91` — canonical duration precedence and fail-closed behavior.
- `app/steps/script.py:641-715, 748-817` — CD prompt integration, duration/word budget, and Script generation.
- `app/steps/video_bible.py:33-70, 153-220` — narration and CD inputs to production Bible.
- `app/steps/storyboard.py:627-712, 1872-1902, 2059-2075, 2131-2161` — authoritative narration, CD/VB context, and duration use.
- `app/steps/prompt_compose.py:546-575, 859-870`; `app/steps/images.py:911` — image prompt use of CD constraints and character presence.
- `app/steps/voiceover.py:219-250, 387-410` — continuous narration consumes storyboard scene narration.
- `PROJECT_CONTEXT.md`, “Story, duration, and visual planning” and “Continuous narration, rendering, and subtitles” — current high-level contracts.
