/**
 * Himorogi Web Viewer — High-Resolution Transparent PNG Screenshot & Video (mp4/WebM) Exporter (Phase 5).
 *
 * Designed for Three.js r186 WebGPURenderer (and WebGL2 fallback):
 *   - Screenshot: renders cleanly at target high resolution (up to 4K 3840x2160) inside an
 *     animation frame with optional alpha=0 transparent background, copies synchronously to an
 *     offscreen 2D canvas, restores viewport state immediately, verifies alpha transparency,
 *     and outputs lossless PNG.
 *   - Video: composites live frames via ComparisonController's post-render hook into an
 *     offscreen 2D canvas -> captureStream(fps) -> MediaRecorder (native MP4 when supported
 *     by browser, or WebM VP9/VP8 with automatic fallback and capability reporting).
 */

export const SCREENSHOT_RESOLUTION_PRESETS = [
  { id: 'fhd', label: 'Full HD (1920 × 1080)', width: 1920, height: 1080 },
  { id: 'qhd', label: '2K (2560 × 1440)', width: 2560, height: 1440 },
  { id: '4k', label: '4K (3840 × 2160)', width: 3840, height: 2160 },
  { id: 'square2k', label: '正方形 (2048 × 2048)', width: 2048, height: 2048 },
  { id: 'portrait', label: '縦長 (1440 × 2560)', width: 1440, height: 2560 },
  { id: 'viewport', label: 'いまの画面と同じ', width: 0, height: 0 },
  { id: 'custom', label: '大きさを決める', width: 1920, height: 1080 },
];

export const VIDEO_RESOLUTION_PRESETS = [
  { id: '720p', label: '720p (1280 × 720)', width: 1280, height: 720 },
  { id: '1080p', label: '1080p (1920 × 1080)', width: 1920, height: 1080 },
  { id: 'square', label: '正方形 (1080 × 1080)', width: 1080, height: 1080 },
  { id: 'portrait', label: '縦長 (720 × 1280)', width: 720, height: 1280 },
];

const MIME_CANDIDATES = {
  mp4: [
    'video/mp4;codecs=avc1.42E01E',
    'video/mp4;codecs=avc1.4d002a',
    'video/mp4;codecs=avc1',
    'video/mp4',
  ],
  webm_vp9: [
    'video/webm;codecs=vp9',
    'video/webm;codecs=vp09.00.10.08',
    'video/webm',
  ],
  webm_vp8: [
    'video/webm;codecs=vp8',
    'video/webm',
  ],
};

function clampInt(v, min, max, fallback) {
  const n = Math.round(Number(v));
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, n));
}

function sanitizeFileStem(name) {
  return String(name || 'himorogi')
    .replace(/\.[^.]+$/, '')
    .replace(/[^a-zA-Z0-9_\-\u3040-\u30ff\u4e00-\u9faf]+/g, '_')
    .replace(/^_+|_+$/g, '') || 'himorogi';
}

function makeTimestampTag() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
}

export function detectSupportedVideoFormats() {
  const hasRecorder = typeof MediaRecorder !== 'undefined' && typeof MediaRecorder.isTypeSupported === 'function';
  const pickFirst = (list) => {
    if (!hasRecorder) return null;
    for (const mime of list) {
      try {
        if (MediaRecorder.isTypeSupported(mime)) return mime;
      } catch {
        // Ignore unsupported syntax
      }
    }
    return null;
  };

  const mp4Mime = pickFirst(MIME_CANDIDATES.mp4);
  const webmVp9Mime = pickFirst(MIME_CANDIDATES.webm_vp9);
  const webmVp8Mime = pickFirst(MIME_CANDIDATES.webm_vp8);

  return {
    supported: Boolean(hasRecorder && (mp4Mime || webmVp9Mime || webmVp8Mime)),
    mp4: mp4Mime,
    webmVp9: webmVp9Mime,
    webmVp8: webmVp8Mime,
  };
}

export function resolveVideoMimeChoice(requestedFormat = 'auto') {
  const caps = detectSupportedVideoFormats();
  if (!caps.supported) {
    return {
      ok: false,
      mimeType: null,
      ext: '.webm',
      fallbackNote: 'このブラウザは MediaRecorder 動画録画に対応していません。',
      caps,
    };
  }

  if (requestedFormat === 'mp4') {
    if (caps.mp4) {
      return { ok: true, mimeType: caps.mp4, ext: '.mp4', fallbackNote: '', caps };
    }
    const fb = caps.webmVp9 || caps.webmVp8;
    return {
      ok: true,
      mimeType: fb,
      ext: '.webm',
      fallbackNote: 'このブラウザは MediaRecorder のネイティブ MP4 出力非対応のため、WebM へ自動フォールバックしました。',
      caps,
    };
  }

  if (requestedFormat === 'webm_vp9') {
    const m = caps.webmVp9 || caps.webmVp8 || caps.mp4;
    return {
      ok: true,
      mimeType: m,
      ext: m && m.startsWith('video/mp4') ? '.mp4' : '.webm',
      fallbackNote: caps.webmVp9 ? '' : 'VP9 非対応のため利用可能なコーデックへ自動切替しました。',
      caps,
    };
  }

  if (requestedFormat === 'webm_vp8') {
    const m = caps.webmVp8 || caps.webmVp9 || caps.mp4;
    return {
      ok: true,
      mimeType: m,
      ext: m && m.startsWith('video/mp4') ? '.mp4' : '.webm',
      fallbackNote: caps.webmVp8 ? '' : 'VP8 非対応のため利用可能なコーデックへ自動切替しました。',
      caps,
    };
  }

  // 'auto': prefer native MP4 if available, else WebM VP9, else WebM VP8
  if (caps.mp4) {
    return { ok: true, mimeType: caps.mp4, ext: '.mp4', fallbackNote: '', caps };
  }
  const m = caps.webmVp9 || caps.webmVp8;
  return {
    ok: true,
    mimeType: m,
    ext: '.webm',
    fallbackNote: 'ブラウザのネイティブ MP4 録画非対応のため WebM で出力します。',
    caps,
  };
}

function inspectCanvasTransparency(canvas) {
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  if (!ctx) return { hasTransparency: false, transparentRatio: 0, sampledPixels: 0 };

  const sampleW = Math.min(128, canvas.width);
  const sampleH = Math.min(128, canvas.height);
  const probe = document.createElement('canvas');
  probe.width = sampleW;
  probe.height = sampleH;
  const pCtx = probe.getContext('2d', { willReadFrequently: true });
  if (!pCtx) return { hasTransparency: false, transparentRatio: 0, sampledPixels: 0 };
  pCtx.clearRect(0, 0, sampleW, sampleH);
  pCtx.drawImage(canvas, 0, 0, sampleW, sampleH);

  const data = pCtx.getImageData(0, 0, sampleW, sampleH).data;
  const total = sampleW * sampleH;
  let transparentCount = 0;
  let opaqueCount = 0;
  for (let i = 3; i < data.length; i += 4) {
    if (data[i] < 16) transparentCount += 1;
    else if (data[i] > 240) opaqueCount += 1;
  }
  return {
    hasTransparency: transparentCount > 0,
    transparentRatio: total > 0 ? transparentCount / total : 0,
    opaqueRatio: total > 0 ? opaqueCount / total : 0,
    sampledPixels: total,
  };
}

function canvasToPngBlob(canvas) {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) resolve(blob);
      else reject(new Error('PNG Blob の生成に失敗しました。'));
    }, 'image/png');
  });
}

function drawBadgeLabel(ctx, text, x, y) {
  ctx.save();
  ctx.font = '600 18px system-ui, -apple-system, "Segoe UI", sans-serif';
  const metrics = ctx.measureText(text);
  const padX = 12;
  const boxW = metrics.width + padX * 2;
  const boxH = 30;
  ctx.fillStyle = 'rgba(15, 23, 42, 0.78)';
  ctx.strokeStyle = 'rgba(148, 163, 184, 0.45)';
  ctx.lineWidth = 1;
  ctx.beginPath();
  if (typeof ctx.roundRect === 'function') {
    ctx.roundRect(x, y, boxW, boxH, 6);
  } else {
    ctx.rect(x, y, boxW, boxH);
  }
  ctx.fill();
  ctx.stroke();
  ctx.fillStyle = '#f8fafc';
  ctx.textBaseline = 'middle';
  ctx.fillText(text, x + padX, y + boxH / 2);
  ctx.restore();
}

/**
 * Capture a high-resolution PNG screenshot (supports alpha=0 transparent background)
 * from Before, After, or Split (Before | After).
 */
export async function captureHighResScreenshot({
  comparison,
  target = 'left',
  width = 1920,
  height = 1080,
  transparent = true,
  hideHelpers = true,
  hideSpringBoneOverlay = true,
  includeLabels = false,
  modelStem = 'himorogi',
} = {}) {
  if (!comparison) {
    throw new Error('ビューポートが初期化されていません。');
  }

  const leftPane = comparison.leftPane;
  const rightPane = comparison.rightPane;

  let outW = Number(width || 0);
  let outH = Number(height || 0);
  if (outW <= 0 || outH <= 0) {
    const refPane = target === 'right' ? rightPane : leftPane;
    const rect = refPane.hostEl.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const singleW = Math.max(320, Math.round(rect.width * dpr));
    const singleH = Math.max(320, Math.round(rect.height * dpr));
    outW = target === 'split' ? singleW * 2 : singleW;
    outH = singleH;
  }
  outW = clampInt(outW, 256, 4096, 1920);
  outH = clampInt(outH, 256, 4096, 1080);

  await new Promise((resolve) => requestAnimationFrame(resolve));

  const outCanvas = document.createElement('canvas');
  outCanvas.width = outW;
  outCanvas.height = outH;
  const outCtx = outCanvas.getContext('2d', { alpha: true });
  if (!outCtx) {
    throw new Error('オフスクリーン 2D キャンバスの取得に失敗しました。');
  }
  outCtx.clearRect(0, 0, outW, outH);

  comparison.setRenderPaused(true);
  try {
    if (target === 'split') {
      const halfW = Math.floor(outW / 2);
      const rightW = outW - halfW;
      const leftShot = leftPane.captureHighResFrame({
        width: halfW,
        height: outH,
        transparent,
        hideHelpers,
        hideSpringBoneOverlay,
      });
      const rightShot = rightPane.captureHighResFrame({
        width: rightW,
        height: outH,
        transparent,
        hideHelpers,
        hideSpringBoneOverlay,
      });
      if (leftShot) outCtx.drawImage(leftShot, 0, 0, halfW, outH);
      if (rightShot) outCtx.drawImage(rightShot, halfW, 0, rightW, outH);
      if (!transparent) {
        outCtx.fillStyle = 'rgba(148, 163, 184, 0.35)';
        outCtx.fillRect(halfW - 1, 0, 2, outH);
      }
      if (includeLabels) {
        drawBadgeLabel(outCtx, 'Before (変換前)', 16, 16);
        drawBadgeLabel(outCtx, 'After (変換後)', halfW + 16, 16);
      }
    } else {
      const pane = target === 'right' ? rightPane : leftPane;
      const shot = pane.captureHighResFrame({
        width: outW,
        height: outH,
        transparent,
        hideHelpers,
        hideSpringBoneOverlay,
      });
      if (!shot) {
        throw new Error('レンダリングフレームの取得に失敗しました。');
      }
      outCtx.drawImage(shot, 0, 0, outW, outH);
      if (includeLabels) {
        drawBadgeLabel(outCtx, target === 'right' ? 'After (変換後)' : 'Before (変換前)', 16, 16);
      }
    }
  } finally {
    comparison.setRenderPaused(false);
  }

  const transparentStats = inspectCanvasTransparency(outCanvas);
  const blob = await canvasToPngBlob(outCanvas);
  const stem = sanitizeFileStem(modelStem);
  const bgTag = transparent ? 'transparent' : 'bg';
  const fileName = `${stem}_${target}_${outW}x${outH}_${bgTag}_${makeTimestampTag()}.png`;

  return {
    blob,
    width: outW,
    height: outH,
    byteLength: blob.size,
    transparentRequested: Boolean(transparent),
    transparentStats,
    fileName,
  };
}

function drawCanvasContain(ctx, srcCanvas, dstX, dstY, dstW, dstH) {
  if (!srcCanvas || srcCanvas.width <= 0 || srcCanvas.height <= 0) return;
  const srcAspect = srcCanvas.width / srcCanvas.height;
  const dstAspect = dstW / dstH;
  let drawW = dstW;
  let drawH = dstH;
  let drawX = dstX;
  let drawY = dstY;
  if (srcAspect > dstAspect) {
    drawH = dstW / srcAspect;
    drawY = dstY + (dstH - drawH) / 2;
  } else {
    drawW = dstH * srcAspect;
    drawX = dstX + (dstW - drawW) / 2;
  }
  ctx.drawImage(srcCanvas, drawX, drawY, drawW, drawH);
}

/**
 * Live Viewport Video Recorder (MP4 / WebM) using ComparisonController's post-render hook.
 */
export class ViewportVideoRecorder {
  constructor(comparison) {
    this.comparison = comparison;
    this.recording = false;
    this.mediaRecorder = null;
    this.stream = null;
    this.chunks = [];
    this.recordCanvas = null;
    this.recordCtx = null;
    this.startMs = 0;
    this.framesRecorded = 0;
    this.autoStopTimer = null;
    this._savedHelperState = null;
    this._stopPromiseResolve = null;
    this._stopPromiseReject = null;
    this._activeOptions = null;
  }

  isRecording() {
    return this.recording;
  }

  start({
    target = 'left',
    format = 'auto',
    width = 1280,
    height = 720,
    fps = 30,
    bitrateMbps = 8,
    durationSec = 0,
    hideHelpers = true,
    hideSpringBoneOverlay = true,
    includeLabels = true,
    backdropColor = '#131722',
    rewindAndPlay = false,
    modelStem = 'himorogi',
    onProgress = null,
    onAutoStopped = null,
  } = {}) {
    if (this.recording) {
      throw new Error('すでに録画中です。');
    }

    const mimeChoice = resolveVideoMimeChoice(format);
    if (!mimeChoice.ok || !mimeChoice.mimeType) {
      throw new Error(mimeChoice.fallbackNote || '動画録画に対応していません。');
    }

    const outW = clampInt(width, 320, 2560, 1280);
    const outH = clampInt(height, 320, 2560, 720);
    const outFps = clampInt(fps, 15, 60, 30);
    const bitsPerSecond = clampInt(Number(bitrateMbps || 8) * 1_000_000, 1_000_000, 24_000_000, 8_000_000);

    const canvas = document.createElement('canvas');
    canvas.width = outW;
    canvas.height = outH;
    const ctx = canvas.getContext('2d', { alpha: false });
    if (!ctx) {
      throw new Error('録画用 2D キャンバスの作成に失敗しました。');
    }

    if (typeof canvas.captureStream !== 'function') {
      throw new Error('このブラウザは canvas.captureStream() に対応していません。');
    }

    this.recordCanvas = canvas;
    this.recordCtx = ctx;
    this.chunks = [];
    this.framesRecorded = 0;
    this.startMs = performance.now();

    const leftPane = this.comparison.leftPane;
    const rightPane = this.comparison.rightPane;
    this._savedHelperState = {
      leftHelpers: leftPane.getHelpersVisible(),
      rightHelpers: rightPane.getHelpersVisible(),
      hideHelpers: Boolean(hideHelpers),
      hideSpringBoneOverlay: Boolean(hideSpringBoneOverlay),
    };

    if (hideHelpers) {
      leftPane.setHelpersVisible({ grid: false, axes: false });
      rightPane.setHelpersVisible({ grid: false, axes: false });
    }
    leftPane.setDiagnosticsHudHiddenForCapture(true);
    rightPane.setDiagnosticsHudHiddenForCapture(true);
    if (hideSpringBoneOverlay) {
      leftPane.setSpringBoneOverlayVisibleForCapture(false);
      rightPane.setSpringBoneOverlayVisibleForCapture(false);
    }

    if (rewindAndPlay) {
      this.comparison.resetPlaybackPhase();
      this.comparison.setPlaying(true);
    }

    const drawCompositeFrame = () => {
      ctx.fillStyle = backdropColor || '#131722';
      ctx.fillRect(0, 0, outW, outH);

      if (target === 'split') {
        const halfW = Math.floor(outW / 2);
        const rightW = outW - halfW;
        drawCanvasContain(ctx, leftPane.renderer?.domElement, 0, 0, halfW, outH);
        drawCanvasContain(ctx, rightPane.renderer?.domElement, halfW, 0, rightW, outH);
        ctx.fillStyle = 'rgba(148, 163, 184, 0.35)';
        ctx.fillRect(halfW - 1, 0, 2, outH);
        if (includeLabels) {
          drawBadgeLabel(ctx, 'Before (変換前)', 14, 14);
          drawBadgeLabel(ctx, 'After (変換後)', halfW + 14, 14);
        }
      } else {
        const pane = target === 'right' ? rightPane : leftPane;
        drawCanvasContain(ctx, pane.renderer?.domElement, 0, 0, outW, outH);
        if (includeLabels) {
          drawBadgeLabel(ctx, target === 'right' ? 'After (変換後)' : 'Before (変換前)', 14, 14);
        }
      }

      this.framesRecorded += 1;
      if (onProgress) {
        const elapsedSec = (performance.now() - this.startMs) / 1000;
        onProgress({
          elapsedSec,
          framesRecorded: this.framesRecorded,
          targetDurationSec: durationSec,
        });
      }
    };

    drawCompositeFrame();

    const stream = canvas.captureStream(outFps);
    this.stream = stream;

    let recorder;
    try {
      recorder = new MediaRecorder(stream, {
        mimeType: mimeChoice.mimeType,
        videoBitsPerSecond: bitsPerSecond,
      });
    } catch {
      recorder = new MediaRecorder(stream, { mimeType: mimeChoice.mimeType });
    }

    this.mediaRecorder = recorder;
    this.recording = true;
    this._activeOptions = {
      target,
      width: outW,
      height: outH,
      fps: outFps,
      mimeType: recorder.mimeType || mimeChoice.mimeType,
      ext: mimeChoice.ext,
      fallbackNote: mimeChoice.fallbackNote,
      modelStem,
      onAutoStopped,
    };

    recorder.ondataavailable = (evt) => {
      if (evt.data && evt.data.size > 0) {
        this.chunks.push(evt.data);
      }
    };

    recorder.onerror = (evt) => {
      const err = evt?.error || new Error('MediaRecorder 実行中にエラーが発生しました。');
      this._cleanupRuntime();
      if (this._stopPromiseReject) {
        const rej = this._stopPromiseReject;
        this._stopPromiseReject = null;
        this._stopPromiseResolve = null;
        rej(err);
      }
    };

    recorder.onstop = () => {
      const opts = this._activeOptions || {};
      const elapsedSec = Math.max(0.05, (performance.now() - this.startMs) / 1000);
      const actualMime = opts.mimeType || 'video/webm';
      const ext = actualMime.startsWith('video/mp4') ? '.mp4' : (opts.ext || '.webm');
      const blob = new Blob(this.chunks, { type: actualMime });
      const stem = sanitizeFileStem(opts.modelStem);
      const fileName = `${stem}_${opts.target || 'view'}_${opts.width || outW}x${opts.height || outH}_${makeTimestampTag()}${ext}`;

      const result = {
        blob,
        mimeType: actualMime,
        ext,
        width: opts.width || outW,
        height: opts.height || outH,
        fps: opts.fps || outFps,
        durationSec: elapsedSec,
        framesRecorded: this.framesRecorded,
        byteLength: blob.size,
        fileName,
        fallbackNote: opts.fallbackNote || '',
      };

      this._cleanupRuntime();

      if (this._stopPromiseResolve) {
        const res = this._stopPromiseResolve;
        this._stopPromiseResolve = null;
        this._stopPromiseReject = null;
        res(result);
      } else if (typeof opts.onAutoStopped === 'function') {
        opts.onAutoStopped(result, null);
      }
    };

    this.comparison.setPostRenderHook(drawCompositeFrame);
    recorder.start(250);

    if (durationSec > 0) {
      this.autoStopTimer = setTimeout(() => {
        if (this.recording) {
          this.stop().then((result) => onAutoStopped?.(result, null), (err) => onAutoStopped?.(null, err));
        }
      }, Math.max(500, Math.round(durationSec * 1000)));
    }

    return {
      mimeType: this._activeOptions.mimeType,
      ext: this._activeOptions.ext,
      fallbackNote: this._activeOptions.fallbackNote,
      width: outW,
      height: outH,
      fps: outFps,
    };
  }

  stop() {
    if (!this.recording || !this.mediaRecorder) {
      return Promise.resolve(null);
    }
    return new Promise((resolve, reject) => {
      this._stopPromiseResolve = resolve;
      this._stopPromiseReject = reject;
      try {
        if (this.mediaRecorder.state !== 'inactive') {
          this.mediaRecorder.stop();
        } else {
          this._cleanupRuntime();
          resolve(null);
        }
      } catch (err) {
        this._cleanupRuntime();
        reject(err);
      }
    });
  }

  _cleanupRuntime() {
    this.recording = false;
    if (this.autoStopTimer) {
      clearTimeout(this.autoStopTimer);
      this.autoStopTimer = null;
    }
    if (this.comparison) {
      this.comparison.setPostRenderHook(null);
    }
    if (this.stream) {
      for (const track of this.stream.getTracks()) {
        try {
          track.stop();
        } catch {
          // Ignore
        }
      }
      this.stream = null;
    }
    if (this._savedHelperState && this.comparison) {
      const st = this._savedHelperState;
      const leftPane = this.comparison.leftPane;
      const rightPane = this.comparison.rightPane;
      if (st.hideHelpers) {
        leftPane.setHelpersVisible(st.leftHelpers);
        rightPane.setHelpersVisible(st.rightHelpers);
      }
      leftPane.setDiagnosticsHudHiddenForCapture(false);
      rightPane.setDiagnosticsHudHiddenForCapture(false);
      if (st.hideSpringBoneOverlay) {
        leftPane.setSpringBoneOverlayVisibleForCapture(true);
        rightPane.setSpringBoneOverlayVisibleForCapture(true);
      }
      this._savedHelperState = null;
    }
    this.mediaRecorder = null;
    this.recordCanvas = null;
    this.recordCtx = null;
  }
}
