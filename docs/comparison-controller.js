/**
 * Himorogi Web Viewer — Dual-Pane Comparison Controller (Before / After).
 *
 * Phase 1 + Phase 3:
 * - Owns Left (Before) and Right (After) ViewportPanes.
 * - Linked Cameras: bidirectional OrbitControls synchronization (toggleable, default ON).
 * - Synchronized Playback: single master requestAnimationFrame clock advances
 *   auto-sway, preset poses, built-in test motions, user VMD/VRMA clips,
 *   manual pose edits, impulses, speed, pause, frame seek, and expressions
 *   in exact lockstep across both panes.
 * - Never blocks during Pyodide Worker execution (exposes live frame counter).
 */

import { ViewportPane } from './viewport-pane.js';
import {
  REFERENCE_FPS,
  PRESET_POSE_MAP,
  TEST_MOTION_MAP,
} from './pose-motion-presets.js';

export class ComparisonController {
  constructor({ leftConfig, rightConfig, forceWebGL = false, approximateSdef = false, onFrameTick = null, onSyncTick = null }) {
    this.leftPane = new ViewportPane({ ...leftConfig, paneId: 'left', forceWebGL, approximateSdef });
    this.rightPane = new ViewportPane({ ...rightConfig, paneId: 'right', forceWebGL, approximateSdef });

    this.cameraLinked = true;
    this.isSyncingCamera = false;
    this.layoutMode = 'split'; // 'split' | 'left' | 'right'

    this.externalMotionAsset = null;
    this.externalMotionReports = { left: null, right: null };
    this.presetMotionCatalog = null;
    this.presetMotionMap = {};

    this.syncState = {
      // Master playback controls
      playing: true,
      playbackSpeed: 1.0,
      loop: true,
      mode: 'sway', // 'sway' | 'pose' | 'motion' | 'preset' | 'clip'

      // Timeline (frame-seekable in motion & clip modes)
      currentTime: 0,
      duration: 3.0,
      fps: REFERENCE_FPS,
      seekVersion: 0,

      // Phase 1 sway / impulse
      swayEnabled: true,
      swayElapsed: 0,
      impulseVelocity: 0,
      impulsePhase: 0,

      // Phase 3 preset pose / test motion / bundled preset motion / manual pose edits
      presetPoseId: 'apose',
      testMotionId: 'arm_circle',
      presetMotionId: '',
      presetMotion: null,
      manualPoseOffsets: {}, // { [boneName]: [degX, degY, degZ] }
      manualHipsY: 0,
      poseVersion: 0,

      // Phase 3 clip label
      clipName: '',
      clipFormat: '',

      // Expressions (Phase 1 quick dropdown + Phase 3 preset & multi-slider)
      expressionName: 'neutral',
      expressionWeight: 1.0,
      expressionWeights: {},
      expressionVersion: 0,
      expressionDirty: false,
    };

    this.frameCount = 0;
    this.lastFrameMs = 0;
    this.lastSyncEmitMs = 0;
    this.rafId = null;
    this.onFrameTick = onFrameTick;
    this.onSyncTick = onSyncTick;
    this.onSpringBonePick = null;
    this.onDiagnosticsTick = null;

    // Phase 5 capture pause, post-render video hook & FPS diagnostics
    this.renderPaused = false;
    this.postRenderHook = null;
    this.diagnosticsEnabled = false;
    this._fpsWindowStartMs = 0;
    this._fpsWindowFrames = 0;
    this.currentFps = 0;
    this.currentFrameMs = 0;
  }

  async init() {
    const leftBackend = await this.leftPane.init();
    const rightBackend = await this.rightPane.init();

    // Wire bidirectional linked camera synchronization
    this.leftPane.onCameraChange = () => {
      if (!this.cameraLinked || this.isSyncingCamera) return;
      this.isSyncingCamera = true;
      try {
        this.rightPane.copyCameraFrom(this.leftPane);
      } finally {
        this.isSyncingCamera = false;
      }
    };

    this.rightPane.onCameraChange = () => {
      if (!this.cameraLinked || this.isSyncingCamera) return;
      this.isSyncingCamera = true;
      try {
        this.leftPane.copyCameraFrom(this.rightPane);
      } finally {
        this.isSyncingCamera = false;
      }
    };

    const forwardPick = (hit, paneId) => {
      if (this.onSpringBonePick) {
        this.onSpringBonePick(hit, paneId);
      }
    };
    this.leftPane.onSpringBonePick = forwardPick;
    this.rightPane.onSpringBonePick = forwardPick;

    this.lastFrameMs = performance.now();
    this._startMasterLoop();

    return { leftBackend, rightBackend };
  }

  _startMasterLoop() {
    this._fpsWindowStartMs = performance.now();
    const tick = (nowMs) => {
      this.rafId = requestAnimationFrame(tick);
      if (this.renderPaused) {
        this.lastFrameMs = nowMs;
        return;
      }
      const dt = Math.min(Math.max((nowMs - this.lastFrameMs) / 1000, 0), 0.05);
      this.lastFrameMs = nowMs;
      this.frameCount += 1;
      this._fpsWindowFrames += 1;

      const s = this.syncState;
      const scaledDt = dt * Math.max(0.05, Number(s.playbackSpeed || 1.0));

      if (s.playing) {
        if (s.mode === 'sway' && s.swayEnabled) {
          s.swayElapsed += scaledDt;
        }
        if (s.mode === 'motion' || s.mode === 'preset' || s.mode === 'clip') {
          const dur = Math.max(Number(s.duration || 1), 1 / REFERENCE_FPS);
          let nextT = s.currentTime + scaledDt;
          if (nextT >= dur) {
            if (s.loop) {
              nextT = nextT % dur;
            } else {
              nextT = dur;
              s.playing = false;
              this._emitSyncTick(true);
            }
          }
          s.currentTime = nextT;
        }
        if (s.impulseVelocity > 0.002) {
          s.impulsePhase += dt * 15.0;
          s.impulseVelocity *= Math.exp(-dt * 2.6);
        } else {
          s.impulseVelocity = 0;
        }
      }

      if (this.layoutMode !== 'right') {
        this.leftPane.stepAndRender(dt, s, nowMs);
      }
      if (this.layoutMode !== 'left') {
        this.rightPane.stepAndRender(dt, s, nowMs);
      }
      s.expressionDirty = false;

      if (this.postRenderHook) {
        try {
          this.postRenderHook(nowMs);
        } catch {
          // Never let capture hook interrupt 3D render loop
        }
      }

      const fpsElapsed = nowMs - this._fpsWindowStartMs;
      if (fpsElapsed >= 350) {
        this.currentFps = (this._fpsWindowFrames * 1000) / fpsElapsed;
        this.currentFrameMs = fpsElapsed / Math.max(1, this._fpsWindowFrames);
        this._fpsWindowStartMs = nowMs;
        this._fpsWindowFrames = 0;
        if (this.diagnosticsEnabled) {
          this.leftPane.updateDiagnosticsHud(this.currentFps, this.currentFrameMs);
          this.rightPane.updateDiagnosticsHud(this.currentFps, this.currentFrameMs);
        }
        if (this.onDiagnosticsTick) {
          this.onDiagnosticsTick(this.getDiagnosticsSnapshot());
        }
      }

      if (this.onFrameTick && this.frameCount % 10 === 0) {
        this.onFrameTick(this.frameCount);
      }
      if (this.onSyncTick && nowMs - this.lastSyncEmitMs > 60) {
        this.lastSyncEmitMs = nowMs;
        this.onSyncTick(this.getPlaybackSnapshot());
      }
    };
    this.rafId = requestAnimationFrame(tick);
  }

  _emitSyncTick(force = false) {
    if (!this.onSyncTick) return;
    if (force) {
      this.lastSyncEmitMs = performance.now();
    }
    this.onSyncTick(this.getPlaybackSnapshot());
  }

  getPlaybackSnapshot() {
    const s = this.syncState;
    const dur = Math.max(Number(s.duration || 0), 0);
    const fps = s.fps || REFERENCE_FPS;
    const totalFrames = Math.max(0, Math.round(dur * fps));
    const currentFrame = Math.min(totalFrames, Math.max(0, Math.round(s.currentTime * fps)));
    return {
      playing: s.playing,
      playbackSpeed: s.playbackSpeed,
      loop: s.loop,
      mode: s.mode,
      currentTime: s.currentTime,
      duration: dur,
      fps,
      currentFrame,
      totalFrames,
      presetPoseId: s.presetPoseId,
      testMotionId: s.testMotionId,
      presetMotionId: s.presetMotionId,
      presetMotionName: s.presetMotion?.name || '',
      presetMotionCategory: s.presetMotion?.category || '',
      clipName: s.clipName,
      clipFormat: s.clipFormat,
      swayEnabled: s.swayEnabled,
    };
  }

  setCameraLinked(linked) {
    this.cameraLinked = Boolean(linked);
    if (this.cameraLinked) {
      this.syncRightCameraToLeft();
    }
  }

  syncRightCameraToLeft() {
    this.isSyncingCamera = true;
    try {
      this.rightPane.copyCameraFrom(this.leftPane);
    } finally {
      this.isSyncingCamera = false;
    }
  }

  setPlaying(playing) {
    this.syncState.playing = Boolean(playing);
    // If restarting from end of a non-looping clip, rewind to 0
    if (
      this.syncState.playing &&
      (this.syncState.mode === 'motion' || this.syncState.mode === 'preset' || this.syncState.mode === 'clip') &&
      !this.syncState.loop &&
      this.syncState.currentTime >= this.syncState.duration - 1e-4
    ) {
      this.syncState.currentTime = 0;
      this.syncState.seekVersion += 1;
    }
    this._emitSyncTick(true);
  }

  setPlaybackSpeed(speed) {
    const clamped = Math.max(0.1, Math.min(2.5, Number(speed) || 1.0));
    this.syncState.playbackSpeed = Math.round(clamped * 100) / 100;
    this._emitSyncTick(true);
  }

  setLoop(loop) {
    this.syncState.loop = Boolean(loop);
    this._emitSyncTick(true);
  }

  setSwayEnabled(enabled) {
    this.syncState.swayEnabled = Boolean(enabled);
    if (this.syncState.swayEnabled && this.syncState.mode !== 'sway') {
      this.setAutoSwayMode();
    } else {
      this._emitSyncTick(true);
    }
  }

  setAutoSwayMode() {
    this.syncState.mode = 'sway';
    this.syncState.poseVersion += 1;
    this._emitSyncTick(true);
  }

  setPresetPose(poseId) {
    const valid = PRESET_POSE_MAP[poseId] ? poseId : 'tpose';
    this.syncState.mode = 'pose';
    this.syncState.presetPoseId = valid;
    this.syncState.currentTime = 0;
    this.syncState.duration = 0;
    this.syncState.poseVersion += 1;
    this.syncState.seekVersion += 1;
    this._emitSyncTick(true);
  }

  setTestMotion(motionId, { autoPlay = true } = {}) {
    const motion = TEST_MOTION_MAP[motionId];
    if (!motion) return;
    this.syncState.mode = 'motion';
    this.syncState.testMotionId = motion.id;
    this.syncState.duration = motion.duration;
    this.syncState.fps = motion.fps || REFERENCE_FPS;
    this.syncState.currentTime = 0;
    this.syncState.poseVersion += 1;
    this.syncState.seekVersion += 1;
    if (autoPlay) {
      this.syncState.playing = true;
    }
    this._emitSyncTick(true);
  }

  setPresetMotionCatalog(catalog) {
    this.presetMotionCatalog = catalog || null;
    this.presetMotionMap = catalog?.presetMap ? { ...catalog.presetMap } : {};
  }

  setPresetMotion(presetId, { autoPlay = true } = {}) {
    const preset = this.presetMotionMap[presetId];
    if (!preset) return false;
    this.syncState.mode = 'preset';
    this.syncState.presetMotionId = preset.id;
    this.syncState.presetMotion = preset;
    this.syncState.duration = Math.max(Number(preset.duration || 1), 1 / REFERENCE_FPS);
    this.syncState.fps = preset.fps || REFERENCE_FPS;
    this.syncState.loop = preset.loop !== false;
    this.syncState.currentTime = 0;
    this.syncState.poseVersion += 1;
    this.syncState.seekVersion += 1;
    if (autoPlay) {
      this.syncState.playing = true;
    }
    this._emitSyncTick(true);
    return true;
  }

  async attachExternalMotion(motionAsset, { autoPlay = true } = {}) {
    this.externalMotionAsset = motionAsset || null;
    if (!motionAsset) {
      await Promise.all([
        this.leftPane.attachExternalMotion(null),
        this.rightPane.attachExternalMotion(null),
      ]);
      this.externalMotionReports = { left: null, right: null };
      this.syncState.clipName = '';
      this.syncState.clipFormat = '';
      if (this.syncState.mode === 'clip') {
        this.syncState.mode = 'sway';
        this.syncState.poseVersion += 1;
      }
      this._emitSyncTick(true);
      return this.externalMotionReports;
    }

    const [leftRep, rightRep] = await Promise.all([
      this.leftPane.attachExternalMotion(motionAsset),
      this.rightPane.attachExternalMotion(motionAsset),
    ]);
    this.externalMotionReports = { left: leftRep, right: rightRep };
    this.syncState.mode = 'clip';
    this.syncState.clipName = motionAsset.name || '';
    this.syncState.clipFormat = String(motionAsset.format || '').toUpperCase();
    this.syncState.duration = Math.max(Number(motionAsset.duration || 1), 1 / REFERENCE_FPS);
    this.syncState.fps = motionAsset.fps || REFERENCE_FPS;
    this.syncState.currentTime = 0;
    this.syncState.poseVersion += 1;
    this.syncState.seekVersion += 1;
    if (autoPlay) {
      this.syncState.playing = true;
    }
    this._emitSyncTick(true);
    return this.externalMotionReports;
  }

  /**
   * Re-bind the currently loaded external VMD/VRMA motion to a newly loaded pane
   * (e.g. Right pane after conversion, or Left pane after loading another model).
   */
  async syncExternalMotionToPane(paneSide) {
    if (!this.externalMotionAsset) return null;
    const pane = paneSide === 'right' ? this.rightPane : this.leftPane;
    const rep = await pane.attachExternalMotion(this.externalMotionAsset);
    this.externalMotionReports[paneSide] = rep;
    this.syncState.seekVersion += 1;
    this.syncState.poseVersion += 1;
    this._emitSyncTick(true);
    return rep;
  }

  seekToTime(timeSec) {
    const dur = Math.max(Number(this.syncState.duration || 0), 0);
    const clamped = dur > 0 ? Math.max(0, Math.min(dur, Number(timeSec) || 0)) : 0;
    this.syncState.currentTime = clamped;
    this.syncState.seekVersion += 1;
    this._emitSyncTick(true);
  }

  seekToFrame(frameIndex) {
    const fps = this.syncState.fps || REFERENCE_FPS;
    this.seekToTime(Number(frameIndex || 0) / fps);
  }

  stepFrames(deltaFrames) {
    const fps = this.syncState.fps || REFERENCE_FPS;
    const dur = Math.max(Number(this.syncState.duration || 0), 0);
    if (dur <= 0) return;
    const totalFrames = Math.max(1, Math.round(dur * fps));
    const curFrame = Math.round(this.syncState.currentTime * fps);
    let nextFrame = curFrame + Number(deltaFrames || 0);
    if (this.syncState.loop) {
      nextFrame = ((nextFrame % (totalFrames + 1)) + (totalFrames + 1)) % (totalFrames + 1);
    } else {
      nextFrame = Math.max(0, Math.min(totalFrames, nextFrame));
    }
    this.syncState.playing = false;
    this.seekToFrame(nextFrame);
  }

  setManualBoneOffset(boneName, degArray) {
    if (!boneName) return;
    const clean = [
      Number(degArray?.[0] || 0),
      Number(degArray?.[1] || 0),
      Number(degArray?.[2] || 0),
    ];
    if (clean[0] === 0 && clean[1] === 0 && clean[2] === 0) {
      delete this.syncState.manualPoseOffsets[boneName];
    } else {
      this.syncState.manualPoseOffsets[boneName] = clean;
    }
    this.syncState.poseVersion += 1;
    this._emitSyncTick(true);
  }

  setManualHipsY(meters) {
    this.syncState.manualHipsY = Math.max(-0.8, Math.min(0.6, Number(meters) || 0));
    this.syncState.poseVersion += 1;
    this._emitSyncTick(true);
  }

  resetManualPoseEdits() {
    this.syncState.manualPoseOffsets = {};
    this.syncState.manualHipsY = 0;
    this.syncState.poseVersion += 1;
    this._emitSyncTick(true);
  }

  triggerImpulse() {
    this.syncState.impulseVelocity = 1.0;
    this.syncState.impulsePhase = 0;
  }

  resetPlaybackPhase() {
    this.syncState.swayElapsed = 0;
    this.syncState.impulseVelocity = 0;
    this.syncState.impulsePhase = 0;
    this.syncState.currentTime = 0;
    this.syncState.seekVersion += 1;
    this._emitSyncTick(true);
  }

  setExpressionPreview(name, weight = 1.0) {
    const cleanName = name || 'neutral';
    const w = Math.max(0, Math.min(1, Number(weight ?? 1.0)));
    this.syncState.expressionName = cleanName;
    this.syncState.expressionWeight = w;
    this.syncState.expressionWeights =
      cleanName === 'neutral' || w <= 0 ? {} : { [cleanName]: w };
    this.syncState.expressionVersion += 1;
    this.syncState.expressionDirty = true;
  }

  setExpressionWeightsMap(weightsMap) {
    const clean = {};
    let dominantName = 'neutral';
    let dominantWeight = 0;
    for (const [k, v] of Object.entries(weightsMap || {})) {
      if (!k || k === 'neutral') continue;
      const w = Math.max(0, Math.min(1, Number(v || 0)));
      if (w > 1e-4) {
        clean[k] = w;
        if (w > dominantWeight) {
          dominantWeight = w;
          dominantName = k;
        }
      }
    }
    this.syncState.expressionWeights = clean;
    this.syncState.expressionName = dominantName;
    this.syncState.expressionWeight = dominantName === 'neutral' ? 1.0 : dominantWeight;
    this.syncState.expressionVersion += 1;
    this.syncState.expressionDirty = true;
  }

  resetCameras() {
    this.isSyncingCamera = true;
    try {
      const bounds = this.leftPane.sessionInfo?.bounds || this.rightPane.sessionInfo?.bounds;
      if (bounds) {
        this.leftPane.frameToBounds(bounds);
        this.rightPane.copyCameraFrom(this.leftPane);
      } else {
        this.leftPane.resetCamera();
        this.rightPane.resetCamera();
      }
    } finally {
      this.isSyncingCamera = false;
    }
  }

  setSpringBonePickHandler(fn) {
    this.onSpringBonePick = typeof fn === 'function' ? fn : null;
  }

  applySpringBoneOverlay(state, target = 'both') {
    if (target === 'left' || target === 'both') {
      this.leftPane.setSpringBoneOverlayState(state);
    }
    if (target === 'right' || target === 'both') {
      this.rightPane.setSpringBoneOverlayState(state);
    }
  }

  setLayoutMode(mode) {
    this.layoutMode = mode;
    requestAnimationFrame(() => {
      this.leftPane.handleResize();
      this.rightPane.handleResize();
    });
  }

  setRenderPaused(paused) {
    this.renderPaused = Boolean(paused);
  }

  setPostRenderHook(fn) {
    this.postRenderHook = typeof fn === 'function' ? fn : null;
  }

  setDiagnosticsEnabled(enabled) {
    this.diagnosticsEnabled = Boolean(enabled);
    this.leftPane.setDiagnosticsHudVisible(this.diagnosticsEnabled);
    this.rightPane.setDiagnosticsHudVisible(this.diagnosticsEnabled);
    if (this.diagnosticsEnabled) {
      this.leftPane.updateDiagnosticsHud(this.currentFps, this.currentFrameMs);
      this.rightPane.updateDiagnosticsHud(this.currentFps, this.currentFrameMs);
    }
  }

  getDiagnosticsSnapshot() {
    return {
      fps: this.currentFps,
      frameMs: this.currentFrameMs,
      frameCount: this.frameCount,
      left: this.leftPane.getGeometryStats(),
      right: this.rightPane.getGeometryStats(),
    };
  }

  _targetPanes(target = 'both') {
    if (target === 'left') return [this.leftPane];
    if (target === 'right') return [this.rightPane];
    return [this.leftPane, this.rightPane];
  }

  applyBackgroundConfig(patch, target = 'both') {
    let last = null;
    for (const pane of this._targetPanes(target)) {
      last = pane.setBackgroundConfig(patch);
    }
    return last;
  }

  setHelpersVisible(opts, target = 'both') {
    for (const pane of this._targetPanes(target)) {
      pane.setHelpersVisible(opts);
    }
  }

  setLightingRigMode(mode, target = 'both') {
    for (const pane of this._targetPanes(target)) {
      if (pane.lighting) {
        pane.lighting.setRigMode(mode);
        pane.updateOverlay(true);
      }
    }
  }

  updateLightingConfig(system, patch, target = 'both') {
    for (const pane of this._targetPanes(target)) {
      if (pane.lighting) {
        pane.lighting.updateSystemConfig(system, patch);
        pane.updateOverlay(true);
      }
    }
  }

  applyLightingPreset(system, presetId, target = 'both') {
    for (const pane of this._targetPanes(target)) {
      if (pane.lighting) {
        pane.lighting.applyPreset(system, presetId);
        pane.updateOverlay(true);
      }
    }
  }

  resetLightingSystem(system, target = 'both') {
    for (const pane of this._targetPanes(target)) {
      if (pane.lighting) {
        pane.lighting.resetSystem(system);
        pane.updateOverlay(true);
      }
    }
  }
}