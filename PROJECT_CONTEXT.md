# Shorts Studio Backend — Current Technical Context

## Purpose and architecture

Shorts Studio is a FastAPI and PostgreSQL backend for producing vertical short-form videos. A new video progresses through the queued pipeline:

`creative → video_bible → storyboard → images → voiceover → render → subtitles`

Pipeline state lives in PostgreSQL through `Video`, `VideoStep`, revisions, and `PipelineJob`. The REST API creates or edits work and enqueues jobs. QueueWorker claims and leases jobs, executes the relevant step, persists output and revisions, and handles retry, cancellation, and stale execution. Keep generation on these normal entry points so lease checks, state transitions, revision history, and error handling remain consistent.

New videos use a seven-stage workflow with one canonical `creative` stage. That stage makes one structured generation call and stores the existing Script and Creative Direction schemas in one package, revision history, queue job, and approval unit. The normal worker, lease fencing, publication locks, retry behavior, and cancellation remain authoritative. Downstream handlers receive the established `script` and `creative_direction` projections; their schemas and narration content are unchanged. Existing eight-stage records are not rewritten: legacy output remains readable, and already-started legacy jobs can finish through their persisted step names. Individual regeneration, editing, or rollback of either half of a legacy creative pair is rejected to avoid split-brain content. The frontend now reviews and mutates the unified package through the contract in `docs/UNIFIED_CREATIVE_PHASE3_API_CONTRACT.md`. The older Phase 3G.3 generation preflight is deferred and its operational findings must be rechecked before any future run.

## Story, duration, and visual planning

The unified creative prompt automatically selects a treatment from the subject and user notes and supports factual stories, original fiction, hybrids, comedy, mystery, and direct explanations. Factual invention limits are scoped to factual material; hybrid scenes can be fictional while factual claims remain accurate and distinguishable. Six reconstructed narration examples are loaded from the shared `app/prompts/storytelling_references.md` resource as craft benchmarks, not templates or factual sources. The former Creative Direction and Script prompts retain their own historical runtime IDs for legacy jobs only. Creative-direction thesis and audience takeaway remain backstage planning aids. Hook consistency, duration and word budgets, narration formatting, and TTS requirements remain production contracts.

The unified creative stage resolves automatic duration after narration using the existing spoken-duration estimator and channel voice speed, rejecting estimates outside 30–180 seconds without clamping or truncating. Manual targets remain authoritative and use the existing duration validation tolerance. The package contains `script`, `creative_direction`, `warnings`, and shared `meta`; edits and rollback validate the package and recompute automatic duration. A content change invalidates all dependent production stages. The frontend presents one Creative review, history, approval, edit, regeneration, and rollback workflow while retaining read-only access to legacy creative pairs.

`STORYTELLING_REFERENCE_ANALYSIS.md` documents the provenance and analysis of the six reconstructed craft examples used by the shared `app/prompts/storytelling_references.md` prompt resource. Historical proposals and audits are indexed in `docs/archive/creative-generation/README.md`; they record earlier prompt versions and are not current implementation guidance.

Storyboard planning preserves narration verbatim while mapping it to scenes and visual beats. Visual storyboard generation is separate from audio planning. Scene images are retrieved against canonical beat identities. Motion is beat-level and follows the canonical motion schema. Motion-only edits preserve generated visual assets and avoid invalidating unrelated work. Rollback, re-resolution, and force-refresh paths revalidate assets as required.

Prompt versions are computed from resolved prompt content, including shared static resources. The active new-video generation stage uses `app/prompts/unified_creative.md`, resolved runtime ID `creative-v1:9defc206`; its hash includes the six shared storytelling references exactly once. The former Creative Direction v11 (`cd-rules-749a6210`) and Script v8 (`script-v8:63c9e0b6`) generators remain available only to finish already-persisted legacy jobs. All prompts adapt treatment to topic and user notes; factual, fictional, and hybrid boundaries are explicit. Treat prompt files and their hashes as the source of truth when content changes.

## Continuous narration, rendering, and subtitles

Each video has one continuous narration audio file. The voiceover step joins scene narration in order, splits long text at sentence boundaries with balanced chunking, normalizes text for speech without changing display text, and uses Kokoro when configured. Content-addressable reuse keys the narration script and synthesis settings. No per-scene WAV files or per-scene synthesis path are supported.

Render creates silent per-scene video segments with beat-directed camera motion, concatenates them, and muxes the continuous narration. Audio and video processing use FFmpeg. Audio mixing is multi-bus and supports music, ambience, SFX, narration ducking, and overlapping cues. The Phase 3G.2E corrections include exact tail handling in sidechain ducking and scalable chunking for long, rich mixes.

Subtitles align against the complete continuous narration using offline Vosk recognition and script alignment. Word timing is partitioned back into scene segments. Subtitle artifacts include JSON, VTT, SRT, and ASS, with a captioned render. The configured subtitle provider defaults to acoustic.

## Audio library and planning

The shared audio library is file-backed under `storage/audio_library`, with a catalog, typed metadata, licensing provenance, integrity checks, and eligibility validation. Current catalog baseline is 94 recordings, of which 75 are eligible for production use. Validate checksum and file integrity before changes or selections that require them.

Audio planning creates factual intentions for music, ambience, and SFX. It supports intentional silence, music-only plans, custom music sections, and restrained promotion of Video Bible music. It does not expose the catalog to the planning LLM. The deterministic resolver ranks local recordings first and checks identity, context, physical material, playback behavior, duration, and integrity. A successful acquisition must be registered atomically and re-resolved through this same canonical local path. `force_refresh=True` refreshes selection while preserving the resolver’s local-first checks.

Reliability decisions include non-stacking Video Bible music promotion, separate identity and environmental scoring, explicit environmental exclusions, physical-material compatibility for SFX, and lifecycle-safe reconciliation of manual edits, rollback, motion-only updates, and audio regeneration.

## Automatic audio discovery

Wikimedia Commons is the implemented discovery provider. Discovery is gated by both configuration and authorization from a leased QueueWorker execution. Synchronous edits and remix paths stay local-only. `AUDIO_AUTO_DISCOVERY_ENABLED=false` is the active production setting and must remain false until separately approved.

Discovery searches by factual sound identity, filters metadata, requires strict CC0-1.0 name and canonical URL, rejects attribution requirements, restrictions and conflicting license indicators, validates provider SHA-1, and downloads only from allowlisted HTTPS hosts. The HTTP client disables environment proxies, revalidates redirects, pins DNS results to globally public IPs, preserves TLS hostname validation, enforces budgets and deadlines, caps bytes, and checks cancellation. Staged media is private, isolated to a file descriptor and safe demuxer allowlist for probing and decoding. Unsafe media, silence, unsupported channels, excessive duration or sample rate, and unsuitable context are rejected. Registration is atomic and staging is cleaned unconditionally.

### Unresolved licensing issue

Commons Imageinfo returned `Copyrighted=True` for three file pages that also returned `LicenseShortName=CC0`, the canonical CC0 deed URL, and `AttributionRequired=false`. Official CommonsMetadata documentation says these fields are template-derived and can be unreliable for multi-licensed files, but does not establish that the contradiction is safe to ignore for these single-license candidates. The strict gate therefore remains fail-closed. Production activation is deferred. Do not weaken the gate without authoritative evidence and focused regression tests.

The verified candidate pages were bicycle bell, Simple Happy Beep, and Windglockenspiel Koshi. The unresolved blocker is the contradictory copyright metadata. Search recall for prior identities such as sea ice fracture, polar wind, snow footsteps, and hammered dulcimer was poor. Discovery remains an optional, disabled capability.

## Providers and configuration

Current local configuration has OpenAI selected for general LLM tasks and image generation, Kokoro for voiceover, and acoustic subtitles by default. API keys and credentials are configured locally and must not be copied into documentation or logs. Provider availability and credentials need validation when a generation is actually authorized. Kokoro and Vosk model directories exist in storage. The normal generation path may incur external provider charges depending on configuration. Confirm generation scope and provider cost expectations before triggering work.

The configured database URL is PostgreSQL on localhost, normally supplied by Docker Compose. The most recent preflight found the database service running and the read-only database query succeeded. Runtime service state is temporary and should be rechecked for a future operational task.

## Verification baseline

The latest recorded full backend suite baseline is **980 passed, 8 skipped**. The Phase 3H discovery suite baseline is **36 passed** after targeted schema, checksum, DNS, deadline, and nested-media safeguards were added. The Phase 3G.2E reliability suite recorded **11 passed**, including long-mix scalability and audio prompt context coverage.

These are historical baselines. Run relevant tests after code changes or when the user explicitly requests verification. Do not append routine test runs here.

## Unified creative operations

The frontend and backend now use the same seven-stage and package-edit contract. Keep bounded legacy read/finish compatibility until persisted records and in-flight jobs no longer require it; do not independently regenerate either half of a legacy pair. Actual end-to-end generation remains a separate operational action: recheck database and worker readiness, provider selection, and costs, and obtain explicit authorization before generating. Keep audio discovery disabled unless separately authorized.

## REST API and queue lifecycle

The API is organized under `app/routers/`. Video creation accepts the topic and creative settings, persists a video record, and enqueues the first pipeline step. The pipeline coordinator in `app/pipeline.py` creates or updates step state and jobs. Queue behavior is implemented under `app/queue/`; `QueueWorker` claims jobs with leases and calls registered step functions. Worker lease tokens and execution checks prevent superseded or expired work from publishing results. Step output and revision records provide the current artifact state and editing history.

For a fresh generation, create a video, initialize its steps with `/start`, then enqueue with `/next` or `/run-all` and allow the worker to progress through the configured pipeline. Inspect current endpoint schemas in `app/routers/videos.py` and `app/schemas.py` when preparing a request because accepted fields can evolve. Do not assume that a successful HTTP response means all asynchronous steps completed. Follow job status until completion or a reported failure. Do not launch duplicate active jobs for the same video step.

Duration supports automatic recommendation and explicit manual configuration. The unified Creative package is the authority for automatic duration during that run. A manual duration overrides the recommendation. Storyboard and later generation require resolved duration state when the pipeline contract requires it. This prevents stale outputs from previous runs silently influencing a fresh generation.

## Persistence and artifact conventions

PostgreSQL stores workflow metadata, ownership, step outputs, revisions, and queue leases. Generated artifacts live under the configured storage directory by video identifier. Audio library assets and their catalog live separately under the configured audio library directory. File-backed asset registration validates paths, metadata, checksums, licensing, and media before catalog publication. Catalog writes use locks and atomic replacement. Keep generated media and shared catalog files out of unrelated cleanup operations.

The project’s migrations are managed by Alembic. Do not introduce or execute migrations as part of routine generation work. Existing applications may have data from earlier schema versions, so code should maintain compatible reads where the project models support them.

## Provider and cost boundaries

Provider names in configuration indicate intended routing, not proof that each credential or remote endpoint is currently usable. A task that starts generation may call configured LLM and image services and may incur charges. Voiceover is configured to use local Kokoro inference, which still depends on installed runtime support and local model files. Acoustic subtitle generation uses local Vosk assets. Check exact readiness at the time generation is authorized, and report any remote calls or cost-sensitive behavior before execution if scope is unclear.

OpenAI credentials and other provider secrets are read from local configuration. Never copy secret values into project context, historical reports, terminal summaries, test fixtures, or generated artifacts. When reporting configuration, state only the provider and whether required values are present.

## Error handling and reliability

Queue execution now installs a monotonic stage-attempt deadline (900 seconds by default; Storyboard 600 seconds) and checks cancellation/lease ownership at operation boundaries and before publication. LLM and image adapters disable nested SDK transport retries and own at most one transient retry (two provider requests total), bounded by the remaining operation/stage deadline and retry-after guidance. Structured LLM validation correction remains limited to one additional request; Storyboard soft-check correction remains separately bounded to one additional request within the shared stage deadline. Retryable queue failures and crash recovery are capped at two total job attempts with retry delay capped at 300 seconds; permanent configuration, authentication, invalid-request and validation failures dead-letter without retry.

LLM timeout settings support per-task overrides through `llm_timeout_seconds_{task}` and `llm_operation_timeout_seconds_{task}`. Storyboard uses a 300-second request timeout and 360-second operation budget under the unchanged 600-second stage-attempt deadline; all other LLM tasks retain the global 120-second request and 300-second operation defaults. Provider retries and structured-validation corrections require at least 30 seconds of remaining operation/stage budget before another request starts. OpenAI timeout failures retain only a sanitized underlying HTTPX/httpcore timeout class when available.

`app.operations` provides structured stage/operation lifecycle and waiting logs. Waiting events indicate elapsed wait only; they do not imply provider progress. Synchronous provider calls and local CPU inference cannot be forcibly cancelled by the deadline timer; their request/process timeout is bounded where supported, and any result returned after cancellation, deadline expiry, or lease loss is rejected before persistence or publication. Media subprocesses receive the smaller of their configured timeout and remaining stage budget. Preserve queue fencing and atomic publication checks when changing operation behavior.

Lease ownership is checked against both the fencing token and an unexpired `lease_expires_at` at heartbeat renewal, operation-state writes, queue completion/failure, Storyboard checkpoint writes, voiceover partial writes, and render/subtitle publication. Expired workers cannot revive a lease or publish a late result before the reaper runs. Operation-scope setup also resets context variables if deadline validation fails before the operation body starts.

Worker operation state is now persisted on `PipelineJob.operation_state` and returned by the existing jobs endpoint. It records the current attempt, current/last operation, start and deadline timestamps, coarse deterministic progress, retry/failure classification, attempt error and previous-attempt error. Operation-state writes require the current job ID, running status, lease token, and attempt number. Existing `last_heartbeat_at` and `lease_expires_at` remain the separate worker-liveness signal; API heartbeat freshness does not imply operation progress. Image progress is batched at coarse intervals (image partial-output persistence remains its existing behavior), voiceover reports synthesized chunks, and render reports completed scenes. Other expensive operations are visible by operation name without inventing percentage progress.

The heartbeat stops renewing at the active operation or stage-attempt deadline. A blocked synchronous call can still run until its own provider/process returns, but it no longer holds the lease indefinitely; after lease expiry, the existing reaper recovers the job under the two-attempt retry cap and stale publication remains fenced. The additive Alembic revision `e17ac04b6d92_add_pipeline_job_operation_state.py` adds the nullable JSON state column. It has **not** been applied; an existing database must be migrated before running this application version.

Stage-attempt budgets are 600 seconds for Storyboard and 900 seconds by default for other stages. The Images budget scales to the persisted storyboard workload: `max(900, min(unique image keys, configured unique-image ceiling, generation-attempt ceiling) × 2 × image request timeout + 60)`. With the current local settings (50 unique images, 120-second image timeout), the maximum is 12,060 seconds per attempt. This covers the documented per-image 2× request operation budget while remaining bounded by existing image safety limits. Render already scales its FFmpeg timeout to narration duration; 180 seconds resolves to at most 600 seconds, below the default 900-second stage budget.

The operation-state migration is additive and nullable, so existing rows remain valid with `operation_state = NULL`; the model/API/frontend tolerate missing state. It is the single Alembic head and is required before deploying this ORM version. Phase 6A verified upgrade, downgrade, and re-upgrade plus representative legacy-row preservation on an isolated disposable PostgreSQL 14 cluster; concurrent claims, JSONB operation-state round-trip, lease expiry/heartbeat fencing, Storyboard checkpoint writes, stale-worker rejection, and final publication also passed against PostgreSQL. The configured application database (`localhost:5432/studio`) was unreachable during that verification, so its current Alembic revision and the historical Storyboard job's current status remain unknown. No migration was applied to the application database; verify its backup, revision, and upgrade window before deployment. PostgreSQL 16 production behavior remains to be confirmed against the actual target instance.

Storyboard now keeps versioned visual and validated audio-plan recovery checkpoints in a private reserved member of the existing step JSON. Identities bind the assembled prompt, schemas, validator version, provider/model settings, upstream content, visual style, duration and execution job; retries of the same job can reuse, while a new job, changed inputs, explicit regeneration, corruption, or lost lease cannot publish an incompatible checkpoint. The private member is removed from step and revision API projections and is promoted to the normal public Storyboard output only after the full handler succeeds. Audio-plan checkpoints are saved after semantic validation and before asset resolution; resolution always runs against the current catalog. Image partial reuse additionally checks PNG chunk integrity and storage-root containment. Voiceover output commits are lease-fenced, and a failed attempt no longer overwrites the last complete output. Existing render and forced-alignment caches remain content/configuration addressed. This uses the existing JSON column and does not add or apply a migration; the pending `operation_state` migration remains unapplied.

Revisions should be recorded once per actual output change. Downstream invalidation should match the changed inputs. Pure motion edits should not regenerate audio or images when their dependencies are unchanged.

Audio changes need particular care because the rendered soundtrack combines continuous narration with independently timed music, ambience, and spot effects. Timeline resolution determines placements before mixing. Mixing uses separate buses and narration-aware ducking. Audio-only regeneration and remux paths preserve the source video stream when the existing pipeline contract permits it. Subtitle alignment remains tied to the canonical continuous narration file.

## Scope and status

Phase 3H is implemented and closed with production activation deferred. The current code includes Wikimedia Commons search and acquisition safeguards, but its CC0 metadata contradiction remains an unresolved provider integration issue. Do not interpret the existence of discovery code as approval to activate network discovery.

Phase 3G.3 is the next planned task, focused on one fresh end-to-end video through the REST and QueueWorker lifecycle. It is not active until the user provides the creative inputs and authorizes generation. At that point, confirm database, API, worker, and provider readiness in the current environment. Keep any preflight read-only until generation is requested.
