# Unified Creative API Contract for Phase 3

This document records the backend contract the frontend must use to review a new unified creative generation. It describes existing backend behavior after Phase 2; it does not add endpoints or request fields.

## Canonical step and response

New videos have seven ordered steps. The creative step is named `creative` and is the sole owner of generation, status, approval, edits, rollback, queue jobs, and revision history. Its `StepOut.output` is one package:

```json
{
  "script": { "title": "...", "hook": "...", "narration": "...", "claims_to_verify": [] },
  "creative_direction": {
    "format_archetype": "...",
    "storytelling_angle": "...",
    "central_thesis": "...",
    "tone": "...",
    "protagonist_config": { "human_presence": "...", "archetype_summary": "..." },
    "creative_constraints": [],
    "recommended_duration_seconds": 60,
    "resolved_target_duration": 60,
    "duration_rationale": "..."
  },
  "warnings": [],
  "meta": {
    "generation_id": "...",
    "provider": "...",
    "model": "...",
    "reasoning_effort": "...",
    "prompt_version": "...",
    "input_tokens": 0,
    "output_tokens": 0,
    "reasoning_tokens": 0,
    "latency_seconds": 0.0,
    "attempts": 1,
    "duration_mode": "auto",
    "target_duration_seconds": null,
    "estimated_duration_seconds": 60.0,
    "resolved_duration_seconds": 60,
    "voice_speed": 1.0,
    "validation_status": "passed"
  }
}
```

The example is illustrative; nested `script` and `creative_direction` fields and types are defined by the existing `ScriptOutput` and `CreativeDirectionOutput` schemas. Frontend code should tolerate additional package metadata and warnings. The narration in `script.narration` is authoritative and is handed downstream without rewriting.

## Reading and starting work

Use `GET /videos/{video_id}`. In a new video, find `steps[]` item where `name == "creative"`; render its complete `output` package in one review view. The step's `status` indicates whether it is pending/running, awaiting approval, done, stale, or failed. `revisions_count` describes the one package history.

The existing `POST /videos/{video_id}/next` and `POST /videos/{video_id}/run-all` enqueue the first non-done step. A new video starts with `creative`. `run-all` still follows channel `require_approval` and `strict_approval` settings. Do not enqueue a second job for a running step; the backend returns conflict for an active duplicate.

## Approval and progression

Approve the entire package with:

```http
POST /videos/{video_id}/steps/creative/approve
Content-Type: application/json

{"auto_advance": true}
```

The existing body field is optional and defaults to `false`. Approval changes the creative step from `awaiting_approval` to `done`. With `auto_advance: true`, the API enqueues the next non-done stage, `video_bible`, under the same queue and authorization protections. Existing channel approval policies remain in force.

## Regeneration and revision instruction

Regenerate the whole creative package, never one nested half:

```http
POST /videos/{video_id}/steps/creative/rerun
Content-Type: application/json

{"prompt": "Keep the reveal, but make the character's decision clearer."}
```

The existing `RerunBody.prompt` is passed as the unified service's revision instruction. The former package is revision-snapshotted before rerun; the new single generated result becomes one complete package revision and follows the usual approval policy. Regeneration invalidates every downstream stage. It clears the published output path but does not delete existing files.

The rerun endpoint resets the step but does not enqueue work itself. After it returns, call the existing `POST /videos/{video_id}/next` (single-step) or `/run-all` endpoint to enqueue the pending `creative` step. That creates one `creative` job; do not treat rerun and enqueue as two generation jobs.

## Package editing

Use the existing `PATCH /videos/{video_id}/steps/creative` endpoint. The request body remains `StepContentUpdate` with an `output` object. Creative edits must include both nested objects so guidance cannot be submitted as an independent artifact:

```json
{
  "output": {
    "script": { "title": "...", "hook": "...", "narration": "...", "claims_to_verify": [] },
    "creative_direction": { "...": "complete or partial schema fields to merge" }
  },
  "change_summary": "Clarified the central reveal"
}
```

The backend merges these fields into the stored package, validates both schemas and hook consistency, ignores client-supplied `warnings`/`meta`, preserves generation provenance, recomputes the narration estimate, and returns the step awaiting approval. Both nested edit objects must be present and non-empty; each may contain only the changed schema fields. Manual duration remains authoritative; automatic duration is recomputed and must remain within 30–180 seconds. The backend invalidates all later stages. Frontend should edit/review the package as one transaction and send both nested objects for every creative edit.

## History and rollback

Read one package revision list:

```http
GET /videos/{video_id}/steps/creative/history
```

Each revision's `output` is the complete package snapshot. Restore one package version with:

```http
POST /videos/{video_id}/steps/creative/rollback/{version}
```

Rollback validates the restored package, refreshes automatic duration from its narration, marks it awaiting approval, and invalidates downstream stages. Do not expose separate Script and Creative Direction revision histories for new videos.

## Downstream compatibility

Video Bible and later stages continue using existing input shapes. The backend projects the package into `prev["script"] = {"script": ..., "meta": ...}` and `prev["creative_direction"] = {"creative_direction": ..., "meta": ...}`. This is an internal handoff; the API should present and mutate the canonical `creative` package only.

The storyboard must preserve `script.narration` exactly across ordered scene narration and beats. Voiceover still consumes that continuous narration. No frontend transformation should normalize, paraphrase, reflow, or independently edit only one side of the creative package.

## Legacy videos

Existing videos retain their `creative_direction` and `script` step rows and all stored revisions/assets. The API can read those rows and approve already-persisted pending outputs. It rejects independent rerun, edit, or rollback on either legacy creative step. Do not merge or regenerate only one side. Frontend must support rendering legacy rows for existing video detail while using the single `creative` review panel for newly created records.

## Phase 3 acceptance

- New video detail presents one Creative stage and no duplicate Creative Direction/Script review cards.
- Approval, regeneration, edit, history, and rollback target `creative` and display one complete package revision.
- Existing videos remain readable; old creative pairs are not silently rewritten.
- A creative change visibly marks downstream outputs stale; no old output is presented as current.
- The UI displays manual target separately from estimated narration duration when useful, while `resolved_target_duration` remains the production handoff value.
- API calls continue through authenticated ownership-checked endpoints; frontend must not call internal worker or pipeline functions.
