/**
 * Himorogi Web Viewer — Main Application Orchestrator (Phase 1 Core).
 *
 * Connects:
 *  - File intake (single file / folder / ZIP drag & drop + pickers + redistributable samples)
 *  - PMX terms gate via Pyodide Worker (strictly blocks opening when verdict != 'convertible')
 *  - Dual-pane ComparisonController (Before / After, linked cameras, synchronized playback)
 *  - Himorogi pipeline conversion + automatic verify on Pyodide Worker (non-blocking)
 *  - Integrated report rendering + ZIP download (converted VRM + reports)
 */

import * as THREE from 'three';
import { ComparisonController } from './comparison-controller.js';
import {
  intakeFromDataTransfer,
  intakeFromFileList,
  intakeFromSample,
} from './file-intake.js';
import { createZipBlob } from './zip-utils.js';
import {
  renderConversionReport,
  renderPmxTermsGateReport,
} from './report-renderer.js';
import { initPhase2Controller } from './phase2-controller.js';
import { initPhase3Controller } from './phase3-controller.js';
import { initPhase4Controller } from './phase4-controller.js';
import { initPhase5Controller } from './phase5-controller.js';
import { renderDictLinkSectionHtml } from './phase2-renderers.js';
import { initShell } from './shell.js';
import { isSuccess, presetDescription, presetLabel, secondsText, stageLabel } from './labels.js';

const BINARY_ASSET_EXTS = new Set([
  '.png', '.jpg', '.jpeg', '.bmp', '.tga', '.dds', '.webp', '.gif',
  '.sph', '.spa', '.fx', '.vmd', '.vpd', '.wav', '.mp3', '.ogg', '.glb', '.vrm',
]);

const el = {
  badgeThree: document.getElementById('badge-three'),
  badgeRenderer: document.getElementById('badge-renderer'),
  badgeFrames: document.getElementById('badge-frames'),
  badgeWorker: document.getElementById('badge-worker'),
  btnToggleWebGL: document.getElementById('btn-toggle-webgl'),

  dropZone: document.getElementById('drop-zone'),
  dropOverlay: document.getElementById('global-drop-overlay'),
  inputFile: document.getElementById('input-file'),
  inputFolder: document.getElementById('input-folder'),
  btnSampleVrm1: document.getElementById('btn-sample-vrm1'),
  btnSampleVrm0: document.getElementById('btn-sample-vrm0'),
  btnSamplePmx: document.getElementById('btn-sample-pmx'),
  btnPmxConvert: document.getElementById('btn-pmx-convert'),
  btnPmxSave: document.getElementById('btn-pmx-save'),
  pmxConvertStatus: document.getElementById('pmx-convert-status'),
  pmxConvertSummary: document.getElementById('pmx-convert-summary'),
  btnSampleGltf: document.getElementById('btn-sample-gltf'),
  intakeStatus: document.getElementById('intake-status'),
  pmxCandidateRow: document.getElementById('pmx-candidate-row'),
  selectPmxCandidate: document.getElementById('select-pmx-candidate'),

  selectLayout: document.getElementById('select-layout'),
  chkLinkCam: document.getElementById('chk-link-cam'),
  chkSway: document.getElementById('chk-sway'),
  btnImpulse: document.getElementById('btn-impulse'),
  btnResetCam: document.getElementById('btn-reset-cam'),
  chkPmxPhysics: document.getElementById('chk-pmx-physics'),
  pmxPhysicsWarn: document.getElementById('pmx-physics-warn'),

  stageGrid: document.getElementById('stage-grid'),
  paneLeftWrap: document.getElementById('pane-left-wrap'),
  paneRightWrap: document.getElementById('pane-right-wrap'),
  leftCanvasHost: document.getElementById('left-canvas-host'),
  leftOverlay: document.getElementById('left-overlay'),
  leftStateBadge: document.getElementById('left-state-badge'),
  leftSdefBanner: document.getElementById('left-sdef-banner'),
  leftLoadingBanner: document.getElementById('left-loading-banner'),
  leftDiagHud: document.getElementById('left-diag-hud'),
  rightCanvasHost: document.getElementById('right-canvas-host'),
  rightOverlay: document.getElementById('right-overlay'),
  rightStateBadge: document.getElementById('right-state-badge'),
  rightSdefBanner: document.getElementById('right-sdef-banner'),
  rightLoadingBanner: document.getElementById('right-loading-banner'),
  rightDiagHud: document.getElementById('right-diag-hud'),

  gateReportContainer: document.getElementById('gate-report-container'),
  selectPreset: document.getElementById('select-preset'),
  presetDesc: document.getElementById('preset-desc'),
  presetStages: document.getElementById('preset-stages'),
  btnRunConvert: document.getElementById('btn-run-convert'),
  btnDownloadZip: document.getElementById('btn-download-zip'),
  convertStatus: document.getElementById('convert-status'),
  reportContainer: document.getElementById('report-container'),
};

const pageParams = new URLSearchParams(window.location.search);
const forceWebGL = pageParams.get('forceWebGL') === '1';
// ?sdef=approx shows PMX SDEF with the older BDEF2 approximation
const approximateSdef = pageParams.get('sdef') === 'approx';

let comparison = null;
let presetsConfig = null;
let activePackage = null;
let lastConversion = null;
let lastAfterModel = null;
let lastPmxGate = null;
let customDict = { text: null, name: null };
let isConverting = false;
let convertedPmx = null;
let phase2 = null;
let phase3 = null;
let phase4 = null;
let phase5 = null;
let shell = null;
let workerStatusShown = false;
let dragDepth = 0;

let worker = null;
let workerReqId = 0;
const workerPending = new Map();

function setBadge(node, text, level = '') {
  if (!node) return;
  node.textContent = text;
  node.className = level ? `badge ${level}` : 'badge';
}

function setStatus(node, text, level = '') {
  if (!node) return;
  node.textContent = text;
  node.className = level ? `status-line ${level}` : 'status-line';
}

function getExtLower(name) {
  const s = String(name || '').toLowerCase();
  const dot = s.lastIndexOf('.');
  return dot >= 0 ? s.slice(dot) : '';
}

function getBaseStem(fileName) {
  const s = String(fileName || 'model');
  if (s.toLowerCase().endsWith('.gltf.json')) return s.slice(0, -10);
  const dot = s.lastIndexOf('.');
  return dot > 0 ? s.slice(0, dot) : s;
}

// ============================================================================
// Pyodide Web Worker Bridge
// ============================================================================
function ensureWorker() {
  if (worker) return worker;
  worker = new Worker(new URL('./pyodide-worker.js', import.meta.url), { type: 'module' });

  worker.addEventListener('message', (event) => {
    const msg = event.data || {};
    if (msg.type === 'status') {
      setBadge(el.badgeWorker, `Pyodide: ${msg.phase}`, 'warn');
      if (isConverting) {
        setStatus(el.convertStatus, '変換の準備をしています。初回は少し時間がかかります。', 'busy');
      } else {
        setStatus(el.intakeStatus, '準備をしています。初回は少し時間がかかります。', 'busy');
        workerStatusShown = true;
      }
      return;
    }

    if (msg.type === 'batch-progress') {
      const progPending = workerPending.get(msg.id);
      if (progPending && typeof progPending.onProgress === 'function') {
        progPending.onProgress(msg);
      }
      return;
    }

    const pending = workerPending.get(msg.id);
    if (!pending) return;
    workerPending.delete(msg.id);
    if (workerStatusShown) {
      workerStatusShown = false;
      setStatus(el.intakeStatus, '');
    }

    if (msg.type === 'error') {
      setBadge(el.badgeWorker, 'Pyodide: error', 'err');
      pending.reject(new Error(msg.error || 'Worker execution failed'));
    } else {
      setBadge(
        el.badgeWorker,
        `Pyodide ${msg.bootStats?.pyodideVersion || '314.0.8'} (ready)`,
        'ok'
      );
      pending.resolve(msg);
    }
  });

  worker.addEventListener('error', (err) => {
    setBadge(el.badgeWorker, 'Pyodide: fatal error', 'err');
    for (const pending of workerPending.values()) {
      pending.reject(new Error(err.message || 'Worker crashed'));
    }
    workerPending.clear();
  });

  return worker;
}

function callWorker(type, payload, transferables = [], onProgress = null) {
  const w = ensureWorker();
  const id = ++workerReqId;
  return new Promise((resolve, reject) => {
    workerPending.set(id, { resolve, reject, onProgress });
    w.postMessage({ id, type, ...payload }, transferables);
  });
}

// ============================================================================
// Presets Loader (reads directly from py-core/rules/pipeline_presets.json)
// ============================================================================
async function loadPipelinePresets() {
  const resp = await fetch('./py-core/rules/pipeline_presets.json');
  if (!resp.ok) {
    throw new Error(`pipeline_presets.json の読み込みに失敗しました: HTTP ${resp.status}`);
  }
  presetsConfig = await resp.json();
  const presets = presetsConfig.presets || {};
  el.selectPreset.innerHTML = '';

  for (const [name, def] of Object.entries(presets)) {
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = presetLabel(name);
    el.selectPreset.appendChild(opt);
  }
  el.selectPreset.value = 'default';
  updatePresetInfoUI();
}

function updatePresetInfoUI() {
  const name = el.selectPreset.value;
  const def = presetsConfig?.presets?.[name];
  if (!def) {
    el.presetDesc.textContent = '';
    el.presetStages.innerHTML = '';
    return;
  }
  el.presetDesc.textContent = presetDescription(name, def.description);
  el.presetStages.innerHTML = (def.stages || [])
    .map((st, idx) => `<li title="${st.stage}">${stageLabel(st.stage)}</li>`)
    .join('');
}

// ============================================================================
// Model Intake & PMX Terms Gate Flow
// ============================================================================
function updateConvertButtonState() {
  const canConvert =
    !isConverting &&
    activePackage &&
    (activePackage.kind === 'vrm' || activePackage.kind === 'gltf-json');
  el.btnRunConvert.disabled = !canConvert;
  const hasResult = Boolean(lastConversion) && isSuccess(lastConversion.pipelineReport?.status);
  el.btnDownloadZip.disabled = !lastConversion;
  // A failed run has no model to save, only its records.
  el.btnDownloadZip.textContent = lastConversion && !hasResult ? '記録を ZIP で保存' : '結果を ZIP で保存';
  el.btnDownloadZip.classList.toggle('primary', hasResult);
  el.btnRunConvert.classList.toggle('primary', !hasResult);
  el.btnRunConvert.textContent = hasResult ? 'もう一度変換する' : '変換する';
  if (phase2) phase2.refreshStates();
  if (phase4) phase4.refreshStates();
}

async function handleIntakePackage(pkg) {
  shell.setAfter(false);
  activePackage = null;
  lastConversion = null;
  lastAfterModel = null;
  updateConvertButtonState();
  renderConversionReport(el.reportContainer, null);
  el.pmxCandidateRow.hidden = true;

  if (pkg.kind === 'pmx') {
    await handlePmxIntake(pkg);
    return;
  }

  // Clear PMX gate card when loading non-PMX
  lastPmxGate = null;
  renderPmxTermsGateReport(el.gateReportContainer, null);

  if (pkg.kind === 'vrm') {
    activePackage = pkg;
    updateConvertButtonState();
    if (phase2) phase2.onBeforeModelChanged();
    setStatus(el.intakeStatus, `${pkg.name} を開いています`, 'busy');
    comparison.rightPane.clear('まだ変換していません');
    comparison.resetPlaybackPhase();

    try {
      const info = await comparison.leftPane.loadVrmBytes(
        pkg.primaryFile.bytes,
        pkg.name,
        { frameCamera: true }
      );
      if (!info) return;
      comparison.syncRightCameraToLeft();
      if (phase3) await phase3.onModelsChanged({ paneSide: 'both' });
      if (phase4) phase4.onModelsChanged({ paneSide: 'both' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'both' });
      selectSuitablePreset(info.metaVersion);
      setStatus(el.intakeStatus, '');
      setStatus(el.convertStatus, '');
      shell.setModel('vrm', pkg.name);
      shell.closeStart();
    } catch (err) {
      setStatus(
        el.intakeStatus,
        `${pkg.name} を開けませんでした。${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    }
    return;
  }

  if (pkg.kind === 'gltf-json') {
    activePackage = pkg;
    updateConvertButtonState();
    if (phase2) phase2.onBeforeModelChanged();
    comparison.leftPane.setMessageOnly(
      'このファイルは 3D 表示できません',
      '形のデータが入っていない glTF JSON です。変換と診断はできます。',
      '表示なし'
    );
    comparison.rightPane.clear('まだ変換していません');
    if (phase3) await phase3.onModelsChanged({ paneSide: 'both' });
    if (phase4) phase4.onModelsChanged({ paneSide: 'both' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'both' });
    setStatus(el.intakeStatus, '');
    setStatus(el.convertStatus, '');
    shell.setModel('gltf', pkg.name);
    shell.closeStart();
  }
}

async function handlePmxIntake(pkg) {
  setStatus(
    el.intakeStatus,
    '利用規約を確認しています',
    'busy'
  );
  comparison.leftPane.clear('利用規約を確認中');
  comparison.rightPane.clear('変換前');
  resetPmxConversion();

  // Show candidate picker if ZIP/folder contains multiple .pmx files
  if (pkg.pmxCandidates && pkg.pmxCandidates.length > 1) {
    el.pmxCandidateRow.hidden = false;
    el.selectPmxCandidate.innerHTML = '';
    for (const cand of pkg.pmxCandidates) {
      const opt = document.createElement('option');
      opt.value = cand.path;
      opt.textContent = cand.path;
      el.selectPmxCandidate.appendChild(opt);
    }
    el.selectPmxCandidate.value = pkg.primaryFile.path;
    el.selectPmxCandidate.onchange = () => {
      const target = pkg.files.find((f) => f.path === el.selectPmxCandidate.value);
      if (target) {
        const nextPkg = { ...pkg, name: target.name, primaryFile: target };
        handlePmxIntake(nextPkg);
      }
    };
  }

  // Prepare bundled files for pmx_terms_gate: pass full bytes for non-image/text files,
  // and 0-byte placeholders for heavy binary textures so gate still records all inspected paths
  // without copying tens of MB of PNGs into WASM memory.
  const bundledPayload = (pkg.files || [])
    .filter((f) => f !== pkg.primaryFile)
    .map((f) => {
      const ext = getExtLower(f.name);
      const isHeavyBinary = BINARY_ASSET_EXTS.has(ext);
      return {
        path: f.path,
        name: f.name,
        bytes: isHeavyBinary ? new Uint8Array(0) : f.bytes,
      };
    });

  let gateRes;
  try {
    gateRes = await callWorker('pmx-terms-gate', {
      pmxPath: pkg.primaryFile.path,
      pmxBytes: pkg.primaryFile.bytes,
      bundledFiles: bundledPayload,
      dictionaryText: customDict.text,
      dictionaryName: customDict.name,
    });
  } catch (err) {
    setStatus(
      el.intakeStatus,
      `利用規約を確認できませんでした。${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
    return;
  }

  const gate = gateRes.gateResult;
  const gateMeta = {
    execMs: gateRes.execMs,
    totalMs: gateRes.totalMs,
    cachedBoot: gateRes.cachedBoot,
    dictionaryLabel: gateRes.dictionaryLabel,
  };
  const dictLinkHtml = renderDictLinkSectionHtml(gateRes.dictLinkResult, gateMeta);
  lastPmxGate = {
    gateResult: gate,
    dictLinkResult: gateRes.dictLinkResult,
    meta: gateMeta,
  };
  renderPmxTermsGateReport(el.gateReportContainer, gate, {
    ...gateMeta,
    fileName: pkg.name,
    dictLinkHtml,
  });
  if (phase2) {
    phase2.onPmxGateEvaluated(gateRes.dictLinkResult, gateMeta);
  }
  if (phase5) {
    phase5.onPmxGateChanged();
  }

  // MANDATORY GATE ENFORCEMENT: only open PMX if verdict === 'convertible' ("可")
  if (gate.verdict !== 'convertible') {
    comparison.leftPane.setMessageOnly(
      'このモデルは開けません',
      '利用規約を確認できませんでした。',
      '開けません'
    );
    if (phase3) await phase3.onModelsChanged({ paneSide: 'both' });
    if (phase4) phase4.onModelsChanged({ paneSide: 'both' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'both' });
    setStatus(el.intakeStatus, '');
    setStatus(el.convertStatus, '');
    shell.setModel('none');
    shell.openStart();
    document.getElementById('start-view').scrollTop = 0;
    return;
  }

  // Gate passed ("可") -> proceed to load PMX from a display-only copy with PMX dedicated lighting!
  activePackage = pkg;
  updateConvertButtonState();
  setStatus(
    el.intakeStatus,
    `${pkg.name} を開いています`,
    'busy'
  );
  setStatus(el.convertStatus, '');

  try {
    const info = await comparison.leftPane.loadPmxPackage(pkg, {
      physicsEnabled: el.chkPmxPhysics.checked,
      frameCamera: true,
    });
    if (!info) return;
    comparison.syncRightCameraToLeft();
    if (phase3) await phase3.onModelsChanged({ paneSide: 'both' });
    if (phase4) phase4.onModelsChanged({ paneSide: 'both' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'both' });

    const missing = info.resourceStats?.failedUrls?.length || 0;
    setStatus(
      el.intakeStatus,
      missing > 0 ? `画像を ${missing} 個読み込めませんでした。テクスチャも入ったフォルダか ZIP で開き直してください。` : '',
      missing > 0 ? 'warn' : ''
    );
    shell.setModel('pmx', pkg.name);
    shell.closeStart();
  } catch (err) {
    setStatus(
      el.intakeStatus,
      `${pkg.name} を開けませんでした。${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
  }
}

// ============================================================================
// Pipeline Conversion + Automatic Verify + Right Pane Display
// ============================================================================
async function runConversion() {
  if (!activePackage || (activePackage.kind !== 'vrm' && activePackage.kind !== 'gltf-json')) {
    return;
  }
  if (isConverting) return;

  const presetName = el.selectPreset.value || 'default';
  isConverting = true;
  lastConversion = null;
  updateConvertButtonState();

  setStatus(
    el.convertStatus,
    '変換しています',
    'busy'
  );

  try {
    const applyOv = Boolean(phase4 && phase4.shouldApplyOverridesInPipeline());
    const overridesObj = applyOv
      ? phase4.getOverridesObject({ includeEmptySpringboneSection: true })
      : null;
    const replaceExistingSprings = applyOv && Boolean(phase4.shouldReplaceExistingSprings());

    const res = await callWorker('run-pipeline', {
      inputName: activePackage.name,
      inputBytes: activePackage.primaryFile.bytes,
      presetName,
      overridesObj,
      replaceExistingSprings,
    });

    const pipelineReport = JSON.parse(res.pipelineReportJson);
    const verifyReport = res.verifyReportJson ? JSON.parse(res.verifyReportJson) : null;

    lastConversion = {
      ...res,
      pipelineReport,
      verifyReport,
    };

    renderConversionReport(el.reportContainer, lastConversion);

    const lintStage = (pipelineReport.stages || []).find(
      (st) => st.stage === 'lint' && (st.stage_report || st.report)
    );
    if (lintStage && phase2) {
      phase2.onPipelineLintReport(lintStage.stage_report || lintStage.report, {
        inputName: activePackage.name,
      });
    }

    if (res.outputProduced && res.outputBytes) {
      const outNameTrack = `${getBaseStem(activePackage.name)}_${presetName}${res.outputExt}`;
      lastAfterModel = {
        name: outNameTrack,
        ext: res.outputExt,
        bytes: res.outputBytes,
        kind: activePackage.kind,
      };
      if (phase2) phase2.onAfterModelChanged();
    }

    if (res.outputProduced && res.outputBytes && activePackage.kind === 'vrm') {
      setStatus(el.convertStatus, '変換後のモデルを開いています', 'busy');
      shell.setAfter(true);
      const outName = `${getBaseStem(activePackage.name)}_${presetName}${res.outputExt}`;
      const rightInfo = await comparison.rightPane.loadVrmBytes(
        res.outputBytes,
        outName,
        { frameCamera: false }
      );
      if (rightInfo) {
        comparison.syncRightCameraToLeft();
      }
      if (phase3) await phase3.onModelsChanged({ paneSide: 'right' });
      if (phase4) phase4.onModelsChanged({ paneSide: 'right' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'right' });
      setStatus(el.convertStatus, '');
    } else if (res.outputProduced && activePackage.kind === 'gltf-json') {
      if (phase4) phase4.onModelsChanged({ paneSide: 'right' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'right' });
      comparison.rightPane.setMessageOnly(
        '変換しました',
        'glTF JSON は 3D 表示できません。ZIP で保存して確認してください。',
        '表示なし'
      );
      setStatus(el.convertStatus, '');
    } else {
      comparison.rightPane.setMessageOnly(
        isSuccess(pipelineReport.status) ? '変換後のモデルはありません' : '変換できませんでした',
        '',
        '表示なし'
      );
      shell.setAfter(false);
      setStatus(el.convertStatus, '');
    }
  } catch (err) {
    setStatus(
      el.convertStatus,
      `変換できませんでした。${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
  } finally {
    isConverting = false;
    updateConvertButtonState();
  }
}

// ============================================================================
// PMX -> VRM 1.0 (experimental, preview page only)
// ============================================================================
function resetPmxConversion() {
  convertedPmx = null;
  el.btnPmxSave.disabled = true;
  el.pmxConvertSummary.hidden = true;
  setStatus(el.pmxConvertStatus, '');
}

function pmxSummaryText(report) {
  const left = report.not_ported;
  const otherMorphs = Object.values(left.morphs).reduce((n, names) => n + names.length, 0);
  const lines = [
    `骨格 ${Object.keys(report.skeleton.humanoid).length} 本、表情 ${report.morphs.ported} 個、画像 ${report.textures.embedded.length} 枚を移しました。`,
    `揺れものの鎖 ${report.springs.chains} 本、当たり判定 ${report.springs.colliders} 個を作りました。`,
    `まだ移していないもの：読めないトゥーン ${left.toon.length}、乗算などのスフィア ${left.sphere_textures.length}、IK ${left.ik.length}、そのほかのモーフ ${otherMorphs}`,
  ];
  const bent = report.geometry.sdef_to_linear + report.geometry.qdef_to_linear;
  if (bent > 0) lines.push(`関節の曲がり方が元と少し変わる頂点（SDEF、QDEF）：${bent}`);
  for (const t of report.textures.missing) lines.push(`使えなかった画像：${t.path}`);
  return lines.join('\n');
}

async function runPmxConversion() {
  if (isConverting || activePackage?.kind !== 'pmx') return;
  const pkg = activePackage;
  isConverting = true;
  resetPmxConversion();
  el.btnPmxConvert.disabled = true;
  setStatus(el.pmxConvertStatus, '変換しています', 'busy');
  try {
    const res = await callWorker('convert-pmx', {
      pmxPath: pkg.primaryFile.path,
      pmxBytes: pkg.primaryFile.bytes,
      files: (pkg.files || [])
        .filter((f) => f !== pkg.primaryFile)
        .map((f) => ({ path: f.path, name: f.name, bytes: f.bytes })),
      resourceBaseUrl: pkg.resourceBaseUrl || null,
    });
    if (activePackage !== pkg) return;
    convertedPmx = { name: `${getBaseStem(pkg.primaryFile.name)}.vrm`, bytes: res.outputBytes };
    el.pmxConvertSummary.textContent = pmxSummaryText(JSON.parse(res.reportJson));
    el.pmxConvertSummary.hidden = false;
    el.btnPmxSave.disabled = false;
    shell.setAfter(true);
    await comparison.rightPane.loadVrmBytes(res.outputBytes, convertedPmx.name, { frameCamera: false });
    comparison.syncRightCameraToLeft();
    if (phase3) await phase3.onModelsChanged({ paneSide: 'right' });
    if (phase4) phase4.onModelsChanged({ paneSide: 'right' });
    if (phase5) phase5.onModelsChanged({ paneSide: 'right' });
    setStatus(el.pmxConvertStatus, '');
  } catch (err) {
    setStatus(
      el.pmxConvertStatus,
      `変換できませんでした。${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
  } finally {
    isConverting = false;
    el.btnPmxConvert.disabled = false;
  }
}

function savePmxConversion() {
  if (!convertedPmx) return;
  const url = URL.createObjectURL(new Blob([convertedPmx.bytes], { type: 'model/gltf-binary' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = convertedPmx.name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

// ============================================================================
// ZIP Export (Converted VRM + Pipeline Report + Auto-Verify Report)
// ============================================================================
function downloadResultZip() {
  if (!lastConversion) return;
  const stem = getBaseStem(lastConversion.inputName);
  const preset = lastConversion.presetName;
  const entries = [];

  if (lastConversion.outputProduced && lastConversion.outputBytes) {
    const outFileName = `${stem}_${preset}${lastConversion.outputExt}`;
    entries.push({
      name: outFileName,
      data: lastConversion.outputBytes,
    });
  }

  entries.push({
    name: 'pipeline_report.json',
    data: lastConversion.pipelineReportJson,
  });
  entries.push({
    name: 'pipeline_report.txt',
    data: lastConversion.pipelineReportText,
  });

  if (lastConversion.verifyReportJson) {
    entries.push({
      name: 'verify_report.json',
      data: lastConversion.verifyReportJson,
    });
  }
  if (lastConversion.verifyReportText) {
    entries.push({
      name: 'verify_report.txt',
      data: lastConversion.verifyReportText,
    });
  }

  const overridesObj = phase4
    ? phase4.getOverridesObject({ includeEmptySpringboneSection: true })
    : { schema_version: 1, springbone: {} };
  const overridesJsonStr = JSON.stringify(overridesObj, null, 2) + '\n';
  entries.push({
    name: 'himorogi_overrides.json',
    data: overridesJsonStr,
  });

  const combined = {
    generated_at: new Date().toISOString(),
    viewer: 'Himorogi Web Viewer Phase 1-5',
    input_name: lastConversion.inputName,
    preset: preset,
    output_produced: lastConversion.outputProduced,
    overrides_included: true,
    overrides_file: 'himorogi_overrides.json',
    overrides: overridesObj,
    timing_ms: {
      exec_ms: lastConversion.execMs,
      total_ms: lastConversion.totalMs,
      cached_pyodide_boot: lastConversion.cachedBoot,
    },
    pipeline_report: lastConversion.pipelineReport,
    verify_report: lastConversion.verifyReport,
  };
  entries.push({
    name: 'combined_report.json',
    data: JSON.stringify(combined, null, 2) + '\n',
  });

  const zipBlob = createZipBlob(entries);
  const url = URL.createObjectURL(zipBlob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `himorogi_${stem}_${preset}.zip`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

function applyLayout(mode) {
  el.stageGrid.dataset.layout = mode;
  el.paneLeftWrap.hidden = mode === 'right';
  el.paneRightWrap.hidden = mode === 'left';
  comparison.setLayoutMode(mode);
}

/** VRM 0.x cannot use the VRM 1.0 presets, so start from the one that upgrades it. */
function selectSuitablePreset(metaVersion) {
  const isV0 = String(metaVersion).startsWith('0');
  const current = el.selectPreset.value;
  if (isV0 && !current.startsWith('vrm0-')) el.selectPreset.value = 'vrm0-to-vrm1-full';
  if (!isV0 && current.startsWith('vrm0-')) el.selectPreset.value = 'default';
  updatePresetInfoUI();
}

// ============================================================================
// UI Event Wiring
// ============================================================================
function wireEvents() {
  el.btnToggleWebGL.textContent = forceWebGL ? 'WebGPU で開き直す' : 'WebGL2 で開き直す';
  el.btnToggleWebGL.addEventListener('click', () => {
    const next = new URL(window.location.href);
    if (forceWebGL) next.searchParams.delete('forceWebGL');
    else next.searchParams.set('forceWebGL', '1');
    window.location.href = next.toString();
  });

  // File pickers
  el.inputFile.addEventListener('change', async () => {
    if (!el.inputFile.files || el.inputFile.files.length === 0) return;
    try {
      const pkg = await intakeFromFileList(el.inputFile.files, 'picker', (m) =>
        setStatus(el.intakeStatus, m, 'busy')
      );
      await handleIntakePackage(pkg);
    } catch (err) {
      setStatus(el.intakeStatus, `開けませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      el.inputFile.value = '';
    }
  });

  el.inputFolder.addEventListener('change', async () => {
    if (!el.inputFolder.files || el.inputFolder.files.length === 0) return;
    try {
      const pkg = await intakeFromFileList(el.inputFolder.files, 'folder-picker', (m) =>
        setStatus(el.intakeStatus, m, 'busy')
      );
      await handleIntakePackage(pkg);
    } catch (err) {
      setStatus(el.intakeStatus, `フォルダを開けませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      el.inputFolder.value = '';
    }
  });

  // Drag & Drop (both dropzone and window-wide overlay)
  dragDepth = 0;
  const prevent = (e) => {
    e.preventDefault();
    e.stopPropagation();
  };

  window.addEventListener('dragenter', (e) => {
    prevent(e);
    dragDepth += 1;
    el.dropZone.classList.add('drag-over');
    if (el.dropOverlay) el.dropOverlay.hidden = false;
  });
  window.addEventListener('dragover', prevent);
  window.addEventListener('dragleave', (e) => {
    prevent(e);
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) {
      el.dropZone.classList.remove('drag-over');
      if (el.dropOverlay) el.dropOverlay.hidden = true;
    }
  });
  window.addEventListener('drop', async (e) => {
    prevent(e);
    dragDepth = 0;
    el.dropZone.classList.remove('drag-over');
    if (el.dropOverlay) el.dropOverlay.hidden = true;
    try {
      const rawFiles = Array.from(e.dataTransfer?.files || []);
      if (rawFiles.length === 1 && /\.(vmd|vrma)$/i.test(rawFiles[0].name || '')) {
        if (phase3) {
          await phase3.loadMotionFile(rawFiles[0]);
        }
        return;
      }
      const pkg = await intakeFromDataTransfer(e.dataTransfer, (m) =>
        setStatus(el.intakeStatus, m, 'busy')
      );
      await handleIntakePackage(pkg);
    } catch (err) {
      setStatus(el.intakeStatus, `開けませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  });

  // Sample model buttons
  const bindSampleBtn = (btn, sampleId) => {
    btn.addEventListener('click', async () => {
      try {
        const pkg = await intakeFromSample(sampleId, (m) =>
          setStatus(el.intakeStatus, m, 'busy')
        );
        await handleIntakePackage(pkg);
      } catch (err) {
        setStatus(el.intakeStatus, `サンプルを取得できませんでした。${err instanceof Error ? err.message : String(err)}`, 'err');
      }
    });
  };
  bindSampleBtn(el.btnSampleVrm1, 'vrm1');
  bindSampleBtn(el.btnSampleVrm0, 'vrm0');
  bindSampleBtn(el.btnSamplePmx, 'pmx_gene');
  el.btnPmxConvert.addEventListener('click', runPmxConversion);
  el.btnPmxSave.addEventListener('click', savePmxConversion);
  bindSampleBtn(el.btnSampleGltf, 'gltf_sample');

  // Comparison & playback controls
  el.selectLayout.addEventListener('change', () => applyLayout(el.selectLayout.value));

  el.chkLinkCam.addEventListener('change', () => {
    comparison.setCameraLinked(el.chkLinkCam.checked);
  });

  el.chkSway.addEventListener('change', () => {
    comparison.setSwayEnabled(el.chkSway.checked);
  });

  el.btnImpulse.addEventListener('click', () => {
    comparison.triggerImpulse();
  });

  el.btnResetCam.addEventListener('click', () => {
    comparison.resetCameras();
  });

  // PMX physics toggle (OFF by default, warning displayed when turned ON)
  el.chkPmxPhysics.addEventListener('change', async () => {
    const enabled = el.chkPmxPhysics.checked;
    el.pmxPhysicsWarn.hidden = !enabled;
    const res = await comparison.leftPane.setPmxPhysicsEnabled(enabled);
    if (res && res.error) {
      el.pmxPhysicsWarn.textContent =
        `物理演算を始められなかったので、切りました。${res.error}`;
    } else if (enabled) {
      el.pmxPhysicsWarn.textContent =
        '動作が重く、不安定になることがあります。';
    }
  });

  // Conversion & ZIP controls
  el.selectPreset.addEventListener('change', updatePresetInfoUI);
  el.btnRunConvert.addEventListener('click', runConversion);
  el.btnDownloadZip.addEventListener('click', downloadResultZip);
}

// ============================================================================
// Bootstrap
// ============================================================================
async function bootstrap() {
  setBadge(
    el.badgeThree,
    `three r${THREE.REVISION}`,
    String(THREE.REVISION) === '186' ? 'ok' : 'warn'
  );
  setBadge(el.badgeWorker, 'Pyodide 未起動', '');

  comparison = new ComparisonController({
    leftConfig: {
      title: '変換前',
      hostEl: el.leftCanvasHost,
      overlayEl: el.leftOverlay,
      stateBadgeEl: el.leftStateBadge,
      sdefBannerEl: el.leftSdefBanner,
      loadingBannerEl: el.leftLoadingBanner,
      diagnosticsHudEl: el.leftDiagHud,
    },
    rightConfig: {
      title: '変換後',
      hostEl: el.rightCanvasHost,
      overlayEl: el.rightOverlay,
      stateBadgeEl: el.rightStateBadge,
      sdefBannerEl: el.rightSdefBanner,
      loadingBannerEl: el.rightLoadingBanner,
      diagnosticsHudEl: el.rightDiagHud,
    },
    forceWebGL,
    approximateSdef,
    onFrameTick: (frames) => {
      el.badgeFrames.textContent = `render frames: ${frames}`;
    },
    onSyncTick: (snap) => {
      if (phase3) phase3.onSyncTick(snap);
    },
  });

  const [{ leftBackend }] = await Promise.all([
    comparison.init(),
    loadPipelinePresets(),
  ]);

  setBadge(el.badgeRenderer, leftBackend, 'ok');
  phase2 = initPhase2Controller({
    callWorker,
    isBusy: () => isConverting,
    setBusy: (busy) => {
      isConverting = Boolean(busy);
      updateConvertButtonState();
    },
    getActivePackage: () => activePackage,
    getLastAfterModel: () => lastAfterModel,
    setLastAfterModel: async (afterObj) => {
      lastAfterModel = afterObj;
      shell.setAfter(Boolean(afterObj));
      if (afterObj && afterObj.bytes && afterObj.kind === 'vrm') {
        const rightInfo = await comparison.rightPane.loadVrmBytes(
          afterObj.bytes,
          afterObj.name,
          { frameCamera: false }
        );
        if (rightInfo) {
          comparison.syncRightCameraToLeft();
        }
      } else if (afterObj) {
        comparison.rightPane.setMessageOnly(
          '変換しました',
          'glTF JSON は 3D 表示できません。ZIP で保存して確認してください。',
          '表示なし'
        );
      }
      if (phase2) phase2.onAfterModelChanged();
      if (phase3) await phase3.onModelsChanged({ paneSide: 'right' });
      if (phase4) phase4.onModelsChanged({ paneSide: 'right' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'right' });
    },
    getLastPmxGate: () => lastPmxGate,
    getCustomDictionary: () => customDict,
    setCustomDictionary: (dictText, dictName) => {
      customDict = { text: dictText, name: dictName };
    },
    updateGateDictDisplay: (dictLinkResult, dictMeta) => {
      if (!lastPmxGate) return;
      lastPmxGate.dictLinkResult = dictLinkResult;
      const mergedMeta = { ...lastPmxGate.meta, ...dictMeta };
      lastPmxGate.meta = mergedMeta;
      const dictLinkHtml = renderDictLinkSectionHtml(dictLinkResult, mergedMeta);
      renderPmxTermsGateReport(el.gateReportContainer, lastPmxGate.gateResult, {
        ...mergedMeta,
        dictLinkHtml,
      });
    },
    hideGlobalDropOverlay: () => {
      dragDepth = 0;
      el.dropZone.classList.remove('drag-over');
      if (el.dropOverlay) el.dropOverlay.hidden = true;
    },
    onTabSwitched: (tabKey) => {
      if (tabKey === 'springbone' && phase4) {
        phase4.onTabActivated();
      }
      if (shell) shell.onTabSwitched(tabKey);
      if (['display', 'export', 'lint'].includes(tabKey) && phase5) {
        phase5.onTabActivated();
      }
    },
    getOverridesJsonForZip: () =>
      phase4 ? phase4.getOverridesJsonString({ includeEmptySpringboneSection: true }) : null,
    hasAnyOverrides: () =>
      Boolean(phase4 && phase4.hasActiveSpringBoneOverrides()),
  });
  phase2.populateBatchPresets(presetsConfig);
  phase3 = initPhase3Controller({
    comparison,
    setIntakeStatus: (msg, level = '') => setStatus(el.intakeStatus, msg, level),
    hideGlobalDropOverlay: () => {
      dragDepth = 0;
      el.dropZone.classList.remove('drag-over');
      if (el.dropOverlay) el.dropOverlay.hidden = true;
    },
    onActivateMotionTab: () => {
      if (phase2) phase2.switchTab('motion');
    },
    onExpressionOverridesChanged: () => {
      if (phase4) phase4.onPhase3ExpressionsChanged();
    },
    onOpenOverridesTab: () => {
      if (phase2) phase2.switchTab('springbone');
    },
  });
  phase4 = initPhase4Controller({
    comparison,
    callWorker,
    isBusy: () => isConverting,
    setBusy: (busy) => {
      isConverting = Boolean(busy);
      updateConvertButtonState();
    },
    getActivePackage: () => activePackage,
    getLastAfterModel: () => lastAfterModel,
    setLastAfterModel: async (afterObj) => {
      lastAfterModel = afterObj;
      shell.setAfter(Boolean(afterObj));
      if (afterObj && afterObj.bytes && afterObj.kind === 'vrm') {
        const rightInfo = await comparison.rightPane.loadVrmBytes(
          afterObj.bytes,
          afterObj.name,
          { frameCamera: false }
        );
        if (rightInfo) {
          comparison.syncRightCameraToLeft();
        }
      } else if (afterObj) {
        comparison.rightPane.setMessageOnly(
          '変換しました',
          'glTF JSON は 3D 表示できません。ZIP で保存して確認してください。',
          '表示なし'
        );
      }
      if (phase2) phase2.onAfterModelChanged();
      if (phase3) await phase3.onModelsChanged({ paneSide: 'right' });
      if (phase4) phase4.onModelsChanged({ paneSide: 'right' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'right' });
    },
    getPhase3ExpressionCandidates: () =>
      phase3 ? phase3.getExpressionOverrideCandidates() : {},
    setPhase3ExpressionCandidates: (weightsMap, opts) => {
      if (phase3) phase3.setExpressionOverrideCandidates(weightsMap, opts);
    },
    onOverridesChanged: () => {
      // Live preview & pipeline notice already updated inside phase4
    },
    onActivateSpringboneTab: () => {
      if (phase2) phase2.switchTab('springbone');
    },
    hideGlobalDropOverlay: () => {
      dragDepth = 0;
      el.dropZone.classList.remove('drag-over');
      if (el.dropOverlay) el.dropOverlay.hidden = true;
    },
  });
  phase5 = initPhase5Controller({
    comparison,
    getActivePackage: () => activePackage,
    getLastAfterModel: () => lastAfterModel,
    getLastPmxGate: () => lastPmxGate,
    getLastConversion: () => lastConversion,
    getPresetName: () => (el.selectPreset ? el.selectPreset.value || 'default' : 'default'),
    getLastLintResult: () => (phase2 ? phase2.getLastLintResult() : null),
    getLastBatchResult: () => (phase2 ? phase2.getLastBatchResult() : null),
    ensureConvertedAfterModel: () => runConversion(),
  });
  shell = initShell({ switchTab: phase2.switchTab, onLayoutChange: applyLayout });
  wireEvents();
  shell.restore();
  updateConvertButtonState();
  renderConversionReport(el.reportContainer, null);
}

bootstrap().catch((err) => {
  const msg = err instanceof Error ? err.message : String(err);
  setBadge(el.badgeRenderer, '初期化エラー', 'err');
  setStatus(el.intakeStatus, `画面を準備できませんでした。ページを読み込み直してください。${msg}`, 'err');
});