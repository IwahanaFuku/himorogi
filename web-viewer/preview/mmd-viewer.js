/**
 * Himorogi Web Viewer — PMX Viewer Session (three-mmd 0.1.4 with the SDEF fix, isolated).
 *
 * The loader and the motion/physics helper both come from vendor/three-mmd-305c918-1
 * (import map in index.html); they must always be the same build.
 *
 * Mandatory Phase 1 requirements preserved verbatim:
 *   1. Display-complete judgement: NEVER resolves ready until THREE.LoadingManager
 *      onLoad completes (all textures including large PNGs arrived & decoded).
 *      NEVER forces unarrived materials opaque.
 *   2. PMX SDEF is drawn as SDEF. The older SDEF -> BDEF2 approximation stays as a
 *      fallback on a DISPLAY-ONLY COPY (never modifies the original file). It is used
 *      for ?sdef=approx, when the loaded three-mmd build lacks the fix, or when the
 *      first draw fails on the device (viewport-pane.js). The UI says when it is used.
 *   3. PMX physics OFF by default + toggleable with explicit warning (MMDPhysics /
 *      Ammo.js is not fetched or imported while OFF).
 *
 * Phase 3 extensions:
 *   - Preset poses, built-in test motions, and manual pose editing (no saving)
 *     applied relative to captured rest bone poses via MMD Japanese bone names.
 *   - User VMD playback (native PMX bones + morph targets) and best-effort VRMA
 *     humanoid playback via THREE.AnimationMixer synchronized by PlaybackSyncState.
 *   - Morph/expression preset preview + manual slider adjustment (even while paused).
 */

import * as THREE from 'three';
import { preprocessPmxSdefToBdef2 } from './pmx-sdef-preprocess.js';
import {
  EXPRESSION_PRESET_CATALOG,
  VRM_TO_MMD_BONE_CANDIDATES,
  evaluateComposedPose,
  hasAnyManualPoseEdits,
} from './pose-motion-presets.js';
import { bindMotionToPmx } from './motion-loader.js';

const MMD_TO_METER_SCALE = 0.08;
// three は 0.185.0 から ammo.wasm を同梱しなくなったので、同梱されている最後の版に固定する。
const AMMO_WASM_JS_URL = 'https://cdn.jsdelivr.net/npm/three@0.184.0/examples/jsm/libs/ammo.wasm.js';
const PHYSICS_ROOT_EASE_RATE = 10; // 1/s
const DEG2RAD = Math.PI / 180;
const _tmpEuler = new THREE.Euler(0, 0, 0, 'XYZ');
const _tmpQuat = new THREE.Quaternion();

let cachedMmdLoaderPromise = null;
let cachedMmdHelperPromise = null;
let cachedAmmoReadyPromise = null;

async function loadMmdLoaderModule() {
  if (!cachedMmdLoaderPromise) {
    cachedMmdLoaderPromise = import('@takahirox/three-mmd/loaders/MMDLoader.js');
  }
  return cachedMmdLoaderPromise;
}

/**
 * The original 0.1.4 tears SDEF models apart in this viewer (see vendor/). A page
 * cached from before the fix can still map to it, so look at the build itself.
 */
async function hasFixedSdefBuild() {
  try {
    const mod = await import('@takahirox/three-mmd/skinning/MMDSdef.js');
    return typeof mod.resolveBoneMatrices === 'function';
  } catch {
    return false;
  }
}

async function loadMmdHelperAndAmmo() {
  if (!cachedMmdHelperPromise) {
    cachedMmdHelperPromise = import('@takahirox/three-mmd/animation/MMDAnimationHelper.js');
  }
  if (!cachedAmmoReadyPromise) {
    cachedAmmoReadyPromise = (async () => {
      if (typeof globalThis.Ammo === 'function') {
        const inst = await globalThis.Ammo();
        globalThis.Ammo = inst;
        return inst;
      }
      if (typeof globalThis.Ammo === 'object' && globalThis.Ammo !== null) {
        return globalThis.Ammo;
      }
      // Dynamically inject ammo.wasm.js only when user explicitly turns PMX physics ON
      await new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = AMMO_WASM_JS_URL;
        script.async = true;
        script.onload = () => resolve();
        script.onerror = () => reject(new Error('Ammo.js (ammo.wasm.js) の読み込みに失敗しました。'));
        document.head.appendChild(script);
      });
      if (typeof globalThis.Ammo === 'function') {
        const inst = await globalThis.Ammo();
        globalThis.Ammo = inst;
        return inst;
      }
      if (typeof globalThis.Ammo === 'object' && globalThis.Ammo !== null) {
        return globalThis.Ammo;
      }
      throw new Error('Ammo.js の初期化に失敗しました。');
    })();
  }
  const [helperMod, ammoInst] = await Promise.all([cachedMmdHelperPromise, cachedAmmoReadyPromise]);
  return { MMDAnimationHelper: helperMod.MMDAnimationHelper, ammo: ammoInst };
}

function normalizeRelPath(path) {
  return String(path || '')
    .replace(/\\/g, '/')
    .replace(/^\.\//, '')
    .replace(/^\/+/, '')
    .toLowerCase();
}

async function waitForTextureImagesDecoded(mesh) {
  const materials = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
  const seen = new Set();
  const waits = [];

  for (const m of materials) {
    if (!m) continue;
    for (const key of Object.keys(m)) {
      const val = m[key];
      if (!val || typeof val !== 'object' || !val.isTexture || seen.has(val)) continue;
      seen.add(val);
      const img = val.image;
      if (!img) continue;

      if (typeof HTMLImageElement !== 'undefined' && img instanceof HTMLImageElement) {
        if (!img.complete) {
          waits.push(
            new Promise((resolve) => {
              const done = () => resolve();
              img.addEventListener('load', done, { once: true });
              img.addEventListener('error', done, { once: true });
            })
          );
        } else if (typeof img.decode === 'function') {
          waits.push(img.decode().catch(() => {}));
        }
      }
    }
  }

  if (waits.length > 0) {
    await Promise.all(waits);
  }
  return seen.size;
}

export class MmdViewerSession {
  /**
   * @param {{ sdefFallbackReason?: null | 'requested' | 'draw-failed' }} [options]
   *   When set, SDEF is approximated with BDEF2 instead of being drawn as it is.
   */
  constructor({ sdefFallbackReason = null } = {}) {
    this.sdefFallbackReason = sdefFallbackReason;
    this.kind = 'pmx';
    this.mesh = null;
    this.rootGroup = new THREE.Group();
    this.rootGroup.name = 'HimorogiMmdWrapper';
    this.blobUrls = [];
    this.physicsEnabled = false;
    this.physicsActive = false;
    this.physicsStatusNote = 'OFF（既定）';
    this.helper = null;
    this.physicsResetPending = false;
    this.physicsRoot = { position: new THREE.Vector3(), quaternion: new THREE.Quaternion() };
    this.lastClipTime = 0;
    this.sdefInfo = null;

    // Phase 3 skeleton/morph & clip playback state
    this.restBoneStates = new Map();
    this.boneByName = new Map();
    this.presetToMorphIndex = new Map();
    this.mixer = null;
    this.activeAction = null;
    this.boundMotion = null;
    this.hasManualPoseApplied = false;
    this.lastSeekVersion = -1;
    this.lastPoseVersion = -1;
    this.lastExpressionVersion = -1;
    this.lastMode = null;

    // Phase 5 material profile & geometry diagnostics
    this.materialProfile = null;
    this.geometryStats = null;
  }

  /**
   * Load a PMX IntakePackage (either CDN with resourceBaseUrl, or local folder/ZIP/single).
   *
   * Works on a display-only copy (SDEF kept, or BDEF2 in the fallback) and waits strictly until
   * THREE.LoadingManager onLoad fires (all textures arrived) before resolving.
   */
  async loadFromPackage(pkg, onLoadingProgress) {
    const t0 = performance.now();
    const pmxEntry = pkg.primaryFile;
    if (!pmxEntry || !pmxEntry.bytes) {
      throw new Error('PMX ファイルのバイトデータが見つかりません。');
    }

    // 1. DISPLAY-ONLY COPY (original bytes untouched!): SDEF as it is, or BDEF2 in the fallback
    if (onLoadingProgress) {
      onLoadingProgress({ phase: 'sdef-preprocess', itemsLoaded: 0, itemsTotal: 0, percent: 0 });
    }
    const fallbackReason =
      this.sdefFallbackReason || ((await hasFixedSdefBuild()) ? null : 'old-build');
    const sdefResult = preprocessPmxSdefToBdef2(pmxEntry.bytes, { convert: fallbackReason !== null });
    this.sdefInfo = {
      isPmx: sdefResult.isPmx,
      version: sdefResult.version,
      converted: sdefResult.converted,
      fallbackReason: sdefResult.converted ? fallbackReason : null,
      sdefVertexCount: sdefResult.sdefVertexCount,
      totalVertexCount: sdefResult.totalVertexCount,
      deformCounts: sdefResult.deformCounts,
      bytesRemoved: sdefResult.bytesRemoved,
      note: sdefResult.note,
    };

    const pmxDisplayBlob = new Blob([sdefResult.bytes], { type: 'application/octet-stream' });
    const pmxDisplayBlobUrl = URL.createObjectURL(pmxDisplayBlob);
    this.blobUrls.push(pmxDisplayBlobUrl);

    // 2. Configure LoadingManager to track EVERY resource (PMX + every texture)
    const manager = new THREE.LoadingManager();
    let itemsLoaded = 0;
    let itemsTotal = 0;
    const failedUrls = [];
    let managerCompleted = false;

    let resolveManagerComplete;
    const managerCompletePromise = new Promise((resolve) => {
      resolveManagerComplete = resolve;
    });

    const emitProgress = (phase, percent = null, currentUrl = '') => {
      if (onLoadingProgress) {
        onLoadingProgress({
          phase,
          itemsLoaded,
          itemsTotal,
          percent,
          currentUrl,
          failedCount: failedUrls.length,
        });
      }
    };

    manager.onStart = (url, loaded, total) => {
      itemsLoaded = loaded;
      itemsTotal = total;
      emitProgress('loading-textures', total > 0 ? (loaded / total) * 100 : null, url);
    };
    manager.onProgress = (url, loaded, total) => {
      itemsLoaded = loaded;
      itemsTotal = total;
      emitProgress('loading-textures', total > 0 ? (loaded / total) * 100 : null, url);
    };
    manager.onError = (url) => {
      failedUrls.push(url);
      emitProgress('texture-error', itemsTotal > 0 ? (itemsLoaded / itemsTotal) * 100 : null, url);
    };
    manager.onLoad = () => {
      managerCompleted = true;
      emitProgress('resources-complete', 100, '');
      resolveManagerComplete();
    };

    // 3. Configure texture URL resolution (local folder/ZIP entries vs CDN resourceBaseUrl)
    const isRemoteSample = Boolean(pkg.resourceBaseUrl);
    if (!isRemoteSample) {
      const urlByRel = new Map();
      const urlByBase = new Map();
      const pmxPathNorm = String(pmxEntry.path || pmxEntry.name).replace(/\\/g, '/');
      const pmxDir = pmxPathNorm.includes('/')
        ? pmxPathNorm.replace(/[^/]+$/, '')
        : '';

      for (const entry of pkg.files || []) {
        if (entry === pmxEntry) continue;
        const blobUrl = URL.createObjectURL(new Blob([entry.bytes]));
        this.blobUrls.push(blobUrl);
        const rawRel = String(entry.path || entry.name).replace(/\\/g, '/');
        const strippedRel = pmxDir && rawRel.startsWith(pmxDir)
          ? rawRel.slice(pmxDir.length)
          : rawRel;
        urlByRel.set(normalizeRelPath(strippedRel), blobUrl);
        urlByRel.set(normalizeRelPath(rawRel), blobUrl);
        urlByBase.set(normalizeRelPath(entry.name), blobUrl);
      }

      const knownBlobUrls = new Set(this.blobUrls);
      manager.setURLModifier((requestedUrl) => {
        if (knownBlobUrls.has(requestedUrl) || requestedUrl.startsWith('data:')) {
          return requestedUrl;
        }
        const stripped = requestedUrl
          .replace(/^blob:https?:\/\/[^/]+\//i, '')
          .replace(/^local-pmx:\/\//, '');
        let decoded = stripped;
        try {
          decoded = decodeURIComponent(stripped);
        } catch {
          decoded = stripped;
        }
        const cleaned = normalizeRelPath(decoded);
        if (urlByRel.has(cleaned)) return urlByRel.get(cleaned);
        const base = cleaned.split('/').pop();
        if (base && urlByBase.has(base)) return urlByBase.get(base);
        return requestedUrl;
      });
    }

    // 4. Load via isolated MMDLoader(manager)
    const { MMDLoader } = await loadMmdLoaderModule();
    const loader = new MMDLoader(manager);
    if (isRemoteSample) {
      loader.setCrossOrigin('anonymous');
      loader.setResourcePath(pkg.resourceBaseUrl);
    } else {
      loader.setResourcePath('');
    }

    const meshPromise = new Promise((resolve, reject) => {
      loader.load(
        pmxDisplayBlobUrl,
        (loadedMesh) => {
          emitProgress('mesh-parsed-waiting-textures', itemsTotal > 0 ? (itemsLoaded / itemsTotal) * 100 : 50);
          resolve(loadedMesh);
        },
        (evt) => {
          if (evt.total > 0) {
            emitProgress('loading-pmx', (evt.loaded / evt.total) * 100);
          }
        },
        (err) => reject(err instanceof Error ? err : new Error(String(err)))
      );
    });

    const mesh = await meshPromise;

    // MANDATORY display-complete gate: wait until LoadingManager.onLoad fires
    if (!managerCompleted) {
      emitProgress('waiting-textures', itemsTotal > 0 ? (itemsLoaded / itemsTotal) * 100 : null);
      await managerCompletePromise;
    }

    emitProgress('decoding-textures', 99);
    const textureCount = await waitForTextureImagesDecoded(mesh);

    // Note: Do NOT modify material.transparent or material.opacity (SPEC.md prohibits opaque workarounds).
    return this._attachMesh(mesh, pkg.name || pmxEntry.name, performance.now() - t0, {
      itemsLoaded,
      itemsTotal,
      failedUrls,
      textureCount,
      loadingManagerCompleted: managerCompleted,
    });
  }

  _attachMesh(mesh, label, loadMs, resourceStats) {
    mesh.frustumCulled = false;
    this.mesh = mesh;
    this.rootGroup.scale.setScalar(MMD_TO_METER_SCALE);
    this.rootGroup.position.set(0, 0, 0);
    this.rootGroup.rotation.set(0, 0, 0);
    this.rootGroup.add(mesh);
    this.rootGroup.updateMatrixWorld(true);

    // Capture rest bone transforms & lookup map for Phase 3 poses/motions
    this.restBoneStates.clear();
    this.boneByName.clear();
    const bones = mesh.skeleton?.bones || [];
    for (const bone of bones) {
      if (!bone) continue;
      this.restBoneStates.set(bone, {
        position: bone.position.clone(),
        quaternion: bone.quaternion.clone(),
      });
      if (bone.name && !this.boneByName.has(bone.name)) {
        this.boneByName.set(bone.name, bone);
      }
    }

    // Map VRM preset names -> PMX morph indices where aliases match
    this.presetToMorphIndex.clear();
    const morphDict = mesh.morphTargetDictionary || {};
    for (const item of EXPRESSION_PRESET_CATALOG) {
      for (const alias of item.mmdAliases || []) {
        if (alias in morphDict) {
          this.presetToMorphIndex.set(item.name, { index: morphDict[alias], morphName: alias });
          break;
        }
      }
    }

    const materials = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
    const materialTypes = [
      ...new Set(materials.filter(Boolean).map((m) => m.type || m.constructor?.name || 'Material')),
    ];
    const boneCount = bones.length;
    const vertexCount = mesh.geometry?.attributes?.position?.count ?? 0;
    const triangleCount = mesh.geometry?.index
      ? Math.floor(mesh.geometry.index.count / 3)
      : Math.floor(vertexCount / 3);
    const morphNames = Object.keys(morphDict);
    this.materialProfile = {
      mtoonCount: 0,
      pbrCount: 0,
      mmdCount: materials.filter(Boolean).length,
      otherCount: 0,
      totalUnique: materials.filter(Boolean).length,
      isDualVrmPbrMtoon: false,
    };
    this.geometryStats = {
      meshes: 1,
      triangles: triangleCount,
      vertices: vertexCount,
      materials: materials.filter(Boolean).length,
      textures: Number(resourceStats?.textureCount || 0),
      bones: boneCount,
    };

    const box = new THREE.Box3().setFromObject(this.rootGroup);
    const size = new THREE.Vector3();
    const center = new THREE.Vector3();
    box.getSize(size);
    box.getCenter(center);

    return {
      kind: 'pmx',
      label,
      physics: this.physicsActive ? 'ON' : 'OFF',
      physicsStatusNote: this.physicsStatusNote,
      vertexCount,
      boneCount,
      morphCount: morphNames.length,
      morphNames,
      materialCount: materials.length,
      materialTypes,
      materialProfile: this.materialProfile,
      geometryStats: this.geometryStats,
      sdefInfo: this.sdefInfo,
      resourceStats,
      sharedThreeOk: mesh instanceof THREE.SkinnedMesh && mesh instanceof THREE.Object3D,
      loadMs: Math.round(loadMs),
      bounds: { center, size },
    };
  }

  getMaterialSystemProfile() {
    return this.materialProfile || {
      mtoonCount: 0,
      pbrCount: 0,
      mmdCount: 0,
      otherCount: 0,
      totalUnique: 0,
      isDualVrmPbrMtoon: false,
    };
  }

  getSceneGeometryStats() {
    return this.geometryStats ? { ...this.geometryStats } : null;
  }

  /**
   * Inspect available morphs/expressions on this PMX for Phase 3 expression panel.
   */
  getExpressionInspectInfo() {
    const morphDict = this.mesh?.morphTargetDictionary || {};
    const available = {};
    const matchedMorphNames = new Set();

    for (const [presetName, match] of this.presetToMorphIndex.entries()) {
      available[presetName] = {
        name: presetName,
        isPreset: true,
        bindCount: 1,
        morphAlias: match.morphName,
      };
      matchedMorphNames.add(match.morphName);
    }

    const customNames = [];
    for (const morphName of Object.keys(morphDict)) {
      if (!available[morphName]) {
        available[morphName] = {
          name: morphName,
          isPreset: false,
          bindCount: 1,
        };
      }
      if (!matchedMorphNames.has(morphName)) {
        customNames.push(morphName);
      }
    }

    return {
      kind: 'pmx',
      available,
      customNames,
      totalCount: Object.keys(morphDict).length,
    };
  }

  /**
   * Attach or detach an external MotionAsset (VMD or VRMA best-effort).
   */
  async attachExternalMotion(motionAsset) {
    if (this.activeAction) {
      try {
        this.activeAction.stop();
      } catch {
        // Ignore
      }
      this.activeAction = null;
    }
    if (this.mixer) {
      try {
        this.mixer.stopAllAction();
        this.mixer.uncacheRoot(this.mesh);
      } catch {
        // Ignore
      }
      this.mixer = null;
    }
    this.boundMotion = null;

    if (!motionAsset || !this.mesh) {
      this._restoreRestBones();
      return null;
    }

    const bound = bindMotionToPmx(motionAsset, this.mesh, this.restBoneStates);
    if (!bound || !bound.clip) {
      return null;
    }

    this.boundMotion = bound;
    this.mixer = new THREE.AnimationMixer(this.mesh);
    this.activeAction = this.mixer.clipAction(bound.clip);
    this.activeAction.setLoop(THREE.LoopRepeat, Infinity);
    this.activeAction.clampWhenFinished = false;
    this.activeAction.play();
    this.lastSeekVersion = -1;
    return bound.report;
  }

  _findMmdBoneForVrmName(vrmBoneName) {
    const candidates = VRM_TO_MMD_BONE_CANDIDATES[vrmBoneName] || [];
    for (const cand of candidates) {
      const b = this.boneByName.get(cand);
      if (b) return b;
    }
    return null;
  }

  _restoreRestBones() {
    for (const [bone, rest] of this.restBoneStates.entries()) {
      bone.position.copy(rest.position);
      bone.quaternion.copy(rest.quaternion);
    }
  }

  _applyCanonicalPose(composedPose) {
    if (!this.mesh) return;
    this._restoreRestBones();

    for (const [vrmBoneName, rad] of Object.entries(composedPose.bonesRad || {})) {
      const bone = this._findMmdBoneForVrmName(vrmBoneName);
      if (!bone) continue;
      const rest = this.restBoneStates.get(bone);
      _tmpEuler.set(rad[0], rad[1], rad[2], 'XYZ');
      _tmpQuat.setFromEuler(_tmpEuler);
      if (rest) {
        bone.quaternion.copy(rest.quaternion).multiply(_tmpQuat);
      } else {
        bone.quaternion.multiply(_tmpQuat);
      }
    }

    if (composedPose.hipsOffset) {
      const centerBone = this._findMmdBoneForVrmName('hips');
      if (centerBone) {
        const rest = this.restBoneStates.get(centerBone);
        const [ox, oy, oz] = composedPose.hipsOffset;
        const scaleInv = 1 / MMD_TO_METER_SCALE;
        if (rest) {
          centerBone.position.set(
            rest.position.x + ox * scaleInv,
            rest.position.y + oy * scaleInv,
            rest.position.z + oz * scaleInv
          );
        }
      }
    }
  }

  _applyManualOffsetsAdditive(manualOffsetsDeg, manualHipsY) {
    if (!this.mesh) return;
    if (manualOffsetsDeg) {
      for (const [vrmBoneName, deg] of Object.entries(manualOffsetsDeg)) {
        if (!Array.isArray(deg) || (deg[0] === 0 && deg[1] === 0 && deg[2] === 0)) continue;
        const bone = this._findMmdBoneForVrmName(vrmBoneName);
        if (!bone) continue;
        _tmpEuler.set(deg[0] * DEG2RAD, deg[1] * DEG2RAD, deg[2] * DEG2RAD, 'XYZ');
        _tmpQuat.setFromEuler(_tmpEuler);
        bone.quaternion.multiply(_tmpQuat);
      }
    }
    if (Number.isFinite(manualHipsY) && manualHipsY !== 0) {
      const centerBone = this._findMmdBoneForVrmName('hips');
      if (centerBone) {
        centerBone.position.y += manualHipsY / MMD_TO_METER_SCALE;
      }
    }
  }

  _applyMorphWeights(syncState) {
    if (!this.mesh || !this.mesh.morphTargetInfluences) return;
    const influences = this.mesh.morphTargetInfluences;
    const dict = this.mesh.morphTargetDictionary || {};

    const userWeights = syncState?.expressionWeights;
    const hasUserWeights =
      userWeights &&
      Object.entries(userWeights).some(([k, v]) => k !== 'neutral' && Number(v) > 1e-4);
    const exprName = syncState?.expressionName || 'neutral';
    const hasSingleExpr = exprName && exprName !== 'neutral';

    // If playing a VMD clip with morph tracks and user hasn't set manual overrides, let mixer drive morphs
    if (
      !hasUserWeights &&
      !hasSingleExpr &&
      syncState?.mode === 'clip' &&
      (this.boundMotion?.report?.matchedMorphs || 0) > 0
    ) {
      return;
    }

    for (let i = 0; i < influences.length; i += 1) {
      influences[i] = 0;
    }

    const activeMap = hasUserWeights
      ? userWeights
      : hasSingleExpr
        ? { [exprName]: syncState?.expressionWeight ?? 1.0 }
        : null;

    if (!activeMap) return;
    for (const [name, rawVal] of Object.entries(activeMap)) {
      if (!name || name === 'neutral') continue;
      const w = Math.max(0, Math.min(1, Number(rawVal || 0)));
      if (w <= 0) continue;
      if (name in dict) {
        influences[dict[name]] = Math.max(influences[dict[name]], w);
      } else if (this.presetToMorphIndex.has(name)) {
        const idx = this.presetToMorphIndex.get(name).index;
        influences[idx] = Math.max(influences[idx], w);
      }
    }
  }

  _evaluatePoseAndClip(syncState) {
    const mode = syncState?.mode || 'sway';
    const manualOffsets = syncState?.manualPoseOffsets || null;
    const manualHipsY = Number(syncState?.manualHipsY || 0);
    const hasManual = hasAnyManualPoseEdits(manualOffsets, manualHipsY);

    if (mode === 'clip' && this.mixer && this.activeAction) {
      this._restoreRestBones();
      if (this.mesh.morphTargetInfluences) {
        this.mesh.morphTargetInfluences.fill(0);
      }
      const clipTime = Math.max(0, Number(syncState.currentTime || 0));
      this.mixer.setTime(clipTime);
      if (hasManual) {
        this._applyManualOffsetsAdditive(manualOffsets, manualHipsY);
      }
      this.hasManualPoseApplied = true;
    } else if (mode === 'pose' || mode === 'motion') {
      const composed = evaluateComposedPose({
        mode,
        presetPoseId: syncState.presetPoseId,
        testMotionId: syncState.testMotionId,
        timeSec: Number(syncState.currentTime || 0),
        manualOffsetsDeg: manualOffsets,
        manualHipsY,
      });
      this._applyCanonicalPose(composed);
      this.hasManualPoseApplied = true;
    } else {
      if (hasManual) {
        const composed = evaluateComposedPose({
          mode: 'pose',
          presetPoseId: 'tpose',
          manualOffsetsDeg: manualOffsets,
          manualHipsY,
        });
        this._applyCanonicalPose(composed);
        this.hasManualPoseApplied = true;
      } else if (this.hasManualPoseApplied || this.lastMode !== 'sway') {
        this._restoreRestBones();
        this.hasManualPoseApplied = false;
      }
    }
    this.lastMode = mode;
  }

  /**
   * Run `fn` with the mesh in MMD units (scale 1), then put it back under the 0.08 wrapper.
   * three-mmd converts the scale only in MMDPhysics.update(). Outside it, reset() (also called by
   * helper.add()) starts the bodies squeezed to 8% of their distances, so the joints throw them
   * apart, and the last step of helper.update() puts the bones about 10 m away from their bodies.
   * The wrapper's own movement (sway, push)
   * is passed on too, eased because it can jump within one frame and that also breaks the joints.
   * `ease` is how much of the remaining way to take now (1 = all).
   */
  _inMmdUnits(ease, fn) {
    const { mesh, physicsRoot } = this;
    physicsRoot.position.lerp(this.rootGroup.position, ease);
    physicsRoot.quaternion.slerp(this.rootGroup.quaternion, ease);
    const { parent } = mesh;
    const position = mesh.position.clone();
    const quaternion = mesh.quaternion.clone();
    const scale = mesh.scale.clone();
    mesh.parent = null;
    mesh.position
      .copy(position)
      .applyQuaternion(physicsRoot.quaternion)
      .addScaledVector(physicsRoot.position, 1 / MMD_TO_METER_SCALE);
    mesh.quaternion.copy(physicsRoot.quaternion).multiply(quaternion);
    mesh.scale.set(1, 1, 1);
    try {
      mesh.updateMatrixWorld(true);
      return fn();
    } finally {
      mesh.parent = parent;
      mesh.position.copy(position);
      mesh.quaternion.copy(quaternion);
      mesh.scale.copy(scale);
      mesh.updateMatrixWorld(true);
    }
  }

  /**
   * Toggle PMX physics ON/OFF (default is OFF).
   * Lazily initializes MMDAnimationHelper + Ammo.js only when explicitly turned ON.
   */
  async setPhysicsEnabled(enabled) {
    this.physicsEnabled = Boolean(enabled);
    if (!this.physicsEnabled) {
      if (this.helper && this.mesh) {
        try {
          this.helper.remove(this.mesh);
        } catch {
          // Ignore teardown error
        }
        // The next update puts the bones moved by physics back to the current pose.
        this.hasManualPoseApplied = true;
        this.lastPoseVersion = -1;
      }
      this.helper = null;
      this.physicsActive = false;
      this.physicsStatusNote = 'OFF（既定）';
      return { active: false, note: this.physicsStatusNote };
    }

    if (!this.mesh) {
      this.physicsActive = false;
      this.physicsStatusNote = 'ON 待機（PMX 未読込）';
      return { active: false, note: this.physicsStatusNote };
    }

    try {
      const { MMDAnimationHelper } = await loadMmdHelperAndAmmo();
      const helper = new MMDAnimationHelper({ afterglow: 2.0 });
      this._inMmdUnits(1, () => helper.add(this.mesh, { physics: true }));
      helper.onBeforePhysics = (mesh) => {
        if (!this.physicsResetPending) return;
        this.physicsResetPending = false;
        helper.objects.get(mesh)?.physics?.reset();
      };
      this.physicsResetPending = false;
      this.helper = helper;
      this.physicsActive = true;
      this.physicsStatusNote = 'ON（Ammo.js 物理演算有効・実験的）';
      return { active: true, note: this.physicsStatusNote };
    } catch (err) {
      this.helper = null;
      this.physicsActive = false;
      const reason = err instanceof Error ? err.message : String(err);
      this.physicsStatusNote = `ON 失敗（フォールバック OFF）: ${reason}`;
      return { active: false, note: this.physicsStatusNote, error: reason };
    }
  }

  update(deltaSeconds, syncState) {
    if (!this.mesh) return;
    const playing = syncState ? Boolean(syncState.playing) : true;
    const mode = syncState?.mode || 'sway';
    const speed = Math.max(0.05, Number(syncState?.playbackSpeed ?? 1.0));
    const seekChanged = (syncState?.seekVersion ?? 0) !== this.lastSeekVersion;
    const poseChanged = (syncState?.poseVersion ?? 0) !== this.lastPoseVersion || mode !== this.lastMode;
    const exprChanged =
      (syncState?.expressionVersion ?? 0) !== this.lastExpressionVersion ||
      Boolean(syncState?.expressionDirty);
    // The pose jumps on a seek, a clip loop or a mode change: restart the hanging parts from there.
    const clipTime = mode === 'clip' ? Number(syncState?.currentTime || 0) : 0;
    if (seekChanged || mode !== this.lastMode || clipTime < this.lastClipTime) this.physicsResetPending = true;
    this.lastClipTime = clipTime;

    if (!playing) {
      const swayElapsedPaused = syncState ? Number(syncState.swayElapsed || 0) : 0;
      const impulsePaused = syncState ? Number(syncState.impulseVelocity || 0) : 0;
      if (seekChanged || poseChanged) {
        this._evaluatePoseAndClip(syncState);
        if (mode !== 'sway' || (swayElapsedPaused === 0 && impulsePaused <= 0.002)) {
          this.rootGroup.position.x = 0;
          this.rootGroup.rotation.y = 0;
        }
        this.lastSeekVersion = syncState?.seekVersion ?? 0;
        this.lastPoseVersion = syncState?.poseVersion ?? 0;
        this.rootGroup.updateMatrixWorld(true);
      }
      if (exprChanged || (mode === 'clip' && seekChanged)) {
        if (exprChanged && mode === 'clip' && this.mixer && this.activeAction) {
          // Restore clip morphs cleanly if user cleared manual expression overrides
          if (this.mesh.morphTargetInfluences) this.mesh.morphTargetInfluences.fill(0);
          this.mixer.setTime(Math.max(0, Number(syncState?.currentTime || 0)));
        }
        this._applyMorphWeights(syncState);
        this.lastExpressionVersion = syncState?.expressionVersion ?? 0;
      }
      return;
    }

    const dt = Math.min(Math.max(deltaSeconds, 0), 0.05);
    const swayEnabled = syncState ? Boolean(syncState.swayEnabled) : false;
    const swayElapsed = syncState ? Number(syncState.swayElapsed || 0) : 0;
    const impulseVelocity = syncState ? Number(syncState.impulseVelocity || 0) : 0;
    const impulsePhase = syncState ? Number(syncState.impulsePhase || 0) : 0;

    this._evaluatePoseAndClip(syncState);
    this.lastSeekVersion = syncState?.seekVersion ?? 0;
    this.lastPoseVersion = syncState?.poseVersion ?? 0;

    let xOffset = 0;
    let yRot = 0;
    if (mode === 'sway' && swayEnabled) {
      xOffset += Math.sin(swayElapsed * 2.1) * 0.04;
      yRot += Math.sin(swayElapsed * 1.45) * 0.16;
    }
    if (impulseVelocity > 0.002) {
      xOffset += Math.sin(impulsePhase) * 0.12 * impulseVelocity;
      yRot += Math.cos(impulsePhase * 0.7) * 0.28 * impulseVelocity;
    }
    this.rootGroup.position.x = xOffset;
    this.rootGroup.rotation.y = yRot;
    this.rootGroup.updateMatrixWorld(true);

    if (exprChanged || mode === 'clip') {
      this._applyMorphWeights(syncState);
      this.lastExpressionVersion = syncState?.expressionVersion ?? 0;
    }

    if (this.physicsActive && this.helper) {
      try {
        const physicsDt = Math.min(dt * speed, 0.05);
        const ease = this.physicsResetPending ? 1 : 1 - Math.exp(-PHYSICS_ROOT_EASE_RATE * physicsDt);
        this._inMmdUnits(ease, () => this.helper.update(physicsDt));
      } catch {
        this.physicsActive = false;
        this.physicsStatusNote = '実行時エラーのため物理演算を自動停止（OFF）';
      }
    }
  }

  dispose() {
    if (this.mixer) {
      try {
        this.mixer.stopAllAction();
      } catch {
        // Ignore
      }
      this.mixer = null;
      this.activeAction = null;
      this.boundMotion = null;
    }
    if (this.helper && this.mesh) {
      try {
        this.helper.remove(this.mesh);
      } catch {
        // Ignore cleanup errors
      }
      this.helper = null;
    }
    if (this.mesh) {
      this.rootGroup.remove(this.mesh);
      if (this.mesh.geometry) {
        this.mesh.geometry.dispose();
      }
      const mats = Array.isArray(this.mesh.material) ? this.mesh.material : [this.mesh.material];
      for (const m of mats) {
        if (!m) continue;
        for (const key of Object.keys(m)) {
          const val = m[key];
          if (val && typeof val === 'object' && val.isTexture && typeof val.dispose === 'function') {
            val.dispose();
          }
        }
        if (typeof m.dispose === 'function') m.dispose();
      }
      this.mesh = null;
    }
    this.restBoneStates.clear();
    this.boneByName.clear();
    this.presetToMorphIndex.clear();
    for (const url of this.blobUrls) {
      URL.revokeObjectURL(url);
    }
    this.blobUrls = [];
  }
}