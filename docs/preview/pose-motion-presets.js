/**
 * Himorogi Web Viewer — Phase 3 Pose, Built-in Test Motion & Expression Catalog.
 *
 * Pure ES module (no Three.js or DOM dependency) so it can be unit-tested
 * directly under Node.js and shared across VRM 1.0, VRM 0.x, and PMX sessions.
 *
 * Coordinate convention (VRM 1.0 canonical right-handed Y-up, facing +Z):
 *   +X = character's left, +Y = up, +Z = character's front.
 *   For VRM 0.x (after VRMUtils.rotateVRM0), X and Z rotations/translations
 *   are inverted by mapCanonicalToTarget().
 *
 * Note: Per SPEC.md / PROMPT_p3.md, the bundled keyframe preset-motion
 * collection (5 sway-check + 3 virtual-bone motions) is a separate queued task.
 * The test motions here are lightweight Phase 3 verification motions.
 */

export const REFERENCE_FPS = 30;

// ============================================================================
// Editable Humanoid Bones (for Pose Editing & MMD/VMD Mapping)
// ============================================================================
export const EDITABLE_BONES = [
  // Torso & Head
  { name: 'hips', labelJa: '腰 (Hips)', group: '体幹・頭', mmdNames: ['センター', '下半身', 'グルーブ'], mirror: null },
  { name: 'spine', labelJa: '背骨下 (Spine)', group: '体幹・頭', mmdNames: ['上半身'], mirror: null },
  { name: 'chest', labelJa: '胸 (Chest)', group: '体幹・頭', mmdNames: ['上半身2'], mirror: null },
  { name: 'neck', labelJa: '首 (Neck)', group: '体幹・頭', mmdNames: ['首'], mirror: null },
  { name: 'head', labelJa: '頭 (Head)', group: '体幹・頭', mmdNames: ['頭'], mirror: null },

  // Left Arm
  { name: 'leftShoulder', labelJa: '左肩 (L Shoulder)', group: '左腕', mmdNames: ['左肩'], mirror: 'rightShoulder' },
  { name: 'leftUpperArm', labelJa: '左腕 (L UpperArm)', group: '左腕', mmdNames: ['左腕'], mirror: 'rightUpperArm' },
  { name: 'leftLowerArm', labelJa: '左ひじ (L LowerArm)', group: '左腕', mmdNames: ['左ひじ'], mirror: 'rightLowerArm' },
  { name: 'leftHand', labelJa: '左手首 (L Hand)', group: '左腕', mmdNames: ['左手首'], mirror: 'rightHand' },

  // Right Arm
  { name: 'rightShoulder', labelJa: '右肩 (R Shoulder)', group: '右腕', mmdNames: ['右肩'], mirror: 'leftShoulder' },
  { name: 'rightUpperArm', labelJa: '右腕 (R UpperArm)', group: '右腕', mmdNames: ['右腕'], mirror: 'leftUpperArm' },
  { name: 'rightLowerArm', labelJa: '右ひじ (R LowerArm)', group: '右腕', mmdNames: ['右ひじ'], mirror: 'leftLowerArm' },
  { name: 'rightHand', labelJa: '右手首 (R Hand)', group: '右腕', mmdNames: ['右手首'], mirror: 'leftHand' },

  // Left Leg
  { name: 'leftUpperLeg', labelJa: '左太もも (L UpperLeg)', group: '左脚', mmdNames: ['左足'], mirror: 'rightUpperLeg' },
  { name: 'leftLowerLeg', labelJa: '左ひざ (L LowerLeg)', group: '左脚', mmdNames: ['左ひざ'], mirror: 'rightLowerLeg' },
  { name: 'leftFoot', labelJa: '左足首 (L Foot)', group: '左脚', mmdNames: ['左足首'], mirror: 'rightFoot' },

  // Right Leg
  { name: 'rightUpperLeg', labelJa: '右太もも (R UpperLeg)', group: '右脚', mmdNames: ['右足'], mirror: 'leftUpperLeg' },
  { name: 'rightLowerLeg', labelJa: '右ひざ (R LowerLeg)', group: '右脚', mmdNames: ['右ひざ'], mirror: 'leftLowerLeg' },
  { name: 'rightFoot', labelJa: '右足首 (R Foot)', group: '右脚', mmdNames: ['右足首'], mirror: 'leftFoot' },
];

export const EDITABLE_BONE_MAP = Object.fromEntries(
  EDITABLE_BONES.map((b) => [b.name, b])
);

/**
 * Extended Japanese MMD bone name -> VRM humanoid bone name table
 * (used for VMD retargeting onto VRM 1.0 / 0.x models).
 */
export const MMD_TO_VRM_BONE_MAP = {
  'センター': 'hips',
  'グルーブ': 'hips',
  '腰': 'hips',
  '上半身': 'spine',
  '上半身2': 'chest',
  '首': 'neck',
  '頭': 'head',
  '左肩': 'leftShoulder',
  '左腕': 'leftUpperArm',
  '左ひじ': 'leftLowerArm',
  '左手首': 'leftHand',
  '右肩': 'rightShoulder',
  '右腕': 'rightUpperArm',
  '右ひじ': 'rightLowerArm',
  '右手首': 'rightHand',
  '左足': 'leftUpperLeg',
  '左ひざ': 'leftLowerLeg',
  '左足首': 'leftFoot',
  '左つま先': 'leftToes',
  '右足': 'rightUpperLeg',
  '右ひざ': 'rightLowerLeg',
  '右足首': 'rightFoot',
  '右つま先': 'rightToes',
  '左親指０': 'leftThumbMetacarpal',
  '左親指１': 'leftThumbProximal',
  '左親指２': 'leftThumbDistal',
  '左人指１': 'leftIndexProximal',
  '左人指２': 'leftIndexIntermediate',
  '左人指３': 'leftIndexDistal',
  '左中指１': 'leftMiddleProximal',
  '左中指２': 'leftMiddleIntermediate',
  '左中指３': 'leftMiddleDistal',
  '左薬指１': 'leftRingProximal',
  '左薬指２': 'leftRingIntermediate',
  '左薬指３': 'leftRingDistal',
  '左小指１': 'leftLittleProximal',
  '左小指２': 'leftLittleIntermediate',
  '左小指３': 'leftLittleDistal',
  '右親指０': 'rightThumbMetacarpal',
  '右親指１': 'rightThumbProximal',
  '右親指２': 'rightThumbDistal',
  '右人指１': 'rightIndexProximal',
  '右人指２': 'rightIndexIntermediate',
  '右人指３': 'rightIndexDistal',
  '右中指１': 'rightMiddleProximal',
  '右中指２': 'rightMiddleIntermediate',
  '右中指３': 'rightMiddleDistal',
  '右薬指１': 'rightRingProximal',
  '右薬指２': 'rightRingIntermediate',
  '右薬指３': 'rightRingDistal',
  '右小指１': 'rightLittleProximal',
  '右小指２': 'rightLittleIntermediate',
  '右小指３': 'rightLittleDistal',
};

/**
 * Reverse lookup: VRM bone name -> ordered candidate Japanese MMD bone names
 * (for applying poses & test motions onto PMX skeletons).
 */
export const VRM_TO_MMD_BONE_CANDIDATES = {
  hips: ['センター', '腰', '下半身'],
  spine: ['上半身'],
  chest: ['上半身2'],
  neck: ['首'],
  head: ['頭'],
  leftShoulder: ['左肩'],
  leftUpperArm: ['左腕'],
  leftLowerArm: ['左ひじ'],
  leftHand: ['左手首'],
  rightShoulder: ['右肩'],
  rightUpperArm: ['右腕'],
  rightLowerArm: ['右ひじ'],
  rightHand: ['右手首'],
  leftUpperLeg: ['左足'],
  leftLowerLeg: ['左ひざ'],
  leftFoot: ['左足首'],
  rightUpperLeg: ['右足'],
  rightLowerLeg: ['右ひざ'],
  rightFoot: ['右足首'],
};

// ============================================================================
// Preset Poses (Static shapes for checking form & penetration)
// All angles in degrees (canonical VRM 1.0 XYZ Euler).
// ============================================================================
export const PRESET_POSES = [
  {
    id: 'tpose',
    nameJa: 'Tポーズ (基準)',
    purpose: 'バインド姿勢・左右対称・基本シルエットの確認',
    hipsOffset: [0, 0, 0],
    bonesDeg: {},
  },
  {
    id: 'apose',
    nameJa: 'Aポーズ (自然立ち)',
    purpose: '腕を下ろした自然な立ち姿・肩/脇/袖の干渉確認',
    hipsOffset: [0, 0, 0],
    bonesDeg: {
      leftShoulder: [0, 0, -4],
      rightShoulder: [0, 0, 4],
      leftUpperArm: [4, -4, -52],
      rightUpperArm: [4, 4, 52],
      leftLowerArm: [0, -14, -6],
      rightLowerArm: [0, 14, 6],
      leftUpperLeg: [0, 4, 3],
      rightUpperLeg: [0, -4, -3],
    },
  },
  {
    id: 'arms_up',
    nameJa: '両腕上げ (バンザイ)',
    purpose: '脇・肩・袖・胸元の破綻と貫通確認',
    hipsOffset: [0, 0, 0],
    bonesDeg: {
      spine: [-6, 0, 0],
      chest: [-6, 0, 0],
      leftShoulder: [0, 0, 16],
      rightShoulder: [0, 0, -16],
      leftUpperArm: [-12, -10, 62],
      rightUpperArm: [-12, 10, -62],
      leftLowerArm: [0, -18, 10],
      rightLowerArm: [0, 18, -10],
    },
  },
  {
    id: 'sit',
    nameJa: '座り姿勢',
    purpose: 'スカート・腰・太もも・膝裏の貫通確認',
    hipsOffset: [0, -0.34, 0],
    bonesDeg: {
      spine: [8, 0, 0],
      chest: [4, 0, 0],
      head: [-6, 0, 0],
      leftUpperArm: [18, -22, -48],
      rightUpperArm: [18, 22, 48],
      leftLowerArm: [0, -52, -8],
      rightLowerArm: [0, 52, 8],
      leftUpperLeg: [-84, 5, 5],
      rightUpperLeg: [-84, -5, -5],
      leftLowerLeg: [86, 0, 0],
      rightLowerLeg: [86, 0, 0],
      leftFoot: [-4, 0, 0],
      rightFoot: [-4, 0, 0],
    },
  },
  {
    id: 'crouch',
    nameJa: 'しゃがみ前傾',
    purpose: '深い膝屈曲と前傾時の裾・背中・髪の干渉確認',
    hipsOffset: [0, -0.28, -0.04],
    bonesDeg: {
      spine: [22, 0, 0],
      chest: [14, 0, 0],
      neck: [-12, 0, 0],
      head: [-14, 0, 0],
      leftUpperArm: [24, -26, -42],
      rightUpperArm: [24, 26, 42],
      leftLowerArm: [0, -48, 0],
      rightLowerArm: [0, 48, 0],
      leftUpperLeg: [-62, 6, 8],
      rightUpperLeg: [-62, -6, -8],
      leftLowerLeg: [104, 0, 0],
      rightLowerLeg: [104, 0, 0],
      leftFoot: [-28, 0, 0],
      rightFoot: [-28, 0, 0],
    },
  },
  {
    id: 'twist_look',
    nameJa: '腰ひねり・振り返り',
    purpose: '体幹と頭部のねじりによる髪・リボン・胴体の干渉確認',
    hipsOffset: [0, 0, 0],
    bonesDeg: {
      hips: [0, -14, 0],
      spine: [4, 18, 3],
      chest: [4, 22, 4],
      neck: [0, 16, 0],
      head: [-4, 24, -6],
      leftUpperArm: [12, -16, -48],
      rightUpperArm: [14, 34, 46],
      leftLowerArm: [0, -28, 0],
      rightLowerArm: [0, 62, 0],
      leftUpperLeg: [-8, 6, 4],
      rightUpperLeg: [10, -8, -4],
      rightLowerLeg: [12, 0, 0],
    },
  },
  {
    id: 'stride',
    nameJa: '大股踏み出し',
    purpose: '前後開脚によるスカート裾・コート・脚の貫通確認',
    hipsOffset: [0, -0.08, 0],
    bonesDeg: {
      spine: [10, -10, 0],
      chest: [6, -12, 0],
      head: [-8, 12, 0],
      leftUpperArm: [10, 26, -46],
      rightUpperArm: [-8, 36, 44],
      leftLowerArm: [0, -34, 0],
      rightLowerArm: [0, 48, 0],
      leftUpperLeg: [-44, 0, 4],
      leftLowerLeg: [18, 0, 0],
      leftFoot: [12, 0, 0],
      rightUpperLeg: [34, 0, -4],
      rightLowerLeg: [24, 0, 0],
      rightFoot: [18, 0, 0],
    },
  },
];

export const PRESET_POSE_MAP = Object.fromEntries(
  PRESET_POSES.map((p) => [p.id, p])
);

// ============================================================================
// Built-in Phase 3 Test Motions (Deterministic, Frame-Seekable, Loopable)
// ============================================================================
const TWO_PI = Math.PI * 2;
const DEG2RAD = Math.PI / 180;

export const TEST_MOTIONS = [
  {
    id: 'arm_circle',
    nameJa: '腕回しテスト',
    duration: 3.0,
    fps: REFERENCE_FPS,
    purpose: '両腕を大きく回して袖・肩・髪・胸元の揺れと貫通を確認',
    evaluate(t, duration) {
      const phase = ((t % duration) + duration) % duration / duration;
      const a = phase * TWO_PI;
      const s = Math.sin(a);
      const c = Math.cos(a);
      return {
        hipsOffset: [0, Math.sin(a * 2) * 0.015, 0],
        bonesDeg: {
          spine: [Math.sin(a) * 5, Math.cos(a) * 4, 0],
          chest: [Math.sin(a) * 6, Math.cos(a) * 5, 0],
          head: [-Math.sin(a) * 4, Math.sin(a * 0.5) * 6, Math.cos(a) * 4],
          leftShoulder: [0, -s * 8, c * 8],
          rightShoulder: [0, s * 8, -c * 8],
          leftUpperArm: [s * 22, -c * 46 - 10, s * 58 - 6],
          rightUpperArm: [s * 22, c * 46 + 10, -s * 58 + 6],
          leftLowerArm: [0, -28 - Math.max(0, s) * 26, -6],
          rightLowerArm: [0, 28 + Math.max(0, s) * 26, 6],
          leftUpperLeg: [0, 4, 3],
          rightUpperLeg: [0, -4, -3],
        },
      };
    },
  },
  {
    id: 'squat',
    nameJa: '屈伸テスト',
    duration: 3.0,
    fps: REFERENCE_FPS,
    purpose: '膝屈伸と上半身前傾でスカート・髪・揺れものの追従と貫通を確認',
    evaluate(t, duration) {
      const phase = ((t % duration) + duration) % duration / duration;
      // Smooth 0 -> 1 -> 0 bend curve
      const bend = 0.5 - 0.5 * Math.cos(phase * TWO_PI);
      return {
        hipsOffset: [0, -0.26 * bend, -0.03 * bend],
        bonesDeg: {
          spine: [16 * bend, 0, 0],
          chest: [10 * bend, 0, 0],
          neck: [-8 * bend, 0, 0],
          head: [-10 * bend, 0, 0],
          leftUpperArm: [14 * bend, -32 * bend - 8, -50 + 24 * bend],
          rightUpperArm: [14 * bend, 32 * bend + 8, 50 - 24 * bend],
          leftLowerArm: [0, -16 - 38 * bend, 0],
          rightLowerArm: [0, 16 + 38 * bend, 0],
          leftUpperLeg: [-58 * bend, 4 * bend, 6 * bend],
          rightUpperLeg: [-58 * bend, -4 * bend, -6 * bend],
          leftLowerLeg: [98 * bend, 0, 0],
          rightLowerLeg: [98 * bend, 0, 0],
          leftFoot: [-28 * bend, 0, 0],
          rightFoot: [-28 * bend, 0, 0],
        },
      };
    },
  },
  {
    id: 'walk',
    nameJa: '歩行テスト',
    duration: 2.0,
    fps: REFERENCE_FPS,
    purpose: '腕振り・脚振り・腰上下で歩行時の揺れとスカート貫通を確認',
    evaluate(t, duration) {
      const phase = ((t % duration) + duration) % duration / duration;
      const a = phase * TWO_PI;
      const s = Math.sin(a);
      const c = Math.cos(a);
      const bounce = Math.abs(Math.sin(a)) * 0.045;
      const leftKnee = Math.max(0, Math.sin(a - 0.55)) * 48;
      const rightKnee = Math.max(0, Math.sin(a + Math.PI - 0.55)) * 48;
      return {
        hipsOffset: [Math.sin(a) * 0.02, -0.04 + bounce, 0],
        bonesDeg: {
          hips: [3, -s * 8, c * 3],
          spine: [4, s * 10, -c * 3],
          chest: [3, s * 10, -c * 2],
          head: [-4, -s * 8, c * 2],
          leftUpperArm: [4, s * 28, -50],
          rightUpperArm: [4, s * 28, 50],
          leftLowerArm: [0, -18 - Math.max(0, -s) * 24, -4],
          rightLowerArm: [0, 18 + Math.max(0, s) * 24, 4],
          leftUpperLeg: [-s * 30, 0, 2],
          leftLowerLeg: [leftKnee, 0, 0],
          leftFoot: [s * 12, 0, 0],
          rightUpperLeg: [s * 30, 0, -2],
          rightLowerLeg: [rightKnee, 0, 0],
          rightFoot: [-s * 12, 0, 0],
        },
      };
    },
  },
  {
    id: 'head_body_sway',
    nameJa: '首振り・体幹スイング',
    duration: 3.0,
    fps: REFERENCE_FPS,
    purpose: '頭部・上半身の左右振りとひねりで髪・耳・アクセサリの揺れを確認',
    evaluate(t, duration) {
      const phase = ((t % duration) + duration) % duration / duration;
      const a = phase * TWO_PI;
      const s = Math.sin(a);
      const s2 = Math.sin(a * 2);
      return {
        hipsOffset: [s * 0.05, Math.abs(s) * -0.02, 0],
        bonesDeg: {
          hips: [0, s * 12, -s * 5],
          spine: [s2 * 6, s * 16, -s * 8],
          chest: [s2 * 5, s * 18, -s * 8],
          neck: [s2 * 5, s * 14, -s * 6],
          head: [s2 * 8, s * 24, -s * 12],
          leftUpperArm: [6, -12 + s * 10, -48 - s * 10],
          rightUpperArm: [6, 12 + s * 10, 48 - s * 10],
          leftLowerArm: [0, -22, -4],
          rightLowerArm: [0, 22, 4],
        },
      };
    },
  },
  {
    id: 'hop_bounce',
    nameJa: '小ジャンプ・上下揺れ',
    duration: 2.4,
    fps: REFERENCE_FPS,
    purpose: '上下バウンドと着地屈伸で縦方向の揺れ・バネ戻りと貫通を確認',
    evaluate(t, duration) {
      const phase = ((t % duration) + duration) % duration / duration;
      // 0..0.25 crouch prep, 0.25..0.65 airborne arc, 0.65..0.85 landing absorb, 0.85..1.0 recover
      let y = 0;
      let crouch = 0;
      let air = 0;
      if (phase < 0.25) {
        crouch = Math.sin((phase / 0.25) * Math.PI * 0.5);
        y = -0.18 * crouch;
      } else if (phase < 0.65) {
        const u = (phase - 0.25) / 0.4;
        air = Math.sin(u * Math.PI);
        y = 0.24 * air - 0.18 * (1 - Math.min(1, u * 4)) * (1 - air);
      } else if (phase < 0.85) {
        const u = (phase - 0.65) / 0.2;
        crouch = Math.sin(u * Math.PI);
        y = -0.16 * crouch;
      } else {
        crouch = 0;
        y = 0;
      }
      return {
        hipsOffset: [0, y, 0],
        bonesDeg: {
          spine: [14 * crouch - 6 * air, 0, 0],
          chest: [8 * crouch - 5 * air, 0, 0],
          head: [-8 * crouch + 4 * air, 0, 0],
          leftUpperArm: [12 * crouch, -18 * crouch, -50 + 62 * air + 10 * crouch],
          rightUpperArm: [12 * crouch, 18 * crouch, 50 - 62 * air - 10 * crouch],
          leftLowerArm: [0, -24 - 22 * crouch, 8 * air],
          rightLowerArm: [0, 24 + 22 * crouch, -8 * air],
          leftUpperLeg: [-42 * crouch - 16 * air, 0, 4],
          rightUpperLeg: [-42 * crouch - 16 * air, 0, -4],
          leftLowerLeg: [76 * crouch + 32 * air, 0, 0],
          rightLowerLeg: [76 * crouch + 32 * air, 0, 0],
          leftFoot: [-20 * crouch + 22 * air, 0, 0],
          rightFoot: [-20 * crouch + 22 * air, 0, 0],
        },
      };
    },
  },
];

export const TEST_MOTION_MAP = Object.fromEntries(
  TEST_MOTIONS.map((m) => [m.id, m])
);

// ============================================================================
// Pure Pose Math Utilities (Degree <-> Radian, Composition, Mirror, VRM0 Flip)
// ============================================================================

/**
 * Evaluate the composed canonical pose (radians + hipsOffset meters) from:
 *  - base preset pose or test motion at `timeSec`
 *  - additive manual bone offsets (`manualOffsetsDeg`: { [boneName]: [dx, dy, dz] })
 *  - additive manual hips Y offset (`manualHipsY`: meters)
 */
export function evaluateComposedPose({
  mode,
  presetPoseId,
  testMotionId,
  timeSec = 0,
  manualOffsetsDeg = null,
  manualHipsY = 0,
}) {
  const bonesDeg = {};
  let hipsOffset = [0, 0, 0];

  if (mode === 'pose') {
    const preset = PRESET_POSE_MAP[presetPoseId] || PRESET_POSE_MAP.tpose;
    hipsOffset = [...(preset.hipsOffset || [0, 0, 0])];
    for (const [bName, deg] of Object.entries(preset.bonesDeg || {})) {
      bonesDeg[bName] = [deg[0], deg[1], deg[2]];
    }
  } else if (mode === 'motion') {
    const motion = TEST_MOTION_MAP[testMotionId] || TEST_MOTIONS[0];
    const evalRes = motion.evaluate(timeSec, motion.duration);
    hipsOffset = [...(evalRes.hipsOffset || [0, 0, 0])];
    for (const [bName, deg] of Object.entries(evalRes.bonesDeg || {})) {
      bonesDeg[bName] = [deg[0], deg[1], deg[2]];
    }
  }

  // Layer manual pose-edit deltas on top
  if (manualOffsetsDeg && typeof manualOffsetsDeg === 'object') {
    for (const [bName, deg] of Object.entries(manualOffsetsDeg)) {
      if (!Array.isArray(deg) || deg.length < 3) continue;
      if (deg[0] === 0 && deg[1] === 0 && deg[2] === 0) continue;
      const cur = bonesDeg[bName] || [0, 0, 0];
      bonesDeg[bName] = [cur[0] + deg[0], cur[1] + deg[1], cur[2] + deg[2]];
    }
  }

  if (Number.isFinite(manualHipsY) && manualHipsY !== 0) {
    hipsOffset[1] += manualHipsY;
  }

  const bonesRad = {};
  for (const [bName, deg] of Object.entries(bonesDeg)) {
    bonesRad[bName] = [deg[0] * DEG2RAD, deg[1] * DEG2RAD, deg[2] * DEG2RAD];
  }

  return { bonesRad, hipsOffset };
}

/**
 * Mirror Euler degree triplet across the YZ plane (Left <-> Right limb).
 * Pitch (X) stays identical; Yaw (Y) and Roll (Z) negate.
 */
export function mirrorEulerDeg(deg) {
  return [deg[0], -deg[1], -deg[2]];
}

/**
 * Convert canonical VRM 1.0 Euler radians [rx, ry, rz] to target coordinate system.
 * VRM 0.x (after VRMUtils.rotateVRM0) requires negating X and Z.
 */
export function convertCanonicalEulerForTarget(rad, isVrm0) {
  if (isVrm0) {
    return [-rad[0], rad[1], -rad[2]];
  }
  return [rad[0], rad[1], rad[2]];
}

/**
 * Convert canonical VRM 1.0 position offset [px, py, pz] to target coordinate system.
 */
export function convertCanonicalOffsetForTarget(offset, isVrm0) {
  if (isVrm0) {
    return [-offset[0], offset[1], -offset[2]];
  }
  return [offset[0], offset[1], offset[2]];
}

export function hasAnyManualPoseEdits(manualOffsetsDeg, manualHipsY = 0) {
  if (Math.abs(Number(manualHipsY || 0)) > 1e-5) return true;
  if (!manualOffsetsDeg) return false;
  for (const deg of Object.values(manualOffsetsDeg)) {
    if (Array.isArray(deg) && (Math.abs(deg[0]) > 1e-4 || Math.abs(deg[1]) > 1e-4 || Math.abs(deg[2]) > 1e-4)) {
      return true;
    }
  }
  return false;
}

// ============================================================================
// Expression Preset Catalog (matches py-core/rules/expression_presets.json)
// ============================================================================
export const EXPRESSION_PRESET_CATALOG = [
  // Emotion (6)
  { name: 'happy', labelJa: '喜び (happy)', category: 'emotion', vrm0Alias: 'joy', mmdAliases: ['笑い', '笑顔', 'にこり', 'にっこり', '喜び', 'happy', 'smile'] },
  { name: 'angry', labelJa: '怒り (angry)', category: 'emotion', vrm0Alias: 'angry', mmdAliases: ['怒り', '怒る', '睨み', 'angry'] },
  { name: 'sad', labelJa: '悲しみ (sad)', category: 'emotion', vrm0Alias: 'sorrow', mmdAliases: ['悲しみ', '悲しい', '困る', '涙', 'sad', 'sorrow'] },
  { name: 'relaxed', labelJa: '安らぎ (relaxed)', category: 'emotion', vrm0Alias: 'fun', mmdAliases: ['和み', '穏やか', 'にっこり', '笑い', 'relaxed', 'fun'] },
  { name: 'surprised', labelJa: '驚き (surprised)', category: 'emotion', vrm0Alias: 'surprised', mmdAliases: ['びっくり', '驚き', '驚', 'surprised'] },
  { name: 'neutral', labelJa: '通常 (neutral)', category: 'emotion', vrm0Alias: 'neutral', mmdAliases: [] },

  // Blink (3)
  { name: 'blink', labelJa: 'まばたき (blink)', category: 'blink', vrm0Alias: 'blink', mmdAliases: ['まばたき', '閉じ目', 'blink'] },
  { name: 'blinkLeft', labelJa: '左ウィンク (blinkLeft)', category: 'blink', vrm0Alias: 'blink_l', mmdAliases: ['ウィンク', 'ウインク', 'ウィンク左', 'ウィンク２', 'blink_l'] },
  { name: 'blinkRight', labelJa: '右ウィンク (blinkRight)', category: 'blink', vrm0Alias: 'blink_r', mmdAliases: ['ウィンク右', 'ウインク右', 'ｳｨﾝｸ２右', 'blink_r'] },

  // LipSync (5)
  { name: 'aa', labelJa: '口：あ (aa)', category: 'lipSync', vrm0Alias: 'a', mmdAliases: ['あ', 'あ２', 'ワ', 'aa', 'a'] },
  { name: 'ih', labelJa: '口：い (ih)', category: 'lipSync', vrm0Alias: 'i', mmdAliases: ['い', 'い２', 'ih', 'i'] },
  { name: 'ou', labelJa: '口：う (ou)', category: 'lipSync', vrm0Alias: 'u', mmdAliases: ['う', 'う２', 'ou', 'u'] },
  { name: 'ee', labelJa: '口：え (ee)', category: 'lipSync', vrm0Alias: 'e', mmdAliases: ['え', 'え２', 'ee', 'e'] },
  { name: 'oh', labelJa: '口：お (oh)', category: 'lipSync', vrm0Alias: 'o', mmdAliases: ['お', 'お２', 'oh', 'o'] },

  // LookAt (4)
  { name: 'lookUp', labelJa: '視線：上 (lookUp)', category: 'lookAt', vrm0Alias: 'lookup', mmdAliases: [] },
  { name: 'lookDown', labelJa: '視線：下 (lookDown)', category: 'lookAt', vrm0Alias: 'lookdown', mmdAliases: [] },
  { name: 'lookLeft', labelJa: '視線：左 (lookLeft)', category: 'lookAt', vrm0Alias: 'lookleft', mmdAliases: [] },
  { name: 'lookRight', labelJa: '視線：右 (lookRight)', category: 'lookAt', vrm0Alias: 'lookright', mmdAliases: [] },
];

export const EXPRESSION_CATEGORY_LABELS_JA = {
  emotion: '感情 (Emotion)',
  blink: 'まばたき (Blink)',
  lipSync: 'リップシンク (LipSync)',
  lookAt: '視線 (LookAt)',
  custom: 'モデル固有 / カスタム',
};

/**
 * Map a Japanese MMD morph name (from VMD morph frames) to a VRM 1.0 preset name.
 */
export const MMD_MORPH_TO_VRM_EXPRESSION = (() => {
  const map = {};
  for (const item of EXPRESSION_PRESET_CATALOG) {
    for (const alias of item.mmdAliases) {
      if (!(alias in map)) {
        map[alias] = item.name;
      }
    }
  }
  return map;
})();

/**
 * Build a schema_version 1 overrides JSON candidate object for recorded
 * expression manual adjustments (compatible with py-core/himorogi_overrides.py
 * where "expressions" is a recognized top-level section; export is Phase 4).
 */
export function buildExpressionOverridesCandidate(candidatesMap, modelLabel = '') {
  const weights = {};
  const entries = Object.entries(candidatesMap || {}).sort((a, b) => a[0].localeCompare(b[0]));
  for (const [name, rec] of entries) {
    const val = typeof rec === 'number' ? rec : Number(rec?.weight);
    if (!Number.isFinite(val)) continue;
    weights[name] = Math.round(Math.max(0, Math.min(1, val)) * 1000) / 1000;
  }
  return {
    schema_version: 1,
    description: modelLabel
      ? `Himorogi Web Viewer Phase 3 expression manual-adjustment candidates (${modelLabel}; export in Phase 4)`
      : 'Himorogi Web Viewer Phase 3 expression manual-adjustment candidates (export in Phase 4)',
    expressions: {
      weight_adjustments: weights,
    },
  };
}