/**
 * Himorogi Web Viewer — Phase 5 UI Controller.
 *
 * Orchestrates SPEC.md 第5段 (表示環境・情報表示・発信出力):
 *   1. Background & Stage Helpers (solid colors, gradients, transparent preview, RoomEnvironment, Grid/Axes)
 *   2. Per-Material-System Lighting Rigs (PBR w/ RoomEnvironment IBL, MToon w/ dual-VRM awareness,
 *      MMD w/ strict key <= 1.0, ambient=0, IBL=OFF guard)
 *   3. MToon Material Editor (strictly within MToon parameter range, non-destructive + reset)
 *   4. Model Metadata & Licence Display (VRM 1.0, VRM 0.x, glTF, PMX + gate/README + thumbnails)
 *   5. Publishing Export: High-Resolution Transparent PNG Screenshots & MP4/WebM Video Recording
 *   6. Optional Diagnostics Display (FPS / frame time / polygon & geometry stats)
 */

import {
  BACKGROUND_PRESETS,
  IBL_PRESETS,
  LIGHTING_SYSTEM_PRESETS,
} from './lighting-presets.js';
import {
  inspectSessionMaterials,
  applyMToonPatchToEntry,
  resetMToonEntry,
  resetAllMToonEntries,
  applyGlobalMToonOffsets,
  buildMToonEditSummaryJson,
} from './mtoon-material-editor.js';
import { extractModelMetadata } from './model-metadata.js';
import {
  SCREENSHOT_RESOLUTION_PRESETS,
  VIDEO_RESOLUTION_PRESETS,
  detectSupportedVideoFormats,
  captureHighResScreenshot,
  ViewportVideoRecorder,
} from './media-exporter.js';
import { escapeHtml, formatBytes } from './report-renderer.js';
import { initPromoController } from './promo-controller.js';

function triggerDownload(blob, fileName) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

function setStatus(node, text, level = '') {
  if (!node) return;
  node.textContent = text;
  node.className = level ? `status-line ${level}` : 'status-line';
}

function safeHref(url) {
  const s = String(url || '').trim();
  if (/^https?:\/\//i.test(s) || s.startsWith('./')) return s;
  return '';
}

export function initPhase5Controller(ctx) {
  const { comparison } = ctx;
  const $ = (id) => document.getElementById(id);

  const el = {
    bgTarget: $('p5-bg-target'),
    bgPreset: $('p5-bg-preset'),
    bgColor: $('p5-bg-color'),
    bgColorHex: $('p5-bg-color-hex'),
    bgGradTop: $('p5-bg-grad-top'),
    bgGradBottom: $('p5-bg-grad-bottom'),
    btnBgReset: $('p5-bg-reset'),
    chkGrid: $('p5-chk-grid'),
    chkAxes: $('p5-chk-axes'),
    chkDiagHud: $('p5-chk-diag-hud'),
    diagSummary: $('p5-diag-summary'),

    lightProfileBar: $('p5-light-profile-bar'),
    lightTarget: $('p5-light-target'),
    lightMode: $('p5-light-mode'),
    btnLightResetAll: $('p5-btn-light-reset-all'),

    pbrPreset: $('p5-pbr-preset'),
    pbrIblPreset: $('p5-pbr-ibl-preset'),
    pbrIblIntensity: $('p5-pbr-ibl-intensity'),
    pbrIblIntensityVal: $('p5-pbr-ibl-intensity-val'),
    pbrIblRot: $('p5-pbr-ibl-rot'),
    pbrIblRotVal: $('p5-pbr-ibl-rot-val'),
    pbrKeyIntensity: $('p5-pbr-key-intensity'),
    pbrKeyIntensityVal: $('p5-pbr-key-intensity-val'),
    pbrKeyColor: $('p5-pbr-key-color'),
    pbrKeyAz: $('p5-pbr-key-az'),
    pbrKeyAzVal: $('p5-pbr-key-az-val'),
    pbrKeyEl: $('p5-pbr-key-el'),
    pbrKeyElVal: $('p5-pbr-key-el-val'),
    pbrRimIntensity: $('p5-pbr-rim-intensity'),
    pbrRimIntensityVal: $('p5-pbr-rim-intensity-val'),
    btnPbrReset: $('p5-pbr-reset'),

    mtoonPreset: $('p5-mtoon-preset'),
    mtoonKeyIntensity: $('p5-mtoon-key-intensity'),
    mtoonKeyIntensityVal: $('p5-mtoon-key-intensity-val'),
    mtoonKeyColor: $('p5-mtoon-key-color'),
    mtoonKeyAz: $('p5-mtoon-key-az'),
    mtoonKeyAzVal: $('p5-mtoon-key-az-val'),
    mtoonKeyEl: $('p5-mtoon-key-el'),
    mtoonKeyElVal: $('p5-mtoon-key-el-val'),
    mtoonFillIntensity: $('p5-mtoon-fill-intensity'),
    mtoonFillIntensityVal: $('p5-mtoon-fill-intensity-val'),
    mtoonFillColor: $('p5-mtoon-fill-color'),
    mtoonHemiIntensity: $('p5-mtoon-hemi-intensity'),
    mtoonHemiIntensityVal: $('p5-mtoon-hemi-intensity-val'),
    mtoonHemiSky: $('p5-mtoon-hemi-sky'),
    mtoonHemiGround: $('p5-mtoon-hemi-ground'),
    mtoonDualPbrIbl: $('p5-mtoon-dual-pbr-ibl'),
    btnMtoonReset: $('p5-mtoon-reset'),

    mmdPreset: $('p5-mmd-preset'),
    mmdKeyIntensity: $('p5-mmd-key-intensity'),
    mmdKeyIntensityVal: $('p5-mmd-key-intensity-val'),
    mmdKeyColor: $('p5-mmd-key-color'),
    mmdKeyAz: $('p5-mmd-key-az'),
    mmdKeyAzVal: $('p5-mmd-key-az-val'),
    mmdKeyEl: $('p5-mmd-key-el'),
    mmdKeyElVal: $('p5-mmd-key-el-val'),
    btnMmdReset: $('p5-mmd-reset'),

    matPane: $('p5-mat-pane'),
    matSearch: $('p5-mat-search'),
    matCountBadge: $('p5-mat-count-badge'),
    btnMatResetAll: $('p5-btn-mat-reset-all'),
    btnMatExportJson: $('p5-btn-mat-export-json'),
    matList: $('p5-mat-list'),
    matEditorEmpty: $('p5-mat-editor-empty'),
    matEditorBody: $('p5-mat-editor-body'),
    matSelectedName: $('p5-mat-selected-name'),
    matSelectedBadges: $('p5-mat-selected-badges'),
    btnMatResetOne: $('p5-btn-mat-reset-one'),
    mColor: $('p5-m-color'),
    mShadeColor: $('p5-m-shade-color'),
    mShift: $('p5-m-shift'),
    mShiftVal: $('p5-m-shift-val'),
    mToony: $('p5-m-toony'),
    mToonyVal: $('p5-m-toony-val'),
    mGi: $('p5-m-gi'),
    mGiVal: $('p5-m-gi-val'),
    mRimColor: $('p5-m-rim-color'),
    mRimPower: $('p5-m-rim-power'),
    mRimPowerVal: $('p5-m-rim-power-val'),
    mRimLift: $('p5-m-rim-lift'),
    mRimLiftVal: $('p5-m-rim-lift-val'),
    mRimMix: $('p5-m-rim-mix'),
    mRimMixVal: $('p5-m-rim-mix-val'),
    mMatcapColor: $('p5-m-matcap-color'),
    mEmissiveColor: $('p5-m-emissive-color'),
    mEmissiveIntensity: $('p5-m-emissive-intensity'),
    mEmissiveIntensityVal: $('p5-m-emissive-intensity-val'),
    mOutlineNote: $('p5-m-outline-note'),
    mOutlineWidth: $('p5-m-outline-width'),
    mOutlineWidthVal: $('p5-m-outline-width-val'),
    mOutlineColor: $('p5-m-outline-color'),
    mOutlineMix: $('p5-m-outline-mix'),
    mOutlineMixVal: $('p5-m-outline-mix-val'),
    mOpacity: $('p5-m-opacity'),
    mOpacityVal: $('p5-m-opacity-val'),
    mDoubleSided: $('p5-m-doublesided'),
    mUvScrollX: $('p5-m-uv-scroll-x'),
    mUvScrollXVal: $('p5-m-uv-scroll-x-val'),
    mUvScrollY: $('p5-m-uv-scroll-y'),
    mUvScrollYVal: $('p5-m-uv-scroll-y-val'),
    mUvRot: $('p5-m-uv-rot'),
    mUvRotVal: $('p5-m-uv-rot-val'),
    matBatchShift: $('p5-mat-batch-shift'),
    matBatchShiftVal: $('p5-mat-batch-shift-val'),
    matBatchToony: $('p5-mat-batch-toony'),
    matBatchToonyVal: $('p5-mat-batch-toony-val'),
    matBatchGi: $('p5-mat-batch-gi'),
    matBatchGiVal: $('p5-mat-batch-gi-val'),
    btnMatBatchReset: $('p5-btn-mat-batch-reset'),

    metaPane: $('p5-meta-pane'),
    btnMetaRefresh: $('p5-btn-meta-refresh'),
    metaContainer: $('p5-meta-container'),

    shotTarget: $('p5-shot-target'),
    shotPreset: $('p5-shot-preset'),
    shotWidth: $('p5-shot-width'),
    shotHeight: $('p5-shot-height'),
    shotTransparent: $('p5-shot-transparent'),
    shotHideHelpers: $('p5-shot-hide-helpers'),
    shotHideSb: $('p5-shot-hide-sb'),
    shotLabels: $('p5-shot-labels'),
    btnTakeShot: $('p5-btn-take-shot'),
    shotStatus: $('p5-shot-status'),
    shotPreviewWrap: $('p5-shot-preview-wrap'),
    shotPreviewImg: $('p5-shot-preview-img'),
    shotPreviewMeta: $('p5-shot-preview-meta'),
    btnShotRedownload: $('p5-btn-shot-redownload'),

    vidCaps: $('p5-vid-caps'),
    vidTarget: $('p5-vid-target'),
    vidFormat: $('p5-vid-format'),
    vidPreset: $('p5-vid-preset'),
    vidFps: $('p5-vid-fps'),
    vidBitrate: $('p5-vid-bitrate'),
    vidDuration: $('p5-vid-duration'),
    vidHideHelpers: $('p5-vid-hide-helpers'),
    vidHideSb: $('p5-vid-hide-sb'),
    vidLabels: $('p5-vid-labels'),
    vidRewind: $('p5-vid-rewind'),
    btnVidStart: $('p5-btn-vid-start'),
    btnVidStop: $('p5-btn-vid-stop'),
    vidStatus: $('p5-vid-status'),
    vidPreviewWrap: $('p5-vid-preview-wrap'),
    vidPreview: $('p5-vid-preview'),
    vidPreviewMeta: $('p5-vid-preview-meta'),
    btnVidDownload: $('p5-btn-vid-download'),
  };

  let inspectedMaterials = { profile: null, materials: [], mtoonEntries: [] };
  let selectedMaterialId = null;
  let lastShotResult = null;
  let lastShotUrl = null;
  let lastVideoResult = null;
  let lastVideoUrl = null;
  const metaThumbUrls = [];
  const videoRecorder = new ViewportVideoRecorder(comparison);

  function populateSelect(selectEl, items, defaultVal) {
    if (!selectEl) return;
    selectEl.innerHTML = '';
    for (const item of items) {
      const opt = document.createElement('option');
      opt.value = item.id;
      opt.textContent = item.label;
      selectEl.appendChild(opt);
    }
    if (defaultVal) selectEl.value = defaultVal;
  }

  populateSelect(el.bgPreset, BACKGROUND_PRESETS, 'dark_studio');
  populateSelect(el.pbrIblPreset, IBL_PRESETS, 'room');
  populateSelect(el.pbrPreset, LIGHTING_SYSTEM_PRESETS.pbr, 'pbr_room_default');
  populateSelect(el.mtoonPreset, LIGHTING_SYSTEM_PRESETS.mtoon, 'mtoon_default');
  populateSelect(el.mmdPreset, LIGHTING_SYSTEM_PRESETS.mmd, 'mmd_default');
  populateSelect(el.shotPreset, SCREENSHOT_RESOLUTION_PRESETS, 'fhd');
  populateSelect(el.vidPreset, VIDEO_RESOLUTION_PRESETS, '720p');

  function getBgTarget() {
    return el.bgTarget?.value || 'both';
  }

  function applyBackgroundPreset(presetId) {
    const preset = BACKGROUND_PRESETS.find((b) => b.id === presetId);
    if (!preset) return;
    const applied = comparison.applyBackgroundConfig({ presetId: preset.id }, getBgTarget());
    if (applied) {
      if (el.bgColor && applied.color) el.bgColor.value = applied.color;
      if (el.bgColorHex && applied.color) el.bgColorHex.textContent = applied.color.toUpperCase();
      if (el.bgGradTop && applied.topColor) el.bgGradTop.value = applied.topColor;
      if (el.bgGradBottom && applied.bottomColor) el.bgGradBottom.value = applied.bottomColor;
    }
  }

  function renderDiagnosticsSummary(snap) {
    if (!el.diagSummary) return;
    const fpsStr = snap && snap.fps > 0 ? `${snap.fps.toFixed(1)} FPS (${snap.frameMs.toFixed(1)} ms)` : '-- FPS';
    const fmtStats = (label, s) =>
      s
        ? `${label}: ${s.triangles.toLocaleString()} tris / ${s.vertices.toLocaleString()} verts / ${s.meshes} meshes / ${s.materials} mats / ${s.bones} bones`
        : `${label}: 未読込`;
    el.diagSummary.innerHTML =
      `<span class="badge">${escapeHtml(fpsStr)}</span> ` +
      `<span class="mono small">${escapeHtml(fmtStats('Before', snap?.left))} | ${escapeHtml(fmtStats('After', snap?.right))}</span>`;
  }

  comparison.onDiagnosticsTick = (snap) => {
    renderDiagnosticsSummary(snap);
  };

  function getLightTarget() {
    return el.lightTarget?.value || 'both';
  }

  function syncLightingControlsFromPane(pane) {
    const st = pane?.lighting?.getState();
    if (!st) return;

    if (el.lightMode) el.lightMode.value = st.rigMode;

    const pbr = st.configs.pbr;
    if (el.pbrIblPreset) el.pbrIblPreset.value = pbr.iblPreset;
    if (el.pbrIblIntensity) el.pbrIblIntensity.value = String(pbr.iblIntensity);
    if (el.pbrIblIntensityVal) el.pbrIblIntensityVal.textContent = Number(pbr.iblIntensity).toFixed(2);
    if (el.pbrIblRot) el.pbrIblRot.value = String(pbr.iblRotationDeg);
    if (el.pbrIblRotVal) el.pbrIblRotVal.textContent = `${Math.round(pbr.iblRotationDeg)}°`;
    if (el.pbrKeyIntensity) el.pbrKeyIntensity.value = String(pbr.keyIntensity);
    if (el.pbrKeyIntensityVal) el.pbrKeyIntensityVal.textContent = Number(pbr.keyIntensity).toFixed(2);
    if (el.pbrKeyColor) el.pbrKeyColor.value = pbr.keyColor;
    if (el.pbrKeyAz) el.pbrKeyAz.value = String(pbr.keyAzimuth);
    if (el.pbrKeyAzVal) el.pbrKeyAzVal.textContent = `${Math.round(pbr.keyAzimuth)}°`;
    if (el.pbrKeyEl) el.pbrKeyEl.value = String(pbr.keyElevation);
    if (el.pbrKeyElVal) el.pbrKeyElVal.textContent = `${Math.round(pbr.keyElevation)}°`;
    if (el.pbrRimIntensity) el.pbrRimIntensity.value = String(pbr.rimIntensity);
    if (el.pbrRimIntensityVal) el.pbrRimIntensityVal.textContent = Number(pbr.rimIntensity).toFixed(2);

    const mt = st.configs.mtoon;
    if (el.mtoonKeyIntensity) el.mtoonKeyIntensity.value = String(mt.keyIntensity);
    if (el.mtoonKeyIntensityVal) el.mtoonKeyIntensityVal.textContent = Number(mt.keyIntensity).toFixed(2);
    if (el.mtoonKeyColor) el.mtoonKeyColor.value = mt.keyColor;
    if (el.mtoonKeyAz) el.mtoonKeyAz.value = String(mt.keyAzimuth);
    if (el.mtoonKeyAzVal) el.mtoonKeyAzVal.textContent = `${Math.round(mt.keyAzimuth)}°`;
    if (el.mtoonKeyEl) el.mtoonKeyEl.value = String(mt.keyElevation);
    if (el.mtoonKeyElVal) el.mtoonKeyElVal.textContent = `${Math.round(mt.keyElevation)}°`;
    if (el.mtoonFillIntensity) el.mtoonFillIntensity.value = String(mt.fillIntensity);
    if (el.mtoonFillIntensityVal) el.mtoonFillIntensityVal.textContent = Number(mt.fillIntensity).toFixed(2);
    if (el.mtoonFillColor) el.mtoonFillColor.value = mt.fillColor;
    if (el.mtoonHemiIntensity) el.mtoonHemiIntensity.value = String(mt.hemiIntensity);
    if (el.mtoonHemiIntensityVal) el.mtoonHemiIntensityVal.textContent = Number(mt.hemiIntensity).toFixed(2);
    if (el.mtoonHemiSky) el.mtoonHemiSky.value = mt.hemiSkyColor;
    if (el.mtoonHemiGround) el.mtoonHemiGround.value = mt.hemiGroundColor;
    if (el.mtoonDualPbrIbl) el.mtoonDualPbrIbl.checked = Boolean(mt.dualPbrIblEnabled);

    const mmd = st.configs.mmd;
    if (el.mmdKeyIntensity) el.mmdKeyIntensity.value = String(mmd.keyIntensity);
    if (el.mmdKeyIntensityVal) el.mmdKeyIntensityVal.textContent = Number(mmd.keyIntensity).toFixed(2);
    if (el.mmdKeyColor) el.mmdKeyColor.value = mmd.keyColor;
    if (el.mmdKeyAz) el.mmdKeyAz.value = String(mmd.keyAzimuth);
    if (el.mmdKeyAzVal) el.mmdKeyAzVal.textContent = `${Math.round(mmd.keyAzimuth)}°`;
    if (el.mmdKeyEl) el.mmdKeyEl.value = String(mmd.keyElevation);
    if (el.mmdKeyElVal) el.mmdKeyElVal.textContent = `${Math.round(mmd.keyElevation)}°`;
  }

  function renderLightingProfileBar() {
    if (!el.lightProfileBar) return;
    const describePane = (title, pane) => {
      const st = pane?.lighting?.getState();
      if (!st) return `<div class="p5-prof-pill"><strong>${escapeHtml(title)}</strong>: 未初期化</div>`;
      const prof = st.modelMaterialProfile;
      const comp = `MToon:${prof.mtoonCount} / PBR:${prof.pbrCount} / MMD:${prof.mmdCount}`;
      const dualBadge = prof.isDualVrmPbrMtoon
        ? '<span class="badge warn">二重構造 VRM (MToon+PBR)</span>'
        : '';
      const pmxBadge = st.activeTarget === 'pmx'
        ? '<span class="badge ok">PMX MMDリグ保護 (IBL=OFF, key≦1.0)</span>'
        : '';
      const sysBadgeCls = st.activeSystem === 'pbr' ? 'ok' : st.activeSystem === 'mmd' ? 'warn' : '';
      return `
        <div class="p5-prof-pill">
          <strong>${escapeHtml(title)}</strong>
          <span class="badge ${sysBadgeCls}">${escapeHtml(st.activeSpec.label)}</span>
          <span class="mono small">${escapeHtml(st.activeSpec.summary)}</span>
          <span class="mono small muted-txt">[${escapeHtml(comp)}]</span>
          ${dualBadge}${pmxBadge}
        </div>
      `;
    };

    const iblNote = comparison.leftPane?.lighting?.iblStatusNote || '';
    el.lightProfileBar.innerHTML =
      describePane('Before (左)', comparison.leftPane) +
      describePane('After (右)', comparison.rightPane) +
      `<div class="small muted-txt">IBL 状態: ${escapeHtml(iblNote)}</div>`;
  }

  function getActiveMaterialPane() {
    const side = el.matPane?.value || 'left';
    return side === 'right' ? comparison.rightPane : comparison.leftPane;
  }

  function refreshMaterialInspector({ autoSelectPane = false } = {}) {
    if (autoSelectPane && el.matPane) {
      if (comparison.rightPane?.session?.kind === 'vrm') {
        el.matPane.value = 'right';
      } else {
        el.matPane.value = 'left';
      }
    }
    const pane = getActiveMaterialPane();
    inspectedMaterials = inspectSessionMaterials(pane?.session || null);

    if (el.matCountBadge) {
      const mtCount = inspectedMaterials.mtoonEntries.length;
      const otherCount = inspectedMaterials.materials.length - mtCount;
      el.matCountBadge.textContent = `MToon編集対象: ${mtCount} / その他(対象外): ${otherCount}`;
      el.matCountBadge.className = mtCount > 0 ? 'badge ok' : 'badge';
    }

    if (selectedMaterialId && !inspectedMaterials.materials.some((m) => m.id === selectedMaterialId)) {
      selectedMaterialId = null;
    }
    if (!selectedMaterialId && inspectedMaterials.mtoonEntries.length > 0) {
      selectedMaterialId = inspectedMaterials.mtoonEntries[0].id;
    }

    resetBatchSlidersUi();
    renderMaterialList();
    renderSelectedMaterialEditor();
  }

  function resetBatchSlidersUi() {
    if (el.matBatchShift) el.matBatchShift.value = '0';
    if (el.matBatchShiftVal) el.matBatchShiftVal.textContent = '+0.00';
    if (el.matBatchToony) el.matBatchToony.value = '0';
    if (el.matBatchToonyVal) el.matBatchToonyVal.textContent = '+0.00';
    if (el.matBatchGi) el.matBatchGi.value = '0';
    if (el.matBatchGiVal) el.matBatchGiVal.textContent = '+0.00';
  }

  function renderMaterialList() {
    if (!el.matList) return;
    const query = String(el.matSearch?.value || '').trim().toLowerCase();
    const list = inspectedMaterials.materials.filter((m) => {
      if (!query) return true;
      return m.name.toLowerCase().includes(query) || m.system.toLowerCase().includes(query);
    });

    if (list.length === 0) {
      el.matList.innerHTML = '<div class="small muted-txt p5-empty-note">表示できるマテリアルがありません（VRM モデルを読み込んでください）。</div>';
      return;
    }

    el.matList.innerHTML = list
      .map((m) => {
        const activeCls = m.id === selectedMaterialId ? ' active' : '';
        const disCls = m.editable ? '' : ' readonly';
        const modDot = m.modified ? '<span class="p5-mod-dot" title="変更済み">●</span>' : '';
        const sysTag =
          m.system === 'mtoon'
            ? '<span class="badge ok">MToon</span>'
            : m.system === 'pbr'
              ? '<span class="badge">PBR (対象外)</span>'
              : m.system === 'mmd'
                ? '<span class="badge warn">MMD (対象外)</span>'
                : '<span class="badge">Other (対象外)</span>';
        const swatch = m.editable && m.current
          ? `<span class="p5-swatch-pair"><span class="p5-swatch" style="background:${escapeHtml(m.current.colorHex)}"></span><span class="p5-swatch" style="background:${escapeHtml(m.current.shadeColorHex)}"></span></span>`
          : '';
        return `
          <button type="button" class="p5-mat-row${activeCls}${disCls}" data-mat-id="${escapeHtml(m.id)}">
            <span class="p5-mat-row-name">${swatch}${modDot}${escapeHtml(m.name)}</span>
            <span class="p5-mat-row-meta">${sysTag}</span>
          </button>
        `;
      })
      .join('');

    for (const btn of el.matList.querySelectorAll('.p5-mat-row')) {
      btn.addEventListener('click', () => {
        selectedMaterialId = btn.dataset.matId;
        renderMaterialList();
        renderSelectedMaterialEditor();
      });
    }
  }

  function renderSelectedMaterialEditor() {
    const entry = inspectedMaterials.materials.find((m) => m.id === selectedMaterialId) || null;
    if (!entry || !entry.editable) {
      if (el.matEditorEmpty) {
        el.matEditorEmpty.hidden = false;
        el.matEditorEmpty.textContent = entry
          ? `選択マテリアル「${entry.name}」は ${entry.typeName} (${entry.system.toUpperCase()}) です。Phase 5 のマテリアル編集は MToon の範囲内のみ対象です（PBR/MMD は上の3体系ライティングリグで調整してください）。`
          : '左の一覧から MToon マテリアルを選択すると編集パラメータが表示されます。';
      }
      if (el.matEditorBody) el.matEditorBody.hidden = true;
      return;
    }

    if (el.matEditorEmpty) el.matEditorEmpty.hidden = true;
    if (el.matEditorBody) el.matEditorBody.hidden = false;

    const p = entry.current;
    if (el.matSelectedName) el.matSelectedName.textContent = entry.name;
    if (el.matSelectedBadges) {
      const texBadges = entry.textures.length > 0
        ? entry.textures.map((t) => `<span class="badge">${escapeHtml(t)}</span>`).join(' ')
        : '<span class="badge">テクスチャなし</span>';
      const modBadge = entry.modified ? '<span class="badge warn">変更中</span>' : '<span class="badge ok">元値</span>';
      el.matSelectedBadges.innerHTML = `${modBadge} <span class="badge">${escapeHtml(entry.typeName)}</span> ${texBadges}`;
    }

    if (el.mColor) el.mColor.value = p.colorHex;
    if (el.mShadeColor) el.mShadeColor.value = p.shadeColorHex;
    if (el.mShift) el.mShift.value = String(p.shadingShiftFactor);
    if (el.mShiftVal) el.mShiftVal.textContent = p.shadingShiftFactor.toFixed(2);
    if (el.mToony) el.mToony.value = String(p.shadingToonyFactor);
    if (el.mToonyVal) el.mToonyVal.textContent = p.shadingToonyFactor.toFixed(2);
    if (el.mGi) el.mGi.value = String(p.giEqualizationFactor);
    if (el.mGiVal) el.mGiVal.textContent = p.giEqualizationFactor.toFixed(2);

    if (el.mRimColor) el.mRimColor.value = p.parametricRimColorHex;
    if (el.mRimPower) el.mRimPower.value = String(p.parametricRimFresnelPowerFactor);
    if (el.mRimPowerVal) el.mRimPowerVal.textContent = p.parametricRimFresnelPowerFactor.toFixed(2);
    if (el.mRimLift) el.mRimLift.value = String(p.parametricRimLiftFactor);
    if (el.mRimLiftVal) el.mRimLiftVal.textContent = p.parametricRimLiftFactor.toFixed(2);
    if (el.mRimMix) el.mRimMix.value = String(p.rimLightingMixFactor);
    if (el.mRimMixVal) el.mRimMixVal.textContent = p.rimLightingMixFactor.toFixed(2);
    if (el.mMatcapColor) el.mMatcapColor.value = p.matcapColorHex;

    if (el.mEmissiveColor) el.mEmissiveColor.value = p.emissiveColorHex;
    if (el.mEmissiveIntensity) el.mEmissiveIntensity.value = String(p.emissiveIntensity);
    if (el.mEmissiveIntensityVal) el.mEmissiveIntensityVal.textContent = p.emissiveIntensity.toFixed(2);

    if (el.mOutlineNote) {
      el.mOutlineNote.textContent = entry.hasOutlinePass
        ? `アウトラインパス検出 (mode=${p.outlineWidthMode}, linked=${entry.linkedOutlines.length})`
        : 'このマテリアルはアウトラインモード none（幅設定はアウトライン付きマテリアルで反映されます）';
    }
    if (el.mOutlineWidth) el.mOutlineWidth.value = String(p.outlineWidthFactor);
    if (el.mOutlineWidthVal) el.mOutlineWidthVal.textContent = p.outlineWidthFactor.toFixed(4);
    if (el.mOutlineColor) el.mOutlineColor.value = p.outlineColorHex;
    if (el.mOutlineMix) el.mOutlineMix.value = String(p.outlineLightingMixFactor);
    if (el.mOutlineMixVal) el.mOutlineMixVal.textContent = p.outlineLightingMixFactor.toFixed(2);

    if (el.mOpacity) el.mOpacity.value = String(p.opacity);
    if (el.mOpacityVal) el.mOpacityVal.textContent = p.opacity.toFixed(2);
    if (el.mDoubleSided) el.mDoubleSided.checked = Boolean(p.doubleSided);
    if (el.mUvScrollX) el.mUvScrollX.value = String(p.uvAnimationScrollXSpeedFactor);
    if (el.mUvScrollXVal) el.mUvScrollXVal.textContent = p.uvAnimationScrollXSpeedFactor.toFixed(2);
    if (el.mUvScrollY) el.mUvScrollY.value = String(p.uvAnimationScrollYSpeedFactor);
    if (el.mUvScrollYVal) el.mUvScrollYVal.textContent = p.uvAnimationScrollYSpeedFactor.toFixed(2);
    if (el.mUvRot) el.mUvRot.value = String(p.uvAnimationRotationSpeedFactor);
    if (el.mUvRotVal) el.mUvRotVal.textContent = p.uvAnimationRotationSpeedFactor.toFixed(2);
  }

  function applyPatchToSelected(patch) {
    const entry = inspectedMaterials.materials.find((m) => m.id === selectedMaterialId);
    if (!entry || !entry.editable) return;
    applyMToonPatchToEntry(entry, patch);
    renderMaterialList();
    renderSelectedMaterialEditor();
  }

  function revokeMetaThumbUrls() {
    while (metaThumbUrls.length > 0) {
      URL.revokeObjectURL(metaThumbUrls.pop());
    }
  }

  function renderMetadataCardHtml(meta) {
    if (!meta || !meta.present) {
      return `
        <div class="p5-meta-card empty">
          <h4>${escapeHtml(meta?.paneLabel || 'モデル')}</h4>
          <div class="small muted-txt">モデル未読込</div>
        </div>
      `;
    }

    let thumbHtml = '';
    if (meta.thumbnail) {
      let src = meta.thumbnail.dataUrl || '';
      if (!src && meta.thumbnail.bytes) {
        src = URL.createObjectURL(new Blob([meta.thumbnail.bytes], { type: meta.thumbnail.mimeType || 'image/png' }));
        metaThumbUrls.push(src);
      }
      if (src) {
        thumbHtml = `<img class="p5-meta-thumb" src="${escapeHtml(src)}" alt="モデルサムネイル" />`;
      }
    }

    const row = (k, v, isLink = false) => {
      if (!v) return '';
      if (isLink) {
        const href = safeHref(v);
        if (href) {
          return `<tr><th>${escapeHtml(k)}</th><td><a href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(v)}</a></td></tr>`;
        }
      }
      return `<tr><th>${escapeHtml(k)}</th><td>${escapeHtml(v)}</td></tr>`;
    };

    const permRows = (meta.permissions || [])
      .map(
        (p) =>
          `<tr><th>${escapeHtml(p.label)}</th><td><span class="badge ${escapeHtml(p.level)}">${escapeHtml(p.value)}</span></td></tr>`
      )
      .join('');

    let pmxBlock = '';
    if (meta.pmxInfo) {
      const pi = meta.pmxInfo;
      const docsHtml = (pi.bundledDocs || [])
        .map(
          (doc) => `
          <details class="p5-doc-details">
            <summary class="small">${escapeHtml(doc.path)} (${formatBytes(doc.byteLength)})</summary>
            <pre class="p5-doc-pre">${escapeHtml(doc.excerpt)}</pre>
          </details>
        `
        )
        .join('');
      pmxBlock = `
        <div class="p5-meta-subblock">
          <h5>PMX ヘッダ・コメント</h5>
          ${pi.commentJP ? `<pre class="p5-doc-pre">${escapeHtml(pi.commentJP)}</pre>` : '<div class="small muted-txt">日本語コメントなし</div>'}
          ${pi.commentEN ? `<details class="p5-doc-details"><summary class="small">English Comment</summary><pre class="p5-doc-pre">${escapeHtml(pi.commentEN)}</pre></details>` : ''}
          ${pi.gateReason ? `<div class="small"><strong>規約ゲート理由:</strong> ${escapeHtml(pi.gateReason)}</div>` : ''}
          ${docsHtml ? `<h5>同梱 README / ライセンス文書</h5>${docsHtml}` : ''}
        </div>
      `;
    }

    const sampleBlock = meta.sampleCredit
      ? `<div class="p5-sample-credit small">
           <strong>サンプル出所:</strong> ${escapeHtml(meta.sampleCredit.label)} — ${escapeHtml(meta.sampleCredit.license)}
           ${safeHref(meta.sampleCredit.sourceUrl) ? ` (<a href="${escapeHtml(safeHref(meta.sampleCredit.sourceUrl))}" target="_blank" rel="noopener noreferrer">公式ソース</a>)` : ''}
         </div>`
      : '';

    return `
      <div class="p5-meta-card">
        <div class="p5-meta-head">
          ${thumbHtml}
          <div class="p5-meta-title-block">
            <div class="p5-meta-kicker">${escapeHtml(meta.paneLabel)} <span class="badge ok">${escapeHtml(meta.format)}</span></div>
            <h4>${escapeHtml(meta.title || meta.fileName || '(名称なし)')}</h4>
            ${meta.titleEn ? `<div class="small muted-txt">${escapeHtml(meta.titleEn)}</div>` : ''}
            <div class="mono small muted-txt">${escapeHtml(meta.fileName)}</div>
          </div>
        </div>

        <table class="p5-meta-table">
          <tbody>
            ${row('バージョン', meta.version)}
            ${row('作者 (Authors)', (meta.authors || []).join(', '))}
            ${row('著作権 (Copyright)', meta.copyright)}
            ${row('連絡先 (Contact)', meta.contact)}
            ${row('参照 (References)', (meta.references || []).join(', '))}
            ${row('生成ツール (Generator)', meta.generator)}
            ${row('ライセンス', meta.license?.name)}
            ${row('ライセンス URL', meta.license?.url, true)}
            ${row('その他規約 URL', meta.license?.otherLicenseUrl, true)}
            ${row('サードパーティ規約', meta.license?.thirdPartyLicenses)}
          </tbody>
        </table>

        ${permRows ? `<h5>利用許諾・ライセンス条件</h5><table class="p5-meta-table"><tbody>${permRows}</tbody></table>` : ''}
        ${pmxBlock}
        ${sampleBlock}
      </div>
    `;
  }

  function refreshMetadataPanel() {
    if (!el.metaContainer) return;
    revokeMetaThumbUrls();

    const pkg = ctx.getActivePackage ? ctx.getActivePackage() : null;
    const afterModel = ctx.getLastAfterModel ? ctx.getLastAfterModel() : null;
    const pmxGate = ctx.getLastPmxGate ? ctx.getLastPmxGate() : null;

    const beforeMeta = pkg
      ? extractModelMetadata({
          paneLabel: '変換前 (Before)',
          fileName: pkg.name,
          bytes: pkg.primaryFile?.bytes || null,
          pkg,
          vrmMeta: comparison.leftPane?.session?.vrmMeta || null,
          sessionInfo: comparison.leftPane?.sessionInfo || null,
          pmxGate,
        })
      : { present: false, paneLabel: '変換前 (Before)' };

    const afterMeta = afterModel
      ? extractModelMetadata({
          paneLabel: '変換後 (After)',
          fileName: afterModel.name,
          bytes: afterModel.bytes || null,
          pkg: null,
          vrmMeta: comparison.rightPane?.session?.vrmMeta || null,
          sessionInfo: comparison.rightPane?.sessionInfo || null,
          pmxGate: null,
        })
      : { present: false, paneLabel: '変換後 (After)' };

    const mode = el.metaPane?.value || 'both';
    if (mode === 'left') {
      el.metaContainer.innerHTML = renderMetadataCardHtml(beforeMeta);
    } else if (mode === 'right') {
      el.metaContainer.innerHTML = renderMetadataCardHtml(afterMeta);
    } else {
      el.metaContainer.innerHTML = renderMetadataCardHtml(beforeMeta) + renderMetadataCardHtml(afterMeta);
    }
  }

  function syncShotResolutionFromPreset() {
    const presetId = el.shotPreset?.value || 'fhd';
    const preset = SCREENSHOT_RESOLUTION_PRESETS.find((p) => p.id === presetId);
    if (!preset) return;
    const isCustom = preset.id === 'custom';
    const isViewport = preset.id === 'viewport';
    if (el.shotWidth) {
      el.shotWidth.disabled = !isCustom;
      if (!isCustom && !isViewport) el.shotWidth.value = String(preset.width);
    }
    if (el.shotHeight) {
      el.shotHeight.disabled = !isCustom;
      if (!isCustom && !isViewport) el.shotHeight.value = String(preset.height);
    }
  }

  async function runScreenshotCapture() {
    if (el.btnTakeShot) el.btnTakeShot.disabled = true;
    const target = el.shotTarget?.value || 'left';
    const presetId = el.shotPreset?.value || 'fhd';
    const preset = SCREENSHOT_RESOLUTION_PRESETS.find((p) => p.id === presetId);
    const width = presetId === 'viewport' ? 0 : presetId === 'custom' ? Number(el.shotWidth?.value || 1920) : preset?.width || 1920;
    const height = presetId === 'viewport' ? 0 : presetId === 'custom' ? Number(el.shotHeight?.value || 1080) : preset?.height || 1080;
    const transparent = Boolean(el.shotTransparent?.checked);
    const hideHelpers = Boolean(el.shotHideHelpers?.checked);
    const hideSpringBoneOverlay = Boolean(el.shotHideSb?.checked);
    const includeLabels = Boolean(el.shotLabels?.checked);

    const pkg = ctx.getActivePackage ? ctx.getActivePackage() : null;
    const afterModel = ctx.getLastAfterModel ? ctx.getLastAfterModel() : null;
    const modelStem = target === 'right' && afterModel ? afterModel.name : pkg?.name || 'himorogi';

    setStatus(el.shotStatus, '高解像度 PNG をレンダリング中...', 'warn');
    try {
      const res = await captureHighResScreenshot({
        comparison,
        target,
        width,
        height,
        transparent,
        hideHelpers,
        hideSpringBoneOverlay,
        includeLabels,
        modelStem,
      });

      if (lastShotUrl) URL.revokeObjectURL(lastShotUrl);
      lastShotResult = res;
      lastShotUrl = URL.createObjectURL(res.blob);

      if (el.shotPreviewImg) el.shotPreviewImg.src = lastShotUrl;
      if (el.shotPreviewWrap) el.shotPreviewWrap.hidden = false;

      const alphaPct = (res.transparentStats.transparentRatio * 100).toFixed(1);
      const alphaText = res.transparentRequested
        ? res.transparentStats.hasTransparency
          ? `透過確認 OK (alpha=0 領域 ${alphaPct}%)`
          : '注意: 透過ピクセル未検出（カメラが全面被写体または背景設定を確認）'
        : '現在背景付き PNG';

      if (el.shotPreviewMeta) {
        el.shotPreviewMeta.innerHTML =
          `<strong>${escapeHtml(res.fileName)}</strong> — ${res.width}×${res.height} px / ${formatBytes(res.byteLength)} / ` +
          `<span class="badge ${res.transparentRequested && res.transparentStats.hasTransparency ? 'ok' : ''}">${escapeHtml(alphaText)}</span>`;
      }

      triggerDownload(res.blob, res.fileName);
      setStatus(
        el.shotStatus,
        `PNG 保存完了: ${res.fileName} (${res.width}×${res.height}, ${formatBytes(res.byteLength)}, ${alphaText})`,
        'ok'
      );
    } catch (err) {
      setStatus(
        el.shotStatus,
        `スクリーンショット撮影エラー: ${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    } finally {
      if (el.btnTakeShot) el.btnTakeShot.disabled = false;
    }
  }

  function renderVideoCapabilities() {
    if (!el.vidCaps) return;
    const caps = detectSupportedVideoFormats();
    if (!caps.supported) {
      el.vidCaps.innerHTML = '<span class="badge err">このブラウザは MediaRecorder 非対応です</span>';
      return;
    }
    const mp4Badge = caps.mp4
      ? `<span class="badge ok">MP4 対応 (${escapeHtml(caps.mp4)})</span>`
      : '<span class="badge warn">MP4 ネイティブ非対応 (WebM 自動フォールバック)</span>';
    const webmBadge = caps.webmVp9
      ? '<span class="badge ok">WebM VP9 対応</span>'
      : caps.webmVp8
        ? '<span class="badge ok">WebM VP8 対応</span>'
        : '';
    el.vidCaps.innerHTML = `${mp4Badge} ${webmBadge}`;
  }

  function finishVideoRecordingUi(result) {
    if (el.btnVidStart) el.btnVidStart.disabled = false;
    if (el.btnVidStop) el.btnVidStop.disabled = true;
    if (!result) return;

    if (lastVideoUrl) URL.revokeObjectURL(lastVideoUrl);
    lastVideoResult = result;
    lastVideoUrl = URL.createObjectURL(result.blob);

    if (el.vidPreview) {
      el.vidPreview.src = lastVideoUrl;
      el.vidPreview.load();
    }
    if (el.vidPreviewWrap) el.vidPreviewWrap.hidden = false;
    if (el.vidPreviewMeta) {
      el.vidPreviewMeta.innerHTML =
        `<strong>${escapeHtml(result.fileName)}</strong> — ${result.width}×${result.height} / ${result.durationSec.toFixed(1)}秒 (${result.framesRecorded} frames) / ${formatBytes(result.byteLength)} / ` +
        `<span class="badge ok">${escapeHtml(result.mimeType)}</span>`;
    }

    const fbNote = result.fallbackNote ? ` ※${result.fallbackNote}` : '';
    setStatus(
      el.vidStatus,
      `動画書き出し完了: ${result.fileName} (${formatBytes(result.byteLength)}, ${result.durationSec.toFixed(1)}秒)${fbNote}`,
      'ok'
    );
    triggerDownload(result.blob, result.fileName);
  }

  function startVideoRecording() {
    if (videoRecorder.isRecording()) return;
    if (promo && promo.isRunning()) {
      setStatus(el.vidStatus, '売り動画モードが実行中です。先にキャンセルまたは完了を待ってください。', 'warn');
      return;
    }
    const target = el.vidTarget?.value || 'left';
    const format = el.vidFormat?.value || 'auto';
    const presetId = el.vidPreset?.value || '720p';
    const preset = VIDEO_RESOLUTION_PRESETS.find((p) => p.id === presetId) || VIDEO_RESOLUTION_PRESETS[0];
    const fps = Number(el.vidFps?.value || 30);
    const bitrateMbps = Number(el.vidBitrate?.value || 8);
    const durVal = el.vidDuration?.value || '0';
    let durationSec = 0;
    if (durVal === 'loop') {
      const snap = comparison.getPlaybackSnapshot();
      const speed = Math.max(0.1, Number(snap.playbackSpeed || 1));
      durationSec = Math.max(1.5, Math.min(60, Number(snap.duration || 4) / speed));
    } else {
      durationSec = Math.max(0, Number(durVal || 0));
    }

    const bgState = comparison.leftPane?.lighting?.backgroundConfig;
    const backdropColor =
      bgState?.mode === 'color'
        ? bgState.color
        : bgState?.mode === 'gradient'
          ? bgState.bottomColor
          : '#131722';

    const pkg = ctx.getActivePackage ? ctx.getActivePackage() : null;
    const afterModel = ctx.getLastAfterModel ? ctx.getLastAfterModel() : null;
    const modelStem = target === 'right' && afterModel ? afterModel.name : pkg?.name || 'himorogi';

    try {
      const started = videoRecorder.start({
        target,
        format,
        width: preset.width,
        height: preset.height,
        fps,
        bitrateMbps,
        durationSec,
        hideHelpers: Boolean(el.vidHideHelpers?.checked),
        hideSpringBoneOverlay: Boolean(el.vidHideSb?.checked),
        includeLabels: Boolean(el.vidLabels?.checked),
        backdropColor,
        rewindAndPlay: Boolean(el.vidRewind?.checked),
        modelStem,
        onProgress: ({ elapsedSec, framesRecorded, targetDurationSec }) => {
          const targetTag = targetDurationSec > 0 ? ` / ${targetDurationSec.toFixed(1)}秒` : ' (手動停止待ち)';
          setStatus(
            el.vidStatus,
            `録画中 [${started.mimeType}] — ${elapsedSec.toFixed(1)}秒${targetTag} (${framesRecorded} frames)`,
            'warn'
          );
        },
        onAutoStopped: (res) => {
          finishVideoRecordingUi(res);
        },
      });

      if (el.btnVidStart) el.btnVidStart.disabled = true;
      if (el.btnVidStop) el.btnVidStop.disabled = false;
      const fb = started.fallbackNote ? ` (${started.fallbackNote})` : '';
      setStatus(el.vidStatus, `録画開始: ${started.width}×${started.height} @ ${started.fps}fps [${started.mimeType}]${fb}`, 'warn');
    } catch (err) {
      setStatus(el.vidStatus, `録画開始エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  }

  async function stopVideoRecording() {
    if (!videoRecorder.isRecording()) return;
    if (el.btnVidStop) el.btnVidStop.disabled = true;
    setStatus(el.vidStatus, '録画を停止して動画ファイルを生成中...', 'warn');
    try {
      const res = await videoRecorder.stop();
      finishVideoRecordingUi(res);
    } catch (err) {
      if (el.btnVidStart) el.btnVidStart.disabled = false;
      setStatus(el.vidStatus, `録画停止エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  }

  el.bgPreset?.addEventListener('change', () => applyBackgroundPreset(el.bgPreset.value));
  el.bgColor?.addEventListener('input', () => {
    const c = el.bgColor.value;
    if (el.bgColorHex) el.bgColorHex.textContent = c.toUpperCase();
    comparison.applyBackgroundConfig({ mode: 'color', color: c }, getBgTarget());
  });
  const applyCustomGrad = () => {
    comparison.applyBackgroundConfig(
      { mode: 'gradient', topColor: el.bgGradTop.value, bottomColor: el.bgGradBottom.value },
      getBgTarget()
    );
  };
  el.bgGradTop?.addEventListener('input', applyCustomGrad);
  el.bgGradBottom?.addEventListener('input', applyCustomGrad);
  el.btnBgReset?.addEventListener('click', () => {
    if (el.bgPreset) el.bgPreset.value = 'dark_studio';
    applyBackgroundPreset('dark_studio');
  });
  el.chkGrid?.addEventListener('change', () => {
    comparison.setHelpersVisible({ grid: el.chkGrid.checked }, getBgTarget());
  });
  el.chkAxes?.addEventListener('change', () => {
    comparison.setHelpersVisible({ axes: el.chkAxes.checked }, getBgTarget());
  });
  el.chkDiagHud?.addEventListener('change', () => {
    comparison.setDiagnosticsEnabled(el.chkDiagHud.checked);
  });

  el.lightTarget?.addEventListener('change', () => {
    const pane = getLightTarget() === 'right' ? comparison.rightPane : comparison.leftPane;
    syncLightingControlsFromPane(pane);
    renderLightingProfileBar();
  });
  el.lightMode?.addEventListener('change', () => {
    comparison.setLightingRigMode(el.lightMode.value, getLightTarget());
    renderLightingProfileBar();
  });
  el.btnLightResetAll?.addEventListener('click', () => {
    for (const p of [comparison.leftPane, comparison.rightPane]) {
      p.lighting?.resetAllSystems();
      p.updateOverlay(true);
    }
    syncLightingControlsFromPane(comparison.leftPane);
    renderLightingProfileBar();
  });

  el.pbrPreset?.addEventListener('change', () => {
    comparison.applyLightingPreset('pbr', el.pbrPreset.value, getLightTarget());
    syncLightingControlsFromPane(getLightTarget() === 'right' ? comparison.rightPane : comparison.leftPane);
    renderLightingProfileBar();
  });
  const wireLightInput = (node, sys, key, transform, readoutNode, formatter) => {
    if (!node) return;
    const evtName = node.type === 'checkbox' || node.tagName === 'SELECT' ? 'change' : 'input';
    node.addEventListener(evtName, () => {
      const val = transform(node);
      if (readoutNode && formatter) readoutNode.textContent = formatter(val);
      comparison.updateLightingConfig(sys, { [key]: val }, getLightTarget());
      renderLightingProfileBar();
    });
  };
  wireLightInput(el.pbrIblPreset, 'pbr', 'iblPreset', (n) => n.value);
  wireLightInput(el.pbrIblIntensity, 'pbr', 'iblIntensity', (n) => Number(n.value), el.pbrIblIntensityVal, (v) => v.toFixed(2));
  wireLightInput(el.pbrIblRot, 'pbr', 'iblRotationDeg', (n) => Number(n.value), el.pbrIblRotVal, (v) => `${Math.round(v)}°`);
  wireLightInput(el.pbrKeyIntensity, 'pbr', 'keyIntensity', (n) => Number(n.value), el.pbrKeyIntensityVal, (v) => v.toFixed(2));
  wireLightInput(el.pbrKeyColor, 'pbr', 'keyColor', (n) => n.value);
  wireLightInput(el.pbrKeyAz, 'pbr', 'keyAzimuth', (n) => Number(n.value), el.pbrKeyAzVal, (v) => `${Math.round(v)}°`);
  wireLightInput(el.pbrKeyEl, 'pbr', 'keyElevation', (n) => Number(n.value), el.pbrKeyElVal, (v) => `${Math.round(v)}°`);
  wireLightInput(el.pbrRimIntensity, 'pbr', 'rimIntensity', (n) => Number(n.value), el.pbrRimIntensityVal, (v) => v.toFixed(2));
  el.btnPbrReset?.addEventListener('click', () => {
    comparison.resetLightingSystem('pbr', getLightTarget());
    if (el.pbrPreset) el.pbrPreset.value = 'pbr_room_default';
    syncLightingControlsFromPane(getLightTarget() === 'right' ? comparison.rightPane : comparison.leftPane);
    renderLightingProfileBar();
  });

  el.mtoonPreset?.addEventListener('change', () => {
    comparison.applyLightingPreset('mtoon', el.mtoonPreset.value, getLightTarget());
    syncLightingControlsFromPane(getLightTarget() === 'right' ? comparison.rightPane : comparison.leftPane);
    renderLightingProfileBar();
  });
  wireLightInput(el.mtoonKeyIntensity, 'mtoon', 'keyIntensity', (n) => Number(n.value), el.mtoonKeyIntensityVal, (v) => v.toFixed(2));
  wireLightInput(el.mtoonKeyColor, 'mtoon', 'keyColor', (n) => n.value);
  wireLightInput(el.mtoonKeyAz, 'mtoon', 'keyAzimuth', (n) => Number(n.value), el.mtoonKeyAzVal, (v) => `${Math.round(v)}°`);
  wireLightInput(el.mtoonKeyEl, 'mtoon', 'keyElevation', (n) => Number(n.value), el.mtoonKeyElVal, (v) => `${Math.round(v)}°`);
  wireLightInput(el.mtoonFillIntensity, 'mtoon', 'fillIntensity', (n) => Number(n.value), el.mtoonFillIntensityVal, (v) => v.toFixed(2));
  wireLightInput(el.mtoonFillColor, 'mtoon', 'fillColor', (n) => n.value);
  wireLightInput(el.mtoonHemiIntensity, 'mtoon', 'hemiIntensity', (n) => Number(n.value), el.mtoonHemiIntensityVal, (v) => v.toFixed(2));
  wireLightInput(el.mtoonHemiSky, 'mtoon', 'hemiSkyColor', (n) => n.value);
  wireLightInput(el.mtoonHemiGround, 'mtoon', 'hemiGroundColor', (n) => n.value);
  wireLightInput(el.mtoonDualPbrIbl, 'mtoon', 'dualPbrIblEnabled', (n) => Boolean(n.checked));
  el.btnMtoonReset?.addEventListener('click', () => {
    comparison.resetLightingSystem('mtoon', getLightTarget());
    if (el.mtoonPreset) el.mtoonPreset.value = 'mtoon_default';
    syncLightingControlsFromPane(getLightTarget() === 'right' ? comparison.rightPane : comparison.leftPane);
    renderLightingProfileBar();
  });

  el.mmdPreset?.addEventListener('change', () => {
    comparison.applyLightingPreset('mmd', el.mmdPreset.value, getLightTarget());
    syncLightingControlsFromPane(getLightTarget() === 'right' ? comparison.rightPane : comparison.leftPane);
    renderLightingProfileBar();
  });
  wireLightInput(el.mmdKeyIntensity, 'mmd', 'keyIntensity', (n) => Math.min(1.0, Math.max(0, Number(n.value))), el.mmdKeyIntensityVal, (v) => v.toFixed(2));
  wireLightInput(el.mmdKeyColor, 'mmd', 'keyColor', (n) => n.value);
  wireLightInput(el.mmdKeyAz, 'mmd', 'keyAzimuth', (n) => Number(n.value), el.mmdKeyAzVal, (v) => `${Math.round(v)}°`);
  wireLightInput(el.mmdKeyEl, 'mmd', 'keyElevation', (n) => Number(n.value), el.mmdKeyElVal, (v) => `${Math.round(v)}°`);
  el.btnMmdReset?.addEventListener('click', () => {
    comparison.resetLightingSystem('mmd', getLightTarget());
    if (el.mmdPreset) el.mmdPreset.value = 'mmd_default';
    syncLightingControlsFromPane(getLightTarget() === 'right' ? comparison.rightPane : comparison.leftPane);
    renderLightingProfileBar();
  });

  el.matPane?.addEventListener('change', () => {
    selectedMaterialId = null;
    refreshMaterialInspector({ autoSelectPane: false });
  });
  el.matSearch?.addEventListener('input', () => renderMaterialList());
  el.btnMatResetOne?.addEventListener('click', () => {
    const entry = inspectedMaterials.materials.find((m) => m.id === selectedMaterialId);
    if (entry && entry.editable) {
      resetMToonEntry(entry);
      renderMaterialList();
      renderSelectedMaterialEditor();
    }
  });
  el.btnMatResetAll?.addEventListener('click', () => {
    resetAllMToonEntries(inspectedMaterials.materials);
    resetBatchSlidersUi();
    renderMaterialList();
    renderSelectedMaterialEditor();
  });
  el.btnMatExportJson?.addEventListener('click', () => {
    const pane = getActiveMaterialPane();
    const modelName = pane?.sessionInfo?.modelName || pane?.sessionInfo?.label || 'model';
    const summary = buildMToonEditSummaryJson(inspectedMaterials.materials, modelName);
    const blob = new Blob([JSON.stringify(summary, null, 2) + '\n'], { type: 'application/json' });
    triggerDownload(blob, 'mtoon_display_edits.json');
  });

  const wireMatField = (node, key, transform, readoutNode, formatter) => {
    if (!node) return;
    const evtName = node.type === 'checkbox' ? 'change' : 'input';
    node.addEventListener(evtName, () => {
      const val = transform(node);
      if (readoutNode && formatter) readoutNode.textContent = formatter(val);
      applyPatchToSelected({ [key]: val });
    });
  };
  wireMatField(el.mColor, 'colorHex', (n) => n.value);
  wireMatField(el.mShadeColor, 'shadeColorHex', (n) => n.value);
  wireMatField(el.mShift, 'shadingShiftFactor', (n) => Number(n.value), el.mShiftVal, (v) => v.toFixed(2));
  wireMatField(el.mToony, 'shadingToonyFactor', (n) => Number(n.value), el.mToonyVal, (v) => v.toFixed(2));
  wireMatField(el.mGi, 'giEqualizationFactor', (n) => Number(n.value), el.mGiVal, (v) => v.toFixed(2));
  wireMatField(el.mRimColor, 'parametricRimColorHex', (n) => n.value);
  wireMatField(el.mRimPower, 'parametricRimFresnelPowerFactor', (n) => Number(n.value), el.mRimPowerVal, (v) => v.toFixed(2));
  wireMatField(el.mRimLift, 'parametricRimLiftFactor', (n) => Number(n.value), el.mRimLiftVal, (v) => v.toFixed(2));
  wireMatField(el.mRimMix, 'rimLightingMixFactor', (n) => Number(n.value), el.mRimMixVal, (v) => v.toFixed(2));
  wireMatField(el.mMatcapColor, 'matcapColorHex', (n) => n.value);
  wireMatField(el.mEmissiveColor, 'emissiveColorHex', (n) => n.value);
  wireMatField(el.mEmissiveIntensity, 'emissiveIntensity', (n) => Number(n.value), el.mEmissiveIntensityVal, (v) => v.toFixed(2));
  wireMatField(el.mOutlineWidth, 'outlineWidthFactor', (n) => Number(n.value), el.mOutlineWidthVal, (v) => v.toFixed(4));
  wireMatField(el.mOutlineColor, 'outlineColorHex', (n) => n.value);
  wireMatField(el.mOutlineMix, 'outlineLightingMixFactor', (n) => Number(n.value), el.mOutlineMixVal, (v) => v.toFixed(2));
  wireMatField(el.mOpacity, 'opacity', (n) => Number(n.value), el.mOpacityVal, (v) => v.toFixed(2));
  wireMatField(el.mDoubleSided, 'doubleSided', (n) => Boolean(n.checked));
  wireMatField(el.mUvScrollX, 'uvAnimationScrollXSpeedFactor', (n) => Number(n.value), el.mUvScrollXVal, (v) => v.toFixed(2));
  wireMatField(el.mUvScrollY, 'uvAnimationScrollYSpeedFactor', (n) => Number(n.value), el.mUvScrollYVal, (v) => v.toFixed(2));
  wireMatField(el.mUvRot, 'uvAnimationRotationSpeedFactor', (n) => Number(n.value), el.mUvRotVal, (v) => v.toFixed(2));

  const applyBatchOffsets = () => {
    const sOff = Number(el.matBatchShift?.value || 0);
    const tOff = Number(el.matBatchToony?.value || 0);
    const gOff = Number(el.matBatchGi?.value || 0);
    if (el.matBatchShiftVal) el.matBatchShiftVal.textContent = (sOff >= 0 ? '+' : '') + sOff.toFixed(2);
    if (el.matBatchToonyVal) el.matBatchToonyVal.textContent = (tOff >= 0 ? '+' : '') + tOff.toFixed(2);
    if (el.matBatchGiVal) el.matBatchGiVal.textContent = (gOff >= 0 ? '+' : '') + gOff.toFixed(2);
    applyGlobalMToonOffsets(inspectedMaterials.materials, {
      shadingShiftOffset: sOff,
      shadingToonyOffset: tOff,
      giEqualizationOffset: gOff,
    });
    renderMaterialList();
    renderSelectedMaterialEditor();
  };
  el.matBatchShift?.addEventListener('input', applyBatchOffsets);
  el.matBatchToony?.addEventListener('input', applyBatchOffsets);
  el.matBatchGi?.addEventListener('input', applyBatchOffsets);
  el.btnMatBatchReset?.addEventListener('click', () => {
    resetAllMToonEntries(inspectedMaterials.materials);
    resetBatchSlidersUi();
    renderMaterialList();
    renderSelectedMaterialEditor();
  });

  el.metaPane?.addEventListener('change', refreshMetadataPanel);
  el.btnMetaRefresh?.addEventListener('click', refreshMetadataPanel);

  el.shotPreset?.addEventListener('change', syncShotResolutionFromPreset);
  el.btnTakeShot?.addEventListener('click', runScreenshotCapture);
  el.btnShotRedownload?.addEventListener('click', () => {
    if (lastShotResult) triggerDownload(lastShotResult.blob, lastShotResult.fileName);
  });

  el.btnVidStart?.addEventListener('click', startVideoRecording);
  el.btnVidStop?.addEventListener('click', stopVideoRecording);
  el.btnVidDownload?.addEventListener('click', () => {
    if (lastVideoResult) triggerDownload(lastVideoResult.blob, lastVideoResult.fileName);
  });

  const promo = initPromoController({
    ...ctx,
    isManualVideoRecording: () => videoRecorder.isRecording(),
  });

  syncLightingControlsFromPane(comparison.leftPane);
  renderLightingProfileBar();
  syncShotResolutionFromPreset();
  renderVideoCapabilities();
  refreshMaterialInspector({ autoSelectPane: false });
  refreshMetadataPanel();
  renderDiagnosticsSummary(comparison.getDiagnosticsSnapshot());

  return {
    onModelsChanged({ paneSide = 'both' } = {}) {
      renderLightingProfileBar();
      refreshMaterialInspector({ autoSelectPane: paneSide === 'right' || paneSide === 'both' });
      refreshMetadataPanel();
      renderDiagnosticsSummary(comparison.getDiagnosticsSnapshot());
      promo.onModelsChanged();
    },
    onPmxGateChanged() {
      refreshMetadataPanel();
    },
    onTabActivated() {
      renderLightingProfileBar();
      refreshMaterialInspector({ autoSelectPane: false });
      refreshMetadataPanel();
      renderDiagnosticsSummary(comparison.getDiagnosticsSnapshot());
      promo.onTabActivated();
    },
  };
}
