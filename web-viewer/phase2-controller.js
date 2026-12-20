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
      text: `個別段 [${stageId}] 失敗: ${errReason}`,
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
        text: `個別段 [lint] 失敗 (--fail-on-error): ${errReason}`,
      };
    }

    return {
      failed: false,
      level: errCount > 0 || warnCount > 0 ? 'warn' : 'ok',
      text: `個別段 [lint] 完了 (${res.execMs}ms): ${res.headline || '診断完了'}`,
    };
  }

  if (stageId === 'verify') {
    if (rawStatus === 'failed') {
      return {
        failed: true,
        level: 'err',
        text: `個別段 [verify] 失敗: ${errReason}`,
      };
    }
    const verifyOk = stageReport.summary?.ok !== false;
    return {
      failed: false,
      level: verifyOk ? 'ok' : 'warn',
      text: `個別段 [verify] 完了 (${res.execMs}ms): ${res.headline || (verifyOk ? 'OK' : 'ISSUE')}`,
    };
  }

  const stageOk = rawStatus === 'ok' || rawStatus === 'succeeded';
  if (!stageOk) {
    return {
      failed: true,
      level: 'err',
      text: `個別段 [${stageId}] 失敗: ${errReason}`,
    };
  }

  return {
    failed: false,
    level: 'ok',
    text: `個別段 [${stageId}] 完了 (${res.execMs}ms): ${res.headline || '成功'}`,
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
    if (typeof ctx.onTabSwitched === 'function') ctx.onTabSwitched(tabKey);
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
      opt.textContent = def.label;
      el.selectStage.appendChild(opt);
    }
    el.selectStage.value = 'lint';

    el.selectBatchStage.innerHTML = '';
    for (const def of STAGE_DEFINITIONS) {
      if (!def.batchable) continue;
      const opt = document.createElement('option');
      opt.value = def.id;
      opt.textContent = def.label;
      el.selectBatchStage.appendChild(opt);
    }
    el.selectBatchStage.value = 'lint';

    updateStageFormUI();
    updateBatchModeUI();
  }

  function populateBatchPresets(presetsConfig) {
    const presets = presetsConfig?.presets || {};
    el.selectBatchPreset.innerHTML = '';
    for (const [name, def] of Object.entries(presets)) {
      const opt = document.createElement('option');
      opt.value = name;
      opt.textContent = `${name} (${(def.stages || []).length}段)`;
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
      el.stageCliPreview.textContent = `CLI 相当: ${formatCliPreview(stageId, opts, srcName)}`;
    } catch (err) {
      el.stageCliPreview.textContent = `パラメータ確認: ${err instanceof Error ? err.message : String(err)}`;
    }
  }

  function updateStageFormUI() {
    const stageId = el.selectStage.value || 'lint';
    const def = STAGE_DEF_MAP.get(stageId);
    el.stageDesc.textContent = def
      ? `${def.description} [コア: ${def.cliModule}]`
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
      setStatus(el.stageStatus, '入力モデルが読み込まれていません。', 'err');
      return;
    }

    let stageOptions;
    try {
      stageOptions = collectStageOptions(el.stageParamsForm, stageId);
    } catch (err) {
      setStatus(el.stageStatus, `パラメータエラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
      return;
    }

    const cliPreview = formatCliPreview(stageId, stageOptions, targetInput.name);
    const runAutoVerify = Boolean(def.mutating && el.chkStageAutoVerify.checked);

    ctx.setBusy(true);
    refreshStates();
    setStatus(
      el.stageStatus,
      `Worker で個別段 [${stageId}] を実行中 (${targetInput.name})... 3D 描画は継続します`,
      'warn'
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
        setStatus(
          el.lintStatus,
          `Lint 完了 (${targetInput.name}): 全 ${stageReport.summary?.total_checks ?? 21} 項目 (error=${stageReport.summary?.error ?? 0}, warning=${stageReport.summary?.warning ?? 0}, info=${stageReport.summary?.info ?? 0}, ok=${stageReport.summary?.ok ?? 0})`,
          stageReport.summary?.error > 0 ? 'err' : stageReport.summary?.warning > 0 ? 'warn' : 'ok'
        );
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
        setStatus(
          el.verifyStatus,
          `Verify 完了 (${targetInput.name}): ${stageReport.summary?.ok ? 'OK' : `ISSUE (破損参照 ${stageReport.summary?.total_broken_refs ?? 0}件)`}`,
          stageReport.summary?.ok ? 'ok' : 'err'
        );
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
        `個別段 [${stageId}] 実行エラー: ${err instanceof Error ? err.message : String(err)}`,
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
    setStatus(el.lintStatus, `Worker で Lint (21項目) を実行中 (${inputName})... 3D 描画は継続します`, 'warn');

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
        throw new Error(res.stageError?.message || res.stageError?.reason || 'Lint レポートが取得できませんでした');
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

      const s = report.summary || {};
      setStatus(
        el.lintStatus,
        `Lint 診断完了 (${inputName}, ${res.execMs}ms): 全 ${s.total_checks ?? 21} 項目 — error=${s.error ?? 0}, warning=${s.warning ?? 0}, info=${s.info ?? 0}, ok=${s.ok ?? 0}`,
        s.error > 0 ? 'err' : s.warning > 0 ? 'warn' : 'ok'
      );
    } catch (err) {
      setStatus(el.lintStatus, `Lint 実行エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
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
    setStatus(el.verifyStatus, `Worker で Verify 単独検証を実行中 (${inputName})... 3D 描画は継続します`, 'warn');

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
        throw new Error(res.stageError?.message || res.stageError?.reason || 'Verify レポートが取得できませんでした');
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

      const s = report.summary || {};
      setStatus(
        el.verifyStatus,
        s.ok
          ? `Verify 完了 (${inputName}, ${res.execMs}ms): OK — 全 ${s.total_checks} チェック通過 / 参照 ${s.total_refs_checked} 件 / 破損参照 0 件`
          : `Verify 完了 (${inputName}, ${res.execMs}ms): ISSUE — ${s.issue_checks} チェックで破損参照 ${s.total_broken_refs} 件を検出`,
        s.ok ? 'ok' : 'err'
      );
    } catch (err) {
      setStatus(el.verifyStatus, `Verify 実行エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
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
    el.batchQueueTitle.textContent = `バッチ対象ファイル: ${batchQueue.length} 件`;
    if (batchQueue.length === 0) {
      el.batchQueueList.innerHTML =
        '<span class="small muted-txt">まだファイルがありません。複数ファイル / フォルダ / ZIP をドロップするか「サンプル 3 件を追加」を押してください。</span>';
      refreshStates();
      return;
    }

    el.batchQueueList.innerHTML = batchQueue
      .map(
        (f, idx) => `
          <span class="batch-queue-pill">
            <span class="mono">${escapeHtml(f.relativePath)}</span>
            <span class="small muted-txt">(${formatBytes(f.bytes.byteLength)})</span>
            <button type="button" class="btn-remove-batch-item" data-idx="${idx}" title="キューから削除">×</button>
          </span>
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
    const skipNote = skippedCount > 0 ? `（対象外 ${skippedCount} 件は除外）` : '';
    setStatus(
      el.batchStatus,
      `バッチキューへ ${entries.length} 件追加しました（合計 ${batchQueue.length} 件）${skipNote}。`,
      entries.length > 0 ? 'ok' : 'warn'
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
        setStatus(el.batchStatus, `パラメータエラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
        return;
      }
    }

    ctx.setBusy(true);
    lastBatchResult = null;
    refreshStates();
    setStatus(
      el.batchStatus,
      `Worker で一括実行を開始 (${batchQueue.length}件, mode=${batchMode})... 3D 描画は継続します`,
      'warn'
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
            `一括実行中 (${prog.index}/${prog.total}): ${prog.currentFile} ... 3D 描画継続中`,
            'warn'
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
          `右画面 (After) へバッチ出力をプレビュー読込しました: ${outObj.outputRelativePath}`,
          'ok'
        );
      });

      const s = res.aggregateReport?.summary || {};
      const hasFailures = Number(s.failed_files || 0) > 0;
      setStatus(
        el.batchStatus,
        `一括実行完了 (${res.execMs}ms): 成功 ${s.succeeded_files ?? 0}/${s.total_files ?? batchQueue.length}, 失敗 ${s.failed_files ?? 0}（全失敗理由を集約レポートに明示・ZIP ダウンロード可能）`,
        hasFailures ? 'warn' : 'ok'
      );
    } catch (err) {
      setStatus(el.batchStatus, `一括実行エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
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
        '<div class="empty-note">PMX モデルを開くと自動で規約辞書照合結果が表示されます。または「3パターン動作確認」や任意の GateResult JSON 読込で確認できます。</div>';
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
    setStatus(el.dictStatus, '現在の PMX ゲート結果を規約辞書で再照合中...', 'warn');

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
        `再照合完了 (${res.execMs}ms): 完全一致=${s.exact_sha256_count ?? 0}, 正規化一致=${s.normalized_text_count ?? 0}, 未知=${s.unknown_count ?? 0}（ゲート verdict は変更なし）`,
        res.dictLinkResult.status === 'ok' ? 'ok' : 'err'
      );
    } catch (err) {
      setStatus(el.dictStatus, `規約辞書再照合エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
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
    setStatus(el.dictStatus, '3パターン動作確認（完全一致 / 正規化一致 / 未知）を実行中...', 'warn');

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
        `3パターン動作確認完了 (${res.execMs}ms): 完全一致=${s.exact_sha256_count ?? 0} / 正規化一致=${s.normalized_text_count ?? 0} / 未知=${s.unknown_count ?? 0} | verdict_modified=${res.dictLinkResult.verdict_modified}`,
        res.dictLinkResult.status === 'ok' ? 'ok' : 'err'
      );
    } catch (err) {
      setStatus(el.dictStatus, `3パターン動作確認エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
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
        setStatus(el.batchStatus, m, 'warn')
      );
      appendToBatchQueue(files, skipped.length);
    } catch (err) {
      setStatus(el.batchStatus, `バッチ読込エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  });

  el.inputBatchFiles.addEventListener('change', async () => {
    if (!el.inputBatchFiles.files || el.inputBatchFiles.files.length === 0) return;
    try {
      const { files, skipped } = await intakeBatchFilesFromFileList(el.inputBatchFiles.files, (m) =>
        setStatus(el.batchStatus, m, 'warn')
      );
      appendToBatchQueue(files, skipped.length);
    } catch (err) {
      setStatus(el.batchStatus, `バッチ読込エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      el.inputBatchFiles.value = '';
    }
  });

  el.inputBatchFolder.addEventListener('change', async () => {
    if (!el.inputBatchFolder.files || el.inputBatchFolder.files.length === 0) return;
    try {
      const { files, skipped } = await intakeBatchFilesFromFileList(el.inputBatchFolder.files, (m) =>
        setStatus(el.batchStatus, m, 'warn')
      );
      appendToBatchQueue(files, skipped.length);
    } catch (err) {
      setStatus(el.batchStatus, `フォルダ読込エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      el.inputBatchFolder.value = '';
    }
  });

  el.btnBatchAddSamples.addEventListener('click', async () => {
    setStatus(el.batchStatus, 'サンプル 3 件 (Seed-san / AliciaSolid / 合成 glTF JSON) を取得中...', 'warn');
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
      setStatus(el.batchStatus, `サンプル追加エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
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
    setStatus(el.batchStatus, 'バッチキューを空にしました。', '');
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
      el.dictActiveLabel.textContent = `カスタム辞書 (${file.name}, ${formatBytes(file.size)})`;
      setStatus(el.dictStatus, `カスタム辞書を読み込みました: ${file.name}`, 'ok');
      if (ctx.getLastPmxGate()) {
        await runDictRematchOnCurrentGate();
      }
    } catch (err) {
      setStatus(el.dictStatus, `辞書ファイル読込エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  });

  el.btnDictReset.addEventListener('click', async () => {
    ctx.setCustomDictionary(null, null);
    el.dictActiveLabel.textContent = '内蔵サンプル辞書 (py-core/dict_records_sample.jsonl)';
    setStatus(el.dictStatus, '内蔵サンプル辞書 (py-core/dict_records_sample.jsonl) に戻しました。', 'ok');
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
    setStatus(el.dictStatus, `GateResult JSON (${file.name}) を規約辞書で照合中...`, 'warn');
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
        `照合完了 (${file.name}, ${res.execMs}ms): 完全一致=${s.exact_sha256_count ?? 0}, 正規化一致=${s.normalized_text_count ?? 0}, 未知=${s.unknown_count ?? 0}`,
        res.dictLinkResult.status === 'ok' ? 'ok' : 'err'
      );
    } catch (err) {
      setStatus(el.dictStatus, `GateResult JSON 照合エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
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
          `PMX 規約ゲート連動照合完了: 完全一致=${s.exact_sha256_count ?? 0} / 正規化一致=${s.normalized_text_count ?? 0} / 未知=${s.unknown_count ?? 0}（verdict 変更なし）`,
          dictLinkResult.status === 'ok' ? 'ok' : 'err'
        );
      }
      refreshStates();
    },
    onBeforeModelChanged() {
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
      const s = lintReport.summary || {};
      setStatus(
        el.lintStatus,
        `パイプライン内 Lint 結果を反映しました (${meta.inputName || ''}): 全 ${s.total_checks ?? 21} 項目 (error=${s.error ?? 0}, warning=${s.warning ?? 0}, info=${s.info ?? 0}, ok=${s.ok ?? 0})`,
        s.error > 0 ? 'err' : s.warning > 0 ? 'warn' : 'ok'
      );
      refreshStates();
    },
  };
}