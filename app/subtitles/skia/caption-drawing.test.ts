import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { getWordHighlightProgress } from "./caption-drawing.ts";
import { buildAllChunks, getActiveWordIndex, type SubtitleChunk } from "./subtitles.ts";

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

test("caption grouping matches the shared cases used by the final video", () => {
  const cases = JSON.parse(readFileSync(new URL("../../../tests/fixtures/caption_grouping.json", import.meta.url), "utf8")) as {
    name: string;
    style: string;
    total: number;
    scenes: [string, number, number][][];
    expected: [string, number, number][];
  }[];
  const round = (value: number) => Math.round(value * 1000) / 1000;

  for (const { name, style, total, scenes, expected } of cases) {
    const chunks = buildAllChunks({
      style,
      total_duration_seconds: total,
      segments: scenes.map((words, i) => ({
        index: i + 1,
        text: words.map(([text]) => text).join(" "),
        start: words[0][1],
        end: words[words.length - 1][2],
        words: words.map(([text, start, end]) => ({ text, start, end })),
      })),
    });
    assert.deepEqual(
      chunks.map((c) => [c.words.map((w) => w.text).join(" "), round(c.start), round(c.end)]),
      expected,
      name
    );
  }
});
