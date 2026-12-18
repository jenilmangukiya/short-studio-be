import { createCanvas } from "@napi-rs/canvas";
import { CaptionFramePresenter } from "./caption-drawing.ts";

export class CaptionCanvasRenderer {
  readonly canvas;
  readonly context;
  readonly presenter: CaptionFramePresenter;

  private pixels?: Buffer;
  private readbackMs = 0;

  constructor(
    subtitles: any,
    optimized: boolean,
    width = 1080,
    height = 1920,
    regionHeight = 600,
  ) {
    this.canvas = createCanvas(width, regionHeight);
    this.context = this.canvas.getContext("2d");
    this.presenter = new CaptionFramePresenter(
      subtitles,
      width,
      height,
      regionHeight,
      optimized,
    );
  }

  render(time: number, frame: number): Buffer {
    const changed = this.presenter.render(this.context, time, frame);
    if (changed || !this.pixels) {
      const started = performance.now();
      const data = this.context.getImageData(0, 0, this.canvas.width, this.canvas.height).data;
      this.pixels = Buffer.from(data.buffer, data.byteOffset, data.byteLength);
      this.readbackMs += performance.now() - started;
    }
    return this.pixels;
  }

  get metrics() {
    return {
      ...this.presenter.metrics,
      readbackMs: this.readbackMs,
      layoutCacheEntries: this.presenter.layoutCacheEntries,
    };
  }
}
