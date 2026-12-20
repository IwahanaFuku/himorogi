/**
 * Himorogi Web Viewer — Preset Motion Collection Engine & Static Validator.
 *
 * Pure ES module (no Three.js or DOM dependency) so it runs identically in both
 * the browser (Phase 3 motion playback / 2-screen sync) and Node.js static checks.
 *
 * Coordinate convention (VRM 1.0 canonical right-handed Y-up, facing +Z):
 *   +X = character's left, +Y = up, +Z = character's front.
 *   Keyframes store XYZ Euler degrees; interpolation uses shortest-arc quaternion SLERP.
 *   For VRM 0.x (after VRMUtils.rotateVRM0), X and Z components are negated via
 *   convertCanonicalQuatForTarget() / convertCanonicalOffsetForTarget().
 */

const DEG2RAD = Math.PI / 180;
const RAD2DEG = 180 / Math.PI;
const TIME_EPS = 1e-4;

/**
 * Complete official VRM 1.0 Humanoid bone name set (55 standard bones).
 * Matches @pixiv/three-vrm VRMHumanBoneName.
 */
export const VALID_VRM_HUMANOID_BONES = new Set([
  // Torso & Head
  'hips',
  'spine',
  'chest',
  'upperChest',
  'neck',
  'head',
  'leftEye',
  'rightEye',
  'jaw',
  // Left Arm
  'leftShoulder',
  'leftUpperArm',
  'leftLowerArm',
  'leftHand',
  // Right Arm
  'rightShoulder',
  'rightUpperArm',
  'rightLowerArm',
  'rightHand',
  // Left Leg
  'leftUpperLeg',
  'leftLowerLeg',
  'leftFoot',
  'leftToes',
  // Right Leg
  'rightUpperLeg',
  'rightLowerLeg',
  'rightFoot',
  'rightToes',
  // Left Fingers
  'leftThumbMetacarpal',
  'leftThumbProximal',
  'leftThumbDistal',
  'leftIndexProximal',
  'leftIndexIntermediate',
  'leftIndexDistal',
  'leftMiddleProximal',
  'leftMiddleIntermediate',
  'leftMiddleDistal',
  'leftRingProximal',
  'leftRingIntermediate',
  'leftRingDistal',
  'leftLittleProximal',
  'leftLittleIntermediate',
  'leftLittleDistal',
  // Right Fingers
  'rightThumbMetacarpal',
  'rightThumbProximal',
  'rightThumbDistal',
  'rightIndexProximal',
  'rightIndexIntermediate',
  'rightIndexDistal',
  'rightMiddleProximal',
  'rightMiddleIntermediate',
  'rightMiddleDistal',
  'rightRingProximal',
  'rightRingIntermediate',
  'rightRingDistal',
  'rightLittleProximal',
  'rightLittleIntermediate',
  'rightLittleDistal',
]);

export const REQUIRED_PRESET_IDS = [
  'spring_jump',
  'spring_turn',
  'spring_run',
  'spring_bow',
  'spring_step',
  'twist_forearm',
  'twist_both',
  'twist_wave',
];

// ============================================================================
// Pure Quaternion & Interpolation Math (matches THREE.Quaternion XYZ Euler)
// ============================================================================

export function eulerDegXYZToQuat(rotDeg) {
  const rx = Number(rotDeg?.[0] || 0) * DEG2RAD * 0.5;
  const ry = Number(rotDeg?.[1] || 0) * DEG2RAD * 0.5;
  const rz = Number(rotDeg?.[2] || 0) * DEG2RAD * 0.5;

  const c1 = Math.cos(rx);
  const s1 = Math.sin(rx);
  const c2 = Math.cos(ry);
  const s2 = Math.sin(ry);
  const c3 = Math.cos(rz);
  const s3 = Math.sin(rz);

  const x = s1 * c2 * c3 + c1 * s2 * s3;
  const y = c1 * s2 * c3 - s1 * c2 * s3;
  const z = c1 * c2 * s3 + s1 * s2 * c3;
  const w = c1 * c2 * c3 - s1 * s2 * s3;
  const len = Math.hypot(x, y, z, w);
  if (len > 1e-12) {
    return [x / len, y / len, z / len, w / len];
  }
  return [0, 0, 0, 1];
}

export function slerpQuat(qa, qb, alpha) {
  const t = Math.max(0, Math.min(1, Number(alpha) || 0));
  let bx = qb[0];
  let by = qb[1];
  let bz = qb[2];
  let bw = qb[3];
  let dot = qa[0] * bx + qa[1] * by + qa[2] * bz + qa[3] * bw;

  if (dot < 0) {
    dot = -dot;
    bx = -bx;
    by = -by;
    bz = -bz;
    bw = -bw;
  }

  let s0;
  let s1;
  if (dot > 0.999995) {
    s0 = 1 - t;
    s1 = t;
  } else {
    const clampedDot = Math.min(1, Math.max(-1, dot));
    const theta = Math.acos(clampedDot);
    const sinTheta = Math.sin(theta);
    s0 = Math.sin((1 - t) * theta) / sinTheta;
    s1 = Math.sin(t * theta) / sinTheta;
  }

  const x = s0 * qa[0] + s1 * bx;
  const y = s0 * qa[1] + s1 * by;
  const z = s0 * qa[2] + s1 * bz;
  const w = s0 * qa[3] + s1 * bw;
  const len = Math.hypot(x, y, z, w);
  if (len > 1e-12) {
    return [x / len, y / len, z / len, w / len];
  }
  return [0, 0, 0, 1];
}

export function quatAngleDeg(qa, qb) {
  const dot = Math.abs(qa[0] * qb[0] + qa[1] * qb[1] + qa[2] * qb[2] + qa[3] * qb[3]);
  const clamped = Math.min(1, Math.max(0, dot));
  return 2 * Math.acos(clamped) * RAD2DEG;
}

export function convertCanonicalQuatForTarget(quat, isVrm0) {
  if (isVrm0) {
    return [-quat[0], quat[1], -quat[2], quat[3]];
  }
  return [quat[0], quat[1], quat[2], quat[3]];
}

// ============================================================================
// Static Validation of presets/motions.json
// ============================================================================

function isFiniteNumber(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

function isVec3(v) {
  return Array.isArray(v) && v.length === 3 && v.every(isFiniteNumber);
}

/**
 * Validate a parsed preset motions JSON document.
 * Detects:
 *  - Missing required metadata or schema fields
 *  - Unknown VRM Humanoid bone names
 *  - Non-monotonic or out-of-range keyframe times
 *  - Missing keyframe keys (t, rotDeg, value) or invalid vector lengths
 *  - Loop seam mismatches (start pose != end pose)
 *  - Adjacent SLERP step >= 175 deg (risk of shortest-arc ambiguity)
 */
export function validatePresetMotionsDocument(doc) {
  const errors = [];
  const warnings = [];
  const stats = {
    presetCount: 0,
    categoryCounts: {},
    totalBoneTracks: 0,
    totalKeyframes: 0,
    perPreset: [],
  };

  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) {
    errors.push('Root JSON document must be an object.');
    return { ok: false, errors, warnings, stats };
  }

  if (!isFiniteNumber(doc.schema_version) || doc.schema_version < 1) {
    errors.push('Missing or invalid top-level "schema_version".');
  }

  const validCategoryIds = new Set();
  if (!Array.isArray(doc.categories) || doc.categories.length === 0) {
    errors.push('Missing or empty top-level "categories" array.');
  } else {
    for (let i = 0; i < doc.categories.length; i += 1) {
      const cat = doc.categories[i];
      if (!cat || typeof cat !== 'object') {
        errors.push(`categories[${i}] must be an object.`);
        continue;
      }
      if (typeof cat.id !== 'string' || !cat.id.trim()) {
        errors.push(`categories[${i}] missing non-empty "id".`);
      } else {
        if (validCategoryIds.has(cat.id)) {
          errors.push(`Duplicate category id: "${cat.id}".`);
        }
        validCategoryIds.add(cat.id);
        stats.categoryCounts[cat.id] = 0;
      }
      if (typeof cat.name !== 'string' || !cat.name.trim()) {
        errors.push(`categories[${i}] ("${cat.id || '?'}") missing non-empty "name".`);
      }
    }
  }

  if (!Array.isArray(doc.presets) || doc.presets.length === 0) {
    errors.push('Missing or empty top-level "presets" array.');
    return { ok: false, errors, warnings, stats };
  }

  const seenPresetIds = new Set();

  for (let pIdx = 0; pIdx < doc.presets.length; pIdx += 1) {
    const pr = doc.presets[pIdx];
    const pLabel = typeof pr?.id === 'string' && pr.id.trim() ? pr.id : `presets[${pIdx}]`;

    if (!pr || typeof pr !== 'object' || Array.isArray(pr)) {
      errors.push(`${pLabel}: preset entry must be an object.`);
      continue;
    }

    // Metadata validation
    if (typeof pr.id !== 'string' || !pr.id.trim()) {
      errors.push(`${pLabel}: missing required string key "id".`);
    } else if (seenPresetIds.has(pr.id)) {
      errors.push(`${pLabel}: duplicate preset id "${pr.id}".`);
    } else {
      seenPresetIds.add(pr.id);
    }

    if (typeof pr.name !== 'string' || !pr.name.trim()) {
      errors.push(`${pLabel}: missing required string key "name".`);
    }
    if (typeof pr.category !== 'string' || !pr.category.trim()) {
      errors.push(`${pLabel}: missing required string key "category".`);
    } else if (validCategoryIds.size > 0 && !validCategoryIds.has(pr.category)) {
      errors.push(`${pLabel}: unknown category "${pr.category}".`);
    } else {
      stats.categoryCounts[pr.category] = (stats.categoryCounts[pr.category] || 0) + 1;
    }

    if (!isFiniteNumber(pr.duration) || pr.duration <= 0) {
      errors.push(`${pLabel}: missing or non-positive "duration".`);
    }
    const dur = isFiniteNumber(pr.duration) ? pr.duration : 0;

    if (pr.fps !== undefined && (!isFiniteNumber(pr.fps) || pr.fps <= 0)) {
      errors.push(`${pLabel}: invalid "fps" value.`);
    }

    if (typeof pr.purpose !== 'string' || !pr.purpose.trim()) {
      errors.push(`${pLabel}: missing required metadata key "purpose".`);
    }

    const hasValidCheckPoints =
      (Array.isArray(pr.checkPoints) &&
        pr.checkPoints.length > 0 &&
        pr.checkPoints.every((s) => typeof s === 'string' && s.trim().length > 0)) ||
      (typeof pr.checkPoints === 'string' && pr.checkPoints.trim().length > 0);
    if (!hasValidCheckPoints) {
      errors.push(`${pLabel}: missing required metadata key "checkPoints".`);
    }

    const isLoop = pr.loop !== false;
    let presetKeyframes = 0;

    // Validate hipsPosition track (optional or array)
    if (pr.hipsPosition !== undefined) {
      if (!Array.isArray(pr.hipsPosition) || pr.hipsPosition.length < 2) {
        errors.push(`${pLabel}.hipsPosition: must be an array of at least 2 keyframes.`);
      } else {
        let prevT = -Infinity;
        for (let k = 0; k < pr.hipsPosition.length; k += 1) {
          const kf = pr.hipsPosition[k];
          presetKeyframes += 1;
          if (!kf || typeof kf !== 'object') {
            errors.push(`${pLabel}.hipsPosition[${k}]: keyframe must be an object.`);
            continue;
          }
          if (!isFiniteNumber(kf.t)) {
            errors.push(`${pLabel}.hipsPosition[${k}]: missing numeric key "t".`);
          } else {
            if (kf.t < -TIME_EPS || (dur > 0 && kf.t > dur + TIME_EPS)) {
              errors.push(`${pLabel}.hipsPosition[${k}]: time t=${kf.t} out of [0, ${dur}].`);
            }
            if (kf.t <= prevT) {
              errors.push(
                `${pLabel}.hipsPosition[${k}]: non-monotonic time t=${kf.t} <= previous ${prevT}.`
              );
            }
            prevT = kf.t;
          }
          if (!isVec3(kf.value)) {
            errors.push(`${pLabel}.hipsPosition[${k}]: missing or invalid 3-number key "value".`);
          }
        }
        const first = pr.hipsPosition[0];
        const last = pr.hipsPosition[pr.hipsPosition.length - 1];
        if (isFiniteNumber(first?.t) && Math.abs(first.t) > TIME_EPS) {
          errors.push(`${pLabel}.hipsPosition: first keyframe must start at t=0 (got ${first.t}).`);
        }
        if (dur > 0 && isFiniteNumber(last?.t) && Math.abs(last.t - dur) > TIME_EPS) {
          errors.push(
            `${pLabel}.hipsPosition: last keyframe must end at t=${dur} (got ${last.t}).`
          );
        }
        if (isLoop && isVec3(first?.value) && isVec3(last?.value)) {
          const dist = Math.hypot(
            first.value[0] - last.value[0],
            first.value[1] - last.value[1],
            first.value[2] - last.value[2]
          );
          if (dist > 1e-4) {
            errors.push(
              `${pLabel}.hipsPosition: loop seam mismatch between start [${first.value}] and end [${last.value}] (dist=${dist.toFixed(5)}).`
            );
          }
        }
      }
    }

    // Validate bones map
    if (!pr.bones || typeof pr.bones !== 'object' || Array.isArray(pr.bones)) {
      errors.push(`${pLabel}: missing required object key "bones".`);
      continue;
    }

    const boneEntries = Object.entries(pr.bones);
    if (boneEntries.length === 0) {
      errors.push(`${pLabel}.bones: must contain at least 1 bone track.`);
    }

    for (const [boneName, keyframes] of boneEntries) {
      if (!VALID_VRM_HUMANOID_BONES.has(boneName)) {
        errors.push(`${pLabel}.bones.${boneName}: unknown VRM Humanoid bone name "${boneName}".`);
      }
      if (!Array.isArray(keyframes) || keyframes.length < 2) {
        errors.push(`${pLabel}.bones.${boneName}: must have at least 2 keyframes.`);
        continue;
      }

      stats.totalBoneTracks += 1;
      let prevT = -Infinity;
      let prevQ = null;
      let firstQ = null;
      let lastQ = null;

      for (let k = 0; k < keyframes.length; k += 1) {
        const kf = keyframes[k];
        presetKeyframes += 1;
        if (!kf || typeof kf !== 'object') {
          errors.push(`${pLabel}.bones.${boneName}[${k}]: keyframe must be an object.`);
          continue;
        }
        if (!isFiniteNumber(kf.t)) {
          errors.push(`${pLabel}.bones.${boneName}[${k}]: missing numeric key "t".`);
        } else {
          if (kf.t < -TIME_EPS || (dur > 0 && kf.t > dur + TIME_EPS)) {
            errors.push(`${pLabel}.bones.${boneName}[${k}]: time t=${kf.t} out of [0, ${dur}].`);
          }
          if (kf.t <= prevT) {
            errors.push(
              `${pLabel}.bones.${boneName}[${k}]: non-monotonic time t=${kf.t} <= previous ${prevT}.`
            );
          }
          prevT = kf.t;
        }

        if (!isVec3(kf.rotDeg)) {
          errors.push(`${pLabel}.bones.${boneName}[${k}]: missing or invalid 3-number key "rotDeg".`);
        } else {
          const q = eulerDegXYZToQuat(kf.rotDeg);
          if (k === 0) firstQ = q;
          if (k === keyframes.length - 1) lastQ = q;
          if (prevQ) {
            const stepDeg = quatAngleDeg(prevQ, q);
            if (stepDeg >= 175) {
              errors.push(
                `${pLabel}.bones.${boneName}[${k}]: adjacent rotation step ${stepDeg.toFixed(1)}° >= 175° (risk of SLERP antipodal ambiguity; add intermediate keyframe).`
              );
            }
          }
          prevQ = q;
        }
      }

      const first = keyframes[0];
      const last = keyframes[keyframes.length - 1];
      if (isFiniteNumber(first?.t) && Math.abs(first.t) > TIME_EPS) {
        errors.push(
          `${pLabel}.bones.${boneName}: first keyframe must start at t=0 (got ${first.t}).`
        );
      }
      if (dur > 0 && isFiniteNumber(last?.t) && Math.abs(last.t - dur) > TIME_EPS) {
        errors.push(
          `${pLabel}.bones.${boneName}: last keyframe must end at t=${dur} (got ${last.t}).`
        );
      }
      if (isLoop && firstQ && lastQ) {
        const seamDeg = quatAngleDeg(firstQ, lastQ);
        if (seamDeg > 0.1) {
          errors.push(
            `${pLabel}.bones.${boneName}: loop seam rotation mismatch ${seamDeg.toFixed(3)}° (start pose != end pose).`
          );
        }
      }
    }

    stats.presetCount += 1;
    stats.totalKeyframes += presetKeyframes;
    stats.perPreset.push({
      id: pLabel,
      category: pr.category || '',
      duration: dur,
      boneTrackCount: boneEntries.length,
      keyframeCount: presetKeyframes,
    });
  }

  return {
    ok: errors.length === 0,
    errors,
    warnings,
    stats,
  };
}

// ============================================================================
// Runtime Keyframe Evaluation & Compilation
// ============================================================================

/**
 * Pre-compile Euler degree keyframes into quaternions for fast per-frame SLERP.
 */
export function compilePresetMotion(preset) {
  if (!preset || typeof preset !== 'object') return null;
  if (preset._compiled) return preset._compiled;

  const duration = Math.max(Number(preset.duration || 1), 1 / 30);
  const fps = Math.max(1, Number(preset.fps || 30));
  const loop = preset.loop !== false;

  const hipsTrack = Array.isArray(preset.hipsPosition) && preset.hipsPosition.length >= 2
    ? preset.hipsPosition.map((kf) => ({
        t: Number(kf.t || 0),
        value: [Number(kf.value[0] || 0), Number(kf.value[1] || 0), Number(kf.value[2] || 0)],
      }))
    : null;

  const boneTracks = [];
  for (const [boneName, kfs] of Object.entries(preset.bones || {})) {
    if (!Array.isArray(kfs) || kfs.length < 2) continue;
    boneTracks.push({
      boneName,
      frames: kfs.map((kf) => ({
        t: Number(kf.t || 0),
        quat: eulerDegXYZToQuat(kf.rotDeg),
      })),
    });
  }

  const compiled = { duration, fps, loop, hipsTrack, boneTracks };
  Object.defineProperty(preset, '_compiled', {
    value: compiled,
    enumerable: false,
    configurable: true,
  });
  return compiled;
}

function findSegment(frames, t) {
  const n = frames.length;
  if (t <= frames[0].t) return [frames[0], frames[0], 0];
  if (t >= frames[n - 1].t) return [frames[n - 1], frames[n - 1], 0];

  let lo = 0;
  let hi = n - 1;
  while (lo + 1 < hi) {
    const mid = (lo + hi) >> 1;
    if (frames[mid].t <= t) {
      lo = mid;
    } else {
      hi = mid;
    }
  }
  const a = frames[lo];
  const b = frames[hi];
  const span = b.t - a.t;
  const alpha = span > 1e-8 ? (t - a.t) / span : 0;
  return [a, b, alpha];
}

/**
 * Evaluate a preset motion at `timeSec`.
 * Returns canonical VRM 1.0 pose: { bonesQuat: { [boneName]: [x,y,z,w] }, hipsOffset: [x,y,z] }.
 */
export function evaluatePresetMotion(preset, timeSec = 0) {
  const compiled = compilePresetMotion(preset);
  if (!compiled) {
    return { bonesQuat: {}, hipsOffset: [0, 0, 0] };
  }

  const dur = compiled.duration;
  let t = Number(timeSec) || 0;
  if (compiled.loop) {
    t = ((t % dur) + dur) % dur;
  } else {
    t = Math.max(0, Math.min(dur, t));
  }

  let hipsOffset = [0, 0, 0];
  if (compiled.hipsTrack) {
    const [a, b, alpha] = findSegment(compiled.hipsTrack, t);
    hipsOffset = [
      a.value[0] + (b.value[0] - a.value[0]) * alpha,
      a.value[1] + (b.value[1] - a.value[1]) * alpha,
      a.value[2] + (b.value[2] - a.value[2]) * alpha,
    ];
  }

  const bonesQuat = {};
  for (const track of compiled.boneTracks) {
    const [a, b, alpha] = findSegment(track.frames, t);
    bonesQuat[track.boneName] = alpha <= 0 ? [...a.quat] : alpha >= 1 ? [...b.quat] : slerpQuat(a.quat, b.quat, alpha);
  }

  return { bonesQuat, hipsOffset };
}

/**
 * Fetch, parse, validate, and compile the preset motion catalog JSON in browser.
 */
export async function loadPresetMotionsCatalog(url = './presets/motions.json') {
  const res = await fetch(url, { cache: 'no-cache' });
  if (!res.ok) {
    throw new Error(`プリセット定義ファイルの取得に失敗しました (${res.status} ${res.statusText}): ${url}`);
  }
  const doc = await res.json();
  const validation = validatePresetMotionsDocument(doc);
  if (!validation.ok) {
    throw new Error(
      `プリセット定義 JSON 検証エラー (${validation.errors.length}件): ${validation.errors[0]}`
    );
  }

  const presets = doc.presets.map((pr) => {
    compilePresetMotion(pr);
    return pr;
  });
  const presetMap = Object.fromEntries(presets.map((p) => [p.id, p]));
  const categoryMap = Object.fromEntries((doc.categories || []).map((c) => [c.id, c]));

  return {
    schemaVersion: doc.schema_version,
    description: doc.description || '',
    categories: doc.categories || [],
    categoryMap,
    presets,
    presetMap,
    validation,
  };
}
