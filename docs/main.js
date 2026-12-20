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
  btnSampleGltf: document.getElementById('btn-sample-gltf'),
  intakeStatus: document.getElementById('intake-status'),
  pmxCandidateRow: document.getElementById('pmx-candidate-row'),
  selectPmxCandidate: document.getElementById('select-pmx-candidate'),

  selectLayout: document.getElementById('select-layout'),
  chkLinkCam: document.getElementById('chk-link-cam'),
  btnPlayPause: document.getElementById('btn-play-pause'),
  chkSway: document.getElementById('chk-sway'),
  btnImpulse: document.getElementById('btn-impulse'),
  btnResetPhase: document.getElementById('btn-reset-phase'),
  selectExpression: document.getElementById('select-expression'),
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

let comparison = null;
let presetsConfig = null;
let activePackage = null;
let lastConversion = null;
let lastAfterModel = null;
let lastPmxGate = null;
let customDict = { text: null, name: null };
let isConverting = false;
let phase2 = null;
let phase3 = null;
let phase4 = null;
let phase5 = null;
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
        setStatus(el.convertStatus, msg.message, 'warn');
      } else {
        setStatus(el.intakeStatus, msg.message, 'warn');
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
    opt.textContent = `${name} (${(def.stages || []).length}段)`;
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
  el.presetDesc.textContent = def.description || '';
  el.presetStages.innerHTML = (def.stages || [])
    .map((st, idx) => `<span class="stage-pill">${idx + 1}. ${st.stage}</span>`)
    .join('<span class="stage-arrow">→</span>');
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
  el.btnDownloadZip.disabled = !lastConversion;
  if (phase2) phase2.refreshStates();
  if (phase4) phase4.refreshStates();
}

async function handleIntakePackage(pkg) {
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
    setStatus(el.intakeStatus, `読込中 (変換前 VRM): ${pkg.sourceLabel} ...`, 'warn');
    comparison.rightPane.clear('変換待機中');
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
      setStatus(
        el.intakeStatus,
        `表示完了 / OK: ${pkg.sourceLabel} — VRM ${info.metaVersion} (${info.modelName}), SpringBone joints=${info.jointCount}`,
        'ok'
      );
      setStatus(
        el.convertStatus,
        `変換準備完了: プリセットを選んで「変換実行」を押してください (${pkg.name})。`,
        ''
      );
    } catch (err) {
      setStatus(
        el.intakeStatus,
        `VRM 読込エラー (${pkg.name}): ${err instanceof Error ? err.message : String(err)}`,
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
      `glTF JSON 読込済み: ${pkg.name}`,
      'テキスト glTF JSON は変換パイプライン対象として読み込まれました（バイナリメッシュ未同梱のため 3D 表示は省略）。',
      'glTF JSON 待機'
    );
    comparison.rightPane.clear('変換待機中');
    if (phase3) await phase3.onModelsChanged({ paneSide: 'both' });
    if (phase4) phase4.onModelsChanged({ paneSide: 'both' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'both' });
    setStatus(
      el.intakeStatus,
      `読込完了 (glTF JSON): ${pkg.sourceLabel} — そのまま Himorogi pipeline 変換を実行できます。`,
      'ok'
    );
    setStatus(
      el.convertStatus,
      `変換準備完了: プリセットを選んで「変換実行」を押してください (${pkg.name})。`,
      ''
    );
  }
}

async function handlePmxIntake(pkg) {
  setStatus(
    el.intakeStatus,
    `PMX 規約ゲート検査中 (Pyodide Worker): ${pkg.sourceLabel} ...`,
    'warn'
  );
  comparison.leftPane.clear('規約ゲート判定待ち');
  comparison.rightPane.clear('PMX変換対象外');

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
      `PMX 規約ゲート実行エラー: ${err instanceof Error ? err.message : String(err)}`,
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
      `PMX 表示ブロック (${gate.verdict_ja})`,
      `規約ゲート判定が「${gate.verdict_ja}」(${gate.reason_code}) のため、この PMX ファイルは開きません。下の規約ゲート判定理由を確認してください。`,
      `ブロック (${gate.verdict_ja})`
    );
    if (phase3) await phase3.onModelsChanged({ paneSide: 'both' });
    if (phase4) phase4.onModelsChanged({ paneSide: 'both' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'both' });
    setStatus(
      el.intakeStatus,
      `PMX 表示拒否 (${gate.verdict_ja}): ${pkg.name} — 規約ゲートを通過しませんでした (${gate.reason_code})。`,
      gate.verdict === 'needs_confirmation' ? 'warn' : 'err'
    );
    setStatus(
      el.convertStatus,
      '規約ゲートを通過しなかった PMX は読み込み・変換できません。',
      'warn'
    );
    return;
  }

  // Gate passed ("可") -> proceed to load PMX with SDEF display-only copy & PMX dedicated lighting!
  activePackage = pkg;
  updateConvertButtonState();
  setStatus(
    el.intakeStatus,
    `規約ゲート通過 (可) — PMX および全テクスチャ読み込み中: ${pkg.name} ...`,
    'warn'
  );
  setStatus(
    el.convertStatus,
    '現在の入力は PMX 形式です。Himorogi コアの pipeline は glTF / GLB / VRM 形式が対象のため、PMX 直接変換はコア未対応（規約ゲート＋表示確認が可能です）。',
    ''
  );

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

    const sdefMsg = info.sdefInfo?.converted
      ? ` / ⚠ SDEF近似(${info.sdefInfo.sdefVertexCount}頂点→BDEF2, 原ファイル未変更)`
      : ' / SDEF=0頂点';
    const res = info.resourceStats;
    const resMsg = res ? ` / リソース ${res.itemsLoaded}/${res.itemsTotal} 到着済み` : '';
    setStatus(
      el.intakeStatus,
      `表示完了 / OK (PMX): ${pkg.name} — physics=${info.physics}${sdefMsg}${resMsg}`,
      'ok'
    );
  } catch (err) {
    setStatus(
      el.intakeStatus,
      `PMX 読込エラー (${pkg.name}): ${err instanceof Error ? err.message : String(err)}`,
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
    `Worker で変換実行中 (preset=${presetName}, ${activePackage.name})... 3D 描画は継続します`,
    'warn'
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
      setStatus(
        el.convertStatus,
        `変換＋自動 Verify 完了 — 右画面（変換後）に結果 VRM を読み込み中...`,
        'warn'
      );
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
      const verifyTag = verifyReport
        ? verifyReport.summary?.ok
          ? 'Verify=OK'
          : `Verify=ISSUE (破損参照 ${verifyReport.summary?.total_broken_refs ?? 0}件)`
        : 'Verify=未実行';
      setStatus(
        el.convertStatus,
        `変換・右画面表示完了: preset=${presetName} | ${verifyTag} | 実行 ${res.execMs}ms（ZIP ダウンロード可能）`,
        pipelineReport.status === 'success' && (!verifyReport || verifyReport.summary?.ok) ? 'ok' : 'warn'
      );
    } else if (res.outputProduced && activePackage.kind === 'gltf-json') {
      if (phase4) phase4.onModelsChanged({ paneSide: 'right' });
      if (phase5) phase5.onModelsChanged({ paneSide: 'right' });
      comparison.rightPane.setMessageOnly(
        `変換後 glTF JSON 生成済み (${presetName})`,
        `サイズ ${res.outputByteLength} bytes — ZIP ダウンロードで出力ファイルとレポートを取得できます。`,
        '変換完了 (JSON)'
      );
      setStatus(
        el.convertStatus,
        `glTF JSON 変換＋自動 Verify 完了: preset=${presetName} | 実行 ${res.execMs}ms（ZIP ダウンロード可能）`,
        pipelineReport.status === 'success' ? 'ok' : 'warn'
      );
    } else {
      comparison.rightPane.setMessageOnly(
        pipelineReport.status === 'success' ? `読取専用プリセット完了 (${presetName})` : `変換失敗 (${presetName})`,
        pipelineReport.status === 'success'
          ? 'このプリセットは変換出力ファイルを作成しない読取専用診断です。下のレポートを確認してください。'
          : '途中段でエラーが発生したため変換後ファイルは生成されませんでした。下の失敗レポートを確認してください。',
        pipelineReport.status === 'success' ? '診断完了' : '変換失敗'
      );
      setStatus(
        el.convertStatus,
        pipelineReport.status === 'success'
          ? `読取専用プリセット完了 (${presetName}) | 実行 ${res.execMs}ms（レポート ZIP ダウンロード可能）`
          : `変換失敗 (${presetName}): ${pipelineReport.failed_stage?.reason || 'レポートを確認してください'}`,
        pipelineReport.status === 'success' ? 'ok' : 'err'
      );
    }
  } catch (err) {
    setStatus(
      el.convertStatus,
      `変換実行エラー: ${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
  } finally {
    isConverting = false;
    updateConvertButtonState();
  }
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

// ============================================================================
// UI Event Wiring
// ============================================================================
function wireEvents() {
  el.btnToggleWebGL.textContent = forceWebGL ? 'WebGPU 優先へ切替' : 'WebGL2 強制で再読込';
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
        setStatus(el.intakeStatus, m, 'warn')
      );
      await handleIntakePackage(pkg);
    } catch (err) {
      setStatus(el.intakeStatus, `入力エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
    } finally {
      el.inputFile.value = '';
    }
  });

  el.inputFolder.addEventListener('change', async () => {
    if (!el.inputFolder.files || el.inputFolder.files.length === 0) return;
    try {
      const pkg = await intakeFromFileList(el.inputFolder.files, 'folder-picker', (m) =>
        setStatus(el.intakeStatus, m, 'warn')
      );
      await handleIntakePackage(pkg);
    } catch (err) {
      setStatus(el.intakeStatus, `フォルダ読込エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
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
        setStatus(el.intakeStatus, m, 'warn')
      );
      await handleIntakePackage(pkg);
    } catch (err) {
      setStatus(el.intakeStatus, `ドロップ読込エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  });

  // Sample model buttons
  const bindSampleBtn = (btn, sampleId) => {
    btn.addEventListener('click', async () => {
      try {
        const pkg = await intakeFromSample(sampleId, (m) =>
          setStatus(el.intakeStatus, m, 'warn')
        );
        await handleIntakePackage(pkg);
      } catch (err) {
        setStatus(el.intakeStatus, `サンプル取得エラー: ${err instanceof Error ? err.message : String(err)}`, 'err');
      }
    });
  };
  bindSampleBtn(el.btnSampleVrm1, 'vrm1');
  bindSampleBtn(el.btnSampleVrm0, 'vrm0');
  bindSampleBtn(el.btnSamplePmx, 'pmx_gene');
  bindSampleBtn(el.btnSampleGltf, 'gltf_sample');

  // Comparison & playback controls
  el.selectLayout.addEventListener('change', () => {
    const mode = el.selectLayout.value;
    el.stageGrid.dataset.layout = mode;
    el.paneLeftWrap.hidden = mode === 'right';
    el.paneRightWrap.hidden = mode === 'left';
    comparison.setLayoutMode(mode);
  });

  el.chkLinkCam.addEventListener('change', () => {
    comparison.setCameraLinked(el.chkLinkCam.checked);
  });

  el.btnPlayPause.addEventListener('click', () => {
    const next = !comparison.syncState.playing;
    comparison.setPlaying(next);
    el.btnPlayPause.textContent = next ? '一時停止' : '再生再開';
  });

  el.chkSway.addEventListener('change', () => {
    comparison.setSwayEnabled(el.chkSway.checked);
  });

  el.btnImpulse.addEventListener('click', () => {
    comparison.triggerImpulse();
  });

  el.btnResetPhase.addEventListener('click', () => {
    comparison.resetPlaybackPhase();
  });

  el.selectExpression.addEventListener('change', () => {
    if (phase3) {
      phase3.syncToolbarExpressionChange(el.selectExpression.value);
    } else {
      comparison.setExpressionPreview(el.selectExpression.value, 1.0);
    }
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
        `⚠ PMX 物理演算 ON の初期化に失敗したため OFF にフォールバックしました: ${res.error}`;
    } else if (enabled) {
      el.pmxPhysicsWarn.textContent =
        '⚠ 注意: PMX 物理演算（MMDPhysics / Ammo.js）を有効にしました。three-mmd 0.1.4 + WebGPU 環境では挙動が不安定・高負荷になる場合があります。通常の形状・色確認は既定 OFF を推奨します。';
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
  setBadge(el.badgeWorker, 'Pyodide 314.0.8 (未起動・遅延読込)', '');

  comparison = new ComparisonController({
    leftConfig: {
      title: '変換前 (Before)',
      hostEl: el.leftCanvasHost,
      overlayEl: el.leftOverlay,
      stateBadgeEl: el.leftStateBadge,
      sdefBannerEl: el.leftSdefBanner,
      loadingBannerEl: el.leftLoadingBanner,
      diagnosticsHudEl: el.leftDiagHud,
    },
    rightConfig: {
      title: '変換後 (After)',
      hostEl: el.rightCanvasHost,
      overlayEl: el.rightOverlay,
      stateBadgeEl: el.rightStateBadge,
      sdefBannerEl: el.rightSdefBanner,
      loadingBannerEl: el.rightLoadingBanner,
      diagnosticsHudEl: el.rightDiagHud,
    },
    forceWebGL,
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
          `${afterObj.label || '変換後'} 生成済み`,
          `${afterObj.name} (${afterObj.bytes?.byteLength ?? 0} bytes) — ZIP ダウンロードで出力ファイルとレポートを取得できます。`,
          '変換完了 (JSON)'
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
      if (tabKey === 'display' && phase5) {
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
          `${afterObj.label || '変換後'} 生成済み`,
          `${afterObj.name} (${afterObj.bytes?.byteLength ?? 0} bytes) — ZIP ダウンロードで出力ファイルとレポートを取得できます。`,
          '変換完了 (JSON)'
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
  wireEvents();
  updateConvertButtonState();
  renderConversionReport(el.reportContainer, null);
}

bootstrap().catch((err) => {
  const msg = err instanceof Error ? err.message : String(err);
  setBadge(el.badgeRenderer, '初期化エラー', 'err');
  setStatus(el.intakeStatus, `アプリ初期化エラー: ${msg}`, 'err');
});