# Shorts Studio Backend — Project Context & Architecture

## Overview

Shorts Studio is a FastAPI + PostgreSQL 16 backend for automating short-form vertical video creation (YouTube Shorts, Instagram Reels, TikTok). Every video progresses through a 6-step deterministic pipeline:

```
script → storyboard → images → voiceover → render → subtitles
```

---

## Storytelling, Script Quality & Visual Flow Architecture

### 1. Conversational Script Generation & Quality Checks (`app/prompts/script.md` & `app/steps/script.py`)

- **Spoken Storytelling Arc**: Scripts are written specifically for spoken short-form narration (`app/prompts/script.md`) as one connected cause-and-effect story rather than a list of disconnected facts:
  1. **Opening Hook (Sentence 1, 4–10 words ideal / max 15)**: Opens a concrete curiosity gap with a direct question or surprising claim.
  2. **Immediate Payoff / Myth-Bust (Sentences 2–3)**: Immediately addresses the hook (e.g., contrasting a common assumption with what actually happens) without throat-clearing filler.
  3. **Connected Cause-and-Effect Chain (Middle)**: Explains *how* and *why* using everyday words, plain-English explanations of any technical term, natural contractions, varied sentence rhythm, and explicit conversational transitions (`"Because of that..."`, `"That's why..."`, `"Instead..."`).
  4. **Memorable Final Insight (Last Sentence)**: Ends with a crisp, self-contained takeaway rather than academic hedging (`"no single explanation is settled"`) or social-media calls to action.
- **Automated Script Quality Gate (`evaluate_script_quality` & `estimate_spoken_duration_seconds`)**:
  - Runs automatically inside `validate_script_soft_checks()` before a script is accepted for storyboard generation.
  - Evaluates:
    1. **Sentence complexity & length**: Flags individual sentences >28 words, average sentence length >22.5 words, or stacked colons/semicolons.
    2. **Stiff textbook phrasing & unexplained jargon**: Flags encyclopedic disclaimers (`"studies haven't shown"`, `"scientists infer"`, `"referred to as"`) and dense 4+ syllable technical terms lacking plain-English context cues.
    3. **Disconnected fact-list writing & abrupt transitions**: Flags additive trivia chains (`"Furthermore..."`, `"X also..."`) and unlinked sentences that share neither discourse connectors nor rolling-window topic stems with preceding sentences.
    4. **Repetitive phrasing**: Flags consecutive identical sentence openings and repeated multi-word content trigrams.
    5. **Narrative progression**: Flags delayed payoff filler in sentence 2 and weak/hedged endings.
    6. **Spoken duration & TTS number formatting**: Estimates spoken duration (`estimate_spoken_duration_seconds`, targeting 36–65s for 110–150 words) and flags comma-formatted digits (`30,000`) that degrade TTS pronunciation.
  - When soft checks fail, `generate_script_step()` performs at most **one** targeted rewrite retry (`attempts <= 2`), passing the previous draft and specific quality issues to the LLM.

### 2. Separating Narrative Flow from Visual Scene Structure (`app/prompts/storyboard.md` & `app/steps/storyboard.py`)

- **Scenes as Visual Moments Over One Narrative**: The storyboard step treats the script as a single continuous spoken narrative and places 8–12 visual camera cuts (`scenes`) along that stream (`2.0–7.0s` / `5–17 words` per scene) while reproducing the script narration **verbatim**.
- **Cross-Scene Sentence Flow**: Scenes are not forced to start with a mini-introduction or end with a standalone thought. Multi-clause sentences (>17 words or covering two visual beats such as setup -> payoff) flow naturally across consecutive scenes at clean clause/phrase boundaries (`, and`, `, but`, `, while`, `, because`, participial clauses) without ever splitting mid-noun-phrase, mid-verb-phrase, or on dangling prepositions/conjunctions/articles.

### 3. Narrative Ending Refinement & Mystery Closure (`app/prompts/creative_direction.md` & `app/prompts/script.md`)

- **Central Curiosity Payoff**:
  - The script ending must fulfill the central curiosity established by the opening, concluding like the finished resolution of a story rather than an abrupt factual stop.
  - Reuses existing `NarrativePlan.audience_takeaway` and `NarrativePlan.resolution_payoff` schema fields.
- **Handling Known vs. Unresolved Topics**:
  - **Known mechanisms / resolved events**: Deliver the clear answer or lasting consequence directly and satisfyingly.
  - **Unresolved mysteries / open scientific puzzles**: Explicitly acknowledge that the mystery remains unsolved. Ground the conclusion by contrasting what evidence is known against what remains unanswered, framing leading competing explanations, or naturally inviting the viewer to contemplate the central question. Unsupported answers or fake resolutions are strictly prohibited.
- **Organic Viewer Reflection**: An open ending question to the viewer is welcome when it naturally strengthens the mystery or intellectual takeaway, but is never mandatory and must never degrade into engagement bait.

---

## Canonical Continuous Narration Architecture

Shorts Studio generates **one continuous narration audio file per video** rather than separate per-scene audio clips. Continuous narration is the **only** supported audio synthesis, rendering, and subtitle-alignment method.

### 1. Voiceover Step, Balanced Chunking & Kokoro Prosody (`app/steps/voiceover.py`, `app/voiceover/continuous.py`, `app/voiceover/kokoro.py`)

- **Script Collection**: `collect_narration_script(scenes)` joins all storyboard scene narrations in scene order (`index` 1..N) into a single continuous script while preserving sentence punctuation and scene associations.
- **Balanced Sentence Chunking (`split_script_into_chunks`)**:
  - Splits long scripts only at paragraph or sentence boundaries (default `max_words=65, max_chars=380`), keeping every chunk safely below Kokoro-82M's 510-phoneme window (`MAX_PHONEME_LENGTH = 510`, ~1 ONNX inference call per chunk).
  - Uses dynamic-programming balanced partitioning (`_partition_units_balanced`) so multi-chunk scripts divide into roughly equal sentence groups (e.g., `[62, 60]` or `[45, 44, 46]` words) instead of leaving short trailing orphan chunks (`<15 words`), which would otherwise shift Kokoro's length-indexed voice style vector (`voice[len(tokens)]`) and alter vocal timbre.
- **TTS Text Normalization (`normalize_text_for_tts`)**:
  - Normalizes text strictly for acoustic synthesis (without altering display or subtitle text):
    - Strips commas inside numbers (`30,000` -> `30000` so Kokoro says `"thirty thousand"` instead of `"thirty, zero zero zero"`).
    - Expands decimal points (`2.5` -> `2 point 5`) so periods inside numbers do not trigger sentence breaks.
    - Strips inline double quotes (`“...”`, `"..."`) which cause a ~240ms prosodic stall in Kokoro's tokenizer.
    - Normalizes em-dashes, en-dashes, ellipses, colons, and semicolons into natural comma/period pauses, and expands common abbreviations (`vs.`, `Dr.`, `mph`, `km/h`, `°F`, `°C`, `%`).
- **Preserving Natural Silence & Inter-Chunk Breath Pauses**:
  - `KokoroVoiceoverProvider._execute_generate` invokes `kokoro.create(..., trim=False)` so `kokoro_onnx` does not strip all leading/trailing silence via `librosa.effects.trim` before `trim_silence_samples()` runs.
  - `trim_silence_samples()` preserves `35ms` leading breath headroom and `110ms` (terminal `.!?`) / `80ms` (non-terminal) trailing decay with 5ms anti-click micro-fades.
  - When joining multiple chunks, `compute_inter_chunk_gaps()` and `concatenate_audio_segments()` insert a `240ms` sentence breath pause (`90ms` for clause boundaries) with a 3ms boundary taper, yielding a ~`300ms–385ms` inter-chunk pause that matches Kokoro's natural intra-chunk sentence pauses (`360ms–480ms`).
- **Canonical Storage**:
  - Saved to `<STORAGE_DIR>/<video_id>/audio/narration_<hash8>.wav`.
  - No per-scene WAV files (`scene_XX_<hash8>.wav`) are generated or written to disk.
- **Content-Addressable Reuse**:
  - Computes a 64-character SHA-256 `audio_hash` over `narration_script|provider|model|voice|speed|continuous_v1`.
  - Reuses the existing continuous WAV (`reused=True`) when `audio_hash` matches and the continuous WAV exists on disk (`size > 44` bytes).
- **Scene Timing Metadata**:
  - `estimate_scene_timings(scenes, total_duration)` computes proportional scene timing windows (`start_time`, `end_time`, `duration_seconds`, `timing_type="estimated"`) stored in `voiceover.items`.
  - These scene timing records do **not** contain a `"file"` field; they exist strictly to tell the downstream `render` step how long each scene's image should remain on screen and to help the `subtitles` step group aligned words into scene segments.

### 2. Canonical Audio API (`app/routers/videos.py`)

- **`GET /videos/{video_id}/audio`**:
  - Serves the canonical continuous narration WAV file (`audio/wav`) for the video.
  - Enforces authentication, channel ownership, and `STORAGE_DIR` path-traversal protection.
  - Returns `ETag: "<audio_hash>"` and `Cache-Control: private, no-cache`.

### 3. Video Rendering Step (`app/steps/render.py`)

- **Preconditions**: Requires `voiceover` step output to provide `audio_file` pointing to a valid continuous narration WAV on disk. Missing `audio_file` raises a `PipelineError`.
- **Two-Stage Continuous Render Pipeline**:
  1. **Per-Scene Video-Only Segments**: Renders each scene image (`scene_01.png` .. `scene_NN.png`) into an silent H.264 `.mp4` segment using AI-directed Ken Burns camera motion (`app/animation/`) for that scene's allocated duration (`duration_seconds`).
  2. **Unified Continuous Audio Muxing**: Concatenates all silent video segments via FFmpeg `concat` demuxer and muxes the single continuous narration WAV (`-i <continuous_audio.wav> -c:v copy -c:a aac -b:a 192k -ar 44100 -ac 2 -shortest`) into `<video_id>/final_video.mp4`.
- Sets `"audio_source": "continuous"` in `render` output metadata.

### 4. Subtitle Alignment & Burn-In Step (`app/steps/subtitles.py` & `app/subtitles/acoustic.py`)

- **Preconditions**: Requires both `render` (`final_video.mp4`) and `voiceover` (`audio_file` continuous WAV) to be present on disk.
- **Forced Alignment Against Complete Narration**:
  - `AcousticSubtitleProvider.generate(scenes, continuous_audio_path=cont_abs)` runs offline Vosk speech recognition + dynamic-programming script alignment (`align_script_with_vosk`) across the single continuous narration WAV.
  - Produces exact word-level timestamps (`WordTimestamp(text, start, end, confidence)`) with `"timing_source": "forced_alignment"`.
  - Partitions the aligned words back into scene-indexed `SubtitleSegment` objects and derives accurate scene `start_time`, `end_time`, and `duration_seconds` from the aligned word boundaries (updating `voiceover.items` with `"timing_type": "aligned"`).
- **Subtitle Artifacts & Captioned Video**:
  - Writes `subtitles.json`, `subtitles.vtt`, `subtitles.srt`, and `subtitles.ass` under `storage/<video_id>/`.
  - Burns word-by-word highlighted ASS captions into `<video_id>/final_video_captioned.mp4`.

---

## Removed Legacy Per-Scene Audio Functionality

The obsolete per-scene audio architecture has been completely removed from the backend:

1. **Removed Per-Scene Audio Slicing**:
   - Deleted `slice_scene_audio()` from `app/voiceover/continuous.py` and `app/voiceover/__init__.py`.
   - Removed per-scene WAV file creation (`<video_id>/audio/scene_XX_<hash8>.wav`) and `"file"` attributes on `voiceover.items` in `app/steps/voiceover.py`.
2. **Removed Per-Scene Audio Endpoint**:
   - Removed `GET /videos/{video_id}/audio/{index}` (`get_scene_audio`) from `app/routers/videos.py`.
3. **Removed Legacy Per-Scene Render Fallback**:
   - Removed the `else` fallback branch in `app/steps/render.py` that probed per-scene WAV files, encoded per-scene audio tracks, and concatenated AV clips.
4. **Removed Legacy Per-Scene Waveform Subtitle Alignment**:
   - Removed `_align_scene_audio()` and the `scene_waveform` per-scene fallback loop from `app/subtitles/acoustic.py`.
   - Removed the per-scene file hashing fallback in `_compute_alignment_hash()` in `app/steps/subtitles.py`.
5. **Removed Obsolete Verification Scripts**:
   - Deleted `scripts/verify_phase_b_edge_cases.py`, `scripts/verify_pipeline_voiceover.py`, and `scripts/run_real_render.py`.

---

## Phase 1D: Narrative Storytelling & Adaptive Duration Architecture

### 1. Adaptive Video Duration Configuration (`app/models.py`, `app/schemas.py`, `app/steps/duration.py`)

- **Video Model & Schema**:
  - `duration_mode`: `"auto"` (default) or `"manual"`.
  - `target_duration`: Integer seconds in `[30, 180]` (required when `duration_mode == "manual"`, `None` for `"auto"`).
  - Migration file: `alembic/versions/d4a8e21c3b70_add_duration_fields_to_videos.py`.
- **Duration Resolution Order (`resolve_video_target_duration`)**:
  1. **Manual User Configuration**: `video.duration_mode == "manual"` with `video.target_duration` always takes absolute precedence over AI recommendations.
  2. **Creative Direction Canonical Output**: `creative_direction.resolved_target_duration` or `creative_direction.recommended_duration_seconds` passed strictly from current pipeline execution state.
  3. **Strict Invalidation & Anti-Stale Protections**: Never inspects historical `video.steps` for previous step runs, ensuring reruns, rollbacks, and revisions cannot consume outdated duration state.
  4. **Fail-Closed Downstream Generation**: Script and Storyboard generation in 8-step videos require a valid resolved duration (`require_resolved=True`) and will raise `PipelineError` rather than silently defaulting to 60s.
  - Note: Legacy heuristics and implicit regex extraction from topic, description, or channel settings have been completely removed.
- **Dynamic Word Budget Calculation (`calculate_word_budget_for_duration`)**:
  - Dynamic speech pacing accounting for base speaking rate (~2.3 WPM net of pauses) and channel-configured TTS `speaking_speed`:
    - 30s: 60–85 words (at 1.0x speed)
    - 45s: 90–120 words
    - 60s: 115–155 words
    - 90s: 180–235 words
    - 120s: 240–310 words
    - 180s: 380–495 words

### 2. Story-Driven Creative Direction (`app/prompts/creative_direction.md` & `app/steps/creative_direction.py`)

- **Version**: `creative-direction-v5`.
- **Narrative Archetypes & Flexibility**: Story-driven structures replace formulaic templates. Narrative stages and pacing allocations serve as flexible guidance. Simple topics or direct explainers do not require artificial tension, manufactured conflict, or forced philosophical endings. Direct storytelling and simple explanations remain fully valid.
- **Removed Unconsumed Fields**: `emotional_progression` has been removed from `CreativeDirectionOutput` schema and prompts, eliminating unconsumed overhead.
- **Factual Integrity on Sensory Details**: When sensory scene-setting or hypothetical viewpoints are used, they must ground documented reality without introducing unsupported factual claims, fake events, or fabricated quotes.
- **Narrative Plan**: High-level flexible planning guidance (`narrative_perspective`, `opening_situation`, `information_revelation_strategy`, `story_progression`, `audience_takeaway`, `resolution_payoff`) without rigid stage count quotas.
- **Creative Constraints**: Made strictly optional (0 to 3); empty `creative_constraints = []` is fully valid when standard guidelines suffice.
- **Duration Recommendation**: Evaluates topic complexity to propose `recommended_duration_seconds` and `duration_rationale` (or respects manual duration in `resolved_target_duration`).

### 3. High-Retention Narration & Script Quality (`app/prompts/script.md` & `app/steps/script.py`)

- **Version**: `script-v3`.
- **Narrative Progression Across Scenes (Removal of Rules 17 & 66)**:
  - Eliminated micro-level sentence restrictions ("Each sentence must introduce new progression" and "Every sentence must advance the narrative").
  - Narrative progression is evaluated across the overall scene arc, explicitly encouraging atmospheric scene-setting, sensory grounding, and physical texture.
- **Channel Settings Filtering**:
  - `build_script_prompt()` filters out conflicting artistic instructions from `channel_settings` using `filter_conflicting_channel_settings()` to ensure raw 3D visual styles never leak into spoken narration.
- **Prompt Simplification**:
  - Eliminated triple-repeated prompt blocks in `build_script_prompt()` (`### Conversational Voice Requirement` and duplicate `## Instructions`).
  - Removed obsolete angle enum selection rules and recent-angles de-duplication from script prompts.
- **Schema Simplification (`ScriptOutput`)**:
  - Removed unconsumed `angle` field; `format_archetype` from Creative Direction governs angle.
  - Removed `hashtags` completely (zero product consumers).
  - Removed `model_config = ConfigDict(extra="ignore")` from `CreativeDirectionOutput` and `ScriptOutput`.
  - Made `claims_to_verify` optional metadata (`Field(default_factory=list)`) for auditing without failing validation or triggering retries.
- **Flexible Openings & Payoffs**:
  - Allows single punchy sentences or multi-sentence atmospheric cold opens without arbitrary 50-word ceilings.
  - Scene-setting phrases such as `"Imagine"` or `"Picture this"` are explicitly permitted for sensory grounding.
  - Removed mandate for an immediate scientific explanation in sentence 2; tension, mystery, and stakes are encouraged to breathe.
  - Endings can be simple, surprising, emotional, historical, or intellectual depending on the topic.
- **Streamlined Code Validators (`evaluate_script_quality` & `validate_script_soft_checks`)**:
  - Removed unreliable heuristics and arbitrary thresholds:
    - Syllable-based jargon detector (`_count_syllables() >= 4` and `EVERYDAY_MULTISYLLABLE_ALLOWLIST`).
    - Inter-sentence transition cohesion check (`SENTENCE_COHESION_MARKERS` and stem overlap).
    - Catalog opener detector based on `"Additionally"` / `"Furthermore"` / `"also"`.
    - Second-sentence filler (`DELAYED_PAYOFF_REGEX`) and deflated question regex (`DEFLATED_HOOK_REVEAL_REGEX`).
    - Fixed 28-word sentence length and 22.5-word average sentence thresholds.
    - Fixed 50-word hook ceiling.
    - Repetitive leading sentence subject check.
    - Subjective weak-ending check (`WEAK_ENDING_REGEX`).
  - Retained core safeguards:
    - Production-note / backstage leakage check (`META_INSTRUCTION_LEAK_REGEX`).
    - Genuine accidental duplication check (preserves intentional narrative parallelism / rhetorical emphasis).
    - Epistemic calibration (dogmatic overclaiming check) and redundant meta-summary check.
    - Hook match check (`narration` must begin verbatim with `hook`).
- **TTS Normalization & Formatting Safety**:
  - Verified Kokoro synthesis, text normalization (`normalize_text_for_tts`), balanced chunking, and Vosk acoustic alignment.
  - Ordinary spoken punctuation (colons, semicolons, dashes, ellipses, quotes, comma-formatted digits) is safely normalized into natural pauses and spoken numbers by the voice pipeline.
  - Full script regeneration retry is NEVER triggered for safely normalizable punctuation.
  - Objective technical failures are strictly reserved for unrenderable content: missing narration, bracketed directions/parentheses `[...]`/`(...)`, markdown formatting (`*`, `#`, `` ` ``), emojis, internal production instruction leakage, and significant duration/word deviation (> 25% off bounds).
- **Adaptive Duration Consistency & Primary Measure**:
  - `estimate_spoken_duration_seconds()` is the primary duration quality measure, with word count as supporting guidance.
  - Factors `voice_speed` into word rate, syllable rate, and sentence pause allowances consistently across duration budgeting and estimation.
  - Duration is treated as an approximate storytelling budget; minor deviations remain advisory warnings.
- **Objective Retry Policy & Diagnostic Isolation**:
  - Automatic retry (`attempts = 2`) is gated strictly on objective technical failures; subjective warnings never trigger retries.
  - When retry triggers, Attempt 1 draft, triggering reasons, and full provider telemetry are stored in `attempts_history`.
  - Attempt 2 is strictly re-validated; if Attempt 2 fails objective technical validation, it raises `LLMError` so invalid drafts can never silently become authoritative narration or enter downstream generation.

### 4. Downstream Adaptive Scaling (`app/steps/storyboard.py`, `app/steps/render.py`, `app/steps/subtitles.py`, `app/subtitles/acoustic.py`)

- **Adaptive Scene Scaling**:
  - Replaced hardcoded 8–12 scene limit with dynamic range without arbitrary caps:
    `min_scenes = max(5, int(math.floor(dur / 7.5)))`
    `max_scenes = max(min_scenes + 3, int(math.ceil(dur / 4.0)))`
    (Maintains 8 to 13 scenes for standard 60s videos, while scaling naturally from 5 scenes at 30s to 24–45 scenes at 180s).
- **Duration-Aware Timeouts**:
  - Video rendering (`app/steps/render.py`): `max(300.0, continuous_duration * 3.0 + 60.0)` seconds.
  - Subtitle burning (`app/steps/subtitles.py`): `max(300.0, continuous_duration * 2.0 + 60.0)` seconds.
  - Acoustic alignment (`app/subtitles/acoustic.py`): timeout scaled to 120.0s for long continuous audio.

### 5. Phase 1E: Adaptive Visual Pacing & Canonical Beat Architecture (`app/prompts/storyboard.md`, `app/steps/storyboard.py`, `app/steps/images.py`, `app/steps/render.py`)

- **Separation of Narrative Scenes and Visual Beats**:
  - **Narrative Scenes (`SceneInput`)**: Represent narrative context, thematic grouping, and spoken narration slices. Scene-level shot-specific fields (`shot_type`, `camera_angle`, `focal_point`, `visual_technique`, `image_prompt`) have been completely removed (`model_config = ConfigDict(extra="ignore")`). `visual_intent` represents the scene's overarching narrative intent.
  - **Visual Beats (`visual_beats: list[VisualBeat] = Field(default_factory=list)`)**: The canonical and sole source of shot-specific visual planning, framing (`shot_type`), perspective (`camera_angle`), focal points, visual techniques, and image generation prompts (`image_prompt` / `visual_description`).
  - Every scene must contain an explicit, non-empty `visual_beats` array in production execution. Empty or missing `visual_beats` arrays strictly raise `PipelineError` in downstream image generation and fail soft validation with actionable errors.
  - Removed silent 1:1 fallback synthesis in `normalize_scene_visual_beats` and `images.py`.
- **Adaptive Visual Storytelling & Prompt Rewrite (`storyboard-v7`)**:
  - Removed fixed 8–12 scene clamps, fixed 2.0–7.0s scene duration limits, and any implied 4.5s atmospheric hold ceiling.
  - Instructs the LLM to plan dynamic visual pacing (~2.5–3.5s exploratory pacing per shot), allowing shorter reveals for quick cues and longer holds when appropriate.
  - Encourages multiple visual beats per scene/sentence to advance visual narrative alongside narration (e.g., action followed by consequence, character reaction, evidentiary objects, scale shifts, physical mechanisms, environmental progression).
  - Preserves visual style authority, 8 canonical visual intents, 5 canonical techniques, and Video Bible entity bindings.
- **Unified Beat Generation & Exact Beat Identity (`app/steps/images.py`, `app/steps/render.py`)**:
  - Eliminated duplicate generation loops: all beats (Beat 1 to Beat N) iterate through a single unified sequential loop.
  - **Render Beat Image Resolution**: Fixed scene-index overwrite bug in `render.py` where `valid_images[scene_idx]` was overwritten by later beats; Beat 1 remains the scene anchor while `_resolve_beat_image` accurately matches exact beat identity by `id`, `beat_id`, or `(scene_idx, beat_order)`, properly detecting distinct images and supporting cross-scene image reuse via `source_image_id`.
  - Contiguous frame allocation with zero gaps, zero overlaps, and exact timeline muxing verified across multi-beat scene compositions.
- **Validation & Retry Simplification**:
  - Obsolete scene-count checks and scene-duration clamps removed.
  - Cinematic hold warnings (>4.0s holds on a single beat), camera repetitions, and visual keyword repetitions are marked `[Advisory]` (informational, non-regenerating).
  - Objective validation (empty/missing `visual_beats`, invalid techniques/intents, verbatim narration mismatch) remains strictly actionable and triggers LLM retry.
- **Resource Safety & Long Video Scaling**:
  - Increased `image_max_unique_per_video: int = 75`.
  - Increased `image_max_per_video: int = 75`.
  - Increased `image_max_generation_attempts: int = 100`.
  - Pre-flight budget check verifies planned unique images before any provider call is made.

### 6. Phase 1E: Production Contract Corrections & Authoritative Invariants (`app/routers/videos.py`, `app/steps/storyboard.py`, `app/pipeline.py`, `app/config.py`)

- **Exact Beat Image Retrieval (`GET /videos/{video_id}/images/beats/{beat_id}`)**:
  - Uniquely serves visual beat images by exact beat identity (e.g., `beat_1_1`, `beat_1_2`), supporting multiple distinct visual shots within the same scene.
  - Supports explicit image reuse: if a beat specifies `source_image_id`, the endpoint inspects the storyboard and serves the referenced source beat image.
  - Strict security & error handling:
    - Never returns a sibling beat's image when the requested beat image is missing or failed.
    - Returns `404` for missing/failed beats or unknown beat IDs.
    - Returns `409 Conflict` if the `images` step is stale.
    - Enforces user channel ownership (`404` for non-owned videos) and path traversal protection (`403 Forbidden` if file resolves outside `STORAGE_DIR`).
  - Backward compatibility: `GET /videos/{video_id}/images/{index}` is preserved and serves the scene anchor image (prioritizing Beat 1, `order == 1`).
- **Authoritative Narration Protection (`validate_storyboard_narrative_and_beats`)**:
  - Storyboard edit (`update_step_content`) and approval (`approve_step`) strictly validate that combined scene narrations match authoritative `script.narration` verbatim and in exact order.
  - When beats define `narration_text`, beat narrations within each scene must concatenate verbatim to reproduce the scene's narration, and across all scenes reproduce `script.narration`.
  - Manual edits or tampered payloads altering narration text are rejected with actionable `PipelineError`. Narration cannot be altered downstream to corrupt Kokoro continuous voiceover audio synthesis.
- **Invalid Storyboard Rejection & Zero Fallback Synthesis**:
  - Every scene must contain a non-empty `visual_beats` array containing valid beat objects with a non-empty `id`.
  - Storyboard generation, manual editing, approval, and image generation (`generate_images_step`) strictly reject missing, empty, or malformed visual beats.
  - Zero fallback beat synthesis exists anywhere in production or testing paths.
- **Storyboard Token Budget Architecture**:
  - Configured `llm_max_output_tokens_storyboard: int = 32768` (and base `llm_max_output_tokens: int = 16384`) in `app/config.py`.
  - Router (`app/llm/router.py`) resolves task-specific max output tokens (`llm_max_output_tokens_{task}`).
  - Resolves token truncation risk for long storyboards (30s, 90s, 120s, 180s) requiring up to ~28,000 output tokens.
  - Added `last_attempt_output_tokens` in storyboard metadata to clearly disambiguate single-attempt output sizes from cumulative multi-attempt tokens.

---

## Phase 2B: Canonical Motion Architecture & Legacy Cleanup

### 1. Canonical Beat-Level Motion Schema (`app/schemas.py` & `app/animation/types.py`)

Camera motion is configured exclusively at the granular `VisualBeat` level via `BeatMotionPlan`, completely removing legacy scene-level animation:

```python
class BeatMotionPlan(BaseModel):
    movement: MotionMovementType = "push_in"      # push_in, pull_out, pan_left, pan_right, pan_up, pan_down, drift, static
    intensity: MotionIntensity = "subtle"         # subtle, moderate, dramatic
    focal_x: float = Field(default=0.50, ge=0.0, le=1.0)
    focal_y: float = Field(default=0.42, ge=0.0, le=1.0)
```

- **Canonical Movements**:
  - `push_in`: Smooth forward zoom toward focal anchor. Default for cinematic and narrative shots.
  - `pull_out`: Smooth backward zoom revealing wider environment context.
  - `pan_left`: Horizontal camera pan moving right-to-left across the frame with automatic overscan scaling.
  - `pan_right`: Horizontal camera pan moving left-to-right across the frame with automatic overscan scaling.
  - `pan_up`: Vertical tilt/pan moving bottom-to-top across the frame.
  - `pan_down`: Vertical tilt/pan moving top-to-bottom across the frame.
  - `drift`: Subtle diagonal camera movement with micro-zoom for organic atmospheric liveliness.
  - `static`: Stationary hold locking zoom scale to `1.000` and fixing viewport center. Required for diagrams, blueprints, schematics, and cutaway graphics.
- **Subtitle Safe Zone Enforcement (`safe_focal_y`)**:
  - Property `safe_focal_y` and validation clamp vertical anchor $y \le 0.68$ (`SUBTITLE_SAFETY_MAX_Y`).
  - Viewports never zoom into or center inside the lower 32% reserved for captions and subtitles.
- **Motion Intensity Calibration**:
  - Base zoom deltas: `subtle: 0.050`, `moderate: 0.070`, `dramatic: 0.120`.
  - Base pan deltas: `subtle: 0.030`, `moderate: 0.050`, `dramatic: 0.080`.
  - At `subtle` intensity and `motion_scale = 1.0`, end zoom is `1.050`, exactly matching the Mary Celeste Phase 1 Ken Burns benchmark.
- **Style `motion_scale` Applied Exactly Once**:
  - Multiplier from visual style render profile (e.g., `0.6` for stickman, `0.8` for stylized 2D, `1.0` for cinematic 3D) is applied during `resolve_beat_motion_plan`. Scales and coordinates are strictly clamped within `[1.00, 1.15]` to prevent blur or extreme distortion.

### 2. Phase 2C Intelligent Cinematic Motion Planning

- **Separation of Concerns for Composition & Camera Planning**:
  - `focal_point` (textual description on `VisualBeat`): The story subject viewers should observe.
  - `focal_x`, `focal_y` (optional normalized floats on `BeatMotionPlan`): Planned coordinates in `[0.0, 1.0]`. When omitted, `resolve_beat_motion_plan` uses deterministic safe framing defaults (`DEFAULT_SUBJECT_X = 0.50`, `DEFAULT_SUBJECT_Y = 0.42`), keeping the subject safely centered above the subtitle zone.
  - **Preserving Intentional Subject Framing**: Removed the artificial unconditional vertical clamp at `0.68`. Intentional framing within operational margins `[0.05, 0.95]` is honored without displacing subjects.
- **Directional Monotonicity & Center-Offset Formulation**:
  - Fixed directional inversion defects in pan and drift calculations. All movements use a bounded center-offset formula around $x_{center} = \min(0.95 - D/2, \max(0.05 + D/2, fx))$:
    - `pan_left`: Viewport strictly moves right-to-left ($start\_x > end\_x$) across all focal coordinates ($0.10 \le fx \le 0.90$).
    - `pan_right`: Viewport strictly moves left-to-right ($start\_x < end\_x$) across all focal coordinates.
    - `pan_up`: Viewport strictly moves bottom-to-top ($start\_y > end\_y$, $Y$ decreases) across all focal coordinates.
    - `pan_down`: Viewport strictly moves top-to-bottom ($start\_y < end\_y$, $Y$ increases) across all focal coordinates.
    - `drift`: Diagonal movement ($start\_x < end\_x, start\_y > end\_y$) with gentle zoom ($1.02 \to 1.05$).
    - `static`: Stationary hold ($1.000$, zero drift, zero scale change).
- **Explicit Motion Decision Enforcement**:
  - `movement` and `intensity` are required on `BeatMotionPlan` with no silent defaults.
  - When visual beats omit motion decisions, `validate_storyboard_soft_checks` flags them as actionable issues, triggering the existing bounded retry loop with the LLM.

### 3. Completed Legacy Cleanup

The following obsolete components, dead branches, and brittle heuristics have been completely removed:
1. **Scene-Level Animation**: Deleted `AnimationPlanInput`, `scene.animation`, `SceneInput.camera`, and `plan_scene_animation`.
2. **Regex-Based Semantic Focal Point Heuristics**: Deleted string-matching heuristics (`_infer_semantic_focal_point`) that guessed coordinates from prompt keywords. Replaced by explicit beat motion coordinates.
3. **Broken Camera Plan Lookups**: Deleted legacy `beat.get("camera_plan")` dictionary lookups. Replaced by `beat.motion: BeatMotionPlan`.
4. **Virtual Crop Feasibility Engine**: Deleted obsolete parent-scene crop planning logic (`evaluate_beat_crop_feasibility`, `plan_beat_camera_motion`, `evaluate_scene_beats_crop_plan`, and associated constants). Retained purely mathematical `calculate_portrait_crop` and `CropRegion`.
5. **Legacy Scene-Only Render Fallback**: Deleted legacy scene-only fallback rendering branches in `render.py`. Rendering fails closed with `PipelineError` if visual beats are missing or unallocatable.
6. **Alternating Zoom Heuristics**: Removed artificial modulo/alternating zoom direction selection across scenes.
7. **Unified Pipeline Exceptions (`app/exceptions.py`)**: Created centralized `PipelineError` in `app/exceptions.py`, re-exported via `app.pipeline`, eliminating circular import hazards across steps.

---

## Frontend Cleanup Requirements (Separate Frontend Task)

When updating the frontend repository to match this backend cleanup:

1. **Remove Calls to `GET /videos/{video_id}/audio/{index}`**:
   - This endpoint has been removed and now returns `404`.
2. **Use `GET /videos/{video_id}/audio` Exclusively**:
   - Render a single unified audio player for the voiceover step using `GET /videos/{video_id}/audio` (or the `audio_file` metadata field on `step.output.voiceover`).
3. **Stop Expecting `item.file` on `voiceover.items`**:
   - Entries in `step.output.voiceover.items` still provide `index`, `scene_id`, `status`, `narration`, `start_time`, `end_time`, `duration_seconds`, and `timing_type` (useful for displaying scene text and time ranges like `0.00s – 3.42s`), but no longer include per-scene `file` paths.
   - If the frontend offers "play scene", seek the single continuous `<audio>` element to `item.start_time` and pause at `item.end_time`.
4. **Phase 1D Video Creation & Duration Controls**:
   - Add duration controls to `CreateVideoDialog`:
     - Mode Selector: `Automatic` (default) vs `Custom Duration`.
     - Target Duration Picker (active when mode is `Custom`): Preset pills (`30s`, `45s`, `60s`, `90s`, `120s`, `180s`) or slider/stepper within `[30, 180]`.
     - Request payload: `{ topic, visual_style_id, duration_mode: "auto" | "manual", target_duration: number | null }`.
5. **Phase 1D.7 Schema Alignment**:
   - In Creative Direction interfaces (`types/video.ts`):
     - Remove `emotional_progression` (no longer emitted by backend).
     - Ensure `creative_constraints` accepts empty array `[]`.
     - Render `narrative_plan` with high-level fields (`narrative_perspective`, `opening_situation`, `information_revelation_strategy`, `story_progression`, `audience_takeaway`, `resolution_payoff`).
   - In Script interfaces:
     - Remove `angle` and `hashtags` (no longer emitted by backend).
     - Treat `claims_to_verify` as optional array.
6. **Phase 1E Storyboard & Beat Architecture Alignment**:
   - In Storyboard interfaces (`types/video.ts`):
     - Expect shot-specific visual direction (`shot_type`, `camera_angle`, `focal_point`, `visual_technique`, `visual_intent`, `image_prompt` / `visual_description`) exclusively on `visual_beats: VisualBeat[]`.
     - `SceneInput` represents narrative context and narration grouping only; deprecated shot-specific fields on the scene root are no longer emitted.
     - UI timeline and scene display components should render multiple visual beat cards/frames per scene where applicable.
7. **Phase 1E Contract Correction: Exact Beat Image Retrieval**:
   - In `AuthenticatedImage.tsx` and Storyboard view components:
     - Request `/api/videos/${videoId}/images/beats/${beat.id}` instead of `/api/videos/${videoId}/images/${sceneIndex}` when rendering visual beat images.
     - For scenes with multiple beats, each beat card displays its own exact image.
8. **Phase 1E Contract Correction: Synchronized Narration Edits**:
   - In `StoryboardStep.tsx` / `updateBeatInScene`:
     - When editing `beat.narration_text`, ensure `scene.narration` is updated to exactly match the concatenated beat texts, and the overall script narration remains intact. Backend rejects non-verbatim updates with `400/500 PipelineError`.
9. **Phase 1E Contract Correction: Explicit Visual Beat Warnings**:
   - In `StoryboardStep.tsx` / `hasVisualBeats`:
     - Do not hide the visual beats panel when beats are empty. Display an explicit error banner indicating that visual beats are missing and require regeneration.
10. **Phase 2B & 2C Canonical Motion Architecture Alignment**:
    - In Storyboard interfaces (`types/video.ts`):
      - Replace deprecated `scene.animation` and `beat.camera` with `beat.motion: BeatMotionPlan`.
      - `BeatMotionPlan` fields:
        - `movement: "push_in" | "pull_out" | "pan_left" | "pan_right" | "pan_up" | "pan_down" | "drift" | "static"` (REQUIRED, no silent fallback).
        - `intensity: "subtle" | "moderate" | "dramatic"` (REQUIRED, no silent fallback).
        - `focal_x?: number | null` (OPTIONAL normalized X coordinate in `[0.0, 1.0]`, defaults to safe center `0.50` when omitted).
        - `focal_y?: number | null` (OPTIONAL normalized Y coordinate in `[0.0, 1.0]`, defaults to safe anchor `0.42` when omitted).
      - In Storyboard edit view: update camera motion controls to edit individual visual beats rather than entire scenes.
      - Safe focal framing: intentional subject framing across `[0.05, 0.95]` is preserved without unconditional clamping to 0.68.
      - Mathematical non-inverting pans: horizontal, vertical, and diagonal camera movements maintain monotonic direction across all focal coordinates without clipping.
11. **Phase 2D.1 Corrected Coordinate Mathematics & Cinematic Pan/Drift Execution**:
    - **Coordinate Unit Unification**: `AnimationPlan` `start_x, end_x, start_y, end_y` are strictly normalized viewport center coordinates in `[0.0, 1.0]`.
    - **Elimination of Pan Damping Bug**: `build_ffmpeg_zoompan_filter` computes top-left crop positions via `clip(iw * x_pos - (iw / (2 * zoom)) + 0.5, 0, iw - iw/zoom)` instead of double-scaling by the tiny margin `(iw - trunc(iw/zoom)) * x_pos`.
    - **Actual Displacement**: Horizontal pans achieve 26px (subtle), 44px (moderate), and 75px (dramatic) displacement on 1080x1920 portrait frames; vertical pans achieve 80px displacement; drift exhibits genuine diagonal translation (~33px horizontal, ~39px vertical).
    - **Damped Short Shots**: Shots with `duration < 2.0s` scale translation velocity via `min(1.0, max(0.4, duration / 2.0))` to prevent whip-pan sensations.
    - **Pixel-Perfect Zero Motion**: `motion_scale = 0.0` and explicit `static` movement produce mathematical zero displacement (dx=0.0px, dy=0.0px, correlation=1.000).
12. **Phase 2E.1 Motion-Only Editing, Selective Invalidation & Contract Enforcement**:
    - **Change Classification (`classify_storyboard_changes`)**: Evaluates validated authoritative content before and after edits on `PATCH /videos/{video_id}/steps/storyboard` to distinguish `no_op`, `motion_only`, and `non_motion`. Never relies on client headers or untrusted query parameters. Checks all non-motion fields: beat IDs, count, order, shot_type, camera_angle, textual focal_point, visual_technique, visual_intent, visual_purpose, visual_description, image_prompt, final_prompt, image_strategy, source_image_id, entity_bindings, character_state, environment_state_override, transition_from_previous, continuity_intent, foley_cues, timing fields, narration, scene metadata, and style configuration.
    - **Selective Invalidation**: When an edit only affects `VisualBeat.motion` (movement, intensity, focal coordinates, motion scale):
      - **Images & Voiceover**: Status (`done`) and asset outputs (image files, prompt hashes, WAV files, speech alignment caches) are completely preserved. Never triggers prompt recomposition or image/TTS regeneration.
      - **Safety Against Promotion**: Upstream steps that were previously `stale` or `failed` are never promoted to `done`.
      - **Render & Subtitles**: Invalidated to `stale`; `video.output_path` and `captioned_video_path` are cleared.
      - **Active Job Supersession**: Active/queued background jobs for `render` and `subtitles` are cancelled immediately upon motion-only edit.
      - **Upstream Active Job Fencing**: If an upstream job (`script`, `storyboard`, `images`, `voiceover`) is running or queued, storyboard edits are rejected with `PipelineError` to prevent race conditions.
    - **Worker Concurrency, Lease-Token & Publication Fencing**:
      - `update_step_content` and `rollback_step` acquire an exclusive row lock via `acquire_video_publication_lock(db, video.id)`.
      - Background worker jobs use atomic lease tokens (`lease_token`), lease expiration (`lease_expires_at`), and step generation fencing (`generation_token`).
      - In replacement scenarios (Worker A begins render -> motion edit cancels Job A and marks render `stale` -> replacement Worker B starts Job B -> Worker A finishes): Worker A fails the publication check (`job.lease_token != active_lease`, `step.generation != active_generation`, or `step.status != "running"`), and its temporary rendered files are discarded without overwriting database records or final video paths.
    - **Complete Removal of Silent Motion Defaults**:
      - Silent motion synthesis (`static` or `push_in/subtle`) has been completely eradicated across generation, normalization, editing, rollback, and rendering paths.
      - Every visual beat must explicitly provide valid `movement` and `intensity`. Missing or malformed motion fails closed.
      - Storyboard LLM generation enforces `require_motion=True`; missing motion triggers objective validation retry, failing closed if retries are exhausted.
      - Render step strictly rejects visual beats missing `motion`, raising `PipelineError`.
    - **Complete Removal of Obsolete Ken Burns Fallback**:
      - `build_fallback_ken_burns_filter` has been completely deleted from `app/animation/renderer.py` and `app/animation/__init__.py`.
      - `build_ffmpeg_zoompan_filter` strictly requires `AnimationPlan` (`plan is not None`), raising `ValueError` rather than silently defaulting to zoom-in.
    - **Exact Focal Coordinate Reference Space & Frontend Mapping**:
      - **Canonical Reference Space**: Scaled and center-cropped 9:16 portrait canvas ($2160 \times 3840$ intermediate before `zoompan`). Coordinates $(focal\_x, focal\_y)$ are normalized to $[0.0, 1.0] \times [0.0, 1.0]$ with top-left origin $(0.0, 0.0)$ and bottom-right $(1.0, 1.0)$. Safe anchor default is $(0.50, 0.42)$.
      - **Frontend Mapping — `object-fit: cover` in 9:16 Container**:
        $$focal\_x = \frac{x_{click}}{w_{container}}, \quad focal\_y = \frac{y_{click}}{h_{container}}$$
      - **Frontend Mapping — `object-fit: contain` or Uncropped Source ($1024 \times 1536$)**:
        The uncropped image has aspect ratio $2/3 \approx 0.6667$. The 9:16 render canvas ($9/16 = 0.5625$) covers horizontal fraction $\frac{0.5625}{0.6667} = 0.84375$ of the image, with $7.8125\%$ ($80\text{px}$) cropped from both left and right edges.
        With normalized click coordinates $u = \frac{x_{click}}{w_{image}}$ and $v = \frac{y_{click}}{h_{image}}$:
        $$focal\_x = \min\left(1.0, \max\left(0.0, \frac{u - 0.078125}{0.84375}\right)\right), \quad focal\_y = v$$
        *Worked Example*: Clicking the subject's face at $(x, y) = (512, 645)$ on a $1024 \times 1536$ image ($u = 0.50, v = 0.42$):
        $$focal\_x = \frac{0.50 - 0.078125}{0.84375} = \frac{0.421875}{0.84375} = 0.50, \quad focal\_y = 0.42$$
        Clicking the left visible crop edge at $x = 80\text{px}$ ($u = 0.078125$) maps to $focal\_x = 0.0$.
        Clicking the right visible crop edge at $x = 944\text{px}$ ($u = 0.921875$) maps to $focal\_x = 1.0$.
13. **Phase 2F Production Integrity Verification & End-to-End Video Evaluation**:
    - **Benchmark Video ID**: `fb87c8cf-f8ad-47e3-bbc3-4860e4929eee` (*The Day a City Was Flooded by Molasses*), generated strictly via FastAPI REST API and PostgreSQL `QueueWorker`.
    - **First-Pass Generation Success**: 100% completion across all 8 pipeline steps with 0 queue failures, 0 dead-letter jobs, 0 image generation retries (16/16 first-pass successes on `gpt-image-2`), and 0 pipeline errors.
    - **Storyboard Generation Attempts**: Executed in single Job `74297ea0-aead-49bf-b55d-9fe341f862ec` with 2 internal LLM attempts (`gpt-6-luna`), consuming 13,883 input tokens and 22,662 output tokens (Attempt 1: 12,166 out; Attempt 2: 10,496 out) following soft-check advisory handling.
    - **Motion Provenance Verification**: Authoritative PostgreSQL database records match rendered FFmpeg animations with 100% fidelity across all 16 visual beats:
      - Beat 4 (`beat_3_1`, S3B1): Authoritatively planned and rendered as `push_in / subtle` ($1.000 \to 1.040$, 156 frames, 18.17s–23.37s).
      - Beat 8 (`beat_5_1`, S5B1): Authoritatively planned and rendered as `drift / subtle` ($1.020 \to 1.050$, 112 frames, 39.43s–43.17s).
      - Prior reporting discrepancies (where Beat 4 was described as drift and Beat 8 as push_in) were isolated documentation typos in earlier report drafts; the underlying database, image assignments, and FFmpeg filter chains executed the canonical plan flawlessly.
    - **Audio-Visual Timeline & Subtitle Containment**:
      - Total Duration: 88.167 seconds (2,645 frames at 30.0 fps), sample-synchronized with 88.156s Kokoro voiceover audio.
      - Vosk acoustic forced alignment accurately aligned all 221 spoken words across 8 scene segments.
      - Every word of spoken narration is 100% contained within the visual beat interval of its assigned beat image, with zero cross-beat spillover.
    - **Production Accounting**:
      - Total Cumulative Step Latency: 472.83s (7.88 minutes).
      - Total Production Cost: $0.802 USD ($0.640 for 16 images on `gpt-image-2` + $0.162 for LLM planning on `gpt-6-luna`). Local Kokoro TTS, FFmpeg rendering, and Vosk subtitling incurred $0.00 cloud cost.




