"""Audio metadata inspection utilities using ffprobe and ffmpeg.

Extracts duration, format, sample rate, channels, file size, content SHA-256 checksum,
and measured EBU R128 integrated loudness, sample peak, and true peak without altering source files.
Provides checksum-based metadata caching to prevent redundant processing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
from app.operations import run_subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from app.audio.exceptions import CorruptedAudioError
from app.audio.types import AudioLoudness, AudioTechnicalMetadata

logger = logging.getLogger(__name__)

_RE_INTEGRATED_LOUDNESS = re.compile(r"Integrated loudness:\s+I:\s+([-\d\.]+)\s+LUFS", re.IGNORECASE)
_RE_LRA = re.compile(r"Loudness range:\s+LRA:\s+([-\d\.]+)\s+LU", re.IGNORECASE)
_RE_SAMPLE_PEAK = re.compile(r"Sample peak:\s+Peak:\s+([-\d\.]+)\s+dBFS", re.IGNORECASE)
_RE_TRUE_PEAK = re.compile(r"True peak:\s+Peak:\s+([-\d\.]+)\s+(?:dBFS|dBTP)", re.IGNORECASE)
_RE_RMS_LEVEL = re.compile(r"RMS level dB:\s+([-\d\.]+)", re.IGNORECASE)

# EBU R128 / ITU-R BS.1770-4 requires at least one 400ms momentary block to compute integrated LUFS.
# Shorter transients cause ffmpeg ebur128 to emit its -70.0 LUFS floor value even for full-level audio.
_EBUR128_MIN_DURATION_SEC = 0.40

# Playlist, streaming, and non-audio container formats that must never be accepted as local audio files.
_UNSAFE_FFPROBE_FORMATS: frozenset[str] = frozenset({
    "hls",
    "applehttp",
    "concat",
    "dash",
    "sdp",
    "rtp",
    "rtsp",
    "tty",
    "bin",
    "image2",
    "mjpeg",
    "gif",
})


class AudioStreamMeasurements(BaseModel):
    """Comprehensive dual-channel audio measurements with independent 4x oversampled true peak.

    Specifically avoids FFmpeg 8.0 `ebur128`'s asymmetric stereo peak reporting defect by
    measuring sample peak directly on decoded float32 PCM across all channels and measuring
    true peak via independent 4x `libsoxr` oversampling (176.4 kHz for 44.1 kHz audio) across
    all channels, while using `ebur128` for ITU-R BS.1770-4 integrated LUFS and LRA.
    """

    model_config = ConfigDict(extra="ignore")

    duration_seconds: float = Field(ge=0.0)
    sample_count: int = Field(ge=0)
    sample_rate: int = Field(gt=0)
    channels: int = Field(ge=1)
    integrated_lufs: float | None = None
    loudness_range_lu: float | None = None
    rms_dbfs: float | None = None
    sample_peak_dbfs: float | None = None
    sample_peak_per_channel_dbfs: list[float | None] = Field(default_factory=list)
    true_peak_dbtp: float | None = None
    true_peak_per_channel_dbtp: list[float | None] = Field(default_factory=list)
    is_effectively_silent: bool = False


def _lin_to_db(val: float) -> float | None:
    if val <= 1e-10:
        return None
    return round(20.0 * math.log10(val), 2)


# Only allow self-contained audio demuxers for unaudited inputs.
_ISOLATED_INPUT_OPTIONS = [
    "-protocol_whitelist", "fd",
    "-format_whitelist", "wav,mp3,ogg,flac,aac,mov",
    "-fd", "0",
]


def _run_media(
    command: list[str],
    path: Path,
    *,
    isolated_input: bool,
    deadline_monotonic: float | None,
    timeout: float,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    if deadline_monotonic is not None:
        timeout = min(timeout, deadline_monotonic - time.monotonic())
        if timeout <= 0:
            raise subprocess.TimeoutExpired(command, 0)
    if not isolated_input:
        return run_subprocess(command, operation=f"audio.media_{Path(command[0]).name}", timeout_seconds=timeout, **kwargs)

    # The child receives a seekable stdin descriptor for this file only. No named
    # file or network protocols are available, including during format probing.
    protocol_index = command.index("-protocol_whitelist")
    input_index = command.index(str(path), protocol_index + 2)
    command = [
        *command[:protocol_index], *_ISOLATED_INPUT_OPTIONS,
        *command[protocol_index + 2:input_index], "fd:", *command[input_index + 1:],
    ]
    with path.open("rb") as stream:
        return run_subprocess(command, operation=f"audio.media_{Path(command[0]).name}", timeout_seconds=timeout,
                              stdin=stream, **kwargs)


def measure_stereo_audio(
    file_path: Path,
    *,
    target_sample_rate: int = 44100,
    timeout_seconds: float = 45.0,
    isolated_input: bool = False,
    deadline_monotonic: float | None = None,
) -> AudioStreamMeasurements:
    """Measure decoded PCM duration, RMS, per-channel sample peak, 4x oversampled true peak, and LUFS.

    Works consistently on PCM WAV files, compressed library formats, and decoded AAC streams inside MP4.
    Never treats sample peak and true peak as equivalent — both are independently measured across all channels.
    """
    path = Path(file_path)
    if not path.is_file():
        raise CorruptedAudioError(f"Audio file does not exist: '{path}'")

    # 1. Decode to canonical stereo float32 PCM for exact sample count, RMS, and per-channel sample peak
    dec_cmd = [
        "ffmpeg",
        "-nostdin",
        "-v", "error",
        "-protocol_whitelist", "file",
        "-i", str(path),
        "-map", "0:a:0",
        "-af", f"aresample={target_sample_rate}:resampler=soxr:precision=28,aformat=sample_fmts=flt:channel_layouts=stereo",
        "-f", "f32le",
        "-acodec", "pcm_f32le",
        "pipe:1",
    ]
    proc = _run_media(
        dec_cmd,
        path,
        isolated_input=isolated_input,
        deadline_monotonic=deadline_monotonic,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-300:]
        raise CorruptedAudioError(f"Failed decoding audio stream '{path}': {err}")

    raw = np.frombuffer(proc.stdout, dtype=np.float32)
    if raw.size == 0 or raw.size % 2 != 0:
        raise CorruptedAudioError(f"Decoded audio stream is empty or malformed: '{path}'")

    frames = raw.reshape(-1, 2)
    sample_count = int(frames.shape[0])
    duration_seconds = round(sample_count / float(target_sample_rate), 6)

    rms_lin = float(np.sqrt(np.mean(frames.astype(np.float64) ** 2)))
    rms_dbfs = _lin_to_db(rms_lin)

    sp_per_ch: list[float | None] = [
        _lin_to_db(float(np.max(np.abs(frames[:, ch])))) for ch in range(2)
    ]
    valid_sp = [v for v in sp_per_ch if v is not None]
    sample_peak_dbfs = max(valid_sp) if valid_sp else None
    is_silent = sample_peak_dbfs is None or sample_peak_dbfs < -75.0

    # 2. Independent 4x oversampled true-peak measurement across BOTH stereo channels (ITU-R BS.1770-4)
    oversample_rate = target_sample_rate * 4
    tp_per_ch: list[float | None] = [None, None]
    true_peak_dbtp: float | None = None
    if not is_silent:
        tp_cmd = [
            "ffmpeg",
            "-nostdin",
            "-v", "error",
            "-protocol_whitelist", "file",
            "-i", str(path),
            "-map", "0:a:0",
            "-af", f"aresample={oversample_rate}:resampler=soxr:precision=28,aformat=sample_fmts=flt:channel_layouts=stereo",
            "-f", "f32le",
            "-acodec", "pcm_f32le",
            "pipe:1",
        ]
        tp_proc = _run_media(
            tp_cmd,
            path,
            isolated_input=isolated_input,
            deadline_monotonic=deadline_monotonic,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
        )
        if tp_proc.returncode == 0 and tp_proc.stdout:
            up_raw = np.frombuffer(tp_proc.stdout, dtype=np.float32)
            if up_raw.size >= 2 and up_raw.size % 2 == 0:
                up_frames = up_raw.reshape(-1, 2)
                tp_per_ch = [
                    _lin_to_db(float(np.max(np.abs(up_frames[:, ch])))) for ch in range(2)
                ]
                valid_tp = [v for v in tp_per_ch if v is not None]
                true_peak_dbtp = max(valid_tp) if valid_tp else None

    # 3. ITU-R BS.1770-4 Integrated LUFS & LRA via FFmpeg ebur128 (never using ebur128's defective stereo peak)
    integrated_lufs: float | None = None
    loudness_range_lu: float | None = None
    if not is_silent and duration_seconds >= _EBUR128_MIN_DURATION_SEC:
        eb_cmd = [
            "ffmpeg",
            "-nostdin",
            "-nostats",
            "-protocol_whitelist", "file",
            "-i", str(path),
            "-map", "0:a:0",
            "-af", "ebur128=framelog=quiet",
            "-f", "null",
            "-",
        ]
        eb_proc = _run_media(
            eb_cmd,
            path,
            isolated_input=isolated_input,
            deadline_monotonic=deadline_monotonic,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if eb_proc.returncode == 0:
            m_i = _RE_INTEGRATED_LOUDNESS.search(eb_proc.stderr)
            if m_i:
                val = float(m_i.group(1))
                if val > -69.9:
                    integrated_lufs = round(val, 2)
            m_lra = _RE_LRA.search(eb_proc.stderr)
            if m_lra:
                val = float(m_lra.group(1))
                if val >= 0.0:
                    loudness_range_lu = round(val, 2)

    return AudioStreamMeasurements(
        duration_seconds=duration_seconds,
        sample_count=sample_count,
        sample_rate=target_sample_rate,
        channels=2,
        integrated_lufs=integrated_lufs,
        loudness_range_lu=loudness_range_lu,
        rms_dbfs=rms_dbfs,
        sample_peak_dbfs=sample_peak_dbfs,
        sample_peak_per_channel_dbfs=sp_per_ch,
        true_peak_dbtp=true_peak_dbtp,
        true_peak_per_channel_dbtp=tp_per_ch,
        is_effectively_silent=is_silent,
    )


def compute_file_checksum(file_path: Path, chunk_size: int = 65536) -> str:
    """Computes SHA-256 hex digest for a file."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()


class AudioInspector:
    """Inspects audio files using ffprobe and ffmpeg with optional checksum caching."""

    def __init__(self, cache_file: Path | None = None) -> None:
        self.cache_file = cache_file
        self._lock = threading.Lock()
        self._cache: dict[str, dict[str, Any]] = {}
        self._load_cache()

    def _load_cache(self) -> None:
        if self.cache_file and self.cache_file.exists():
            with self._lock:
                try:
                    with open(self.cache_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if isinstance(data, dict):
                            self._cache = data
                except Exception as e:
                    logger.warning(f"Failed to load audio inspector cache from {self.cache_file}: {e}")
                    self._cache = {}

    def _save_cache(self) -> None:
        if self.cache_file:
            with self._lock:
                try:
                    self.cache_file.parent.mkdir(parents=True, exist_ok=True)
                    # Merge on-disk cache if exists
                    if self.cache_file.exists():
                        try:
                            with open(self.cache_file, "r", encoding="utf-8") as rf:
                                disk_data = json.load(rf)
                                if isinstance(disk_data, dict):
                                    disk_data.update(self._cache)
                                    self._cache = disk_data
                        except Exception:
                            pass
                    temp_cache = self.cache_file.with_name(f"{self.cache_file.name}.tmp.{uuid4().hex}")
                    with open(temp_cache, "w", encoding="utf-8") as f:
                        json.dump(self._cache, f, indent=2)
                        f.flush()
                        os.fsync(f.fileno())
                    temp_cache.replace(self.cache_file)
                except Exception as e:
                    logger.warning(f"Failed to save audio inspector cache to {self.cache_file}: {e}")

    def inspect_file(
        self,
        file_path: Path,
        relative_to: Path | None = None,
        measure_loudness: bool = True,
        use_cache: bool = True,
        max_duration_seconds: float | None = None,
        max_sample_rate: int | None = None,
        timeout_seconds: float = 30.0,
        isolated_input: bool = False,
        deadline_monotonic: float | None = None,
    ) -> AudioTechnicalMetadata:
        """Inspects an audio file and returns validated AudioTechnicalMetadata.

        Isolated inspection exposes only the staged file descriptor and restricts
        input demuxers before media headers are processed.
        """
        if not file_path.exists() or not file_path.is_file():
            raise CorruptedAudioError(f"Audio file does not exist or is not a file: {file_path}")

        file_size = file_path.stat().st_size
        if file_size == 0:
            raise CorruptedAudioError(f"Audio file is empty (0 bytes): {file_path}")

        checksum = compute_file_checksum(file_path)
        safe_rel_path = (
            str(file_path.relative_to(relative_to))
            if relative_to and file_path.is_relative_to(relative_to)
            else file_path.name
        )

        if use_cache and not isolated_input and checksum in self._cache:
            cached_dict = dict(self._cache[checksum])
            cached_dict["path"] = safe_rel_path
            cached_dict["file_size_bytes"] = file_size
            try:
                cached_meta = AudioTechnicalMetadata.model_validate(cached_dict)
                if max_duration_seconds is not None and cached_meta.duration_seconds > max_duration_seconds:
                    raise CorruptedAudioError(
                        f"Audio duration ({cached_meta.duration_seconds}s) exceeds maximum allowed ({max_duration_seconds}s)."
                    )
                if max_sample_rate is not None and cached_meta.sample_rate > max_sample_rate:
                    raise CorruptedAudioError(
                        f"Audio sample rate ({cached_meta.sample_rate} Hz) exceeds maximum allowed ({max_sample_rate} Hz)."
                    )
                return cached_meta
            except CorruptedAudioError:
                raise
            except Exception:
                # If cached data is somehow stale or invalid schema, re-probe
                pass

        # 1. Run ffprobe strictly restricted to local file protocol
        probe_cmd = [
            "ffprobe",
            "-v", "error",
            "-protocol_whitelist", "file",
            "-show_entries", "stream=codec_type,codec_name,channels,sample_rate,duration",
            "-show_entries", "format=format_name,duration,size",
            "-of", "json",
            str(file_path),
        ]

        try:
            res = _run_media(
                probe_cmd,
                file_path,
                isolated_input=isolated_input,
                deadline_monotonic=deadline_monotonic,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
                timeout=timeout_seconds,
            )
            probe_data = json.loads(res.stdout)
        except subprocess.CalledProcessError as exc:
            raise CorruptedAudioError(
                f"ffprobe inspection failed for '{file_path}': {exc.stderr.strip()}"
            ) from exc
        except Exception as exc:
            raise CorruptedAudioError(
                f"Failed to inspect audio file with ffprobe: {exc}"
            ) from exc

        format_info = probe_data.get("format", {})
        fmt_names = {
            part.strip().lower()
            for part in str(format_info.get("format_name", "")).split(",")
            if part.strip()
        }
        if fmt_names & _UNSAFE_FFPROBE_FORMATS:
            raise CorruptedAudioError(
                f"Rejected unsafe/non-audio media container format(s): {sorted(fmt_names & _UNSAFE_FFPROBE_FORMATS)}"
            )

        streams = probe_data.get("streams", [])
        audio_stream = next(
            (s for s in streams if s.get("codec_type") == "audio"),
            None,
        )
        if not audio_stream:
            raise CorruptedAudioError(f"No audio stream found in '{file_path}'")

        # Extract duration
        duration_str = audio_stream.get("duration") or format_info.get("duration")
        if not duration_str:
            raise CorruptedAudioError(f"Unable to determine duration for '{file_path}'")
        try:
            duration_seconds = round(float(duration_str), 4)
            if duration_seconds <= 0.0:
                raise ValueError("Duration must be > 0")
        except ValueError as exc:
            raise CorruptedAudioError(f"Invalid duration '{duration_str}' for '{file_path}'") from exc

        if max_duration_seconds is not None and duration_seconds > max_duration_seconds:
            raise CorruptedAudioError(
                f"Audio duration ({duration_seconds}s) exceeds maximum allowed ({max_duration_seconds}s)."
            )

        # Extract sample rate
        sample_rate_str = audio_stream.get("sample_rate")
        try:
            sample_rate = int(sample_rate_str or 0)
            if sample_rate <= 0:
                raise ValueError("Sample rate must be > 0")
        except (ValueError, TypeError) as exc:
            raise CorruptedAudioError(
                f"Invalid sample rate '{sample_rate_str}' for '{file_path}'"
            ) from exc

        if max_sample_rate is not None and sample_rate > max_sample_rate:
            raise CorruptedAudioError(
                f"Audio sample rate ({sample_rate} Hz) exceeds maximum allowed ({max_sample_rate} Hz)."
            )

        # Extract channels
        channels_val = audio_stream.get("channels")
        try:
            channels = int(channels_val or 0)
            if channels < 1 or channels > 2:
                raise ValueError(f"Unsupported channel count {channels}; must be 1 or 2")
        except (ValueError, TypeError) as exc:
            raise CorruptedAudioError(
                f"Invalid channel count '{channels_val}' for '{file_path}': {exc}"
            ) from exc

        # Extract format
        raw_format = file_path.suffix.lstrip(".").lower()
        if not raw_format:
            fmt_name = format_info.get("format_name", "")
            raw_format = fmt_name.split(",")[0].strip().lower()

        # 2. Run EBU R128 loudness & RMS analysis if requested
        loudness: AudioLoudness | None = None
        if measure_loudness:
            loudness = self._measure_loudness(
                file_path,
                duration_seconds=duration_seconds,
                timeout_seconds=timeout_seconds,
                isolated_input=isolated_input,
                deadline_monotonic=deadline_monotonic,
            )

        metadata = AudioTechnicalMetadata(
            path=safe_rel_path,
            format=raw_format,
            duration_seconds=duration_seconds,
            sample_rate=sample_rate,
            channels=channels,
            file_size_bytes=file_size,
            checksum=checksum,
            loudness=loudness,
            loop_suitable=False,
            loop_points=None,
        )

        if use_cache:
            self._cache[checksum] = metadata.model_dump()
            self._save_cache()

        return metadata

    def _measure_loudness(
        self,
        file_path: Path,
        duration_seconds: float | None = None,
        timeout_seconds: float = 30.0,
        isolated_input: bool = False,
        deadline_monotonic: float | None = None,
    ) -> AudioLoudness | None:
        """Measures integrated loudness (EBU R128), overall RMS, sample peak, and true peak via ffmpeg."""
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-nostats",
            "-protocol_whitelist", "file",
            "-i", str(file_path),
            "-af", "ebur128=peak=true+sample,astats=metadata=0:reset=0",
            "-f", "null",
            "-",
        ]

        try:
            res = _run_media(
                cmd,
                file_path,
                isolated_input=isolated_input,
                deadline_monotonic=deadline_monotonic,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
                timeout=timeout_seconds,
            )
            stderr_text = res.stderr

            integrated_lufs: float | None = None
            rms_dbfs: float | None = None
            sample_peak_dbfs: float | None = None
            true_peak_dbtp: float | None = None

            m_int = _RE_INTEGRATED_LOUDNESS.search(stderr_text)
            if m_int:
                val = float(m_int.group(1))
                # Exclude ffmpeg's -70.0 LUFS unmeasured floor on sub-400ms transients
                is_short_floor = (
                    duration_seconds is not None
                    and duration_seconds < _EBUR128_MIN_DURATION_SEC
                    and val <= -69.9
                )
                if val > -100.0 and not is_short_floor:
                    integrated_lufs = round(val, 2)

            # Extract Overall RMS level dB from the final astats Overall section
            overall_idx = stderr_text.rfind("Overall")
            overall_block = stderr_text[overall_idx:] if overall_idx != -1 else stderr_text
            m_rms = _RE_RMS_LEVEL.search(overall_block)
            if m_rms:
                val = float(m_rms.group(1))
                if val > -100.0:
                    rms_dbfs = round(val, 2)

            m_spk = _RE_SAMPLE_PEAK.search(stderr_text)
            if m_spk:
                val = float(m_spk.group(1))
                if val > -100.0:
                    sample_peak_dbfs = round(val, 2)

            m_tp = _RE_TRUE_PEAK.search(stderr_text)
            if m_tp:
                val = float(m_tp.group(1))
                if val > -100.0:
                    true_peak_dbtp = round(val, 2)

            return AudioLoudness(
                integrated_lufs=integrated_lufs,
                rms_dbfs=rms_dbfs,
                sample_peak_dbfs=sample_peak_dbfs,
                true_peak_dbtp=true_peak_dbtp,
            )
        except Exception as exc:
            logger.warning(f"Loudness analysis skipped/failed for '{file_path}': {exc}")
            return None
