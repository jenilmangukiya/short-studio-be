# Shorts Studio Backend — Current Technical Context

## Purpose and architecture

Shorts Studio is a FastAPI and PostgreSQL backend for producing vertical short-form videos. A new video progresses through the queued pipeline:

`creative_direction → script → video_bible → storyboard → images → voiceover → render → subtitles`

Pipeline state lives in PostgreSQL through `Video`, `VideoStep`, revisions, and `PipelineJob`. The REST API creates or edits work and enqueues jobs. QueueWorker claims and leases jobs, executes the relevant step, persists output and revisions, and handles retry, cancellation, and stale execution. Keep generation on these normal entry points so lease checks, state transitions, revision history, and error handling remain consistent.

The current architecture proposal for unifying Creative Direction and Script is documented in `docs/UNIFIED_CREATIVE_IMPLEMENTATION_PLAN.md`. It is a plan only; implementation and Phase 0 have not started. The older Phase 3G.3 generation preflight is deferred and its operational findings must be rechecked before any future run.

## Story, duration, and visual planning

Creative Direction automatically selects a treatment from the subject and user notes. Script supports factual stories, original fiction, hybrids, comedy, mystery, and direct explanations. Factual invention limits are scoped to factual material; hybrid scenes can be fictional while factual claims remain accurate and distinguishable. Six reconstructed narration examples are loaded from the shared `app/prompts/storytelling_references.md` resource into both Creative Direction and Script as craft benchmarks, not templates or factual sources. Both runtime prompt hashes include this resource; Script remains v8 with unchanged effective content. Creative-direction thesis and audience takeaway remain backstage planning aids. Hook consistency, duration and word budgets, narration formatting, and TTS requirements remain production contracts.

Creative direction resolves duration before script generation. Manual duration takes precedence. Otherwise the current creative-direction result supplies a recommendation. Downstream generation fails when required duration is unavailable rather than silently using stale or implicit defaults. Word budgets scale with duration and speaking rate. The proposed unified-stage design and its compatibility findings are documented in `docs/UNIFIED_CREATIVE_IMPLEMENTATION_PLAN.md`; that plan is not implemented yet.

`STORYTELLING_REFERENCE_ANALYSIS.md` documents the provenance and analysis of the six reconstructed craft examples used by the shared `app/prompts/storytelling_references.md` prompt resource. Historical proposals and audits are indexed in `docs/archive/creative-generation/README.md`; they record earlier prompt versions and are not current implementation guidance.

Storyboard planning preserves narration verbatim while mapping it to scenes and visual beats. Visual storyboard generation is separate from audio planning. Scene images are retrieved against canonical beat identities. Motion is beat-level and follows the canonical motion schema. Motion-only edits preserve generated visual assets and avoid invalidating unrelated work. Rollback, re-resolution, and force-refresh paths revalidate assets as required.

Prompt versions are computed from resolved prompt content, including shared static resources. Current creative generation prompts are Creative Direction `creative-direction-v11` (runtime ID `cd-rules-749a6210`) and Script `script-v8:63c9e0b6`. They automatically adapt treatment to the topic and user notes; explicit user creative notes take priority over adaptive defaults and descriptive channel context. Audio planning is `audio-plan-v3:4672d5fe`. Treat prompt files and their hashes as the source of truth when content changes.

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

## Next phase

The next planned architecture work is Phase 0 in `docs/UNIFIED_CREATIVE_IMPLEMENTATION_PLAN.md`. It has not started. Do not infer authorization for generation, production data writes, or later implementation phases from the existence of that plan. The earlier Phase 3G.3 end-to-end generation plan is deferred; if resumed, recheck database and worker readiness, provider selection, and any costs at that time. Keep audio discovery disabled throughout.

## REST API and queue lifecycle

The API is organized under `app/routers/`. Video creation accepts the topic and creative settings, persists a video record, and enqueues the first pipeline step. The pipeline coordinator in `app/pipeline.py` creates or updates step state and jobs. Queue behavior is implemented under `app/queue/`; `QueueWorker` claims jobs with leases and calls registered step functions. Worker lease tokens and execution checks prevent superseded or expired work from publishing results. Step output and revision records provide the current artifact state and editing history.

For a fresh generation, use the regular video creation API and allow the worker to progress through the configured pipeline. Inspect current endpoint schemas in `app/routers/videos.py` and `app/schemas.py` when preparing a request because accepted fields can evolve. Do not assume that a successful HTTP response means all asynchronous steps completed. Follow job status until completion or a reported failure. Do not launch duplicate active jobs for the same video step.

Duration supports automatic recommendation and explicit manual configuration. The current creative-direction result is the authority for automatic duration during that run. A manual duration overrides the recommendation. Script and storyboard generation require resolved duration state when the pipeline contract requires it. This prevents stale outputs from previous runs silently influencing a fresh generation.

## Persistence and artifact conventions

PostgreSQL stores workflow metadata, ownership, step outputs, revisions, and queue leases. Generated artifacts live under the configured storage directory by video identifier. Audio library assets and their catalog live separately under the configured audio library directory. File-backed asset registration validates paths, metadata, checksums, licensing, and media before catalog publication. Catalog writes use locks and atomic replacement. Keep generated media and shared catalog files out of unrelated cleanup operations.

The project’s migrations are managed by Alembic. Do not introduce or execute migrations as part of routine generation work. Existing applications may have data from earlier schema versions, so code should maintain compatible reads where the project models support them.

## Provider and cost boundaries

Provider names in configuration indicate intended routing, not proof that each credential or remote endpoint is currently usable. A task that starts generation may call configured LLM and image services and may incur charges. Voiceover is configured to use local Kokoro inference, which still depends on installed runtime support and local model files. Acoustic subtitle generation uses local Vosk assets. Check exact readiness at the time generation is authorized, and report any remote calls or cost-sensitive behavior before execution if scope is unclear.

OpenAI credentials and other provider secrets are read from local configuration. Never copy secret values into project context, historical reports, terminal summaries, test fixtures, or generated artifacts. When reporting configuration, state only the provider and whether required values are present.

## Error handling and reliability

Pipeline steps should leave the job and step state coherent when an operation fails, is retried, cancelled, or superseded. Queue completion records the final result and should not erase useful retry diagnostics incorrectly. Revisions should be recorded once per actual output change. Downstream invalidation should match the changed inputs. Pure motion edits should not regenerate audio or images when their dependencies are unchanged.

Audio changes need particular care because the rendered soundtrack combines continuous narration with independently timed music, ambience, and spot effects. Timeline resolution determines placements before mixing. Mixing uses separate buses and narration-aware ducking. Audio-only regeneration and remux paths preserve the source video stream when the existing pipeline contract permits it. Subtitle alignment remains tied to the canonical continuous narration file.

## Scope and status

Phase 3H is implemented and closed with production activation deferred. The current code includes Wikimedia Commons search and acquisition safeguards, but its CC0 metadata contradiction remains an unresolved provider integration issue. Do not interpret the existence of discovery code as approval to activate network discovery.

Phase 3G.3 is the next planned task, focused on one fresh end-to-end video through the REST and QueueWorker lifecycle. It is not active until the user provides the creative inputs and authorizes generation. At that point, confirm database, API, worker, and provider readiness in the current environment. Keep any preflight read-only until generation is requested.
