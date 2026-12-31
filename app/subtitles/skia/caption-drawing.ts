import { buildAllChunks, findActiveSubtitle, resolveSubtitleStyleId } from "./subtitles.ts";

const PREVIEW_WIDTH = 360;

const STYLES = {
  clean_cinematic: {
    font: 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
    fontCss: 16,
    weight: 700,
    active: "#fcd34d",
    inactive: "rgba(255,255,255,0.85)",
    activeGlow: "rgba(251,191,36,0.85)",
    activeGlowBlur: 12,
    tracking: 0.025,
    outline: 0,
    uppercase: false,
    lineHeight: 24,
  },
  remotion_neon: {
    font: 'Arial, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
    fontCss: 18,
    weight: 900,
    active: "#28F5FC",
    inactive: "#FFFFFF",
    activeGlow: "rgba(40,245,252,0.9)",
    activeGlowBlur: 16,
    tracking: -0.01,
    outline: 1,
    uppercase: false,
    lineHeight: 22.5,
  },
  dynamic_highlight: {
    font: 'Arial, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
    fontCss: 18,
    weight: 900,
    active: "#FFE600",
    inactive: "#FFFFFF",
    activeGlow: "rgba(255,230,0,0.85)",
    activeGlowBlur: 16,
    tracking: 0.02,
    outline: 1,
    uppercase: true,
    lineHeight: 22.5,
  },
  // Same look as BIG_STORY in styles.py: size 120 there is 85px text on a 1080px wide video.
  big_story: {
    font: '"Arial Black", Arial, system-ui, sans-serif',
    fontCss: 28.37,
    weight: 900,
    active: "#FFE600",
    inactive: "#FFFFFF",
    activeGlow: "rgba(0,0,0,0.5)",
    activeGlowBlur: 0,
    tracking: 0,
    outline: 3,
    uppercase: false,
    lineHeight: 40,
  },
} as const;

type StyleId = keyof typeof STYLES;

/** Height of the bottom part of the video that captions may use. Big Story sits higher. */
export function getCaptionRegionHeight(styleId: string, height: number): number {
  const designHeight = styleId === "big_story" ? 800 : 600;
  return Math.min(height, Math.round((height * designHeight) / 1920));
}

type Word = { text: string; start: number; end: number };
type Chunk = { id: string; start: number; end: number; words: Word[] };
type LineItem = { word: Word; index: number; text: string; width: number };
type CaptionLine = { items: LineItem[]; width: number };
type Layout = {
  lines: CaptionLine[];
  panelWidth: number;
  panelHeight: number;
  lineHeight: number;
  paddingX: number;
  paddingY: number;
  gapY: number;
  radius: number;
};

export function getWordHighlightProgress(index: number, activeIndex: number): number {
  // The active word switches immediately. Previously spoken words must never
  // fade from the active color, or the whole phrase flashes on each transition.
  return activeIndex >= 0 && index === activeIndex ? 1 : 0;
}

/** Canvas-only deterministic presentation logic; browser and native Canvas use this presenter. */
export class CaptionFramePresenter {
  readonly chunks: Chunk[];
  readonly styleId: StyleId;
  readonly style: (typeof STYLES)[StyleId];
  readonly scale: number;
  readonly regionY: number;
  readonly width: number;
  readonly height: number;
  readonly regionHeight: number;
  readonly optimized: boolean;
  readonly metrics = {
    drawMs: 0,
    layoutMeasurements: 0,
    renderedStates: 0,
    reusedFrames: 0,
    renderedFrames: 0,
  };

  private layoutCache = new Map<string, Layout>();
  private previousKey = "";

  get layoutCacheEntries(): number {
    return this.layoutCache.size;
  }

  constructor(
    subtitles: any,
    width: number,
    height: number,
    regionHeight = height,
    optimized = true,
  ) {
    this.width = width;
    this.height = height;
    this.regionHeight = regionHeight;
    this.optimized = optimized;
    this.styleId = resolveSubtitleStyleId(subtitles?.style) as StyleId;
    this.style = STYLES[this.styleId] ?? STYLES.clean_cinematic;
    this.chunks = buildAllChunks(subtitles) as Chunk[];
    this.scale = Math.min(width / PREVIEW_WIDTH, height / 640);
    this.regionY = height - regionHeight;
  }

  private get wordGap(): number {
    // Big Story uses a normal space, which is a third of the text size in Arial Black
    return (this.styleId === "big_story" ? this.style.fontCss / 3 : 8) * this.scale;
  }

  private getLayout(
    ctx: CanvasRenderingContext2D,
    chunk: Chunk,
    activeIndex: number,
  ): Layout {
    const cacheKey = `${chunk.id}|${activeIndex}|${this.styleId}|${this.scale}`;
    const cached = this.layoutCache.get(cacheKey);
    if (cached) return cached;

    const fontSize = this.style.fontCss * this.scale;
    const isBig = this.styleId === "big_story";
    const maxPanelWidth = this.width * (isBig ? 960 / 1080 : 0.9);
    const paddingX = isBig ? 0 : 16 * this.scale;
    const paddingY = isBig ? 0 : 8 * this.scale;
    const gapX = this.wordGap;
    const gapY = isBig ? 0 : 6 * this.scale;
    const maxTextWidth = maxPanelWidth - 2 * paddingX;
    const lines: CaptionLine[] = [];
    let line: CaptionLine = { items: [], width: 0 };

    chunk.words.forEach((word, index) => {
      const text = this.style.uppercase ? word.text.toUpperCase() : word.text;
      ctx.font = `${this.style.weight} ${fontSize}px ${this.style.font}`;
      ctx.letterSpacing = `${this.style.tracking * fontSize}px`;
      const measuredWidth = ctx.measureText(text).width;
      this.metrics.layoutMeasurements += 1;
      const nextWidth = line.items.length ? gapX + measuredWidth : measuredWidth;

      if (line.items.length && line.width + nextWidth > maxTextWidth) {
        lines.push(line);
        line = { items: [], width: 0 };
      }

      const actualGap = line.items.length ? gapX : 0;
      line.items.push({ word, index, text, width: measuredWidth });
      line.width += actualGap + measuredWidth;
    });
    if (line.items.length) lines.push(line);

    const textWidth = Math.min(maxTextWidth, Math.max(0, ...lines.map((item) => item.width)));
    const lineHeight = this.style.lineHeight * this.scale;
    const layout: Layout = {
      lines,
      panelWidth: Math.min(maxPanelWidth, textWidth + 2 * paddingX),
      panelHeight:
        lines.length * lineHeight + Math.max(0, lines.length - 1) * gapY + 2 * paddingY,
      lineHeight,
      paddingX,
      paddingY,
      gapY,
      radius: 16 * this.scale,
    };
    this.layoutCache.set(cacheKey, layout);
    return layout;
  }

  render(ctx: CanvasRenderingContext2D, time: number, _frameIndex: number): boolean {
    const started = performance.now();
    const state = findActiveSubtitle(this.chunks, time) as {
      chunk: Chunk | null;
      activeWordIndex: number;
    };
    const chunk = state.chunk;
    const activeIndex = state.activeWordIndex;
    const progress = chunk
      ? chunk.words.map((_, index) => getWordHighlightProgress(index, activeIndex))
      : [];
    const stateKey = chunk
      ? `${chunk.id}|${activeIndex}|${progress.map((value) => Math.round(value * 1000)).join(",")}`
      : "blank";
    this.metrics.renderedFrames += 1;

    if (this.optimized && stateKey === this.previousKey) {
      this.metrics.reusedFrames += 1;
      return false;
    }

    ctx.clearRect(0, 0, this.width, this.regionHeight);
    if (chunk) this.drawCaption(ctx, chunk, activeIndex, progress);
    this.previousKey = stateKey;
    this.metrics.renderedStates += 1;
    this.metrics.drawMs += performance.now() - started;
    return true;
  }

  private drawCaption(
    ctx: CanvasRenderingContext2D,
    chunk: Chunk,
    activeIndex: number,
    progress: number[],
  ): void {
    const layout = this.getLayout(ctx, chunk, activeIndex);
    const x = (this.width - layout.panelWidth) / 2;
    const isBig = this.styleId === "big_story";
    const bottom = this.height * (isBig ? 1420 / 1920 : 0.82) - this.regionY;
    const y = bottom - layout.panelHeight;

    if (!isBig) {
      ctx.save();
      ctx.shadowColor = "rgba(0,0,0,0.70)";
      ctx.shadowBlur = 24 * this.scale;
      ctx.shadowOffsetX = 0;
      ctx.shadowOffsetY = 4 * this.scale;
      ctx.fillStyle = "rgba(0,0,0,0.65)";
      ctx.beginPath();
      ctx.roundRect(x, y, layout.panelWidth, layout.panelHeight, layout.radius);
      ctx.fill();
      ctx.restore();

      ctx.save();
      ctx.lineWidth = this.scale;
      ctx.strokeStyle = "rgba(255,255,255,0.10)";
      ctx.beginPath();
      ctx.roundRect(x, y, layout.panelWidth, layout.panelHeight, layout.radius);
      ctx.stroke();
      ctx.restore();
    }

    let baseline = y + layout.paddingY + layout.lineHeight / 2;
    for (const line of layout.lines) {
      let wordX = (this.width - line.width) / 2;
      for (const item of line.items) {
        const amount = progress[item.index] ?? 0;
        ctx.save();
        ctx.font = `${this.style.weight} ${this.style.fontCss * this.scale}px ${this.style.font}`;
        ctx.letterSpacing = `${this.style.tracking * this.style.fontCss * this.scale}px`;
        ctx.translate(wordX + item.width / 2, baseline);
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.shadowColor = amount > 0 ? this.style.activeGlow : "rgba(0,0,0,0.85)";
        ctx.shadowBlur = (amount > 0 ? this.style.activeGlowBlur : 4) * this.scale;
        ctx.shadowOffsetX = 0;
        ctx.shadowOffsetY = 2 * this.scale * (1 - amount);
        if (isBig) {
          ctx.shadowColor = this.style.activeGlow;
          ctx.shadowBlur = 0;
          ctx.shadowOffsetX = this.scale;
          ctx.shadowOffsetY = this.scale;
          ctx.lineJoin = "round";
        }
        ctx.fillStyle = amount > 0 ? this.style.active : this.style.inactive;

        if (this.style.outline > 0) {
          ctx.lineWidth = 2 * this.style.outline * this.scale;
          ctx.strokeStyle = "#000000";
          ctx.strokeText(item.text, 0, 0);
          if (isBig) ctx.shadowColor = "transparent";
        }
        ctx.fillText(item.text, 0, 0);
        ctx.restore();
        wordX += item.width + this.wordGap;
      }
      baseline += layout.lineHeight + layout.gapY;
    }
  }
}
