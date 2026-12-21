/**
 * Himorogi Web Viewer — Promo Video Segment Catalog, Template Renderer & Static Validator.
 *
 * Pure ES module shared between the browser viewer and Node.js static validation CLI
 * (`validate-promo.mjs`). Zero DOM or Three.js dependencies.
 */

import { STAGE_DEFINITIONS } from './stage-definitions.js';

export const REQUIRED_PROMO_SEGMENT_IDS = Object.freeze([
  'seg_springbone',
  'seg_twist',
  'seg_skirt_collider',
  'seg_expressions',
  'seg_mtoon',
  'seg_version',
  'seg_lint',
  'seg_annotate',
  'seg_batch',
  'seg_verify',
]);

export const MOTION_DEFAULT_SIDE_BY_SIDE_IDS = Object.freeze([
  'seg_springbone',
  'seg_twist',
  'seg_skirt_collider',
]);

export const INITIAL_SLOW_RAMP_SEGMENT_IDS = Object.freeze([
  'seg_springbone',
  'seg_twist',
]);

export const VALID_LAYOUT_MODES = Object.freeze(['side_by_side', 'wipe']);

export const VALID_VISUAL_MODES = Object.freeze([
  'motion_compare',
  'collider_toggle_motion',
  'expression_cycle',
  'static_pose_compare',
  'badge_showcase',
  'lint_overlay',
  'annotate_overlay',
  'batch_showcase',
  'verify_showcase',
]);

export const VALID_CAMERA_ANCHORS = Object.freeze([
  'bounds_center',
  'upperChest',
  'rightForearm',
  'hips',
  'head',
]);

export const KNOWN_STAGE_IDS = Object.freeze(
  STAGE_DEFINITIONS.map((s) => s.id)
);

const PLACEHOLDER_RE = /\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}/g;
const LOOSE_UNRESOLVED_RE = /(\{\{[^}]*\}\}|\$\{[^}]*\})/;

/**
 * Extract all `{{var}}` placeholder keys appearing in a template string.
 */
export function extractTemplateVariables(template) {
  const keys = [];
  if (typeof template !== 'string' || !template) return keys;
  const seen = new Set();
  let m;
  PLACEHOLDER_RE.lastIndex = 0;
  while ((m = PLACEHOLDER_RE.exec(template)) !== null) {
    const key = m[1];
    if (!seen.has(key)) {
      seen.add(key);
      keys.push(key);
    }
  }
  return keys;
}

/**
 * Find any remaining unresolved placeholders (`{{...}}` or `${...}`) in a rendered string.
 */
export function findUnresolvedPlaceholders(text) {
  if (typeof text !== 'string' || !text) return [];
  const matches = [];
  const re = /(\{\{[^}]*\}\}|\$\{[^}]*\})/g;
  let m;
  while ((m = re.exec(text)) !== null) {
    matches.push(m[1]);
  }
  return matches;
}

export function hasUnresolvedPlaceholders(text) {
  return typeof text === 'string' && LOOSE_UNRESOLVED_RE.test(text);
}

/**
 * Render a telop/card template string replacing every `{{key}}` with the matching
 * variable from `vars`, falling back to `defaults`, or a safe non-empty fallback
 * so no unreplaced placeholder can ever remain on recorded frames.
 */
export function renderTelopTemplate(template, vars = {}, defaults = {}) {
  if (typeof template !== 'string') return '';
  const merged = { ...(defaults || {}), ...(vars || {}) };
  const rendered = template.replace(PLACEHOLDER_RE, (_full, key) => {
    const val = merged[key];
    if (val !== undefined && val !== null && String(val).trim() !== '') {
      return String(val).trim();
    }
    const defVal = defaults ? defaults[key] : undefined;
    if (defVal !== undefined && defVal !== null && String(defVal).trim() !== '') {
      return String(defVal).trim();
    }
    return '—';
  });
  // Safety net: strip any malformed leftover {{...}} or ${...}
  return rendered.replace(/(\{\{[^}]*\}\}|\$\{[^}]*\})/g, '—');
}

/**
 * Evaluate the effective playback speed multiplier for a segment at `elapsedSec`.
 * Default is 1.0 (constant speed) outside declared speed_ramp intervals.
 */
export function evaluateSegmentSpeed(segment, elapsedSec) {
  const t = Math.max(0, Number(elapsedSec || 0));
  const ramps = Array.isArray(segment?.speed_ramp) ? segment.speed_ramp : [];
  for (const r of ramps) {
    const start = Number(r.start_sec);
    const end = Number(r.end_sec);
    const spd = Number(r.speed);
    if (Number.isFinite(start) && Number.isFinite(end) && Number.isFinite(spd)) {
      if (t >= start && t <= end) {
        return {
          speed: Math.max(0.1, Math.min(4.0, spd)),
          inRamp: true,
          label: r.label || `${spd.toFixed(1)}x`,
        };
      }
    }
  }
  return { speed: 1.0, inRamp: false, label: '' };
}

/**
 * Compute normalized horizontal wipe boundary [0..1] for full-screen wipe layout (b):
 *   0..20%  : full Before (ratio = 0.0 -> left/Before occupies 100% or wipe starts from right edge)
 *   20..80% : smooth cosine sweep across the frame revealing After
 *   80..100%: full After (ratio = 1.0)
 *
 * Returns `afterRatio` in [0, 1]:
 *   - 0.0 => 100% Before (変換前)
 *   - 0.5 => left half After, right half Before (divider at 50%)
 *   - 1.0 => 100% After (変換後)
 */
export function computeWipeAfterRatio(elapsedSec, durationSec) {
  const dur = Math.max(0.1, Number(durationSec || 4.0));
  const p = Math.max(0, Math.min(1, Number(elapsedSec || 0) / dur));
  const holdStart = 0.18;
  const holdEnd = 0.82;
  if (p <= holdStart) return 0;
  if (p >= holdEnd) return 1;
  const u = (p - holdStart) / (holdEnd - holdStart);
  // Smooth ease-in-out
  return 0.5 - 0.5 * Math.cos(Math.PI * u);
}

/**
 * Resolve effective layout mode ('side_by_side' | 'wipe') for a segment given
 * user global selection ('auto' | 'side_by_side' | 'wipe').
 */
export function resolveSegmentLayout(segment, globalLayoutChoice = 'auto') {
  if (globalLayoutChoice === 'side_by_side' || globalLayoutChoice === 'wipe') {
    return globalLayoutChoice;
  }
  const segLayout = segment?.default_layout;
  return segLayout === 'wipe' ? 'wipe' : 'side_by_side';
}

/**
 * Build the ordered playback timeline (Title Card + Selected Segments + End Card)
 * and compute exact total duration in seconds.
 */
export function buildPromoTimeline(
  catalog,
  {
    orderedSegmentIds = null,
    selectedIds = null,
    includeTitleCard = true,
    includeEndCard = true,
    textOverrides = {},
    titleOverrides = null,
    endOverrides = null,
    globalLayout = 'auto',
    templateVars = {},
  } = {}
) {
  const defaults = catalog?.template_variables || {};
  const segById = new Map((catalog?.segments || []).map((s) => [s.id, s]));

  const order = Array.isArray(orderedSegmentIds) && orderedSegmentIds.length > 0
    ? orderedSegmentIds
    : (catalog?.segments || []).map((s) => s.id);

  const selSet = selectedIds instanceof Set
    ? selectedIds
    : Array.isArray(selectedIds)
      ? new Set(selectedIds)
      : new Set(order);

  const activeSegments = [];
  for (const id of order) {
    if (!selSet.has(id)) continue;
    const seg = segById.get(id);
    if (seg) activeSegments.push(seg);
  }

  const effectiveVars = {
    ...defaults,
    ...templateVars,
    segment_count: String(activeSegments.length),
  };

  const items = [];
  let cursor = 0;

  if (includeTitleCard && catalog?.title_card) {
    const tc = catalog.title_card;
    const dur = Math.max(0.5, Number(tc.duration_sec || 2.5));
    const headlineTpl = titleOverrides?.headline ?? tc.headline ?? 'Himorogi';
    const sublineTpl = titleOverrides?.subline ?? tc.subline ?? '';
    items.push({
      kind: 'title_card',
      id: '__title_card__',
      label: 'タイトルカード',
      startSec: cursor,
      endSec: cursor + dur,
      durationSec: dur,
      kicker: renderTelopTemplate(tc.kicker || 'HIMOROGI WEB VIEWER', effectiveVars, defaults),
      headline: renderTelopTemplate(headlineTpl, effectiveVars, defaults),
      subline: renderTelopTemplate(sublineTpl, effectiveVars, defaults),
      footer: renderTelopTemplate(tc.footer || '', effectiveVars, defaults),
    });
    cursor += dur;
  }

  for (let idx = 0; idx < activeSegments.length; idx += 1) {
    const seg = activeSegments[idx];
    const dur = Math.max(1.0, Number(seg.duration_sec || 4.0));
    const ov = textOverrides?.[seg.id] || {};
    const headlineTpl = ov.headline !== undefined ? ov.headline : seg.headline;
    const sublineTpl = ov.subline !== undefined ? ov.subline : seg.subline;
    const metaTpl = seg.meta_template || '';

    items.push({
      kind: 'segment',
      id: seg.id,
      segmentIndex: idx,
      segmentTotal: activeSegments.length,
      label: renderTelopTemplate(headlineTpl, effectiveVars, defaults),
      startSec: cursor,
      endSec: cursor + dur,
      durationSec: dur,
      segment: seg,
      cameraPresetId: seg.camera_preset,
      cameraPreset: catalog?.camera_presets?.[seg.camera_preset] || null,
      layout: resolveSegmentLayout(seg, globalLayout),
      headline: renderTelopTemplate(headlineTpl, effectiveVars, defaults),
      subline: renderTelopTemplate(sublineTpl, effectiveVars, defaults),
      metaLine: renderTelopTemplate(metaTpl, effectiveVars, defaults),
      badgeCard: seg.badge_card
        ? {
            title: renderTelopTemplate(seg.badge_card.title || '', effectiveVars, defaults),
            status: renderTelopTemplate(seg.badge_card.status_template || '', effectiveVars, defaults),
            detail: renderTelopTemplate(seg.badge_card.detail_template || '', effectiveVars, defaults),
          }
        : null,
    });
    cursor += dur;
  }

  if (includeEndCard && catalog?.end_card) {
    const ec = catalog.end_card;
    const dur = Math.max(0.5, Number(ec.duration_sec || 2.5));
    const productTpl = endOverrides?.product_name ?? ec.product_name ?? 'Himorogi';
    const repoTpl = endOverrides?.repo_url ?? ec.repo_url ?? '';
    const headlineTpl = endOverrides?.headline ?? ec.headline ?? '';
    items.push({
      kind: 'end_card',
      id: '__end_card__',
      label: 'エンドカード',
      startSec: cursor,
      endSec: cursor + dur,
      durationSec: dur,
      productName: renderTelopTemplate(productTpl, effectiveVars, defaults),
      headline: renderTelopTemplate(headlineTpl, effectiveVars, defaults),
      repoUrl: renderTelopTemplate(repoTpl, effectiveVars, defaults),
      metaLine: renderTelopTemplate(ec.meta_line || '', effectiveVars, defaults),
    });
    cursor += dur;
  }

  return {
    items,
    segmentCount: activeSegments.length,
    totalDurationSec: Math.round(cursor * 100) / 100,
    effectiveVars,
  };
}

/**
 * Static validator for `presets/promo_segments.json`.
 * Verifies:
 *  - schema_version & required top-level fields
 *  - all 10 required selling-point segment IDs
 *  - unique IDs
 *  - every referenced preset_motion / secondary_preset_motion exists in `motionIds`
 *  - every referenced camera_preset exists in `doc.camera_presets`
 *  - every referenced required_stage & stage_dependencies entry exists in `stageIds`
 *  - valid layouts (and motion segments defaulting to side_by_side)
 *  - valid speed_ramp bounds & speeds
 *  - total duration <= max_total_duration_sec (60s)
 *  - all template variables declared & ZERO unresolved placeholders after rendering
 */
export function validatePromoSegmentsDocument(
  doc,
  { motionIds = null, stageIds = KNOWN_STAGE_IDS } = {}
) {
  const errors = [];
  const warnings = [];

  if (!doc || typeof doc !== 'object') {
    return { ok: false, errors: ['Document must be a JSON object.'], warnings, stats: {} };
  }

  if (doc.schema_version !== 1) {
    errors.push(`Unsupported schema_version: ${doc.schema_version} (expected 1).`);
  }

  const stageSet = new Set(Array.isArray(stageIds) ? stageIds : Array.from(stageIds || []));
  const motionSet = motionIds
    ? new Set(Array.isArray(motionIds) ? motionIds : Array.from(motionIds))
    : null;

  // Validate title_card & end_card
  if (!doc.title_card || typeof doc.title_card !== 'object') {
    errors.push('Missing title_card definition.');
  } else {
    if (!(Number(doc.title_card.duration_sec) > 0)) {
      errors.push('title_card.duration_sec must be > 0.');
    }
    if (!String(doc.title_card.headline || '').trim()) {
      errors.push('title_card.headline must be non-empty.');
    }
  }

  if (!doc.end_card || typeof doc.end_card !== 'object') {
    errors.push('Missing end_card definition.');
  } else {
    if (!(Number(doc.end_card.duration_sec) > 0)) {
      errors.push('end_card.duration_sec must be > 0.');
    }
    if (!String(doc.end_card.product_name || '').trim()) {
      errors.push('end_card.product_name must be non-empty.');
    }
    if (!String(doc.end_card.repo_url || '').trim()) {
      errors.push('end_card.repo_url must be non-empty.');
    }
  }

  // Validate template_variables
  const templateVars = doc.template_variables && typeof doc.template_variables === 'object'
    ? doc.template_variables
    : null;
  if (!templateVars || Object.keys(templateVars).length === 0) {
    errors.push('Missing template_variables default map.');
  } else {
    for (const [k, v] of Object.entries(templateVars)) {
      if (typeof v !== 'string' || !v.trim()) {
        errors.push(`template_variables.${k} must be a non-empty fallback string.`);
      }
    }
  }
  const declaredVarSet = new Set(Object.keys(templateVars || {}));

  // Validate camera_presets
  const cameraPresets = doc.camera_presets && typeof doc.camera_presets === 'object'
    ? doc.camera_presets
    : null;
  if (!cameraPresets || Object.keys(cameraPresets).length === 0) {
    errors.push('Missing camera_presets dictionary.');
  } else {
    for (const [camId, cam] of Object.entries(cameraPresets)) {
      if (!cam || typeof cam !== 'object') {
        errors.push(`camera_presets.${camId} must be an object.`);
        continue;
      }
      if (!cam.label || typeof cam.label !== 'string') {
        errors.push(`camera_presets.${camId}: missing label.`);
      }
      if (!VALID_CAMERA_ANCHORS.includes(cam.anchor)) {
        errors.push(`camera_presets.${camId}: invalid anchor "${cam.anchor}".`);
      }
      if (!Number.isFinite(Number(cam.distance_height_mult)) || Number(cam.distance_height_mult) <= 0) {
        errors.push(`camera_presets.${camId}: distance_height_mult must be > 0.`);
      }
    }
  }

  const cameraSet = new Set(Object.keys(cameraPresets || {}));

  // Validate segments array
  if (!Array.isArray(doc.segments) || doc.segments.length === 0) {
    errors.push('segments must be a non-empty array.');
  }

  const seenIds = new Set();
  const usedMotions = new Set();
  const usedCameras = new Set();
  const usedStages = new Set();
  let segmentsDurationSec = 0;
  let slowRampSegmentCount = 0;
  let unresolvedPlaceholderCount = 0;

  const checkTemplateStr = (ctxLabel, tplStr) => {
    if (typeof tplStr !== 'string') return;
    const refs = extractTemplateVariables(tplStr);
    for (const varName of refs) {
      if (!declaredVarSet.has(varName)) {
        errors.push(`${ctxLabel}: references undeclared template variable "{{${varName}}}".`);
      }
    }
    const rendered = renderTelopTemplate(tplStr, {}, templateVars || {});
    const unresolved = findUnresolvedPlaceholders(rendered);
    if (unresolved.length > 0) {
      unresolvedPlaceholderCount += unresolved.length;
      errors.push(`${ctxLabel}: unresolved placeholder(s) after rendering: ${unresolved.join(', ')}`);
    }
  };

  // Check title & end card templates
  if (doc.title_card) {
    checkTemplateStr('title_card.kicker', doc.title_card.kicker);
    checkTemplateStr('title_card.headline', doc.title_card.headline);
    checkTemplateStr('title_card.subline', doc.title_card.subline);
    checkTemplateStr('title_card.footer', doc.title_card.footer);
  }
  if (doc.end_card) {
    checkTemplateStr('end_card.product_name', doc.end_card.product_name);
    checkTemplateStr('end_card.headline', doc.end_card.headline);
    checkTemplateStr('end_card.repo_url', doc.end_card.repo_url);
    checkTemplateStr('end_card.meta_line', doc.end_card.meta_line);
  }

  for (const seg of doc.segments || []) {
    const id = seg?.id;
    if (!id || typeof id !== 'string') {
      errors.push('Segment entry missing string id.');
      continue;
    }
    if (seenIds.has(id)) {
      errors.push(`Duplicate segment id: "${id}".`);
    }
    seenIds.add(id);

    if (!String(seg.headline || '').trim()) {
      errors.push(`${id}: missing headline telop.`);
    }
    if (!String(seg.subline || '').trim()) {
      errors.push(`${id}: missing subline (one-line) telop.`);
    }
    if (!String(seg.demo_content || '').trim()) {
      errors.push(`${id}: missing demo_content description.`);
    }

    // Check templates
    checkTemplateStr(`${id}.headline`, seg.headline);
    checkTemplateStr(`${id}.subline`, seg.subline);
    checkTemplateStr(`${id}.meta_template`, seg.meta_template);
    if (seg.badge_card) {
      checkTemplateStr(`${id}.badge_card.title`, seg.badge_card.title);
      checkTemplateStr(`${id}.badge_card.status_template`, seg.badge_card.status_template);
      checkTemplateStr(`${id}.badge_card.detail_template`, seg.badge_card.detail_template);
    }

    // Check duration
    const dur = Number(seg.duration_sec);
    if (!Number.isFinite(dur) || dur < 1.5 || dur > 12.0) {
      errors.push(`${id}: duration_sec (${seg.duration_sec}) must be between 1.5 and 12.0 seconds.`);
    } else {
      segmentsDurationSec += dur;
    }

    // Check camera_preset
    if (!seg.camera_preset || !cameraSet.has(seg.camera_preset)) {
      errors.push(`${id}: unknown camera_preset "${seg.camera_preset}".`);
    } else {
      usedCameras.add(seg.camera_preset);
    }

    // Check preset_motion & secondary_preset_motion
    for (const mField of ['preset_motion', 'secondary_preset_motion']) {
      const mId = seg[mField];
      if (mId !== null && mId !== undefined && mId !== '') {
        usedMotions.add(mId);
        if (motionSet && !motionSet.has(mId)) {
          errors.push(`${id}: ${mField} "${mId}" does not exist in presets/motions.json.`);
        }
      }
    }

    // Check required_stage & stage_dependencies
    if (!seg.required_stage || !stageSet.has(seg.required_stage)) {
      errors.push(`${id}: unknown required_stage "${seg.required_stage}" (not in stage-definitions.js).`);
    } else {
      usedStages.add(seg.required_stage);
    }
    if (!Array.isArray(seg.stage_dependencies) || seg.stage_dependencies.length === 0) {
      errors.push(`${id}: stage_dependencies must be a non-empty array.`);
    } else {
      for (const dep of seg.stage_dependencies) {
        if (!stageSet.has(dep)) {
          errors.push(`${id}: unknown stage_dependencies entry "${dep}".`);
        } else {
          usedStages.add(dep);
        }
      }
    }

    // Check layout
    if (!VALID_LAYOUT_MODES.includes(seg.default_layout)) {
      errors.push(`${id}: invalid default_layout "${seg.default_layout}" (expected side_by_side or wipe).`);
    }
    if (MOTION_DEFAULT_SIDE_BY_SIDE_IDS.includes(id) && seg.default_layout !== 'side_by_side') {
      errors.push(`${id}: motion segment must default to "side_by_side" layout per SPEC_promo.md.`);
    }

    // Check visual_mode
    if (!VALID_VISUAL_MODES.includes(seg.visual_mode)) {
      errors.push(`${id}: invalid visual_mode "${seg.visual_mode}".`);
    }

    // Check speed_ramp
    if (!Array.isArray(seg.speed_ramp)) {
      errors.push(`${id}: speed_ramp must be an array (empty [] for constant speed).`);
    } else {
      let prevEnd = -1;
      if (seg.speed_ramp.length > 0) {
        slowRampSegmentCount += 1;
      }
      for (let i = 0; i < seg.speed_ramp.length; i += 1) {
        const r = seg.speed_ramp[i];
        const s = Number(r?.start_sec);
        const e = Number(r?.end_sec);
        const spd = Number(r?.speed);
        if (!Number.isFinite(s) || !Number.isFinite(e) || s < 0 || e <= s || e > dur) {
          errors.push(`${id}: speed_ramp[${i}] invalid range [${r?.start_sec}, ${r?.end_sec}] for duration ${dur}s.`);
        }
        if (s < prevEnd) {
          errors.push(`${id}: speed_ramp[${i}] overlaps previous ramp.`);
        }
        prevEnd = e;
        if (!Number.isFinite(spd) || spd < 0.1 || spd > 4.0) {
          errors.push(`${id}: speed_ramp[${i}] invalid speed ${r?.speed}.`);
        }
      }
    }
  }

  // Verify all 10 required segments exist
  for (const reqId of REQUIRED_PROMO_SEGMENT_IDS) {
    if (!seenIds.has(reqId)) {
      errors.push(`Missing required promo segment: "${reqId}".`);
    }
  }

  // Verify initial slow-motion ramp policy: seg_springbone & seg_twist have slow sections
  for (const slowId of INITIAL_SLOW_RAMP_SEGMENT_IDS) {
    const seg = (doc.segments || []).find((s) => s.id === slowId);
    if (seg && (!Array.isArray(seg.speed_ramp) || seg.speed_ramp.length === 0)) {
      errors.push(`${slowId}: must declare an initial slow speed_ramp section per SPEC_promo.md.`);
    }
  }

  // Verify total duration with title + all segments + end <= 60s
  const titleDur = Number(doc.title_card?.duration_sec || 0);
  const endDur = Number(doc.end_card?.duration_sec || 0);
  const fullTotalSec = Math.round((titleDur + segmentsDurationSec + endDur) * 100) / 100;
  const maxDur = Number(doc.max_total_duration_sec || 60);
  if (fullTotalSec > maxDur) {
    errors.push(`Total duration (${fullTotalSec}s including title/end cards) exceeds limit (${maxDur}s).`);
  }

  // Render full timeline with default variables and verify 0 unresolved placeholders anywhere
  const fullTimeline = buildPromoTimeline(doc, {
    includeTitleCard: true,
    includeEndCard: true,
  });
  for (const item of fullTimeline.items) {
    for (const field of ['kicker', 'headline', 'subline', 'footer', 'productName', 'repoUrl', 'metaLine']) {
      if (typeof item[field] === 'string' && hasUnresolvedPlaceholders(item[field])) {
        unresolvedPlaceholderCount += 1;
        errors.push(`Rendered timeline item "${item.id}".${field} still contains unresolved placeholder: "${item[field]}"`);
      }
    }
    if (item.badgeCard) {
      for (const bf of ['title', 'status', 'detail']) {
        if (typeof item.badgeCard[bf] === 'string' && hasUnresolvedPlaceholders(item.badgeCard[bf])) {
          unresolvedPlaceholderCount += 1;
          errors.push(`Rendered timeline item "${item.id}".badgeCard.${bf} still contains unresolved placeholder.`);
        }
      }
    }
  }

  return {
    ok: errors.length === 0,
    errors,
    warnings,
    stats: {
      segmentCount: (doc.segments || []).length,
      cameraPresetCount: cameraSet.size,
      referencedMotions: Array.from(usedMotions),
      referencedCameras: Array.from(usedCameras),
      referencedStages: Array.from(usedStages),
      slowRampSegmentCount,
      segmentsDurationSec: Math.round(segmentsDurationSec * 100) / 100,
      fullTotalDurationSec: fullTotalSec,
      maxTotalDurationSec: maxDur,
      unresolvedPlaceholderCount,
    },
  };
}

/**
 * Browser loader for `./presets/promo_segments.json`.
 */
export async function loadPromoSegmentsCatalog(
  url = './presets/promo_segments.json',
  { motionIds = null, stageIds = KNOWN_STAGE_IDS } = {}
) {
  const resp = await fetch(url, { cache: 'no-cache' });
  if (!resp.ok) {
    throw new Error(`売り動画セグメント定義の読み込みに失敗しました (${resp.status} ${resp.statusText}): ${url}`);
  }
  const doc = await resp.json();
  const validation = validatePromoSegmentsDocument(doc, { motionIds, stageIds });
  return { catalog: doc, validation };
}