/**
 * Himorogi Web Viewer — Phase 2 UI Controller.
 *
 * Orchestrates:
 *  - Mode tabs (Pipeline / Individual Stage / Lint 21 / Verify Standalone / Batch / PMX Dict Link)
 *  - Individual stage execution for all 13 CLI subcommand equivalents
 *  - Lint 21-item diagnostic panel (on Before, After, or arbitrary file)
 *  - Verify standalone execution (on dropped/selected file, Before, or After)
 *  - Batch multi-file execution with live progress, preview, and aggregate ZIP download
 *  - PMX terms dictionary linking (custom dictionary upload, re-match, 3-way check, GateResult JSON upload)
 */

import { presetLabel, stageLabel } from './labels.js';
import {
  STAGE_DEFINITIONS,
  STAGE_DEF_MAP,
  renderStageParamsForm,
  collectStageOptions,
  formatCliPreview,
} from './stage-definitions.js';
import {
  renderDictLinkSectionHtml,
  renderLintDiagnosticPanel,
  renderStandaloneVerifyReport,
  renderIndividualStageReport,
  renderBatchAggregateReport,
} from './phase2-renderers.js';
import {
  intakeBatchFilesFromDataTransfer,
  intakeBatchFilesFromFileList,
  intakeFromSample,
} from './file-intake.js';
import { createZipBlob } from './zip-utils.js';
import { formatBytes, escapeHtml } from './report-renderer.js';

function getBaseStem(fileName) {
  const s = String(fileName || 'model');
  if (s.toLowerCase().endsWith('.gltf.json')) return s.slice(0, -10);
  const dot = s.lastIndexOf('.');
  return dot > 0 ? s.slice(0, dot) : s;
}

function triggerBlobDownload(blob, fileName) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

function matchSummary(s) {
  return `完全に同じ ${s.exact_sha256_count ?? 0} 件、空白だけ違う ${s.normalized_text_count ?? 0} 件、見つからない ${s.unknown_count ?? 0} 件`;
}

function setStatus(node, text, level = '') {
  if (!node) return;
  node.textContent = text;
  node.className = level ? `status-line ${level}` : 'status-line';
}

function extractStageReportFromWorkerResult(res) {
  if (res?.stageReportJson) {
    return {
      report: JSON.parse(res.stageReportJson),
      reportJson: res.stageReportJson,
    };
  }
  if (res?.pipelineReportJson) {
    try {
      const pipeRep = JSON.parse(res.pipelineReportJson);
      const st0 = Array.isArray(pipeRep?.stages) ? pipeRep.stages[0] : null;
      const embedded = st0?.stage_report || st0?.report || null;
      if (embedded && typeof embedded === 'object') {
        return {
          report: embedded,
          reportJson: JSON.stringify(embedded, null, 2) + '\n',
        };
      }
    } catch {
      // Fall through to missing-report handling
    }
  }
  return { report: null, reportJson: null };
}

function evaluateIndividualStageStatus(stageId, stageOptions, res, stageReport) {
  const rawStatus = String(res?.status || '').toLowerCase();
  const errReason =
    res?.stageError?.message ||
    res?.stageError?.reason ||
    'レポートを確認してください';

  // If the stage failed to execute or produced no report, always mark as failure.
  if (!stageReport) {
    return {
      failed: true,
      level: 'err',
      text: `${stageLabel(stageId)}に失敗しました。${errReason}`,
    };
  }

  if (stageId === 'lint') {
    const lintSummary = stageReport.summary || {};
    const errCount = Number(lintSummary.error || 0);
    const warnCount = Number(lintSummary.warning || 0);
    const failOnError = Boolean(stageOptions?.fail_on_error);

    if (failOnError && errCount > 0) {
      return {
        failed: true,
        level: 'err',
        text: `直す必要がある問題が見つかりました。${errReason}`,
      };
    }

    return {
      failed: false,
      level: errCount > 0 || warnCount > 0 ? 'warn' : 'ok',
      text: '診断しました。',
    };
  }

  if (stageId === 'verify') {
    if (rawStatus === 'failed') {
      return {
        failed: true,
        level: 'err',
        text: `検証に失敗しました。${errReason}`,
      };
    }
    const verifyOk = stageReport.summary?.ok !== false;
    return {
      failed: false,
      level: verifyOk ? 'ok' : 'warn',
      text: '検証しました。',
    };
  }

  const stageOk = rawStatus === 'ok' || rawStatus === 'succeeded';
  if (!stageOk) {
    return {
      failed: true,
      level: 'err',
      text: `${stageLabel(stageId)}に失敗しました。${errReason}`,
    };
  }

  return {
    failed: false,
    level: 'ok',
    text: `${stageLabel(stageId)}を実行しました。`,
  };
}

export function initPhase2Controller(ctx) {
  const tabs = Array.from(document.querySelectorAll('.ops-tab'));
  const panels = {
    pipeline: document.getElementById('panel-pipeline'),
    stage: document.getElementById('panel-stage'),
    lint: document.getElementById('panel-lint'),
    verify: document.getElementById('panel-verify'),
    batch: document.getElementById('panel-batch'),
    dict: document.getElementById('panel-dict'),
    motion: document.getElementById('panel-motion'),
    springbone: document.getElementById('panel-springbone'),
    display: document.getElementById('panel-display'),
    export: document.getElementById('panel-export'),
  };

  const el = {
    // Stage tab
    selectStage: document.getElementById('select-stage'),
    selectStageSource: document.getElementById('select-stage-source'),
    stageDesc: document.getElementById('stage-desc'),
    stageParamsForm: document.getElementById('stage-params-form'),
    stageCliPreview: document.getElementById('stage-cli-preview'),
    wrapStageAutoVerify: document.getElementById('wrap-stage-auto-verify'),
    chkStageAutoVerify: document.getElementById('chk-stage-auto-verify'),
    btnRunStage: document.getElementById('btn-run-stage'),
    btnJumpBatch: document.getElementById('btn-jump-batch'),
    btnDownloadStageZip: document.getElementById('btn-download-stage-zip'),
    stageStatus: document.getElementById('stage-status'),
    stageReportContainer: document.getElementById('stage-report-container'),

    // Lint tab
    btnRunLintCurrent: document.getElementById('btn-run-lint-current'),
    btnRunLintAfter: document.getElementById('btn-run-lint-after'),
    inputLintFile: document.getElementById('input-lint-file'),
    btnDownloadLintJson: document.getElementById('btn-download-lint-json'),
    lintStatus: document.getElementById('lint-status'),
    lintReportContainer: document.getElementById('lint-report-container'),

    // Verify tab
    verifyDropZone: document.getElementById('verify-drop-zone'),
    inputVerifyFile: document.getElementById('input-verify-file'),
    btnVerifyBefore: document.getElementById('btn-verify-before'),
    btnVerifyAfter: document.getElementById('btn-verify-after'),
    btnDownloadVerifyJson: document.getElementById('btn-download-verify-json'),
    verifyStatus: document.getElementById('verify-status'),
    verifyReportContainer: document.getElementById('verify-report-container'),

    // Batch tab
    batchDropZone: document.getElementById('batch-drop-zone'),
    inputBatchFiles: document.getElementById('input-batch-files'),
    inputBatchFolder: document.getElementById('input-batch-folder'),
    btnBatchAddSamples: document.getElementById('btn-batch-add-samples'),
    btnBatchAddBroken: document.getElementById('btn-batch-add-broken'),
    btnBatchClear: document.getElementById('btn-batch-clear'),
    batchQueueTitle: document.getElementById('batch-queue-title'),
    batchQueueList: document.getElementById('batch-queue-list'),
    selectBatchMode: document.getElementById('select-batch-mode'),
    batchPresetWrap: document.getElementById('batch-preset-wrap'),
    selectBatchPreset: document.getElementById('select-batch-preset'),
    batchStageWrap: document.getElementById('batch-stage-wrap'),
    selectBatchStage: document.getElementById('select-batch-stage'),
    batchShaderWrap: document.getElementById('batch-shader-wrap'),
    selectBatchShader: document.getElementById('select-batch-shader'),
    batchStageParams: document.getElementById('batch-stage-params'),
    chkBatchAutoVerify: document.getElementById('chk-batch-auto-verify'),
    btnRunBatch: document.getElementById('btn-run-batch'),
    btnDownloadBatchZip: document.getElementById('btn-download-batch-zip'),
    batchStatus: document.getElementById('batch-status'),
    batchReportContainer: document.getElementById('batch-report-container'),

    // Dict tab
    dictActiveLabel: document.getElementById('dict-active-label'),
    inputDictFile: document.getElementById('input-dict-file'),
    btnDictReset: document.getElementById('btn-dict-reset'),
    btnDictRematchCurrent: document.getElementById('btn-dict-rematch-current'),
    btnDictDemo3way: document.getElementById('btn-dict-demo-3way'),
    inputDictGateJson: document.getElementById('input-dict-gate-json'),
    dictStatus: document.getElementById('dict-status'),
    dictReportContainer: document.getElementById('dict-report-container'),
  };

  let lastStageResult = null;
  let lastLintResult = null;
  let lastVerifyResult = null;
  let lastBatchResult = null;
  let batchQueue = []; // Array<{ relativePath, name, bytes }>

  // ==========================================================================
  // Tabs
  // ==========================================================================
  function switchTab(tabId) {
    for (const btn of tabs) {
      const active = btn.dataset.tab === tabId;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
    }
    for (const [key, panelEl] of Object.entries(panels)) {
      if (!panelEl) continue;
      const active = key === tabId;
      panelEl.hidden = !active;
      panelEl.classList.toggle('active', active);
    }
    if (typeof ctx.onTabSwitched === 'function') ctx.onTabSwitched(tabId);
  }

  for (const btn of tabs) {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  }

  // ==========================================================================
  // Button Enablement Sync
  // ==========================================================================
  function refreshStates() {
    const busy = ctx.isBusy();
    const beforePkg = ctx.getActivePackage();
    const afterModel = ctx.getLastAfterModel();
    const hasBefore = Boolean(beforePkg && (beforePkg.kind === 'vrm' || beforePkg.kind === 'gltf-json'));
    const hasAfter = Boolean(afterModel && afterModel.bytes);

    const stageId = el.selectStage.value || 'lint';
    const stageDef = STAGE_DEF_MAP.get(stageId);
    const sourceSel = el.selectStageSource.value;
    const hasStageSource = sourceSel === 'after' ? hasAfter : hasBefore;

    if (stageDef?.isBatchRedirect) {
      el.btnRunStage.hidden = true;
      el.btnJumpBatch.hidden = false;
      el.wrapStageAutoVerify.hidden = true;
    } else {
      el.btnRunStage.hidden = false;
      el.btnJumpBatch.hidden = true;
      el.btnRunStage.disabled = busy || !hasStageSource;
      el.wrapStageAutoVerify.hidden = !stageDef?.mutating;
    }

    el.btnDownloadStageZip.disabled = !lastStageResult;

    el.btnRunLintCurrent.disabled = busy || !hasBefore;
    el.btnRunLintAfter.disabled = busy || !hasAfter;
    el.btnDownloadLintJson.disabled = !lastLintResult;

    el.btnVerifyBefore.disabled = busy || !hasBefore;
    el.btnVerifyAfter.disabled = busy || !hasAfter;
    el.btnDownloadVerifyJson.disabled = !lastVerifyResult;

    el.btnRunBatch.disabled = busy || batchQueue.length === 0;
    el.btnDownloadBatchZip.disabled = !lastBatchResult;

    const lastGate = ctx.getLastPmxGate();
    el.btnDictRematchCurrent.disabled = busy || !lastGate;
    el.btnDictDemo3way.disabled = busy;
  }

  // ==========================================================================
  // Individual Stage Tab (All 13 CLI Subcommands)
  // ==========================================================================
  function populateStageSelectors() {
    el.selectStage.innerHTML = '';
    for (const def of STAGE_DEFINITIONS) {
      const opt = document.createElement('option');
      opt.value = def.id;
      opt.textContent = stageLabel(def.id);
      el.selectStage.appendChild(opt);
    }
    el.selectStage.value = 'lint';

    el.selectBatchStage.innerHTML = '';
    for (const def of STAGE_DEFINITIONS) {
      if (!def.batchable) continue;
      const opt = document.createElement('option');
      opt.value = def.id;
      opt.textContent = stageLabel(def.id);
      el.selectBatchStage.appendChild(opt);
    }
    el.selectBatchStage.value = 'lint';

    updateStageFormUI();
    updateBatchModeUI();
  }

  function populateBatchPresets(presetsConfig) {
    const presets = presetsConfig?.presets || {};
    el.selectBatchPreset.innerHTML = '';
    for (const name of Object.keys(presets)) {
      const opt = document.createElement('option');
      opt.value = name;
      opt.textContent = presetLabel(name);
      el.selectBatchPreset.appendChild(opt);
    }
    if (presets.default) {
      el.selectBatchPreset.value = 'default';
    }
  }

  function updateStageCliPreview() {
    const stageId = el.selectStage.value || 'lint';
    const srcName =
      el.selectStageSource.value === 'after'
        ? ctx.getLastAfterModel()?.name || 'after_model.vrm'
        : ctx.getActivePackage()?.name || 'model.vrm';
    try {
      const opts = collectStageOptions(el.stageParamsForm, stageId);
      el.stageCliPreview.textContent = formatCliPreview(stageId, opts, srcName);
    } catch (err) {
      el.stageCliPreview.textContent = err instanceof Error ? err.message : String(err);
    }
  }

  function updateStageFormUI() {
    const stageId = el.selectStage.value || 'lint';
    const def = STAGE_DEF_MAP.get(stageId);
    el.stageDesc.textContent = def
      ? def.description
      : '';
    renderStageParamsForm(el.stageParamsForm, stageId, 'sp');
    updateStageCliPreview();
    refreshStates();
  }

  async function runSelectedStage() {
    const stageId = el.selectStage.value || 'lint';
    const def = STAGE_DEF_MAP.get(stageId);
    if (!def || def.isBatchRedirect) {
      switchTab('batch');
      return;
    }
    if (ctx.isBusy()) return;

    const useAfter = el.selectStageSource.value === 'after';
    const targetInput = useAfter
      ? ctx.getLastAfterModel()
      : (() => {
          const pkg = ctx.getActivePackage();
          return pkg ? { name: pkg.name, bytes: pkg.primaryFile.bytes, kind: pkg.kind } : null;
        })();

    if (!targetInput || !targetInput.bytes) {
      setStatus(el.stageStatus, '先にモデルを開いてください。', 'err');
      return;
    }

    let stageOptions;
    try {
      stageOptions = collectStageOptions(el.stageParamsForm, stageId);
    } catch (err) {
      setStatus(el.stageStatus, `設定を直してください。${err instanceof Error ? err.message : String(err)}`, 'err');
      return;
    }

    const cliPreview = formatCliPreview(stageId, stageOptions, targetInput.name);
    const runAutoVerify = Boolean(def.mutating && el.chkStageAutoVerify.checked);

    ctx.setBusy(true);
    refreshStates();
    setStatus(
      el.stageStatus,
      `${stageLabel(stageId)}を実行しています`,
      'busy'
    );

    try {
      const res = await ctx.callWorker('run-stage', {
        stageName: stageId,
        stageOptions,
        inputName: targetInput.name,
        inputBytes: targetInput.bytes,
        runAutoVerify,
      });

      const { report: stageReport, reportJson: stageReportJson } =
        extractStageReportFromWorkerResult(res);
      const verifyReport = res.verifyReportJson ? JSON.parse(res.verifyReportJson) : null;

      lastStageResult = {
        ...res,
        stageReportJson,
        stageReport,
        verifyReport,
        cliPreview,
      };

      renderIndividualStageReport(el.stageReportContainer, lastStageResult);

      // Sync dedicated Lint / Verify tabs when those stages are run here
      if (stageId === 'lint' && stageReport) {
        lastLintResult = {
          inputName: targetInput.name,
          report: stageReport,
          reportJson: stageReportJson,
          reportText: res.stageReportText,
          execMs: res.execMs,
          glbUnknownChunks: res.glbUnknownChunks,
        };
        renderLintDiagnosticPanel(el.lintReportContainer, stageReport, {
          inputName: targetInput.name,
          execMs: res.execMs,
          textReport: res.stageReportText,
          glbUnknownChunks: res.glbUnknownChunks,
        });
        setStatus(el.lintStatus, '');
      } else if (stageId === 'verify' && stageReport) {
        lastVerifyResult = {
          inputName: targetInput.name,
          report: stageReport,
          reportJson: stageReportJson,
          reportText: res.stageReportText,
          execMs: res.execMs,
          glbUnknownChunks: res.glbUnknownChunks,
        };
        renderStandaloneVerifyReport(el.verifyReportContainer, stageReport, {
          inputName: targetInput.name,
          execMs: res.execMs,
          textReport: res.stageReportText,
          glbUnknownChunks: res.glbUnknownChunks,
        });
        setStatus(el.verifyStatus, '');
      }

      // Preview mutated output on the Right Pane (After)
      if (res.outputProduced && res.outputBytes) {
        const outName = `${getBaseStem(targetInput.name)}_${stageId}${res.outputExt}`;
        const isBinary = res.outputExt === '.vrm' || res.outputExt === '.glb';
        await ctx.setLastAfterModel({
          name: outName,
          ext: res.outputExt,
          bytes: res.outputBytes,
          kind: isBinary ? 'vrm' : 'gltf-json',
          label: `個別段 ${stageId}`,
        });
      }

      const stageStatus = evaluateIndividualStageStatus(
        stageId,
        stageOptions,
        res,
        stageReport
      );
      setStatus(el.stageStatus, stageStatus.text, stageStatus.level);
    } catch (err) {
      setStatus(
        el.stageStatus,
        `実行できませんでした。${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    } finally {
      ctx.setBusy(false);
      refreshStates();
    }
  }

  function downloadStageZip() {
    if (!lastStageResult) return;
    const stem = getBaseStem(lastStageResult.inputName);
    const st = lastStageResult.stageName;
    const files = [];

    if (lastStageResult.outputProduced && lastStageResult.outputBytes) {
      files.push({
        name: `${stem}_${st}${lastStageResult.outputExt}`,
        data: lastStageResult.outputBytes,
      });
    }
    if (lastStageResult.stageReportJson) {
      files.push({ name: `${st}_report.json`, data: lastStageResult.stageReportJson });
    }
    if (lastStageResult.stageReportText) {
      files.push({ name: `${st}_report.txt`, data: lastStageResult.stageReportText });
    }
    if (lastStageResult.verifyReportJson) {
      files.push({ name: 'verify_report.json', data: lastStageResult.verifyReportJson });
      files.push({ name: 'verify_report.txt', data: lastStageResult.verifyReportText || '' });
    }

    if (typeof ctx.getOverridesJsonForZip === 'function' && (st === 'springbone' || ctx.hasAnyOverrides?.())) {
      const ovJson = ctx.getOverridesJsonForZip();
      if (ovJson) {
        files.push({ name: 'himorogi_overrides.json', data: ovJson });
      }
    }
    const blob = createZipBlob(files);
    triggerBlobDownload(blob, `${stem}_${st}_himorogi.zip`);
  }
  // ==========================================================================
  // Lint 21-Item Diagnostic Tab
  // ==========================================================================
  async function runStandaloneLint(inputName, inputBytes) {
    if (ctx.isBusy()) return;
    ctx.setBusy(true);
    refreshStates();
    setStatus(el.lintStatus, '診断しています', 'busy');

    try {
      const res = await ctx.callWorker('run-stage', {
        stageName: 'lint',
        stageOptions: { fail_on_error: false },
        inputName,
        inputBytes,
        runAutoVerify: false,
      });

      const { report, reportJson } = extractStageReportFromWorkerResult(res);
      if (!report) {
        throw new Error(res.stageError?.message || res.stageError?.reason || '結果を取り出せませんでした。');
      }

      lastLintResult = {
        inputName,
        report,
        reportJson,
        reportText: res.stageReportText,
        execMs: res.execMs,
        glbUnknownChunks: res.glbUnknownChunks,
      };

      renderLintDiagnosticPanel(el.lintReportContainer, report, {
        inputName,
        execMs: res.execMs,
        textReport: res.stageReportText,
        glbUnknownChunks: res.glbUnknownChunks,
      });

      setStatus(el.lintStatus, '');
    } catch (err) {
      setStatus(el.lintStatus, `診断できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      ctx.setBusy(false);
      refreshStates();
    }
  }

  function downloadLintZip() {
    if (!lastLintResult) return;
    const stem = getBaseStem(lastLintResult.inputName);
    const blob = createZipBlob([
      { name: `${stem}_lint_report.json`, data: lastLintResult.reportJson },
      { name: `${stem}_lint_report.txt`, data: lastLintResult.reportText || '' },
    ]);
    triggerBlobDownload(blob, `${stem}_lint_report.zip`);
  }

  // ==========================================================================
  // Verify Standalone Tab
  // ==========================================================================
  async function runStandaloneVerify(inputName, inputBytes) {
    if (ctx.isBusy()) return;
    ctx.setBusy(true);
    refreshStates();
    setStatus(el.verifyStatus, '検証しています', 'busy');

    try {
      const res = await ctx.callWorker('run-stage', {
        stageName: 'verify',
        stageOptions: { fail_on_issue: false },
        inputName,
        inputBytes,
        runAutoVerify: false,
      });

      const { report, reportJson } = extractStageReportFromWorkerResult(res);
      if (!report) {
        throw new Error(res.stageError?.message || res.stageError?.reason || '結果を取り出せませんでした。');
      }

      lastVerifyResult = {
        inputName,
        report,
        reportJson,
        reportText: res.stageReportText,
        execMs: res.execMs,
        glbUnknownChunks: res.glbUnknownChunks,
      };

      renderStandaloneVerifyReport(el.verifyReportContainer, report, {
        inputName,
        execMs: res.execMs,
        textReport: res.stageReportText,
        glbUnknownChunks: res.glbUnknownChunks,
      });

      setStatus(el.verifyStatus, '');
    } catch (err) {
      setStatus(el.verifyStatus, `検証できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      ctx.setBusy(false);
      refreshStates();
    }
  }

  function downloadVerifyZip() {
    if (!lastVerifyResult) return;
    const stem = getBaseStem(lastVerifyResult.inputName);
    const blob = createZipBlob([
      { name: `${stem}_verify_report.json`, data: lastVerifyResult.reportJson },
      { name: `${stem}_verify_report.txt`, data: lastVerifyResult.reportText || '' },
    ]);
    triggerBlobDownload(blob, `${stem}_verify_report.zip`);
  }

  // ==========================================================================
  // Batch Execution Tab
  // ==========================================================================
  function renderBatchQueue() {
    el.batchQueueTitle.textContent = `${batchQueue.length} 件`;
    document.getElementById('batch-queue-box').hidden = batchQueue.length === 0;
    if (batchQueue.length === 0) {
      el.batchQueueList.innerHTML = '';
      refreshStates();
      return;
    }

    el.batchQueueList.innerHTML = batchQueue
      .map(
        (f, idx) => `
          <div class="queue-row">
            <span class="name">${escapeHtml(f.relativePath)}</span>
            <span class="muted">${formatBytes(f.bytes.byteLength)}</span>
            <button type="button" class="btn-remove-batch-item quiet" data-idx="${idx}" aria-label="${escapeHtml(f.relativePath)} を外す">外す</button>
          </div>
        `
      )
      .join('');

    for (const btn of el.batchQueueList.querySelectorAll('.btn-remove-batch-item')) {
      btn.addEventListener('click', () => {
        const idx = parseInt(btn.dataset.idx, 10);
        if (Number.isFinite(idx) && idx >= 0 && idx < batchQueue.length) {
          batchQueue.splice(idx, 1);
          renderBatchQueue();
        }
      });
    }
    refreshStates();
  }

  function appendToBatchQueue(entries, skippedCount = 0) {
    const byRel = new Map(batchQueue.map((f) => [f.relativePath, f]));
    for (const ent of entries) {
      byRel.set(ent.relativePath, ent);
    }
    batchQueue = Array.from(byRel.values()).sort((a, b) =>
      a.relativePath.localeCompare(b.relativePath)
    );
    renderBatchQueue();
    const skipNote = skippedCount > 0 ? `対応していない ${skippedCount} 件は入れていません。` : '';
    setStatus(
      el.batchStatus,
      entries.length > 0 ? skipNote : `追加できるモデルがありませんでした。${skipNote}`,
      entries.length > 0 ? '' : 'warn'
    );
  }

  function updateBatchModeUI() {
    const mode = el.selectBatchMode.value || 'pipeline';
    el.batchPresetWrap.hidden = mode !== 'pipeline';
    el.batchStageWrap.hidden = mode !== 'stage';
    el.batchShaderWrap.hidden = mode !== 'convert-batch-json';

    if (mode === 'stage') {
      const stageId = el.selectBatchStage.value || 'lint';
      renderStageParamsForm(el.batchStageParams, stageId, 'bp');
      el.batchStageParams.hidden = el.batchStageParams.innerHTML.trim() === '';
    } else {
      el.batchStageParams.innerHTML = '';
      el.batchStageParams.hidden = true;
    }
  }

  async function runBatch() {
    if (ctx.isBusy() || batchQueue.length === 0) return;

    const batchMode = el.selectBatchMode.value || 'pipeline';
    const presetName = el.selectBatchPreset.value || 'default';
    const stageName = el.selectBatchStage.value || 'lint';
    const sourceShader = el.selectBatchShader.value || 'lilToon';
    const runAutoVerify = Boolean(el.chkBatchAutoVerify.checked);

    let stageOptions = {};
    if (batchMode === 'stage') {
      try {
        stageOptions = collectStageOptions(el.batchStageParams, stageName);
      } catch (err) {
        setStatus(el.batchStatus, `設定を直してください。${err instanceof Error ? err.message : String(err)}`, 'err');
        return;
      }
    }

    ctx.setBusy(true);
    lastBatchResult = null;
    refreshStates();
    setStatus(
      el.batchStatus,
      `変換しています（0 / ${batchQueue.length}）`,
      'busy'
    );

    try {
      const filesPayload = batchQueue.map((f) => ({
        relativePath: f.relativePath,
        name: f.name,
        bytes: f.bytes,
      }));

      const res = await ctx.callWorker(
        'run-batch',
        {
          batchMode,
          presetName,
          stageName,
          stageOptions,
          sourceShader,
          runAutoVerify,
          files: filesPayload,
        },
        [],
        (prog) => {
          setStatus(
            el.batchStatus,
            `変換しています（${prog.index} / ${prog.total}）${prog.currentFile}`,
            'busy'
          );
        }
      );

      lastBatchResult = res;
      renderBatchAggregateReport(el.batchReportContainer, res, async (outObj) => {
        if (!outObj || !outObj.outputBytes) return;
        await ctx.setLastAfterModel({
          name: outObj.outputRelativePath || outObj.relativePath,
          ext: outObj.outputExt,
          bytes: outObj.outputBytes,
          kind: 'vrm',
          label: `Batch 出力 (${outObj.relativePath})`,
        });
        setStatus(
          el.batchStatus,
          `${outObj.outputRelativePath} を「変換後」に表示しました。`,
          'ok'
        );
      });

      setStatus(el.batchStatus, '');
    } catch (err) {
      setStatus(el.batchStatus, `まとめて変換できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      ctx.setBusy(false);
      refreshStates();
    }
  }

  function downloadBatchZip() {
    if (!lastBatchResult) return;
    const entries = [
      { name: 'batch_report.json', data: lastBatchResult.batchReportJson },
      { name: 'batch_report.txt', data: lastBatchResult.batchReportText || '' },
    ];

    for (const out of lastBatchResult.outputs || []) {
      if (out.outputBytes && out.outputRelativePath) {
        entries.push({
          name: `outputs/${out.outputRelativePath}`,
          data: out.outputBytes,
        });
      }
      if (out.reportJson && out.reportRelativePath) {
        entries.push({
          name: `reports/${out.reportRelativePath}`,
          data: out.reportJson,
        });
      }
      if (out.verifyReportJson && out.relativePath) {
        entries.push({
          name: `reports/${out.relativePath}.verify_report.json`,
          data: out.verifyReportJson,
        });
      }
    }

    const modeSlug = String(lastBatchResult.aggregateReport?.mode || 'batch').replace(/[^a-z0-9_-]+/gi, '_');
    const blob = createZipBlob(entries);
    triggerBlobDownload(blob, `himorogi_batch_${modeSlug}.zip`);
  }

  // ==========================================================================
  // PMX Terms Dictionary Link Tab
  // ==========================================================================
  function renderDictPanel(dictLinkResult, meta = {}) {
    if (!dictLinkResult) {
      el.dictReportContainer.innerHTML =
'';
      return;
    }
    el.dictReportContainer.innerHTML = renderDictLinkSectionHtml(dictLinkResult, meta);
  }

  async function runDictRematchOnCurrentGate() {
    const lastGate = ctx.getLastPmxGate();
    if (!lastGate || ctx.isBusy()) return;

    const customDict = ctx.getCustomDictionary();
    ctx.setBusy(true);
    refreshStates();
    setStatus(el.dictStatus, '照合しています', 'busy');

    try {
      const res = await ctx.callWorker('pmx-terms-dict-link', {
        gateResult: lastGate.gateResult,
        dictionaryText: customDict.text,
        dictionaryName: customDict.name,
      });

      const meta = {
        dictionaryLabel: res.dictionaryLabel,
        execMs: res.execMs,
        totalMs: res.totalMs,
        cachedBoot: res.cachedBoot,
      };
      renderDictPanel(res.dictLinkResult, meta);
      ctx.updateGateDictDisplay(res.dictLinkResult, meta);

      const s = res.dictLinkResult.summary || {};
      setStatus(
        el.dictStatus,
        matchSummary(s),
        res.dictLinkResult.status === 'ok' ? 'ok' : 'err'
      );
    } catch (err) {
      setStatus(el.dictStatus, `照合できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      ctx.setBusy(false);
      refreshStates();
    }
  }

  async function runDictDemo3Way() {
    if (ctx.isBusy()) return;
    const customDict = ctx.getCustomDictionary();
    ctx.setBusy(true);
    refreshStates();
    setStatus(el.dictStatus, '照合しています', 'busy');

    try {
      const res = await ctx.callWorker('pmx-terms-dict-link-demo', {
        dictionaryText: customDict.text,
        dictionaryName: customDict.name,
      });

      const meta = {
        dictionaryLabel: res.dictionaryLabel,
        isDemo: true,
        execMs: res.execMs,
      };
      renderDictPanel(res.dictLinkResult, meta);

      const s = res.dictLinkResult.summary || {};
      setStatus(
        el.dictStatus,
        matchSummary(s),
        res.dictLinkResult.status === 'ok' ? 'ok' : 'err'
      );
    } catch (err) {
      setStatus(el.dictStatus, `照合できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      ctx.setBusy(false);
      refreshStates();
    }
  }

  // ==========================================================================
  // Event Wiring
  // ==========================================================================
  el.selectStage.addEventListener('change', updateStageFormUI);
  el.selectStageSource.addEventListener('change', () => {
    updateStageCliPreview();
    refreshStates();
  });
  el.stageParamsForm.addEventListener('input', updateStageCliPreview);
  el.stageParamsForm.addEventListener('change', updateStageCliPreview);
  el.btnRunStage.addEventListener('click', runSelectedStage);
  el.btnJumpBatch.addEventListener('click', () => switchTab('batch'));
  el.btnDownloadStageZip.addEventListener('click', downloadStageZip);

  // Lint tab events
  el.btnRunLintCurrent.addEventListener('click', () => {
    const pkg = ctx.getActivePackage();
    if (pkg) runStandaloneLint(pkg.name, pkg.primaryFile.bytes);
  });
  el.btnRunLintAfter.addEventListener('click', () => {
    const after = ctx.getLastAfterModel();
    if (after) runStandaloneLint(after.name, after.bytes);
  });
  el.inputLintFile.addEventListener('change', async () => {
    const file = el.inputLintFile.files?.[0];
    el.inputLintFile.value = '';
    if (!file) return;
    const bytes = new Uint8Array(await file.arrayBuffer());
    await runStandaloneLint(file.name, bytes);
  });
  el.btnDownloadLintJson.addEventListener('click', downloadLintZip);

  // Verify tab events (stopPropagation prevents hijacking by global window drop handler)
  el.btnVerifyBefore.addEventListener('click', () => {
    const pkg = ctx.getActivePackage();
    if (pkg) runStandaloneVerify(pkg.name, pkg.primaryFile.bytes);
  });
  el.btnVerifyAfter.addEventListener('click', () => {
    const after = ctx.getLastAfterModel();
    if (after) runStandaloneVerify(after.name, after.bytes);
  });
  el.inputVerifyFile.addEventListener('change', async () => {
    const file = el.inputVerifyFile.files?.[0];
    el.inputVerifyFile.value = '';
    if (!file) return;
    const bytes = new Uint8Array(await file.arrayBuffer());
    await runStandaloneVerify(file.name, bytes);
  });
  el.btnDownloadVerifyJson.addEventListener('click', downloadVerifyZip);

  const wireMiniDropZone = (zoneEl, onDropEvent) => {
    if (!zoneEl) return;
    zoneEl.addEventListener('dragenter', (e) => {
      e.preventDefault();
      e.stopPropagation();
      zoneEl.classList.add('drag-over');
      ctx.hideGlobalDropOverlay();
    });
    zoneEl.addEventListener('dragover', (e) => {
      e.preventDefault();
      e.stopPropagation();
      zoneEl.classList.add('drag-over');
      ctx.hideGlobalDropOverlay();
    });
    zoneEl.addEventListener('dragleave', (e) => {
      e.preventDefault();
      e.stopPropagation();
      zoneEl.classList.remove('drag-over');
    });
    zoneEl.addEventListener('drop', async (e) => {
      e.preventDefault();
      e.stopPropagation();
      zoneEl.classList.remove('drag-over');
      ctx.hideGlobalDropOverlay();
      await onDropEvent(e);
    });
  };

  wireMiniDropZone(el.verifyDropZone, async (e) => {
    const file = e.dataTransfer?.files?.[0];
    if (!file) return;
    const bytes = new Uint8Array(await file.arrayBuffer());
    await runStandaloneVerify(file.name, bytes);
  });

  // Batch tab events
  wireMiniDropZone(el.batchDropZone, async (e) => {
    try {
      const { files, skipped } = await intakeBatchFilesFromDataTransfer(e.dataTransfer, (m) =>
        setStatus(el.batchStatus, m, 'busy')
      );
      appendToBatchQueue(files, skipped.length);
    } catch (err) {
      setStatus(el.batchStatus, `追加できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  });

  el.inputBatchFiles.addEventListener('change', async () => {
    if (!el.inputBatchFiles.files || el.inputBatchFiles.files.length === 0) return;
    try {
      const { files, skipped } = await intakeBatchFilesFromFileList(el.inputBatchFiles.files, (m) =>
        setStatus(el.batchStatus, m, 'busy')
      );
      appendToBatchQueue(files, skipped.length);
    } catch (err) {
      setStatus(el.batchStatus, `追加できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      el.inputBatchFiles.value = '';
    }
  });

  el.inputBatchFolder.addEventListener('change', async () => {
    if (!el.inputBatchFolder.files || el.inputBatchFolder.files.length === 0) return;
    try {
      const { files, skipped } = await intakeBatchFilesFromFileList(el.inputBatchFolder.files, (m) =>
        setStatus(el.batchStatus, m, 'busy')
      );
      appendToBatchQueue(files, skipped.length);
    } catch (err) {
      setStatus(el.batchStatus, `フォルダを追加できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      el.inputBatchFolder.value = '';
    }
  });

  el.btnBatchAddSamples.addEventListener('click', async () => {
    setStatus(el.batchStatus, 'サンプルを取得しています', 'busy');
    try {
      const added = [];
      for (const sid of ['vrm1', 'vrm0', 'gltf_sample']) {
        const pkg = await intakeFromSample(sid);
        added.push({
          relativePath: pkg.name,
          name: pkg.name,
          bytes: pkg.primaryFile.bytes,
        });
      }
      appendToBatchQueue(added, 0);
    } catch (err) {
      setStatus(el.batchStatus, `サンプルを取得できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  });

  el.btnBatchAddBroken.addEventListener('click', () => {
    const brokenBytes = new TextEncoder().encode('{ "asset": { "version": "2.0" }, BROKEN_JSON_FOR_BATCH_TEST ');
    appendToBatchQueue([
      {
        relativePath: 'broken_test_invalid.gltf.json',
        name: 'broken_test_invalid.gltf.json',
        bytes: brokenBytes,
      },
    ]);
  });

  el.btnBatchClear.addEventListener('click', () => {
    batchQueue = [];
    renderBatchQueue();
    setStatus(el.batchStatus, '');
  });

  el.selectBatchMode.addEventListener('change', updateBatchModeUI);
  el.selectBatchStage.addEventListener('change', updateBatchModeUI);
  el.btnRunBatch.addEventListener('click', runBatch);
  el.btnDownloadBatchZip.addEventListener('click', downloadBatchZip);

  // Dict tab events
  el.inputDictFile.addEventListener('change', async () => {
    const file = el.inputDictFile.files?.[0];
    el.inputDictFile.value = '';
    if (!file) return;
    try {
      const text = await file.text();
      ctx.setCustomDictionary(text, file.name);
      el.dictActiveLabel.textContent = file.name;
      setStatus(el.dictStatus, `${file.name} を読み込みました。`, 'ok');
      if (ctx.getLastPmxGate()) {
        await runDictRematchOnCurrentGate();
      }
    } catch (err) {
      setStatus(el.dictStatus, `辞書を読み込めませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  });

  el.btnDictReset.addEventListener('click', async () => {
    ctx.setCustomDictionary(null, null);
    el.dictActiveLabel.textContent = '付属のサンプル辞書';
    setStatus(el.dictStatus, '付属の辞書に戻しました。', 'ok');
    if (ctx.getLastPmxGate()) {
      await runDictRematchOnCurrentGate();
    }
  });

  el.btnDictRematchCurrent.addEventListener('click', runDictRematchOnCurrentGate);
  el.btnDictDemo3way.addEventListener('click', runDictDemo3Way);

  el.inputDictGateJson.addEventListener('change', async () => {
    const file = el.inputDictGateJson.files?.[0];
    el.inputDictGateJson.value = '';
    if (!file || ctx.isBusy()) return;
    const customDict = ctx.getCustomDictionary();
    ctx.setBusy(true);
    refreshStates();
    setStatus(el.dictStatus, '照合しています', 'busy');
    try {
      const gateText = await file.text();
      const res = await ctx.callWorker('pmx-terms-dict-link', {
        gateResultJson: gateText,
        dictionaryText: customDict.text,
        dictionaryName: customDict.name,
      });
      renderDictPanel(res.dictLinkResult, {
        dictionaryLabel: res.dictionaryLabel,
        execMs: res.execMs,
      });
      const s = res.dictLinkResult.summary || {};
      setStatus(
        el.dictStatus,
        matchSummary(s),
        res.dictLinkResult.status === 'ok' ? 'ok' : 'err'
      );
    } catch (err) {
      setStatus(el.dictStatus, `照合できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      ctx.setBusy(false);
      refreshStates();
    }
  });

  // Initial render
  populateStageSelectors();
  renderBatchQueue();
  renderIndividualStageReport(el.stageReportContainer, null);
  renderLintDiagnosticPanel(el.lintReportContainer, null);
  renderStandaloneVerifyReport(el.verifyReportContainer, null);
  renderBatchAggregateReport(el.batchReportContainer, null);
  renderDictPanel(null);

  return {
    switchTab,
    refreshStates,
    populateBatchPresets,
    onPmxGateEvaluated(dictLinkResult, meta) {
      renderDictPanel(dictLinkResult, meta);
      const s = dictLinkResult?.summary || {};
      if (dictLinkResult) {
        setStatus(
          el.dictStatus,
          matchSummary(s),
          dictLinkResult.status === 'ok' ? 'ok' : 'err'
        );
      }
      refreshStates();
    },
    onBeforeModelChanged() {
      lastLintResult = null;
      lastVerifyResult = null;
      renderLintDiagnosticPanel(el.lintReportContainer, null);
      renderStandaloneVerifyReport(el.verifyReportContainer, null);
      setStatus(el.lintStatus, '');
      setStatus(el.verifyStatus, '');
      updateStageCliPreview();
      refreshStates();
    },
    onAfterModelChanged() {
      updateStageCliPreview();
      refreshStates();
    },
    getLastLintResult() {
      return lastLintResult;
    },
    getLastBatchResult() {
      return lastBatchResult;
    },
    onPipelineLintReport(lintReport, meta = {}) {
      if (!lintReport) return;
      lastLintResult = {
        inputName: meta.inputName || 'model',
        report: lintReport,
        reportJson: JSON.stringify(lintReport, null, 2) + '\n',
        reportText: meta.textReport || '',
        execMs: meta.execMs ?? null,
        glbUnknownChunks: lintReport.glb_unknown_chunks || meta.glbUnknownChunks || [],
      };
      renderLintDiagnosticPanel(el.lintReportContainer, lintReport, meta);
      setStatus(el.lintStatus, '');
      refreshStates();
    },
  };
}