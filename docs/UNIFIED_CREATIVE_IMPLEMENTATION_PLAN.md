# Unified Creative Generation: Implementation Feasibility Plan

## Executive summary

The unified response shape is compatible with the current production consumers. Four in-memory fixtures based on the successful experiment narrations passed both existing creative output schemas, the Video Bible prompt builder and character-presence validator, the Storyboard prompt builder, exact narration preservation validation, and entity-continuity checks. The existing duration resolver also preserved manual duration precedence in the fixtures. No Video Bible, Storyboard, image, voiceover, render, or subtitle schema needs to change.

Automatic duration is the main behavior that the four experiments did not test: each had a supplied target duration. The backend already has a deterministic spoken-duration estimator in `app/steps/script.py`; the simplest unified approach is to generate the complete narration without an auto-mode duration budget, estimate its natural spoken length afterward, then set Creative Direction's existing recommended and resolved duration fields from that result. Manual mode remains authoritative. An automatic narration whose estimate exceeds the supported 30–180 second range should fail validation or be shortened in the same generation attempt, never be assigned a misleading clamped duration.

For production, use one canonical **Creative** stage and one approval of a complete package containing the existing `ScriptOutput` and `CreativeDirectionOutput` payloads. Store the package and one generation metadata block on that stage's existing JSON output. Adapt the pipeline handoff to expose the two established nested payload shapes to downstream handlers. This avoids a second LLM call, preserves all downstream contracts, makes revisions and rollback atomic, and gives one job a clear owner. Existing videos already have persisted `creative_direction` and `script` rows, so retain a narrow compatibility reader/runner for those existing records while routing all new generation and future revisions through one unified generation service. Do not maintain two prompt implementations.

The user's reported ~51% total-token reduction is not independently remeasured here. The four experiments were not persisted as four local JSON artifacts; the in-memory checks below use the four successful narration outputs and the production-relevant Creative Direction values from the conversation, in deterministic fixtures. This validates the integration boundary, not every field in the original experimental responses.

## Scope and evidence

Read `AGENTS.md`, the current `PROJECT_CONTEXT.md`, and `docs/NARRATION_FIRST_CREATIVE_DESIGN.md`. No API calls, database access or writes, asset generation, migrations, application implementation, or Git commands were used. The only filesystem change in this investigation is this report.

The current code declares an eight-step pipeline beginning with `creative_direction` then `script` (`app/pipeline.py:17-28`). `init_steps` persists that ordered step list (`app/pipeline.py:161-167`), and execution supplies completed or approval-pending output by step name (`app/pipeline.py:192-202`). The current schemas are already sufficient for the creative package: `CreativeDirectionOutput` holds treatment, angle, tone, character presence, constraints, and resolved duration (`app/schemas.py:341-366`); `ScriptOutput` holds title, hook, authoritative narration, and factual claims (`app/steps/script.py:165-186`). A wrapper can compose those models without changing either model's fields or types.

### Four-output in-memory compatibility check

The fixtures used the complete narration texts for:

| Experiment | Narration tokens¹ | Existing estimate | Manual target | Creative treatment / presence |
| --- | ---: | ---: | ---: | --- |
| The Town Where Everyone Gets a Letter From Tomorrow | 269 | 106.7 s | 115 s | `narrative_story`, `single` |
| Why Flies Are So Difficult to Catch | 138 | 55.1 s | 60 s | `scientific_discovery`, `contextual` |
| The Elevator With a Floor That Doesn't Exist | 215 | 86.3 s | 85 s | `mystery_investigation`, `single` |
| What Would Happen If the Moon Disappeared? | 243 | 99.0 s | 105 s | `cause_and_effect`, `contextual` |

¹ The counts shown here use whitespace splitting for a readable comparison; the application's duration helper tokenizes narration differently.

For each fixture, `ScriptOutput` and `CreativeDirectionOutput` validated, with the experimental title, hook, narration, archetype, angle, tone, protagonist configuration, and manual duration populated. The existing resolver returned the requested manual duration. `build_video_bible_prompt` and `build_storyboard_prompt` both included the narration and creative direction. `validate_video_bible` raised no character or environment warnings with deterministic matching fixtures, `validate_storyboard_narrative_and_beats` accepted an exact full-narration scene/beat, and `validate_connected_storyboard` reported no broken character/environment references. The checks ran locally in memory via `.venv/bin/python`; no database session or production model was opened.

The successful experiments all supplied manual targets (60, 85, 105, or 115 seconds). Their validation is evidence for manual mode and downstream shape compatibility, not for auto duration. The estimates differ from the requested targets by -8.3, -4.9, +1.3, and -6.0 seconds respectively; that is expected for an approximate target and does not indicate narration corruption.

## Verified current contracts

### Duration

- `VideoCreate` defaults to `duration_mode="auto"`; manual targets are constrained to 30–180 seconds (`app/schemas.py:116-147`). Video creation persists the mode and only persists `target_duration` for manual mode (`app/routers/videos.py:39-58`).
- `resolve_video_target_duration` checks manual duration first, then current Creative Direction's resolved or recommended duration, and fails closed where downstream requires a resolved value (`app/steps/duration.py:32-95`). It intentionally does not read stale historical step outputs.
- Script currently uses this resolved duration to set its word-count range before generation (`app/steps/script.py:768-800`). In unified auto mode this order cannot be preserved: the final narration does not exist until after the single creative generation call.
- `estimate_spoken_duration_seconds` estimates length using configured speaking rate, syllable density, sentence pauses, and voice speed (`app/steps/script.py:334-350`). Script metadata records its estimate and target word range (`app/steps/script.py:919-942`).
- Storyboard requires canonical resolved duration (`app/steps/storyboard.py:2161`); it also uses that duration for its timing guidance. Manual precedence therefore must remain in the shared resolver.

### Downstream production

- Video Bible requires the nested `prev["script"]["script"]` narration, accepts Creative Direction as optional for legacy runs, and sends both to its prompt builder (`app/steps/video_bible.py:164-175, 200-220`). Its prompt uses the locked narration plus Creative Direction's archetype, angle, thesis, tone, human presence, summary, and constraints (`app/steps/video_bible.py:33-70`). `validate_video_bible` warns when `single`/`ensemble` has no characters or `none` has characters (`app/steps/video_bible.py:122-140`).
- Storyboard reads the same nested Script output plus Creative Direction and Video Bible by their current step names (`app/steps/storyboard.py:2059-2075`). Its prompt includes narration verbatim and uses the creative treatment and constraints (`app/steps/storyboard.py:1863-1902`). The validator requires scene narration to reconstruct the authoritative script exactly and beat narration, when provided, to reconstruct the same text (`app/steps/storyboard.py:625-712`).
- `validate_connected_storyboard` checks character, environment, object, and concept bindings against the Video Bible and checks character use against Creative Direction (`app/steps/storyboard_validation.py:14-85` and following entity checks).
- Image prompt composition continues to rely on Video Bible entities and Creative Direction constraints/presence (`app/steps/prompt_compose.py:546-575, 859-870`; called from `app/steps/images.py:911`).
- Voiceover concatenates scene narration in order and validates/uses it as one continuous narration source (`app/steps/voiceover.py:237-253, 382-400`). Render and subtitles depend on that same scene-aligned continuous narration. Do not regenerate, paraphrase, or normalize the canonical display narration during the adapter handoff.

These contracts are satisfied by the existing output schemas. The combined generation must populate the same required `ScriptOutput` and `CreativeDirectionOutput` fields and the integration layer must continue to hand them to downstream handlers in their expected nested shapes.

## Recommended architecture

### One canonical creative package

Add one logical `creative` pipeline step for newly created videos. Its output is a single JSON artifact with:

```json
{
  "script": { "...": "existing ScriptOutput fields and types" },
  "creative_direction": { "...": "existing CreativeDirectionOutput fields and types" },
  "warnings": [],
  "meta": { "...": "one generation's provider/model/prompt/token/latency metadata" }
}
```

This is a persistence envelope, not a new user-facing mode or a replacement schema. Validate each nested object against the existing Pydantic model before saving. Creative Direction's concept, treatment, constraints, and presence should be consistent with the finished narration; the narration remains authoritative. Do not store duplicate generation metadata in both nested objects. Keep prompt version, provider, model, reasoning effort, attempt count, token usage, latency, and duration diagnostics once in the package metadata.

Use one adapter at the pipeline boundary to make the composite artifact available as:

```python
prev["script"] = {"script": package["script"], "meta": package["meta"], ...}
prev["creative_direction"] = {
    "creative_direction": package["creative_direction"],
    "meta": package["meta"],
    ...,
}
```

The adapter should feed existing handlers; it should not rewrite or reformat narration. Video Bible, Storyboard, images, voiceover, render, and subtitle behavior remains unchanged. Keep adapter tests at the `prev` handoff boundary so future downstream code can migrate independently if desired.

### One review and approval

Show the narration and its matching creative direction together in one Creative review panel. Approval advances directly to Video Bible. Preserve the current channel approval policy (including `require_approval`, `strict_approval`, and run-all behavior); consolidate only the creative pair's approval point. The user should not be asked to approve a creative plan before the narration exists, nor should the generated pair be split into two independently approvable revisions.

This follows the existing lifecycle: generated outputs can be marked `awaiting_approval`, and `claim_next_step` blocks further execution while any step awaits approval (`app/pipeline.py:170-189, 271-290`). The review should expose the duration decision and its basis, plus factual uncertainty/claims already present in ScriptOutput, without changing those underlying schemas.

### Automatic and manual duration

Keep the existing user inputs and manual precedence:

1. **Manual:** use `video.target_duration` exactly as the canonical target. Supply it to the generation prompt as pacing guidance. The returned Creative Direction `resolved_target_duration` is set to the manual value, regardless of the estimate. Keep the current duration word-range check/tolerance where applicable.
2. **Automatic:** do not invent an input target or silently default to 60 seconds. Generate the natural-length narration, run the existing `estimate_spoken_duration_seconds(narration, voice_speed=channel_voice_speed)`, and use that result to populate the existing `recommended_duration_seconds` and `resolved_target_duration` fields. Round to the project's chosen display precision consistently (for example, nearest whole second), then enforce the existing 30–180 second bounds.
3. If the estimate falls outside the supported duration bounds, do not clamp the target while leaving a much longer narration. Return a validation failure with a useful reason, or use a deterministic shortening strategy only if one can preserve hook/narration integrity without another LLM call. Prefer fail-closed behavior for the first implementation. The 30-second minimum may be kept as a minimum *target* for shorter scripts; it must be labeled as a floor, not a claim that the narration takes 30 seconds.
4. Store the computed estimate and final resolved duration in generation metadata and the existing CD fields. Recompute after any accepted narration edit. A narration edit must not leave an old auto-duration authoritative.

This makes auto duration a measurement of the completed narration, not an AI-selected category. It is simple and deterministic, uses existing code, and does not add a call. Its tradeoff is that an automatic script can be too long before its duration is known; the validator must therefore accept natural lengths up to the product bound or reject an over-limit result rather than pretending it fits.

The existing duration resolver should be changed narrowly to recognize the `creative` package's nested CD data and preserve manual-first precedence. It must continue to fail closed when the current creative output is missing or stale. Do not infer duration from old Creative Direction rows after a rerun or rollback.

## Lifecycle analysis and rules

### Revisions and regeneration

Today, `rerun_step` archives the target output, resets that step, and marks later completed steps stale (`app/pipeline.py:350-406`). Inline edits preserve revisions and selectively invalidate dependent outputs (`app/pipeline.py:656-725` and following). Under one creative step, a regeneration is one job and one revision containing both Script and Creative Direction. A narration-only user edit should either recompute duration and verify the existing direction remains consistent, or be represented as a package edit with an explicit warning/approval; it must not silently pair a new narration with stale angle, constraints, character policy, or duration.

Any creative content change invalidates Video Bible, Storyboard, images, voiceover, render, and subtitles. This is the existing dependency chain: all of those artifacts ultimately depend on the narration or its creative/character guidance. Keep any existing selective storyboard/audio optimizations for later steps; they do not apply when the canonical narration changes.

### Rollback

`rollback_step` currently restores a revision on one `VideoStep` and invalidates its downstream steps (`app/pipeline.py:912-930, 1004-1050`). A single package makes rollback naturally atomic: restoring one revision restores the matching narration and direction together. Keep the publication lock, active-job refusal, revision numbering, and downstream stale marking. Do not expose separate Script and Creative Direction histories for the new canonical step.

### Job ownership, retries, and concurrency

One `creative` step owns one queue job. `claim_next_job` assigns a lease token/fencing token (`app/queue/engine.py:102-145`); `complete_job` applies output and records its revision under the same owning step (`app/queue/engine.py:174-339`). The unified operation must return the entire validated package as one result and commit it atomically through this normal worker path. Avoid sub-jobs or writing sibling step records from inside the generation handler. Preserve lease checks, stale/superseded job checks, cancellation, retries, and current queue authorization.

The new stage should be included in worker handler registration, queue allowlists, API step validation, pipeline ordering, `run_all`, step-status rendering, and tests. Existing ownership checks (`get_owned_video` at video endpoints and channel ownership on creation) remain the authorization boundary; the unified handler must not bypass REST/API and QueueWorker flows.

### Metadata

Use one `meta` object for one LLM response. Record at least the prompt version/hash, provider/model/reasoning effort, token accounting, latency, attempts, validation result, manual/auto mode, user target when present, estimated narration duration, final resolved duration, and generation identifier. Do not duplicate or sum metadata into two faux calls. Existing generic output metadata is JSON and no new DB column is needed (`app/models.py:77-130`). Include enough immutable source/version data to reproduce which request created the package. User edits and rollbacks should retain generation provenance while adding normal revision audit entries; edited payloads must not be presented as a fresh model generation.

### Existing persisted videos

The persisted workflow is per-video `VideoStep` rows with name/position/status/output and per-step revision rows (`app/models.py:77-112`). Existing videos therefore continue to have `creative_direction` and `script` rows even after new videos use one `creative` row. Do not rewrite existing records during deployment and do not add a migration solely to convert them.

Use one narrow compatibility reader that:

- Reads the new `creative` package and exposes the two expected downstream projections.
- Reads existing `creative_direction` plus `script` rows for already-created videos.
- Allows in-flight legacy jobs created before deployment to finish through their existing stored step names and handler behavior.
- Routes any future creative regeneration for an existing video through the unified generator and publishes a matched pair atomically, or explicitly defers conversion of that video's creative pair until a user-requested migration. Do not permit one half of the old pair to be regenerated while leaving the other half authoritative.

The first implementation decision must choose between the latter two safe policies. Prefer an app-level, locked conversion to a single package only if it can preserve old revisions and active queue state without destructive rewriting. Otherwise, retain legacy *read/finish* support and require a new video for unified regeneration until a deliberate conversion tool is designed. This bounded compatibility is safer than keeping the old prompts as a parallel path indefinitely.

## Frontend and backend impact

### Backend files likely affected

| File | Change area |
| --- | --- |
| `app/pipeline.py` | Canonical step list/initialization, output adapter for current `prev` keys, approval advancement, rerun/rollback order and old-record compatibility. |
| `app/steps/creative.py` (new) or a renamed unified handler | One structured call; nested validation; natural-duration resolution; output/meta envelope. Prefer one clearly named handler rather than a new orchestration subsystem. |
| `app/steps/creative_direction.py`, `app/steps/script.py` | Remove them from new-step generation path once unified service owns the call; retain only narrowly necessary legacy handlers until old jobs drain. Reuse schema/pure helpers rather than duplicating validation logic. |
| `app/steps/duration.py` | Resolve manual-first duration from the new package; fail closed on missing/stale auto output. |
| `app/queue/engine.py` and worker handler registration (`app/queue/worker.py` / registry, verify exact registration during implementation) | Register one job owner and ensure full-package atomic completion/revisions/retry behavior; preserve leases and fencing. |
| `app/routers/videos.py` | Allow new step name for approve/rerun/history/rollback/edit routes; keep ownership checks and route compatibility for persisted legacy step names. |
| `app/schemas.py` | Only if adding an internal `CreativeOutput` envelope model is useful. Do not change the existing Script or Creative Direction field names/types. A plain typed wrapper is preferable to a new DB model. |
| `app/steps/video_bible.py`, `app/steps/storyboard.py` | Ideally no behavioral change. Add/adjust tests around the adapter supplying the same nested inputs. |
| `app/steps/images.py`, `app/steps/prompt_compose.py`, `app/steps/voiceover.py` | No intended production changes; test preserved entity restrictions and narration identity through the adapter. |

Worker registration and schema registry filenames should be confirmed at implementation time; this audit did not assume a particular registry beyond `app/queue/engine.py`'s handler execution contract.

### Frontend sibling project (read-only inspection)

The frontend is at `../Short-studio-frontend`, outside this backend workspace. Changes would be needed in:

| File | Change area |
| --- | --- |
| `src/lib/types.ts` | Add the canonical `creative` step and composite output types while continuing to decode old `creative_direction`/`script` records. |
| `src/app/videos/[id]/page.tsx` | Resolve duration from the Creative package; select the unified review step; handle approve/rerun/edit on one owner. |
| `src/components/StepDetailPanel.tsx` | Replace separate Creative Direction and Script review panels with one package review/editor; keep other step panels unchanged. |
| `src/lib/api.ts` | Existing generic approve/rerun/edit API calls can likely remain; update types and any step-name unions. |
| `src/app/channels/[id]/page.tsx` | No new inputs are needed. The existing auto/manual duration selector remains. Consider correcting the stale placeholder “40 seconds” only if prompt behavior changes; it is not required for stage merging. |

The frontend repository was inspected read-only. Do not modify it as part of a backend-only phase unless it is separately writable and included in implementation scope.

## Risks and mitigations

| Risk | Mitigation |
| --- | --- |
| Script and CD are coupled: one invalid nested result rejects the whole package. | Validate both schemas before persistence; keep structured retry handling bounded by the existing job retry policy; never persist a partial package. |
| Auto duration is unknown at prompt time. | Estimate from final narration using the existing helper; validate 30–180 second bounds; keep manual mode unchanged; report the resolved duration basis to users. |
| A manual target and narration estimate differ. | Treat manual target as the user's pacing target, not a measured runtime; retain existing script quality tolerance and show the estimate separately. |
| Metadata or histories could become split across two former rows. | New package has one job owner and one atomic revision. Old pair compatibility is read-only or uses a deliberate atomic conversion. |
| A one-step UI edit changes narration but not visual guidance. | Make review package-aware; recompute duration, validate hook consistency and schema, and invalidate every downstream artifact on narration changes. |
| Race with an in-flight legacy job during deployment. | Preserve old handlers for existing named jobs; do not rewrite step rows at deploy; use existing lease/fencing and publication locks. |
| New step name is rejected by API/UI allowlists. | Update backend and frontend name registries together and test create, approve, rerun, history, rollback, and run-all routes. |
| Visual continuity degrades if Creative Direction is too thin. | Keep the existing presence, character summary, constraints, and style guidance in `CreativeDirectionOutput`; test character and entity bindings through the existing validators. |
| Narration is accidentally altered in projection or manual editing. | Treat Script narration as canonical; preserve exact text in Video Bible/Storyboard prompts and pass existing exact-slice validation before voiceover. |
| The reported token reduction does not reproduce in production. | Record one package call's metadata and compare end-to-end input/output/reasoning tokens against the historical two-call baseline on representative topics. The reported ~51% is user-provided evidence, not independently verified here. |

## Phased implementation plan

### Phase 0 — Establish compatibility and baseline

1. Save the four successful outputs as non-production test fixtures, preserving exact narration and response values. The current workspace has no four-topic fixture bundle, so obtain them from the original experiment records/conversation before coding rather than reconstructing full prompt responses from this report.
2. Add deterministic tests that validate both existing output models; run the actual Video Bible/Storyboard prompt builders, duration resolver, character-presence validator, connected-storyboard validator, and exact narration-slice validator.
3. Record output metadata and the two-stage token baseline. Keep this phase free of paid calls and production writes.

### Phase 1 — Implement one service and contract adapter

1. Implement one `creative` handler with one structured API call returning nested `ScriptOutput` and `CreativeDirectionOutput` values.
2. Resolve manual duration exactly; in auto mode estimate duration only after narration exists, populate existing duration fields, and fail closed on over-bound narration.
3. Validate the entire package and hook/narration agreement before publishing. Store one metadata object and one package revision through the existing QueueWorker completion path.
4. Add one adapter from `creative` output to the established `prev["script"]` and `prev["creative_direction"]` shapes. Keep downstream handlers and production schemas unchanged.

### Phase 2 — Persisted workflow and one review

1. Use one `creative` step for newly created videos and make it the first step in the pipeline; it advances to Video Bible after approval according to existing channel approval settings.
2. Update frontend and backend step registries so the full package is reviewed, edited, approved, rerun, and rolled back as one coherent creative artifact.
3. Ensure content edits invalidate all dependent stages and invalidate/recompute auto duration when narration changes.
4. Preserve current active legacy jobs and legacy stored records; establish a clear atomic regeneration policy for old videos before exposing rerun controls.

### Phase 3 — Remove redundant generation path and verify lifecycle

1. Once all legacy jobs have drained and compatibility coverage is adequate, remove old two-stage prompt-generation entry points from the new workflow. Keep only the minimal legacy output reader required for persisted videos.
2. Test concurrent reruns, superseded leases, job retries, approval blocking, revision snapshots, rollback, user edits, downstream invalidation, auto/manual duration, and all downstream production handoffs.
3. Verify voiceover narration remains the exact ordered storyboard narration and that render/subtitle timing is unchanged.
4. Compare representative unified token usage with the historical baseline and close the compatibility path only when no old in-flight step depends on it.

## Decisions to settle before implementation

1. For an auto-mode narration shorter than 30 seconds, should the resolved *target* be 30 seconds (with the actual estimate displayed), or should the supported minimum be lowered? Current API and schema bounds are 30 seconds.
2. For an auto narration over 180 seconds, first implementation should fail with a clear error. Confirm whether users prefer rejection or a future revision attempt; do not add a second generation call implicitly.
3. For existing videos with separate CD and Script rows, decide whether to retain legacy reads/finish only or build an atomic conversion before allowing unified reruns. Avoid independently regenerating either half.
4. Confirm whether users still rely on inline editing of Script and Creative Direction separately. The new review should make any remaining independent edit semantics explicit.
5. Confirm the acceptable duration display: the requested manual target remains separate from the estimated spoken duration; auto displays the estimate as the resolved target.

## Verification boundaries

Verified here: schema compatibility for contract-shaped fixtures, existing manual duration precedence, Video Bible and Storyboard prompt input compatibility, exact narration preservation validation, character-presence checks, and a clean deterministic entity-continuity fixture for all four experiment narrations.

Not verified here: full persisted experimental JSON objects, whether every original creative constraint from those outputs is preserved in the fixture projection, real Video Bible or Storyboard model quality, automatic-duration generation behavior (the experiments were manual-duration), real TTS timing, frontend build, database migration/deployment behavior, or production token savings. No changes to existing application code or configuration were made.
