/**
 * Himorogi Web Viewer — Promo Video Mode UI Controller (売り動画モード).
 *
 * Mounted inside Phase 5's Publishing Export area (`#p5-promo-card`).
 * Coordinates:
 *   - Loading & validating `presets/promo_segments.json`
 *   - Segment checkbox selection, default-order reordering (▲/▼), quick presets
 *   - Fixed-template telop text-only editing (headline / subline / title card / end card)
 *   - Layout selection: auto (segment default) | (a) side_by_side | (b) wipe
 *   - Camera preset preview per segment before export
 *   - Total duration estimate readout
 *   - Auto-preparing Before/After pair via Phase 1 pipeline conversion when needed
 *   - Live preview (no recording) & continuous single-video mp4/WebM export
 *   - Progress display (current segment + overall fraction) & cancel support
 */

import {
  VIDEO_RESOLUTION_PRESETS,
  detectSupportedVideoFormats,
} from './media-exporter.js';
import {
  KNOWN_STAGE_IDS,
  buildPromoTimeline,
  loadPromoSegmentsCatalog,
  resolveSegmentLayout,
} from './promo-segments.js';
import {
  PromoVideoSession,
  applyPromoCameraPreset,
} from './promo-video-composer.js';
import { escapeHtml, formatBytes } from './report-renderer.js';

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

export function initPromoController(ctx) {
  const { comparison } = ctx;
  const $ = (id) => document.getElementById(id);

  const el = {
    catalogBadge: $('p5-promo-catalog-badge'),
    layout: $('p5-promo-layout'),
    format: $('p5-promo-format'),
    preset: $('p5-promo-preset'),
    fps: $('p5-promo-fps'),
    bitrate: $('p5-promo-bitrate'),
    chkTitle: $('p5-promo-chk-title'),
    chkEnd: $('p5-promo-chk-end'),
    chkHideHelpers: $('p5-promo-chk-hide-helpers'),
    chkAutoConvert: $('p5-promo-chk-auto-convert'),
    titleHeadline: $('p5-promo-title-headline'),
    titleSubline: $('p5-promo-title-subline'),
    endProduct: $('p5-promo-end-product'),
    endRepoUrl: $('p5-promo-end-repo-url'),
    totalDuration: $('p5-promo-total-duration'),
    btnSelectAll: $('p5-promo-btn-select-all'),
    btnSelectCore: $('p5-promo-btn-select-core'),
    btnResetOrder: $('p5-promo-btn-reset-order'),
    segmentList: $('p5-promo-segment-list'),
    liveWrap: $('p5-promo-live-wrap'),
    liveCanvas: $('p5-promo-live-canvas'),
    progressWrap: $('p5-promo-progress-wrap'),
    progressFill: $('p5-promo-progress-fill'),
    progressText: $('p5-promo-progress-text'),
    btnPreview: $('p5-promo-btn-preview'),
    btnExport: $('p5-promo-btn-export'),
    btnCancel: $('p5-promo-btn-cancel'),
    status: $('p5-promo-status'),
    resultWrap: $('p5-promo-result-wrap'),
    resultMeta: $('p5-promo-result-meta'),
    resultVideo: $('p5-promo-result-video'),
    btnRedownload: $('p5-promo-btn-redownload'),
  };

  if (!el.segmentList) {
    return {
      isRunning: () => false,
      onModelsChanged() {},
      onTabActivated() {},
    };
  }

  // Populate resolution presets
  if (el.preset) {
    el.preset.innerHTML = VIDEO_RESOLUTION_PRESETS.map(
      (p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.label)}</option>`
    ).join('');
    el.preset.value = '720p';
  }

  const session = new PromoVideoSession(comparison);
  let catalog = null;
  let orderedIds = [];
  let selectedIds = new Set();
  let textOverrides = {}; // { [segId]: { headline, subline } }
  let lastExportResult = null;
  let lastExportUrl = null;
  let isPreparingPipeline = false;

  function collectRuntimeContext() {
    const pkg = ctx.getActivePackage ? ctx.getActivePackage() : null;
    const afterModel = ctx.getLastAfterModel ? ctx.getLastAfterModel() : null;
    const conv = ctx.getLastConversion ? ctx.getLastConversion() : null;
    const presetName = ctx.getPresetName ? ctx.getPresetName() : 'default';
    const lintRes = ctx.getLastLintResult ? ctx.getLastLintResult() : null;
    const batchRes = ctx.getLastBatchResult ? ctx.getLastBatchResult() : null;

    const rightInfo = comparison.rightPane?.sessionInfo || null;
    const leftInfo = comparison.leftPane?.sessionInfo || null;
    const activeInfo = rightInfo || leftInfo || null;

    const modelName = pkg?.name || activeInfo?.modelName || 'VRM アバター';
    const vrmVer = activeInfo?.metaVersion ? `VRM ${activeInfo.metaVersion}` : 'VRM 1.0';

    const lintReport =
      lintRes?.report ||
      (conv?.pipelineReport?.stages || []).find((st) => st.stage === 'lint')?.stage_report ||
      null;
    const lintSummary = lintReport?.summary
      ? `全${lintReport.summary.total_checks ?? 21}項目 (err:${lintReport.summary.error ?? 0} warn:${lintReport.summary.warning ?? 0} ok:${lintReport.summary.ok ?? 0})`
      : '21項目品質診断対応';

    const verifyReport = conv?.verifyReport || null;
    const verifyStatus = verifyReport?.summary
      ? verifyReport.summary.ok
        ? 'verify 通過 (破損参照 0件)'
        : `verify 指摘 (破損参照 ${verifyReport.summary.total_broken_refs ?? 0}件)`
      : 'verify 通過';

    const colliderNum = rightInfo?.colliderCount ?? leftInfo?.colliderCount ?? null;
    const colliderCountLabel = Number.isFinite(colliderNum) && colliderNum > 0
      ? `${colliderNum} 個`
      : '自動生成済み';

    const jointNum = rightInfo?.jointCount ?? leftInfo?.jointCount ?? null;
    const springboneCountLabel = Number.isFinite(jointNum) && jointNum > 0
      ? `${jointNum} ジョイント`
      : '自動生成済み';

    let batchItems = [];
    if (batchRes?.batchReportJson) {
      try {
        const parsed = JSON.parse(batchRes.batchReportJson);
        if (Array.isArray(parsed?.items)) {
          batchItems = parsed.items.map((it) => ({
            name: it.input_name || it.file || 'model.vrm',
            status: it.status || 'success',
          }));
        }
      } catch {
        // Ignore parse fallback
      }
    }
    const batchCountLabel = batchItems.length > 0
      ? `${batchItems.length} ファイル一括処理済み`
      : '複数ファイル一括対応';

    return {
      modelStem: afterModel?.name || pkg?.name || 'himorogi',
      templateVars: {
        model_name: modelName,
        conversion_preset: presetName,
        vrm_version: vrmVer,
        lint_summary: lintSummary,
        verify_status: verifyStatus,
        collider_count: colliderCountLabel,
        springbone_count: springboneCountLabel,
        batch_count: batchCountLabel,
      },
      runtimeData: {
        modelName,
        lintReport,
        verifyReport,
        colliderCountLabel,
        batchItems,
      },
    };
  }

  function buildCurrentTimeline() {
    if (!catalog) return null;
    const rt = collectRuntimeContext();
    const titleOverrides = {
      headline: el.titleHeadline?.value || catalog.title_card?.headline,
      subline: el.titleSubline?.value || catalog.title_card?.subline,
    };
    const endOverrides = {
      product_name: el.endProduct?.value || catalog.end_card?.product_name,
      repo_url: el.endRepoUrl?.value || catalog.end_card?.repo_url,
    };
    const timeline = buildPromoTimeline(catalog, {
      orderedSegmentIds: orderedIds,
      selectedIds,
      includeTitleCard: Boolean(el.chkTitle?.checked),
      includeEndCard: Boolean(el.chkEnd?.checked),
      textOverrides,
      titleOverrides,
      endOverrides,
      globalLayout: el.layout?.value || 'auto',
      templateVars: rt.templateVars,
    });
    return { timeline, rt };
  }

  function updateDurationSummary() {
    if (!catalog || !el.totalDuration) return;
    const built = buildCurrentTimeline();
    if (!built) return;
    const { timeline } = built;
    const cards = [];
    if (el.chkTitle?.checked) cards.push('タイトル');
    if (el.chkEnd?.checked) cards.push('エンド');
    const maxSec = Number(catalog.max_total_duration_sec || 60);
    const overWarn = timeline.totalDurationSec > maxSec ? '60 秒を超えています。' : '';
    el.totalDuration.textContent =
      `場面 ${timeline.segmentCount} 個、およそ ${Math.round(timeline.totalDurationSec)} 秒。${overWarn}`;
    el.totalDuration.className = overWarn ? 'note warn-text' : 'note';

    const busy = session.isRunning() || isPreparingPipeline;
    if (el.btnPreview) el.btnPreview.disabled = busy || timeline.items.length === 0;
    if (el.btnExport) el.btnExport.disabled = busy || timeline.items.length === 0;
    if (el.btnCancel) el.btnCancel.disabled = !busy;
  }

  function previewSegmentCamera(segId) {
    if (!catalog || session.isRunning()) return;
    const seg = catalog.segments.find((s) => s.id === segId);
    if (!seg) return;
    const camPreset = catalog.camera_presets?.[seg.camera_preset];
    if (!camPreset) return;

    comparison.setCameraLinked(true);
    if (seg.preset_motion) {
      comparison.setPresetMotion(seg.preset_motion, { autoPlay: true });
    } else {
      comparison.setPresetPose(seg.pose_id || 'apose');
    }
    try {
      comparison.leftPane.session?.update(0, comparison.syncState);
      comparison.rightPane.session?.update(0, comparison.syncState);
    } catch {
      // Ignore
    }
    applyPromoCameraPreset(comparison, camPreset);
    setStatus(
      el.status,
      `「${seg.headline}」の映り方にしました。`,
      'ok'
    );
  }
  function renderSegmentList() {
    if (!catalog || !el.segmentList) return;
    const segById = new Map(catalog.segments.map((s) => [s.id, s]));
    const globalLayout = el.layout?.value || 'auto';

    el.segmentList.innerHTML = orderedIds
      .map((id, idx) => {
        const seg = segById.get(id);
        if (!seg) return '';
        const checked = selectedIds.has(id);
        const camDef = catalog.camera_presets?.[seg.camera_preset];
        const effLayout = resolveSegmentLayout(seg, globalLayout);
        const layoutLabel = effLayout === 'wipe' ? '境目を動かす' : '左右に並べる';
        const curHead = textOverrides[id]?.headline ?? seg.headline;
        const curSub = textOverrides[id]?.subline ?? seg.subline;

        return (
          `<div class="segment${checked ? ' selected' : ''}" data-seg-id="${escapeHtml(id)}">` +
            `<label class="check">` +
              `<input type="checkbox" data-promo-chk="${escapeHtml(id)}"${checked ? ' checked' : ''} />` +
              `<span>${escapeHtml(curHead)}</span>` +
            `</label>` +
            `<span class="muted" title="${escapeHtml(camDef?.label || seg.camera_preset)}、${escapeHtml(layoutLabel)}">${Math.round(seg.duration_sec)} 秒</span>` +
            `<details class="raw"><summary>編集</summary><div class="sec-body">` +
              `<label class="field"><span>見出し</span>` +
                `<input type="text" data-promo-headline="${escapeHtml(id)}" value="${escapeHtml(curHead)}" /></label>` +
              `<label class="field"><span>説明</span>` +
                `<input type="text" data-promo-subline="${escapeHtml(id)}" value="${escapeHtml(curSub)}" /></label>` +
              `<div class="row">` +
                `<button type="button" data-promo-cam="${escapeHtml(id)}">映り方を見る</button>` +
                `<button type="button" data-promo-up="${escapeHtml(id)}"${idx === 0 ? ' disabled' : ''}>前へ</button>` +
                `<button type="button" data-promo-down="${escapeHtml(id)}"${idx === orderedIds.length - 1 ? ' disabled' : ''}>後へ</button>` +
              `</div>` +
            `</div></details>` +
          `</div>`
        );
      })
      .join('');

    updateDurationSummary();
  }

  function updateProgressUi(prog) {
    if (!el.progressWrap || !el.progressFill || !el.progressText) return;
    el.progressWrap.hidden = false;
    const pct = Math.max(0, Math.min(100, Math.round((prog.overallFraction || 0) * 100)));
    el.progressFill.style.width = `${pct}%`;
    el.progressText.textContent =
      `${prog.currentLabel}（${Math.round(prog.elapsedSec || 0)} / ${Math.round(prog.totalDurationSec || 0)} 秒）`;
  }

  function setBusyUi(busy) {
    if (el.btnPreview) el.btnPreview.disabled = busy;
    if (el.btnExport) el.btnExport.disabled = busy;
    if (el.btnCancel) el.btnCancel.disabled = !busy;
    if (el.btnSelectAll) el.btnSelectAll.disabled = busy;
    if (el.btnSelectCore) el.btnSelectCore.disabled = busy;
    if (el.btnResetOrder) el.btnResetOrder.disabled = busy;
  }

  async function ensureBeforeAfterPairIfNeeded() {
    if (!el.chkAutoConvert?.checked) return true;
    const pkg = ctx.getActivePackage ? ctx.getActivePackage() : null;
    const afterModel = ctx.getLastAfterModel ? ctx.getLastAfterModel() : null;
    if (!pkg || (pkg.kind !== 'vrm' && pkg.kind !== 'gltf-json')) {
      return true;
    }
    if (afterModel && afterModel.bytes) {
      return true;
    }
    if (typeof ctx.ensureConvertedAfterModel !== 'function') {
      return true;
    }

    isPreparingPipeline = true;
    setBusyUi(true);
    setStatus(
      el.status,
      '先に変換しています',
      'busy'
    );
    try {
      await ctx.ensureConvertedAfterModel();
      return true;
    } catch (err) {
      setStatus(
        el.status,
        `変換できませんでした。${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
      return false;
    } finally {
      isPreparingPipeline = false;
      setBusyUi(false);
    }
  }

  async function runPromoFlow({ record = false } = {}) {
    if (!catalog) {
      setStatus(el.status, '場面の一覧を読み込めていません。', 'err');
      return;
    }
    if (session.isRunning() || isPreparingPipeline) return;
    if (ctx.isManualVideoRecording && ctx.isManualVideoRecording()) {
      setStatus(el.status, '動画を録画しています。先に止めてください。', 'warn');
      return;
    }

    if (record) {
      const caps = detectSupportedVideoFormats();
      if (!caps.supported) {
        setStatus(el.status, 'このブラウザでは動画を録れません。', 'err');
        return;
      }
      const prepared = await ensureBeforeAfterPairIfNeeded();
      if (!prepared) return;
    }

    const built = buildCurrentTimeline();
    if (!built || built.timeline.items.length === 0) {
      setStatus(el.status, '場面を 1 つ以上選んでください。', 'warn');
      return;
    }

    const presetId = el.preset?.value || '720p';
    const resPreset = VIDEO_RESOLUTION_PRESETS.find((p) => p.id === presetId) || VIDEO_RESOLUTION_PRESETS[0];
    const format = el.format?.value || 'auto';
    const fps = Number(el.fps?.value || 30);
    const bitrateMbps = Number(el.bitrate?.value || 8);
    const hideHelpers = Boolean(el.chkHideHelpers?.checked);

    const bgState = comparison.leftPane?.lighting?.backgroundConfig;
    const backdropColor =
      bgState?.mode === 'color'
        ? bgState.color
        : bgState?.mode === 'gradient'
          ? bgState.bottomColor
          : '#131722';

    setBusyUi(true);
    if (el.liveWrap) el.liveWrap.hidden = false;
    if (el.progressWrap) el.progressWrap.hidden = false;
    if (el.progressFill) el.progressFill.style.width = '0%';
    if (el.progressText) {
      el.progressText.textContent = '';
    }
    setStatus(
      el.status,
      record
        ? '録画しています。終わるまで、この画面を開いたままにしてください。'
        : '試しに再生しています',
      'busy'
    );

    try {
      const result = await session.run({
        catalog,
        timeline: built.timeline,
        record,
        format,
        width: resPreset.width,
        height: resPreset.height,
        fps,
        bitrateMbps,
        hideHelpers,
        backdropColor,
        modelStem: built.rt.modelStem,
        previewCanvas: el.liveCanvas || null,
        runtimeData: built.rt.runtimeData,
        onProgress: updateProgressUi,
      });

      if (result.cancelled) {
        setStatus(
          el.status,
          '中止しました。',
          ''
        );
      } else if (record && result.blob) {
        if (lastExportUrl) URL.revokeObjectURL(lastExportUrl);
        lastExportResult = result;
        lastExportUrl = URL.createObjectURL(result.blob);
        if (el.resultVideo) {
          el.resultVideo.src = lastExportUrl;
          el.resultVideo.load();
        }
        if (el.resultWrap) el.resultWrap.hidden = false;
        if (el.resultMeta) {
          el.resultMeta.innerHTML =
            `${result.width}×${result.height}、${result.durationSec.toFixed(1)} 秒、${formatBytes(result.byteLength)}`;
        }
        if (el.progressFill) el.progressFill.style.width = '100%';
        if (el.progressText) {
          el.progressText.textContent = '';
        }
        setStatus(
          el.status,
          `${result.fileName} を保存しました。${result.fallbackNote || ''}`,
          'ok'
        );
        triggerDownload(result.blob, result.fileName);
      } else {
        if (el.progressFill) el.progressFill.style.width = '100%';
        if (el.progressText) {
          el.progressText.textContent = '';
        }
        setStatus(
          el.status,
          '最後まで再生しました。',
          'ok'
        );
      }
    } catch (err) {
      setStatus(
        el.status,
        `紹介動画を作れませんでした。${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    } finally {
      setBusyUi(false);
      updateDurationSummary();
    }
  }

  // Event delegation on segment list
  el.segmentList.addEventListener('change', (evt) => {
    const target = evt.target;
    if (!(target instanceof HTMLInputElement)) return;
    const chkId = target.dataset.promoChk;
    if (chkId) {
      if (target.checked) selectedIds.add(chkId);
      else selectedIds.delete(chkId);
      const row = target.closest('.p5-promo-seg-row');
      if (row) row.classList.toggle('selected', target.checked);
      updateDurationSummary();
    }
  });

  el.segmentList.addEventListener('input', (evt) => {
    const target = evt.target;
    if (!(target instanceof HTMLInputElement)) return;
    const hId = target.dataset.promoHeadline;
    const sId = target.dataset.promoSubline;
    if (hId) {
      textOverrides[hId] = { ...(textOverrides[hId] || {}), headline: target.value };
    } else if (sId) {
      textOverrides[sId] = { ...(textOverrides[sId] || {}), subline: target.value };
    }
  });

  el.segmentList.addEventListener('click', (evt) => {
    const btn = evt.target instanceof Element ? evt.target.closest('button') : null;
    if (!btn) return;
    const camId = btn.dataset.promoCam;
    if (camId) {
      previewSegmentCamera(camId);
      return;
    }
    const upId = btn.dataset.promoUp;
    if (upId) {
      const idx = orderedIds.indexOf(upId);
      if (idx > 0) {
        const tmp = orderedIds[idx - 1];
        orderedIds[idx - 1] = orderedIds[idx];
        orderedIds[idx] = tmp;
        renderSegmentList();
      }
      return;
    }
    const downId = btn.dataset.promoDown;
    if (downId) {
      const idx = orderedIds.indexOf(downId);
      if (idx >= 0 && idx < orderedIds.length - 1) {
        const tmp = orderedIds[idx + 1];
        orderedIds[idx + 1] = orderedIds[idx];
        orderedIds[idx] = tmp;
        renderSegmentList();
      }
    }
  });

  el.layout?.addEventListener('change', renderSegmentList);
  el.chkTitle?.addEventListener('change', updateDurationSummary);
  el.chkEnd?.addEventListener('change', updateDurationSummary);

  el.btnSelectAll?.addEventListener('click', () => {
    if (!catalog) return;
    selectedIds = new Set(orderedIds);
    renderSegmentList();
  });

  el.btnSelectCore?.addEventListener('click', () => {
    if (!catalog) return;
    selectedIds = new Set(['seg_springbone', 'seg_twist']);
    renderSegmentList();
  });

  el.btnResetOrder?.addEventListener('click', () => {
    if (!catalog) return;
    orderedIds = catalog.segments.map((s) => s.id);
    selectedIds = new Set(catalog.segments.filter((s) => s.default_selected !== false).map((s) => s.id));
    textOverrides = {};
    if (el.titleHeadline) el.titleHeadline.value = catalog.title_card?.headline || '';
    if (el.titleSubline) el.titleSubline.value = catalog.title_card?.subline || '';
    if (el.endProduct) el.endProduct.value = catalog.end_card?.product_name || '';
    if (el.endRepoUrl) el.endRepoUrl.value = catalog.end_card?.repo_url || '';
    if (el.chkTitle) el.chkTitle.checked = catalog.title_card?.default_enabled !== false;
    if (el.chkEnd) el.chkEnd.checked = catalog.end_card?.default_enabled !== false;
    if (el.layout) el.layout.value = 'auto';
    renderSegmentList();
  });

  el.btnPreview?.addEventListener('click', () => runPromoFlow({ record: false }));
  el.btnExport?.addEventListener('click', () => runPromoFlow({ record: true }));
  el.btnCancel?.addEventListener('click', () => session.cancel());
  el.btnRedownload?.addEventListener('click', () => {
    if (lastExportResult?.blob) {
      triggerDownload(lastExportResult.blob, lastExportResult.fileName);
    }
  });

  // Load segment catalog on initialization
  async function loadCatalog() {
    try {
      let motionIds = comparison.presetMotionCatalog
        ? (comparison.presetMotionCatalog.presets || []).map((p) => p.id)
        : null;
      if (!motionIds) {
        try {
          const mResp = await fetch('./presets/motions.json', { cache: 'no-cache' });
          if (mResp.ok) {
            const mDoc = await mResp.json();
            motionIds = (mDoc.presets || []).map((p) => p.id);
            if (!comparison.presetMotionCatalog) {
              comparison.setPresetMotionCatalog(mDoc);
            }
          }
        } catch {
          // Non-fatal fallback; Phase 3 loader also populates comparison.presetMotionCatalog
        }
      }
      const { catalog: doc, validation } = await loadPromoSegmentsCatalog(
        './presets/promo_segments.json',
        { motionIds, stageIds: KNOWN_STAGE_IDS }
      );
      catalog = doc;
      orderedIds = doc.segments.map((s) => s.id);
      selectedIds = new Set(doc.segments.filter((s) => s.default_selected !== false).map((s) => s.id));

      if (el.chkTitle) el.chkTitle.checked = doc.title_card?.default_enabled !== false;
      if (el.chkEnd) el.chkEnd.checked = doc.end_card?.default_enabled !== false;
      if (el.titleHeadline) el.titleHeadline.value = doc.title_card?.headline || '';
      if (el.titleSubline) el.titleSubline.value = doc.title_card?.subline || '';
      if (el.endProduct) el.endProduct.value = doc.end_card?.product_name || '';
      if (el.endRepoUrl) el.endRepoUrl.value = doc.end_card?.repo_url || '';

      if (el.catalogBadge) {
        if (validation.ok) {
          el.catalogBadge.textContent = `場面 ${doc.segments.length} 個`;
          el.catalogBadge.className = 'badge ok';
        } else {
          el.catalogBadge.textContent = `定義に問題 ${validation.errors.length} 件`;
          el.catalogBadge.className = 'badge warn';
        }
      }
      renderSegmentList();
    } catch (err) {
      if (el.catalogBadge) {
        el.catalogBadge.textContent = '読み込めません';
        el.catalogBadge.className = 'badge err';
      }
      setStatus(
        el.status,
        `場面の一覧を読み込めませんでした。${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    }
  }

  loadCatalog();

  return {
    isRunning: () => session.isRunning() || isPreparingPipeline,
    onModelsChanged() {
      updateDurationSummary();
    },
    onTabActivated() {
      updateDurationSummary();
    },
  };
}