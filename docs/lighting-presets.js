/**
 * Himorogi Web Viewer — Per-Material-System Lighting Rigs & Background Manager (Phase 1 + Phase 5).
 *
 * SPEC.md lighting philosophy (3 distinct material lighting systems — NEVER one shared scene light):
 *   1. PBR (glTF / plain VRM MeshStandardMaterial / MeshPhysicalMaterial):
 *        Metallic-roughness PBR. Environment lighting primarily via IBL (RoomEnvironment
 *        PMREM-converted into scene.environment) + dedicated PBR key & rim lights.
 *   2. MToon (VRM MToonNodeMaterial):
 *        Toon shading (lit -> shade color gradient). Receives light at the intensities
 *        three-vrm's MToonNodeMaterial expects (Phase 1 baseline: key=2.2, fill=0.7, hemi=0.85).
 *        Dual-structure VRM awareness: when a VRM contains BOTH MToon and plain PBR materials,
 *        scene.environment stays null (so MToon is untouched by IBL) while optional per-material
 *        IBL envMap is attached strictly to the non-MToon PBR sub-materials.
 *   3. MMD (PMX / three-mmd MMDToonMaterial):
 *        Diffuse / specular / ambient 3-color + sphere map + toon ramp (D3D9 generation).
 *        Environment lighting comes from each material's own ambient color — NEVER boost with
 *        scene ambient/hemisphere light, keep directional key <= 1.0 (default 0.85), and NEVER
 *        apply environment maps (IBL) to MMD materials.
 */

import * as THREE from 'three';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';

const DEG2RAD = Math.PI / 180;

// Legacy Phase 1 preset specs preserved verbatim for backwards compatibility
export const LIGHTING_PRESET_SPECS = {
  vrm: {
    id: 'vrm',
    label: 'VRM / MToon リグ',
    summary: 'key=2.2, fill=0.7, hemi=0.85, IBL=off',
    keyColor: 0xffffff,
    keyIntensity: 2.2,
    keyPosition: [1.5, 2.2, 2.0],
    fillColor: 0xdce8ff,
    fillIntensity: 0.7,
    fillPosition: [-2.0, 1.2, -1.5],
    hemiSkyColor: 0xf2f6ff,
    hemiGroundColor: 0x262c3a,
    hemiIntensity: 0.85,
  },
  pmx: {
    id: 'pmx',
    label: 'PMX / MMD 専用リグ',
    summary: 'key=0.85 (<=1.0), fill=0, ambient/hemi=0, IBL=off',
    keyColor: 0xffffff,
    keyIntensity: 0.85,
    keyPosition: [0.8, 1.6, 1.4],
    fillIntensity: 0,
    hemiIntensity: 0,
  },
};

export const IBL_PRESETS = [
  { id: 'room', label: 'RoomEnvironment (既定・three.js標準)' },
  { id: 'studio_soft', label: 'ソフトスタジオ (均等ソフトボックス)' },
  { id: 'studio_warm', label: 'ウォームスタジオ (暖色キー + 寒色バウンス)' },
  { id: 'daylight', label: 'デイライト (空光 + 地面反射)' },
  { id: 'off', label: 'IBL OFF (環境マップ無効)' },
];

export const BACKGROUND_PRESETS = [
  { id: 'dark_studio', label: 'ダークスタジオ (既定)', mode: 'color', color: '#131722' },
  { id: 'charcoal', label: 'チャコール', mode: 'color', color: '#232732' },
  { id: 'mid_gray', label: 'ニュートラルグレー (50%)', mode: 'color', color: '#6e737d' },
  { id: 'light_studio', label: 'ライトスタジオ', mode: 'color', color: '#e5e7eb' },
  { id: 'white', label: '純白 (#FFFFFF)', mode: 'color', color: '#ffffff' },
  { id: 'black', label: '純黒 (#000000)', mode: 'color', color: '#000000' },
  { id: 'chroma_green', label: 'クロマキー緑 (#00B140)', mode: 'color', color: '#00b140' },
  { id: 'chroma_blue', label: 'クロマキー青 (#0047BB)', mode: 'color', color: '#0047bb' },
  {
    id: 'grad_dark',
    label: 'グラデーション: ダークスタジオ',
    mode: 'gradient',
    topColor: '#1e293b',
    bottomColor: '#090d16',
  },
  {
    id: 'grad_sky',
    label: 'グラデーション: ソフトスカイ',
    mode: 'gradient',
    topColor: '#60a5fa',
    bottomColor: '#e0f2fe',
  },
  {
    id: 'grad_sunset',
    label: 'グラデーション: サンセット',
    mode: 'gradient',
    topColor: '#312e81',
    bottomColor: '#fb923c',
  },
  {
    id: 'grad_pastel',
    label: 'グラデーション: パステルスタジオ',
    mode: 'gradient',
    topColor: '#f5d0fe',
    bottomColor: '#dbeafe',
  },
  {
    id: 'transparent',
    label: '透過背景プレビュー (チェッカーボード)',
    mode: 'transparent',
    color: '#131722',
  },
  {
    id: 'room_env_bg',
    label: '環境背景: RoomEnvironment 背景',
    mode: 'room-env',
    color: '#131722',
  },
];

export const DEFAULT_SYSTEM_CONFIGS = {
  pbr: {
    keyIntensity: 1.25,
    keyColor: '#ffffff',
    keyAzimuth: 35,
    keyElevation: 52,
    rimIntensity: 0.35,
    rimColor: '#d8e6ff',
    iblPreset: 'room',
    iblIntensity: 1.0,
    iblRotationDeg: 0,
  },
  mtoon: {
    keyIntensity: 2.2,
    keyColor: '#ffffff',
    keyAzimuth: 37,
    keyElevation: 41,
    fillIntensity: 0.7,
    fillColor: '#dce8ff',
    hemiIntensity: 0.85,
    hemiSkyColor: '#f2f6ff',
    hemiGroundColor: '#262c3a',
    dualPbrIblEnabled: true,
  },
  mmd: {
    keyIntensity: 0.85,
    keyColor: '#ffffff',
    keyAzimuth: 30,
    keyElevation: 45,
  },
};

export const LIGHTING_SYSTEM_PRESETS = {
  pbr: [
    {
      id: 'pbr_room_default',
      label: 'PBR 標準 (RoomEnvironment IBL + キー)',
      config: { ...DEFAULT_SYSTEM_CONFIGS.pbr },
    },
    {
      id: 'pbr_studio_bright',
      label: 'PBR ブライトスタジオ (強IBL)',
      config: {
        keyIntensity: 1.45,
        keyColor: '#fffaf2',
        keyAzimuth: 42,
        keyElevation: 55,
        rimIntensity: 0.5,
        rimColor: '#cfe2ff',
        iblPreset: 'studio_soft',
        iblIntensity: 1.3,
        iblRotationDeg: 30,
      },
    },
    {
      id: 'pbr_dramatic',
      label: 'PBR ドラマチック (強キー・弱IBL)',
      config: {
        keyIntensity: 2.1,
        keyColor: '#ffe8cc',
        keyAzimuth: 60,
        keyElevation: 38,
        rimIntensity: 0.65,
        rimColor: '#93c5fd',
        iblPreset: 'studio_warm',
        iblIntensity: 0.55,
        iblRotationDeg: -45,
      },
    },
    {
      id: 'pbr_daylight',
      label: 'PBR デイライト (屋外自然光)',
      config: {
        keyIntensity: 1.6,
        keyColor: '#fffdf5',
        keyAzimuth: 25,
        keyElevation: 62,
        rimIntensity: 0.25,
        rimColor: '#bfdbfe',
        iblPreset: 'daylight',
        iblIntensity: 1.15,
        iblRotationDeg: 0,
      },
    },
  ],
  mtoon: [
    {
      id: 'mtoon_default',
      label: 'MToon 標準 (Phase 1 既定: key=2.2)',
      config: { ...DEFAULT_SYSTEM_CONFIGS.mtoon },
    },
    {
      id: 'mtoon_flat_check',
      label: 'MToon フラット確認 (均等・陰控えめ)',
      config: {
        keyIntensity: 1.75,
        keyColor: '#ffffff',
        keyAzimuth: 15,
        keyElevation: 35,
        fillIntensity: 0.95,
        fillColor: '#eef4ff',
        hemiIntensity: 1.1,
        hemiSkyColor: '#ffffff',
        hemiGroundColor: '#525b70',
        dualPbrIblEnabled: true,
      },
    },
    {
      id: 'mtoon_high_contrast',
      label: 'MToon 陰影くっきり (斜光・トゥーン境界確認)',
      config: {
        keyIntensity: 2.6,
        keyColor: '#fff9f0',
        keyAzimuth: 65,
        keyElevation: 32,
        fillIntensity: 0.35,
        fillColor: '#bfd4ff',
        hemiIntensity: 0.5,
        hemiSkyColor: '#dbeafe',
        hemiGroundColor: '#1e2433',
        dualPbrIblEnabled: true,
      },
    },
    {
      id: 'mtoon_backlight',
      label: 'MToon 逆光・リム確認',
      config: {
        keyIntensity: 2.3,
        keyColor: '#fff2e2',
        keyAzimuth: -145,
        keyElevation: 34,
        fillIntensity: 0.8,
        fillColor: '#e0edff',
        hemiIntensity: 0.75,
        hemiSkyColor: '#e2e8f0',
        hemiGroundColor: '#273042',
        dualPbrIblEnabled: true,
      },
    },
  ],
  mmd: [
    {
      id: 'mmd_default',
      label: 'MMD 標準 (Phase 1 既定: key=0.85, IBL=OFF)',
      config: { ...DEFAULT_SYSTEM_CONFIGS.mmd },
    },
    {
      id: 'mmd_soft',
      label: 'MMD 柔らかめ (key=0.70, 白飛び防止)',
      config: {
        keyIntensity: 0.7,
        keyColor: '#ffffff',
        keyAzimuth: 24,
        keyElevation: 48,
      },
    },
    {
      id: 'mmd_max_safe',
      label: 'MMD 上限基準 (key=1.00, 想定光量上限)',
      config: {
        keyIntensity: 1.0,
        keyColor: '#ffffff',
        keyAzimuth: 32,
        keyElevation: 45,
      },
    },
    {
      id: 'mmd_side_check',
      label: 'MMD 斜光・陰影チェック (key=0.85)',
      config: {
        keyIntensity: 0.85,
        keyColor: '#fffaf5',
        keyAzimuth: 68,
        keyElevation: 35,
      },
    },
  ],
};

function clamp(v, min, max, fallback) {
  const n = Number(v);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, n));
}

function sphericalToPosition(azimuthDeg, elevationDeg, radius = 3.3) {
  const az = Number(azimuthDeg || 0) * DEG2RAD;
  const el = Number(elevationDeg || 0) * DEG2RAD;
  const cosEl = Math.cos(el);
  return [
    Math.sin(az) * cosEl * radius,
    Math.sin(el) * radius,
    Math.cos(az) * cosEl * radius,
  ];
}

function createProceduralEnvScene(presetId) {
  if (presetId === 'room') {
    return new RoomEnvironment();
  }

  const envScene = new THREE.Scene();
  const makeCard = (colorHex, intensity, size, pos, lookAtZero = true) => {
    const geom = new THREE.PlaneGeometry(size[0], size[1]);
    const mat = new THREE.MeshBasicMaterial({
      color: new THREE.Color(colorHex).multiplyScalar(intensity),
      side: THREE.DoubleSide,
    });
    const mesh = new THREE.Mesh(geom, mat);
    mesh.position.set(pos[0], pos[1], pos[2]);
    if (lookAtZero) mesh.lookAt(0, 0, 0);
    envScene.add(mesh);
  };

  const domeGeom = new THREE.BoxGeometry(16, 16, 16);
  let baseColor = 0x262b36;
  if (presetId === 'studio_soft') baseColor = 0x3b4252;
  else if (presetId === 'studio_warm') baseColor = 0x2d262b;
  else if (presetId === 'daylight') baseColor = 0x4b74a6;

  const domeMat = new THREE.MeshBasicMaterial({
    color: baseColor,
    side: THREE.BackSide,
  });
  envScene.add(new THREE.Mesh(domeGeom, domeMat));

  if (presetId === 'studio_soft') {
    makeCard(0xffffff, 2.2, [8, 8], [0, 6.5, 0]);
    makeCard(0xf8fafc, 1.5, [6, 5], [6, 2.5, 4]);
    makeCard(0xe2e8f0, 1.3, [6, 5], [-6, 2.2, 4]);
    makeCard(0xdbeafe, 1.1, [7, 4], [0, 3.0, -6.5]);
    makeCard(0x475569, 0.7, [10, 10], [0, -6.0, 0]);
  } else if (presetId === 'studio_warm') {
    makeCard(0xffe4c4, 2.6, [6, 6], [5.5, 4.5, 4.0]);
    makeCard(0xfff1dc, 1.6, [7, 5], [0, 6.5, 1.0]);
    makeCard(0x93c5fd, 1.4, [6, 5], [-6.0, 2.0, -2.0]);
    makeCard(0x334155, 0.6, [10, 10], [0, -6.0, 0]);
  } else {
    makeCard(0xfffef0, 3.2, [4.5, 4.5], [4.0, 6.5, 3.5]);
    makeCard(0x93c5fd, 1.5, [12, 12], [0, 7.0, 0]);
    makeCard(0xbae6fd, 1.1, [10, 5], [0, 2.0, 7.0]);
    makeCard(0xbae6fd, 1.0, [10, 5], [0, 2.0, -7.0]);
    makeCard(0x64748b, 0.65, [12, 12], [0, -6.5, 0]);
  }
  return envScene;
}

function createGradientCanvasTexture(topColor, bottomColor) {
  const canvas = document.createElement('canvas');
  canvas.width = 16;
  canvas.height = 512;
  const ctx = canvas.getContext('2d');
  if (ctx) {
    const grad = ctx.createLinearGradient(0, 0, 0, canvas.height);
    grad.addColorStop(0, topColor || '#1e293b');
    grad.addColorStop(1, bottomColor || '#090d16');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
  }
  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.needsUpdate = true;
  return tex;
}

function isPlainPbrMaterial(mat) {
  if (!mat) return false;
  if (mat.isMToonNodeMaterial || mat.isMToonMaterial) return false;
  const typeName = String(mat.type || mat.constructor?.name || '');
  if (typeName.includes('MToon') || typeName.includes('MMD')) return false;
  return Boolean(mat.isMeshStandardMaterial || mat.isMeshPhysicalMaterial);
}

export class LightingRigManager {
  constructor(scene) {
    this.scene = scene;
    this.renderer = null;
    this.pmremGenerator = null;
    this.iblCache = new Map();
    this.iblSupported = false;
    this.iblStatusNote = '未初期化';

    this.activeTarget = 'vrm';
    this.rigMode = 'auto';
    this.activeSystem = 'mtoon';
    this.modelMaterialProfile = {
      mtoonCount: 0,
      pbrCount: 0,
      mmdCount: 0,
      otherCount: 0,
      isDualVrmPbrMtoon: false,
    };
    this._attachedDualPbrRoot = null;
    this._dualPbrMaterials = new Set();

    this.configs = {
      pbr: { ...DEFAULT_SYSTEM_CONFIGS.pbr },
      mtoon: { ...DEFAULT_SYSTEM_CONFIGS.mtoon },
      mmd: { ...DEFAULT_SYSTEM_CONFIGS.mmd },
    };

    this.backgroundConfig = {
      presetId: 'dark_studio',
      mode: 'color',
      color: '#131722',
      topColor: '#1e293b',
      bottomColor: '#090d16',
    };
    this._gradientTexture = null;

    // 1) Dedicated PBR light rig (never shared with MToon or MMD)
    this.pbrRig = new THREE.Group();
    this.pbrRig.name = 'HimorogiLightingRig_PBR';
    this.pbrKey = new THREE.DirectionalLight(0xffffff, this.configs.pbr.keyIntensity);
    this.pbrRim = new THREE.DirectionalLight(0xd8e6ff, this.configs.pbr.rimIntensity);
    this.pbrRig.add(this.pbrKey, this.pbrRim);

    // 2) Dedicated MToon light rig (never shared with PBR or MMD)
    this.mtoonRig = new THREE.Group();
    this.mtoonRig.name = 'HimorogiLightingRig_MToon';
    const vSpec = LIGHTING_PRESET_SPECS.vrm;
    this.mtoonKey = new THREE.DirectionalLight(vSpec.keyColor, vSpec.keyIntensity);
    this.mtoonKey.position.set(...vSpec.keyPosition);
    this.mtoonFill = new THREE.DirectionalLight(vSpec.fillColor, vSpec.fillIntensity);
    this.mtoonFill.position.set(...vSpec.fillPosition);
    this.mtoonHemi = new THREE.HemisphereLight(
      vSpec.hemiSkyColor,
      vSpec.hemiGroundColor,
      vSpec.hemiIntensity
    );
    this.mtoonRig.add(this.mtoonKey, this.mtoonFill, this.mtoonHemi);
    this.vrmRig = this.mtoonRig;

    // 3) Dedicated MMD (PMX) light rig — completely isolated, NEVER shared
    this.mmdRig = new THREE.Group();
    this.mmdRig.name = 'HimorogiLightingRig_PMX';
    const pSpec = LIGHTING_PRESET_SPECS.pmx;
    this.mmdKey = new THREE.DirectionalLight(pSpec.keyColor, pSpec.keyIntensity);
    this.mmdKey.position.set(...pSpec.keyPosition);
    this.mmdRig.add(this.mmdKey);
    this.pmxRig = this.mmdRig;

    this._syncLightObjectsFromConfigs();
    this.setTarget('vrm');
  }

  initEnvironment(renderer) {
    this.renderer = renderer;
    if (!renderer) return false;
    try {
      this.pmremGenerator = new THREE.PMREMGenerator(renderer);
      if (typeof this.pmremGenerator.compileEquirectangularShader === 'function') {
        try {
          this.pmremGenerator.compileEquirectangularShader();
        } catch {
          // WebGPURenderer does not require compileEquirectangularShader
        }
      }
      this.iblSupported = true;
      this.iblStatusNote = 'PMREM IBL 利用可能 (RoomEnvironment 準備完了)';
      this._applyActiveRig();
      this._applyBackground();
      return true;
    } catch (err) {
      this.pmremGenerator = null;
      this.iblSupported = false;
      this.iblStatusNote = `IBL 初期化フォールバック: ${err instanceof Error ? err.message : String(err)}`;
      return false;
    }
  }

  _getOrCreateIblTexture(presetId) {
    if (!presetId || presetId === 'off' || !this.pmremGenerator) {
      return null;
    }
    if (this.iblCache.has(presetId)) {
      return this.iblCache.get(presetId).texture;
    }
    try {
      const envScene = createProceduralEnvScene(presetId);
      const rt = this.pmremGenerator.fromScene(envScene, 0.04);
      if (typeof envScene.dispose === 'function') {
        envScene.dispose();
      } else {
        envScene.traverse((obj) => {
          if (obj.geometry && typeof obj.geometry.dispose === 'function') obj.geometry.dispose();
          if (obj.material && typeof obj.material.dispose === 'function') obj.material.dispose();
        });
      }
      this.iblCache.set(presetId, { rt, texture: rt.texture });
      this.iblStatusNote = `IBL アクティブ (${presetId})`;
      return rt.texture;
    } catch (err) {
      this.iblStatusNote = `IBL 生成失敗 (${presetId}): ${err instanceof Error ? err.message : String(err)}`;
      return null;
    }
  }

  _syncLightObjectsFromConfigs() {
    const pbr = this.configs.pbr;
    this.pbrKey.intensity = clamp(pbr.keyIntensity, 0, 5, 1.25);
    this.pbrKey.color.set(pbr.keyColor || '#ffffff');
    this.pbrKey.position.set(...sphericalToPosition(pbr.keyAzimuth, pbr.keyElevation, 3.4));
    this.pbrRim.intensity = clamp(pbr.rimIntensity, 0, 3, 0.35);
    this.pbrRim.color.set(pbr.rimColor || '#d8e6ff');
    this.pbrRim.position.set(
      ...sphericalToPosition((pbr.keyAzimuth || 35) + 180, Math.max(10, (pbr.keyElevation || 52) * 0.55), 3.4)
    );

    const mt = this.configs.mtoon;
    this.mtoonKey.intensity = clamp(mt.keyIntensity, 0, 5, 2.2);
    this.mtoonKey.color.set(mt.keyColor || '#ffffff');
    this.mtoonKey.position.set(...sphericalToPosition(mt.keyAzimuth, mt.keyElevation, 3.32));
    this.mtoonFill.intensity = clamp(mt.fillIntensity, 0, 3, 0.7);
    this.mtoonFill.color.set(mt.fillColor || '#dce8ff');
    this.mtoonFill.position.set(
      ...sphericalToPosition((mt.keyAzimuth || 37) - 165, 25, 2.8)
    );
    this.mtoonHemi.intensity = clamp(mt.hemiIntensity, 0, 3, 0.85);
    this.mtoonHemi.color.set(mt.hemiSkyColor || '#f2f6ff');
    this.mtoonHemi.groundColor.set(mt.hemiGroundColor || '#262c3a');

    // MMD (PMX) rig light — strictly <= 1.0 cap, no fill, no ambient/hemisphere!
    const mmd = this.configs.mmd;
    mmd.keyIntensity = clamp(mmd.keyIntensity, 0, 1.0, 0.85);
    this.mmdKey.intensity = mmd.keyIntensity;
    this.mmdKey.color.set(mmd.keyColor || '#ffffff');
    this.mmdKey.position.set(...sphericalToPosition(mmd.keyAzimuth, mmd.keyElevation, 2.27));
  }

  _clearDualPbrEnvMaps() {
    for (const mat of this._dualPbrMaterials) {
      if (!mat) continue;
      if (mat.userData && mat.userData._himorogiDualEnvApplied) {
        mat.envMap = mat.userData._himorogiOrigEnvMap ?? null;
        if (mat.userData._himorogiOrigEnvMapIntensity !== undefined) {
          mat.envMapIntensity = mat.userData._himorogiOrigEnvMapIntensity;
        }
        delete mat.userData._himorogiDualEnvApplied;
        delete mat.userData._himorogiOrigEnvMap;
        delete mat.userData._himorogiOrigEnvMapIntensity;
        mat.needsUpdate = true;
      }
    }
    this._dualPbrMaterials.clear();
  }

  _syncDualVrmPbrIbl(applyDualIbl) {
    if (!applyDualIbl || this.activeTarget === 'pmx' || !this._attachedDualPbrRoot) {
      this._clearDualPbrEnvMaps();
      return;
    }
    const pbrCfg = this.configs.pbr;
    const tex = this._getOrCreateIblTexture(pbrCfg.iblPreset);
    if (!tex) {
      this._clearDualPbrEnvMaps();
      return;
    }

    const intensity = clamp(pbrCfg.iblIntensity, 0, 3, 1.0);
    const seen = new Set();
    this._attachedDualPbrRoot.traverse((obj) => {
      if (!obj.isMesh) return;
      const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
      for (const mat of mats) {
        if (!isPlainPbrMaterial(mat) || seen.has(mat)) continue;
        seen.add(mat);
        if (!mat.userData) mat.userData = {};
        if (!mat.userData._himorogiDualEnvApplied) {
          mat.userData._himorogiOrigEnvMap = mat.envMap ?? null;
          mat.userData._himorogiOrigEnvMapIntensity = mat.envMapIntensity;
          mat.userData._himorogiDualEnvApplied = true;
        }
        mat.envMap = tex;
        mat.envMapIntensity = intensity;
        mat.needsUpdate = true;
        this._dualPbrMaterials.add(mat);
      }
    });
  }

  _resolveEffectiveSystem() {
    if (this.activeTarget === 'pmx') {
      return 'mmd';
    }
    if (this.rigMode === 'pbr' || this.rigMode === 'mtoon' || this.rigMode === 'mmd') {
      return this.rigMode;
    }
    const prof = this.modelMaterialProfile;
    if (prof.pbrCount > 0 && prof.mtoonCount === 0) {
      return 'pbr';
    }
    return 'mtoon';
  }

  _applyActiveRig() {
    const sys = this._resolveEffectiveSystem();
    this.activeSystem = sys;

    for (const rig of [this.pbrRig, this.mtoonRig, this.mmdRig]) {
      if (rig.parent === this.scene) {
        this.scene.remove(rig);
      }
    }

    if (sys === 'mmd') {
      this.scene.add(this.mmdRig);
      this.scene.environment = null;
      this._clearDualPbrEnvMaps();
    } else if (sys === 'pbr') {
      this.scene.add(this.pbrRig);
      this._clearDualPbrEnvMaps();
      const pbrCfg = this.configs.pbr;
      const iblTex = this._getOrCreateIblTexture(pbrCfg.iblPreset);
      this.scene.environment = iblTex;
      if ('environmentIntensity' in this.scene) {
        this.scene.environmentIntensity = clamp(pbrCfg.iblIntensity, 0, 3, 1.0);
      }
      if (this.scene.environmentRotation && typeof this.scene.environmentRotation.set === 'function') {
        this.scene.environmentRotation.set(0, Number(pbrCfg.iblRotationDeg || 0) * DEG2RAD, 0);
      }
    } else {
      this.scene.add(this.mtoonRig);
      this.scene.environment = null;
      const dualActive =
        Boolean(this.configs.mtoon.dualPbrIblEnabled) &&
        Boolean(this.modelMaterialProfile.isDualVrmPbrMtoon);
      this._syncDualVrmPbrIbl(dualActive);
    }
  }

  setTarget(target) {
    const normalized = target === 'pmx' ? 'pmx' : 'vrm';
    this.activeTarget = normalized;
    if (normalized === 'pmx') {
      this._attachedDualPbrRoot = null;
      this.modelMaterialProfile = {
        mtoonCount: 0,
        pbrCount: 0,
        mmdCount: 1,
        otherCount: 0,
        isDualVrmPbrMtoon: false,
      };
    }
    this._syncLightObjectsFromConfigs();
    this._applyActiveRig();
    return this.getActiveSpec();
  }

  setModelMaterialProfile(profile, rootObject = null) {
    const p = profile || {};
    const mtoonCount = Number(p.mtoonCount || 0);
    const pbrCount = Number(p.pbrCount || 0);
    const mmdCount = Number(p.mmdCount || 0);
    const otherCount = Number(p.otherCount || 0);
    this.modelMaterialProfile = {
      mtoonCount,
      pbrCount,
      mmdCount,
      otherCount,
      isDualVrmPbrMtoon: mtoonCount > 0 && pbrCount > 0 && mmdCount === 0,
    };
    this._clearDualPbrEnvMaps();
    this._attachedDualPbrRoot = this.activeTarget === 'pmx' ? null : rootObject;
    this._applyActiveRig();
    return this.getActiveSpec();
  }

  setRigMode(mode) {
    if (mode === 'auto' || mode === 'pbr' || mode === 'mtoon' || mode === 'mmd') {
      this.rigMode = mode;
      this._applyActiveRig();
    }
    return this.getActiveSpec();
  }

  updateSystemConfig(system, patch) {
    if (!this.configs[system] || !patch || typeof patch !== 'object') {
      return this.getActiveSpec();
    }
    const next = { ...this.configs[system], ...patch };
    if (system === 'mmd') {
      next.keyIntensity = clamp(next.keyIntensity, 0, 1.0, 0.85);
    }
    this.configs[system] = next;
    this._syncLightObjectsFromConfigs();
    this._applyActiveRig();
    return this.getActiveSpec();
  }

  applyPreset(system, presetId) {
    const list = LIGHTING_SYSTEM_PRESETS[system] || [];
    const found = list.find((p) => p.id === presetId);
    if (!found) return this.getActiveSpec();
    this.configs[system] = { ...found.config };
    this._syncLightObjectsFromConfigs();
    this._applyActiveRig();
    return this.getActiveSpec();
  }

  resetSystem(system) {
    if (!DEFAULT_SYSTEM_CONFIGS[system]) return this.getActiveSpec();
    this.configs[system] = { ...DEFAULT_SYSTEM_CONFIGS[system] };
    this._syncLightObjectsFromConfigs();
    this._applyActiveRig();
    return this.getActiveSpec();
  }

  resetAllSystems() {
    this.rigMode = 'auto';
    this.configs = {
      pbr: { ...DEFAULT_SYSTEM_CONFIGS.pbr },
      mtoon: { ...DEFAULT_SYSTEM_CONFIGS.mtoon },
      mmd: { ...DEFAULT_SYSTEM_CONFIGS.mmd },
    };
    this._syncLightObjectsFromConfigs();
    this._applyActiveRig();
    return this.getActiveSpec();
  }

  setBackgroundConfig(patch) {
    if (!patch || typeof patch !== 'object') return this.backgroundConfig;
    if (patch.presetId) {
      const preset = BACKGROUND_PRESETS.find((b) => b.id === patch.presetId);
      if (preset) {
        this.backgroundConfig = {
          ...this.backgroundConfig,
          presetId: preset.id,
          mode: preset.mode,
          color: preset.color ?? this.backgroundConfig.color,
          topColor: preset.topColor ?? this.backgroundConfig.topColor,
          bottomColor: preset.bottomColor ?? this.backgroundConfig.bottomColor,
        };
      }
    }
    this.backgroundConfig = {
      ...this.backgroundConfig,
      ...patch,
    };
    this._applyBackground();
    return { ...this.backgroundConfig };
  }

  _disposeGradientTexture() {
    if (this._gradientTexture) {
      this._gradientTexture.dispose();
      this._gradientTexture = null;
    }
  }

  _applyBackground() {
    const bg = this.backgroundConfig;
    if (bg.mode === 'transparent') {
      this._disposeGradientTexture();
      this.scene.background = null;
      if (this.renderer && typeof this.renderer.setClearColor === 'function') {
        this.renderer.setClearColor(0x000000, 0);
      }
      return;
    }

    if (bg.mode === 'gradient') {
      this._disposeGradientTexture();
      this._gradientTexture = createGradientCanvasTexture(bg.topColor, bg.bottomColor);
      this.scene.background = this._gradientTexture;
      if (this.renderer && typeof this.renderer.setClearColor === 'function') {
        this.renderer.setClearColor(new THREE.Color(bg.bottomColor || '#090d16'), 1);
      }
      return;
    }

    if (bg.mode === 'room-env') {
      this._disposeGradientTexture();
      const envTex = this._getOrCreateIblTexture('room');
      if (envTex) {
        this.scene.background = envTex;
        if ('backgroundBlurriness' in this.scene) {
          this.scene.backgroundBlurriness = 0.25;
        }
      } else {
        this.scene.background = new THREE.Color(bg.color || '#131722');
      }
      if (this.activeTarget === 'pmx') {
        this.scene.environment = null;
      }
      return;
    }

    this._disposeGradientTexture();
    const col = new THREE.Color(bg.color || '#131722');
    this.scene.background = col;
    if (this.renderer && typeof this.renderer.setClearColor === 'function') {
      this.renderer.setClearColor(col, 1);
    }
  }

  getActiveSpec() {
    const sys = this.activeSystem;
    if (sys === 'mmd') {
      const c = this.configs.mmd;
      return {
        id: 'mmd',
        system: 'mmd',
        label: 'PMX / MMD 専用リグ',
        summary: `key=${c.keyIntensity.toFixed(2)} (<=1.0), fill=0, ambient/hemi=0, IBL=OFF`,
        lockedForPmx: this.activeTarget === 'pmx',
      };
    }
    if (sys === 'pbr') {
      const c = this.configs.pbr;
      const iblTag =
        c.iblPreset === 'off'
          ? 'IBL=OFF'
          : `IBL=${c.iblPreset}(${c.iblIntensity.toFixed(2)})`;
      return {
        id: 'pbr',
        system: 'pbr',
        label: 'PBR / IBL リグ',
        summary: `key=${c.keyIntensity.toFixed(2)}, rim=${c.rimIntensity.toFixed(2)}, ${iblTag}`,
        lockedForPmx: false,
      };
    }
    const c = this.configs.mtoon;
    const dualTag =
      this.modelMaterialProfile.isDualVrmPbrMtoon && c.dualPbrIblEnabled
        ? `Dual-PBR-IBL=ON(${this.configs.pbr.iblIntensity.toFixed(2)})`
        : 'IBL=OFF';
    return {
      id: 'mtoon',
      system: 'mtoon',
      label: 'VRM / MToon リグ',
      summary: `key=${c.keyIntensity.toFixed(2)}, fill=${c.fillIntensity.toFixed(2)}, hemi=${c.hemiIntensity.toFixed(2)}, ${dualTag}`,
      lockedForPmx: false,
    };
  }

  getState() {
    return {
      activeTarget: this.activeTarget,
      rigMode: this.rigMode,
      activeSystem: this.activeSystem,
      iblSupported: this.iblSupported,
      iblStatusNote: this.iblStatusNote,
      modelMaterialProfile: { ...this.modelMaterialProfile },
      configs: {
        pbr: { ...this.configs.pbr },
        mtoon: { ...this.configs.mtoon },
        mmd: { ...this.configs.mmd },
      },
      backgroundConfig: { ...this.backgroundConfig },
      activeSpec: this.getActiveSpec(),
    };
  }

  dispose() {
    this._clearDualPbrEnvMaps();
    this._disposeGradientTexture();
    for (const entry of this.iblCache.values()) {
      if (entry?.rt && typeof entry.rt.dispose === 'function') {
        entry.rt.dispose();
      }
    }
    this.iblCache.clear();
    if (this.pmremGenerator && typeof this.pmremGenerator.dispose === 'function') {
      this.pmremGenerator.dispose();
      this.pmremGenerator = null;
    }
  }
}
