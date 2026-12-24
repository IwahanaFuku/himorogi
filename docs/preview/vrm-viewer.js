/**
 * Himorogi Web Viewer — VRM 1.0 & 0.x Viewer Session (three r186 + @pixiv/three-vrm 3.7.0).
 *
 * Phase 1 + Phase 3 capabilities:
 * - Uses MToonNodeMaterial (see mtoon-node-material.js) for WebGPURenderer compatibility.
 * - Enforces display-complete judgement via THREE.LoadingManager.
 * - Synchronized playback driven by ComparisonController's PlaybackSyncState:
 *   auto-sway, preset poses, built-in test motions, external VRMA/VMD clips,
 *   manual pose editing (no saving), and preset + slider expressions (even while paused).
 */

import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import {
  MToonMaterialLoaderPlugin,
  VRMLoaderPlugin,
  VRMUtils,
} from '@pixiv/three-vrm';
import { PreviewMToonNodeMaterial } from './mtoon-node-material.js';
import {
  EXPRESSION_PRESET_CATALOG,
  evaluateComposedPose,
  convertCanonicalEulerForTarget,
  convertCanonicalOffsetForTarget,
  hasAnyManualPoseEdits,
} from './pose-motion-presets.js';
import { bindMotionToVrm } from './motion-loader.js';
import {
  evaluatePresetMotion,
  convertCanonicalQuatForTarget,
} from './preset-motions.js';
import {
  SpringBoneVisualizer,
  inspectVrmRuntimeSpringBones,
} from './springbone-visualizer.js';
import { computeMaterialSystemProfile } from './mtoon-material-editor.js';

const STANDARD_PREVIEW_EXPRESSIONS = EXPRESSION_PRESET_CATALOG.map((e) => e.name);
const DEG2RAD = Math.PI / 180;
const _tmpEuler = new THREE.Euler(0, 0, 0, 'XYZ');
const _tmpQuat = new THREE.Quaternion();

function createVrmGltfLoader(manager) {
  const loader = new GLTFLoader(manager);
  loader.crossOrigin = 'anonymous';
  loader.register((parser) => {
    const mtoonMaterialPlugin = new MToonMaterialLoaderPlugin(parser, {
      materialType: PreviewMToonNodeMaterial,
    });
    return new VRMLoaderPlugin(parser, {
      mtoonMaterialPlugin,
    });
  });
  return loader;
}

/**
 * three-vrm 3.7.0 adds a VRM 1.0 material bind once for every mesh that uses the material, so an
 * expression changed a shared material two or more times over. Keep one of each.
 */
function dropRepeatedMaterialBinds(expressionManager) {
  for (const expression of expressionManager?.expressions ?? []) {
    const seen = new Set();
    for (const bind of [...expression.binds]) {
      if (!bind.material) continue;
      const { material, type, targetValue, targetAlpha, scale, offset } = bind;
      const key = JSON.stringify([material.uuid, type, targetValue, targetAlpha, scale, offset]);
      if (seen.has(key)) expression.deleteBind(bind);
      else seen.add(key);
    }
  }
}

export class VrmViewerSession {
  constructor() {
    this.kind = 'vrm';
    this.vrm = null;
    this.isVrm0 = false;
    this.rootGroup = new THREE.Group();
    this.rootGroup.name = 'HimorogiVrmWrapper';
    this.restQuaternions = new Map();
    this.restHipsPosition = null;
    this.lastMaxSpringDeg = 0;
    this.lastAvgSpringDeg = 0;
    this.lastExpressionName = 'neutral';
    this.lastExpressionVersion = -1;
    this.lastSeekVersion = -1;
    this.lastPoseVersion = -1;
    this.lastMode = null;
    this.objectUrls = [];

    // Phase 3 external motion clip state (VRMA / VMD)
    this.mixer = null;
    this.activeAction = null;
    this.boundMotion = null;
    this.hasManualPoseApplied = false;

    // Phase 4 SpringBone 3D overlay, collider display & raycast picker
    this.springBoneVisualizer = null;

    // Phase 5 metadata, material-system profile & geometry diagnostics
    this.vrmMeta = null;
    this.gltfAsset = null;
    this.materialProfile = null;
    this.geometryStats = null;
  }

  /**
   * Load a VRM/GLB from raw bytes (Uint8Array), waiting for full LoadingManager completion.
   */
  async loadFromBytes(bytes, label, onLoadingProgress) {
    const t0 = performance.now();
    const blob = new Blob([bytes], { type: 'application/octet-stream' });
    const blobUrl = URL.createObjectURL(blob);
    this.objectUrls.push(blobUrl);

    const manager = new THREE.LoadingManager();
    let itemsLoaded = 0;
    let itemsTotal = 0;
    const failedUrls = [];
    let managerDone = false;

    let resolveManager;
    const managerPromise = new Promise((resolve) => {
      resolveManager = resolve;
    });

    const emitProgress = (phase, pct = null) => {
      if (onLoadingProgress) {
        onLoadingProgress({
          phase,
          itemsLoaded,
          itemsTotal,
          percent: pct,
          failedCount: failedUrls.length,
        });
      }
    };

    manager.onStart = (_url, loaded, total) => {
      itemsLoaded = loaded;
      itemsTotal = total;
      emitProgress('loading-resources');
    };
    manager.onProgress = (_url, loaded, total) => {
      itemsLoaded = loaded;
      itemsTotal = total;
      emitProgress('loading-resources', total > 0 ? (loaded / total) * 100 : null);
    };
    manager.onError = (url) => {
      failedUrls.push(url);
      emitProgress('resource-error');
    };
    manager.onLoad = () => {
      managerDone = true;
      resolveManager();
    };

    try {
      emitProgress('parsing-vrm', 0);
      const loader = createVrmGltfLoader(manager);
      const gltf = await loader.loadAsync(blobUrl, (evt) => {
        if (evt.total > 0) {
          emitProgress('downloading-vrm', (evt.loaded / evt.total) * 100);
        }
      });

      if (itemsTotal > 0 && !managerDone) {
        emitProgress('waiting-textures');
        await managerPromise;
      }

      const info = this._attachGltf(gltf, label, performance.now() - t0, {
        itemsLoaded,
        itemsTotal,
        failedUrls,
        loadingManagerCompleted: managerDone || itemsTotal === 0,
      });
      return info;
    } finally {
      URL.revokeObjectURL(blobUrl);
      this.objectUrls = this.objectUrls.filter((u) => u !== blobUrl);
    }
  }

  _attachGltf(gltf, label, loadMs, resourceStats) {
    const vrm = gltf.userData.vrm;
    if (!vrm) {
      throw new Error('読み込んだ glTF/GLB に VRM 拡張が含まれていません (gltf.userData.vrm が未定義)。');
    }

    VRMUtils.removeUnnecessaryVertices(gltf.scene);
    VRMUtils.combineSkeletons(gltf.scene);
    dropRepeatedMaterialBinds(vrm.expressionManager);

    const metaVersion = String(vrm.meta?.metaVersion ?? 'unknown');
    const rotatedVrm0 = metaVersion === '0';
    this.isVrm0 = rotatedVrm0;
    if (rotatedVrm0) {
      VRMUtils.rotateVRM0(vrm);
    }

    let mtoonNodeCount = 0;
    let totalMaterials = 0;
    let textureCount = 0;
    let meshCount = 0;
    let vertexCount = 0;
    let triangleCount = 0;
    let boneCount = 0;
    const seenTextures = new Set();
    const seenUniqueMaterials = new Set();

    vrm.scene.traverse((obj) => {
      if (obj.isBone) boneCount += 1;
      if (obj.isMesh) {
        meshCount += 1;
        obj.frustumCulled = false;
        const geom = obj.geometry;
        if (geom) {
          const pos = geom.attributes?.position;
          if (pos) vertexCount += pos.count;
          if (geom.index) {
            triangleCount += Math.floor(geom.index.count / 3);
          } else if (pos) {
            triangleCount += Math.floor(pos.count / 3);
          }
        }
        const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
        for (const m of mats) {
          if (!m) continue;
          totalMaterials += 1;
          seenUniqueMaterials.add(m);
          if (m.isMToonNodeMaterial) {
            mtoonNodeCount += 1;
          }
          for (const k of Object.keys(m)) {
            const val = m[k];
            if (val && typeof val === 'object' && val.isTexture && !seenTextures.has(val)) {
              seenTextures.add(val);
              textureCount += 1;
            }
          }
        }
      }
    });

    this.vrmMeta = vrm.meta || null;
    this.gltfAsset = gltf.asset || null;
    this.materialProfile = computeMaterialSystemProfile(vrm.scene);
    this.geometryStats = {
      meshes: meshCount,
      triangles: triangleCount,
      vertices: vertexCount,
      materials: seenUniqueMaterials.size,
      textures: textureCount,
      bones: boneCount,
    };

    this.vrm = vrm;
    this.rootGroup.position.set(0, 0, 0);
    this.rootGroup.rotation.set(0, 0, 0);
    this.rootGroup.add(vrm.scene);

    if (this.springBoneVisualizer) {
      this.springBoneVisualizer.dispose();
    }
    this.springBoneVisualizer = new SpringBoneVisualizer(vrm, this.rootGroup);

    const hipsNorm = vrm.humanoid?.getNormalizedBoneNode('hips');
    this.restHipsPosition = hipsNorm ? hipsNorm.position.clone() : null;

    this.restQuaternions.clear();
    const joints = vrm.springBoneManager?.joints ?? [];
    for (const joint of joints) {
      if (joint?.bone) {
        this.restQuaternions.set(joint, joint.bone.quaternion.clone());
      }
    }

    const colliderCount = vrm.springBoneManager?.colliders?.size ?? 0;
    const jointCount = vrm.springBoneManager?.joints?.size ?? 0;
    const expressionNames = vrm.expressionManager
      ? Object.keys(vrm.expressionManager.expressionMap || {})
      : [];

    const box = new THREE.Box3().setFromObject(this.rootGroup);
    const size = new THREE.Vector3();
    const center = new THREE.Vector3();
    box.getSize(size);
    box.getCenter(center);

    return {
      kind: 'vrm',
      label,
      metaVersion,
      rotatedVrm0,
      modelName: vrm.meta?.name || vrm.meta?.title || label,
      jointCount,
      colliderCount,
      mtoonNodeCount,
      totalMaterials,
      textureCount,
      materialProfile: this.materialProfile,
      geometryStats: this.geometryStats,
      expressionCount: expressionNames.length,
      expressionNames,
      sharedThreeOk: vrm.scene instanceof THREE.Object3D,
      loadMs: Math.round(loadMs),
      resourceStats,
      bounds: { center, size },
    };
  }

  /**
   * Inspect available expressions on this VRM for Phase 3 expression panel.
   */
  getExpressionInspectInfo() {
    const em = this.vrm?.expressionManager;
    if (!em) {
      return { kind: 'vrm', available: {}, customNames: [], totalCount: 0 };
    }
    const presetSet = new Set(STANDARD_PREVIEW_EXPRESSIONS);
    const available = {};
    const customNames = [];
    const exprMap = em.expressionMap || {};

    for (const [name, expr] of Object.entries(exprMap)) {
      const binds = Array.isArray(expr?.binds)
        ? expr.binds
        : Array.isArray(expr?._binds)
          ? expr._binds
          : [];
      available[name] = {
        name,
        isPreset: presetSet.has(name),
        bindCount: binds.length,
        isBinary: Boolean(expr?.isBinary),
      };
      if (!presetSet.has(name)) {
        customNames.push(name);
      }
    }
    customNames.sort((a, b) => a.localeCompare(b));
    return {
      kind: 'vrm',
      available,
      customNames,
      totalCount: Object.keys(available).length,
    };
  }

  /**
   * Inspect live VRM skeleton & VRMSpringBoneManager chains for Phase 4.
   */
  getSpringBoneRuntimeInspectInfo(presetsConfig = null) {
    if (!this.vrm) return null;
    return inspectVrmRuntimeSpringBones(this.vrm, presetsConfig);
  }

  /**
   * Update Phase 4 chain classification overlay, collider toggle & live physics preview.
   */
  setSpringBoneOverlayState(state) {
    if (!this.springBoneVisualizer) return;
    this.springBoneVisualizer.setOverlayState(state);
  }

  /**
   * Raycast against visible Phase 4 SpringBone chain spheres/segments.
   */
  pickSpringBoneChain(raycaster) {
    if (!this.springBoneVisualizer) return null;
    return this.springBoneVisualizer.pick(raycaster);
  }

  getMaterialSystemProfile() {
    return this.materialProfile || computeMaterialSystemProfile(this.vrm?.scene || null);
  }

  getSceneGeometryStats() {
    return this.geometryStats ? { ...this.geometryStats } : null;
  }

  setSpringBoneOverlayVisibleForCapture(visible) {
    if (this.springBoneVisualizer && this.springBoneVisualizer.overlayRoot) {
      this.springBoneVisualizer.overlayRoot.visible = Boolean(visible);
    }
  }

  /**
   * Attach or detach an external MotionAsset (VRMA or VMD).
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
        this.mixer.uncacheRoot(this.vrm?.scene);
      } catch {
        // Ignore
      }
      this.mixer = null;
    }
    this.boundMotion = null;

    if (!motionAsset || !this.vrm) {
      this._resetPoseToRest();
      return null;
    }

    const bound = await bindMotionToVrm(motionAsset, this.vrm, this.restHipsPosition);
    if (!bound || !bound.clip) {
      return null;
    }

    this.boundMotion = bound;
    this.mixer = new THREE.AnimationMixer(this.vrm.scene);
    this.activeAction = this.mixer.clipAction(bound.clip);
    this.activeAction.setLoop(THREE.LoopRepeat, Infinity);
    this.activeAction.clampWhenFinished = false;
    this.activeAction.play();
    this.lastSeekVersion = -1;
    return bound.report;
  }

  _resetPoseToRest() {
    if (!this.vrm?.humanoid) return;
    this.vrm.humanoid.resetNormalizedPose();
    const hipsNode = this.vrm.humanoid.getNormalizedBoneNode('hips');
    if (hipsNode && this.restHipsPosition) {
      hipsNode.position.copy(this.restHipsPosition);
    }
  }

  _applyCanonicalPose(composedPose) {
    if (!this.vrm?.humanoid) return;
    this._resetPoseToRest();

    for (const [boneName, rad] of Object.entries(composedPose.bonesRad || {})) {
      const node = this.vrm.humanoid.getNormalizedBoneNode(boneName);
      if (!node) continue;
      const [rx, ry, rz] = convertCanonicalEulerForTarget(rad, this.isVrm0);
      node.rotation.set(rx, ry, rz, 'XYZ');
    }

    const hipsNode = this.vrm.humanoid.getNormalizedBoneNode('hips');
    if (hipsNode && this.restHipsPosition && composedPose.hipsOffset) {
      const [ox, oy, oz] = convertCanonicalOffsetForTarget(composedPose.hipsOffset, this.isVrm0);
      hipsNode.position.set(
        this.restHipsPosition.x + ox,
        this.restHipsPosition.y + oy,
        this.restHipsPosition.z + oz
      );
    }
  }

  _applyPresetPose(presetPose, manualOffsetsDeg, manualHipsY) {
    if (!this.vrm?.humanoid) return;
    this._resetPoseToRest();

    for (const [boneName, quat] of Object.entries(presetPose.bonesQuat || {})) {
      const node = this.vrm.humanoid.getNormalizedBoneNode(boneName);
      if (!node) continue;
      const [qx, qy, qz, qw] = convertCanonicalQuatForTarget(quat, this.isVrm0);
      node.quaternion.set(qx, qy, qz, qw);
    }

    const hipsNode = this.vrm.humanoid.getNormalizedBoneNode('hips');
    if (hipsNode && this.restHipsPosition && presetPose.hipsOffset) {
      const [ox, oy, oz] = convertCanonicalOffsetForTarget(presetPose.hipsOffset, this.isVrm0);
      hipsNode.position.set(
        this.restHipsPosition.x + ox,
        this.restHipsPosition.y + oy,
        this.restHipsPosition.z + oz
      );
    }

    if (hasAnyManualPoseEdits(manualOffsetsDeg, manualHipsY)) {
      this._applyManualOffsetsAdditive(manualOffsetsDeg, manualHipsY);
    }
  }

  _applyManualOffsetsAdditive(manualOffsetsDeg, manualHipsY) {
    if (!this.vrm?.humanoid) return;
    if (manualOffsetsDeg) {
      for (const [boneName, deg] of Object.entries(manualOffsetsDeg)) {
        if (!Array.isArray(deg) || (deg[0] === 0 && deg[1] === 0 && deg[2] === 0)) continue;
        const node = this.vrm.humanoid.getNormalizedBoneNode(boneName);
        if (!node) continue;
        const [rx, ry, rz] = convertCanonicalEulerForTarget(
          [deg[0] * DEG2RAD, deg[1] * DEG2RAD, deg[2] * DEG2RAD],
          this.isVrm0
        );
        _tmpEuler.set(rx, ry, rz, 'XYZ');
        _tmpQuat.setFromEuler(_tmpEuler);
        node.quaternion.multiply(_tmpQuat);
      }
    }
    if (Number.isFinite(manualHipsY) && manualHipsY !== 0) {
      const hipsNode = this.vrm.humanoid.getNormalizedBoneNode('hips');
      if (hipsNode) {
        hipsNode.position.y += manualHipsY;
      }
    }
  }

  _applyExpressionWeights(weightsMap) {
    const em = this.vrm?.expressionManager;
    if (!em) return;
    const allNames = new Set([
      ...STANDARD_PREVIEW_EXPRESSIONS,
      ...Object.keys(em.expressionMap || {}),
    ]);
    for (const expr of allNames) {
      try {
        em.setValue(expr, 0);
      } catch {
        // Ignore unavailable expressions
      }
    }
    if (!weightsMap) return;
    for (const [name, rawVal] of Object.entries(weightsMap)) {
      if (!name || name === 'neutral') continue;
      const w = Math.max(0, Math.min(1, Number(rawVal || 0)));
      if (w <= 0) continue;
      try {
        em.setValue(name, w);
      } catch {
        // Expression not present on this VRM
      }
    }
  }

  _resolveEffectiveExpressionWeights(syncState, clipMorphWeights) {
    // Check if user has any active manual/preset expression weights
    const userWeights = syncState?.expressionWeights;
    const hasUserWeights =
      userWeights &&
      Object.entries(userWeights).some(([k, v]) => k !== 'neutral' && Number(v) > 1e-4);

    if (hasUserWeights) {
      return { shouldApply: true, weights: userWeights };
    }

    // Backward-compatible Phase 1 single expressionName
    const exprName = syncState?.expressionName || 'neutral';
    if (exprName && exprName !== 'neutral') {
      return {
        shouldApply: true,
        weights: { [exprName]: syncState?.expressionWeight ?? 1.0 },
      };
    }

    // If playing a VMD clip with morphs, apply sampled VMD morphs
    if (clipMorphWeights) {
      return { shouldApply: true, weights: clipMorphWeights };
    }

    // If playing a VRMA clip that carries expression tracks, let the mixer drive them
    if (
      syncState?.mode === 'clip' &&
      this.boundMotion?.report?.format === 'VRMA' &&
      (this.boundMotion?.report?.matchedMorphs || 0) > 0
    ) {
      return { shouldApply: false, weights: null };
    }

    return { shouldApply: true, weights: {} };
  }

  _evaluatePoseAndClip(syncState) {
    const mode = syncState?.mode || 'sway';
    const manualOffsets = syncState?.manualPoseOffsets || null;
    const manualHipsY = Number(syncState?.manualHipsY || 0);
    const hasManual = hasAnyManualPoseEdits(manualOffsets, manualHipsY);
    let clipMorphWeights = null;

    if (mode === 'clip' && this.mixer && this.activeAction) {
      this._resetPoseToRest();
      const clipTime = Math.max(0, Number(syncState.currentTime || 0));
      this.mixer.setTime(clipTime);
      if (hasManual) {
        this._applyManualOffsetsAdditive(manualOffsets, manualHipsY);
      }
      if (this.boundMotion?.evaluateMorphs) {
        clipMorphWeights = this.boundMotion.evaluateMorphs(clipTime);
      }
      this.hasManualPoseApplied = true;
    } else if (mode === 'preset' && syncState?.presetMotion) {
      const presetPose = evaluatePresetMotion(
        syncState.presetMotion,
        Number(syncState.currentTime || 0)
      );
      this._applyPresetPose(presetPose, manualOffsets, manualHipsY);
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
      // 'sway' mode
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
        this._resetPoseToRest();
        this.hasManualPoseApplied = false;
      }
    }

    this.lastMode = mode;
    return clipMorphWeights;
  }

  /**
   * Synchronized per-frame update driven by ComparisonController's PlaybackSyncState.
   */
  update(deltaSeconds, syncState) {
    if (!this.vrm) return;
    const rawDt = Math.min(Math.max(deltaSeconds, 0), 0.05);
    const playing = syncState ? Boolean(syncState.playing) : true;
    const speed = Math.max(0.05, Number(syncState?.playbackSpeed ?? 1.0));
    const mode = syncState?.mode || 'sway';
    const swayEnabled = syncState ? Boolean(syncState.swayEnabled) : true;
    const swayElapsed = syncState ? Number(syncState.swayElapsed || 0) : 0;
    const impulseVelocity = syncState ? Number(syncState.impulseVelocity || 0) : 0;
    const impulsePhase = syncState ? Number(syncState.impulsePhase || 0) : 0;

    const seekChanged = (syncState?.seekVersion ?? 0) !== this.lastSeekVersion;
    const poseChanged = (syncState?.poseVersion ?? 0) !== this.lastPoseVersion || mode !== this.lastMode;
    const exprChanged =
      (syncState?.expressionVersion ?? 0) !== this.lastExpressionVersion ||
      (syncState?.expressionName || 'neutral') !== this.lastExpressionName ||
      Boolean(syncState?.expressionDirty);

    if (!playing) {
      let needsSceneSync = false;
      let clipMorphWeights = null;
      if (seekChanged || poseChanged) {
        clipMorphWeights = this._evaluatePoseAndClip(syncState);
        if (mode !== 'sway' || (swayElapsed === 0 && impulseVelocity <= 0.002)) {
          this.rootGroup.position.x = 0;
          this.rootGroup.rotation.y = 0;
        }
        this.lastSeekVersion = syncState?.seekVersion ?? 0;
        this.lastPoseVersion = syncState?.poseVersion ?? 0;
        needsSceneSync = true;
      }
      if (exprChanged || (mode === 'clip' && seekChanged)) {
        const { shouldApply, weights } = this._resolveEffectiveExpressionWeights(
          syncState,
          clipMorphWeights
        );
        if (shouldApply) {
          this._applyExpressionWeights(weights);
        } else if (exprChanged && mode === 'clip' && this.mixer && this.activeAction) {
          // User cleared manual expression overrides while paused on a VRMA clip:
          // zero stale manual weights then re-sample clip at current time.
          this._applyExpressionWeights({});
          this.mixer.setTime(Math.max(0, Number(syncState?.currentTime || 0)));
        }
        this.lastExpressionVersion = syncState?.expressionVersion ?? 0;
        this.lastExpressionName = syncState?.expressionName || 'neutral';
        needsSceneSync = true;
      }
      if (needsSceneSync) {
        if (this.vrm.humanoid) this.vrm.humanoid.update();
        if (this.vrm.nodeConstraintManager) this.vrm.nodeConstraintManager.update();
        if (this.vrm.expressionManager) this.vrm.expressionManager.update();
        this.rootGroup.updateMatrixWorld(true);
      }
      if (this.springBoneVisualizer) {
        this.springBoneVisualizer.updateTransforms();
      }
      return;
    }

    // Active playback tick
    const clipMorphWeights = this._evaluatePoseAndClip(syncState);
    this.lastSeekVersion = syncState?.seekVersion ?? 0;
    this.lastPoseVersion = syncState?.poseVersion ?? 0;

    // Root sway (active in sway mode) + impulse (active in any mode when triggered)
    let xOffset = 0;
    let yRot = 0;
    if (mode === 'sway' && swayEnabled) {
      xOffset += Math.sin(swayElapsed * 2.1) * 0.085;
      yRot += Math.sin(swayElapsed * 1.45) * 0.24;
    }
    if (impulseVelocity > 0.002) {
      xOffset += Math.sin(impulsePhase) * 0.16 * impulseVelocity;
      yRot += Math.cos(impulsePhase * 0.7) * 0.35 * impulseVelocity;
    }

    this.rootGroup.position.x = xOffset;
    this.rootGroup.rotation.y = yRot;
    this.rootGroup.updateMatrixWorld(true);

    // Apply expressions (live for VMD morphs, or whenever user changed expressions)
    if (exprChanged || clipMorphWeights) {
      const { shouldApply, weights } = this._resolveEffectiveExpressionWeights(
        syncState,
        clipMorphWeights
      );
      if (shouldApply) {
        this._applyExpressionWeights(weights);
      } else if (exprChanged && mode === 'clip' && this.mixer && this.activeAction) {
        this._applyExpressionWeights({});
        this.mixer.setTime(Math.max(0, Number(syncState?.currentTime || 0)));
      }
      this.lastExpressionVersion = syncState?.expressionVersion ?? 0;
      this.lastExpressionName = syncState?.expressionName || 'neutral';
    }

    const simDt = Math.min(rawDt * speed, 0.05);
    this.vrm.update(simDt);
    if (this.springBoneVisualizer) {
      this.springBoneVisualizer.updateTransforms();
    }

    // Measure live SpringBone angular deflection for telemetry
    let maxRad = 0;
    let sumRad = 0;
    let count = 0;
    for (const [joint, restQ] of this.restQuaternions.entries()) {
      if (!joint?.bone) continue;
      const angle = joint.bone.quaternion.angleTo(restQ);
      if (Number.isFinite(angle)) {
        if (angle > maxRad) maxRad = angle;
        sumRad += angle;
        count += 1;
      }
    }
    this.lastMaxSpringDeg = THREE.MathUtils.radToDeg(maxRad);
    this.lastAvgSpringDeg = count > 0 ? THREE.MathUtils.radToDeg(sumRad / count) : 0;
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
    if (this.springBoneVisualizer) {
      this.springBoneVisualizer.dispose();
      this.springBoneVisualizer = null;
    }
    if (this.vrm) {
      this.rootGroup.remove(this.vrm.scene);
      VRMUtils.deepDispose(this.vrm.scene);
      this.vrm = null;
    }
    this.restQuaternions.clear();
    this.restHipsPosition = null;
    for (const url of this.objectUrls) {
      URL.revokeObjectURL(url);
    }
    this.objectUrls = [];
  }
}