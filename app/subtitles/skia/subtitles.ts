import type {
  SubtitleData,
  SubtitleStyleId,
  WordTimestamp,
} from "./types.ts";

export const DEFAULT_SUBTITLE_STYLE_ID = "clean_cinematic" as const;
export type { SubtitleStyleId };

export interface SubtitleChunk {
  id: string;
  segmentIndex: number;
  words: WordTimestamp[];
  start: number;
  end: number;
}

export interface ActiveSubtitleState {
  chunk: SubtitleChunk | null;
  activeWordIndex: number;
}

export interface SubtitleWordStyle {
  color: string;
  scale: number;
  textTransform: "uppercase" | "none";
  textStroke?: string;
  paintOrder?: string;
  textShadow?: string;
  fontFamily?: string;
  fontWeight?: number | string;
}

/**
 * Resolves a subtitle style ID to a canonical supported style.
 * Safely falls back to "clean_cinematic" for legacy records, null, undefined,
 * or unknown style IDs.
 */
export function resolveSubtitleStyleId(styleId?: string | null): SubtitleStyleId {
  if (!styleId || typeof styleId !== "string") {
    return DEFAULT_SUBTITLE_STYLE_ID;
  }
  const norm = styleId.trim().toLowerCase();
  if (
    norm === "clean_cinematic" ||
    norm === "remotion_neon" ||
    norm === "dynamic_highlight" ||
    norm === "big_story"
  ) {
    return norm;
  }
  return DEFAULT_SUBTITLE_STYLE_ID;
}

/**
 * Return computed typography and visual attributes for a word according to the style ID
 * and active/inactive state.
 */
export function getSubtitleWordStyle(
  styleId: string | null | undefined,
  isActive: boolean
): SubtitleWordStyle {
  const resolved = resolveSubtitleStyleId(styleId);

  if (resolved === "remotion_neon") {
    return {
      color: isActive ? "#28F5FC" : "#FFFFFF",
      scale: isActive ? 1.06 : 1.0,
      textTransform: "none",
      textStroke: "2.5px #000000",
      paintOrder: "stroke fill",
      textShadow: isActive
        ? "0 0 25px rgba(40, 245, 252, 0.9), 0 4px 10px rgba(0, 0, 0, 0.9)"
        : "0 4px 12px rgba(0, 0, 0, 0.95), 0 2px 4px rgba(0, 0, 0, 0.8)",
      fontFamily:
        'Arial, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
      fontWeight: 900,
    };
  }

  if (resolved === "dynamic_highlight") {
    return {
      color: isActive ? "#FFE600" : "#FFFFFF",
      scale: isActive ? 1.1 : 1.0,
      textTransform: "uppercase",
      textStroke: "3px #000000",
      paintOrder: "stroke fill",
      textShadow: isActive
        ? "0 0 22px rgba(255, 230, 0, 0.85), 0 4px 10px rgba(0, 0, 0, 0.9)"
        : "0 4px 12px rgba(0, 0, 0, 0.95), 0 2px 4px rgba(0, 0, 0, 0.8)",
      fontFamily:
        'Arial, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
      fontWeight: 900,
    };
  }

  // clean_cinematic (Default)
  return {
    color: isActive ? "#fcd34d" : "rgba(255, 255, 255, 0.85)",
    scale: isActive ? 1.1 : 1.0,
    textTransform: "none",
    textShadow: isActive
      ? "0 0 12px rgba(251, 191, 36, 0.85)"
      : "0 2px 4px rgba(0, 0, 0, 0.85)",
    fontWeight: isActive ? 900 : 700,
  };
}

// The full stop in these words does not end a sentence.
const TITLE_WORD = /^(?:mr|mrs|ms|dr|st|jr|sr|prof|vs)\.$/i;
const PHRASE_END = /[.!?;:—–]$/;
const PAUSE_BREAK_SEC = 0.28;
const CAPTION_HOLD_SEC = 0.25;
const CAPTION_MIN_SEC = 0.45;
const CAPTION_FILL_GAP_SEC = 0.4;

interface CaptionLimits {
  maxWords: number;
  /** Checked from the third word. */
  maxChars: number;
  /** Whether one leftover word may join the caption before it. */
  joinLastWord: boolean;
}

/** Same limits as each style in the backend's `app/subtitles/styles.py`. */
function getCaptionLimits(styleId?: string | null): CaptionLimits {
  return resolveSubtitleStyleId(styleId) === "big_story"
    ? { maxWords: 3, maxChars: 16, joinLastWord: false }
    : { maxWords: 4, maxChars: 28, joinLastWord: true };
}

/**
 * Determine fallback chunk sizes for a segment of words such that each chunk
 * contains between 3 and 5 words (unless the entire segment has fewer than 3 words).
 */
export function getChunkSizes(totalWords: number): number[] {
  if (totalWords <= 0) return [];
  if (totalWords <= 5) return [totalWords];

  const sizes: number[] = [];
  let remaining = totalWords;

  while (remaining > 0) {
    if (remaining <= 5) {
      sizes.push(remaining);
      break;
    }
    if (remaining === 6) {
      sizes.push(3, 3);
      break;
    }
    if (remaining === 7) {
      sizes.push(4, 3);
      break;
    }
    if (remaining === 8) {
      sizes.push(4, 4);
      break;
    }
    // For 9+, consume 4 and continue partitioning
    sizes.push(4);
    remaining -= 4;
  }

  return sizes;
}

/** Whether a new caption must start after this word. */
function endsPhrase(text: string): boolean {
  return PHRASE_END.test(text) && !TITLE_WORD.test(text);
}

/**
 * Group words into short captions. The rules are the same as
 * `_partition_words_into_captions` in the backend's `app/subtitles/types.py`;
 * the shared `caption_grouping.json` test file checks that they stay the same.
 */
export function partitionWordsIntoChunks(
  words: WordTimestamp[],
  styleId?: string | null
): WordTimestamp[][] {
  const { maxWords, maxChars, joinLastWord } = getCaptionLimits(styleId);
  const groups: WordTimestamp[][] = [];
  let current: WordTimestamp[] = [];
  let currentChars = 0;

  for (const word of words ?? []) {
    if (!word.text?.trim()) continue;

    if (current.length > 0) {
      const prev = current[current.length - 1];
      const shouldBreak =
        current.length >= maxWords ||
        (currentChars + 1 + word.text.length > maxChars && current.length >= 2) ||
        word.start - prev.end >= PAUSE_BREAK_SEC ||
        endsPhrase(prev.text) ||
        (prev.text.endsWith(",") && current.length >= 2);
      if (shouldBreak) {
        groups.push(current);
        current = [];
        currentChars = 0;
      }
    }

    currentChars += word.text.length + (current.length > 0 ? 1 : 0);
    current.push(word);
  }
  if (current.length === 0) return groups;

  const previous = groups[groups.length - 1];
  const previousLast = previous?.[previous.length - 1];
  if (
    joinLastWord &&
    current.length === 1 &&
    previousLast &&
    previous.length < maxWords + 1 &&
    current[0].start - previousLast.end < PAUSE_BREAK_SEC &&
    !endsPhrase(previousLast.text) &&
    previous.reduce((sum, w) => sum + w.text.length, 0) + current[0].text.length + previous.length <=
      maxChars + 4
  ) {
    previous.push(current[0]);
  } else {
    groups.push(current);
  }
  return groups;
}

/** Give each group a start and end time so that captions never overlap or flicker. */
function timeChunks(
  groups: { segmentIndex: number; words: WordTimestamp[] }[],
  totalDuration = 0
): SubtitleChunk[] {
  return groups.map(({ segmentIndex, words }, idx) => {
    const start = words[0].start;
    const lastWordEnd = words[words.length - 1].end;
    const nextStart = groups[idx + 1]?.words[0].start;

    let end = Math.max(start + CAPTION_MIN_SEC, lastWordEnd + CAPTION_HOLD_SEC);
    if (nextStart === undefined) {
      end = Math.min(end, Math.max(lastWordEnd + CAPTION_HOLD_SEC, totalDuration));
    } else if (nextStart - lastWordEnd <= CAPTION_FILL_GAP_SEC) {
      end = nextStart;
    } else {
      end = Math.min(end, nextStart);
    }
    return { id: `seg-${segmentIndex}-c-${idx}`, segmentIndex, words, start, end };
  });
}

function groupSegmentWords(
  words: WordTimestamp[],
  segmentIndex: number,
  styleId?: string | null
): { segmentIndex: number; words: WordTimestamp[] }[] {
  const validWords = (words ?? []).filter(
    (w) => typeof w.text === "string" && !Number.isNaN(w.start) && !Number.isNaN(w.end)
  );
  return partitionWordsIntoChunks(validWords, styleId).map((group) => ({
    segmentIndex,
    words: group,
  }));
}

/**
 * Group one segment's words into timed subtitle chunks.
 */
export function chunkWords(
  words: WordTimestamp[],
  segmentIndex: number,
  totalDuration?: number,
  styleId?: string | null
): SubtitleChunk[] {
  return timeChunks(groupSegmentWords(words, segmentIndex, styleId), totalDuration);
}

/**
 * Build all timed captions for a video, scene by scene. A caption never runs across
 * two scenes. `styleId` defaults to the style saved with the subtitles.
 */
export function buildAllChunks(
  subtitles: SubtitleData | null | undefined,
  styleId?: string | null
): SubtitleChunk[] {
  if (!subtitles || !Array.isArray(subtitles.segments) || subtitles.segments.length === 0) {
    return [];
  }

  const sortedSegments = [...subtitles.segments].sort(
    (a, b) => (a.index ?? 0) - (b.index ?? 0) || (a.start ?? 0) - (b.start ?? 0)
  );
  const groups = sortedSegments.flatMap((seg) =>
    groupSegmentWords(seg.words, seg.index ?? 1, styleId ?? subtitles.style)
  );
  return timeChunks(groups, subtitles.total_duration_seconds);
}

/**
 * Determine which word within the active chunk corresponds to currentTime.
 */
export function getActiveWordIndex(chunk: SubtitleChunk, currentTime: number): number {
  const words = chunk.words;
  if (!words || words.length === 0) return -1;

  // Word end times may overlap the next word's start. Advance at each new start
  // so an earlier word cannot regain active color during that overlap.
  let activeIndex = 0;
  for (let i = 1; i < words.length; i++) {
    if (currentTime < words[i].start) {
      break;
    }
    activeIndex = i;
  }

  return activeIndex;
}

/**
 * Find the active chunk and currently spoken word for a given video currentTime.
 */
export function findActiveSubtitle(
  chunks: SubtitleChunk[],
  currentTime: number
): ActiveSubtitleState {
  if (!chunks || chunks.length === 0 || currentTime < 0) {
    return { chunk: null, activeWordIndex: -1 };
  }

  // Find the chunk that spans currentTime
  const activeChunk = chunks.find(
    (c) => currentTime >= c.start && currentTime < c.end
  );

  if (!activeChunk) {
    return { chunk: null, activeWordIndex: -1 };
  }

  const activeWordIndex = getActiveWordIndex(activeChunk, currentTime);
  return { chunk: activeChunk, activeWordIndex };
}
