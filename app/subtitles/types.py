"""Types and data structures for the subtitles layer in Shorts Studio."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import json
import re
from typing import Any

from .styles import (
    DEFAULT_SUBTITLE_STYLE_ID,
    SubtitleStyle,
    get_subtitle_style,
)


@dataclass
class WordTimestamp:
    """Word-level timing information synchronized with the video voiceover.

    Attributes:
        text: Cleaned word string (e.g. 'Why', 'airplane').
        start: Start timestamp in seconds from the start of the video.
        end: End timestamp in seconds from the start of the video.
        confidence: Alignment confidence score (0.0 to 1.0).
    """

    text: str
    start: float
    end: float
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "confidence": round(self.confidence, 2),
        }


@dataclass
class SubtitleSegment:
    """Segment / scene-level subtitle container containing words.

    Attributes:
        index: Scene index (1-based).
        text: Full narration text for this scene/segment.
        start: Start timestamp of the scene in seconds from video start.
        end: End timestamp of the scene in seconds from video start.
        words: List of WordTimestamp objects within this segment.
        timing_source: How segment/word timings were derived ('forced_alignment', 'estimated').
    """

    index: int
    text: str
    start: float
    end: float
    words: list[WordTimestamp] = field(default_factory=list)
    timing_source: str = "forced_alignment"

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "text": self.text,
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "timing_source": self.timing_source,
            "words": [w.to_dict() for w in self.words],
        }


def _format_timestamp_srt(seconds: float) -> str:
    """Format seconds into SubRip SRT timestamp format HH:MM:SS,mmm."""
    ms = int(round(seconds * 1000))
    hours = ms // 3600000
    ms %= 3600000
    minutes = ms // 60000
    ms %= 60000
    secs = ms // 1000
    ms %= 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _format_timestamp_vtt(seconds: float) -> str:
    """Format seconds into WebVTT timestamp format HH:MM:SS.mmm."""
    ms = int(round(seconds * 1000))
    hours = ms // 3600000
    ms %= 3600000
    minutes = ms // 60000
    ms %= 60000
    secs = ms // 1000
    ms %= 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def _format_timestamp_ass(seconds: float) -> str:
    """Format seconds into ASS timestamp format H:MM:SS.cs."""
    cs = max(0, int(round(seconds * 100)))
    hours = cs // 360000
    cs %= 360000
    minutes = cs // 6000
    cs %= 6000
    secs = cs // 100
    cs %= 100
    return f"{hours:d}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _get_chunk_sizes(total: int) -> list[int]:
    """Determine chunk partition sizes so each chunk has 3-5 words."""
    if total <= 0:
        return []
    if total <= 5:
        return [total]
    sizes: list[int] = []
    rem = total
    while rem > 0:
        if rem <= 5:
            sizes.append(rem)
            break
        if rem == 6:
            sizes.extend([3, 3])
            break
        if rem == 7:
            sizes.extend([4, 3])
            break
        if rem == 8:
            sizes.extend([4, 4])
            break
        sizes.append(4)
        rem -= 4
    return sizes


# The full stop in these words does not end a sentence. Keep this list, and the grouping
# and timing rules below, the same as in the two TypeScript copies: skia/subtitles.ts and
# the frontend's src/lib/subtitles.ts. tests/fixtures/caption_grouping.json checks them.
_TITLE_WORD = re.compile(r"^(?:mr|mrs|ms|dr|st|jr|sr|prof|vs)\.$", re.IGNORECASE)
_PHRASE_END = re.compile(r"[.!?;:—–]$")

_CAPTION_HOLD_SEC = 0.25
_CAPTION_MIN_SEC = 0.45
_CAPTION_FILL_GAP_SEC = 0.4


def _ends_phrase(text: str) -> bool:
    """Whether a new caption must start after this word."""
    return bool(_PHRASE_END.search(text)) and not _TITLE_WORD.match(text)


def _partition_words_into_captions(
    words: list[WordTimestamp],
    max_words: int = 4,
    max_chars: int = 28,
    pause_threshold: float = 0.28,
    join_last_word: bool = True,
) -> list[list[WordTimestamp]]:
    """Group aligned words into readable caption chunks respecting punctuation, pauses, and character limits."""
    if not words:
        return []

    captions: list[list[WordTimestamp]] = []
    current_group: list[WordTimestamp] = []
    current_chars = 0

    for w in words:
        word_len = len(w.text)
        added_chars = word_len if not current_group else (word_len + 1)

        if current_group:
            prev_w = current_group[-1]
            gap = float(w.start) - float(prev_w.end)
            prev_has_terminal_punct = _ends_phrase(prev_w.text)
            prev_has_comma = bool(re.search(r"[,]$", prev_w.text))

            should_break = (
                len(current_group) >= max_words
                or (current_chars + added_chars > max_chars and len(current_group) >= 2)
                or gap >= pause_threshold
                or prev_has_terminal_punct
                or (prev_has_comma and len(current_group) >= 2)
            )
            if should_break:
                captions.append(current_group)
                current_group = []
                current_chars = 0
                added_chars = word_len

        current_group.append(w)
        current_chars += added_chars

    if current_group:
        if (
            join_last_word
            and len(current_group) == 1
            and captions
            and len(captions[-1]) < max_words + 1
            and (float(current_group[0].start) - float(captions[-1][-1].end) < pause_threshold)
            and not _ends_phrase(captions[-1][-1].text)
            and sum(len(x.text) for x in captions[-1]) + len(current_group[0].text) + len(captions[-1]) <= max_chars + 4
        ):
            captions[-1].append(current_group[0])
        else:
            captions.append(current_group)

    return captions


@dataclass
class TimedCaption:
    """One caption on screen, with the time it appears and disappears."""

    words: list[WordTimestamp]
    start: float
    end: float


def build_timed_captions(
    segments: list[SubtitleSegment],
    total_duration_seconds: float | None,
    style: SubtitleStyle,
) -> list[TimedCaption]:
    """Group words scene by scene and time each caption so that captions never overlap."""
    groups: list[list[WordTimestamp]] = []
    for seg in segments:
        groups.extend(
            _partition_words_into_captions(
                seg.words,
                max_words=style.max_words,
                max_chars=style.max_chars,
                join_last_word=style.join_last_word,
            )
        )

    captions: list[TimedCaption] = []
    for idx, words in enumerate(groups):
        start = float(words[0].start)
        last_word_end = float(words[-1].end)
        end = max(start + _CAPTION_MIN_SEC, last_word_end + _CAPTION_HOLD_SEC)
        if idx + 1 < len(groups):
            next_start = float(groups[idx + 1][0].start)
            if next_start - last_word_end <= _CAPTION_FILL_GAP_SEC:
                end = next_start  # fill small gaps so captions do not flicker
            else:
                end = min(end, next_start)
        else:
            end = min(end, max(last_word_end + _CAPTION_HOLD_SEC, float(total_duration_seconds or 0.0)))
        captions.append(TimedCaption(words=words, start=start, end=end))
    return captions


@dataclass
class SubtitleResult:
    """Standardized output container for subtitle generation."""

    segments: list[SubtitleSegment]
    total_words: int
    total_duration_seconds: float
    provider: str
    model: str
    latency_seconds: float = 0.0
    timing_source: str = "forced_alignment"
    alignment_hash: str | None = None
    reused: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "segments": [s.to_dict() for s in self.segments],
            "total_words": self.total_words,
            "total_duration_seconds": round(self.total_duration_seconds, 3),
            "format": "word_level",
            "timing_source": self.timing_source,
            "provider": self.provider,
            "model": self.model,
            "alignment_hash": self.alignment_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], reused: bool = True) -> SubtitleResult:
        """Reconstruct a SubtitleResult from a cached dictionary."""
        segments: list[SubtitleSegment] = []
        for s_dict in data.get("segments", []):
            words = [
                WordTimestamp(
                    text=str(w["text"]),
                    start=float(w["start"]),
                    end=float(w["end"]),
                    confidence=float(w.get("confidence", 1.0)),
                )
                for w in s_dict.get("words", [])
            ]
            segments.append(
                SubtitleSegment(
                    index=int(s_dict["index"]),
                    text=str(s_dict["text"]),
                    start=float(s_dict["start"]),
                    end=float(s_dict["end"]),
                    words=words,
                    timing_source=str(s_dict.get("timing_source", data.get("timing_source", "forced_alignment"))),
                )
            )
        return cls(
            segments=segments,
            total_words=int(data.get("total_words", sum(len(s.words) for s in segments))),
            total_duration_seconds=float(data.get("total_duration_seconds", 0.0)),
            provider=str(data.get("provider", "acoustic")),
            model=str(data.get("model", "default")),
            latency_seconds=0.0,
            timing_source=str(data.get("timing_source", "forced_alignment")),
            alignment_hash=data.get("alignment_hash"),
            reused=reused,
        )

    def to_srt(self) -> str:
        """Export subtitle segments as SubRip (.srt) caption text."""
        blocks: list[str] = []
        for i, seg in enumerate(self.segments, 1):
            t_start = _format_timestamp_srt(seg.start)
            t_end = _format_timestamp_srt(seg.end)
            blocks.append(f"{i}\n{t_start} --> {t_end}\n{seg.text.strip()}")
        return "\n\n".join(blocks) + "\n"

    def to_vtt(self) -> str:
        """Export subtitle segments as WebVTT (.vtt) caption text."""
        lines: list[str] = ["WEBVTT\n"]
        for i, seg in enumerate(self.segments, 1):
            t_start = _format_timestamp_vtt(seg.start)
            t_end = _format_timestamp_vtt(seg.end)
            lines.append(f"{i}\n{t_start} --> {t_end}\n{seg.text.strip()}\n")
        return "\n".join(lines)

    def to_ass(self, style: str | SubtitleStyle | None = None) -> str:
        """Export subtitle segments as ASS (.ass) subtitle text with word-level highlight animation.

        Args:
            style: Optional subtitle style identifier (e.g. 'clean_cinematic', 'remotion_neon',
                   'dynamic_highlight') or SubtitleStyle instance. Defaults to 'clean_cinematic'
                   to maintain complete backward compatibility.
        """
        style_obj = style if isinstance(style, SubtitleStyle) else get_subtitle_style(style)

        # Every colour change draws a new piece of see-through box, and overlapping pieces show
        # as dark patches. Box styles draw one box per caption, with the words on top of it.
        has_box = style_obj.border_style == 3
        text_style = replace(style_obj, border_style=1, outline_width=0.0, shadow_depth=0.0)
        word_layer, word_style = (1, "Text") if has_box else (0, "Default")

        header = [
            "[Script Info]",
            "ScriptType: v4.00+",
            "PlayResX: 1080",
            "PlayResY: 1920",
            "ScaledBorderAndShadow: yes",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
            style_obj.build_ass_style_header("Default"),
            *([text_style.build_ass_style_header("Text")] if has_box else []),
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
        lines = list(header)

        for caption in build_timed_captions(self.segments, self.total_duration_seconds, style_obj):
            chunk_words = caption.words

            if has_box:
                box_start = _format_timestamp_ass(caption.start)
                box_end = _format_timestamp_ass(caption.end)
                if caption.end > caption.start and box_start != box_end:
                    box_text = " ".join(w.text for w in chunk_words)
                    if style_obj.uppercase:
                        box_text = box_text.upper()
                    lines.append(
                        f"Dialogue: 0,{box_start},{box_end},Default,,0,0,0,,{{\\1a&HFF&}}{box_text}"
                    )

            for w_idx, w in enumerate(chunk_words):
                w_start = float(w.start)
                if w_idx + 1 < len(chunk_words):
                    # End this full-caption state when the next word starts. Aligner end
                    # times can overlap, and allowing that overlap stacks highlighted copies.
                    w_end = float(chunk_words[w_idx + 1].start)
                else:
                    w_end = caption.end

                # Do not extend invalid or sub-centisecond intervals into the next word.
                if w_end <= w_start:
                    continue

                parts = []
                for idx, cw in enumerate(chunk_words):
                    txt = cw.text.upper() if style_obj.uppercase else cw.text
                    if idx == w_idx:
                        if style_obj.active_scale_percent and style_obj.active_scale_percent != 100:
                            scale_tag = f"\\fscx{style_obj.active_scale_percent}\\fscy{style_obj.active_scale_percent}"
                            reset_scale_tag = "\\fscx100\\fscy100"
                            parts.append(
                                "{"
                                + style_obj.active_color_tag
                                + scale_tag
                                + "}"
                                + txt
                                + "{"
                                + style_obj.primary_color_tag
                                + reset_scale_tag
                                + "}"
                            )
                        else:
                            parts.append(
                                "{"
                                + style_obj.active_color_tag
                                + "}"
                                + txt
                                + "{"
                                + style_obj.primary_color_tag
                                + "}"
                            )
                    else:
                        parts.append(txt)

                line_text = " ".join(parts)
                t1 = _format_timestamp_ass(w_start)
                t2 = _format_timestamp_ass(w_end)
                if t1 == t2:
                    continue
                lines.append(f"Dialogue: {word_layer},{t1},{t2},{word_style},,0,0,0,,{line_text}")

        return chr(10).join(lines) + chr(10)
