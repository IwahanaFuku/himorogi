/**
 * Himorogi Web Viewer — Single 3D Viewport Pane (Before or After).
 *
 * Manages:
 *  - Dedicated WebGPURenderer (with optional forceWebGL fallback)
 *  - Dedicated Scene, Camera, OrbitControls, and LightingRigManager (VRM vs PMX)
 *  - Strict Display-Complete state machine ('idle' | 'loading' | 'ready' | 'error'):
 *      Never displays "表示完了 / OK" until ALL resources including textures
 *      have arrived (LoadingManager completion) and at least one frame renders.
 *  - Prominent UI banners for loading state and PMX SDEF interim approximation.
 */

import * as THREE from 'three';
import { WebGPURenderer } from 'three/webgpu';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { LightingRigManager } from './lighting-presets.js';
import { VrmViewerSession } from './vrm-viewer.js';
import { MmdViewerSession } from './mmd-viewer.js';

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

export class ViewportPane {
  constructor({ paneId, title, hostEl, overlayEl, stateBadgeEl, sdefBannerEl, loadingBannerEl, diagnosticsHudEl = null, forceWebGL = false }) {
    this.paneId = paneId;
    this.title = title;
    this.hostEl = hostEl;
    this.overlayEl = overlayEl;
    this.stateBadgeEl = stateBadgeEl;
    this.sdefBannerEl = sdefBannerEl;
    this.loadingBannerEl = loadingBannerEl;
    this.diagnosticsHudEl = diagnosticsHudEl;
    this.forceWebGL = forceWebGL;

    this.scene = null;
    this.camera = null;
    this.renderer = null;
    this.controls = null;
    this.lighting = null;
    this.gridHelper = null;
    this.axesHelper = null;
    this.resizeObserver = null;
    this._diagHudVisible = false;
    this._diagHudHiddenForCapture = false;

    this.session = null;
    this.sessionInfo = null;
    this.displayState = 'idle'; // 'idle' | 'loading' | 'ready' | 'error'
    this.loadToken = 0;
    this.backendLabel = 'initializing...';
    this.lastOverlayUpdateMs = 0;
    this.onCameraChange = null;
    this.onSpringBonePick = null;
    this._raycaster = new THREE.Raycaster();
    this._pointerNdc = new THREE.Vector2();
    this._pointerDownPos = null;
  }

  async init() {
    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(0x131722);

    const width = Math.max(this.hostEl.clientWidth, 240);
    const height = Math.max(this.hostEl.clientHeight, 240);
    this.camera = new THREE.PerspectiveCamera(32, width / height, 0.05, 100);
    this.camera.position.set(0, 1.25, 2.8);

    this.renderer = new WebGPURenderer({ antialias: true, alpha: true, forceWebGL: this.forceWebGL });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(width, height, false);
    this.hostEl.appendChild(this.renderer.domElement);

    await this.renderer.init();

    const backend = this.renderer.backend;
    this.backendLabel = backend?.isWebGPUBackend
      ? 'WebGPURenderer (WebGPU)'
      : backend?.isWebGLBackend
        ? 'WebGPURenderer (WebGL2 fallback)'
        : 'WebGPURenderer (unknown)';

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.08;
    this.controls.target.set(0, 1.0, 0);
    this.controls.update();

    this.controls.addEventListener('change', () => {
      if (this.onCameraChange) {
        this.onCameraChange(this);
      }
    });

    // Phase 4: Viewport click picking for SpringBone chains (ignores camera orbit drags)
    const domEl = this.renderer.domElement;
    domEl.addEventListener('pointerdown', (evt) => {
      if (evt.button !== 0) return;
      this._pointerDownPos = { x: evt.clientX, y: evt.clientY };
    });
    domEl.addEventListener('pointerup', (evt) => {
      if (evt.button !== 0 || !this._pointerDownPos) return;
      const dx = evt.clientX - this._pointerDownPos.x;
      const dy = evt.clientY - this._pointerDownPos.y;
      this._pointerDownPos = null;
      if (Math.hypot(dx, dy) > 6) return;
      if (!this.onSpringBonePick || !this.session || typeof this.session.pickSpringBoneChain !== 'function') {
        return;
      }
      const rect = domEl.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      this._pointerNdc.x = ((evt.clientX - rect.left) / rect.width) * 2 - 1;
      this._pointerNdc.y = -((evt.clientY - rect.top) / rect.height) * 2 + 1;
      this._raycaster.setFromCamera(this._pointerNdc, this.camera);
      const hit = this.session.pickSpringBoneChain(this._raycaster);
      if (hit) {
        this.onSpringBonePick(hit, this.paneId);
      }
    });

    // Separate per-material-system light rig manager (PBR / MToon / MMD)
    this.lighting = new LightingRigManager(this.scene);
    this.lighting.initEnvironment(this.renderer);

    const grid = new THREE.GridHelper(6, 12, 0x3b455e, 0x232a3b);
    this.gridHelper = grid;
    this.scene.add(grid);

    const axes = new THREE.AxesHelper(0.32);
    axes.position.set(-1.15, 0.002, -1.15);
    this.axesHelper = axes;
    this.scene.add(axes);

    this.resizeObserver = new ResizeObserver(() => this.handleResize());
    this.resizeObserver.observe(this.hostEl);

    this._setDisplayState('idle', '待機中');
    this.updateOverlay(true);
    return this.backendLabel;
  }

  handleResize() {
    if (!this.renderer || !this.camera) return;
    const w = Math.max(this.hostEl.clientWidth, 1);
    const h = Math.max(this.hostEl.clientHeight, 1);
    if (w < 2 || h < 2) return;
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
    this.renderer.setSize(w, h, false);
  }

  _setDisplayState(state, badgeText, loadingDetail = '') {
    this.displayState = state;
    this.hostEl.dataset.displayState = state;

    if (this.stateBadgeEl) {
      this.stateBadgeEl.textContent = badgeText;
      const cls = state === 'ready'
        ? 'badge ok'
        : state === 'loading'
          ? 'badge warn'
          : state === 'error'
            ? 'badge err'
            : 'badge';
      this.stateBadgeEl.className = cls;
    }

    if (this.loadingBannerEl) {
      if (state === 'loading') {
        this.loadingBannerEl.hidden = false;
        this.loadingBannerEl.textContent = loadingDetail || '全リソース（テクスチャ含む）を読み込み中...';
      } else {
        this.loadingBannerEl.hidden = true;
        this.loadingBannerEl.textContent = '';
      }
    }
  }

  _updateSdefBanner(sdefInfo) {
    if (!this.sdefBannerEl) return;
    if (sdefInfo && sdefInfo.converted) {
      this.sdefBannerEl.hidden = false;
      this.sdefBannerEl.innerHTML =
        `<strong>⚠ SDEF 近似表示（中間措置）</strong>: ` +
        `SDEF ${sdefInfo.sdefVertexCount.toLocaleString()} / ${sdefInfo.totalVertexCount.toLocaleString()} 頂点を` +
        `表示用コピーのみ BDEF2 へ近似変換済み（原ファイル未変更・恒久修正待ち）`;
    } else {
      this.sdefBannerEl.hidden = true;
      this.sdefBannerEl.textContent = '';
    }
  }

  clear(idleNote = '待機中') {
    this.loadToken += 1;
    if (this.session) {
      this.scene.remove(this.session.rootGroup);
      this.session.dispose();
      this.session = null;
    }
    this.sessionInfo = null;
    this._updateSdefBanner(null);
    this._setDisplayState('idle', idleNote);
    this.updateOverlay(true);
  }

  setMessageOnly(title, detail, badgeText = '情報表示') {
    this.clear(badgeText);
    this.sessionInfo = { kind: 'info', label: title, detail };
    this._setDisplayState('idle', badgeText);
    this.updateOverlay(true);
  }

  frameToBounds(bounds) {
    if (!bounds || !bounds.size) {
      this.resetCamera();
      return;
    }
    const height = Math.max(bounds.size.y, 0.4);
    const centerY = bounds.center.y;
    const dist = Math.max(height * 1.85, 1.8);
    this.controls.target.set(bounds.center.x, centerY, bounds.center.z);
    this.camera.position.set(bounds.center.x, centerY + height * 0.08, bounds.center.z + dist);
    this.camera.near = Math.max(0.05, dist / 200);
    this.camera.far = Math.max(50, dist * 40);
    this.camera.updateProjectionMatrix();
    this.controls.update();
  }

  resetCamera() {
    this.controls.target.set(0, 1.0, 0);
    this.camera.position.set(0, 1.25, 2.8);
    this.camera.near = 0.05;
    this.camera.far = 100;
    this.camera.updateProjectionMatrix();
    this.controls.update();
  }

  copyCameraFrom(sourcePane) {
    if (!sourcePane || !sourcePane.camera || !sourcePane.controls) return;
    this.camera.position.copy(sourcePane.camera.position);
    this.camera.quaternion.copy(sourcePane.camera.quaternion);
    this.camera.near = sourcePane.camera.near;
    this.camera.far = sourcePane.camera.far;
    this.camera.zoom = sourcePane.camera.zoom;
    this.camera.updateProjectionMatrix();
    this.controls.target.copy(sourcePane.controls.target);
    this.controls.update();
  }

  async loadVrmBytes(bytes, label, { frameCamera = true } = {}) {
    const token = ++this.loadToken;
    this._updateSdefBanner(null);
    this._setDisplayState('loading', '読込中 (VRM)...', `VRM 読み込み中: ${label} ...`);

    const nextSession = new VrmViewerSession();
    try {
      const info = await nextSession.loadFromBytes(bytes, label, (prog) => {
        if (token !== this.loadToken) return;
        const suffix = prog.itemsTotal > 0
          ? ` (${prog.itemsLoaded}/${prog.itemsTotal} リソース)`
          : prog.percent != null
            ? ` (${Math.round(prog.percent)}%)`
            : '';
        this._setDisplayState(
          'loading',
          `読込中${suffix}`,
          `VRM / テクスチャ読み込み中: ${label}${suffix}`
        );
      });

      if (token !== this.loadToken) {
        nextSession.dispose();
        return null;
      }

      if (this.session) {
        this.scene.remove(this.session.rootGroup);
        this.session.dispose();
      }

      this.lighting.setTarget('vrm');
      this.session = nextSession;
      this.sessionInfo = info;
      this.scene.add(nextSession.rootGroup);
      this.lighting.setModelMaterialProfile(
        nextSession.getMaterialSystemProfile(),
        nextSession.vrm?.scene || nextSession.rootGroup
      );

      if (frameCamera) {
        this.frameToBounds(info.bounds);
      }

      this.renderer.render(this.scene, this.camera);
      await new Promise((resolve) => requestAnimationFrame(resolve));
      if (token !== this.loadToken) return null;

      this._setDisplayState('ready', '表示完了 / OK');
      this.updateOverlay(true);
      return info;
    } catch (err) {
      nextSession.dispose();
      if (token === this.loadToken) {
        const msg = err instanceof Error ? err.message : String(err);
        this._setDisplayState('error', '読込エラー');
        this.sessionInfo = { kind: 'error', label, detail: msg };
        this.updateOverlay(true);
      }
      throw err;
    }
  }

  async loadPmxPackage(pkg, { physicsEnabled = false, frameCamera = true } = {}) {
    const token = ++this.loadToken;
    this._updateSdefBanner(null);
    this._setDisplayState(
      'loading',
      '読込中 (PMX)...',
      `PMX および全テクスチャ読み込み中: ${pkg.name} ...`
    );

    const nextSession = new MmdViewerSession();
    try {
      const info = await nextSession.loadFromPackage(pkg, (prog) => {
        if (token !== this.loadToken) return;
        const countStr = prog.itemsTotal > 0
          ? ` (${prog.itemsLoaded}/${prog.itemsTotal} リソース到着)`
          : '';
        const phaseMap = {
          'sdef-preprocess': 'SDEF 検査・表示コピー前処理中',
          'loading-pmx': 'PMX バイナリ解析中',
          'loading-textures': 'テクスチャ到着待ち',
          'mesh-parsed-waiting-textures': 'メッシュ構築完了・テクスチャ到着待ち',
          'waiting-textures': '全テクスチャ到着待ち (LoadingManager)',
          'decoding-textures': 'テクスチャデコード確認中',
          'resources-complete': '全リソース到着完了',
          'texture-error': 'テクスチャ読込一部エラーあり・継続中',
        };
        const phaseLabel = phaseMap[prog.phase] || 'リソース読み込み中';
        this._setDisplayState(
          'loading',
          `読込中${countStr}`,
          `${phaseLabel}: ${pkg.name}${countStr}`
        );
      });

      if (token !== this.loadToken) {
        nextSession.dispose();
        return null;
      }

      if (this.session) {
        this.scene.remove(this.session.rootGroup);
        this.session.dispose();
      }

      this.lighting.setTarget('pmx');
      this.session = nextSession;
      this.sessionInfo = info;
      this.scene.add(nextSession.rootGroup);
      this.lighting.setModelMaterialProfile(nextSession.getMaterialSystemProfile(), null);

      if (physicsEnabled) {
        const physRes = await nextSession.setPhysicsEnabled(true);
        info.physics = physRes.active ? 'ON' : 'OFF';
        info.physicsStatusNote = physRes.note;
      }

      if (frameCamera) {
        this.frameToBounds(info.bounds);
      }

      this.renderer.render(this.scene, this.camera);
      await new Promise((resolve) => requestAnimationFrame(resolve));
      if (token !== this.loadToken) return null;

      this._updateSdefBanner(info.sdefInfo);
      const texFailed = info.resourceStats?.failedUrls?.length || 0;
      const readyLabel = texFailed > 0
        ? `表示完了 (テクスチャ欠損 ${texFailed}件)`
        : '表示完了 / OK';
      this._setDisplayState('ready', readyLabel);
      this.updateOverlay(true);
      return info;
    } catch (err) {
      nextSession.dispose();
      if (token === this.loadToken) {
        const msg = err instanceof Error ? err.message : String(err);
        this._setDisplayState('error', '読込エラー');
        this.sessionInfo = { kind: 'error', label: pkg.name, detail: msg };
        this.updateOverlay(true);
      }
      throw err;
    }
  }

  async attachExternalMotion(motionAsset) {
    if (!this.session || typeof this.session.attachExternalMotion !== 'function') {
      return null;
    }
    const report = await this.session.attachExternalMotion(motionAsset);
    this.updateOverlay(true);
    return report;
  }

  getExpressionInspectInfo() {
    if (!this.session || typeof this.session.getExpressionInspectInfo !== 'function') {
      return null;
    }
    return this.session.getExpressionInspectInfo();
  }

  getSpringBoneRuntimeInspectInfo(presetsConfig = null) {
    if (!this.session || typeof this.session.getSpringBoneRuntimeInspectInfo !== 'function') {
      return null;
    }
    return this.session.getSpringBoneRuntimeInspectInfo(presetsConfig);
  }

  setSpringBoneOverlayState(state) {
    if (!this.session || typeof this.session.setSpringBoneOverlayState !== 'function') {
      return;
    }
    this.session.setSpringBoneOverlayState(state);
  }

  setSpringBoneOverlayVisibleForCapture(visible) {
    if (this.session && typeof this.session.setSpringBoneOverlayVisibleForCapture === 'function') {
      this.session.setSpringBoneOverlayVisibleForCapture(visible);
    }
  }

  setBackgroundConfig(patch) {
    if (!this.lighting) return null;
    const cfg = this.lighting.setBackgroundConfig(patch);
    if (this.hostEl) {
      this.hostEl.classList.toggle('transparent-bg', cfg.mode === 'transparent');
    }
    this.updateOverlay(true);
    return cfg;
  }

  setHelpersVisible({ grid, axes } = {}) {
    if (this.gridHelper && grid !== undefined) this.gridHelper.visible = Boolean(grid);
    if (this.axesHelper && axes !== undefined) this.axesHelper.visible = Boolean(axes);
  }

  getHelpersVisible() {
    return {
      grid: this.gridHelper ? Boolean(this.gridHelper.visible) : true,
      axes: this.axesHelper ? Boolean(this.axesHelper.visible) : true,
    };
  }

  getGeometryStats() {
    if (this.session && typeof this.session.getSceneGeometryStats === 'function') {
      return this.session.getSceneGeometryStats();
    }
    return null;
  }

  setDiagnosticsHudVisible(visible) {
    this._diagHudVisible = Boolean(visible);
    this._syncDiagnosticsHudDom();
  }

  isDiagnosticsHudVisible() {
    return this._diagHudVisible;
  }

  setDiagnosticsHudHiddenForCapture(hidden) {
    this._diagHudHiddenForCapture = Boolean(hidden);
    this._syncDiagnosticsHudDom();
  }

  _syncDiagnosticsHudDom() {
    if (!this.diagnosticsHudEl) return;
    this.diagnosticsHudEl.hidden = !this._diagHudVisible || this._diagHudHiddenForCapture;
  }

  updateDiagnosticsHud(fps, frameMs) {
    if (!this.diagnosticsHudEl || !this._diagHudVisible || this._diagHudHiddenForCapture) return;
    const stats = this.getGeometryStats();
    const fpsText = Number.isFinite(fps) ? `${fps.toFixed(1)} FPS (${frameMs.toFixed(1)} ms)` : '-- FPS';
    if (stats) {
      this.diagnosticsHudEl.textContent =
        `${fpsText} | Tris: ${stats.triangles.toLocaleString()} | Verts: ${stats.vertices.toLocaleString()} | Meshes: ${stats.meshes} | Mats: ${stats.materials}`;
    } else {
      this.diagnosticsHudEl.textContent = `${fpsText} | モデル未読込`;
    }
  }

  /**
   * Synchronously render at exact target resolution (with optional alpha=0 transparent background)
   * and copy into an offscreen 2D canvas before restoring live viewport state.
   */
  captureHighResFrame({ width, height, transparent = true, hideHelpers = true, hideSpringBoneOverlay = true }) {
    if (!this.renderer || !this.scene || !this.camera) return null;
    const outW = Math.max(64, Math.round(Number(width || 1920)));
    const outH = Math.max(64, Math.round(Number(height || 1080)));

    const prevBg = this.scene.background;
    const prevClearColor = new THREE.Color();
    if (typeof this.renderer.getClearColor === 'function') {
      this.renderer.getClearColor(prevClearColor);
    }
    const prevClearAlpha = typeof this.renderer.getClearAlpha === 'function' ? this.renderer.getClearAlpha() : 1;
    const prevPixelRatio = typeof this.renderer.getPixelRatio === 'function' ? this.renderer.getPixelRatio() : 1;
    const prevSize = new THREE.Vector2();
    this.renderer.getSize(prevSize);
    const prevAspect = this.camera.aspect;
    const prevHelpers = this.getHelpersVisible();

    const offscreen = document.createElement('canvas');
    offscreen.width = outW;
    offscreen.height = outH;
    const ctx = offscreen.getContext('2d', { alpha: true });
    if (!ctx) return null;
    ctx.clearRect(0, 0, outW, outH);

    try {
      if (transparent) {
        this.scene.background = null;
        if (typeof this.renderer.setClearColor === 'function') {
          this.renderer.setClearColor(0x000000, 0);
        }
      }
      if (hideHelpers) {
        this.setHelpersVisible({ grid: false, axes: false });
      }
      if (hideSpringBoneOverlay) {
        this.setSpringBoneOverlayVisibleForCapture(false);
      }

      this.renderer.setPixelRatio(1);
      this.renderer.setSize(outW, outH, false);
      this.camera.aspect = outW / outH;
      this.camera.updateProjectionMatrix();
      this.controls.update();
      this.renderer.render(this.scene, this.camera);

      ctx.drawImage(this.renderer.domElement, 0, 0, outW, outH);
      return offscreen;
    } finally {
      this.scene.background = prevBg;
      if (typeof this.renderer.setClearColor === 'function') {
        this.renderer.setClearColor(prevClearColor, prevClearAlpha);
      }
      if (hideHelpers) {
        this.setHelpersVisible(prevHelpers);
      }
      if (hideSpringBoneOverlay) {
        this.setSpringBoneOverlayVisibleForCapture(true);
      }
      this.renderer.setPixelRatio(prevPixelRatio);
      const restoreW = Math.max(1, Math.round(prevSize.x || this.hostEl.clientWidth || 320));
      const restoreH = Math.max(1, Math.round(prevSize.y || this.hostEl.clientHeight || 240));
      this.renderer.setSize(restoreW, restoreH, false);
      this.camera.aspect = prevAspect;
      this.camera.updateProjectionMatrix();
      this.renderer.render(this.scene, this.camera);
    }
  }

  async setPmxPhysicsEnabled(enabled) {
    if (!(this.session instanceof MmdViewerSession)) {
      return null;
    }
    const res = await this.session.setPhysicsEnabled(enabled);
    if (this.sessionInfo) {
      this.sessionInfo.physics = res.active ? 'ON' : 'OFF';
      this.sessionInfo.physicsStatusNote = res.note;
    }
    this.updateOverlay(true);
    return res;
  }

  stepAndRender(dt, syncState, nowMs) {
    if (!this.renderer || !this.scene || !this.camera) return;
    if (this.session) {
      this.session.update(dt, syncState);
    }
    this.controls.update();
    this.renderer.render(this.scene, this.camera);

    if (nowMs - this.lastOverlayUpdateMs > 160) {
      this.lastOverlayUpdateMs = nowMs;
      this.updateOverlay(false);
    }
  }

  updateOverlay(force = false) {
    if (!this.overlayEl) return;
    const lightSpec = this.lighting ? this.lighting.getActiveSpec() : null;
    const lightLine = lightSpec ? `Light: ${lightSpec.label} (${lightSpec.summary})` : '';

    if (this.displayState === 'loading') {
      this.overlayEl.innerHTML =
        `<div><strong>${escapeHtml(this.title)} — 読み込み中</strong></div>` +
        `<div class="mono">LoadingManager 完了待ち（テクスチャ到着後に表示完了になります）</div>`;
      return;
    }

    if (!this.sessionInfo) {
      this.overlayEl.innerHTML =
        `<div><strong>${escapeHtml(this.title)}</strong></div>` +
        `<div class="mono">モデル未読込 | ${escapeHtml(lightLine)}</div>`;
      return;
    }

    if (this.sessionInfo.kind === 'error') {
      this.overlayEl.innerHTML =
        `<div><strong>${escapeHtml(this.title)} — エラー</strong></div>` +
        `<div class="mono">${escapeHtml(this.sessionInfo.detail)}</div>`;
      return;
    }

    if (this.sessionInfo.kind === 'info') {
      this.overlayEl.innerHTML =
        `<div><strong>${escapeHtml(this.sessionInfo.label)}</strong></div>` +
        `<div class="mono">${escapeHtml(this.sessionInfo.detail)}</div>`;
      return;
    }

    if (this.sessionInfo.kind === 'vrm' && this.session instanceof VrmViewerSession) {
      const maxDeg = this.session.lastMaxSpringDeg.toFixed(1);
      const avgDeg = this.session.lastAvgSpringDeg.toFixed(1);
      const info = this.sessionInfo;
      this.overlayEl.innerHTML =
        `<div><strong>VRM ${escapeHtml(info.metaVersion)}</strong>: ${escapeHtml(info.modelName)}</div>` +
        `<div class="mono">SpringBone joints=${info.jointCount} colliders=${info.colliderCount} (max ${maxDeg}°, avg ${avgDeg}°)` +
        ` | Expr=${info.expressionCount} | MToonNode=${info.mtoonNodeCount}/${info.totalMaterials}</div>` +
        `<div class="mono">${escapeHtml(lightLine)} | load=${info.loadMs}ms</div>`;
      return;
    }

    if (this.sessionInfo.kind === 'pmx') {
      const info = this.sessionInfo;
      const sdef = info.sdefInfo;
      const sdefTag = sdef?.converted
        ? `SDEF近似=${sdef.sdefVertexCount}頂点→BDEF2`
        : `SDEF=${sdef?.sdefVertexCount ?? 0}頂点`;
      const resStats = info.resourceStats;
      const texTag = resStats
        ? `res=${resStats.itemsLoaded}/${resStats.itemsTotal} (tex=${resStats.textureCount}, err=${resStats.failedUrls.length})`
        : '';
      this.overlayEl.innerHTML =
        `<div><strong>PMX (three-mmd)</strong>: ${escapeHtml(info.label)}</div>` +
        `<div class="mono">physics=${escapeHtml(info.physics)} | ${escapeHtml(sdefTag)}` +
        ` | v=${info.vertexCount} b=${info.boneCount} mat=${info.materialCount} | ${escapeHtml(texTag)}</div>` +
        `<div class="mono">${escapeHtml(lightLine)} | sharedThree=${info.sharedThreeOk ? 'OK' : 'NG'} | load=${info.loadMs}ms</div>`;
    }
  }
}