/**
 * Himorogi Web Viewer — Phase 4 SpringBone Category & himorogi_overrides Schema Module.
 *
 * Mirrors py-core/himorogi_overrides.py (schema_version: 1) and
 * py-core/rules/springbone_presets.json so that:
 *  - All 7 SpringBone categories have consistent colours & labels.
 *  - Exported overrides JSON strictly conforms to the CLI himorogi_overrides format
 *    (no unknown top-level or nested keys; bounded parameters; expressions preserved
 *    under the recognized "expressions" section).
 *  - Imported overrides JSON validates cleanly (with authoritative validation also
 *    available via Pyodide himorogi_overrides.validate_overrides) and restores full
 *    editor state losslessly on round-trip.
 */

export const OVERRIDE_SCHEMA_VERSION = 1;
export const CHAIN_OVERRIDE_EXCLUDE = 'exclude';

export const TOP_LEVEL_META_KEYS = new Set(['schema_version', 'description']);
export const SUPPORTED_SECTIONS = new Set(['springbone']);
export const KNOWN_UNSUPPORTED_SECTIONS = new Set([
  'lint',
  'expressions',
  'expressions_v0',
  'expression_fill',
  'mtoon',
  'annotate',
  'skirt_collider',
  'twist',
  'version',
  'pipeline',
  'rules',
  'apply',
  'verify',
]);

export const SPRINGBONE_SECTION_KEYS = new Set(['keywords', 'chain_overrides', 'presets']);
export const SPRINGBONE_KEYWORD_DIFF_KEYS = new Set(['add_keywords', 'remove_keywords']);
export const SPRINGBONE_BOUNDED_PARAMS = ['stiffness', 'gravityPower', 'dragForce', 'hitRadius'];
export const SPRINGBONE_JOINT_PROFILE_KEYS = [
  'stiffness_tip_ratio',
  'gravity_tip_ratio',
  'drag_tip_ratio',
  'hit_radius_tip_ratio',
];
export const SPRINGBONE_PRESET_KEYS = new Set([
  ...SPRINGBONE_BOUNDED_PARAMS,
  'gravityDir',
  'joint_profile',
  'collider_group_regions',
]);

/**
 * 7 canonical SpringBone categories from py-core/rules/springbone_presets.json
 * (detection.category_order), paired with distinct dark-theme visual colours.
 */
export const SPRINGBONE_CATEGORIES = [
  { id: 'hair',       labelJa: '髪 (hair)',             shortJa: '髪',           colorHex: '#38bdf8', colorInt: 0x38bdf8 },
  { id: 'skirt',      labelJa: 'スカート (skirt)',      shortJa: 'スカート',     colorHex: '#f472b6', colorInt: 0xf472b6 },
  { id: 'cape_coat',  labelJa: 'ケープ・コート (cape)', shortJa: 'ケープ/コート', colorHex: '#a78bfa', colorInt: 0xa78bfa },
  { id: 'ribbon_tie', labelJa: 'リボン・タイ (ribbon)', shortJa: 'リボン/タイ',  colorHex: '#fb923c', colorInt: 0xfb923c },
  { id: 'ear_tail',   labelJa: '耳・尻尾 (ear_tail)',   shortJa: '耳/尻尾',      colorHex: '#4ade80', colorInt: 0x4ade80 },
  { id: 'sleeve',     labelJa: '袖 (sleeve)',           shortJa: '袖',           colorHex: '#facc15', colorInt: 0xfacc15 },
  { id: 'accessory',  labelJa: '小物 (accessory)',      shortJa: '小物',         colorHex: '#2dd4bf', colorInt: 0x2dd4bf },
];

export const SPRINGBONE_CATEGORY_MAP = Object.fromEntries(
  SPRINGBONE_CATEGORIES.map((c) => [c.id, c])
);

export const VALID_SPRINGBONE_CATEGORY_SET = new Set(
  SPRINGBONE_CATEGORIES.map((c) => c.id)
);

export const SPECIAL_CHAIN_STYLES = {
  exclude:      { id: 'exclude',      labelJa: '対象外 (exclude)', shortJa: '対象外', colorHex: '#64748b', colorInt: 0x64748b },
  unclassified: { id: 'unclassified', labelJa: '未分類',           shortJa: '未分類', colorHex: '#94a3b8', colorInt: 0x94a3b8 },
  existing:     { id: 'existing',     labelJa: '既存SpringBone',   shortJa: '既存',   colorHex: '#cbd5e1', colorInt: 0xcbd5e1 },
};

export function getCategoryStyle(categoryId) {
  if (categoryId && SPRINGBONE_CATEGORY_MAP[categoryId]) {
    return SPRINGBONE_CATEGORY_MAP[categoryId];
  }
  if (categoryId === CHAIN_OVERRIDE_EXCLUDE) {
    return SPECIAL_CHAIN_STYLES.exclude;
  }
  if (categoryId === 'existing') {
    return SPECIAL_CHAIN_STYLES.existing;
  }
  return SPECIAL_CHAIN_STYLES.unclassified;
}

/**
 * Fallback safety bounds & base preset values matching py-core/rules/springbone_presets.json.
 * Runtime UI loads the live JSON from ./py-core/rules/springbone_presets.json when available.
 */
export const DEFAULT_SPRINGBONE_BOUNDS = {
  stiffness: [0.0, 4.0],
  gravityPower: [0.0, 2.0],
  dragForce: [0.0, 1.0],
  hitRadius: [0.005, 0.25],
};

export const DEFAULT_SPRINGBONE_PRESETS = {
  hair:       { stiffness: 1.0,  gravityPower: 0.25, dragForce: 0.45, hitRadius: 0.02,  gravityDir: [0, -1, 0] },
  skirt:      { stiffness: 1.2,  gravityPower: 0.35, dragForce: 0.55, hitRadius: 0.035, gravityDir: [0, -1, 0] },
  cape_coat:  { stiffness: 0.7,  gravityPower: 0.45, dragForce: 0.40, hitRadius: 0.03,  gravityDir: [0, -1, 0] },
  ribbon_tie: { stiffness: 0.9,  gravityPower: 0.30, dragForce: 0.40, hitRadius: 0.015, gravityDir: [0, -1, 0] },
  ear_tail:   { stiffness: 1.1,  gravityPower: 0.15, dragForce: 0.50, hitRadius: 0.025, gravityDir: [0, -1, 0] },
  sleeve:     { stiffness: 0.85, gravityPower: 0.35, dragForce: 0.50, hitRadius: 0.025, gravityDir: [0, -1, 0] },
  accessory:  { stiffness: 0.8,  gravityPower: 0.40, dragForce: 0.35, hitRadius: 0.015, gravityDir: [0, -1, 0] },
};

export const PARAM_SLIDER_SPECS = [
  { key: 'stiffness',    labelJa: '硬さ (stiffness)',          min: 0.0,   max: 4.0,  step: 0.05,  digits: 2 },
  { key: 'gravityPower', labelJa: '重力 (gravityPower)',       min: 0.0,   max: 2.0,  step: 0.05,  digits: 2 },
  { key: 'dragForce',    labelJa: '減衰 (dragForce)',          min: 0.0,   max: 1.0,  step: 0.02,  digits: 2 },
  { key: 'hitRadius',    labelJa: '当たり半径 (hitRadius, m)', min: 0.005, max: 0.25, step: 0.005, digits: 3 },
];

export function roundNum(val, digits = 6) {
  const n = Number(val);
  if (!Number.isFinite(n)) return 0;
  const factor = Math.pow(10, digits);
  const r = Math.round(n * factor) / factor;
  return Object.is(r, -0) ? 0 : r;
}

export function clampParam(paramKey, val, bounds = DEFAULT_SPRINGBONE_BOUNDS) {
  const pair = bounds?.[paramKey] || DEFAULT_SPRINGBONE_BOUNDS[paramKey];
  const n = Number(val);
  if (!Number.isFinite(n)) return pair ? pair[0] : 0;
  if (!pair) return roundNum(n);
  return roundNum(Math.max(pair[0], Math.min(pair[1], n)));
}

/**
 * Load live py-core/rules/springbone_presets.json in browser runtime.
 */
export async function loadSpringbonePresetsConfig(url = './py-core/rules/springbone_presets.json') {
  const resp = await fetch(url);
  if (!resp.ok) {
    throw new Error(`springbone_presets.json の読み込みに失敗しました: HTTP ${resp.status}`);
  }
  return resp.json();
}

/**
 * Visual-only client-side classification helper using the loaded core presets JSON
 * (used strictly to colour-code pre-existing VRM SpringBone chains before/alongside
 * authoritative Pyodide convert_springbone inspection; never used for VRM export).
 */
export function classifyChainVisualHint(nodeNames, anchorBone, presetsConfig = null, springName = '') {
  // 1. If the spring already carries Himorogi's "<category>:<root>" prefix, honour it directly.
  if (typeof springName === 'string' && springName.includes(':')) {
    const prefix = springName.split(':', 1)[0].trim();
    if (VALID_SPRINGBONE_CATEGORY_SET.has(prefix)) {
      return { category: prefix, method: 'spring_name_prefix', matchedKeywords: [] };
    }
  }

  const det = presetsConfig?.detection;
  const catOrder = Array.isArray(det?.category_order)
    ? det.category_order
    : SPRINGBONE_CATEGORIES.map((c) => c.id);
  const catRules = det?.category_rules || {};

  const loweredNames = (nodeNames || []).map((n) => String(n || '').toLowerCase());
  if (springName) loweredNames.push(String(springName).toLowerCase());

  // Keyword match pass
  for (const cat of catOrder) {
    const rule = catRules[cat];
    if (!rule) continue;
    const anchors = Array.isArray(rule.anchor_humanoid_bones) ? rule.anchor_humanoid_bones : [];
    const anchorOk = !anchorBone || anchors.length === 0 || anchors.includes(anchorBone);
    if (!anchorOk && !rule.allow_keyword_without_anchor) continue;

    const kws = Array.isArray(rule.name_keywords) ? rule.name_keywords : [];
    const hits = [];
    for (const kw of kws) {
      const klow = String(kw || '').toLowerCase();
      if (!klow) continue;
      if (loweredNames.some((nm) => nm.includes(klow))) {
        hits.push(kw);
      }
    }
    if (hits.length > 0) {
      return { category: cat, method: 'visual_keyword_hint', matchedKeywords: hits.slice(0, 3) };
    }
  }

  // Anchor fallback pass (e.g. non-body chains under head -> hair)
  if (anchorBone) {
    for (const cat of catOrder) {
      const rule = catRules[cat];
      if (!rule || !rule.allow_anchor_only_fallback) continue;
      const anchors = Array.isArray(rule.anchor_humanoid_bones) ? rule.anchor_humanoid_bones : [];
      if (anchors.includes(anchorBone)) {
        return { category: cat, method: 'visual_anchor_hint', matchedKeywords: [] };
      }
    }
  }

  return { category: null, method: 'unclassified', matchedKeywords: [] };
}

/**
 * Build a strictly himorogi_overrides.py (schema_version: 1)-compliant JSON object.
 */
export function buildHimorogiOverridesJson({
  description = '',
  chainOverrides = {},
  presetOverrides = {},
  keywordOverrides = {},
  expressionWeightAdjustments = {},
  preservedExtraExpressionKeys = {},
  preservedUnsupportedSections = {},
  bounds = DEFAULT_SPRINGBONE_BOUNDS,
  includeEmptySpringboneSection = false,
} = {}) {
  const out = {
    schema_version: OVERRIDE_SCHEMA_VERSION,
  };

  const desc = typeof description === 'string' ? description.trim() : '';
  if (desc) {
    out.description = desc;
  }

  // --- springbone section ---
  const sb = {};

  // keywords (preserved from imported overrides JSON if present)
  const cleanKeywords = {};
  for (const [cat, diff] of Object.entries(keywordOverrides || {}).sort((a, b) => a[0].localeCompare(b[0]))) {
    if (!VALID_SPRINGBONE_CATEGORY_SET.has(cat) || !diff || typeof diff !== 'object') continue;
    const entry = {};
    if (Array.isArray(diff.add_keywords) && diff.add_keywords.length > 0) {
      entry.add_keywords = diff.add_keywords.map((s) => String(s).trim()).filter(Boolean);
    }
    if (Array.isArray(diff.remove_keywords) && diff.remove_keywords.length > 0) {
      entry.remove_keywords = diff.remove_keywords.map((s) => String(s).trim()).filter(Boolean);
    }
    if (Object.keys(entry).length > 0) {
      cleanKeywords[cat] = entry;
    }
  }
  if (Object.keys(cleanKeywords).length > 0) {
    sb.keywords = cleanKeywords;
  }

  // chain_overrides
  const cleanChains = {};
  for (const [boneName, target] of Object.entries(chainOverrides || {}).sort((a, b) => a[0].localeCompare(b[0]))) {
    const cleanBone = String(boneName || '').trim();
    const cleanTarget = String(target || '').trim();
    if (!cleanBone || !cleanTarget) continue;
    if (cleanTarget !== CHAIN_OVERRIDE_EXCLUDE && !VALID_SPRINGBONE_CATEGORY_SET.has(cleanTarget)) {
      continue;
    }
    cleanChains[cleanBone] = cleanTarget;
  }
  if (Object.keys(cleanChains).length > 0) {
    sb.chain_overrides = cleanChains;
  }

  // presets
  const cleanPresets = {};
  for (const cat of SPRINGBONE_CATEGORIES.map((c) => c.id)) {
    const rawP = presetOverrides?.[cat];
    if (!rawP || typeof rawP !== 'object') continue;
    const pOut = {};
    for (const pkey of SPRINGBONE_BOUNDED_PARAMS) {
      if (rawP[pkey] !== undefined && rawP[pkey] !== null && Number.isFinite(Number(rawP[pkey]))) {
        pOut[pkey] = clampParam(pkey, Number(rawP[pkey]), bounds);
      }
    }
    if (Array.isArray(rawP.gravityDir) && rawP.gravityDir.length === 3) {
      const nums = rawP.gravityDir.map(Number);
      const norm = Math.hypot(nums[0], nums[1], nums[2]);
      if (nums.every(Number.isFinite) && norm > 1e-12) {
        pOut.gravityDir = nums.map((v) => roundNum(v / norm, 6));
      }
    }
    if (rawP.joint_profile && typeof rawP.joint_profile === 'object') {
      const jp = {};
      for (const rk of SPRINGBONE_JOINT_PROFILE_KEYS) {
        if (rawP.joint_profile[rk] !== undefined && Number.isFinite(Number(rawP.joint_profile[rk])) && Number(rawP.joint_profile[rk]) >= 0) {
          jp[rk] = roundNum(Number(rawP.joint_profile[rk]), 6);
        }
      }
      if (Object.keys(jp).length > 0) {
        pOut.joint_profile = jp;
      }
    }
    if (Array.isArray(rawP.collider_group_regions)) {
      pOut.collider_group_regions = rawP.collider_group_regions.map((s) => String(s).trim()).filter(Boolean);
    }
    if (Object.keys(pOut).length > 0) {
      cleanPresets[cat] = pOut;
    }
  }
  if (Object.keys(cleanPresets).length > 0) {
    sb.presets = cleanPresets;
  }

  if (Object.keys(sb).length > 0 || includeEmptySpringboneSection) {
    out.springbone = sb;
  }

  // --- expressions section (Phase 3 manual adjustments + any preserved keys) ---
  const cleanWeights = {};
  for (const [exprName, rawVal] of Object.entries(expressionWeightAdjustments || {}).sort((a, b) => a[0].localeCompare(b[0]))) {
    const val = typeof rawVal === 'number' ? rawVal : Number(rawVal?.weight);
    if (!exprName || !Number.isFinite(val)) continue;
    cleanWeights[exprName] = Math.round(Math.max(0, Math.min(1, val)) * 1000) / 1000;
  }
  const exprSection = {};
  if (preservedExtraExpressionKeys && typeof preservedExtraExpressionKeys === 'object') {
    for (const [k, v] of Object.entries(preservedExtraExpressionKeys)) {
      if (k !== 'weight_adjustments') {
        exprSection[k] = structuredCloneSafe(v);
      }
    }
  }
  if (Object.keys(cleanWeights).length > 0) {
    exprSection.weight_adjustments = cleanWeights;
  }
  if (Object.keys(exprSection).length > 0) {
    out.expressions = exprSection;
  }

  // --- Other recognized unsupported sections preserved from imported JSON ---
  if (preservedUnsupportedSections && typeof preservedUnsupportedSections === 'object') {
    for (const sec of Object.keys(preservedUnsupportedSections).sort()) {
      if (sec === 'expressions' || !KNOWN_UNSUPPORTED_SECTIONS.has(sec)) continue;
      const val = preservedUnsupportedSections[sec];
      if (val && typeof val === 'object' && !Array.isArray(val)) {
        out[sec] = structuredCloneSafe(val);
      }
    }
  }

  return out;
}

function structuredCloneSafe(v) {
  try {
    return JSON.parse(JSON.stringify(v));
  } catch {
    return v;
  }
}

export function hasSpringBoneOverrides(overridesObj) {
  const sb = overridesObj?.springbone;
  if (!sb || typeof sb !== 'object') return false;
  return (
    Object.keys(sb.chain_overrides || {}).length > 0 ||
    Object.keys(sb.presets || {}).length > 0 ||
    Object.keys(sb.keywords || {}).length > 0
  );
}

export function summarizeOverrides(overridesObj) {
  const sb = overridesObj?.springbone || {};
  const chainMap = sb.chain_overrides || {};
  const presetMap = sb.presets || {};
  const kwMap = sb.keywords || {};
  const exprWeights = overridesObj?.expressions?.weight_adjustments || {};

  let chainReassignCount = 0;
  let chainExcludeCount = 0;
  for (const tgt of Object.values(chainMap)) {
    if (tgt === CHAIN_OVERRIDE_EXCLUDE) chainExcludeCount += 1;
    else chainReassignCount += 1;
  }
  let presetParamCount = 0;
  for (const p of Object.values(presetMap)) {
    if (p && typeof p === 'object') presetParamCount += Object.keys(p).length;
  }

  return {
    chainTotal: Object.keys(chainMap).length,
    chainReassignCount,
    chainExcludeCount,
    presetCategoriesCount: Object.keys(presetMap).length,
    presetParamCount,
    keywordCategoriesCount: Object.keys(kwMap).length,
    expressionAdjustmentsCount: Object.keys(exprWeights).length,
    hasSpringbone: hasSpringBoneOverrides(overridesObj),
    hasAny:
      hasSpringBoneOverrides(overridesObj) ||
      Object.keys(exprWeights).length > 0,
  };
}

/**
 * Client-side schema validation mirroring py-core/himorogi_overrides.py validate_overrides().
 * Authoritative validation is also performed by Pyodide Worker calling himorogi_overrides.py.
 */
export function validateOverridesClient(rawInput, presetsConfig = null) {
  let obj = rawInput;
  if (typeof rawInput === 'string') {
    try {
      obj = JSON.parse(rawInput);
    } catch (err) {
      return { valid: false, error: `JSON 構文エラー: ${err.message}` };
    }
  }
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
    return { valid: false, error: 'Overrides は JSON オブジェクト ({...}) である必要があります。' };
  }
  if (!('schema_version' in obj)) {
    return { valid: false, error: "必須フィールド 'schema_version' がありません。" };
  }
  if (!Number.isInteger(obj.schema_version) || obj.schema_version !== OVERRIDE_SCHEMA_VERSION) {
    return {
      valid: false,
      error: `未対応または不正な schema_version: ${JSON.stringify(obj.schema_version)} (対応: [1])`,
    };
  }
  if ('description' in obj && typeof obj.description !== 'string') {
    return { valid: false, error: "フィールド 'description' は文字列である必要があります。" };
  }

  const validCats = new Set(
    Array.isArray(presetsConfig?.detection?.category_order)
      ? presetsConfig.detection.category_order
      : SPRINGBONE_CATEGORIES.map((c) => c.id)
  );
  const bounds = presetsConfig?.bounds || DEFAULT_SPRINGBONE_BOUNDS;

  const unknownTop = Object.keys(obj).filter(
    (k) => !TOP_LEVEL_META_KEYS.has(k) && !SUPPORTED_SECTIONS.has(k) && !KNOWN_UNSUPPORTED_SECTIONS.has(k)
  );
  if (unknownTop.length > 0) {
    return {
      valid: false,
      error: `未知のトップレベルキー: ${unknownTop.join(', ')}`,
    };
  }

  const supportedSections = [];
  const unsupportedSections = [];
  const clampedPreview = [];
  const warnings = [];

  for (const sec of Array.from(KNOWN_UNSUPPORTED_SECTIONS).sort()) {
    if (!(sec in obj)) continue;
    const val = obj[sec];
    if (!val || typeof val !== 'object' || Array.isArray(val)) {
      return { valid: false, error: `セクション '${sec}' は JSON オブジェクトである必要があります。` };
    }
    const reason = `Section '${sec}' is not yet supported in CLI springbone merge (preserved cleanly).`;
    unsupportedSections.push({ section: sec, keys: Object.keys(val).sort(), reason });
    warnings.push(reason);
  }

  if ('springbone' in obj) {
    const sb = obj.springbone;
    if (!sb || typeof sb !== 'object' || Array.isArray(sb)) {
      return { valid: false, error: "セクション 'springbone' は JSON オブジェクトである必要があります。" };
    }
    const badSbKeys = Object.keys(sb).filter((k) => !SPRINGBONE_SECTION_KEYS.has(k));
    if (badSbKeys.length > 0) {
      return { valid: false, error: `springbone 内の未知キー: ${badSbKeys.join(', ')}` };
    }
    if ('keywords' in sb) {
      if (!sb.keywords || typeof sb.keywords !== 'object' || Array.isArray(sb.keywords)) {
        return { valid: false, error: 'springbone.keywords は JSON オブジェクトである必要があります。' };
      }
      for (const [cat, diff] of Object.entries(sb.keywords)) {
        if (!validCats.has(cat)) {
          return { valid: false, error: `springbone.keywords に未知のカテゴリ '${cat}' があります。` };
        }
        if (!diff || typeof diff !== 'object' || Array.isArray(diff)) {
          return { valid: false, error: `springbone.keywords.${cat} は JSON オブジェクトである必要があります。` };
        }
        const badDiff = Object.keys(diff).filter((k) => !SPRINGBONE_KEYWORD_DIFF_KEYS.has(k));
        if (badDiff.length > 0) {
          return { valid: false, error: `springbone.keywords.${cat} に未知キー: ${badDiff.join(', ')}` };
        }
        for (const dk of ['add_keywords', 'remove_keywords']) {
          if (dk in diff && (!Array.isArray(diff[dk]) || diff[dk].some((s) => typeof s !== 'string' || !s.trim()))) {
            return { valid: false, error: `springbone.keywords.${cat}.${dk} は非空文字列の配列である必要があります。` };
          }
        }
      }
    }
    if ('chain_overrides' in sb) {
      if (!sb.chain_overrides || typeof sb.chain_overrides !== 'object' || Array.isArray(sb.chain_overrides)) {
        return { valid: false, error: 'springbone.chain_overrides は JSON オブジェクトである必要があります。' };
      }
      const seenTrimmed = new Set();
      for (const [bn, tgt] of Object.entries(sb.chain_overrides)) {
        if (typeof bn !== 'string' || !bn.trim()) {
          return { valid: false, error: 'springbone.chain_overrides のボーン名は非空文字列である必要があります。' };
        }
        const trimmed = bn.trim();
        if (seenTrimmed.has(trimmed)) {
          return { valid: false, error: `springbone.chain_overrides に重複ボーン名 '${trimmed}' があります。` };
        }
        seenTrimmed.add(trimmed);
        if (typeof tgt !== 'string' || (tgt !== CHAIN_OVERRIDE_EXCLUDE && !validCats.has(tgt))) {
          return {
            valid: false,
            error: `springbone.chain_overrides.${bn} の指定値 '${tgt}' が不正です (有効: ${Array.from(validCats).join(', ')}, exclude)。`,
          };
        }
      }
    }
    if ('presets' in sb) {
      if (!sb.presets || typeof sb.presets !== 'object' || Array.isArray(sb.presets)) {
        return { valid: false, error: 'springbone.presets は JSON オブジェクトである必要があります。' };
      }
      for (const [cat, pRaw] of Object.entries(sb.presets)) {
        if (!validCats.has(cat)) {
          return { valid: false, error: `springbone.presets に未知のカテゴリ '${cat}' があります。` };
        }
        if (!pRaw || typeof pRaw !== 'object' || Array.isArray(pRaw)) {
          return { valid: false, error: `springbone.presets.${cat} は JSON オブジェクトである必要があります。` };
        }
        const badP = Object.keys(pRaw).filter((k) => !SPRINGBONE_PRESET_KEYS.has(k));
        if (badP.length > 0) {
          return { valid: false, error: `springbone.presets.${cat} に未知キー: ${badP.join(', ')}` };
        }
        for (const pk of SPRINGBONE_BOUNDED_PARAMS) {
          if (!(pk in pRaw)) continue;
          const v = pRaw[pk];
          if (typeof v !== 'number' || !Number.isFinite(v)) {
            return { valid: false, error: `springbone.presets.${cat}.${pk} は有限数値である必要があります。` };
          }
          const [lo, hi] = bounds[pk] || DEFAULT_SPRINGBONE_BOUNDS[pk];
          if (v < lo || v > hi) {
            const clampedTo = v < lo ? lo : hi;
            clampedPreview.push({
              category: cat,
              parameter: pk,
              requested: roundNum(v),
              clamped_to: roundNum(clampedTo),
              bounds: [lo, hi],
            });
            warnings.push(
              `springbone.presets.${cat}.${pk}=${v} は安全範囲 [${lo}, ${hi}] 外のため ${clampedTo} にクランプされます。`
            );
          }
        }
        if ('gravityDir' in pRaw) {
          const gd = pRaw.gravityDir;
          if (!Array.isArray(gd) || gd.length !== 3 || gd.some((n) => typeof n !== 'number' || !Number.isFinite(n))) {
            return { valid: false, error: `springbone.presets.${cat}.gravityDir は3要素の有限数値配列である必要があります。` };
          }
          if (Math.hypot(gd[0], gd[1], gd[2]) <= 1e-12) {
            return { valid: false, error: `springbone.presets.${cat}.gravityDir は非ゼロベクトルである必要があります。` };
          }
        }
      }
    }
    supportedSections.push('springbone');
  }

  return {
    valid: true,
    schema_version: obj.schema_version,
    supported_sections: supportedSections,
    unsupported_sections: unsupportedSections,
    clamped_preview: clampedPreview,
    warnings,
    parsed: obj,
  };
}

/**
 * Extract editable Phase 4 + Phase 3 state from a validated overrides JSON object.
 */
export function extractEditorStateFromOverrides(parsedObj, bounds = DEFAULT_SPRINGBONE_BOUNDS) {
  const description = typeof parsedObj?.description === 'string' ? parsedObj.description : '';
  const chainOverrides = {};
  const presetOverrides = {};
  const keywordOverrides = {};
  const expressionWeightAdjustments = {};
  const preservedExtraExpressionKeys = {};
  const preservedUnsupportedSections = {};

  const sb = parsedObj?.springbone;
  if (sb && typeof sb === 'object') {
    if (sb.chain_overrides && typeof sb.chain_overrides === 'object') {
      for (const [bn, tgt] of Object.entries(sb.chain_overrides)) {
        const cleanBone = String(bn).trim();
        if (cleanBone) chainOverrides[cleanBone] = String(tgt);
      }
    }
    if (sb.presets && typeof sb.presets === 'object') {
      for (const [cat, pRaw] of Object.entries(sb.presets)) {
        if (!VALID_SPRINGBONE_CATEGORY_SET.has(cat) || !pRaw || typeof pRaw !== 'object') continue;
        const p = {};
        for (const pk of SPRINGBONE_BOUNDED_PARAMS) {
          if (pk in pRaw && Number.isFinite(Number(pRaw[pk]))) {
            p[pk] = clampParam(pk, Number(pRaw[pk]), bounds);
          }
        }
        if (Array.isArray(pRaw.gravityDir) && pRaw.gravityDir.length === 3) {
          p.gravityDir = pRaw.gravityDir.map(Number);
        }
        if (pRaw.joint_profile && typeof pRaw.joint_profile === 'object') {
          p.joint_profile = structuredCloneSafe(pRaw.joint_profile);
        }
        if (Array.isArray(pRaw.collider_group_regions)) {
          p.collider_group_regions = [...pRaw.collider_group_regions];
        }
        if (Object.keys(p).length > 0) {
          presetOverrides[cat] = p;
        }
      }
    }
    if (sb.keywords && typeof sb.keywords === 'object') {
      for (const [cat, diff] of Object.entries(sb.keywords)) {
        if (!VALID_SPRINGBONE_CATEGORY_SET.has(cat) || !diff || typeof diff !== 'object') continue;
        keywordOverrides[cat] = structuredCloneSafe(diff);
      }
    }
  }

  if (parsedObj?.expressions && typeof parsedObj.expressions === 'object') {
    const wa = parsedObj.expressions.weight_adjustments;
    if (wa && typeof wa === 'object' && !Array.isArray(wa)) {
      for (const [k, v] of Object.entries(wa)) {
        const num = Number(v);
        if (k && Number.isFinite(num)) {
          expressionWeightAdjustments[k] = Math.round(Math.max(0, Math.min(1, num)) * 1000) / 1000;
        }
      }
    }
    for (const [k, v] of Object.entries(parsedObj.expressions)) {
      if (k !== 'weight_adjustments') {
        preservedExtraExpressionKeys[k] = structuredCloneSafe(v);
      }
    }
  }

  for (const sec of KNOWN_UNSUPPORTED_SECTIONS) {
    if (sec === 'expressions') continue;
    if (parsedObj && sec in parsedObj && parsedObj[sec] && typeof parsedObj[sec] === 'object') {
      preservedUnsupportedSections[sec] = structuredCloneSafe(parsedObj[sec]);
    }
  }

  return {
    description,
    chainOverrides,
    presetOverrides,
    keywordOverrides,
    expressionWeightAdjustments,
    preservedExtraExpressionKeys,
    preservedUnsupportedSections,
  };
}