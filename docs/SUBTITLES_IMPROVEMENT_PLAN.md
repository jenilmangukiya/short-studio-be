# Improve the subtitles

Your task: make the six changes below in this project. Each one says what is wrong now, what to change, which files to edit, and how to know it is done. Do them in order, and run the related tests after each one.

There are two folders:
- Backend: `shorts-studio-backend` (this one). Paths below are from here unless marked "frontend".
- Frontend: `../Short-studio-frontend`

## Goal

1. Captions show the right words and numbers.
2. Captions are big and easy to read on a phone.
3. The browser preview matches the final video.

## Rules

- Follow `AGENTS.md`. Ask the owner before any Git command, new dependency, download, or re-rendering a real video.
- No paid AI call is needed. Word timing and caption burning run on this computer.
- Keep the three existing styles (`clean_cinematic`, `remotion_neon`, `dynamic_highlight`) and the default. Only their box drawing changes, in change 5.
- Do not change saved videos or database rows.
- The frontend was being edited when this file was written (2026-12-31). Read each file before changing it, and keep work that is already there.
- Explain things to the owner in very simple language.

## How subtitles work now

1. `app/subtitles/acoustic.py` splits the script into words and finds when each one is spoken.
2. `_partition_words_into_captions` in `app/subtitles/types.py` groups the words into short captions.
3. `SubtitleResult.to_ass` in the same file writes an ASS file, with one `Dialogue` line per spoken word.
4. `app/steps/subtitles.py` burns it into a separate video with FFmpeg.

The same captions are drawn in three places. A change to grouping or styles must be made in all three:

| Place | Files |
|---|---|
| Final video (default) | `app/subtitles/types.py`, `app/subtitles/styles.py` |
| Final video with Skia (optional setting) | `app/subtitles/skia/subtitles.ts`, `app/subtitles/skia/caption-drawing.ts` |
| Browser preview (frontend) | `src/lib/subtitles.ts`, `src/components/SubtitleOverlay.tsx` |

---

## Change 1: Show numbers and short forms correctly

**Wrong now.** The word splitter drops symbols and breaks numbers:

| Script | Captions now | Should be |
|---|---|---|
| `It cost $5 and 50% more.` | `It` `cost` `5` `and` `50` `more.` | `It` `cost` `$5` `and` `50%` `more.` |
| `He ran 3.5 miles in 1,000 days.` | `He` `ran` `3.` `5` `miles` `in` `1,` `000` `days.` | `He` `ran` `3.5` `miles` `in` `1,000` `days.` |
| `Meet at 5 p.m. today.` | `Meet` `at` `5` `p.` `m.` `today.` | `Meet` `at` `5` `p.m.` `today.` |
| `A well-known U.S. town` | `A` `well-known` `U.` `S.` `town` | `A` `well-known` `U.S.` `town` |

**Change.** In `app/subtitles/acoustic.py`, replace `_extract_display_tokens` with this:

```python
def _extract_display_tokens(text: str) -> list[str]:
    """Split narration into display words, keeping numbers, symbols and punctuation."""
    text = text.replace("’", "'").replace("‘", "'")
    # "word —" becomes "word—", and "word—next" becomes two words
    text = re.sub(r"\s+([,.;:!?…—–]+)(?=\s|$)", r"\1", text)
    text = re.sub(r"([—–])(?=\S)", r"\1 ", text)
    tokens: list[str] = []
    for raw in text.split():
        # opening quotes and brackets
        token = re.sub(r"^[^\w$€£#@+-]+", "", raw)
        # closing quotes and brackets, before or after the punctuation
        token = re.sub(r"[\"“”)\]}*_]+(?=[,.;:!?…—–]*$)", "", token)
        token = re.sub(r"(?<=[,.;:!?…—–])[\"'“”)\]}]+$", "", token)
        if re.search(r"\w", token):
            tokens.append(token)
    return tokens
```

In `app/subtitles/alignment.py`, change `ALIGNMENT_CONFIG_VERSION` from `v2_caption_grouping` to `v3_display_tokens`. Without this, old saved timings with the wrong words are used again.

**Side effect.** An old video finds its word timing again the next time its steps run. This is free. It may also stop the fast "change only the sound" path (`app/audio/remux.py`) once for that video. Confirm that it falls back to a normal render and does not fail.

**Done when**
- `tests/test_subtitles_step.py` has tests for every row above, plus quotes, brackets and dashes.
- A test shows that `3.5`, spoken as "three point five", covers the time of all three spoken words.

## Change 2: Keep "Dr. Lee" together

**Wrong now.** `I met Dr. Lee today.` becomes two captions, `I met Dr.` and `Lee today.`, because the full stop after `Dr` is treated as the end of a sentence.

**Change.** Do not end a caption because of the full stop in these words: `Mr.` `Mrs.` `Ms.` `Dr.` `St.` `Jr.` `Sr.` `Prof.` `vs.` (ignore upper and lower case). The other rules, such as pauses and length, still apply.

Edit the grouping function in all three places:
- `_partition_words_into_captions` in `app/subtitles/types.py`. The end-of-sentence test appears twice there: `prev_has_terminal_punct`, and the check for one leftover word at the end.
- `partitionWordsIntoChunks` in `app/subtitles/skia/subtitles.ts` and in the frontend's `src/lib/subtitles.ts`. Both use `TERMINAL_PUNCT`.

**Done when** `I met Dr. Lee today.` keeps `Dr. Lee` in one caption in Python and TypeScript, and `He was kind. She left.` still splits after `kind.`

## Change 3: Make the preview match the final video

**Wrong now.** A comment says the TypeScript grouping copies the Python one, but the rules are different:

| Rule | Python (final video) | TypeScript (preview and Skia) | Use this everywhere |
|---|---|---|---|
| Pause that starts a new caption | 0.28 s | 0.35 s | 0.28 s |
| Most words in a caption | 4, or 5 when one last word is joined | 5 | Python rule |
| Letter limit | 28, checked only from the third word | 28, always checked | Python rule |
| Break after a comma | From 2 words | From 2 words, or 1 word with a 0.15 s pause | Python rule |
| Break after `;` `:` or a dash | Always | Only like a comma | Python rule |
| Time a caption stays after its last word | 0.25 s | 0.35 s | 0.25 s |
| Shortest caption time | 0.45 s | 0.6 s | 0.45 s |
| Small gap before the next caption | Can go blank | Filled up to 0.4 s | Filled up to 0.4 s |
| Caption running across two scenes | Allowed | Not allowed | Not allowed |

**Change.**
- Update both `subtitles.ts` files to the last column.
- Update `to_ass` so that it groups words scene by scene (segment by segment) and fills gaps of up to 0.4 s. This stops flicker between captions.
- Captions must never overlap in time.

**Done when**
- One small JSON test file holds sample words with times and the expected captions (words, start, end). Python tests and frontend tests both check against it. Keep one identical copy in each project's tests folder.
- Old tests that expected the old preview numbers are updated. Tell the owner which ones.

## Change 4: Add a big, easy-to-read style

**Wrong now.** All three styles use small text (58 to 64) in a grey box. On a phone it is hard to read.

**Change.** Add a fourth style called "Big Story": large bold words, black outline, no box, yellow for the spoken word, normal letters (not all caps). It is a choice for the user. Do not make it the default.

Add to `app/subtitles/styles.py`, and register it last in `SUBTITLE_STYLES`:

```python
BIG_STORY = SubtitleStyle(
    id="big_story",
    name="Big Story",
    description="Large bold captions with a black outline and a yellow spoken word. No box.",
    font_name="Arial Black",
    font_size=120,
    bold=False,  # the font is already heavy
    outline_color_ass="&H00000000&",
    back_color_ass="&H80000000&",
    outline_width=9.0,
    shadow_depth=3.0,
    border_style=1,
    alignment=2,
    margin_l=60,
    margin_r=60,
    margin_v=500,
    active_color_ass="&H0000E6FF&",
    active_scale_percent=100,
)
```

This style shows at most **3 words and 16 letters** at a time. Add `max_words: int = 4` and `max_chars: int = 28` to `SubtitleStyle`, set 3 and 16 here, and pass them from `to_ass` to the grouping function. Give both TypeScript versions the same limits for each style.

Add the id `big_story` in every place below. If one is missed, the preview silently shows `clean_cinematic`.
- Skia: `STYLES` in `app/subtitles/skia/caption-drawing.ts`, and `resolveSubtitleStyleId` in `app/subtitles/skia/subtitles.ts`.
- Frontend: `SubtitleStyleId` in `src/lib/types.ts`; `resolveSubtitleStyleId`, `getSubtitleWordStyle` and `getSubtitleStyleLabel` in `src/lib/subtitles.ts`; `src/components/SubtitleOverlay.tsx`; `src/components/SubtitleStylePicker.tsx` (its tiles always draw the grey box, and its grid has three columns).
- Tests that expect exactly three styles: `tests/test_subtitle_styles.py`, and the frontend's `tests/subtitle-styles.test.ts` and `tests/subtitles-ui.test.ts` (check these for the style count).

**Watch out**
- Size 120 in ASS is not 120 pixels in the browser. Compare pictures and adjust the preview and Skia until they look the same.
- Keep every word the same size. If the spoken word grows, it pushes the others sideways.
- Skia always draws the box and only the bottom 600 pixels (`regionHeight` in `app/subtitles/skia/render.mjs`). This style needs no box and about 800 pixels.
- The preview sits at `bottom-[18%]`. This style needs about `26%`.
- `Arial Black` is on this Mac but usually not on a Linux server. If the app moves to a server, it needs a font file in the project. Ask the owner before downloading one.

**Done when**
- The style can be picked in the app, and the preview and final video look alike.
- Test pictures look right with a short caption, two very long words, a bright picture and a dark picture. Long words may wrap onto two lines but must stay on screen.

These values were tried on one 1080x1920 picture: `through the streets` fits on one line, and two long words wrap safely.

## Change 5: Remove the dark patches in the grey box

**Wrong now.** In the final video, the grey box has darker patches around the coloured word. Each colour change draws a new piece of see-through box, and the pieces overlap.

**Change.** In `to_ass`, for styles with `border_style=3` only, draw the box and the words separately:
1. Add a second ASS style called `Text`. It is the same as `Default`, but with BorderStyle 1, Outline 0 and Shadow 0.
2. For each caption, write one box line on layer 0 for the caption's full time, with hidden text:
   `Dialogue: 0,<caption start>,<caption end>,Default,,0,0,0,,{\1a&HFF&}closed the little puppy`
3. Write the word lines as now, but on layer 1 with the `Text` style:
   `Dialogue: 1,<word start>,<word end>,Text,,0,0,0,,closed the {\c&H004DD3FC&}little{\c&H00FFFFFF&} puppy`

This was tried on one picture. The box became one even colour, and the words stayed in the same place.

**Done when** the box is even in all three old styles. Tests that count `Dialogue` lines now count only the word lines (layer 1 for box styles).

## Change 6: Remove a check that never works

**Wrong now.** Near the end of `generate_subtitles_step` in `app/steps/subtitles.py`, a check should stop an old job from replacing a newer result. It calls `logger.warning`, but the file has no `logger`. The error is hidden by `except Exception: pass`, so the check does nothing.

**Change.** Remove that one block (the one with `"Subtitle job superseded by newer generation"`). `atomic_promote_file` in `app/db.py` already checks the job id and lease before saving a queued job's video.

Do **not** fix it by adding a logger. Every new video gets a new file name, so the check would see a difference on every normal rerun and could throw away good results.

**Done when** a test shows that running subtitles a second time saves the new result.

---

## Final check

1. Run the backend tests: `tests/test_subtitles_step.py`, `tests/test_subtitle_styles.py`, `tests/test_skia_caption_renderer.py`, `tests/test_audio_remux.py`, `tests/test_phase3g2b1_lossless_remux_correction.py`.
2. Run the frontend tests: `tests/subtitles.test.ts`, `tests/subtitle-styles.test.ts`, `tests/subtitles-ui.test.ts`.
3. Make before and after test pictures in a temporary folder. Do not use the owner's saved videos as output.
4. Tell the owner, in simple words, what changed, what was tested and what was not. Then ask if they want to re-render one real video to see it.

## Do not add

Caption editing by hand, emojis, other languages, or new AI calls. They are not part of this task.
