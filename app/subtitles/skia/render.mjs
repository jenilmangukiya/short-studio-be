import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {readFile, writeFile, stat} from 'node:fs/promises';
import {performance} from 'node:perf_hooks';
import {CaptionCanvasRenderer} from './caption-canvas.ts';
import {getCaptionRegionHeight} from './caption-drawing.ts';
import {resolveSubtitleStyleId} from './subtitles.ts';

const [inputVideo, captionsPath, outputPath, metricsPath, widthArg, heightArg, fpsArg, durationArg] = process.argv.slice(2);
if (![inputVideo, captionsPath, outputPath, metricsPath, widthArg, heightArg, fpsArg, durationArg].every(Boolean)) {
  throw new Error('usage: node render.mjs input.mp4 captions.json output.mp4 metrics.json width height fps duration');
}

const width = Number(widthArg);
const height = Number(heightArg);
const fps = Number(fpsArg);
const duration = Number(durationArg);
const frames = Math.ceil(duration * fps - 1e-7);
if (![width, height, fps, duration].every(Number.isFinite) || width <= 0 || height <= 0 || fps <= 0 || duration <= 0) {
  throw new Error('invalid source media dimensions, frame rate, or duration');
}

const started = performance.now();
const subtitleData = JSON.parse(await readFile(captionsPath, 'utf8'));
subtitleData.style = resolveSubtitleStyleId(subtitleData.style);
const regionHeight = getCaptionRegionHeight(subtitleData.style, height);
const overlayY = height - regionHeight;
const renderer = new CaptionCanvasRenderer(subtitleData, true, width, height, regionHeight);
const initializeMs = performance.now() - started;
const ffmpegArgs = [
  '-hide_banner', '-loglevel', 'info', '-nostats', '-benchmark', '-y',
  '-i', inputVideo,
  '-f', 'rawvideo', '-pixel_format', 'rgba', '-video_size', `${width}x${regionHeight}`,
  '-framerate', String(fps), '-i', 'pipe:0',
  '-filter_complex', `[0:v:0][1:v:0]overlay=x=0:y=${overlayY}:format=auto:eof_action=pass:shortest=0[v]`,
  '-map', '[v]', '-map', '0:a:0?', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
  '-c:a', 'copy', '-t', String(duration), '-movflags', '+faststart', outputPath,
];
const ffmpeg = spawn(process.env.FFMPEG_BINARY || 'ffmpeg', ffmpegArgs, {stdio: ['pipe', 'ignore', 'pipe']});
let ffmpegStderr = '';
ffmpeg.stderr.setEncoding('utf8');
ffmpeg.stderr.on('data', (data) => { ffmpegStderr = (ffmpegStderr + data).slice(-16000); });
const ffmpegStarted = performance.now();
let pipeBackpressureMs = 0;
try {
  for (let frame = 0; frame < frames; frame += 1) {
    const pixels = renderer.render(frame / fps, frame);
    if (!ffmpeg.stdin.write(pixels)) {
      const waitStart = performance.now();
      await once(ffmpeg.stdin, 'drain');
      pipeBackpressureMs += performance.now() - waitStart;
    }
  }
  ffmpeg.stdin.end();
} catch (error) {
  ffmpeg.stdin.destroy();
  ffmpeg.kill('SIGTERM');
  throw error;
}
const [exitCode, signal] = await once(ffmpeg, 'close');
const finished = performance.now();
if (exitCode !== 0) throw new Error(`FFmpeg failed exit=${exitCode} signal=${signal}: ${ffmpegStderr.slice(-1000)}`);

const benchmark = ffmpegStderr.match(/bench: utime=([\d.]+)s stime=([\d.]+)s rtime=([\d.]+)s/);
const rss = ffmpegStderr.match(/bench: maxrss=([\d.]+)(?:kB|KiB)/);
const rssValue = rss ? Number(rss[1]) : null;
const rssBytes = rssValue === null ? null : Math.round(process.platform === 'darwin' ? rssValue : rssValue * 1024);
const nodeResource = process.resourceUsage();
const metrics = {
  renderer: '@napi-rs/canvas Skia', style: subtitleData.style,
  width, height, fps, durationSeconds: duration, frames,
  overlay: `${width}x${regionHeight}@y${overlayY}`,
  initializationMs: Number(initializeMs.toFixed(2)),
  captionDrawWallMs: Number(renderer.metrics.drawMs.toFixed(2)),
  canvasReadbackMs: Number(renderer.metrics.readbackMs.toFixed(2)),
  ffmpegProcessWallMs: Number((finished - ffmpegStarted).toFixed(2)),
  totalMs: Number((finished - started).toFixed(2)),
  pipeBackpressureWaitMs: Number(pipeBackpressureMs.toFixed(2)),
  renderedStates: renderer.metrics.renderedStates,
  reusedFrames: renderer.metrics.reusedFrames,
  layoutMeasurements: renderer.metrics.layoutMeasurements,
  layoutCacheEntries: renderer.metrics.layoutCacheEntries,
  ffmpegUserCpuSeconds: benchmark ? Number(benchmark[1]) : null,
  ffmpegSystemCpuSeconds: benchmark ? Number(benchmark[2]) : null,
  ffmpegWallSeconds: benchmark ? Number(benchmark[3]) : null,
  ffmpegPeakRssBytes: rssBytes,
  nodePeakRssBytes: Math.round(nodeResource.maxRSS * 1024),
  processTreePeakRssUpperBoundBytes: rssBytes === null ? null : rssBytes + Math.round(nodeResource.maxRSS * 1024),
  outputBytes: (await stat(outputPath)).size,
};
await writeFile(metricsPath, JSON.stringify(metrics, null, 2), 'utf8');
process.stderr.write(`${JSON.stringify(metrics)}\n`);
