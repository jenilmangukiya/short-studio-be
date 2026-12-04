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
14. **Phase 3B.1 Self-Expanding Audio Library Foundation**:
    - **Long-Term Hybrid Audio Model**: Storyboard planning identifies music, ambience, and spot foley; the backend queries the shared local audio library first (`storage/audio_library`), reusing registered assets deterministically. If absent and `AUDIO_AUTO_DISCOVERY_ENABLED=true`, candidate audio is discovered, license-verified, downloaded, probed, and atomically registered into the shared library for permanent reuse across present and future videos.
    - **Environment Flag & Boundaries**:
      - `AUDIO_AUTO_DISCOVERY_ENABLED`: defaults to `false`. False enforces local-only resolution; true permits future provider discovery when local assets are absent.
      - Enabling discovery strictly prohibits paid purchases, paid API calls, and generative AI models. Local assets always take precedence.
      - Configurable library root: `AUDIO_LIBRARY_DIR` defaulting to `storage/audio_library`.
    - **Persistence & Zero Migrations**:
      - Uses file-based `catalog.json` with thread-safe POSIX advisory locking (`fcntl.flock` on `.catalog.lock` combined with `threading.RLock`) and atomic file replacement (`catalog.json.tmp.<uuid> -> catalog.json`).
      - Requires zero database migrations, preserving database schemas and transaction isolation.
      - An empty or absent audio library (`catalog.json` missing or empty) is completely valid and preserves 100% of existing narration-only continuous generation.
    - **Three-Tier Duplicate Prevention**:
      - Asset ID slug uniqueness (`DuplicateAssetIdError`).
      - Content SHA-256 checksum deduplication (`DuplicateContentError`).
      - Provider original asset ID deduplication (`DuplicateProviderAssetError`).
    - **Non-Destructive Audio Inspector (`app/audio/inspector.py`)**:
      - Probes technical metadata using `ffprobe` (duration, sample rate, channel count, format, size).
      - Measures EBU R128 integrated loudness (LUFS), sample peak (dBFS), and true peak (dBTP/dBFS) via `ffmpeg -af ebur128=peak=true+sample -f null -`.
      - Maintains a SHA-256 checksum-keyed probe cache (`.cache/inspector_cache.json`) to eliminate redundant probes on unchanged assets.
    - **Security & Licensing Gatekeeper (`app/audio/validator.py`)**:
      - Path traversal (`..`) and absolute path prevention.
      - Symlink security: symlinks resolving outside the library root trigger `UnsafePathError`.
      - Audio bounds: enforces positive duration, positive sample rate, valid channels, and valid loop points (`0 <= start_sec < end_sec <= duration`).
      - Strict Commercial Eligibility: assets with unverified, non-commercial, or unknown licenses are marked ineligible for automatic production selection (`eligible_only=True`).
15. **Phase 3B.2 Verified Audio Acquisition and Registration**:
    - **Total Populated Catalog**: 42 production-ready, commercially eligible audio assets registered into `storage/audio_library/` (10 Background Music, 10 Environmental Ambience, 22 Sound Effects) consuming 115.87 MB total disk footprint.
    - **Zero Cloud / API Acquisition Cost**: $0.00 spent. Sourced strictly through free, legitimate, permitted public domain and CC0 open repositories without paid APIs, scraping, or generative AI models.
    - **Reputable Provider Provenance**:
      - *US National Park Service (NPS) Sound Library*: 12 high-fidelity field recordings released under 17 U.S.C. § 105 (United States Government Works Public Domain).
      - *Wikimedia Commons*: 30 verified classical performance recordings, ambient environmental soundscapes, and foley effects dedicated into the Public Domain or under CC0 1.0 Universal.
      - *Deprecation Analysis*: FreePD.com was verified permanently closed (`FreePD.com - Site Closed`, 404 on direct mp3 endpoints); all acquisition plans were redirected to NPS and Wikimedia Commons via live MediaWiki Action API canonical resolution with polite rate-limiting.
    - **Formats & Technical Inspection**:
      - Supported formats expanded to include `.oga` (Wikimedia Ogg Audio container) alongside `.wav`, `.mp3`, `.ogg`, `.flac`, `.aac`, `.m4a`.
      - 100% of assets inspected via `ffprobe` and `ffmpeg` EBU R128 (`ebur128=peak=true+sample`), recording integrated LUFS, true peak, sample rates, channels (1–2), file sizes, and SHA-256 checksums.
    - **Runtime Disk State Verification & Hardening**:
      - `verify_asset_disk_state()` verifies on-disk existence, readability, and byte size matching on catalog searches (`verify_disk=True`), failing closed if files are tampered with or removed.
      - `AudioLibraryCatalog` uses `threading.RLock()` to prevent reentrant deadlocks, and `AudioInspector` uses disk cache merging with UUID temporary file replacement for concurrency safety.
    - **Search & Retrieval Precision**:
      - Verified across 8 distinct semantic query tests (mysterious cinematic music, calm scientific explanation music, ocean/water ambience, heavy rainfall, ambient room tone, mechanical impact, wooden creak, and non-existent query).
      - Returns cleanly ranked, relevant assets and empty lists for unmatched terms with zero hallucinated fallback assets.
16. **Phase 3B.2.1 Audio Library Quality, Provenance and Search Verification**:
    - **Provenance & Recording-Copyright Audit (23 Eligible / 19 Excluded, All 42 Files Preserved)**:
      - Audited live Wikimedia Commons wikitext templates, embedded audio container tags, and individual NPS Audio File Info pages (`2026-12-01`).
      - **7 of 10 Classical Music Tracks Excluded**: Separated composition copyright from recording copyright. Excluded `music_satie_gymnopedie_2` (`CC-BY-SA-4.0`), `music_beethoven_symphony_5` (`EFF-OAL-1.0` copyleft/attribution), `music_mozart_lacrimosa` (1950 Decca, US-copyrighted until 2060 under 17 U.S.C. § 1401), `music_saint_saens_danse_macabre` (1953 BnF, US-copyrighted until 2063), and `music_bach_toccata_in_f` / `music_debussy_clair_de_lune` / `music_chopin_nocturne_op27` (unverified recording rights). Only **3 music tracks** remain eligible (`music_bach_cello_suite_1`, `music_grieg_mountain_king`, `music_holst_planets_mars`).
      - **All 12 NPS Yellowstone Recordings Marked `pending`**: Individual NPS Audio File Info pages explicitly state *"Multimedia made available by NPS should not be presumed to be public domain... Contact the host park or program to ascertain who owns the material"*; 11 of 12 carry external partner co-credits (`NPS & MSU Acoustic Atlas / Jennifer Jerrett`, `Peter Comley`) where MSU Acoustic Atlas includes `CC BY-NC 4.0` holdings, and 1 (`NPS / David Restivo`) has US-only 17 U.S.C. § 105 scope without an explicit worldwide waiver.
      - **20 Wikimedia Commons Ambience & SFX Verified Eligible**: 15 PDSounds.org (`{{PD-pdsounds.org}}` + `{{PD-author}}`), 3 `CC0-1.0`, and 2 `{{PD-self}}`.
      - Hardened `AudioAsset.is_eligible_for_production` (`app/audio/types.py`) to use word-boundary token matching (blocking `by`, `sa`, `nc`, `nd`, `oal`, `gpl`, `eu-only`, `unverified`, `pending` without false substring matches like `"nd"` inside `"standard"`).
    - **Factual Identity vs. Creative Usage Separation**:
      - Added `creative_uses: list[str]` on `AudioAsset` (`app/audio/types.py`) to separate secondary foley applications from factual recorded identity (`name`, `description`, `tags`, `environments`, `events`).
      - Corrected major misclassifications: `sfx_nps_steam_geyser_hiss` (actually Townsend's Solitaire bird), `sfx_nps_river_rapid_rush` (actually bull elk bugling), `sfx_nps_geyser_eruption_surge` (actually killdeer bird chorus), `sfx_nps_heavy_wood_crunch` (actually grizzly bear eating bison carcass), `sfx_nps_night_lake_pulse` (actually 07:22 AM Yellowstone Lake soundscape), `amb_forest_nature_track` (reclassified to `sfx`: footsteps on wet stony forest track), `sfx_creaking_structure` (office chair creaking), `sfx_paper_crumple` (plastic/foil food wrapper), `sfx_water_splash_heavy` (bathtub splashes), `sfx_water_pouring_trickle` (mug in sink), `music_debussy_clair_de_lune` (isolated double-bass backing track), and `music_chopin_nocturne_op27` (2009 `22050 Hz` personal recording by `Maarek`).
    - **Objective Audio Quality & Short-Clip Loudness Fix**:
      - Added `rms_dbfs` to `AudioLoudness`, plus `usable_region: AudioTimeRegion | None` and `quality_notes: list[str]` to `AudioTechnicalMetadata` (validated in `AudioValidator`).
      - Fixed `AudioInspector._measure_loudness` (`app/audio/inspector.py`) to run combined `ebur128,astats` in one FFmpeg pass and suppress the misleading `-70.0 LUFS` EBU R128 floor on `< 0.40s` transients (`sfx_mechanical_tack_click` is crisp `-1.5 dBTP` / `-25.14 dBFS RMS`, not silent).
      - Documented quiet recordings (`amb_river_flowing_stream` `-54.0 LUFS` continuous steady WAV vs `amb_nps_lake_waves_soundscape` `-57.3 LUFS` sparse 46% silent), clipping/intersample overshoots (`sfx_explosion_blast` `+0.7 dBTP`), multi-take SFX compilations, and extreme dynamic-range music (`music_grieg_mountain_king` `LRA 24.7 LU`).
    - **Word-Boundary Ranked Search & Relevance Gating (`app/audio/catalog.py`)**:
      - Replaced raw substring `all(token in searchable_text)` with word-boundary tokenization, light inflection normalization, stopword/media-filler stripping, field-weighted ranking, factual-identity anchoring, `min_coverage=0.6` gating, and `search_ranked()`.
      - Default `include_creative_uses=False` prevents secondary creative tags from inflating factual coverage. Verified on 11 full real-world requests: returns accurate ranked matches for heavy rainfall, gentle forest ambience, and wooden creaks while truthfully returning `[]` for library gaps (mysterious/documentary music, ocean waves, indoor room tone, wooden deck footsteps, mechanical metal impact, industrial steam release, unavailable sounds).
    - **Wikimedia Commons Discovery Feasibility**:
      - Confirmed **unsuitable** for unattended automated discovery (`AUDIO_AUTO_DISCOVERY_ENABLED` stays `false`) due to Wiktionary/Lingua Libre speech-pronunciation pollution in `filetype:audio` search, unreliable `extmetadata` license collapsing across composition vs recording templates, missing `P275` structured data on legacy files, and zero recall on standard ambience/SFX queries.
17. **Phase 3B.2.2 Targeted Verified Audio Library Expansion**:
    - **Provider Legal & Download Evaluation**:
      - Verified **OpenGameArt.org** (strict single-license `CC0-1.0` filter only), **Kenney** (`CC0-1.0`, bundled `license.txt` via official OGA pack), and **Wikimedia Commons** (strict raw-wikitext `{{PD-pdsounds.org}}` + `{{PD-author}}` only) as permitted free commercial sources for curated internal acquisition.
      - Rejected **Pixabay** and **Mixkit** for programmatic downloading (ToS explicitly ban automated harvesting/bots; manual browser-only), deferred **Sonniss GDC** (7.5–27+ GB per archive exceeds 500 MB budget and bars standalone redistribution/AI training), and avoided direct **Freesound.org** account/API creation (only used verified CC0 Freesound `#18363` mirror on OpenGameArt).
    - **Expanded Production-Eligible Catalog (94 Total / 75 Eligible / 19 Preserved Excluded)**:
      - Acquired, FFmpeg-audited, and atomically registered **52 newly verified assets** (`$0.00` cost, `188.12 MB` added, `304 MB` total `storage/audio_library/` footprint — well within ~500 MB budget):
        - **+12 Background Music** (`15` eligible total): Modern non-classical instrumental `CC0-1.0` tracks covering dark ambient drones, atmospheric suspense, mystery, calm piano, reflective downtempo, and electronic curiosity (`LRA 2.2–14.4 LU`, steady narration-friendly dynamics).
        - **+15 Environmental Ambience** (`19` eligible total): Pebble beach ocean waves, coastal gale wind & rain, continuous gentle wind, woodland wind & birds (123s), night crickets & country night, urban coastal street (267s), harbor boat wharf, stone cavern/dungeon hall, indoor fridge/ventilation room hums, industrial boiler/pump hums, and rushing stony river.
        - **+25 Clean Individual SFX** (`41` eligible total): Isolated footsteps (wood, stone, gravel, indoor boot, reverberant hall), heavy natural wood/tree creaking, short wood creak, structural wood crack, splinter drop, heavy/resonant/short metal impacts & steel ring, metal cabinet jarring, crisp mechanical click, pressurized steam & air release hisses, pneumatic sliding door, hardcover paper page turn & clean book flip, wooden cellar door latch, ocean wave swell, low impact thud, and glass shatter.
      - Preserved all 42 original files untouched and kept all 19 previously excluded classical/NPS assets excluded (`is_eligible_for_production == False`); `94/94` pass `AudioValidator` disk + SHA-256 checksum checks.
      - Rejected clipping (`TP > +0.5 dBTP`), multi-licensed, and mismatched candidates prior to registration (e.g., StarNinjas book flips `+2.2/+2.7 dBTP`, clipping Kenney items, PDSounds pool hall with children / mall with saxophone).
    - **Honest Search Verification & Remaining Gaps**:
      - Re-ran all 11 Phase 3B.2.1 queries verbatim without modifying thresholds or inflating factual tags: `"Wooden structure creaking"`, `"Mechanical metal impact"`, `"Industrial steam release"`, `"Footsteps on a wooden deck"`, `"Heavy rainfall"`, and `"Gentle forest ambience"` now return strong factual matches; `"Mysterious cinematic background music"` and `"Calm scientific documentary music"` match cleanly under opt-in `include_creative_uses=True` (and direct mood/genre queries); `"Alien laser plasma teleportation"` cleanly returns `0` hits.
      - Remaining honest gaps: true dead-silent empty indoor room tone (no appliance hum), single-file composite onboard wooden sailing ship deck ambience (handled via Phase 3C/3D layering), multi-step walking loops, and human audio auditioning.
    - **Phase 3C Readiness**: `AUDIO_AUTO_DISCOVERY_ENABLED` remains `false`; backend test suite passes **842 passed, 8 skipped** (`tests/test_audio_library.py`: 25/25 passed). Local library is ready for Phase 3C intelligent audio planning.
18. **Phase 3C Intelligent Audio Planning, Asset Resolution and Playback Intent**:
    - **Three-Layer Architecture Without Schema Bloat**:
      - **Video Bible (`AudioDirection` + `MusicCueDirection`)**: Preserves `voice_identifier` and `default_speech_speed` for Kokoro TTS (`app/steps/voiceover.py`) while replacing legacy filename-guessing fields (`music_bed_track`, `ambient_bed_track`, `music_duck_db`, `foley_palette`, `FoleySound`) with structured creative direction (`use_background_music`, `music_cues`, `ambience_approach`, `sound_design_preferences`, `context_constraints`).
      - **Storyboard (`StoryboardLLMOutput.audio_intentions: list[AudioIntention]`)**: Replaces obsolete duplicated `foley_cues` / `FoleyCue` across scenes, visual beats, and flat beats with a single non-duplicated creative intention contract (`app/audio/planning.py`). Uses symbolic `AudioTimingAnchor` (`entire_video`, `narrative_section`, `scene_start`, `scene_duration`, `beat_start`, `beat_duration`, `narration_phrase` with 1-based `phrase_occurrence` + `offset_seconds`) validated deterministically against storyboard scenes, beats, and verbatim narration without modifying narration or fabricating final timestamps.
      - **Persisted Resolution (`storyboard["resolved_audio_plan"]`: `ResolvedAudioPlan`)**: Persisted inside existing storyboard step JSON (**zero DB migrations**), recording selected asset ID, SHA-256 checksum, selection rationale, non-destructive `SourceRegionSelection` (independent of final timeline placement), `ResolvedPlaybackPlan`, `quality_warnings`, and explicit `unresolved_*` / `omitted_silence` statuses. Actual Vosk timing synchronization and FFmpeg multi-bus mixing remain deferred to Phase 3D.
    - **Playback Behaviors & Non-Destructive Usable Regions**:
      - Supports `one_shot` (preserves full transient attack/body/decay), `partial_excerpt` (bounded source extraction independent of timeline placement), `continuous`, `loop_or_extend` (explicitly tracks `loop_verified` separately from creator-labeled `loop_suitable`, never auto-loops one-shots), `repeated_events` (motivated discrete occurrences/anchors), and `silence` (`omitted_silence`).
      - Enriched `AudioTimeRegion` (`description`, `event_identity`, `quality_limitations`, `verification_status`) and `AudioTechnicalMetadata` (`usable_regions`, `loop_verified`) in `app/audio/types.py` + `app/audio/validator.py`. Complex multi-take recordings without verified usable regions are handled conservatively (`unresolved_no_verified_region`) instead of blindly slicing opening seconds.
    - **Local-First `AudioResolver` (`app/audio/resolver.py`)**:
      - Structured multi-signal scoring across `identity_tags`, `environments`, `events`, `moods`, `energy`, and opt-in `creative_uses` (requiring factual grounding; never allowing creative uses to override incompatible factual identity).
      - General contextual suitability checks (`check_contextual_suitability`) blocking voice/chatter in uninhabited contexts, modern traffic/appliances in pre-industrial/historical contexts, outdoor wildlife inside enclosed interiors, indoor appliances in pure outdoor settings, and tiny clicks/clinks for massive structural collapses.
      - **Deterministic Reuse**: Fingerprints `(AudioIntention, global_constraints)` to reuse unchanged resolved selections across library expansions after verifying disk presence, eligibility, and exact SHA-256 checksum; tampered/missing/ineligible files trigger explicit re-resolution or `unresolved_asset_unavailable`; `force_refresh=True` requests fresh selection.
      - **Discovery Boundary**: Keeps `AUDIO_AUTO_DISCOVERY_ENABLED=false`; preserves `AudioDiscoveryProvider` protocol cleanly; if enabled with no provider implemented, operates `local_first_no_provider` with zero external requests and explicit notes.
    - **Prompts, Legacy Cleanup & Selective Audio-Only Invalidation**:
      - Updated `app/prompts/video_bible.md` (`video-bible-v4`) and `app/prompts/storyboard.md` (`storyboard-v8`) concisely (~220–260 net tokens on Video Bible, ~500–560 tokens on Storyboard; zero catalog injection, zero extra LLM calls).
      - Extended `classify_storyboard_changes` (`app/steps/storyboard.py`) and `update_step_content`/`rollback_step` (`app/pipeline.py`) with `"audio_only"` selective invalidation (preserving `script`, `images`, `voiceover`, alignment, and visual motion while invalidating ONLY `render` and `subtitles`).
      - Legacy disabled-by-default single-track render music muxer (`app/steps/render.py`) temporarily remains until Phase 3D replaces it with the multi-bus `AudioMixer`.
    - **Verification**: Added 18 targeted tests in `tests/test_audio_planning_and_resolver.py` and updated `tests/test_audio_library.py` to avoid hardcoded production asset counts; full backend suite passes **860 passed, 8 skipped** (0 failures).
19. **Phase 3C.1 Final Audio Planning Integrity Corrections**:
    - **Contextual Suitability Across `quality_notes` Without Global Exclusion**: Extended `check_contextual_suitability` (`app/audio/resolver.py`) to inspect `quality_notes` and region `quality_limitations` alongside factual metadata for modern acoustic artifacts and outdoor wildlife (e.g., `amb_pebble_beach_ocean` with `"distant motorboat"` is now rejected as `unresolved_context_incompatible` under `historical_19th_century` / `no_modern_traffic`, while remaining globally eligible for modern coastal scenes; procedural synthesis notes like PureData wind are preserved as advisory).
    - **Recording-Structure Playback Classification**: Replaced hardcoded duration cutoffs (`>10s` SFX multi-take, `<=6s` bonus) with factual `classify_recording_structure(asset) -> "single_event" | "continuous" | "repeated_action" | "multi_take_compilation"`, allowing long continuous action recordings (e.g. 30s footsteps) to resolve cleanly for bounded `partial_excerpt` while catching short multi-take compilations (e.g. 4.1s multiple strikes).
    - **Source-Region, Repeat & Timing Anchor Integrity**:
      - `_select_matching_verified_region` requires strong `event_identity` agreement on verified regions (never mapping mismatched events).
      - Unannotated `full_asset` / `continuous_excerpt` spans honestly report `verification_status="technical_candidate"` rather than `"verified"`.
      - `duration_mode="match_anchor"` defers final excerpt length (`intended_duration_seconds=None`) and preserves full eligible source span for Phase 3D alignment resolution.
      - Hardened `AudioTimingAnchor` (rejecting cross-kind contradictions, negative offsets on `entire_video`, and missing `end_scene_index` on `narrative_section`) and `AudioPlaybackIntent` (rejecting `repeat_count != len(repeat_anchors)`, duplicate `repeat_anchors`, and repeat fields on non-`repeated_events`).
    - **Prominence Over Fixed Gain**: Removed hardcoded `_PROMINENCE_GAIN_DB` and `ResolvedPlaybackPlan.recommended_gain_db`; Phase 3C persists creative `prominence` while Phase 3D computes technical gain from measured source loudness/RMS/peak, narration level, headroom, concurrent layers, and ducking.
    - **Server-Side Plan Integrity, Checksum Fallback & Combined Selective Invalidation**:
      - `_resolve_fresh` now verifies full SHA-256 checksums on ranked candidates in order, rejecting same-size tampered files and falling through to the next intact candidate.
      - `update_step_content` strips client-supplied `resolved_audio_plan` (blocking spoofing), authoritatively rebuilds the plan server-side via `_reconcile_storyboard_audio_plan` (supporting `audio_force_refresh`), and `rollback_step` re-validates restored plans against current disk integrity. `ResolvedAudioItem.selected_asset_path` strictly rejects absolute paths and `..` traversal.
      - `classify_storyboard_changes` compares `resolved_audio_plan` ignoring volatile bookkeeping fields (`resolved_at`, `reused_previous_selection`, `selection_rationale`) and explicitly classifies `"motion_and_audio_only"` alongside `"audio_only"` and `"motion_only"` (all preserving `script`, `images`, `voiceover`, and narration alignment).
    - **Verification**: Added 5 Phase 3C.1 regression test functions (`tests/test_audio_planning_and_resolver.py`: 23/23 passed); full backend suite passes **865 passed, 8 skipped** (0 failures).
20. **Phase 3D.1 Deterministic Audio Timeline Resolution**:
    - **Authoritative Timing Reuse (`app/audio/timeline.py`)**:
      - Reuses Shorts Studio's existing authoritative timing chain without creating competing timing logic: `build_timing_context_from_alignment(...)` wraps `compute_aligned_scene_timings(...)` (pre-render aligned scene/beat intervals + Vosk word timestamps), and `build_timing_context_from_render_allocations(...)` provides the exact future Phase 3D.2 integration point inside `app/steps/render.py` using frame-snapped scene/beat allocations and `output_video_duration_seconds`.
      - Never estimates narration duration from script text and never modifies existing narration WAV, Vosk alignment, or visual beat timings.
    - **Ephemeral Canonical `ExecutableAudioTimeline` Contract**:
      - Emits `ExecutableAudioTimeline` (`placements: list[ExecutableAudioPlacement]`, `omitted_cues: list[OmittedAudioCue]`, `warnings`), strictly separating non-destructive source coordinates (`source_start_sec..source_end_sec`) from final video timeline coordinates (`timeline_start_sec..timeline_end_sec`).
      - Carries creative `prominence` and measured `source_loudness` with **zero fixed `gain_db` values**; loudness balancing, narration ducking, and headroom limiting belong to Phase 3D.2/3D.3.
    - **Deterministic Anchor, Phrase, Loop, Fade & Boundary Policies (`AudioTimelineResolver`)**:
      - Resolves all 7 symbolic anchor kinds (`entire_video`, `narrative_section`, `scene_start`, `scene_duration`, `beat_start`, `beat_duration`, `narration_phrase`) with exact contiguous normalized-token phrase matching (handling Vosk punctuation/em-dashes like `"burst—"` without approximate substring matching), 1-based `phrase_occurrence`, beat/scene/script scoping, and explicit `missing_alignment` / `phrase_occurrence_not_found` / `out_of_timeline_bounds` omissions.
      - Exact overlap-adjusted crossfade loop math (`compute_crossfade_loop_plan`: `D(N) = N * seg - (N - 1) * xfade`, clamping `crossfade_seconds <= 0.40 * seg` and preserving `loop_verified` honestly); plays short continuous assets as `shorter_playback` without forced looping when looping is disallowed; trims longer continuous tracks cleanly.
      - `repeated_events` expands explicit `repeat_anchors` into independent discrete placements (`occurrence_id`, `strategy="none"`, `cycle_count=1`), omitting only failed occurrences without relocating and rejecting missing `repeat_anchors` (`ambiguous_repeat_anchors`).
      - Preserves natural transient attack and decay across visual cuts; protects short transient attacks during fade clamping; near the video end, omits clipped transients (`transient_clipped_by_end_boundary`) or clamps mostly-fitting tails with a safety fade-out without ever extending `output_video_duration_seconds`.
      - Verifies catalog eligibility, relative path safety, and exact on-disk SHA-256 checksums before emitting any placement (Phase 3D.2 must also re-verify right before opening files in FFmpeg).
    - **Verification**: Added 17 comprehensive tests in `tests/test_audio_timeline.py` (including read-only verification against real local catalog + Phase 2F Vosk alignment `alignment_df9d2d1a843c.json`); full backend suite passes **882 passed, 8 skipped** (0 failures). FFmpeg audio mixing and render integration remain deferred to Phase 3D.2/3D.3.
21. **Phase 3D.2 Non-Destructive FFmpeg Audio Processing**:
    - **Canonical `AudioProcessor` (`app/audio/processor.py`) & Phase 3D.3 Contract**:
      - Consumes `ExecutableAudioTimeline` directly via FFmpeg 8.0 (`libsoxr` compiled in; zero new Python dependencies) and emits an ephemeral, context-managed `AudioProcessingResult` (`contributions: list[ProcessedAudioContribution]`, `omissions: list[ProcessingOmission]`) with `workspace_dir` excluded from serialized JSON (`model_dump`).
      - **Canonical Internal Format**: `44100 Hz`, `stereo`, `pcm_f32le` (32-bit float WAV) — aligns natively with `app/steps/render.py` (`-ar 44100 -ac 2`) and 69/94 library assets while preserving floating-point headroom without intermediate clipping.
    - **Security & TOCTOU-Mitigated Staging**:
      - Re-verifies catalog eligibility, canonical path/checksum match, and relative path containment (`AudioValidator.verify_safe_path`), then copies each unique source once via `os.O_NOFOLLOW` into a private `0o600` temp staging file while hashing SHA-256 on the exact copied bytes. FFmpeg only opens the verified staged copy; original library files are never modified (`94/94` checksums verified identical).
    - **Sample-Accurate Extraction, Binary Crossfade Looping, Deduplication & Placement**:
      - Decoded sample-accurate extraction (`aresample=44100:resampler=soxr:precision=28,aformat=sample_fmts=flt:channel_layouts=stereo,atrim=start_sample:end_sample`) across `wav`, `flac`, `ogg`, and `mp3` (`duration_error_samples == 0`).
      - Overlap-adjusted crossfade loops execute in a single pass via $O(\log N)$ binary-decomposed `acrossfade=ns=X:o=1:c1=qsin:c2=qsin` (`MAX_LOOP_CYCLES = 64`), verified to 0-sample drift (`10s` x `4` cycles with `1s` crossfade trimmed to `29.0s` = `1,278,900` samples; real `11.4373s` MP3 extended to `37.0s` = `1,631,700` samples).
      - Deduplicates identical `(asset_checksum, source_samples, loop_plan, fades)` segments across `repeated_events` (e.g., 3 clicks -> 1 FFmpeg decode + 2 reused references) without creating full-video-length temp WAVs for short SFX; `materialize_placed_track` uses `adelay=<sample>S:all=1` (0-sample drift verified via 1-sample impulse).
    - **End-Boundary Waveform Safety & Output Measurements**:
      - Tightened `timeline.py` static end-boundary guard (`85%` for `<=1.5s`, `80%` for `>1.5s`) and added decoded tail-energy verification in `AudioProcessor` (`transient_unsafe_end_truncation` when cut tail holds `>=15%` energy or `>=25%` peak ratio).
      - Measures processed clip duration, sample count, RMS, sample peak, EBU R128 LUFS, true peak (enforcing `true_peak_dbtp >= all_channel_sample_peak_dbfs` to guard against FFmpeg 8.0 `ebur128` under-reporting asymmetric stereo peaks), silence/truncation checks, and technical loop-seam step metrics — strictly distinct from catalog source loudness metadata.
    - **Verification**: Verified 10 real FFmpeg scenarios, generated 7 standalone manual-listening demo WAVs in `storage/dev_audio_demos/phase3d2/` (unregistered), confirmed `94/94` library checksums unchanged, added 12 tests in `tests/test_audio_processor.py`, and passed full backend suite **894 passed, 8 skipped** (0 failures). Final multi-bus mixing, loudness normalization, narration ducking, and `render.py` integration belong to Phase 3D.3.
22. **Phase 3D.3 Intelligent Multi-Bus Audio Mixing and Production Render Integration**:
    - **Independent Dual-Channel Sample Peak & 4x True-Peak Measurement (`app/audio/inspector.py`)**:
      - Empirically confirmed FFmpeg 8.0 `ebur128=peak=true+sample` under-reports asymmetric stereo Channel 2 peaks; added `AudioStreamMeasurements` and `measure_stereo_audio(...)` computing per-channel float32 sample peak, independent 4x `libsoxr` oversampled true peak (`176.4 kHz`) across both channels, and ITU-R BS.1770-4 integrated LUFS/LRA (adopted by both `AudioProcessor` and `AudioMixer`).
    - **Canonical 4-Bus `AudioMixer` (`app/audio/mixer.py`)**:
      - Maintains 4 logical buses (`narration`, `music`, `ambience`, `sfx`) in `44.1 kHz` stereo `pcm_f32le` with bounded 16-input chunking, deduplicated `asplit` clip inputs, and isolated temporary workspace cleanup.
      - **Narration Priority & Loudness-Aware Gain**: Preserves original narration timing and natural voice dynamics (gentle bounded gain `[-6.0, +4.5] dB`; never cranks quiet noise floors to force `-14 LUFS`). Computes per-clip gain from actual processed clip LUFS (or processed RMS + `-2.0 dB` crest offset for sub-400ms SFX), strictly relative to effective narration loudness by `(bus, prominence)`, with `-10 * log10(K)` same-bus overlap attenuation, anti-noise-floor boost caps, and per-bus true-peak ceilings.
      - **Narration-Driven Ducking & Zero-Latency 4x True-Peak Mastering**: Smooth RMS `sidechaincompress` with dynamic threshold anchored `-18 dB` below effective narration LUFS, distinct curves for `music` (`ratio=3.5`, `80ms/550ms`) vs gentler `ambience` (`ratio=2.2`, `120ms/650ms`), and transient-preserving `sfx` headroom. Two-pass measured mastering applies bounded trim + zero-latency 4x oversampled true-peak limiting (`alimiter(..., latency=1)` at `-1.5 dBTP` leaving `0.5 dB` AAC margin; verified `0`-sample shift on narration & SFX impulses and `-1.45 dBTP` decoded 192k AAC).
    - **Production `render.py` Integration & Legacy Cleanup**:
      - Integrated `AudioTimelineResolver` -> `AudioProcessor` -> `AudioMixer` directly into `app/steps/render.py::generate_render_step` reusing the exact frame-snapped scene/beat intervals and cached Vosk alignment (zero duplicate timing logic).
      - Preserves untouched narration-only muxing when no optional audio is resolved, provides explicit `fallback_narration_only` telemetry on optional soundtrack failure (while missing primary narration still fails loudly), records concise `render["audio_mix"]` / `meta["audio_mix"]` (including `final_encoded_measurements`), and preserves `-c:a copy` subtitle burn-in and `atomic_promote_file` stale publication fencing.
      - Removed obsolete single-track background music config fields in `app/config.py` (`render_music_*`) and legacy render helpers (`resolve_and_validate_music_track`, `SUPPORTED_MUSIC_EXTENSIONS`, legacy `music_file_abs` branch).
    - **Verification**: Verified all 14 real FFmpeg mixing scenarios and generated 6 unregistered fixture demo WAVs in `storage/dev_audio_demos/phase3d3/` (using a read-only Scenes 1–2 excerpt of the Great Molasses Flood narration); confirmed `94/94` library checksums and original Molasses narration/alignment artifacts unchanged; added 9 tests in `tests/test_audio_mixer.py` and updated `tests/test_audio_atmosphere.py`; full backend suite passes **895 passed, 8 skipped** (0 failures). Audio-only MP4 remuxing/regeneration belongs to Phase 3E.
23. **Phase 3E Audio-Only Regeneration and Lossless Video Stream Reuse**:
    - **Separate Deterministic Dependency Identities (`app/audio/remux.py`)**:
      - Computes decoupled SHA-256 fingerprints (`visual_content_hash` covering style, geometry, fps, motion scale, per-beat image SHA-256s, and motion plans; `narration_identity_hash` covering narration WAV SHA-256, duration, and alignment hash; `frame_allocation_hash`; composite `visual_render_identity_hash`; `subtitle_visual_identity_hash` covering style, alignment, and `subtitles.ass` SHA-256; and `audio_plan_identity_hash` ignoring volatile bookkeeping fields).
      - Persists `render["visual_provenance"]` (`app/steps/render.py`) and `subtitles["visual_provenance"]` (`app/steps/subtitles.py`) containing container SHA-256s, raw encoded H.264 stream SHA-256s (`-map 0:v:0 -c copy -f h264`), and authoritative scene/beat intervals — zero DB migrations.
    - **Lossless FFmpeg `-c:v copy -c:a copy` Dual Remuxing & Bounded AAC Peak Guard (`AudioRemuxService`)**:
      - Reuses `AudioTimelineResolver` -> `AudioProcessor` -> `AudioMixer`, encodes **one** mastered `44.1 kHz` stereo `192k` AAC stream with a bounded 1-retry true-peak overshoot guard (`-1.0 dBTP` ceiling, retry trim clamped to `[-3.0, -0.3] dB`), and losslessly remuxes **both** uncaptioned and visually valid captioned MP4s using that exact same AAC stream.
      - Cryptographically verifies bit-exact H.264 stream preservation on both outputs and identical ADTS AAC packet streams across both outputs.
    - **API, Queue Execution, Selective Invalidation & Atomic Dual Publication**:
      - Added `POST /videos/{video_id}/audio/regenerate` (`app/routers/videos.py`, `AudioRegenerateBody` in `app/schemas.py`, `request_audio_regeneration` in `app/pipeline.py`) supporting all 3 modes (`remix`, `re_resolve`, `update_intentions`), routing exclusively through the existing PostgreSQL `PipelineJob` queue (`run_all=False`, zero DB migrations via ephemeral `_pending_audio_regeneration`), and returning **HTTP 409** with explicit diagnostics when ineligible rather than triggering visual re-encoding.
      - Added `classify_video_bible_changes` (`app/steps/video_bible.py`) so `audio_direction`-only Video Bible edits/rollbacks preserve `creative_direction`, `script`, `images`, and `voiceover` while marking `storyboard` (`meta.audio_direction_stale=True`), `render`, and `subtitles` stale; preserved `subtitles["visual_provenance"]` across storyboard `audio_only` edits/rollbacks (clearing it on `motion_only`/`motion_and_audio_only`).
      - Added `atomic_promote_audio_remux` (`app/db.py`) for single-lock dual-artifact promotion with worker `lease_token`, visual style, `audio_plan_identity_hash`, and step-staleness fencing (plus `complete_job` audio-plan staleness rejection in `app/queue/engine.py`), updating `subtitles` to `"done"` when captioned was remuxed or `"stale"` when uncaptioned audio changed without captioned remuxing.
      - Fixed real-world bugs uncovered during verification: `load_cached_alignment` 2-arg path/prefix invocation (`alignment_{alignment_hash[:12]}.json`) in `app/steps/render.py`, `active_preset.render_profile.motion_scale` in `check_video_audio_remux_eligibility`, and unconditional `render_data` scoping in `app/steps/subtitles.py`.
    - **Verification**: Passed **15/15 isolated verification checks** on read-only copies of the real 88.17s Great Molasses Flood benchmark MP4s (`10.92s` for both uncaptioned & captioned MP4s — **3.30× faster** than full render `36.06s`, **5.46× faster** than render + subtitles `59.69s`, with bit-exact H.264 packets, pixel-identical decoded frames, identical 2,645-frame PTS tables, identical AAC streams, and `5/5` benchmark + `94/94` library checksums unchanged); added 9 comprehensive tests in `tests/test_audio_remux.py`; full backend suite passes **904 passed, 8 skipped** (0 failures).
24. **Phase 3F.1 Complete Audio Management Backend Capabilities**:
    - **Authenticated Read-Only Audio Library APIs (`app/routers/audio.py`, `app/schemas.py`, `app/main.py`)**:
      - Added `GET /audio-library/assets` (search via `AudioLibraryCatalog.search_ranked`, filter by `asset_type`, `eligible_only`, `mood`, `environment`, `tag`, `loop_suitable`, and comma-separated `ids` batch hydration), `GET /audio-library/assets/{asset_id}`, and `GET /audio-library/assets/{asset_id}/preview` (streaming with native HTTP `206 Partial Content` / `416` byte-range support, `Accept-Ranges: bytes`, `ETag`, and `X-Audio-Asset-Eligible`).
      - Hardened `AudioValidator.validate_asset_id` to reject `..`, `/`, `\`, and null bytes; enforces `verify_safe_path` symlink/traversal containment (`403`) and never exposes absolute filesystem paths. Verified cleanly across all `94` real catalog assets (`75` eligible, `19` excluded).
    - **Compact Server-Authored Resolved Asset Metadata (`app/audio/planning.py`, `app/audio/resolver.py`)**:
      - Added `ResolvedAssetSummary` on `ResolvedAudioItem.selected_asset_summary` populated strictly server-side by `AudioResolver` (recording name, description, license, attribution, eligibility, preview URL — zero catalog duplication or absolute paths), ignored during `compute_audio_plan_identity_hash` and `classify_storyboard_changes` diffing.
    - **Canonical Executed Audio Timeline (`app/audio/mixer.py`, `app/audio/remux.py`, `app/steps/render.py`)**:
      - Added `ExecutedAudioPlacement`, `ExecutedAudioTimeline`, `build_executed_audio_timeline`, and `build_non_mixed_executed_timeline` embedded identically inside `render["audio_mix"]["executed_timeline"]` (and `meta["audio_mix"]["executed_timeline"]`) for **both** full renders and audio-only remuxes.
      - Distinguishes `planned_count`, `resolved_count`, `processed_count`, `mixed_count`, and `omitted_count`; preserves repeated SFX `occurrence_id`/`occurrence_index`, actual timeline & source bounds, loop metadata, and applied gain; guarantees zero placements are reported as `mixed` on narration-only fallback and never fabricates timestamps or persists temp paths/waveforms.
    - **Dedicated AI Audio-Only Planning Regeneration (`app/audio/ai_planner.py`, `app/prompts/audio_plan.md`, `app/routers/videos.py`, `app/pipeline.py`, `app/queue/engine.py`, `app/steps/storyboard.py`)**:
      - Added `POST /videos/{video_id}/audio/plan/regenerate` (`202`/`409`) running on the existing PostgreSQL `QueueWorker` (`storyboard` step fast-path via ephemeral `_pending_audio_plan_regeneration`, zero DB migrations, ~2,127 input tokens for an 8-scene/16-beat storyboard, zero catalog injection).
      - Uses bounded 2-attempt LLM validation (`AudioPlanningLLMOutput`), accepts intentionally empty `[]` plans, deterministically reuses unchanged selections unless `force_refresh=True`, keeps all visual scenes/beats/prompts/motion/images/voiceover/`subtitles.visual_provenance` immutable, separates planning (`awaiting_approval`, never auto-chaining `render`) from explicit audio remuxing, rejects superseded jobs on concurrent Video Bible/storyboard edits in `complete_job`, and preserves the previous stale plan on dead-letter failure in `fail_job`.
    - **Phase 3E Integrity Hardening**:
      - Blocked `audio_direction_stale=True` plans across `approve_step`, `enqueue_step_job`, `generate_render_step`, `request_audio_regeneration`, `GET /videos/{id}/download`, and PATCH/rollback spoof attempts.
      - Hardened `GET /videos/{id}/download` with strict `storage_root` boundary checks and authoritative `render_step.output["video_path"]` serving over convenience files, and exposed `aac_peak_within_ceiling` + `aac_remaining_overshoot_db` on `AudioRemuxResult` / `audio_mix_telemetry`.
    - **Verification**: Added `tests/test_phase3f1_audio_management.py` (**6/6 passed**); full backend suite passes **910 passed, 8 skipped** (0 failures).
25. **Phase 3G.1B Production Audio Root Cause Corrections**:
    - **Token Normalization & Negation Semantics (`app/audio/catalog.py`)**:
      - Fixed chained plural-to-participial over-stemming in `_normalize_token` (e.g., `"strings"` -> `"string"`, never `"str"`) by preventing `-ing`/`-ed`/`-en` stripping after plural stripping and requiring remaining participial stems to contain at least one vowel.
      - Added `split_positive_and_negated_terms(...)` and updated `_extract_query_tokens(...)` so negation clauses (`"No vocals"`, `"no_vocals"`, `"without percussion"`, `"non-vocal"`, `"avoid modern traffic"`) are excluded from positive query terms and returned explicitly as negated concepts.
    - **Music Cue Promotion & Category-Aware Asset Matching (`app/audio/planning.py`, `app/audio/resolver.py`)**:
      - Added `_partition_music_characteristics` in `build_effective_audio_intentions` to separate explicit negative requirements (`"No vocals"` -> `"no_vocal"` in `context_constraints`) and narrative prose filler from concise positive musical characteristics in `identity_tags`.
      - Upgraded `check_contextual_suitability` to use positive-only token extraction for voice/outdoor/scale checks and enforce explicit musical instrumentation/vocal prohibitions (`_PROHIBITABLE_MUSIC_CONCEPTS`, e.g., `no_vocal`, `no_percussion`, `no_brass`).
      - Split `AudioResolver._score_candidate` into category-aware `_score_music_candidate` (progression-friendly mood alignment, energy compatibility/clash scoring, weighted non-denominator musical characteristic boosts, strict unsupported genre & mood-polarity anti-false-positive guards, opt-in creative_uses) and `_score_non_music_candidate` (strict factual environment/physical-event core grounding for ambience and SFX without stopword/negation inflation).
    - **Prompt Clarity & Neglected Planning Advisory (`app/prompts/video_bible.md`, `app/prompts/storyboard.md`, `app/prompts/audio_plan.md`, `app/steps/storyboard.py`)**:
      - Guided `musical_characteristics` and `identity_tags` toward concise positive terms with prohibitions placed in `context_constraints`, and clarified intentional silence (`behavior: "silence"`) vs omitting categories without adding quotas or visual storyboard retries.
      - Added strictly-advisory `_audio_direction_suggests_scene_sound_design` diagnostic (`[Advisory][AudioPlan]`) when Storyboard emits `0` raw audio intentions despite substantive non-silent Video Bible ambience/sound-design guidance.
    - **Canonical Narration-Only Outcome Diagnostics & Strict Remux Guard (`app/audio/mixer.py`, `app/audio/__init__.py`, `app/steps/render.py`, `app/audio/remux.py`)**:
      - Added `AudioOutcomeCode` (`mixed_soundtrack`, `partial_audio_resolution`, `intentional_narration_only`, `no_audio_plan`, `unresolved_requested_audio`, `timeline_or_processing_omitted`, `mixing_failure_fallback`) and `classify_audio_mix_outcome(...)`, exposed as `outcome_code` + `outcome_summary` on `ExecutedAudioTimeline`, `AudioMixResult`, `_prepare_render_soundtrack`, and `AudioRemuxService._build_soundtrack_wav` while preserving existing `status` values.
      - Hardened `AudioRemuxService._build_soundtrack_wav` (`strict_optional_audio=True`) to raise and preserve previous MP4s when planned non-silent audio intentions resolve `0` eligible assets (while continuing to permit explicit empty or `intentionally_silent` remuxes).
    - **Verification**: Added `tests/test_phase3g1b_audio_root_cause_fixes.py` (**4/4 passed**, including real-FFmpeg end-to-end production-shape mixing + narration-pause waveform residual proof) and verified exact Endurance fixture + 6 diverse directions against the 94-asset local catalog (`94/94` checksums intact, `AUDIO_AUTO_DISCOVERY_ENABLED=false`); full backend suite passes **914 passed, 8 skipped** (0 failures).
26. **Phase 3G.1C Canonical Automatic Audio Planning and Validator Correction**:
    - **Single Canonical AI Audio Planner (Option B — Zero DB Migrations, 8-Step Pipeline Preserved)**:
      - Extracted shared `plan_and_resolve_audio_for_storyboard(...)` in `app/audio/ai_planner.py` (`app/prompts/audio_plan.md` upgraded to `audio-plan-v2`) as the single canonical AI audio planner + local `AudioResolver` orchestrator for **both** initial/revision `generate_storyboard_step` (`strict_mode=False`, pre-voiceover estimated pacing) AND explicit `POST /videos/{id}/audio/plan/regenerate` (`generate_audio_plan_only`, `strict_mode=True`, authoritative voiceover pacing when present).
      - Separated visual and audio planning inside `app/steps/storyboard.py`: removed `audio_intentions` from `StoryboardLLMOutput`, removed Video Bible `audio_direction` and audio instructions from `app/prompts/storyboard.md` (`storyboard-v9`) and `build_storyboard_prompt`, removed `_audio_direction_suggests_scene_sound_design`, and ensured Stage 1 visual validation/retries finish and finalize scene indices, beat IDs, narration slices, and motion plans BEFORE Stage 2 audio planning runs (audio validation retries never re-run visual generation).
      - Kept persisted storyboard contract (`audio_intentions`, `resolved_audio_plan`) intact while adding per-stage telemetry (`visual_storyboard_*`, `audio_plan_*`, `audio_plan_outcome`, `audio_plan_music_decision`, `audio_plan_sound_design_decision`, `audio_plan_fallback_reason`, `storyboard_visual_context_hash`, `audio_plan_identity_hash`) in `storyboard.meta`.
    - **Explicit Music/Silence Decisions, Failure Handling & Queue Fencing**:
      - Added `AudioMusicDecision` (`use_video_bible_music`, `custom_music`, `omit_music`), `AudioSoundDesignDecision` (`planned_cues`, `music_only`, `intentional_silence`), and `AudioPlanOutcome` (`planned`, `intentional_silence`, `music_only`, `degraded_fallback`) on `AudioPlanningLLMOutput` / `AudioPlanningExecutionResult`, plus `ResolvedAudioPlan.intentional_silence: bool` (`app/audio/planning.py`) and `allow_video_bible_music_promotion` gating so `omit_music` and `intentional_silence` suppress Video Bible music promotion and bare empty `audio_intentions: []` claiming `planned_cues` is rejected rather than treated as silence.
      - Updated `classify_audio_mix_outcome` (`app/audio/mixer.py`), `app/steps/render.py`, and `app/audio/remux.py` to honor `plan.intentional_silence` even with `items == []` (distinguishing `intentional_narration_only` from `no_audio_plan`) and not penalize intentionally silent markers as unresolved cues.
      - Initial storyboard generation (`strict_mode=False`) degrades cleanly on audio LLM/validation failure by preserving the finalized visual storyboard, falling back to valid Video Bible music cues, and emitting `audio_plan_outcome="degraded_fallback"` + `[AudioPlan][Degraded]` warning; explicit regeneration (`strict_mode=True`) raises `PipelineError` and preserves the previous valid audio plan.
      - Added `StepExecutionSupersededError` and `check_step_execution_active(...)` inspecting `VideoStep.status`, mid-flight visual style/snapshot changes, and `PipelineJob` status/lease token/expiry before every Stage 2 LLM attempt and asset resolution — aborting superseded/cancelled executions cleanly without invoking Stage 2 LLM or downgrading to degraded fallback.
      - Updated `app/prompts/audio_plan.md` (`audio-plan-v2`) to reflect actual silence execution semantics (never promising interval suppression of overlapping `entire_video` tracks via `behavior="silence"`, advising bounded `narrative_section`/`scene_duration` fades instead).
    - **Visual Landmark Contradiction Validator Correction (`app/steps/storyboard_validation.py`)**:
      - Replaced ad-hoc capitalization matching in Check E2 with structural landmark extraction: excludes tokens present in the current environment's own identity/name/description/spatial_layout/props and portable Video Bible entities (`characters`, `objects`), ignores sentence-initial capitalization in multi-word prop/prose phrases unless anchored to the remote environment ID, and anchors Title-Cased environment name tokens to physical descriptions or geographic prefix/suffix patterns (`Mount X`, `X Island`, `X Caldera`).
      - Replayed exact Endurance Video Bible + 10 scenes fixture: eliminated all `11` false-positive `[Contradiction]` warnings (`11 -> 0`) while preserving genuine geographic contradictions (`Tambora`, `Caldera`, `Elephant Island`, `South Georgia`).
    - **Verification**: Added `tests/test_phase3g1c_canonical_audio_planning.py` (**14/14 passed**), updated 3 mock-based test files for two-stage planning, verified `94/94` audio library checksums intact (`75` eligible, `19` excluded) and `AUDIO_AUTO_DISCOVERY_ENABLED=false`; full backend suite passes **928 passed, 8 skipped** (0 failures).
27. **Phase 3G.1E Audio Planning Lifecycle Corrections**:
    - **Canonical `intentional_silence` Preservation & Identity Hashing (`app/audio/resolver.py`, `app/audio/remux.py`, `app/pipeline.py`)**:
      - Added optional `intentional_silence: bool | None = None` to `AudioResolver.resolve_plan(...)`: active non-silent intentions always clear `intentional_silence=False`, all-`behavior="silence"` plans set `True`, and empty `[]` honors explicit input or preserves prior empty `intentional_silence=True` across `re_resolve` / `force_refresh` / rollback without ever inferring silence merely from an empty array.
      - Included `"intentional_silence"` inside `compute_audio_plan_identity_hash` (`app/audio/remux.py`) so empty intentional-silence plans (`intentional_silence=True`) and empty non-silent plans (`intentional_silence=False`) produce distinct canonical hashes.
      - Upgraded `_reconcile_storyboard_audio_plan` (`app/pipeline.py`) so pure motion-only and no-op PATCHes with unchanged intentions, matching constraints, and untampered plans skip unnecessary `AudioResolver` disk re-resolution while preserving `intentional_silence` verbatim (keeping pure motion edits strictly `motion_only` and downstream outcomes `intentional_narration_only`), whereas rollback (`is_rollback=True`), `force_refresh`, `re_resolve`, tampered plans, and changed intentions still re-verify disk integrity via `AudioResolver` while preserving or clearing `intentional_silence` accurately (removing all previously active intentions to `[]` sets `intentional_silence=False`, yielding `no_audio_plan`).
    - **Shared Canonical Audio Planning Metadata Reconciliation & Spoof Protection (`app/audio/ai_planner.py`, `app/pipeline.py`, `app/steps/storyboard.py`, `app/audio/__init__.py`)**:
      - Added `AudioPlanSource` (`"ai_planner"` | `"manual_edit"`), `SERVER_OWNED_STORYBOARD_META_KEYS`, and `reconcile_storyboard_audio_metadata(...)` invoked by `_reconcile_storyboard_audio_plan` across `update_step_content`, `rollback_step`, and `request_audio_regeneration`.
      - Hardened `update_step_content` on `storyboard` to ignore client-supplied values for all `SERVER_OWNED_STORYBOARD_META_KEYS` and `warnings`.
      - Preserves historical AI telemetry (`provider`, `model`, `tokens`, `latency`, `attempts`) and unchanged AI decisions on no-op, motion-only, remix, and re-resolve operations; marks manual intention edits with `audio_plan_source="manual_edit"` and truthfully reconciles `audio_plan_outcome`, `audio_plan_music_decision`, `audio_plan_sound_design_decision`, `audio_plan_fallback_reason`, `audio_plan_identity_hash`, and `storyboard_visual_context_hash` (using `None` rather than fabricating decisions when all intentions are deleted to `[]`); clears obsolete `degraded_fallback` reasons and `[AudioPlan][Degraded]` warnings only when a manual edit genuinely yields a fully resolved soundtrack or explicit silence, keeping degraded conditions intact when unresolved active cues or an empty non-silent plan remain.
    - **Verification & Read-Only Endurance Repair Preflight**: Added `tests/test_phase3g1e_audio_lifecycle_corrections.py` (**6/6 passed** using real pipeline mutation functions, SQLAlchemy, FFmpeg render, and `AudioRemuxService`), verified Endurance (`71e54e18-ac5b-47cb-9077-891d40131fc0`) has `10` scenes, `21` visual beats, `21` unique generated images (`0` reused), `21` render beat allocations (`3,106` frames, `103.524s` narration), intact render/subtitle `visual_provenance`, and `eligible=True` / `captioned_eligible=True` for lossless dual audio-only remuxing (confirming the earlier "30 beats" note was a reporting error), confirmed `94/94` audio library checksums (`75` eligible) and `AUDIO_AUTO_DISCOVERY_ENABLED=false`; full backend suite passes **934 passed, 8 skipped** (0 failures).
28. **Phase 3G.2B.1 Lossless Audio Remux Correction and Live Endurance Verification**:
    - **Root Cause & Surgical Fix (`app/audio/remux.py`, `app/audio/__init__.py`)**:
      - Removed `-shortest` from `AudioRemuxService._remux_single_mp4` while preserving explicit `-map 0:v:0 -map 1:a:0 -c:v copy -c:a copy -movflags +faststart`, single shared AAC encoding, bounded true-peak overshoot guard, and atomic dual publication. Previously, whenever AAC-LC 1024-sample framing quantized `1–23 ms` shorter than the authoritative H.264 stream, `-shortest` dropped the final video frame (`3,106 -> 3,105`), tripping the lossless H.264 guard.
      - Anchored mastered PCM `apad`/`atrim` duration (`exp_dur`) directly to `uncap_src_sum.video_duration_seconds` before AAC encoding, added `video_start_time_seconds` / `audio_start_time_seconds` to `MP4StreamSummary` + `probe_mp4_streams`, added `compute_video_packet_timing_hash(media_path)` hashing every video packet's `pts,dts,duration`, staged remux outputs inside temp workspace `ws` until all checks pass, and enforced `_verify_remuxed_mp4(...)` on both uncaptioned and captioned outputs with physics-derived tolerances (`AAC_LC_FRAME_DURATION_SECONDS = 1024/44100 = 23.22 ms`, `REMUX_VIDEO_DURATION_TOLERANCE_SECONDS = 2 ms`, `REMUX_AV_START_TOLERANCE_SECONDS = 30 ms`, `REMUX_AUDIO_MAX_UNDERFLOW_SECONDS = 35 ms`, `REMUX_AUDIO_MAX_OVERFLOW_SECONDS = 50 ms`). Full-render path (`app/steps/render.py`) was not modified.
    - **Regression & Full Backend Suite**:
      - Added `tests/test_phase3g2b1_lossless_remux_correction.py` (**8/8 passed** using real FFmpeg across `30/31/32/61/91` frames, explicit `-19 ms` / `+27 ms` acceptance and `-0.50 s` / `+0.50 s` rejection, failed-verification target preservation, and isolated read-only Endurance `3,106`-frame reproduction); full backend suite passes **942 passed, 8 skipped** (0 failures).
    - **Live Endurance Production Retry & Verification (`71e54e18-ac5b-47cb-9077-891d40131fc0`)**:
      - Protected and resumed queued job `43b9e68e-74a9-4258-8d80-7cf538a5571c` (Attempt 2/3, `mode="remix"`, `strict_audio_only=True`, approved plan hash `fc2db728114687aa8cda117aa46a785e9cbc537e332e965637a27e3c0bd8ec98`) via PostgreSQL `QueueWorker` (`14.038s` wall time; `12.098s` remux; `5.655s` mixing), then approved `render` via `POST /videos/{id}/steps/render/approve` (`video.status="completed"`, all 8 steps `done`, `0` active jobs).
      - Verified `audio_mix.outcome_code="partial_audio_resolution"` (`5` planned, `2` resolved/processed/mixed: `music_dark_ambient_drone` `0.000–103.533s` and `sfx_wood_tree_creak_heavy` `24.5333–31.1146s`; `3` omitted/unresolved polar/ocean cues), `-14.2 LUFS` / `-1.34 dBTP` decoded AAC (`1` encode attempt, `0.0 dB` ceiling overshoot), `0`-sample narration lag, `+39.93 dB` quiet narration-pause energy increase (`-73.26 -> -33.33 dBFS`), `+40.59 dB` stereo L/R difference energy increase (`-75.71 -> -35.12 dBFS`), and matched-filter correlation `0.9236` at exact `24.5333s` for the wood creak and `0.6238` for the music drone (technical signal analysis; not human listening).
      - Verified 100% lossless visual preservation on BOTH `render_audio_fc2db728_9c465a83.mp4` and `subtitles_audio_fc2db728_9c465a83.mp4` (`3,106` frames, identical H.264 stream hashes, identical packet timing hashes, pixel-identical 3,106-frame `framemd5` hashes, `1080x1920`, `30 FPS`, `103.5333s`, `-0.3 ms` A/V duration delta, identical shared AAC hash `9534cf19...`), `21/21` image checksums, narration WAV, Vosk alignment, ASS, `4/4` scratch backups, `94/94` audio library checksums (`75` eligible, `AUDIO_AUTO_DISCOVERY_ENABLED=false`), and authenticated `GET /videos/{id}/download?captioned=true|false` (`200` byte-exact, `206` Range) + `GET /audio-library/assets/{id}/preview` (`206`).
    - **Pending Non-Blocking Defects (Not Fixed in 3G.2B.1 — Resolved in Phase 3G.2E below)**:
      - Duplicate `storyboard` revision `version=2` entries (from `complete_job` invoking `record_revision` twice before DB flush in Phase 3G.2A) -> **Fixed in Phase 3G.2E** (`app/pipeline.py::record_revision`).
      - `PipelineJob.error` on retried-then-completed job `43b9e68e...` retains Attempt 1's historical error string -> **Fixed for all future retries in Phase 3G.2E** (`app/queue/engine.py::complete_job`).
      - `music.post_duck_measurements` duration (`102.446s`, `4,517,888` samples) was `~1.087s` shorter than `103.533s` due to `sidechaincompress` trailing behavior -> **Fixed in Phase 3G.2E** (`app/audio/mixer.py::_apply_sidechain_ducking`).
29. **Phase 3G.2E Audio Planning, Matching and Reliability Improvements**:
    - **Priority 1 — Confirmed Production Technical Defect Fixes**:
      - **Sidechain Audio Tail Preservation (`app/audio/mixer.py`)**: Fixed FFmpeg 8.0 two-input `sidechaincompress` premature tail truncation in `AudioMixer._apply_sidechain_ducking` by deterministically padding both `[0:a]` and `[1:a]` with `+3.0s` (`apad=whole_len={output_total_samples + 3*sr},asetpts=PTS-STARTPTS`), running single-threaded (`-filter_complex_threads 1`), and trimming to exact `output_total_samples` (`atrim=start_sample=0:end_sample={output_total_samples},asetpts=PTS-STARTPTS[out]`). Added strict `post_duck_measurements.sample_count == output_total_samples` assertions in `mix_soundtrack` for both `music` and `ambience` buses while preserving 100% of existing gain targets, ducking curves, SFX levels, overlap attenuation, mastering, and AAC true-peak safeguards. Empirically verified `0`-sample error across 6/6 isolated runs (`19.0s` and `103.5333s`; previously `-35,084` / `-19,259` samples) and preserved fade-out tail RMS (`-31.40 dBFS` vs `-31.31 dBFS` raw bed).
      - **Monotonic Step Revision Numbering (`app/pipeline.py`)**: Hardened `record_revision` (zero DB migrations, historical rows untouched) to acquire a `VideoStep` row lock (`with_for_update()`, strictly subordinate to `Video` publication lock), query transaction-visible `MAX(VideoStepRevision.version)` combined with in-memory loaded versions, flush immediately, and append to `step.revisions` when loaded — eliminating duplicate versions across `complete_job`, `update_step_content`, `rollback_step`, `request_audio_regeneration`, `rerun_step`, `update_video_visual_style`, and `execute`.
      - **Stale Job Error Clearing (`app/queue/engine.py`)**: Updated `complete_job` to clear `job.error = None` upon successful completion (while retaining errors during active retries and terminal dead-letter failures).
    - **Priority 2 — Audio Planning Context, Prompts, Music Sections & Safe Local Matching**:
      - **Planner Context & Prompts (`app/audio/ai_planner.py`, `app/prompts/audio_plan.md`, `app/prompts/video_bible.md`)**: Removed `b_desc[:180]` visual description truncation in `build_audio_plan_prompt`; added environment `time_of_day` and `persistent_props` plus secondary beat camera motion `[camera: movement, intensity]` (no `final_prompt`, palette, or catalog leakage). Upgraded `audio_plan.md` to `audio-plan-v3:4672d5fe` balancing sound-design craft and documentary restraint with zero quotas, flexible Video Bible interpretation, independent atomic audio layers with concise 2–4 factual `identity_tags`, and `custom_music` + `narrative_section` guidance for multi-section music arcs. Clarified `video_bible.md` `sound_design_preferences` as flexible creative guidance. Measured Endurance prompt growth offline (`21,729` -> `26,587` chars, `+22.4%`, `~6,646` est tokens, zero live LLM calls).
      - **Non-Stacking Video Bible Music Promotion (`app/audio/planning.py`)**: Added `_FULL_VIDEO_MUSIC_SECTIONS` and `_select_promotable_video_bible_music_cue(...)` in `build_effective_audio_intentions` so promoting Video Bible `music_cues` to `entire_video` selects at most ONE primary cue (preferring an explicit `entire_video`/`overall`/`main` cue, else `music_cues[0]`) — preventing simultaneous music stacking in both delegation and degraded fallback while preserving multi-section `custom_music` (`narrative_section`), `omit_music`, and `music_only`.
      - **Non-Music Matching & Contextual Safety (`app/audio/catalog.py`, `app/audio/resolver.py`)**: Added `"beneath"` to `_STOPWORDS` and `_TOKEN_CANONICAL_OVERRIDES = {"woods": "woods", "moving": "move", "moved": "move"}` in `_normalize_token`. Separated `primary_identity = q_identity | q_events` from `supporting_envs = q_envs - primary_identity` in `_score_non_music_candidate` so environment tags provide additive ranking bonuses (`+1.6` / `+0.8`) without inflating the core relevance denominator. Strengthened `check_contextual_suitability` with open-outdoor vs enclosed/underground/indoor-window exclusion, dry-wind vs rain/storm exclusion, non-woodland vs woodland/temperate-wildlife exclusion (explicitly respecting requested birds/wildlife), and an explicit SFX physical-material mismatch guard (`_PHYSICAL_MATERIAL_FAMILIES`, preventing e.g. wood breaking from matching ice fracture or glass shatter unless `allow_creative_substitution=True`).
    - **Verification & Rich 125s Scalability Proof**:
      - Verified 16-scenario BEFORE/AFTER offline benchmark against the real 94-asset local catalog (`atomic_polar_wind` improved `unresolved_no_match -> resolved: amb_wind_steady_synth`, `0` false positives on compound Endurance / ice-shift / ice-fracture cues, `10/10` diverse unrelated contexts preserved).
      - Added `tests/test_phase3g2e_audio_reliability_and_matching.py` (**11/11 passed**), including a real-FFmpeg **125-second rich soundtrack scalability stress test** (`21` planned/resolved items -> `25` placements: `3` music sections with quiet interval & overlap, `3` ambience layers, `19` SFX on one bus proving hierarchical chunking `[16, 3]`, `5`-hit `repeated_events` clip reuse (`10` unique clips / `15` reuses), `3` simultaneous SFX with overlap attenuation, exact `5,512,500` samples across all 4 buses, `0`-sample narration sync, `-14.00 LUFS`, `-2.17 dBTP` PCM, `-2.75 dBTP` decoded 192k AAC, `2.14s` processing + `9.32s` mixing).
      - Confirmed `94/94` audio library checksums intact (`75` eligible, `AUDIO_AUTO_DISCOVERY_ENABLED=false`) and zero mutations to production DB or Endurance artifacts; full backend test suite passes **953 passed, 8 skipped** (0 failures). System is ready for Phase 3H controlled external discovery.
30. **Phase 3H.2 Local-First Automatic Audio Discovery Implementation**:
    - **Wikimedia Commons CC0-1.0 Discovery Package (`app/audio/discovery/`)**:
      - Added `app/audio/discovery/types.py` (`DiscoveryBudget` with hard safety clamps, shared job-scoped `DiscoverySessionTracker`, `ExternalAudioCandidate`, `DiscoveryAttemptResult`, atomic flock-protected 500-entry context-aware `FileBackedNegativeCache`, and cross-process `SharedProviderRateState`), `app/audio/discovery/http_client.py` (`SafeDiscoveryHttpClient` built on existing `httpx>=0.27` with `trust_env=False`, manual `<= 3`-hop redirect re-validation, strict HTTPS/port-443/no-userinfo/allowlist enforcement, and `_PinnedPublicNetworkBackend(httpcore.SyncBackend)` pinning single-lookup DNS resolution to validated globally public IPs while preserving TLS SNI & hostname certificate verification), `app/audio/discovery/wikimedia.py` (`WikimediaCommonsDiscoveryProvider` using official MediaWiki Action API `https://commons.wikimedia.org/w/api.php` and original files from `https://upload.wikimedia.org/`, strict fail-closed CC0-1.0 `extmetadata` & exact canonical CC0 URL verification with word-boundary conflict checks, spoken-word/pronunciation & multi-take pre-filters, factual-only metadata extraction with zero intention fabrication, private `0o700` staging, provider 40-char hex SHA-1 validation, and unconditional staging cleanup), and `app/audio/discovery/registry.py` (`get_configured_discovery_provider` requiring `AUDIO_AUTO_DISCOVERY_ENABLED=true`, background lease authorization, and valid operator `AUDIO_DISCOVERY_USER_AGENT`).
    - **Catalog Concurrency & Media Inspection Hardening (`app/audio/catalog.py`, `app/audio/inspector.py`)**:
      - Fixed the concurrent registration race in `AudioLibraryCatalog.stage_and_register_file`: runs slow media inspection outside the lock, performs duplicate `asset_id`/checksum/provider-ID checks, destination existence check, file promotion (`staged_file.replace(dest_file)`), disk validation, and atomic `catalog.json` commit strictly inside `self._lock(exclusive=True)`, and cleans `dest_file` on exception ONLY when exclusively created by that call (never deleting another worker's committed recording). Added `strict_licensing`, `reject_silent` (via `measure_stereo_audio`), `max_duration_seconds`, `max_sample_rate`, and `pre_commit_check` support.
      - Hardened `app/audio/inspector.py` (`inspect_file`, `_measure_loudness`, `measure_stereo_audio`) with `-protocol_whitelist file` (and `-nostdin` for `ffmpeg`) before `-i`, unsafe container rejection (`hls`, `applehttp`, `concat`, `dash`, `sdp`, `rtp`, `rtsp`, etc.), `channels in (1, 2)` enforcement, and duration/sample-rate bounds.
    - **Canonical Local Re-Resolution & QueueWorker Lifecycle Integration (`app/audio/resolver.py`, `app/audio/planning.py`, `app/audio/ai_planner.py`, `app/steps/storyboard.py`, `app/pipeline.py`, `app/config.py`, `.env.example`)**:
      - Refactored `AudioResolver._resolve_fresh` around one canonical `_resolve_local_pool` path: runs local-first, invokes bounded discovery ONLY when genuinely unresolved, enforces strict physical-material compatibility for auto-discovered assets without `creative_uses`, re-runs `_resolve_local_pool` after acquisition (never bypassing scoring/contextual/checksum/playback validation), and propagates `StepExecutionSupersededError`, `AudioLibraryError`, and programming errors cleanly while degrading gracefully on provider outages/rate limits.
      - Extended `ResolvedAudioPlan` with additive `resolution_mode="local_first_auto_discovery"` and `discovery_provider: str | None = None` (preserving `"local_only"` when disabled).
      - Authorized automatic discovery exclusively inside leased `QueueWorker` executions (`step._job_id` + `step._lease_token` + active `check_step_execution_active`) of initial canonical storyboard audio planning and explicit `POST /videos/{id}/audio/plan/regenerate`. Explicitly locked synchronous HTTP paths (`_reconcile_storyboard_audio_plan` for `PATCH`, `rollback`, `re_resolve`, `update_intentions`) and `mode="remix"` to strictly local-only.
      - Added configurable `audio_discovery_*` settings in `app/config.py` and `.env.example` (keeping `AUDIO_AUTO_DISCOVERY_ENABLED=false` and `AUDIO_DISCOVERY_USER_AGENT=` blank by default).
    - **Verification**: Added `tests/test_phase3h2_audio_discovery.py` (**27/27 passed** covering mocked Wikimedia transport, SSRF/DNS-rebinding/proxy/redirect blocking, strict CC0 & SHA-1 checks, corrupt/silent/5.1/oversized/malicious-m3u8 rejection, 4-thread & 3-OS-process `flock` concurrency, context-aware negative cache, shared job budgets/deadlines/cooldowns, cancellation propagation, and leased QueueWorker vs synchronous HTTP/remix isolation); confirmed `94/94` audio library checksums intact (`75` eligible, `AUDIO_AUTO_DISCOVERY_ENABLED=false`, zero live network calls or production mutations); full backend test suite passes **980 passed, 8 skipped** (0 failures). Ready for separately approved controlled live Wikimedia Commons verification.










31. **Phase 3H.3 Controlled Live Verification (2026-12-04, blocked in preflight)**:
    - Production discovery is disabled and the operator User-Agent is unset. Requested an operator email or public contact URL. The read-only production audit verified 94/94 recordings against the catalog, including checksums, with 75 eligible. No production DB, library, configuration, or video writes were performed.
    - The canonical resolver ran against a temporary copy of the production library with creative substitution disabled. Sea ice fracture was context-incompatible. Polar wind, snow footsteps, and solo hammered dulcimer documentary underscore had no match. Ocean waves and clock ticking resolved locally to `amb_pebble_beach_ocean` and `sfx_clock_ticking`.
    - API review found that the provider sends `duration` in `iiprop`, which the documented Imageinfo values omit. The actual Commons response to that request is unverified. The checksum parser accepts 40 hexadecimal characters and silently treats other encodings as absent. Verify the Action API's wire encoding and define fail-closed handling for malformed supplied hashes. The CC0 gate checks the exact canonical license URL, explicit false attribution and copyright flags, and conflicting metadata or category indicators. [MediaWiki Imageinfo documentation](https://www.mediawiki.org/wiki/API:Imageinfo)
    - Security review confirmed HTTPS allowlists, redirect revalidation, public-IP DNS pinning, and TLS hostname verification in code. The job deadline is checked at several operation boundaries, but synchronous DNS and per-operation timeouts do not guarantee a hard wall-clock deadline. FFprobe permits the `file` protocol during initial autodetection and checks the unsafe-container list afterward. The existing malicious playlist regression references loopback HTTP and does not demonstrate protection against nested local-file opens. Live downloads were withheld.
    - Discovery regression tests passed 27/27 in 7.56 seconds. Live totals were zero discovery searches, zero downloads, and zero seconds of live discovery. No live search results, CC0 decisions, acquisitions, listening files, or acquired-asset reuse evidence were produced. Provider latency and usefulness remain unmeasured.
    - Next step pending approval: confirm the Commons request schema and checksum wire encoding, address pre-probe local-file isolation and hard deadline enforcement, then rerun the bounded verification with an operator contact. Keep production discovery disabled.

    **Authorized continuation (2026-12-04)**:
    - The operator User-Agent was supplied for the isolated run only. One bounded Commons Imageinfo metadata request returned HTTP 200 in 1.03 s and confirmed a 40-character hexadecimal SHA-1 and a duration field returned with `size`. Removed the unsupported `duration` value from `iiprop`. Supplied malformed hashes now reject the candidate before download. Valid hashes are checked against the original bytes and missing optional hashes retain existing behavior. [MediaWiki Imageinfo documentation](https://www.mediawiki.org/wiki/API:Imageinfo)
    - The remaining job deadline now bounds DNS waits, connection attempts, TLS, HTTP socket operations and streaming, and is shared across the probe and all decoding/measurement subprocesses. Late DNS results cannot connect. Staged discovery media is exposed to FFprobe/FFmpeg only through a seekable descriptor with a demuxer allowlist before decoding. This path needs an FFmpeg build with the `fd` protocol and fails closed if unavailable. Strict CC0 and resolver fit checks are unchanged.
    - Discovery regression suite passed **36/36 in 6.76 s**, including malformed hashes, late DNS, socket and inspection deadline tests, and a nested local playlist rejected during probing before decoding. Offline acquisition and local reuse with and without `force_refresh=True` passed without further HTTP calls.
    - The canonical resolver used a temporary copy of the production catalog and one 45 s discovery session. All eight searches returned HTTP 200 with no API warnings or errors. The four structured CC0 searches returned no pages. The fallbacks returned no pages for sea ice fracture or snow footsteps, one unrelated polar wind result rejected for length (page 150573382, 2136.9 s against a 180 s cap), and one dulcimer result rejected for CC BY 3.0 (page 64753064). All four remained unresolved.
    - Discovery took 7.50 s, or 8.52 s including the successful metadata check. Individual search calls took 0.52–1.52 s. Zero downloads, acquisitions, or live reuse checks occurred because no candidate cleared the pre-download gates. There are no acquired recordings to preserve for listening. Commons search recall was low for these four identities under the current queries.
    - Production audit verified 94/94 recordings and checksums, 75 eligible, and discovery disabled. No production library, database, video, or settings writes. Keep discovery disabled pending approval of a follow-up with known CC0 positive controls and a separate evaluation of query recall.

32. **Phase 3H.3B Final Live Acquisition Verification (2026-12-04, blocked by license metadata)**:
    - The canonical resolver searched by sound identity with the existing Wikimedia provider and operator User-Agent against an isolated copy-on-write catalog with all 94 local recordings. The three known CC0 recordings were absent from the production catalog. The first isolation setup ran out of disk space before network access. Copy-on-write isolation completed without production writes.
    - All six searches returned HTTP 200 with no errors or warnings, and the provider inspected 16 distinct candidates across the three intentions. End-to-end discovery took 5.87 s with individual search calls taking 0.72–1.22 s. The 45 s job limit remained in effect. There were zero download attempts or registrations.
    - Bicycle bell found the intended CC0 recording (page 36081823). The provider rejected it and another CC0 bell because Imageinfo reported `Copyrighted=true`. Other candidates exceeded the size or duration cap or carried CC BY 3.0. [Bicycle bell source](https://commons.wikimedia.org/wiki/File:Bsumusictech_bike-bell.wav)
    - Notification beep found only the intended CC0 recording (page 190209769). Imageinfo reported `Copyrighted=true`, triggering rejection. [Notification beep source](https://commons.wikimedia.org/wiki/File:Simple_Happy_Beep.ogg)
    - Wind chime found the intended CC0 recording (page 23379607). Imageinfo reported `Copyrighted=true`, triggering rejection. Other candidates included non-CC0 licenses and pronunciation audio. [Wind chime source](https://commons.wikimedia.org/wiki/File:Windglockenspiel.Koshi.ogg)
    - No acquired files, acquisition checksums, or live local reuse evidence were produced. The prior 36/36 discovery suite includes offline acquisition and reuse with `force_refresh=True`. No implementation or configuration changes were made in 3H.3B. Post-run production checks found 94/94 checksums intact and 75 eligible, with discovery disabled. Pending approval, investigate why Commons emits the conflicting copyright field for these explicit CC0 dedications and establish authoritative license evidence before any change to the gate.


33. **Phase 3H.3C Copyrighted Metadata Investigation (2026-12-04, correction not justified)**:
    - Official CommonsMetadata documentation says `Copyrighted` is derived from machine-readable license template data and represents copyrighted status, with true/false values. It explicitly warns that the license fields can be unreliable for multi-licensed works. The `{{Cc-zero}}` template page describes CC0 as a public-domain dedication. Commons `Module:License` models copyright status separately from copyright license and recognizes the CC0 template. This distinction does not establish that a contradictory `Copyrighted=true` on a single-license page is benign. [CommonsMetadata documentation](https://www.mediawiki.org/wiki/Extension:CommonsMetadata/en), [CC0 template](https://commons.wikimedia.org/wiki/Template:CC0), [License module](https://commons.wikimedia.org/wiki/Module:License)
    - Three fresh metadata-only API requests returned HTTP 200. Each page had `LicenseShortName=CC0`, canonical CC0 deed URL, `AttributionRequired=false`, no restrictions, and `Copyrighted=True`, all with `source=commons-desc-page`. This exactly reproduces Phase 3H.3B. Their public file pages show the CC0 dedication, but the API/template-derived copyright flag is contradictory. Official docs warn about multi-license cases, but do not specifically explain why these CC0 pages emit true or authorize ignoring it.
    - Evidence is insufficient for a safe licensing correction. The strict fail-closed gate remains unchanged, and no live acquisitions or audio downloads were attempted. Targeted acquisition verification and its reuse checks remain pending.

34. **Phase 3H Closed and Phase 3G.3 Fresh Generation Preflight (2026-12-04)**:
    - Phase 3H implementation and safeguards are preserved. Production activation is deferred because Wikimedia Commons Imageinfo returned contradictory `Copyrighted=True` alongside explicit CC0 fields. `AUDIO_AUTO_DISCOVERY_ENABLED=false` remains configured.
    - Read-only preflight confirms 94/94 production recordings validate on disk and by checksum, with 75 eligible. Audio planner prompt is `audio-plan-v3:4672d5fe`. Phase 3G.2E reliability changes are present, including complete audio planning context and prompt revision, non-stacking video-bible music promotion, and prior retry, revision, ducking-duration fixes.
    - `.env` has OpenAI LLM/model, OpenAI image provider/model, and Kokoro voiceover settings populated. Global `LLM_PROVIDER=openai`, `IMAGE_PROVIDER=openai`, `VOICEOVER_PROVIDER=kokoro`. No subtitle provider override was found, so the configured default is acoustic.
    - Pending/running jobs could not be verified. Configured `DATABASE_URL` points to local PostgreSQL at localhost:5432, where connection was refused even after read-only access was allowed. The application may be started with the repository's normal API and QueueWorker lifecycle, but successful generation is contingent on PostgreSQL being available and any configured provider credentials being usable. The worker process and model files were not verified in this read-only check.
    - Phase 3G.3 generation inputs still needed from the operator: topic, target duration, audience/angle or creative brief, and any required constraints. No video was generated and no database or production library writes were made.

    - **Database recheck after operator started Docker (2026-12-04)**: Docker reports the `db` service running. A read-only PostgreSQL query succeeded and found 145 completed jobs, 2 dead-letter jobs, and no queued or running jobs. Only the database container is running; an API or QueueWorker container was not listed. Production readiness findings otherwise unchanged.
