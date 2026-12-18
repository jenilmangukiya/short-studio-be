import test from "node:test";
import assert from "node:assert/strict";
import { getWordHighlightProgress } from "./caption-drawing.ts";
import { getActiveWordIndex, type SubtitleChunk } from "./subtitles.ts";

test("only the current word receives active highlight progress", () => {
  const activeIndex = 3;
  const progress = [0, 1, 2, 3, 4, 5].map((index) =>
    getWordHighlightProgress(index, activeIndex),
  );

  assert.deepEqual(progress, [0, 0, 0, 1, 0, 0]);
  assert.deepEqual(
    [0, 1, 2, 3].map((index) => getWordHighlightProgress(index, -1)),
    [0, 0, 0, 0],
  );
});

test("overlapping word end times cannot reactivate earlier words", () => {
  const chunk: SubtitleChunk = {
    id: "overlap-chunk",
    segmentIndex: 1,
    start: 1,
    end: 4,
    words: [
      { text: "Most", start: 1, end: 2.5 },
      { text: "people", start: 1.4, end: 2.8 },
      { text: "save", start: 2, end: 3.1 },
      { text: "their", start: 2.7, end: 3.4 },
      { text: "sentence", start: 3, end: 4 },
    ],
  };

  assert.equal(getActiveWordIndex(chunk, 1.9), 1);
  assert.equal(getActiveWordIndex(chunk, 2), 2);
  assert.equal(getActiveWordIndex(chunk, 2.4), 2);
  assert.deepEqual(
    chunk.words.map((_, index) =>
      getWordHighlightProgress(index, getActiveWordIndex(chunk, 2.4)),
    ),
    [0, 0, 1, 0, 0],
  );
  assert.equal(getActiveWordIndex(chunk, 3), 4);
});
