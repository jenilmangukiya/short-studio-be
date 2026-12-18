# Experimental Skia caption renderer

The subtitle renderer is selected with `SUBTITLE_RENDERER=ffmpeg_ass|skia_canvas`.
`ffmpeg_ass` remains the default and explicit fallback. `skia_canvas` renders a
transparent caption-region stream with `@napi-rs/canvas` and composites it over
the original video in FFmpeg. It preserves the input audio stream with `-c:a
copy`, and the subtitle step publishes the finished file through the existing
fenced `atomic_promote_file` path.

## Runtime requirements

- Node.js 22.18 or newer (the renderer imports native TypeScript modules using
  Node's built-in type stripping).
- Install the pinned native dependency from this directory with `npm ci`.
- FFmpeg and ffprobe must be present as they are for the legacy renderer.
- The OS must provide suitable system fonts for `system-ui` and Arial fallbacks.
  No font files are bundled.

The package has a native Apple Silicon build and local rendering was exercised
on macOS arm64. The repository currently has no backend Dockerfile or production
container definition, so Linux image installation and system-font parity have
not been deployment-verified. Install Node and run `npm ci` in any backend image
before setting `SUBTITLE_RENDERER=skia_canvas`.

## Renderer behavior

`app/subtitles/skia/subtitles.ts` mirrors the frontend chunking and active-word
timing helpers. `caption-drawing.ts` is deterministic for a supplied timestamp,
uses a 150 ms easing transition, and caches caption layouts and unchanged frame
states. It draws only a bottom caption region and streams RGBA frames directly
to FFmpeg; it does not create per-frame PNGs or invoke Chromium/Remotion.

The visual tokens are mirrored from `Short-studio-frontend/src/components/
SubtitleOverlay.tsx`. The React DOM preview is not yet importing the Canvas
presenter, so the same source file is not shared across the separately deployed
frontend and backend. Keep the mirrored styles and the preview covered by the
same-frame visual comparison until a deployable shared package is established.

Temporary caption JSON, metrics, and MP4 files are uniquely named inside the
video storage directory and removed after the render attempt. The final MP4 is
not published unless the normal stale-job, style snapshot, job-id, and lease
checks pass in `atomic_promote_file`.

## Local validation snapshot

The isolated one-minute, 1080x1920/30 FPS fixture rendered with Skia in 26.5 s;
caption drawing used 0.665 s and the process tree used about 134 CPU-core seconds.
Sampled peak process-tree RSS was about 1.10 GiB. The same fixture with ASS took
21.3 s and sampled about 722 MiB. These are single-run local measurements, not a
production capacity guarantee. See the benchmark artifacts under
`/private/tmp/caption-skia-poc/out/` for the full run metrics and visual frames.
