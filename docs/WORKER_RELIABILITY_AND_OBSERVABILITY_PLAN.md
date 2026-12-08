# Worker Reliability and Observability Plan

**Scope:** Read-only investigation of the seven-stage pipeline and the reported Storyboard timeout for video `652bfd3e-8825-4b9e-b8b3-b0c2e871e1da`, job `f9149437-f3cf-4ebd-afbc-fc0b2cef928a`.

## Executive summary

The reported failure is an OpenAI timeout in the **first structured Storyboard generation call**, before the code assembles scenes, validates the complete narration/continuity, or plans audio. The user-provided trace names `app/steps/storyboard.py:2184` and reports a 120-second timeout. Read-only database inspection found the job at **attempt 3 of 3**, status `running`; the heartbeat and lease were current at the instant checked. The Storyboard step remained `running`, with attempt 2's timeout diagnostic. This indicates the last configured queue attempt was active at inspection time; this report does not assert its eventual outcome.

The current wait can be unexpectedly long because the application retries timeouts twice, while the OpenAI SDK also retries twice by default. Each SDK HTTP attempt can consume the 120-second configured timeout. Structured validation and Storyboard soft-check retries add further conditional calls; the queue then retries a failed stage up to three total attempts. There is no operation deadline that caps all nested work. A heartbeat proves only that the worker's heartbeat thread can renew a lease, not that the provider request is progressing.

The assembled prompt was about 19,410 characters / 2,680 whitespace-delimited words. A rough character-based estimate is about 4,850 input tokens, not a provider-reported token count. It contained 219 narration words, ~2,428 characters of projected Creative Direction, and ~10,430 characters of Video Bible. This is not evidence that the unified Creative stage introduced pathological context: Storyboard intentionally consumes the approved narration, selected Creative Direction fields, and Video Bible entity/art-direction catalog. The trace indicates a transport timeout; it does not identify whether provider latency, network conditions, or another transient cause was responsible.

The smallest useful reliability work is: establish a single bounded retry/deadline policy; expose operation state and elapsed time using existing job/step APIs; add low-volume structured operation lifecycle logs; checkpoint validated Storyboard and audio-plan results with input/config identity; and preserve lease-token checks around publication. Existing image partial persistence and asset caches provide useful patterns to extend.

## 1. Current incident and evidence

### Confirmed live database state at inspection

Read-only query against the configured local PostgreSQL database returned:

| Field | Observed value |
|---|---|
| Job | `f9149437-f3cf-4ebd-afbc-fc0b2cef928a` |
| Video | `652bfd3e-8825-4b9e-b8b3-b0c2e871e1da` |
| Stage | `storyboard` |
| Job status | `running` |
| Attempts / maximum | `3 / 3` |
| Last heartbeat | `2026-12-07 19:00:49 UTC` |
| Lease expiry | `2026-12-07 19:01:49 UTC` |
| Job error | Attempt 2 Storyboard OpenAI timeout after 120 seconds |
| Step status | `running` |
| Step error | `[Attempt 2/3 failed, retrying in 10s]` followed by the same timeout summary |

The latest query was checked at `2026-12-07 19:00:51 UTC`; therefore the heartbeat and lease were live then. The step's attempt-2 text is retained as a retry diagnostic while attempt 3 is running. It is not evidence that attempt 3 had already failed.

### Trace and exact failing operation

The supplied trace ends at:

```text
app/steps/storyboard.py:2184
result = llm.generate_structured(
    prompt=prompt,
    response_model=StoryboardLLMOutput,
    task="storyboard",
)
```

`generate_storyboard_step` wraps the provider exception as `PipelineError("Storyboard generation failed: ...")`. The worker logs `Step handler failed ...` and delegates state transition to `fail_job`. The trace is before the soft-check retry (Storyboard lines 2203–2273), scene/final-prompt composition (2278 onward), strict narration/beat validation, and `plan_and_resolve_audio_for_storyboard`. It is therefore inaccurate to attribute this attempt's wait to audio planning or downstream processing.

No worker log files were present in the repository. The only incident log evidence available for this audit is the excerpt supplied by the user; provider-side request IDs/telemetry and worker stdout beyond that excerpt were unavailable.

### Effective Storyboard request configuration

The local runtime settings resolved through `get_llm(task="storyboard")` at audit time to:

| Setting | Effective value |
|---|---|
| Provider | `openai` |
| Model | `gpt-6.1-terra` |
| Reasoning effort | `medium` |
| Request timeout | `120.0s` |
| Maximum completion tokens | `32768` (`LLM_MAX_OUTPUT_TOKENS_STORYBOARD` task override) |
| Temperature | `0.7` in the LLM object; OpenAI Chat Completions request builder does not send temperature |
| Output mode | OpenAI `beta.chat.completions.parse`, Pydantic structured response format `StoryboardLLMOutput` |
| Schema top-level fields | `subject_anchor`, `environment_anchor`, `scenes` |
| Runtime prompt ID | `storyboard-v9:ccecf98f` |
| Assembled user prompt | 19,410 characters; 2,680 whitespace-delimited words |
| Narration input | 219 words |

The OpenAI structured response schema nests scene, beat, motion, entity binding, character/environment state and transition fields; its full generated JSON Schema is provider-internal to the SDK request builder and was not persisted with the failed job. The model/config values above are current local settings and are consistent with the trace's 120-second timeout. Historical per-request metadata was not stored for the failed attempt, so they cannot be proven to match a process that may have loaded different environment values earlier.

The prompt includes the Storyboard template plus topic, title/hook, exact narration, approved Creative Direction fields (archetype, narrative angle, thesis, tone, character presence/archetype, constraints), Video Bible catalogs/art direction, and visual style. The Creative Direction and Video Bible content sizes above come from the persisted video inputs and prompt builder reconstruction. The ~4,850-token figure is only a rough `characters / 4` estimate; actual token usage is unavailable because no successful provider result was returned.

**Unified Creative context assessment:** Confirmed: the unified package is projected to the existing `script` and `creative_direction` keys, and Storyboard consumes those keys using its existing interface (`app/steps/creative.py:63–81`, `app/steps/storyboard.py:2059–2075`). Confirmed: the prompt also receives the Video Bible, by design. Possible contributor: the Video Bible catalog and selected creative fields increase input size and schema work relative to narration alone. Not evidenced as a root cause: the assembled request is moderate in size and failed with a request timeout, not a context-limit, schema, or invalid-request response. Do not remove required continuity context without a controlled comparison.

## 2. Retry layers and possible wait bounds

### Verified retry behavior

1. **OpenAI SDK:** `OpenAI(...)` is initialized with `timeout=120.0` and no `max_retries` override (`app/llm/openai.py:50–56`). The installed SDK default is two retries (three HTTP attempts); the supplied `openai._base_client` logs confirm retry 1 and retry 2.
2. **Application OpenAI wrapper:** `_call_with_retry` sets `max_retries = 2`, hence up to three SDK calls for timeouts, rate limits, and transient server/connection failures (`app/llm/openai.py:74–105`). It sleeps with exponential 1s/2s application backoff.
3. **Structured schema validation:** `BaseLLM.generate_structured` performs a second structured generation if the first successful response fails Pydantic validation (`app/llm/base.py:100–171`). A timeout exception itself does not trigger this validation retry.
4. **Storyboard soft checks:** after a successful first response, actionable soft-check findings cause one more full structured generation (`app/steps/storyboard.py:2203–2273`). If that retry fails, the code retains the original scenes and warnings.
5. **Queue:** jobs default to three total attempts (`app/queue/engine.py:29–35, 88–100`). `fail_job` requeues with delays of 5 seconds then 10 seconds; attempt 3 becomes `dead_letter` on failure (`app/queue/engine.py:418–528`).
6. **Heartbeat/reaper:** the worker renews a 60-second lease every 15 seconds while the handler is executing (`app/queue/worker.py:24–60, 99–157`). The reaper recovers expired jobs, immediately requeueing if attempts remain (`app/queue/engine.py:532–593`).

### Calculated upper bounds and limits

For one call to `_call_with_retry`, the configured path permits **3 application attempts × 3 SDK HTTP attempts = 9 HTTP attempts**. At 120 seconds each, that is **up to 18 minutes of request wait**, plus SDK jitter/backoff and the application's 3 seconds of inter-attempt sleeps. This is the key explanation for why a nominal “120s timeout” can occupy a worker for much longer.

Conditional layers mean a single Storyboard handler has no useful single-request cap today. A deliberately conservative theoretical envelope is up to two Storyboard generation calls (initial + actionable soft-check retry), each potentially using up to two schema attempts, each with nine HTTP attempts: 36 × 120 seconds = **72 minutes per queue attempt**, before backoffs. That extreme assumes each conditional retry is reached; a request that ends in timeout does not itself activate the schema or soft-check retry. Across three queue attempts the same loose envelope is **216 minutes**, plus queue/backoff time. It is not a prediction of this incident. Under the observed repeated-timeout path with no returned invalid schema, one structured-generation call is bounded near 18 minutes by these configured layers; the incident elapsed time and log snippets alone do not expose every request boundary.

The overall LLM timeout default is 30 seconds in `app/config.py`, but the active environment overrides it to 120 seconds. Storyboard has a 32,768-token task output budget, though its schema is itself capable of many scenes/beats. There is no independent deadline around the complete handler or job attempt.

## 3. Pipeline operations and observability audit

| Stage | Long-running work | Current persistence / visibility | Reliability observation |
|---|---|---|---|
| `creative` | One unified structured LLM call; schema, hook, duration and technical checks (`app/steps/creative.py:294–345`) | Output + metadata are published when the handler returns; queue-level status only while call runs | One request is much simpler than the prior creative pair, but no operation-start/elapsed signal or request deadline is stored. Uses `generate_structured_once`, so no base schema retry; provider wrapper/SDK retries still apply. |
| `video_bible` | Structured LLM call (`app/steps/video_bible.py:200–222`) | Result is returned as one package with prompt/model/token/latency metadata | Same provider retry stack. No handler-level checkpoint before return. |
| `storyboard` | Structured storyboard call, optional second call after soft checks; deterministic scene/beat normalization; separate AI audio planner with up to two validation attempts; audio asset resolution (`app/steps/storyboard.py:2184–2273`, `app/audio/ai_planner.py:809–980`) | Visual Storyboard and audio plan are returned together at end except for dedicated audio-only regeneration | Confirmed incident point; no stage operation marker or persisted validated visual result before later audio planning. The caller currently cannot tell which internal operation is active. |
| `images` | Per-beat provider image generation, reference resolution and file promotion (`app/steps/images.py:922–1055`) | Partial output is periodically persisted; full SHA-256 cache key and existing files permit exact beat reuse (`images.py:925–983`); ownership/style/lease checks guard promotion (`images.py:398–459`) | Best existing checkpoint pattern. Provider timeout is configured via image provider settings (`image_timeout_seconds`, default 120s, `app/config.py:61`). Stage-level duration can still be the sum of many image operations and provider retries. |
| `voiceover` | Per-scene TTS plus continuous narration assembly and alignment (`app/steps/voiceover.py:212 onward`) | Helpers `_persist_partial` and `_persist_failure` explicitly save partial state (`voiceover.py:121–155`); audio and alignment cache files can be reused | TTS timeout default is 60s (`app/config.py:69`), but external/local subprocesses and complete-stage bound should be checked per provider. No unified operation progress contract. |
| `render` | Alignment reuse/compute, audio/video FFmpeg segment work, concatenation, mux and measurements (`app/steps/render.py:1230, 1648–1759`) | Temporary outputs followed by fenced atomic promotion; alignment caches and remux reuse exist (`render.py:110–181, 1360–1427`) | FFmpeg timeout is `max(render_timeout_seconds, audio_duration*3 + 60)` (default base 300s). A per-process timeout is not a whole-stage deadline; several FFmpeg commands may run serially. |
| `subtitles` | Forced alignment/cached alignment and optional FFmpeg caption burn (`app/steps/subtitles.py:234–271, 331–357`) | Reuses alignment output from voiceover/render or hash-addressed cache; caption output uses fenced atomic promotion | FFmpeg bound scales with duration (at least configured render timeout, default 300s); alignment provider behavior may be local and expensive. Stage has no operation heartbeat detail. |

### Worker-level logs

Current structured lifecycle is limited. `QueueWorker` logs worker start/stop, job claim (including step and attempt), handler failure with traceback, and failed completion fencing (`app/queue/worker.py:99–176, 180–208`). `HeartbeatThread` logs rejected heartbeats and DB renewal exceptions (`worker.py:44–60`). There are no standard operation-start/completion/failure/timeout/retry events around LLM, image, TTS, alignment, or FFmpeg calls, and there is no periodic “still waiting” log with elapsed time.

The independent heartbeat thread is correctly useful for worker liveness, but its updates do not prove the handler is making progress. A worker can renew leases while blocked indefinitely inside a provider call (bounded only by the provider timeout and nested retries). Conversely, a DB heartbeat error is logged but does not itself cancel the operation.

## 4. Timeout and failure handling gaps

### Confirmed defects / safeguards missing

- **Overlapping retries multiply the deadline.** The SDK retry policy is implicit and the wrapper also retries; Storyboard can make another request after soft checks, `BaseLLM` can retry schema validation, and the queue retries whole handlers.
- **No operation/job deadline.** Per-request timeout does not bound an entire nested LLM operation, much less the full stage attempt. Image, TTS, and render steps can also run a series of operations.
- **No explicit current operation state.** The job is only `running`; the step has a generic `running` state. The API response omits last heartbeat/lease and any operation/progress field.
- **No interruptible cancellation for synchronous provider calls.** Worker shutdown is graceful-after-current-handler (`QueueWorker.stop` sets an event; `run_once` then waits for the handler to return). Provider calls are not passed a cancellation token. The audio planner and some file paths do check supersession/cancellation, but this is not a universal handler contract.
- **No Storyboard checkpoint before audio planning.** A successfully generated, normalized visual storyboard can be lost if a later stage of the same handler (audio planning/resolution) fails before `complete_job` persists the handler return value.
- **Progress and completion are step-granular.** A long stage is indistinguishable from a stuck operation in UI/API status.

### Existing protections to preserve

- Queue uses transactional claims, lease tokens, heartbeat renewal, `SELECT ... SKIP LOCKED`, a dead-job reaper, and stale/superseded checks (`app/queue/engine.py:103–172, 175 onward, 532–593`).
- `complete_job` and output/file promotion validate current ownership/fencing before publishing. Images additionally have an execution ID and style snapshot check; render/subtitles use atomic promotion; audio planner checks active execution in relevant paths.
- Image outputs are persisted incrementally, and reuse is based on a full identity hash plus an extant file. Alignment/subtitle assets use content/input hashes. Render can reuse compatible remux streams. These are useful verified patterns, not a reason to reuse arbitrary `step.output` without validating identity.

### Failure taxonomy recommendation

Normalize operational failures into a small existing-exception-compatible taxonomy: retryable transient provider/network/429/5xx; permanent configuration/auth/invalid request; structured validation; operation timeout; cancellation/superseded lease; and local media/process failure. Retry only the retryable class. Apply one retry owner per operation (prefer the LLM/provider layer for bounded transient retries and queue retries only for whole-operation recovery), with a shared deadline budget passed through inner calls. Do not retry a permanent auth/schema/config error at the queue level. Preserve existing user-facing error summaries while storing a bounded structured reason code.

Timeout/cancel must fence side effects: check execution ownership before promotion, write temp files to execution-scoped paths, and atomically promote only under current lease/input identity. A provider request may still finish remotely after local timeout; its result must be discarded unless the current attempt still owns the lease. Keep existing publication locks and lease-token checks.

## 5. Checkpoint and recovery design

### Existing behavior

- **Images:** partial step output is persisted as items complete; image identity uses a SHA-256 key over canonical inputs, validates an existing file, and reuses matching beats. This is the strongest model (`app/steps/images.py:925–983, 1095–1127`).
- **Voiceover:** partial and failure outputs are explicitly persisted (`app/steps/voiceover.py:121–155`). Reuse must continue to verify narration/scene/audio input hashes.
- **Render:** intermediate media is written to temporary files and final files are promoted atomically after ownership validation; cached alignment and compatible remux paths reduce repeated work.
- **Subtitles:** alignment is reused from persisted voiceover/render data or a hash-addressed cache (`app/steps/subtitles.py:231–270`).
- **Creative, Video Bible, visual Storyboard:** package/output generally reaches durable step output only through `complete_job` after the whole handler returns. Storyboard's audio planning follows visual Storyboard generation in the same handler.

### Minimal safe checkpoint additions

1. Save a **validated visual Storyboard checkpoint** before audio planning, keyed by a canonical hash of narration, Creative package/version, Video Bible output, visual style snapshot, prompt version, model/provider, schema version, and relevant generation settings. Record completeness/validation status. On retry, reuse only if all identity fields match and strict narration/beat/continuity validators pass again.
2. Persist the **audio plan as a separate internal sub-artifact/checkpoint** with its own input hash (visual storyboard identity + Video Bible audio direction + audio planner prompt/model/version + relevant catalog snapshot). Retrying audio planning must not re-run a valid visual storyboard. Preserve public output projection/shape unless an internal versioned field is already supported.
3. Keep image and voiceover partial output reuse, requiring complete per-item status, content identity, file existence/checksum, current execution ownership, and input/style hash. Never accept stale, failed, placeholder, or partial data as a complete stage result.
4. Explicit regeneration/force-refresh must bypass the checkpoint for the requested scope and invalidate dependent stages as it does today. A cache hit must be separately observable from a generation call.

Keep checkpoints in existing step JSON/output and existing content-addressed storage where possible; do not add a new service. If these data shapes need a migration or larger persistence change, defer until measurements prove existing JSON/artifact patterns insufficient.

## 6. Frontend and API visibility

`GET /videos/{video_id}/jobs` returns `JobOut` with `id`, `video_id`, `step_name`, status, `attempts`, `max_attempts`, `scheduled_at`, `started_at`, `finished_at`, `worker_id`, and `error` (`app/schemas.py:238–250`, `app/routers/videos.py:345–350`). It does **not** expose `last_heartbeat_at` or `lease_expires_at`, current internal operation, operation start time, elapsed time, retry-after, or progress. Video step status shows only stage-level state and error.

The frontend can therefore show stage/job running but cannot tell “waiting for Storyboard LLM,” “planning audio,” “generating image 12 of 20,” or time spent. It can show attempt count/error only from job listing. It cannot derive current operation from the API contract.

Minimal contract extension: add nullable `operation`, `operation_started_at`, `progress_current`, `progress_total`, and `progress_updated_at` to the job/status response, plus heartbeat/lease freshness or a derived `worker_alive`/`last_heartbeat_at`. Add a safe normalized `failure_code` and `retry_scheduled_at`/`retry_delay_seconds`; keep detailed raw provider diagnostics bounded and sanitized. Write these fields through the existing DB job record and return them from existing polling endpoint. If operation state is stored only in logs, it will not be visible to the frontend. Avoid sending prompt text, credentials, provider request bodies, or unbounded tracebacks.

Elapsed time should be derived from operation start timestamp server-side or client-side and labeled as elapsed/waiting, not a percentage unless real deterministic progress exists. Show heartbeat freshness separately: “worker active” must not be presented as “operation progressing.” For stages with deterministic work counts (images, scenes, subtitle segments), surface actual completed/total only.

## 7. Recommended phased implementation

### Phase A — Bound retries and deadlines (highest priority)

- Choose one retry owner for OpenAI transient failures. Set SDK `max_retries=0` or remove duplicate app retries, document the chosen policy, and retain explicit bounded retries only where required. Add jittered backoff and stop retrying when the operation deadline is exhausted.
- Define per-operation timeout plus total stage attempt deadline; propagate a monotonic deadline through structured LLM/schema/soft-check calls, image requests, TTS, alignment and external discovery. Ensure a second validation/soft-check call cannot start if budget is exhausted.
- Treat auth, bad request, config, permanent validation, cancellation and lost lease as non-retryable. Keep queue retry for selected transient failures, with finite backoff and user-visible retry state.
- Add tests with fake clients/clocks verifying maximum request count and deadline consumption. No paid calls.

### Phase B — Operation observability and API exposure

- Add a small operation context helper (or callbacks on existing worker/LLM/provider boundaries) that records structured start/end/failure/timeout/retry events and periodically emits a waiting event at a modest cadence (e.g. 30–60 seconds), with job ID, video ID, step, operation, attempt, elapsed, configured timeout, provider/model where safe, and request/correlation ID if available.
- Redact prompts, credentials, and response bodies; log prompt version, input size/token count if known, schema name, and output token budget instead.
- Persist operation state and deterministic progress to the current `PipelineJob`; expose it in `JobOut`. Keep heartbeat as a separate liveness signal.
- Frontend shows stage + operation + elapsed + retry state and concise classified error, with a stale-worker signal when heartbeat lease is not fresh.

### Phase C — Safe checkpointing

- Add a versioned Storyboard visual checkpoint before audio planning; add a separate audio planning checkpoint. Validate full identity and validators on every reuse.
- Extend checkpoint reuse only where wasted work is observed; retain image/voiceover partial recovery and content-addressed audio/render caches.
- Add deterministic fault-injection tests: fail after visual storyboard but before audio completion, retry, verify visual LLM call isn't repeated; invalidate narration/style/Video Bible/prompt/model and verify no stale hit; explicit force refresh does regenerate.

### Phase D — Failure-path and lifecycle verification

- Test queue transient retry bounds, dead-letter transition, cancellation during blocking work, heartbeat loss, lease revocation before file promotion, worker shutdown, and stale result discard.
- Test each stage's bounded timeout and progress updates with deterministic fake providers/subprocesses.
- Verify frontend API contract compatibility and historical job rendering.

Do not introduce another worker service or a generic workflow framework. Build on `PipelineJob`, `QueueWorker`, existing hashes, atomic promotions, existing step output JSON and current polling endpoint.

## 8. Open questions / unavailable evidence

- No provider request ID or OpenAI-side trace was present in the supplied logs or persisted job fields, so the provider-side cause of the timeout is unknown.
- Failed LLM calls do not persist effective per-call model, reasoning, prompt token count, output-token limit, schema JSON, or request ID to the job. Current environment resolution was inspected, but historical worker process settings can differ if environment/config changed after process startup.
- Repository contained no worker log files; only the supplied excerpt and DB state were available.
- The reconstructed prompt size is exact in characters/words, but token usage is unknown because the request failed before returning usage. The character-divided-by-four estimate is approximate.
- Timeouts and caching for every specific TTS/image/discovery provider should be checked against the provider implementation actually enabled in the worker environment before assigning production bounds. Defaults in code are not proof of historical process configuration.
- At the latest audit check the incident was on attempt 3/3 and running with a live lease. Its final status was not checked or assumed in this report.

## Evidence locations

- Queue model/state: `app/models.py:114–147`; enqueue/claim/heartbeat/fail/reaper: `app/queue/engine.py:29–172, 418–593`.
- Worker execution and heartbeat: `app/queue/worker.py:24–60, 99–178`.
- LLM routing/config: `app/config.py:14–19, 30–36`; `app/llm/router.py:80–150`.
- OpenAI request/retry implementation: `app/llm/openai.py:50–105, 155–182`.
- Structured validation retry: `app/llm/base.py:100–171`.
- Storyboard prompt and generation: `app/steps/storyboard.py:1863–2020, 2026–2189, 2203–2273`.
- Unified package and compatibility projection: `app/steps/creative.py:63–95, 294–345`.
- Audio planning retry/fallback: `app/audio/ai_planner.py:809–980`.
- Images/checkpoint and ownership: `app/steps/images.py:398–459, 922–1127`.
- API job response: `app/schemas.py:238–250`; `app/routers/videos.py:345–350`.
