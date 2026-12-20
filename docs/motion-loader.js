/**
 * Himorogi Web Viewer — Phase 3 User Motion Loader (VMD & VRMA).
 *
 * - Loads local .vrma files via @pixiv/three-vrm-animation@3.6.1
 *   (VRMAnimationLoaderPlugin + createVRMAnimationClip).
 * - Loads local .vmd files via mmd-parser@1.1.4 (Parser.parseVmd) and builds
 *   standard THREE.AnimationClip instances for both PMX skeletons and VRM
 *   humanoid normalized bones (including VRM 0.x X/Z coordinate flip).
 * - Preserves transparency: always reports matched & unmatched bone/morph counts.
 */

import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { Parser as MmdParser } from 'mmd-parser';
import {
  REFERENCE_FPS,
  MMD_TO_VRM_BONE_MAP,
  VRM_TO_MMD_BONE_CANDIDATES,
  MMD_MORPH_TO_VRM_EXPRESSION,
} from './pose-motion-presets.js';

const MMD_TO_METER_SCALE = 0.08;

let cachedVrmAnimModPromise = null;

async function loadVrmAnimationModule() {
  if (!cachedVrmAnimModPromise) {
    cachedVrmAnimModPromise = import('@pixiv/three-vrm-animation');
  }
  return cachedVrmAnimModPromise;
}

function toVec3Array(v) {
  if (Array.isArray(v) || ArrayBuffer.isView(v)) {
    return [Number(v[0] || 0), Number(v[1] || 0), Number(v[2] || 0)];
  }
  if (v && typeof v === 'object') {
    return [Number(v.x || 0), Number(v.y || 0), Number(v.z || 0)];
  }
  return [0, 0, 0];
}

function toQuatArray(q) {
  let x = 0;
  let y = 0;
  let z = 0;
  let w = 1;
  if (Array.isArray(q) || ArrayBuffer.isView(q)) {
    x = Number(q[0] || 0);
    y = Number(q[1] || 0);
    z = Number(q[2] || 0);
    w = q.length >= 4 ? Number(q[3]) : 1;
  } else if (q && typeof q === 'object') {
    x = Number(q.x || 0);
    y = Number(q.y || 0);
    z = Number(q.z || 0);
    w = q.w !== undefined ? Number(q.w) : 1;
  }
  const len = Math.hypot(x, y, z, w);
  if (len > 1e-8) {
    return [x / len, y / len, z / len, w / len];
  }
  return [0, 0, 0, 1];
}

function isVmdSignature(bytes) {
  if (!bytes || bytes.byteLength < 20) return false;
  let head = '';
  for (let i = 0; i < 20; i += 1) {
    head += String.fromCharCode(bytes[i]);
  }
  return head.startsWith('Vocaloid Motion Data');
}

function groupSortedDedup(frames, keyProp) {
  const byKey = new Map();
  for (const f of frames || []) {
    const key = f?.[keyProp];
    if (!key) continue;
    let list = byKey.get(key);
    if (!list) {
      list = [];
      byKey.set(key, list);
    }
    list.push(f);
  }
  const result = new Map();
  for (const [key, list] of byKey.entries()) {
    list.sort((a, b) => Number(a.frameNum || 0) - Number(b.frameNum || 0));
    const dedup = [];
    for (const item of list) {
      const fn = Number(item.frameNum || 0);
      if (dedup.length > 0 && Number(dedup[dedup.length - 1].frameNum || 0) === fn) {
        dedup[dedup.length - 1] = item;
      } else {
        dedup.push(item);
      }
    }
    result.set(key, dedup);
  }
  return result;
}

/**
 * Sample a sorted list of VMD morph keyframes at `timeSec`.
 */
function sampleMorphFrames(frames, timeSec) {
  if (!frames || frames.length === 0) return 0;
  const targetFrame = timeSec * REFERENCE_FPS;
  const firstFrame = Number(frames[0].frameNum || 0);
  if (targetFrame <= firstFrame) {
    return Math.max(0, Math.min(1, Number(frames[0].weight || 0)));
  }
  const last = frames[frames.length - 1];
  if (targetFrame >= Number(last.frameNum || 0)) {
    return Math.max(0, Math.min(1, Number(last.weight || 0)));
  }
  // Binary search for surrounding keyframes
  let lo = 0;
  let hi = frames.length - 1;
  while (lo + 1 < hi) {
    const mid = (lo + hi) >> 1;
    if (Number(frames[mid].frameNum || 0) <= targetFrame) {
      lo = mid;
    } else {
      hi = mid;
    }
  }
  const a = frames[lo];
  const b = frames[hi];
  const fa = Number(a.frameNum || 0);
  const fb = Number(b.frameNum || 0);
  const span = fb - fa;
  const alpha = span > 1e-6 ? (targetFrame - fa) / span : 0;
  const w = Number(a.weight || 0) * (1 - alpha) + Number(b.weight || 0) * alpha;
  return Math.max(0, Math.min(1, w));
}

/**
 * Load a local .vmd or .vrma File object into a reusable MotionAsset.
 */
export async function loadMotionAssetFromFile(file) {
  if (!file) throw new Error('モーションファイルが指定されていません。');
  const buf = await file.arrayBuffer();
  return loadMotionAssetFromBytes(new Uint8Array(buf), file.name || 'motion');
}

/**
 * Parse raw bytes of a .vmd or .vrma file into a reusable MotionAsset.
 */
export async function loadMotionAssetFromBytes(bytes, fileName = 'motion') {
  const lower = String(fileName || '').toLowerCase();
  const treatAsVmd = lower.endsWith('.vmd') || (!lower.endsWith('.vrma') && isVmdSignature(bytes));

  if (treatAsVmd) {
    return parseVmdAsset(bytes, fileName);
  }
  if (lower.endsWith('.vrma') || lower.endsWith('.glb') || lower.endsWith('.gltf')) {
    return parseVrmaAsset(bytes, fileName);
  }
  throw new Error(`未対応のモーション形式です: ${fileName}（.vmd または .vrma に対応）`);
}

function parseVmdAsset(bytes, fileName) {
  const exactBuf = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
  const parser = new MmdParser();
  const vmd = parser.parseVmd(exactBuf, true);

  const motions = Array.isArray(vmd?.motions) ? vmd.motions : [];
  const morphs = Array.isArray(vmd?.morphs) ? vmd.morphs : [];
  if (motions.length === 0 && morphs.length === 0) {
    throw new Error(`VMD ファイルにボーンまたはモーフのキーフレームが含まれていません (${fileName})。`);
  }

  let maxFrame = 0;
  for (const m of motions) {
    const fn = Number(m.frameNum || 0);
    if (fn > maxFrame) maxFrame = fn;
  }
  for (const m of morphs) {
    const fn = Number(m.frameNum || 0);
    if (fn > maxFrame) maxFrame = fn;
  }

  const groupedBones = groupSortedDedup(motions, 'boneName');
  const groupedMorphs = groupSortedDedup(morphs, 'morphName');
  const totalFrames = Math.max(1, Math.round(maxFrame));
  const duration = Math.max(totalFrames / REFERENCE_FPS, 1 / REFERENCE_FPS);

  return {
    format: 'vmd',
    name: fileName,
    duration,
    fps: REFERENCE_FPS,
    totalFrames,
    vmd,
    groupedBones,
    groupedMorphs,
    stats: {
      boneKeyframeCount: motions.length,
      morphKeyframeCount: morphs.length,
      uniqueBoneCount: groupedBones.size,
      uniqueMorphCount: groupedMorphs.size,
      modelName: vmd?.metadata?.modelName || '',
    },
  };
}

async function parseVrmaAsset(bytes, fileName) {
  const { VRMAnimationLoaderPlugin } = await loadVrmAnimationModule();
  const blob = new Blob([bytes], { type: 'application/octet-stream' });
  const blobUrl = URL.createObjectURL(blob);

  try {
    const loader = new GLTFLoader();
    loader.register((parser) => new VRMAnimationLoaderPlugin(parser));
    const gltf = await loader.loadAsync(blobUrl);

    const animList = gltf.userData?.vrmAnimations;
    const vrmAnimation =
      (Array.isArray(animList) && animList.length > 0 ? animList[0] : null) ||
      gltf.userData?.vrmAnimation ||
      null;

    if (!vrmAnimation) {
      throw new Error(
        `VRMA 拡張 (VRMC_vrm_animation) が見つかりませんでした (${fileName})。`
      );
    }

    const duration = Math.max(Number(vrmAnimation.duration || 0), 1 / REFERENCE_FPS);
    const totalFrames = Math.max(1, Math.round(duration * REFERENCE_FPS));
    const rotCount = vrmAnimation.humanoidTracks?.rotation?.size ?? 0;
    const transCount = vrmAnimation.humanoidTracks?.translation?.size ?? 0;
    const presetExprCount = vrmAnimation.expressionTracks?.preset?.size ?? 0;
    const customExprCount = vrmAnimation.expressionTracks?.custom?.size ?? 0;

    return {
      format: 'vrma',
      name: fileName,
      duration,
      fps: REFERENCE_FPS,
      totalFrames,
      vrmAnimation,
      stats: {
        humanoidRotationTracks: rotCount,
        humanoidTranslationTracks: transCount,
        expressionTracks: presetExprCount + customExprCount,
      },
    };
  } finally {
    URL.revokeObjectURL(blobUrl);
  }
}

/**
 * Bind a loaded MotionAsset (VRMA or VMD) to a VRM instance.
 * Returns { clip, evaluateMorphs, report }.
 */
export async function bindMotionToVrm(motionAsset, vrm, restHipsPosition) {
  if (!motionAsset || !vrm) return null;

  if (motionAsset.format === 'vrma') {
    const { createVRMAnimationClip } = await loadVrmAnimationModule();
    const clip = createVRMAnimationClip(motionAsset.vrmAnimation, vrm);
    const duration = Math.max(clip.duration || motionAsset.duration, 1 / REFERENCE_FPS);
    return {
      clip,
      duration,
      evaluateMorphs: null, // VRMA expression tracks are inside clip
      report: {
        format: 'VRMA',
        target: `VRM ${vrm.meta?.metaVersion ?? '?'}`,
        trackCount: clip.tracks.length,
        matchedBones: motionAsset.stats?.humanoidRotationTracks ?? clip.tracks.length,
        unmatchedBones: [],
        matchedMorphs: motionAsset.stats?.expressionTracks ?? 0,
        unmatchedMorphs: [],
        note: 'createVRMAnimationClip により VRM Humanoid へ直接バインド済み',
      },
    };
  }

  if (motionAsset.format === 'vmd') {
    const isVrm0 = String(vrm.meta?.metaVersion ?? '') === '0';
    const tracks = [];
    const matchedBones = [];
    const unmatchedBones = [];
    const seenVrmBones = new Set();

    for (const [mmdBoneName, frames] of motionAsset.groupedBones.entries()) {
      const vrmBoneName = MMD_TO_VRM_BONE_MAP[mmdBoneName];
      if (!vrmBoneName) {
        unmatchedBones.push(mmdBoneName);
        continue;
      }
      if (seenVrmBones.has(vrmBoneName)) {
        // Avoid conflicting tracks if both センター and グルーブ exist; first wins
        continue;
      }
      const normNode = vrm.humanoid?.getNormalizedBoneNode(vrmBoneName);
      if (!normNode || !normNode.name) {
        unmatchedBones.push(`${mmdBoneName} (${vrmBoneName} 未定義)`);
        continue;
      }
      seenVrmBones.add(vrmBoneName);
      matchedBones.push(`${mmdBoneName}→${vrmBoneName}`);

      const times = new Float32Array(frames.length);
      const quats = new Float32Array(frames.length * 4);
      let hasPos = false;
      const positions = vrmBoneName === 'hips' ? new Float32Array(frames.length * 3) : null;
      const baseHips = restHipsPosition || normNode.position;

      for (let i = 0; i < frames.length; i += 1) {
        const f = frames[i];
        times[i] = Number(f.frameNum || 0) / REFERENCE_FPS;
        const [qx, qy, qz, qw] = toQuatArray(f.rotation);
        if (isVrm0) {
          quats[i * 4 + 0] = -qx;
          quats[i * 4 + 1] = qy;
          quats[i * 4 + 2] = -qz;
          quats[i * 4 + 3] = qw;
        } else {
          quats[i * 4 + 0] = qx;
          quats[i * 4 + 1] = qy;
          quats[i * 4 + 2] = qz;
          quats[i * 4 + 3] = qw;
        }

        if (positions) {
          const [px, py, pz] = toVec3Array(f.position);
          if (Math.abs(px) > 1e-6 || Math.abs(py) > 1e-6 || Math.abs(pz) > 1e-6) {
            hasPos = true;
          }
          const sx = (isVrm0 ? -px : px) * MMD_TO_METER_SCALE;
          const sy = py * MMD_TO_METER_SCALE;
          const sz = (isVrm0 ? -pz : pz) * MMD_TO_METER_SCALE;
          positions[i * 3 + 0] = baseHips.x + sx;
          positions[i * 3 + 1] = baseHips.y + sy;
          positions[i * 3 + 2] = baseHips.z + sz;
        }
      }

      tracks.push(new THREE.QuaternionKeyframeTrack(`${normNode.name}.quaternion`, times, quats));
      if (positions && hasPos) {
        tracks.push(new THREE.VectorKeyframeTrack(`${normNode.name}.position`, times, positions));
      }
    }

    // Build VMD morph -> VRM expression mapping
    const availableExprs = new Set(
      vrm.expressionManager ? Object.keys(vrm.expressionManager.expressionMap || {}) : []
    );
    const morphBindings = [];
    const matchedMorphs = [];
    const unmatchedMorphs = [];

    for (const [mmdMorphName, frames] of motionAsset.groupedMorphs.entries()) {
      const mapped = MMD_MORPH_TO_VRM_EXPRESSION[mmdMorphName];
      const targetExpr = availableExprs.has(mmdMorphName)
        ? mmdMorphName
        : mapped && availableExprs.has(mapped)
          ? mapped
          : null;
      if (targetExpr) {
        morphBindings.push({ targetExpr, frames });
        matchedMorphs.push(`${mmdMorphName}→${targetExpr}`);
      } else {
        unmatchedMorphs.push(mmdMorphName);
      }
    }

    const evaluateMorphs = morphBindings.length > 0
      ? (timeSec) => {
          const weights = {};
          for (const binding of morphBindings) {
            const w = sampleMorphFrames(binding.frames, timeSec);
            weights[binding.targetExpr] = Math.max(weights[binding.targetExpr] || 0, w);
          }
          return weights;
        }
      : null;

    const clip = new THREE.AnimationClip(`vmd:${motionAsset.name}`, motionAsset.duration, tracks);
    return {
      clip,
      duration: motionAsset.duration,
      evaluateMorphs,
      report: {
        format: 'VMD (VRM リターゲット)',
        target: `VRM ${vrm.meta?.metaVersion ?? '?'}`,
        trackCount: tracks.length,
        matchedBones: matchedBones.length,
        matchedBoneList: matchedBones,
        unmatchedBones,
        matchedMorphs: matchedMorphs.length,
        unmatchedMorphs,
        note: 'MMD 日本語ボーン名・モーフ名を VRM Humanoid / Expression へ対応付け再生',
      },
    };
  }

  return null;
}

/**
 * Bind a loaded MotionAsset (VMD or VRMA best-effort) to a PMX SkinnedMesh.
 * Returns { clip, report }.
 */
export function bindMotionToPmx(motionAsset, mesh, restBoneStates) {
  if (!motionAsset || !mesh || !mesh.skeleton) return null;

  const boneByName = new Map();
  for (const b of mesh.skeleton.bones || []) {
    if (b && b.name && !boneByName.has(b.name)) {
      boneByName.set(b.name, b);
    }
  }

  if (motionAsset.format === 'vmd') {
    const tracks = [];
    const matchedBones = [];
    const unmatchedBones = [];
    const tmpRestQ = new THREE.Quaternion();
    const tmpDeltaQ = new THREE.Quaternion();
    const tmpOutQ = new THREE.Quaternion();

    for (const [boneName, frames] of motionAsset.groupedBones.entries()) {
      const bone = boneByName.get(boneName);
      if (!bone) {
        unmatchedBones.push(boneName);
        continue;
      }
      matchedBones.push(boneName);

      const rest = restBoneStates?.get(bone);
      const restPos = rest ? rest.position : bone.position;
      tmpRestQ.copy(rest ? rest.quaternion : bone.quaternion);

      const times = new Float32Array(frames.length);
      const quats = new Float32Array(frames.length * 4);
      const positions = new Float32Array(frames.length * 3);
      let hasPos = false;

      for (let i = 0; i < frames.length; i += 1) {
        const f = frames[i];
        times[i] = Number(f.frameNum || 0) / REFERENCE_FPS;
        const [qx, qy, qz, qw] = toQuatArray(f.rotation);
        tmpDeltaQ.set(qx, qy, qz, qw);
        tmpOutQ.copy(tmpRestQ).multiply(tmpDeltaQ);
        quats[i * 4 + 0] = tmpOutQ.x;
        quats[i * 4 + 1] = tmpOutQ.y;
        quats[i * 4 + 2] = tmpOutQ.z;
        quats[i * 4 + 3] = tmpOutQ.w;

        const [px, py, pz] = toVec3Array(f.position);
        if (Math.abs(px) > 1e-6 || Math.abs(py) > 1e-6 || Math.abs(pz) > 1e-6) {
          hasPos = true;
        }
        positions[i * 3 + 0] = restPos.x + px;
        positions[i * 3 + 1] = restPos.y + py;
        positions[i * 3 + 2] = restPos.z + pz;
      }

      tracks.push(new THREE.QuaternionKeyframeTrack(`.bones[${boneName}].quaternion`, times, quats));
      if (hasPos) {
        tracks.push(new THREE.VectorKeyframeTrack(`.bones[${boneName}].position`, times, positions));
      }
    }

    const dict = mesh.morphTargetDictionary || {};
    const matchedMorphs = [];
    const unmatchedMorphs = [];
    for (const [morphName, frames] of motionAsset.groupedMorphs.entries()) {
      const idx = dict[morphName];
      if (idx === undefined) {
        unmatchedMorphs.push(morphName);
        continue;
      }
      matchedMorphs.push(morphName);
      const times = new Float32Array(frames.length);
      const weights = new Float32Array(frames.length);
      for (let i = 0; i < frames.length; i += 1) {
        times[i] = Number(frames[i].frameNum || 0) / REFERENCE_FPS;
        weights[i] = Math.max(0, Math.min(1, Number(frames[i].weight || 0)));
      }
      tracks.push(new THREE.NumberKeyframeTrack(`.morphTargetInfluences[${idx}]`, times, weights));
    }

    const clip = new THREE.AnimationClip(`vmd:${motionAsset.name}`, motionAsset.duration, tracks);
    return {
      clip,
      duration: motionAsset.duration,
      report: {
        format: 'VMD (PMX 直接再生)',
        target: 'PMX (three-mmd)',
        trackCount: tracks.length,
        matchedBones: matchedBones.length,
        unmatchedBones,
        matchedMorphs: matchedMorphs.length,
        unmatchedMorphs,
        note: 'PMX ボーン名・モーフ名へ直接バインド済み（物理演算 OFF でも再生可能）',
      },
    };
  }

  if (motionAsset.format === 'vrma') {
    const rotMap = motionAsset.vrmAnimation?.humanoidTracks?.rotation;
    const tracks = [];
    const matchedBones = [];
    const unmatchedBones = [];
    const tmpRestQ = new THREE.Quaternion();
    const tmpDeltaQ = new THREE.Quaternion();
    const tmpOutQ = new THREE.Quaternion();

    if (rotMap && typeof rotMap.entries === 'function') {
      for (const [vrmBoneName, srcTrack] of rotMap.entries()) {
        const candidates = VRM_TO_MMD_BONE_CANDIDATES[vrmBoneName] || [];
        const bone = candidates.map((c) => boneByName.get(c)).find(Boolean);
        if (!bone) {
          unmatchedBones.push(vrmBoneName);
          continue;
        }
        matchedBones.push(`${vrmBoneName}→${bone.name}`);
        const rest = restBoneStates?.get(bone);
        tmpRestQ.copy(rest ? rest.quaternion : bone.quaternion);

        const times = Float32Array.from(srcTrack.times);
        const vals = new Float32Array(srcTrack.values.length);
        for (let i = 0; i < srcTrack.values.length; i += 4) {
          tmpDeltaQ.set(
            srcTrack.values[i],
            srcTrack.values[i + 1],
            srcTrack.values[i + 2],
            srcTrack.values[i + 3]
          );
          tmpOutQ.copy(tmpRestQ).multiply(tmpDeltaQ);
          vals[i] = tmpOutQ.x;
          vals[i + 1] = tmpOutQ.y;
          vals[i + 2] = tmpOutQ.z;
          vals[i + 3] = tmpOutQ.w;
        }
        tracks.push(new THREE.QuaternionKeyframeTrack(`.bones[${bone.name}].quaternion`, times, vals));
      }
    }

    const clip = new THREE.AnimationClip(`vrma-pmx:${motionAsset.name}`, motionAsset.duration, tracks);
    return {
      clip,
      duration: motionAsset.duration,
      report: {
        format: 'VRMA (PMX 簡易対応)',
        target: 'PMX (three-mmd)',
        trackCount: tracks.length,
        matchedBones: matchedBones.length,
        unmatchedBones,
        matchedMorphs: 0,
        unmatchedMorphs: [],
        note: 'VRMA は VRM 向け形式ですが、主要 Humanoid 回転トラックを PMX ボーンへ簡易適用しています',
      },
    };
  }

  return null;
}