/**
 * Himorogi Web Viewer — MToon Material Inspector & Live Display Editor (Phase 5).
 *
 * SPEC.md scope:
 *   - Material editing strictly within the MToon parameter range (MToonNodeMaterial / MToonMaterial).
 *   - Non-MToon materials (plain PBR, MMDToonMaterial, unlit/basic) are detected and listed
 *     for transparency & lighting-system profiling, but marked read-only (out of MToon edit scope).
 *   - No mesh or weight editing. Non-destructive display-side edits with full snapshot/reset.
 */

import * as THREE from 'three';
import { VRMExpressionMaterialColorBind } from '@pixiv/three-vrm';

const _snapshotStore = new WeakMap();

function clamp(v, min, max, fallback) {
  const n = Number(v);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, n));
}

function colorToHex(col, fallback = '#ffffff') {
  if (!col || typeof col.getHexString !== 'function') return fallback;
  return '#' + col.getHexString();
}

export function isMToonMaterialInstance(mat) {
  if (!mat) return false;
  if (mat.isMToonNodeMaterial || mat.isMToonMaterial) return true;
  const t = String(mat.type || mat.constructor?.name || '');
  return t.includes('MToon');
}

export function classifyMaterialSystem(mat) {
  if (!mat) return 'other';
  if (isMToonMaterialInstance(mat)) return 'mtoon';
  const t = String(mat.type || mat.constructor?.name || '');
  if (t.includes('MMD')) return 'mmd';
  if (mat.isMeshStandardMaterial || mat.isMeshPhysicalMaterial) return 'pbr';
  return 'other';
}

export function computeMaterialSystemProfile(rootObject) {
  const seen = new Set();
  let mtoonCount = 0;
  let pbrCount = 0;
  let mmdCount = 0;
  let otherCount = 0;

  if (rootObject && typeof rootObject.traverse === 'function') {
    rootObject.traverse((obj) => {
      if (!obj.isMesh) return;
      const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
      for (const m of mats) {
        if (!m || seen.has(m) || m.isOutline) continue;
        seen.add(m);
        const sys = classifyMaterialSystem(m);
        if (sys === 'mtoon') mtoonCount += 1;
        else if (sys === 'pbr') pbrCount += 1;
        else if (sys === 'mmd') mmdCount += 1;
        else otherCount += 1;
      }
    });
  }

  return {
    mtoonCount,
    pbrCount,
    mmdCount,
    otherCount,
    totalUnique: seen.size,
    isDualVrmPbrMtoon: mtoonCount > 0 && pbrCount > 0 && mmdCount === 0,
  };
}

export function readMToonParams(mat) {
  return {
    colorHex: colorToHex(mat.color, '#ffffff'),
    shadeColorHex: colorToHex(mat.shadeColorFactor, '#b3b3b3'),
    shadingShiftFactor: clamp(mat.shadingShiftFactor, -1, 1, 0),
    shadingToonyFactor: clamp(mat.shadingToonyFactor, 0, 1, 0.9),
    giEqualizationFactor: clamp(mat.giEqualizationFactor, 0, 1, 0.9),
    parametricRimColorHex: colorToHex(mat.parametricRimColorFactor, '#000000'),
    parametricRimFresnelPowerFactor: clamp(mat.parametricRimFresnelPowerFactor, 0, 20, 5),
    parametricRimLiftFactor: clamp(mat.parametricRimLiftFactor, 0, 1, 0),
    rimLightingMixFactor: clamp(mat.rimLightingMixFactor, 0, 1, 1),
    matcapColorHex: colorToHex(mat.matcapFactor, '#ffffff'),
    emissiveColorHex: colorToHex(mat.emissive, '#000000'),
    emissiveIntensity: clamp(mat.emissiveIntensity, 0, 5, 1),
    outlineWidthMode: String(mat.outlineWidthMode || 'none'),
    outlineWidthFactor: clamp(mat.outlineWidthFactor, 0, 0.05, 0),
    outlineColorHex: colorToHex(mat.outlineColorFactor, '#000000'),
    outlineLightingMixFactor: clamp(mat.outlineLightingMixFactor, 0, 1, 1),
    opacity: clamp(mat.opacity, 0, 1, 1),
    doubleSided: mat.side === THREE.DoubleSide,
    uvAnimationScrollXSpeedFactor: clamp(mat.uvAnimationScrollXSpeedFactor, -2, 2, 0),
    uvAnimationScrollYSpeedFactor: clamp(mat.uvAnimationScrollYSpeedFactor, -2, 2, 0),
    uvAnimationRotationSpeedFactor: clamp(mat.uvAnimationRotationSpeedFactor, -2, 2, 0),
  };
}

function ensureOriginalSnapshot(mat) {
  if (!_snapshotStore.has(mat)) {
    _snapshotStore.set(mat, {
      params: readMToonParams(mat),
      origSide: mat.side,
    });
  }
  return _snapshotStore.get(mat);
}

function normalizeOutlineBaseName(name) {
  return String(name || '')
    .replace(/\s*\(outline\)\s*$/i, '')
    .replace(/_outline$/i, '')
    .trim();
}

/** Every place where an expression of this model changes the colour of a material. */
function collectColorBinds(expressionManager) {
  const found = [];
  for (const expression of expressionManager?.expressions || []) {
    for (const bind of expression.binds) {
      if (bind instanceof VRMExpressionMaterialColorBind) found.push({ expression, bind });
    }
  }
  return found;
}

/**
 * Run an edit on the resting colours of a material. A colour bind keeps the colour it found when it
 * was made and puts it back on every update, so the binds are made anew from the edited colours.
 */
function editRestingMaterial(entry, edit) {
  for (const { bind } of entry.colorBinds) bind.clearAppliedWeight();
  edit();
  for (const c of entry.colorBinds) {
    const { material, type, targetValue, targetAlpha } = c.bind;
    c.expression.deleteBind(c.bind);
    c.bind = new VRMExpressionMaterialColorBind({ material, type, targetValue, targetAlpha });
    c.expression.addBind(c.bind);
  }
  entry.current = readMToonParams(entry.material);
  entry.modified = isEntryModified(entry.original, entry.current);
  if (entry.colorBinds.length > 0) entry.expressionManager.update();
  return entry.current;
}

export function inspectSessionMaterials(session) {
  const root = session?.vrm?.scene || session?.mesh || session?.rootGroup || null;
  if (!root) {
    return {
      profile: computeMaterialSystemProfile(null),
      materials: [],
      mtoonEntries: [],
    };
  }

  // Read the resting colours, not the ones an active expression shows.
  const expressionManager = session?.vrm?.expressionManager || null;
  const colorBinds = collectColorBinds(expressionManager);
  for (const { bind } of colorBinds) bind.clearAppliedWeight();

  const profile = computeMaterialSystemProfile(root);
  const baseByMaterial = new Map();
  const outlineMaterials = [];

  root.traverse((obj) => {
    if (!obj.isMesh) return;
    const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
    for (const mat of mats) {
      if (!mat) continue;
      if (mat.isOutline) {
        if (!outlineMaterials.includes(mat)) outlineMaterials.push(mat);
        continue;
      }
      if (baseByMaterial.has(mat)) {
        baseByMaterial.get(mat).meshNames.add(obj.name || '(mesh)');
        continue;
      }
      const system = classifyMaterialSystem(mat);
      const editable = system === 'mtoon';
      if (editable) {
        ensureOriginalSnapshot(mat);
      }
      const textures = [];
      if (mat.map) textures.push('BaseMap');
      if (mat.shadeMultiplyTexture) textures.push('ShadeMap');
      if (mat.normalMap) textures.push('Normal');
      if (mat.matcapTexture) textures.push('MatCap');
      if (mat.rimMultiplyTexture) textures.push('RimMap');
      if (mat.emissiveMap) textures.push('Emissive');
      if (mat.outlineWidthMultiplyTexture) textures.push('OutlineMap');

      baseByMaterial.set(mat, {
        index: baseByMaterial.size,
        id: mat.uuid || `mat_${baseByMaterial.size}`,
        name: mat.name || `Material_${baseByMaterial.size}`,
        typeName: mat.type || mat.constructor?.name || 'Material',
        system,
        editable,
        transparent: Boolean(mat.transparent),
        alphaTest: Number(mat.alphaTest || 0),
        textures,
        meshNames: new Set([obj.name || '(mesh)']),
        material: mat,
        linkedOutlines: [],
      });
    }
  });

  const entries = Array.from(baseByMaterial.values());
  for (const outMat of outlineMaterials) {
    ensureOriginalSnapshot(outMat);
    const baseName = normalizeOutlineBaseName(outMat.name);
    const match = entries.find(
      (e) => e.editable && (e.name === baseName || normalizeOutlineBaseName(e.name) === baseName)
    );
    if (match) {
      match.linkedOutlines.push(outMat);
    }
  }

  for (const e of entries) {
    e.meshCount = e.meshNames.size;
    e.meshNames = Array.from(e.meshNames);
    if (e.editable) {
      const snap = ensureOriginalSnapshot(e.material);
      e.original = { ...snap.params };
      e.current = readMToonParams(e.material);
      e.modified = isEntryModified(e.original, e.current);
      e.hasOutlinePass = e.linkedOutlines.length > 0 || e.current.outlineWidthMode !== 'none';
      e.expressionManager = expressionManager;
      e.colorBinds = colorBinds.filter(
        ({ bind }) => bind.material === e.material || e.linkedOutlines.includes(bind.material)
      );
    }
  }
  if (colorBinds.length > 0) expressionManager.update();

  return {
    profile,
    materials: entries,
    mtoonEntries: entries.filter((e) => e.editable),
  };
}

export function isEntryModified(orig, cur) {
  if (!orig || !cur) return false;
  for (const k of Object.keys(orig)) {
    const a = orig[k];
    const b = cur[k];
    if (typeof a === 'number' && typeof b === 'number') {
      if (Math.abs(a - b) > 1e-4) return true;
    } else if (a !== b) {
      return true;
    }
  }
  return false;
}

function applySingleMToonMaterial(mat, patch, isOutlinePass = false) {
  if (!mat) return;
  let structuralChange = false;

  if (!isOutlinePass) {
    if (patch.colorHex !== undefined && mat.color && typeof mat.color.set === 'function') {
      mat.color.set(patch.colorHex);
    }
    if (patch.shadeColorHex !== undefined && mat.shadeColorFactor && typeof mat.shadeColorFactor.set === 'function') {
      mat.shadeColorFactor.set(patch.shadeColorHex);
    }
    if (patch.shadingShiftFactor !== undefined && 'shadingShiftFactor' in mat) {
      mat.shadingShiftFactor = clamp(patch.shadingShiftFactor, -1, 1, 0);
    }
    if (patch.shadingToonyFactor !== undefined && 'shadingToonyFactor' in mat) {
      mat.shadingToonyFactor = clamp(patch.shadingToonyFactor, 0, 1, 0.9);
    }
    if (patch.giEqualizationFactor !== undefined && 'giEqualizationFactor' in mat) {
      mat.giEqualizationFactor = clamp(patch.giEqualizationFactor, 0, 1, 0.9);
    }
    if (patch.parametricRimColorHex !== undefined && mat.parametricRimColorFactor && typeof mat.parametricRimColorFactor.set === 'function') {
      mat.parametricRimColorFactor.set(patch.parametricRimColorHex);
    }
    if (patch.parametricRimFresnelPowerFactor !== undefined && 'parametricRimFresnelPowerFactor' in mat) {
      mat.parametricRimFresnelPowerFactor = clamp(patch.parametricRimFresnelPowerFactor, 0, 20, 5);
    }
    if (patch.parametricRimLiftFactor !== undefined && 'parametricRimLiftFactor' in mat) {
      mat.parametricRimLiftFactor = clamp(patch.parametricRimLiftFactor, 0, 1, 0);
    }
    if (patch.rimLightingMixFactor !== undefined && 'rimLightingMixFactor' in mat) {
      mat.rimLightingMixFactor = clamp(patch.rimLightingMixFactor, 0, 1, 1);
    }
    if (patch.matcapColorHex !== undefined && mat.matcapFactor && typeof mat.matcapFactor.set === 'function') {
      mat.matcapFactor.set(patch.matcapColorHex);
    }
    if (patch.emissiveColorHex !== undefined && mat.emissive && typeof mat.emissive.set === 'function') {
      mat.emissive.set(patch.emissiveColorHex);
    }
    if (patch.emissiveIntensity !== undefined && 'emissiveIntensity' in mat) {
      mat.emissiveIntensity = clamp(patch.emissiveIntensity, 0, 5, 1);
    }
    if (patch.opacity !== undefined && 'opacity' in mat) {
      mat.opacity = clamp(patch.opacity, 0, 1, 1);
    }
    if (patch.doubleSided !== undefined) {
      const nextSide = patch.doubleSided ? THREE.DoubleSide : THREE.FrontSide;
      if (mat.side !== nextSide) {
        mat.side = nextSide;
        structuralChange = true;
      }
    }
    if (patch.uvAnimationScrollXSpeedFactor !== undefined && 'uvAnimationScrollXSpeedFactor' in mat) {
      mat.uvAnimationScrollXSpeedFactor = clamp(patch.uvAnimationScrollXSpeedFactor, -2, 2, 0);
    }
    if (patch.uvAnimationScrollYSpeedFactor !== undefined && 'uvAnimationScrollYSpeedFactor' in mat) {
      mat.uvAnimationScrollYSpeedFactor = clamp(patch.uvAnimationScrollYSpeedFactor, -2, 2, 0);
    }
    if (patch.uvAnimationRotationSpeedFactor !== undefined && 'uvAnimationRotationSpeedFactor' in mat) {
      mat.uvAnimationRotationSpeedFactor = clamp(patch.uvAnimationRotationSpeedFactor, -2, 2, 0);
    }
  }

  if (patch.outlineWidthFactor !== undefined && 'outlineWidthFactor' in mat) {
    mat.outlineWidthFactor = clamp(patch.outlineWidthFactor, 0, 0.05, 0);
  }
  if (patch.outlineColorHex !== undefined && mat.outlineColorFactor && typeof mat.outlineColorFactor.set === 'function') {
    mat.outlineColorFactor.set(patch.outlineColorHex);
  }
  if (patch.outlineLightingMixFactor !== undefined && 'outlineLightingMixFactor' in mat) {
    mat.outlineLightingMixFactor = clamp(patch.outlineLightingMixFactor, 0, 1, 1);
  }

  if (typeof mat.update === 'function') {
    mat.update();
  }
  if (structuralChange) {
    mat.needsUpdate = true;
  }
}

export function applyMToonPatchToEntry(entry, patch) {
  if (!entry || !entry.editable || !entry.material) return null;
  ensureOriginalSnapshot(entry.material);
  return editRestingMaterial(entry, () => {
    applySingleMToonMaterial(entry.material, patch, false);
    for (const outMat of entry.linkedOutlines || []) {
      ensureOriginalSnapshot(outMat);
      applySingleMToonMaterial(outMat, patch, true);
    }
  });
}

export function resetMToonEntry(entry) {
  if (!entry || !entry.editable || !entry.material) return null;
  const snap = _snapshotStore.get(entry.material);
  if (!snap) return null;
  const current = editRestingMaterial(entry, () => {
    applySingleMToonMaterial(entry.material, snap.params, false);
    if (entry.material.side !== snap.origSide) {
      entry.material.side = snap.origSide;
      entry.material.needsUpdate = true;
    }
    for (const outMat of entry.linkedOutlines || []) {
      const outSnap = _snapshotStore.get(outMat);
      if (outSnap) {
        applySingleMToonMaterial(outMat, outSnap.params, true);
      }
    }
  });
  entry.modified = false;
  return current;
}

export function resetAllMToonEntries(entries) {
  let count = 0;
  for (const entry of entries || []) {
    if (entry.editable && resetMToonEntry(entry)) {
      count += 1;
    }
  }
  return count;
}

export function applyGlobalMToonOffsets(entries, offsets) {
  let updated = 0;
  for (const entry of entries || []) {
    if (!entry.editable || !entry.original) continue;
    const o = entry.original;
    const patch = {};
    if (offsets.shadingShiftOffset !== undefined) {
      patch.shadingShiftFactor = clamp(o.shadingShiftFactor + Number(offsets.shadingShiftOffset || 0), -1, 1, o.shadingShiftFactor);
    }
    if (offsets.shadingToonyOffset !== undefined) {
      patch.shadingToonyFactor = clamp(o.shadingToonyFactor + Number(offsets.shadingToonyOffset || 0), 0, 1, o.shadingToonyFactor);
    }
    if (offsets.giEqualizationOffset !== undefined) {
      patch.giEqualizationFactor = clamp(o.giEqualizationFactor + Number(offsets.giEqualizationOffset || 0), 0, 1, o.giEqualizationFactor);
    }
    if (offsets.rimLightingMixOffset !== undefined) {
      patch.rimLightingMixFactor = clamp(o.rimLightingMixFactor + Number(offsets.rimLightingMixOffset || 0), 0, 1, o.rimLightingMixFactor);
    }
    applyMToonPatchToEntry(entry, patch);
    updated += 1;
  }
  return updated;
}

export function buildMToonEditSummaryJson(entries, modelName = '') {
  const modified = [];
  for (const e of entries || []) {
    if (!e.editable || !e.modified) continue;
    const diff = {};
    for (const [k, v] of Object.entries(e.current || {})) {
      const orig = e.original?.[k];
      if (typeof v === 'number' && typeof orig === 'number') {
        if (Math.abs(v - orig) > 1e-4) diff[k] = Number(v.toFixed(4));
      } else if (v !== orig) {
        diff[k] = v;
      }
    }
    modified.push({
      name: e.name,
      changes: diff,
      current: e.current,
    });
  }
  return {
    type: 'himorogi_mtoon_display_edits',
    note: 'Display-side MToon material edits (Phase 5). Core conversion modules are unmodified.',
    model_name: modelName,
    modified_count: modified.length,
    materials: modified,
  };
}
