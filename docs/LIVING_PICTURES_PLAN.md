# Living Pictures: how to add it to Shorts Studio

Status on 2026-12-31: **planned, nothing in this app has been changed yet.** A 20-second test works outside the app. All of its code is in the appendix.

## Start here (for a new chat)

The owner can paste this:

> Read docs/LIVING_PICTURES_PLAN.md and AGENTS.md. Start with Phase 1 only. Use very simple language with me. Ask me before any paid API call, new dependency, database migration or Git command. Stop after Phase 1 and show me the results.

Read sections 1 to 8 first. Open the appendix only when you port the code.

## 1. What we are building

Today every still picture gets a simple zoom or pan. Living Pictures makes the picture itself seem alive:

- People, animals and vehicles are cut out and move on their own.
- Near things move more than far things, which gives depth.
- Rain, fog, dust, lightning and flickering lamps are drawn by code.
- The picture shakes on a hit, such as a door slam.

No AI video tool is used and no new pictures are made.

**Rule for every doubt: use today's zoom.** A plain picture is better than rain in a bedroom.

## 2. What the test proved

| | |
|---|---|
| Source video | `storage/d695eb9d-da57-4f6e-8bd5-d4eee234e1d1` (train story), 18.45 s to 39.2 s |
| Pictures used | `scene_03_beat_01`, `scene_04_beat_01`, `scene_04_beat_02`, `scene_05_beat_01`, `scene_05_beat_02` |
| Result | `/Users/jenilmangukiya/projects/roblox/renders/train_story_motion_test_1080x1920.mp4` |
| Before and after | `/Users/jenilmangukiya/projects/roblox/renders/train_story_before_after.mp4` |
| Render speed | 623 frames in about 25 s at 1080x1920, on the owner's Mac |
| Cut-outs | 5 pictures in 44 s, including starting Swift |

What was done **by hand** and must become automatic: lamp positions, roof line for rain, inside or outside, who moves and how, camera moves, window areas, the lightning and slam times, and all sound choices.

Problems seen:

- The Mac cut-out tool missed the puppy in one picture. Running it again on a crop around the puppy worked.
- The filled background behind a person is blurry. Big movements show it. Keep movements small.
- When the train was shown smaller than in the picture, a ghost edge appeared. Do not scale a cut-out below about 0.96.
- Each person is one flat piece. Legs, arms and mouths cannot move.
- The render script did not exit by itself until `process.exit` was added.

## 3. How it fits the current pipeline

Current steps (`app/pipeline.py`, `STEPS`):

`creative -> video_bible -> storyboard -> images -> voiceover -> render -> subtitles`

**Recommended first version: do not add a new step.** Do the work inside `render`, before the clips are encoded. A new step would also need changes to stored videos, step order, stale rules, approvals and the frontend. Add one later only if the owner wants a separate review screen.

`generate_render_step` in `app/steps/render.py` already makes one silent clip per visual beat:

1. `_calculate_beat_frame_allocations` gives each beat an exact number of frames (`b_frames`).
2. `_resolve_beat_image` finds the picture.
3. `resolve_beat_motion_plan` and `build_ffmpeg_zoompan_filter` make the zoom.
4. FFmpeg writes `scene_XX_beat_YY.mp4` (`seg_path`).
5. All clips are joined with `-c copy`, then the sound is added.

**The change goes at point 4.** For a beat with a valid living plan, make `seg_path` with the new renderer. For every other beat, keep the FFmpeg command as it is.

New flow inside render:

```
for each beat
  picture hash -> cached plan? -> no: ask the AI, check the answer, save it
               -> cached cut-outs? -> no: run the cut-out tool, fill the background, save them
  plan is good  -> living clip (exactly b_frames frames)
  anything else -> today's zoom clip
```

## 4. New parts to write

Suggested package: `app/living/`

| File | Job |
|---|---|
| `schemas.py` | The `LivingPlan` model (section 5) |
| `planner.py` | Sends a small copy of the picture to the AI, gets a `LivingPlan` |
| `validator.py` | Safety rules in code (section 6). Returns a clean plan or "use zoom" with a reason |
| `cutout.py` + `cutout.swift` | Cuts out the subjects. Retries missed ones on a crop |
| `fill.py` | Fills the background behind them |
| `renderer.py` + `web/scene.js` + `web/render.mjs` | Draws the clip |
| `cache.py` | Saves plans, masks and filled backgrounds |
| `app/prompts/living_plan_v1.md` | The AI instructions |

### Settings (`app/config.py`)

- `living_pictures_enabled: bool = False` (must stay off by default)
- `living_max_beats_per_video: int = 40`
- `living_plan_image_width: int = 512`
- `living_chrome_binary: str | None = None`
- `llm_provider_living_plan` and `llm_model_living_plan`, both `str | None = None`

An on/off choice per channel or video comes in Phase 4. Check how those settings are stored before deciding whether a migration is needed.

### Asking the AI

- Add `"living_plan"` to `ALLOWED_TASKS` in `app/llm/router.py`.
- The LLM layer accepts **text only** today (`generate_structured(prompt, response_model, ...)`). Add a separate method that takes image bytes, for example `generate_structured_with_images`. Leave the existing methods and their callers alone. Support OpenAI and mock first; other providers should raise a clear "not supported" error, which means zoom.
- Keep the existing retry, timeout, `operation_scope` and token-count behaviour.
- One request per picture. Send a 512-pixel-wide JPEG copy, never the full picture.
- Also send the beat's `narration_text`, `visual_description`, `shot_type`, `motion`, duration, and the weather chosen for the scene.
- Treat text inside a picture as content, not as instructions.

### Weather must match between pictures

Before the picture requests, make **one** text request for the whole story: for each scene, choose `none`, `rain`, `fog`, `snow` or `storm`, based on the narration and visual descriptions. Default to `none`. The picture request may turn weather off (it is indoors) but may not invent it. This stops rain from appearing and vanishing between shots.

### Cut-outs

`cutout.swift` uses `VNGenerateForegroundInstanceMaskRequest` from Apple's Vision framework. It is free and local, but **works only on a Mac (macOS 14 or newer)**.

- Compile it once and reuse the program. Running `swift file.swift` each time is slow.
- Compare the masks with the subjects the AI listed. If one has no matching mask, run it again on a crop of that subject's box with a 15% margin.
- If it still fails, that subject does not move. Weather and lamps can still be used.
- On a Linux server a different tool is needed. That is a new dependency and needs the owner's approval. Until then, use zoom there.

### Renderer

The test uses headless Chrome (WebGL) through `puppeteer-core`, sending frames to FFmpeg.

- **`puppeteer-core` and Chrome are new requirements. Ask the owner first.**
- Open the browser **once per video**, not once per beat. Starting it takes seconds.
- Give the script a JSON job file. Serve only that job's files on `127.0.0.1` with a random port.
- Remove `caption()` from `scene.js`. Captions belong to the `subtitles` step.
- Remove the final fade, `WORDS`, and the fixed `SHOTS`. Build them from the plan.
- Replace fixed values in the shader (window boxes for picture 5, roof lines) with values from the plan.
- Always close Chrome, also after a timeout or a cancelled job. `_run_process_tree` in `app/steps/subtitles.py` shows the pattern for stopping a whole process group.
- Use `remaining_timeout` and `run_subprocess` from `app/operations.py`, like the rest of render.

**Clips must match the zoom clips exactly, because they are joined with `-c copy`:**

- Same size, fps, `libx264`, `-preset fast`, `-crf 19`, `yuv420p`, no audio.
- Exactly `b_frames` frames.
- Same colour handling. The current zoom clips carry no colour tags, while the test script adds BT.709 tags. Compare the same picture through both paths and make the colours match.

## 5. The plan the AI returns

All positions are 0 to 1, from the top left of the full 1024x1536 picture.

```python
class LivingSubject(BaseModel):
    name: str                      # "Leo", "puppy", "train"
    box: tuple[float, float, float, float]   # left, top, right, bottom
    kind: Literal["person", "animal", "vehicle", "object"]
    action: Literal["still", "breathe", "sway", "run", "jump", "drive_in", "shake"]
    direction: Literal["left", "right", "none"]
    strength: float                # 0 to 1

class LivingLamp(BaseModel):
    x: float
    y: float
    radius: float                  # 0.05 to 0.3
    color: Literal["warm", "cool", "red"]
    flicker: Literal["none", "gentle", "broken"]

class LivingPlan(BaseModel):
    place: Literal["inside", "outside", "mixed", "unclear"]
    weather: Literal["none", "rain", "fog", "snow", "storm"]
    open_sky: list[tuple[float, float]]   # polygon where weather may be drawn; empty = nowhere
    horizon_y: float
    fog: float                     # 0 to 1
    dust: float                    # 0 to 1
    subjects: list[LivingSubject]  # at most 2 in version 1
    lamps: list[LivingLamp]        # at most 3
    impact_word: str | None        # an exact word from the narration, such as "slammed"
    confidence: float              # 0 to 1
    reason: str                    # one short sentence
```

Notes:

- `open_sky` replaces the hand-made roof line. Draw the polygon into a small mask, blur its edge slightly, and use it for rain and snow.
- The code finds the time of `impact_word` from the saved word timing. The AI never gives times.
- `action` is a name, not numbers. The code owns the real movement values, so the AI cannot make something fly off the screen.

### Movement values that worked in the test

| Action | Values |
|---|---|
| breathe | height stretch 0.6% to 1.5%, speed `sin(t * 2.6)` |
| sway | sideways 0.4%, turn 0.012 rad |
| run | slide 12% over the shot, bounce 1.1%, turn 0.035 rad |
| jump | slide 9%, arc 5% high, turn from -0.3 to 0.16 rad |
| drive_in | size 0.965 to 1.1, plus a tiny shake |
| impact | picture shake 1.8%, fading with `exp(-5t)` |
| camera | zoom about 1.05 to 1.2 |

## 6. Safety rules in code

Use today's zoom when any of these is true:

- `confidence` is below 0.6, or `place` is `unclear`.
- The picture is a chart, diagram, map or text page (check `visual_technique` and `visual_intent` too).
- The AI, cut-out tool, or renderer fails or times out.
- The finished clip has the wrong number of frames or is empty.

Clean the plan otherwise:

- `inside`: remove rain, snow and lightning. Windows are not handled in version 1.
- Weather other than what the story chose: remove it.
- Empty `open_sky`: no rain or snow.
- A subject whose mask covers less than 0.5% or more than 60% of the picture: do not move it.
- A subject touching the picture edge: only `breathe` or `sway`. Moving it would show a cut edge.
- Keep every subject's movement inside the picture.
- Clamp all numbers. Refuse NaN.
- Flashes: no more than 3 per second, to protect people sensitive to flashing light.

## 7. Parts of the app that can break

1. **Audio-only shortcut (most important).** Render can skip video work if nothing visual changed. `beat_visual_descriptors` is built in **two places** in `app/steps/render.py`: `generate_render_step` and `check_video_audio_remux_eligibility`. Both must add the same `living` entry (plan hash, renderer version, and whether it fell back to zoom).
   - Add the entry only for living beats. Otherwise old videos get a new hash and lose the shortcut.
   - The check must only read saved results. It must never call the AI or make cut-outs.
2. **Saved results.** Key plans by picture hash, narration text, scene weather, prompt version and model. Key masks by picture hash and tool version. A retried job must not pay again.
3. **Edited pictures.** A changed picture has a new hash, so it gets a new plan automatically. Keep passing `expected_image_revision_fingerprint` when the file is published.
4. **Stage time limit.** A stage attempt gets 900 seconds by default. Making plans, cut-outs and clips for a long video needs measuring. Save each finished plan at once so a retry continues from there.
5. **Cancelled jobs.** Call `ensure_active()` between beats. Publish only through `atomic_promote_file`.
6. **`classify_storyboard_changes`.** If plans are ever stored inside storyboard beats, editing one must not remake images. Version 1 stores them outside the storyboard to avoid this.
7. **Old videos.** They must still open and render with the feature off.

Save these in the render output for each beat: `living_used`, `living_fallback_reason`, `living_plan_hash`. Also save total plan tokens and cost.

## 8. Work plan

Stop after each phase and show the owner the result.

### Phase 1: test the AI on the 35 train-story pictures, outside the pipeline

1. Write the schema, prompt, validator and a script such as `scripts/try_living_plan.py`.
2. **Ask before running. It is a paid call, about $0.15 to $0.30 in total.** Run one picture first and report the real token count.
3. Run all 35 pictures of the train story.
4. Make a contact sheet: each picture with its lamps, sky area and subject boxes drawn on top.
5. Count mistakes: inside/outside, sky area, lamps, subjects, missed cut-outs.

**Go on only if** inside/outside is right on every picture, and at least 90% of the rest is right or safely falls back to zoom.

### Phase 2: renderer

1. Port `scene.js` so that it is driven by a plan, without captions.
2. Make clips for the five test pictures and compare them with the test video.
3. Join living and zoom clips and check frame counts, colours and the joins.

### Phase 3: connect it to render, switched off by default

1. Add the setting, the seam in `generate_render_step`, saved results and fallbacks.
2. Update both descriptor places (section 7.1).
3. Tests: feature off gives the same commands and hashes as today; AI failure, cut-out failure and render failure all give zoom; frame counts match; a retry makes no second AI call; the audio-only shortcut works for living videos; old videos still render.
4. Render the whole train story and watch it.

### Phase 4: frontend and choices

Frontend folder: `/Users/jenilmangukiya/projects/Short-studio/Short-studio-frontend`. Read its `AGENTS.md` first; its Next.js version differs from older ones.

- On/off for the channel or video.
- On/off for each beat in `VisualBeatCard.tsx`, beside the current motion settings.
- Show "Living" or "Zoom", with the reason, in `RenderOutputView.tsx`.

### Separate small tasks

- **Bigger captions (easy, no AI cost).** Add a new style in `app/subtitles/styles.py`. The test used 98 px heavy text, 2 or 3 words at a time, yellow for the spoken word, a black outline and no box, centred at y = 1345 of 1920. Keep the current styles unchanged. The preview (`SubtitleOverlay.tsx`) and the Skia version copy these values, so update them too. The Skia version draws only the bottom 600 pixels (from y = 1320), so this position needs a taller area there.
- **Quiet before a scare.** The test lowered everything except the voice to 6% for about half a second before the slam. In the app this belongs in the audio plan and mixer, tied to `impact_word`.
- **Picture check.** Compare each picture with its story line and flag wrong ones. The dragon video (`c99b4078-...`) ends on a dragon that does not match the drawing.

## 9. Cost and time (estimates)

Prices per 1M tokens, checked in December 2026: GPT-6.2 Sol $2 in and $10 out; GPT-6.1 Terra $1 and $5. Check them again before use.

| For a video with about 35 pictures | Estimate |
|---|---|
| AI plans on Sol, full-size pictures | about $0.30 |
| AI plans on Sol, 512-pixel copies and short answers | about $0.15 to $0.20 |
| Cut-outs and drawing | no API cost |
| Extra time | about 5 to 10 minutes |

A 1024x1536 picture is about 1,536 tokens if the model counts 32x32 squares as one token each. This was **not confirmed for GPT-6.2 Sol**, so measure it in Phase 1. Thinking tokens add to the cost.

## 10. Questions for the owner

1. Is it OK to add `puppeteer-core` and need Chrome on the computer that makes videos?
2. Will the app always make videos on this Mac, or on a Linux server later?
3. Which AI model should make the plans: Sol or the cheaper Terra?

## Appendix: the working test code

Copied from `/Users/jenilmangukiya/projects/roblox/image-motion-test/`. It is a prototype, not production code. That folder also has the five pictures and masks.

How it ran: `cutout.swift` -> `fill.py` -> `sound.py` -> `render.mjs`. `words.js` only held the caption timing: `window.WORDS = [["When", 0.24, 0.42], ...]`.

Parts of `scene.js` made only for this test: `SHOTS`, `SLAM`, the window boxes `L` and `R`, the tunnel, and the numbers inside `roof`.

### cutout.swift: finds and cuts out the subjects

~~~~swift
// Finds the people and animals in a picture, using the Mac's own Vision tool. Writes one mask per subject.
import Vision
import CoreImage
import Foundation
let a = CommandLine.arguments, ctx = CIContext()
for n in a.dropFirst(3) {
  let h = VNImageRequestHandler(url: URL(fileURLWithPath: "\(a[1])/\(n).png")), r = VNGenerateForegroundInstanceMaskRequest()
  try h.perform([r])
  guard let o = r.results?.first else { print(n, "nothing found"); continue }
  for i in o.allInstances {
    let m = CIImage(cvPixelBuffer: try o.generateScaledMaskForImage(forInstances: IndexSet(integer: i), from: h))
    try ctx.writePNGRepresentation(of: m, to: URL(fileURLWithPath: "\(a[2])/\(n)_\(i).png"), format: .L8, colorSpace: CGColorSpace(name: CGColorSpace.linearGray)!)
  }
  print(n, "subjects:", o.allInstances.count)
}
~~~~

### fill.py: fills the background behind them (picture 1 has a special case for the train)

~~~~python
"""Paints over the cut-out people, so there is background behind them when they move."""
import sys, numpy as np
from PIL import Image, ImageFilter
W, crop = sys.argv[1], sys.argv[2]
m = Image.new("L", (1024, 1536)); m.paste(Image.open(crop).convert("L"), (510, 730)); m.save(f"{W}/masks/5_2.png")
def half(a): return (a[0::2, 0::2] + a[1::2, 0::2] + a[0::2, 1::2] + a[1::2, 1::2]) / 4
def fill(c, w):
    if min(w.shape) <= 4 or w.min() > 0.999: return c / np.maximum(w, 1e-6)[..., None]
    if w.shape[0] % 2 or w.shape[1] % 2: return c / np.maximum(w, 1e-6)[..., None] if w.min() > 0 else c + (1 - w)[..., None] * (c.sum((0, 1)) / max(w.sum(), 1e-6))
    c2, w2 = half(c), half(w); low = fill(c2, w2)
    up = np.asarray(low).repeat(2, 0).repeat(2, 1); k = 5; p = np.pad(up, ((1, 1), (1, 1), (0, 0)), "edge")
    up = sum(p[i:i + up.shape[0], j:j + up.shape[1]] for i in range(3) for j in range(3)) / 9
    return c + (1 - np.minimum(w, 1))[..., None] * up
for n, parts in {1: [1], 2: [1], 3: [1], 4: [1, 2], 5: [1, 2]}.items():
    img = np.asarray(Image.open(f"{W}/pictures/{n}.png").convert("RGB")).astype(float)
    hole = np.zeros((1536, 1024))
    for p in parts: hole = np.maximum(hole, np.asarray(Image.open(f"{W}/masks/{n}_{p}.png").convert("L").filter(ImageFilter.MaxFilter(15))).astype(float) / 255)
    w = (hole < 0.02).astype(float)
    out = fill(img * w[..., None], w)
    if n == 1:  # Behind the train: continue the wall on its left, slightly darker
        for y in range(1536):
            xs = np.nonzero(hole[y] > 0.02)[0]
            if len(xs): e = xs[0]; src = np.clip(2 * e - xs - 1, 0, 1023); k = np.clip((260 - (xs - e)) / 120, 0, 1)[:, None]; out[y, xs] = (img[y, src] * k + out[y, xs] * (1 - k)) * 0.8
    grain = np.random.default_rng(1).normal(0, 3, (1536, 1024, 1)) * hole[..., None]
    Image.fromarray(np.clip(out + grain, 0, 255).astype("uint8")).save(f"{W}/pictures/{n}_back.png")
~~~~

### scene.js: draws every frame

~~~~javascript
// The test: five pictures, each with depth, moving people, weather and light. Times are in seconds.
// Picture positions run from 0 to 1, left to right and top to bottom.
const DUR = 20.75, SLAM = 16.3, clamp = (x, a = 0, b = 1) => Math.min(b, Math.max(a, x)), mix = (a, b, k) => a + (b - a) * k, ease = (x) => { x = clamp(x); return x * x * (3 - 2 * x); }, out = (x) => 1 - (1 - clamp(x)) ** 3;
const breathe = (t, k = 1) => ({ sy: 1 + 0.006 * k * Math.sin(t * 2.6) });
// view: centre x, centre y, zoom. part: movement of each cut-out person. near: how much closer than the background they are.
const SHOTS = [
  { at: 0, pic: 1, view: (k) => [mix(0.47, 0.52, k), 0.5, mix(1.04, 1.16, k)], horizon: 0.58, near: [0.25, 0],
    part: (t, k) => [{ pivot: [0.93, 0.56], s: mix(0.965, 1.1, out(k * 1.15)), y: 0.0012 * Math.sin(t * 31) }],
    lamps: [[0.85, 0.30, 0.13, 1], [0.085, 0.39, 0.08, 0.7], [0.527, 0.57, 0.12, 1, "red"]], fog: [0.62, 0.45, 0.72], rain: [1, 0.74, 0.6, 1], flash: [0.12, 1.55], shake: (t) => 0.0016 * (1 - t / 4) },
  { at: 3.62, pic: 2, view: (k) => [mix(0.48, 0.46, k), mix(0.47, 0.43, k), mix(1.08, 1.34, ease(k))], horizon: 0.62, near: [0.7, 0],
    part: (t) => [{ pivot: [0.45, 0.68], ...breathe(t, 2), r: 0.012 * Math.sin(t * 1.5), x: 0.004 * Math.sin(t * 1.1) }],
    lamps: [[0.05, 0.235, 0.22, 1]], fog: [0.12, 0.7, 0.3], dust: 1, flash: [2.0], shake: () => 0 },
  { at: 6.68, pic: 3, view: (k) => [mix(0.455, 0.53, k), 0.5, mix(1.05, 1.12, k)], horizon: 0.5, near: [1.5, 0],
    part: (t) => [{ pivot: [0.15, 0.86], ...breathe(t, 2), x: -0.012 + 0.004 * Math.sin(t * 1.3) }], bend: [0.55, 0.47, 0.17, 0.009],
    lamps: [[0.38, 0.155, 0.12, 1], [0.30, 0.38, 0.1, 0.8]], fog: [0.6, 0.45, 0.8], rain: [2, -0.31, 0.27, 0.9], shake: () => 0 },
  { at: 9.6, pic: 3, view: (k) => [mix(0.62, 0.58, k), mix(0.50, 0.47, k), mix(1.75, 2.0, ease(k))], horizon: 0.5, near: [1.2, 0],
    part: (t) => [{ pivot: [0.15, 0.86] }], bend: [0.55, 0.47, 0.17, 0.013],
    lamps: [[0.38, 0.155, 0.12, 1], [0.30, 0.38, 0.1, 0.8]], fog: [0.75, 0.45, 0.85], rain: [2, -0.31, 0.27, 0.9], shake: () => 0 },
  { at: 11.85, pic: 4, view: (k) => [mix(0.48, 0.585, ease(k)), mix(0.5, 0.48, k), mix(1.08, 1.2, k)], horizon: 0.6, near: [0.8, 0.5],
    part: (t, k) => { const j = out(clamp(k * 1.25)), g = t * 12.5;
      return [{ pivot: [0.22, 0.62], x: mix(-0.09, 0.03, k), y: -0.011 * Math.abs(Math.sin(g / 2)), r: 0.035 * Math.sin(g / 2) + 0.02 }, { pivot: [0.74, 0.48], x: mix(-0.075, 0.015, j), y: mix(0.055, 0.0, j) - 0.05 * Math.sin(Math.PI * j), r: mix(-0.3, 0.16, j) }]; },
    lamps: [[0.055, 0.295, 0.11, 1], [0.82, 0.3, 0.3, 0.35]], fog: [0.4, 0.4, 0.75], rain: [3, 0, 0.1, 1], shake: () => 0.0012 },
  { at: 14.42, pic: 5, view: (k) => [0.5, mix(0.49, 0.47, k), mix(1.05, 1.12, k)], horizon: 0.7, near: [0.7, 0.9],
    part: (t, k, T) => { const h = Math.exp(-Math.max(0, T - SLAM) * 5) * (T > SLAM); return [{ pivot: [0.36, 0.71], ...breathe(t, 1.5), x: 0.018 * h, r: 0.05 * h, y: -0.012 * h }, { pivot: [0.65, 0.7], ...breathe(t * 1.7, 2.5), y: -0.02 * h, r: -0.05 * h }]; },
    lamps: [[0.885, 0.19, 0.2, 1]], fog: [0.15, 0.6, 0.6], dust: 0.8, windows: 1, shake: (t, T) => (T > SLAM ? 0.018 * Math.exp(-(T - SLAM) * 5) : 0) },
  { at: 17.75, pic: 5, view: (k) => [mix(0.5, 0.47, k), mix(0.5, 0.49, k), mix(1.42, 1.56, ease(k))], horizon: 0.7, near: [0.7, 0.9],
    part: (t) => [{ pivot: [0.36, 0.71], ...breathe(t, 2), x: 0.003 * Math.sin(t * 5), r: 0.006 * Math.sin(t * 2.2) }, { pivot: [0.65, 0.7], ...breathe(t * 1.7, 2.5) }],
    lamps: [[0.885, 0.19, 0.2, 1]], fog: [0.12, 0.6, 0.6], dust: 0.8, windows: 1, shake: () => 0.0014 },
];
const FRAG = `#version 300 es
precision highp float; in vec2 v; out vec4 o;
uniform sampler2D uBack, uPic, uM0, uM1; uniform float T, horizon, fogPower, fogTop, fogBottom, rainKind, rainA, rainB, rainPower, flash, dust, windows, tunnel, slide, sweep; uniform vec3 view; uniform vec2 near, shake, centre;
uniform vec4 pA[2], pB[2], lamp[3], bend; uniform vec3 lampCol[3];
float h(vec2 p) { p = fract(p * vec2(123.34, 456.21)); p += dot(p, p + 45.32); return fract(p.x * p.y); }
float n(vec2 p) { vec2 i = floor(p), f = fract(p); f = f * f * (3. - 2. * f); return mix(mix(h(i), h(i + vec2(1, 0)), f.x), mix(h(i + vec2(0, 1)), h(i + 1.), f.x), f.y); }
float fbm(vec2 p) { float s = 0., a = .5; for (int i = 0; i < 5; i++) { s += a * n(p); p = p * 2.03 + 7.1; a *= .5; } return s; }
const float AR = 1.5; // picture height / width
vec2 part(vec2 p, vec4 a, vec4 b) { vec2 d = p - a.xy - b.xy; d.y *= AR; float c = cos(-a.z), s = sin(-a.z); d = mat2(c, s, -s, c) * d; d /= a.w; d.y /= b.z; d.y /= AR; return a.xy + d; }
float box(vec2 p, vec4 r) { vec2 c = (r.xy + r.zw) / 2., s = (r.zw - r.xy) / 2.; vec2 q = (abs(p - c) - s) * vec2(1, AR) + .025; return 1. - smoothstep(-.002, .003, length(max(q, 0.)) - .025); }
float rain(vec2 u, float s, float sp) { u.x += u.y * .07; vec2 g = u * vec2(s, s * .055); float c = h(vec2(floor(g.x), s)); g.y -= T * sp * (.8 + .4 * c) + c * 17.; float r = h(vec2(floor(g.x), floor(g.y))); float f = fract(g.x), y = fract(g.y); return step(.62, r) * smoothstep(.5, .0, abs(f - .5) * 3.2) * smoothstep(0., .5, y) * smoothstep(1., .85, y); }
float motes(vec2 u, float s) { u.y += T * .012; u.x += .01 * sin(T * .5 + u.y * 9.); vec2 g = u * s, i = floor(g); vec2 c = vec2(h(i), h(i + 9.)) * .7 + .15; return smoothstep(.07, .0, length(fract(g) - c)) * step(.72, h(i + 3.)) * (.5 + .5 * sin(T * 1.7 + 30. * h(i + 5.))); }
void main() {
  vec2 e = vec2(v.x, 1. - v.y), sc = (e - .5) * vec2(.84375, 1.);
  float z = view.z; vec2 p = view.xy + shake + sc / z;
  float ground = smoothstep(horizon - .05, 1.1, p.y);
  vec2 move = view.xy - centre; float push = z - 1.;
  // The further away something is, the less it moves with the camera
  vec2 q = p - move * (.35 - .5 * ground) * .6 + (p - view.xy) * push * .16 * (1. - ground);
  if (bend.w > 0.) { vec2 d = (q - bend.xy) * vec2(1, AR); float g = exp(-dot(d, d) / (bend.z * bend.z)); q += g * bend.w * vec2(sin(T * 2.1), .7 * sin(T * 3.3 + 1. + q.x * 9.)); }
  q = clamp(q, .002, .998);
  vec3 c = texture(uBack, q).rgb;
  float sky = 1.;
  if (windows > .5) { vec4 L = vec4(.228, .055, .425, .385), R = vec4(.522, .055, .72, .385); float a = box(q, L), b = box(q, R), w = max(a, b);
    if (w > 0.) { float u = a > b ? (q.x - L.x) / (L.z - L.x) : (q.x - R.x) / (R.z - R.x) + 1.1; float m = abs(fract(u * .5 + slide) * 2. - 1.); vec3 s = texture(uPic, vec2(mix(.575, .705, m), q.y)).rgb;
      vec3 dark = vec3(.012, .014, .022) + .05 * fbm(vec2(u * 3. + slide * 14., q.y * 26.)) * vec3(.5, .55, .8); float l = fract(u * .5 + slide * 1.6); dark += vec3(1., .62, .25) * smoothstep(.09, .0, abs(l - .5)) * smoothstep(.12, .0, abs(q.y - .16)) * 1.3;
      vec3 seen = slide > 0. ? mix(s, dark, tunnel) : c; seen += .05 * smoothstep(.04, .0, abs(fract((q.x + q.y * .5) * 3.) - .5)); c = mix(c, seen, w); } }
  float warm0 = clamp((c.r - c.b) * 2.2, 0., 1.);
  c *= 1. + flash * vec3(1.3, 1.6, 2.4) * (1. - warm0 * .7);
  vec3 lights = vec3(0.); float glowSum = 0.;
  for (int i = 0; i < 3; i++) { if (lamp[i].z <= 0.) continue; vec2 d = (q - lamp[i].xy) * vec2(1, AR); float r = length(d) / lamp[i].z; lights += lampCol[i] * lamp[i].w * (exp(-r * r * 5.) * .55 + exp(-r * 2.2) * .22); glowSum += lamp[i].w; }
  float flick = lamp[0].w; c *= mix(1., .55 + .5 * flick, warm0 * .8);
  float roof = rainKind < .5 ? 0. : rainKind < 1.5 ? smoothstep(-.01, .01, q.y - (q.x - rainB) * rainA) * smoothstep(.9, .86, q.x) : rainKind < 2.5 ? smoothstep(-.01, .01, q.y - .11 - (q.x - rainB) * rainA) * smoothstep(rainB - .01, rainB + .01, q.x) : smoothstep(rainB - .03, rainB + .03, q.x);
  float fz = smoothstep(fogTop - .3, fogTop + .1, q.y) * smoothstep(fogBottom + .25, fogBottom - .1, q.y);
  float f = fbm(vec2(q.x * 3. - T * .10, q.y * 6. + T * .025) + .8 * fbm(q * 5. + T * .06)); f = smoothstep(.33, .85, f) * fz * fogPower;
  vec3 fogCol = mix(vec3(.22, .27, .38), vec3(.55, .40, .24), clamp(dot(lights, vec3(1.)) * 1.2, 0., 1.)) * (1. + flash * 1.5);
  c = mix(c, fogCol, clamp(f, 0., .8)); c += lights * (1. + 1.3 * f);
  float rn = rain(e * vec2(1, 1.78), 70., 3.6) * .13 + rain(e * vec2(1, 1.78) + 3., 42., 3.) * .16; vec3 rc = vec3(.6, .7, .95) + lights * 3. + flash;
  if (rainKind > 1.5 && rainKind < 2.5) c += rn * roof * rainPower * rc;
  c += sweep * vec3(.6, .36, .14) * .9 * c;
  // The cut-out people, in front of the fog
  for (int i = 0; i < 2; i++) { float d = i == 0 ? near.x : near.y; if (d <= 0.) continue; vec2 s = p + move * d * .35 - (p - view.xy) * push * d * .07; s = part(s, pA[i], pB[i]); if (s.x < 0. || s.x > 1. || s.y < 0. || s.y > 1.) continue;
    float a = i == 0 ? texture(uM0, s).r : texture(uM1, s).r; a = smoothstep(.45, .9, a); vec3 k = texture(uPic, s).rgb; float w = clamp((k.r - k.b) * 2.2, 0., 1.);
    k *= 1. + flash * vec3(.9, 1.1, 1.6); k *= mix(1., .72 + .3 * flick, .8 * w); k += sweep * vec3(.55, .32, .12) * .4 * (k + .15); if (windows > .5) k *= mix(1., .82, tunnel); if (rainKind > .5 && rainKind < 1.5) k = mix(k, fogCol, f * .45);
    c = mix(c, k, a); }
  if (rainKind > .5 && (rainKind < 1.5 || rainKind > 2.5)) c += rn * roof * rainPower * rc;
  float ff = fbm(vec2(e.x * 1.6 - T * .16, e.y * 3.2)); c = mix(c, fogCol * .9, smoothstep(.45, .95, ff) * smoothstep(.55, 1., e.y) * fogPower * .55);
  c += dust * vec3(1., .75, .45) * (motes(e * vec2(1, 1.78), 9.) * .35 + motes(e * vec2(1, 1.78) + 5., 15.) * .22);
  vec2 g = e - .5; c *= 1. - .55 * smoothstep(.3, .85, length(g * vec2(.9, 1.)));
  c += (h(e * 917. + fract(T) * 13.) - .5) * .022;
  o = vec4(clamp(c, 0., 1.), 1.);
}`;
const cv = document.createElement("canvas"); cv.width = 1080; cv.height = 1920; const gl = cv.getContext("webgl2", { preserveDrawingBuffer: true }), page = document.querySelector("canvas"), cx = page.getContext("2d");
const sh = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw Error(gl.getShaderInfoLog(s)); return s; };
const pr = gl.createProgram(); gl.attachShader(pr, sh(gl.VERTEX_SHADER, "#version 300 es\nin vec2 a; out vec2 v; void main(){ v = a*.5+.5; gl_Position = vec4(a,0,1); }")); gl.attachShader(pr, sh(gl.FRAGMENT_SHADER, FRAG)); gl.linkProgram(pr); if (!gl.getProgramParameter(pr, gl.LINK_STATUS)) throw Error(gl.getProgramInfoLog(pr)); gl.useProgram(pr);
gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer()); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW); gl.enableVertexAttribArray(0); gl.bindAttribLocation(pr, 0, "a"); gl.vertexAttribPointer(gl.getAttribLocation(pr, "a"), 2, gl.FLOAT, false, 0, 0);
const U = (k) => gl.getUniformLocation(pr, k), f1 = (k, x) => gl.uniform1f(U(k), x), f2 = (k, a) => gl.uniform2f(U(k), ...a), f3 = (k, a) => gl.uniform3f(U(k), ...a), f4 = (k, a) => gl.uniform4f(U(k), ...a);
const tex = async (src) => { const im = new Image(); im.src = src; await im.decode(); const t = gl.createTexture(); gl.bindTexture(gl.TEXTURE_2D, t); gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, im); gl.generateMipmap(gl.TEXTURE_2D); for (const [a, b] of [[gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE], [gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR]]) gl.texParameteri(gl.TEXTURE_2D, a, b); return t; };
const T = {}; for (const i of [1, 2, 3, 4, 5]) T[i] = [await tex(`pictures/${i}_back.png`), await tex(`pictures/${i}.png`), await tex(`masks/${i}_1.png`), await tex(`masks/${i > 3 ? i + "_2" : i + "_1"}.png`)];
const wob = (t, s) => Math.sin(t * 7.3 + s) * 0.5 + Math.sin(t * 17.1 + s * 3) * 0.3 + Math.sin(t * 31.7 + s * 7) * 0.2;
// Lamps mostly glow gently, with a short dip now and then
const flicker = (t, i) => { const dip = Math.max(0, Math.sin(t * 2.3 + i * 2.1) * Math.sin(t * 5.9 + i)) ** 6; return 1 + 0.10 * wob(t, i * 5) - 1.6 * dip * (0.5 + 0.5 * Math.sign(Math.sin(t * 47))); };
// Captions: two or three big words at a time
const groups = []; { let g = []; for (const [i, w] of WORDS.entries()) { g.push(w); const next = WORDS[i + 1]; if (g.length === 3 || g.map((x) => x[0]).join(" ").length > 13 || /[,.]$/.test(w[0]) || !next) { groups.push(g); g = []; } } }
function caption(t) {
  const i = groups.findIndex((g, k) => t >= g[0][1] - 0.03 && t < Math.min(g.at(-1)[2] + 0.25, groups[k + 1]?.[0][1] - 0.03 || 99)); if (i < 0) return;
  const g = groups[i]; cx.font = "900 98px 'Avenir Next', Arial"; cx.textBaseline = "middle"; cx.lineJoin = "round"; const gap = 26, W = g.map((w) => cx.measureText(w[0]).width), total = W.reduce((a, b) => a + b, 0) + gap * (g.length - 1), fit = Math.min(1, 930 / total), pop = 1 + 0.12 * Math.exp(-(t - g[0][1] + 0.03) * 16);
  cx.save(); cx.translate(540, 1345); cx.scale(fit * pop, fit * pop); let x = -total / 2;
  g.forEach((w, k) => { const on = t >= w[1] - 0.02 && (k === g.length - 1 || t < g[k + 1][1] - 0.02); cx.shadowColor = "rgba(0,0,0,.7)"; cx.shadowBlur = 24; cx.strokeStyle = "#0b0a10"; cx.lineWidth = 20; cx.strokeText(w[0], x, 0); cx.shadowBlur = 0; cx.fillStyle = on ? "#ffd23c" : "#fff"; cx.fillText(w[0], x, 0); x += W[k] + gap; }); cx.restore();
}
window.DUR = DUR; window.SHOTS = SHOTS.map((s) => s.at);
window.renderAt = (t) => {
  const i = SHOTS.findLastIndex((s) => t >= s.at - 1e-6), s = SHOTS[i], end = SHOTS[i + 1]?.at ?? DUR, u = t - s.at, k = u / (end - s.at), v = s.view(k), v0 = s.view(0);
  T[s.pic].forEach((x, j) => { gl.activeTexture(gl.TEXTURE0 + j); gl.bindTexture(gl.TEXTURE_2D, x); gl.uniform1i(U(["uBack", "uPic", "uM0", "uM1"][j]), j); });
  const amp = s.shake(u, t); f1("T", t); f3("view", v); f2("centre", [(v0[0] + s.view(1)[0]) / 2, (v0[1] + s.view(1)[1]) / 2]); f2("shake", [amp * wob(t * 3, 1), amp * wob(t * 3, 9)]); f1("horizon", s.horizon); f2("near", s.near);
  const parts = s.part(u, k, t); [0, 1].forEach((j) => { const a = parts[j] ?? { pivot: [0, 0] }; f4(`pA[${j}]`, [...a.pivot, a.r ?? 0, a.s ?? 1]); f4(`pB[${j}]`, [a.x ?? 0, a.y ?? 0, a.sy ?? 1, 0]); });
  f4("bend", s.bend ?? [0, 0, 1, 0]); const slam = s.windows && t > SLAM ? Math.exp(-(t - SLAM) * 2.2) : 0;
  [0, 1, 2].forEach((j) => { let l = s.lamps[j]; if (l?.[4] === "red") { const a = parts[0]; l = [a.pivot[0] + (l[0] - a.pivot[0]) * a.s, a.pivot[1] + (l[1] - a.pivot[1]) * a.s, ...l.slice(2)]; } f4(`lamp[${j}]`, l ? [l[0], l[1], l[2], Math.max(0.05, l[3] * flicker(t, j + s.pic) - slam * (Math.sin(t * 60) > -0.2 ? 0.8 : 0))] : [0, 0, 0, 0]); f3(`lampCol[${j}]`, l?.[4] === "red" ? [1, 0.12, 0.06] : [1, 0.62, 0.26]); });
  f1("fogPower", s.fog[0]); f1("fogTop", s.fog[1]); f1("fogBottom", s.fog[2]); const r = s.rain ?? [0, 0, 0, 0]; f1("rainKind", r[0]); f1("rainA", r[1]); f1("rainB", r[2]); f1("rainPower", r[3]);
  f1("flash", (s.flash ?? []).reduce((a, x) => a + (u > x ? Math.exp(-(u - x) * 9) + 0.7 * (u > x + 0.16 ? Math.exp(-(u - x - 0.16) * 7) : 0) : 0), 0) * (s.pic === 2 ? 0.35 : 0.8)); f1("dust", s.dust ?? 0);
  const go = Math.max(0, t - 17.3); f1("windows", s.windows ?? 0); f1("slide", go > 0 ? 0.16 * go * go : 0); f1("tunnel", ease((t - 18.6) / 0.9)); f1("sweep", t > 18.9 ? Math.max(0, Math.sin((0.16 * go * go * 1.6) * 6.283)) ** 4 : 0);
  gl.viewport(0, 0, 1080, 1920); gl.drawArrays(gl.TRIANGLES, 0, 3); cx.drawImage(cv, 0, 0); caption(t);
  const f = clamp((t - (DUR - 0.35)) / 0.35); if (f > 0) { cx.fillStyle = `rgba(0,0,0,${f})`; cx.fillRect(0, 0, 1080, 1920); }
};
window.grab = (q) => page.toDataURL("image/jpeg", q).split(",")[1]; window.ready = true;
~~~~

### render.mjs: opens Chrome and makes the video

~~~~javascript
// node render.mjs out.mp4 sound.wav      -> the video
// node render.mjs out.jpg 0.5,2,4 300 10 -> a sheet of still pictures
import puppeteer from "../threejs-test/node_modules/puppeteer-core/lib/puppeteer/puppeteer-core.js";
import http from "node:http"; import path from "node:path"; import { readFile } from "node:fs/promises"; import { spawn } from "node:child_process"; import { once } from "node:events"; import { fileURLToPath } from "node:url";
const HERE = path.dirname(fileURLToPath(import.meta.url)), [out, arg, width = 300, cols = 10] = process.argv.slice(2), still = out.endsWith(".jpg"), start = Date.now();
const server = http.createServer(async (q, r) => { const u = q.url.split("?")[0]; if (u === "/") return r.setHeader("content-type", "text/html").end('<canvas width=1080 height=1920></canvas><script src="words.js"></script><script type="module" src="scene.js"></script>'); if (!/^\/(words\.js|scene\.js|(pictures|masks)\/[\w]+\.png)$/.test(u)) return r.writeHead(404).end(); r.setHeader("content-type", u.endsWith("js") ? "text/javascript" : "image/png").end(await readFile(path.join(HERE, u))); });
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const browser = await puppeteer.launch({ executablePath: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", headless: true, args: ["--use-angle=metal", "--enable-gpu", "--ignore-gpu-blocklist"] }), page = await browser.newPage();
page.on("pageerror", (e) => { console.log("page error", String(e.stack ?? e).slice(0, 900)); process.exitCode = 1; });
await page.goto(`http://127.0.0.1:${server.address().port}/`); await page.waitForFunction("window.ready === true", { timeout: 30000 });
const FPS = 30, times = still ? arg.split(",").map(Number) : Array.from({ length: Math.round((await page.evaluate("DUR")) * FPS) }, (_, i) => i / FPS);
const args = still ? ["-vf", `scale=${width}:-2,tile=${cols}x${Math.ceil(times.length / cols)}`, "-frames:v", "1", "-q:v", "3", out] : ["-i", arg, "-vf", "scale=out_color_matrix=bt709:out_range=tv", "-c:v", "libx264", "-crf", "20", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-shortest", out];
const ff = spawn("ffmpeg", ["-y", "-v", "error", "-f", "image2pipe", "-framerate", FPS, "-c:v", "mjpeg", "-i", "-", ...args].map(String), { stdio: ["pipe", "inherit", "inherit"] });
for (const t of times) { const j = await page.evaluate((x) => { renderAt(x); return grab(0.95); }, t); if (!ff.stdin.write(Buffer.from(j, "base64"))) await once(ff.stdin, "drain"); }
ff.stdin.end(); const [code] = await once(ff, "close"); await browser.close(); server.close(); console.log(`${times.length} pictures in ${((Date.now() - start) / 1000).toFixed(0)}s, exit ${code}`); process.exit(code || process.exitCode || 0);
~~~~

### sound.py: mixes the test sound, for the later sound task only

~~~~python
"""Mixes the original voice with weather, train and door sounds from the video creator's own library."""
import subprocess, sys, numpy as np
VOICE, LIB, OUT = sys.argv[1:4]; SR, DUR, T0 = 48000, 20.75, 18.45; N = int(SR * DUR); t = np.arange(N) / SR; SLAM = 16.3
def load(path, start=0, dur=30, rate=1.0, extra=""):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(dur), "-i", path, "-af", f"aresample={SR},asetrate={int(SR * rate)},aresample={SR}{extra}", "-ac", "1", "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32).astype(float)
def level(a, db): r = np.sqrt(np.mean(a ** 2)) + 1e-9; return a * 10 ** (db / 20) / r
bed, hits, voice = np.zeros(N), np.zeros(N), np.zeros(N)
def put(bus, a, at, fi=0.01, fo=0.05):
    a = a.copy(); i, o = int(fi * SR), int(fo * SR); a[:i] *= np.linspace(0, 1, i); a[-o:] *= np.linspace(1, 0, o); s = int(at * SR); a = a[: N - s]; bus[s:s + len(a)] += a
env = lambda pts: np.interp(t, *zip(*pts))
v = load(VOICE, T0, DUR); voice[: min(N, len(v))] = level(v, -19)[:N]
rain = np.resize(load(f"{LIB}/ambience/amb_thunderstorm_summer.ogg", 40, 22), N)
# Loud outside, soft through walls
bed += level(rain, -33) * env([(0, 1), (3.55, 1), (3.7, .25), (6.6, .25), (6.75, 1), (14.35, 1), (14.5, .7), (16.25, .7), (16.35, .12), (DUR, .12)])
bed += level(load(f"{LIB}/music/music_eyes_in_the_shadows.flac", 4, DUR + 1)[:N], -31) * env([(0, .6), (9, 1), (14, 1.3), (DUR, 1.2)])
engine = np.resize(load(f"{LIB}/ambience/amb_industrial_boiler_hum.wav", 1, 20, .7, ",lowpass=f=420"), N)
bed += level(engine, -30) * env([(0, 1.2), (3.6, .8), (3.7, .1), (6.7, .15), (14.4, .4), (17.2, .3), (18.5, 1.3), (DUR, 1.6)])
put(hits, level(load(f"{LIB}/ambience/amb_thunderstorm_summer.ogg", 0, 6, .8, ",lowpass=f=900"), -27), 0.1, .05, 2)
# The screams: the library has no human scream, so the steam whistle is slowed down and bent
w = load(f"{LIB}/sfx/sfx_steam_whistle_industrial.ogg", 2, 6)
for k, (start, base) in enumerate([(1.45, .8), (1.75, 1.07), (2.05, .94)]):
    n = int(2.1 * SR); u = np.arange(n) / SR; pos = np.cumsum(base * (1 + .22 * np.sin(np.pi * np.minimum(u / 1.9, 1)) + .02 * np.sin(2 * np.pi * 7 * u + k))); a = np.interp(pos, np.arange(len(w)), w) * np.sin(np.pi * np.minimum(u / 2.1, 1)) ** 1.5
    e = a.copy()
    for d, g in [(.11, .5), (.23, .4), (.41, .25)]: e[int(d * SR):] += a[: -int(d * SR)] * g
    put(hits, level(e, -30), start, .05, .3)
step = level(load(f"{LIB}/sfx/sfx_oga_tiny_leather_boot_step.wav", 0, .5), -26)
for i in range(10): put(hits, step * (.8 + .2 * (i % 2)), 11.9 + i * .2513, .003, .1)
put(hits, level(load(f"{LIB}/sfx/sfx_steam_release_hiss.wav"), -31), 6.8, .05, .5)
# The door: everything goes quiet first, then the slam
door = load(f"{LIB}/sfx/sfx_oga_kenney_door_close.ogg", 0, 1, .75); put(hits, door / np.abs(door).max() * .55, SLAM - .02, .001, .1)
for name, g in [("sfx_low_impact_thud.ogg", .7), ("sfx_metal_impact_resonant.wav", .22)]: a = load(f"{LIB}/sfx/{name}", 0, 2, .7); put(hits, a / np.abs(a).max() * g, SLAM, .001, .3)
u = np.arange(int(.9 * SR)) / SR; put(hits, .5 * np.sin(2 * np.pi * (44 * u + 3 * np.exp(-u * 12))) * np.exp(-u * 6), SLAM, .001, .1)
clack = load(f"{LIB}/sfx/sfx_metal_impact_heavy.ogg", 0, .4, .55, ",lowpass=f=700"); clack = clack / np.abs(clack).max(); at, gap = 17.9, .95
while at < DUR - .3: put(hits, clack * .17, at, .002, .1); put(hits, clack * .12, at + .16, .002, .1); at += gap; gap = max(.5, gap * .84)
hush = env([(0, 1), (15.55, 1), (15.8, .06), (SLAM - .03, .06), (SLAM, 1), (DUR, 1)])
speak = np.convolve(np.abs(voice), np.ones(4800) / 4800, "same"); duck = 1 - .4 * np.clip(speak / .04, 0, 1)
mix = voice + (bed * hush + np.where((t > 15.55) & (t < SLAM - .03), hits * hush, hits)) * duck
on = speak > .02; print("voice above the rest: %.0f dB" % (20 * np.log10(np.sqrt(np.mean(voice[on] ** 2)) / np.sqrt(np.mean((mix - voice)[on] ** 2)))))
def db(a, b): x = mix[int(a * SR):int(b * SR)] - voice[int(a * SR):int(b * SR)]; return 20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9)
print("background: before the slam %.0f dB, slam %.0f dB" % (db(15.85, 16.25), db(16.3, 16.6)))
mix *= np.clip((DUR - t) / .35, 0, 1)
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-", "-af", "volume=5dB,alimiter=limit=0.84:level=false,aresample=48000", "-ac", "2", OUT], input=mix.astype(np.float32).tobytes(), check=True)
~~~~

