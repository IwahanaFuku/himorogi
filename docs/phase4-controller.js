/**
 * Himorogi Web Viewer — Phase 4 Controller (SpringBone Editing & himorogi_overrides Round-Trip).
 *
 * Implements SPEC.md 第4段:
 *  - 7-category SpringBone classification colour-coding in 3D viewports & bone tree
 *  - Chain selection via BOTH 3D viewport click (Raycaster) and bone-hierarchy tree
 *  - Category reassignment (7 categories) & exclusion ('exclude' / 対象外) marking
 *  - Manual parameter sliders: stiffness (硬さ), gravityPower (重力), dragForce (減衰), hitRadius
 *  - Collider display ON/OFF toggle (Sphere & Capsule colliders)
 *  - Real-time SpringBone physics preview + Pyodide Worker rebuild (convert_springbone.py) + auto-verify
 *  - himorogi_overrides JSON (schema_version: 1) export, CLI validation, and import round-trip
 *    including Phase 3 expression slider manual adjustments (expressions.weight_adjustments)
 *  - Supplies himorogi_overrides.json for Phase 1 / Phase 2 / Phase 4 ZIP downloads
 */

import {
  CHAIN_OVERRIDE_EXCLUDE,
  DEFAULT_SPRINGBONE_BOUNDS,
  DEFAULT_SPRINGBONE_PRESETS,
  PARAM_SLIDER_SPECS,
  SPRINGBONE_CATEGORIES,
  VALID_SPRINGBONE_CATEGORY_SET,
  buildHimorogiOverridesJson,
  clampParam,
  extractEditorStateFromOverrides,
  getCategoryStyle,
  hasSpringBoneOverrides,
  loadSpringbonePresetsConfig,
  summarizeOverrides,
  validateOverridesClient,
} from './overrides-schema.js';
import { createZipBlob } from './zip-utils.js';

function escapeHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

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
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

function setStatus(node, text, level = '') {
  if (!node) return;
  node.textContent = text;
  node.className = level ? `status-line ${level}` : 'status-line';
}

export function initPhase4Controller(ctx) {
  const {
    comparison,
    callWorker,
    isBusy,
    setBusy,
    getActivePackage,
    getLastAfterModel,
    setLastAfterModel,
    getPhase3ExpressionCandidates,
    setPhase3ExpressionCandidates,
    onOverridesChanged,
    onActivateSpringboneTab,
    hideGlobalDropOverlay,
  } = ctx;

  const el = {
    chkToolbarChains: document.getElementById('chk-sb-chains'),
    chkToolbarColliders: document.getElementById('chk-sb-colliders'),

    pipelineOverridesRow: document.getElementById('pipeline-overrides-row'),
    chkPipelineApplyOverrides: document.getElementById('chk-pipeline-apply-overrides'),
    pipelineOverridesBadge: document.getElementById('pipeline-overrides-badge'),

    selectSource: document.getElementById('p4-select-source'),
    chkShowChains: document.getElementById('p4-chk-show-chains'),
    chkShowColliders: document.getElementById('p4-chk-show-colliders'),
    btnInspectCore: document.getElementById('p4-btn-inspect-core'),
    statusLine: document.getElementById('p4-status'),
    legendBar: document.getElementById('p4-legend-bar'),
    existingNotice: document.getElementById('p4-existing-notice'),

    treeModeButtons: Array.from(document.querySelectorAll('[data-p4-tree-mode]')),
    treeSearch: document.getElementById('p4-tree-search'),
    treeCountBadge: document.getElementById('p4-tree-count'),
    treeContainer: document.getElementById('p4-bone-tree'),

    selectedSummary: document.getElementById('p4-selected-summary'),
    selectedDetail: document.getElementById('p4-selected-detail'),
    categoryBtnGrid: document.getElementById('p4-category-btn-grid'),
    btnMarkExclude: document.getElementById('p4-btn-mark-exclude'),
    btnResetChainOverride: document.getElementById('p4-btn-reset-chain-override'),
    chainOverridesChips: document.getElementById('p4-chain-overrides-chips'),

    selectParamCategory: document.getElementById('p4-select-param-category'),
    paramCategoryDot: document.getElementById('p4-param-category-dot'),
    paramSlidersHost: document.getElementById('p4-param-sliders'),
    btnResetCatParams: document.getElementById('p4-btn-reset-cat-params'),
    btnResetAllParams: document.getElementById('p4-btn-reset-all-params'),

    chkReplaceExisting: document.getElementById('p4-chk-replace-existing'),
    btnApplyWorker: document.getElementById('p4-btn-apply-worker'),
    btnDownloadP4Zip: document.getElementById('p4-btn-download-zip'),
    applyReportBox: document.getElementById('p4-apply-report'),

    inputDescription: document.getElementById('p4-overrides-description'),
    overridesSummaryBadge: document.getElementById('p4-overrides-summary-badge'),
    btnExportJson: document.getElementById('p4-btn-export-json'),
    btnCopyJson: document.getElementById('p4-btn-copy-json'),
    btnValidateCli: document.getElementById('p4-btn-validate-cli'),
    btnClearAllOverrides: document.getElementById('p4-btn-clear-all-overrides'),
    importDropZone: document.getElementById('p4-import-drop-zone'),
    inputImportJson: document.getElementById('p4-input-import-json'),
    validationResultBox: document.getElementById('p4-validation-result'),
    jsonPreview: document.getElementById('p4-overrides-json-preview'),
  };

  let presetsConfig = null;
  let showChains = false;
  let showColliders = false;
  let userToggledChainsManually = false;
  let treeViewMode = 'tree_candidates';
  let treeSearchQuery = '';
  let activeCategoryFilter = 'all';

  let inspectData = {
    sourceKey: 'none',
    sourceLabel: '',
    vrmVersion: 'none',
    fromCore: false,
    nodes: [],
    chains: [],
    chainByRoot: new Map(),
    nodeNameToChain: new Map(),
    existingSpringsCount: 0,
    collidersCount: 0,
    coreReport: null,
  };

  let selectedRootName = null;
  let selectedParamCategory = 'hair';
  let lastApplyResult = null;
  let lastValidationReport = null;

  const overridesState = {
    description: '',
    chainOverrides: {},
    presetOverrides: {},
    keywordOverrides: {},
    preservedExtraExpressionKeys: {},
    preservedUnsupportedSections: {},
  };

  function getBounds() {
    return presetsConfig?.bounds || DEFAULT_SPRINGBONE_BOUNDS;
  }

  function getDefaultPresetsMap() {
    return presetsConfig?.presets || DEFAULT_SPRINGBONE_PRESETS;
  }

  function getCategoryDefaultPreset(catId) {
    const map = getDefaultPresetsMap();
    return map[catId] || DEFAULT_SPRINGBONE_PRESETS[catId] || DEFAULT_SPRINGBONE_PRESETS.hair;
  }

  async function initPresetsConfig() {
    try {
      presetsConfig = await loadSpringbonePresetsConfig('./py-core/rules/springbone_presets.json');
      renderParamSliders();
      syncAllViewportsOverlay();
    } catch {
      // Fallback constants remain active
    }
  }

  function resolveModelSource() {
    const pref = el.selectSource?.value || 'auto';
    const pkg = getActivePackage();
    const after = getLastAfterModel();

    const makeBefore = () => {
      if (!pkg || (pkg.kind !== 'vrm' && pkg.kind !== 'gltf-json')) return null;
      return {
        key: 'before',
        name: pkg.name,
        bytes: pkg.primaryFile.bytes,
        kind: pkg.kind,
        label: `Before (${pkg.name})`,
      };
    };
    const makeAfter = () => {
      if (!after || !after.bytes) return null;
      return {
        key: 'after',
        name: after.name,
        bytes: after.bytes,
        kind: after.kind,
        label: `After (${after.name})`,
      };
    };

    if (pref === 'before') return makeBefore();
    if (pref === 'after') return makeAfter() || makeBefore();
    return makeAfter() || makeBefore();
  }

  function getEffectiveCategoryForChain(chain) {
    if (!chain) return 'unclassified';
    const ov = overridesState.chainOverrides[chain.rootBoneName];
    if (ov) return ov;
    if (chain.autoCategory) return chain.autoCategory;
    if (chain.source === 'excluded' && chain.exclusionReason === 'override_excluded') {
      return CHAIN_OVERRIDE_EXCLUDE;
    }
    return 'unclassified';
  }

  function buildCurrentOverridesObject({ includeEmptySpringboneSection = false } = {}) {
    const exprCandidates =
      typeof getPhase3ExpressionCandidates === 'function'
        ? getPhase3ExpressionCandidates()
        : {};
    const src = resolveModelSource();
    const fallbackDesc = src
      ? `Himorogi Web Viewer overrides (${src.name})`
      : 'Himorogi Web Viewer overrides';
    return buildHimorogiOverridesJson({
      description: overridesState.description || fallbackDesc,
      chainOverrides: overridesState.chainOverrides,
      presetOverrides: overridesState.presetOverrides,
      keywordOverrides: overridesState.keywordOverrides,
      expressionWeightAdjustments: exprCandidates,
      preservedExtraExpressionKeys: overridesState.preservedExtraExpressionKeys,
      preservedUnsupportedSections: overridesState.preservedUnsupportedSections,
      bounds: getBounds(),
      includeEmptySpringboneSection,
    });
  }

  function buildCurrentOverridesJsonString({ includeEmptySpringboneSection = false } = {}) {
    const obj = buildCurrentOverridesObject({ includeEmptySpringboneSection });
    return JSON.stringify(obj, null, 2) + '\n';
  }

  function notifyOverridesUpdated() {
    renderOverridesJsonPreview();
    renderChainOverridesChips();
    renderLegendBar();
    renderPipelineOverridesBanner();
    syncAllViewportsOverlay();
    if (typeof onOverridesChanged === 'function') {
      onOverridesChanged(buildCurrentOverridesObject());
    }
  }

  function buildChainsFromCoreInspect(res) {
    const chains = [];
    const seenRoots = new Set();
    const core = res.coreReport || {};
    const noEx = res.coreReportNoExisting || null;

    for (const sp of core.generated_springs || []) {
      const rootName = sp.node_names?.[0] || sp.name;
      if (!rootName || seenRoots.has(rootName)) continue;
      seenRoots.add(rootName);
      const j0 = sp.joints_generated?.[0] || {};
      chains.push({
        id: `gen:${rootName}`,
        rootBoneName: rootName,
        name: sp.name || rootName,
        source: 'generated',
        autoCategory: sp.category || null,
        matchMethod: sp.match_method || 'core',
        matchedKeywords: sp.matched_keywords || [],
        anchorHumanoidBone: sp.anchor_humanoid_bone || null,
        nodeNames: Array.isArray(sp.node_names) ? sp.node_names : [rootName],
        nodes: Array.isArray(sp.nodes) ? sp.nodes : [],
        jointCount: sp.joint_count || (sp.node_names?.length ?? 1),
        chainLengthM: sp.chain_length_m ?? null,
        lengthTier: sp.length_tier || null,
        rationale: sp.rationale || '',
        rootSettings: {
          stiffness: j0.stiffness,
          gravityPower: j0.gravityPower,
          dragForce: j0.dragForce,
          hitRadius: j0.hitRadius,
        },
      });
    }

    if (noEx) {
      for (const sp of noEx.generated_springs || []) {
        const rootName = sp.node_names?.[0] || sp.name;
        if (!rootName || seenRoots.has(rootName)) continue;
        seenRoots.add(rootName);
        const j0 = sp.joints_generated?.[0] || {};
        chains.push({
          id: `existing:${rootName}`,
          rootBoneName: rootName,
          name: sp.name || rootName,
          source: 'existing',
          autoCategory: sp.category || null,
          matchMethod: sp.match_method || 'core_existing',
          matchedKeywords: sp.matched_keywords || [],
          anchorHumanoidBone: sp.anchor_humanoid_bone || null,
          nodeNames: Array.isArray(sp.node_names) ? sp.node_names : [rootName],
          nodes: Array.isArray(sp.nodes) ? sp.nodes : [],
          jointCount: sp.joint_count || (sp.node_names?.length ?? 1),
          chainLengthM: sp.chain_length_m ?? null,
          lengthTier: sp.length_tier || null,
          rationale: `[既存SpringBone] ${sp.rationale || ''}`,
          rootSettings: {
            stiffness: j0.stiffness,
            gravityPower: j0.gravityPower,
            dragForce: j0.dragForce,
            hitRadius: j0.hitRadius,
          },
        });
      }
    }

    const excludedPool = [...(core.excluded_chains || []), ...(noEx?.excluded_chains || [])];
    const interestingExclusionReasons = new Set([
      'override_excluded',
      'unclassified_chain',
      'existing_spring_overlap',
      'category_filtered_out',
    ]);
    for (const ex of excludedPool) {
      const rootName = ex.node_names?.[0] || ex.name;
      if (!rootName || seenRoots.has(rootName)) continue;
      if (!interestingExclusionReasons.has(ex.exclusion_reason)) continue;
      if ((ex.joint_count || ex.node_names?.length || 0) < 2) continue;
      seenRoots.add(rootName);

      chains.push({
        id: `excl:${rootName}`,
        rootBoneName: rootName,
        name: rootName,
        source: ex.exclusion_reason === 'existing_spring_overlap' ? 'existing' : 'excluded',
        exclusionReason: ex.exclusion_reason,
        exclusionLabelJa: ex.exclusion_label_ja || ex.exclusion_reason,
        autoCategory: ex.previous_category || ex.detected_category || null,
        matchMethod: ex.exclusion_reason,
        matchedKeywords: [],
        anchorHumanoidBone: ex.anchor_humanoid_bone || null,
        nodeNames: Array.isArray(ex.node_names) ? ex.node_names : [rootName],
        nodes: Array.isArray(ex.nodes) ? ex.nodes : [],
        jointCount: ex.joint_count || (ex.node_names?.length ?? 1),
        chainLengthM: null,
        lengthTier: null,
        rationale: ex.reason_detail || ex.exclusion_label_ja || '',
        rootSettings: null,
      });
    }

    return chains;
  }

  function rebuildInspectMaps(chains) {
    const chainByRoot = new Map();
    const nodeNameToChain = new Map();
    for (const ch of chains) {
      chainByRoot.set(ch.rootBoneName, ch);
      for (const nm of ch.nodeNames || [ch.rootBoneName]) {
        if (!nodeNameToChain.has(nm)) {
          nodeNameToChain.set(nm, ch);
        }
      }
    }
    inspectData.chains = chains;
    inspectData.chainByRoot = chainByRoot;
    inspectData.nodeNameToChain = nodeNameToChain;
  }

  function refreshRuntimeFallbackInspect() {
    const src = resolveModelSource();
    const pane =
      src?.key === 'after' && comparison.rightPane.sessionInfo?.kind === 'vrm'
        ? comparison.rightPane
        : comparison.leftPane.sessionInfo?.kind === 'vrm'
          ? comparison.leftPane
          : comparison.rightPane.sessionInfo?.kind === 'vrm'
            ? comparison.rightPane
            : null;

    if (!pane) {
      inspectData = {
        sourceKey: src?.key || 'none',
        sourceLabel: src?.label || '',
        vrmVersion: 'none',
        fromCore: false,
        nodes: [],
        chains: [],
        chainByRoot: new Map(),
        nodeNameToChain: new Map(),
        existingSpringsCount: 0,
        collidersCount: 0,
        coreReport: null,
      };
      return;
    }

    const rt = pane.getSpringBoneRuntimeInspectInfo(presetsConfig);
    if (!rt) return;

    inspectData = {
      sourceKey: src?.key || 'before',
      sourceLabel: src?.label || pane.sessionInfo?.label || '',
      vrmVersion: pane.sessionInfo?.metaVersion || '1.0',
      fromCore: false,
      nodes: rt.nodes || [],
      chains: [],
      chainByRoot: new Map(),
      nodeNameToChain: new Map(),
      existingSpringsCount: (rt.runtimeChains || []).length,
      collidersCount: rt.colliderCount || 0,
      coreReport: null,
    };
    rebuildInspectMaps(rt.runtimeChains || []);
  }

  function syncAllViewportsOverlay() {
    const enrichedChains = inspectData.chains.map((ch) => ({
      ...ch,
      effectiveCategory: getEffectiveCategoryForChain(ch),
    }));

    const overlayState = {
      showChains,
      showColliders,
      chainsMeta: enrichedChains,
      selectedRootName,
      presetOverrides: overridesState.presetOverrides,
      defaultPresets: getDefaultPresetsMap(),
      bounds: getBounds(),
      chainOverrides: overridesState.chainOverrides,
      applyLivePhysics: true,
    };

    comparison.applySpringBoneOverlay(overlayState, 'both');

    if (el.chkShowChains) el.chkShowChains.checked = showChains;
    if (el.chkToolbarChains) el.chkToolbarChains.checked = showChains;
    if (el.chkShowColliders) el.chkShowColliders.checked = showColliders;
    if (el.chkToolbarColliders) el.chkToolbarColliders.checked = showColliders;
  }
  async function runCoreInspect({ silent = false } = {}) {
    const src = resolveModelSource();
    if (!src) {
      if (!silent) {
        setStatus(el.statusLine, 'VRM / GLB / glTF JSON モデルを読み込んでください。', 'warn');
      }
      return;
    }
    if (isBusy()) return;

    setBusy(true);
    refreshButtonsState();
    setStatus(
      el.statusLine,
      `Pyodide Worker で SpringBone チェーン分類とボーン階層を解析中 (${src.label})... 3D 描画は継続します`,
      'warn'
    );

    try {
      const curOv = buildCurrentOverridesObject();
      const res = await callWorker('inspect-springbone', {
        inputName: src.name,
        inputBytes: src.bytes,
        overridesObj: hasSpringBoneOverrides(curOv) ? curOv : null,
      });

      const chains = buildChainsFromCoreInspect(res);
      inspectData = {
        sourceKey: src.key,
        sourceLabel: src.label,
        vrmVersion: res.vrmVersion || 'none',
        fromCore: true,
        nodes: res.nodes || [],
        chains: [],
        chainByRoot: new Map(),
        nodeNameToChain: new Map(),
        existingSpringsCount: (res.existingSpringsV1 || 0) + (res.existingSpringsV0 || 0),
        collidersCount: (res.existingCollidersV1 || 0) + (res.existingColliderGroupsV0 || 0),
        coreReport: res.coreReport || null,
      };
      rebuildInspectMaps(chains);

      if (selectedRootName && !inspectData.chainByRoot.has(selectedRootName)) {
        selectedRootName = chains[0]?.rootBoneName || null;
      } else if (!selectedRootName && chains.length > 0) {
        selectedRootName = chains[0].rootBoneName;
      }

      const byCatCount = {};
      for (const ch of chains) {
        const eff = getEffectiveCategoryForChain(ch);
        byCatCount[eff] = (byCatCount[eff] || 0) + 1;
      }
      const catSummary = Object.entries(byCatCount)
        .map(([k, v]) => `${getCategoryStyle(k).shortJa}:${v}`)
        .join(' / ');

      setStatus(
        el.statusLine,
        `解析完了 (${src.label}, ${res.execMs}ms, VRM ${res.vrmVersion}): ` +
          `検出チェーン ${chains.length} 本 (${catSummary || '0本'}), ボーン ${inspectData.nodes.length} 個, コライダ ${inspectData.collidersCount} 個`,
        'ok'
      );

      renderAllPhase4UI();
    } catch (err) {
      setStatus(
        el.statusLine,
        `SpringBone 解析エラー: ${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    } finally {
      setBusy(false);
      refreshButtonsState();
    }
  }

  async function runApplyOverridesInWorker() {
    const src = resolveModelSource();
    if (!src) {
      setStatus(el.statusLine, 'VRM / GLB / glTF JSON モデルを読み込んでください。', 'warn');
      return;
    }
    if (isBusy()) return;

    const overridesObj = buildCurrentOverridesObject({ includeEmptySpringboneSection: true });
    const clientCheck = validateOverridesClient(overridesObj, presetsConfig);
    if (!clientCheck.valid) {
      setStatus(el.statusLine, `上書き JSON 検証エラー: ${clientCheck.error}`, 'err');
      return;
    }

    const replaceExisting = Boolean(el.chkReplaceExisting?.checked);
    setBusy(true);
    refreshButtonsState();
    setStatus(
      el.statusLine,
      `Pyodide Worker で himorogi_overrides を適用して SpringBone 再生成 + Verify 実行中 (${src.label})... 3D 描画は継続します`,
      'warn'
    );

    try {
      const res = await callWorker('apply-springbone-overrides', {
        inputName: src.name,
        inputBytes: src.bytes,
        overridesObj,
        replaceExistingSprings: replaceExisting,
        runAutoVerify: true,
      });

      const sbReport = res.springboneReportJson ? JSON.parse(res.springboneReportJson) : null;
      const verifyReport = res.verifyReportJson ? JSON.parse(res.verifyReportJson) : null;
      const overridesJsonStr = JSON.stringify(overridesObj, null, 2) + '\n';

      lastApplyResult = {
        inputName: src.name,
        outputExt: res.outputExt,
        outputProduced: res.outputProduced,
        outputBytes: res.outputBytes,
        springboneReport: sbReport,
        springboneReportJson: res.springboneReportJson,
        springboneReportText: res.springboneReportText,
        verifyReport,
        verifyReportJson: res.verifyReportJson,
        verifyReportText: res.verifyReportText,
        overridesJsonStr,
        replacedExistingSprings: res.replacedExistingSprings || 0,
        execMs: res.execMs,
      };

      if (res.outputProduced && res.outputBytes) {
        const stem = getBaseStem(src.name);
        const outName = `${stem}_springbone_overrides${res.outputExt}`;
        const outKind = res.outputExt === '.vrm' || res.outputExt === '.glb' ? 'vrm' : 'gltf-json';
        await setLastAfterModel({
          name: outName,
          bytes: res.outputBytes,
          kind: outKind,
          label: 'SpringBone 上書き適用後',
        });
      }

      const s = sbReport?.summary || {};
      const ovSum = sbReport?.overrides_applied?.summary || {};
      const vOk = verifyReport?.summary?.ok;
      const verifyTag = verifyReport
        ? vOk
          ? `Verify: OK (${verifyReport.summary.total_checks}チェック)`
          : `Verify: ISSUE (破損参照 ${verifyReport.summary.total_broken_refs})`
        : res.verifyError
          ? `Verify失敗: ${res.verifyError}`
          : 'Verify未実行';

      renderApplyReportBox(lastApplyResult);

      setStatus(
        el.statusLine,
        `SpringBone 上書き適用完了 (${res.execMs}ms): 生成=${s.springs_generated ?? 0}本 / 合計=${s.springs_total_after ?? 0}本` +
          ` (chain適用=${ovSum.chain_overrides_applied ?? 0}, 除外=${ovSum.chain_overrides_excluded ?? 0}, パラメータ上書き=${ovSum.preset_overrides_count ?? 0}) | ${verifyTag}`,
        vOk === false ? 'warn' : 'ok'
      );

      syncAllViewportsOverlay();
    } catch (err) {
      setStatus(
        el.statusLine,
        `SpringBone 上書き適用エラー: ${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    } finally {
      setBusy(false);
      refreshButtonsState();
    }
  }

  async function runCliValidationInWorker(rawJsonText = null) {
    if (isBusy()) return null;
    const text = rawJsonText ?? buildCurrentOverridesJsonString({ includeEmptySpringboneSection: true });

    setBusy(true);
    refreshButtonsState();
    setStatus(el.statusLine, 'Pyodide Worker で himorogi_overrides.py 検証を実行中...', 'warn');

    try {
      const res = await callWorker('validate-overrides', {
        overridesInput: text,
      });
      lastValidationReport = res;
      renderValidationResultBox(res);
      setStatus(
        el.statusLine,
        res.valid
          ? `CLI 互換検証 OK (himorogi_overrides.py, ${res.execMs}ms) — CLI へそのまま戻して使用できます`
          : `CLI 互換検証 NG (${res.execMs}ms): ${res.error}`,
        res.valid ? 'ok' : 'err'
      );
      return res;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      lastValidationReport = { valid: false, error: msg, reportText: `Error: ${msg}\n` };
      renderValidationResultBox(lastValidationReport);
      setStatus(el.statusLine, `検証実行エラー: ${msg}`, 'err');
      return lastValidationReport;
    } finally {
      setBusy(false);
      refreshButtonsState();
    }
  }

  function exportOverridesJsonFile() {
    const jsonStr = buildCurrentOverridesJsonString({ includeEmptySpringboneSection: true });
    const src = resolveModelSource();
    const stem = src ? getBaseStem(src.name) : 'himorogi';
    const blob = new Blob([jsonStr], { type: 'application/json;charset=utf-8' });
    triggerBlobDownload(blob, `${stem}_himorogi_overrides.json`);
    setStatus(
      el.statusLine,
      `上書き JSON を書き出しました: ${stem}_himorogi_overrides.json (schema_version: 1 / himorogi_overrides 互換)`,
      'ok'
    );
  }

  async function copyOverridesJsonToClipboard() {
    const jsonStr = buildCurrentOverridesJsonString({ includeEmptySpringboneSection: true });
    try {
      await navigator.clipboard.writeText(jsonStr);
      setStatus(el.statusLine, '上書き JSON をクリップボードにコピーしました。', 'ok');
    } catch {
      setStatus(el.statusLine, 'クリップボードコピーに失敗しました。「書き出し」から保存してください。', 'warn');
    }
  }

  async function importOverridesFromText(rawText, sourceName = 'overrides.json') {
    const clientVal = validateOverridesClient(rawText, presetsConfig);
    if (!clientVal.valid) {
      lastValidationReport = {
        valid: false,
        error: clientVal.error,
        reportText: `Source: ${sourceName}\nStatus: INVALID\nError: ${clientVal.error}\n`,
      };
      renderValidationResultBox(lastValidationReport);
      setStatus(el.statusLine, `上書き JSON 読込エラー (${sourceName}): ${clientVal.error}`, 'err');
      return false;
    }

    const extracted = extractEditorStateFromOverrides(clientVal.parsed, getBounds());
    overridesState.description = extracted.description;
    overridesState.chainOverrides = extracted.chainOverrides;
    overridesState.presetOverrides = extracted.presetOverrides;
    overridesState.keywordOverrides = extracted.keywordOverrides;
    overridesState.preservedExtraExpressionKeys = extracted.preservedExtraExpressionKeys;
    overridesState.preservedUnsupportedSections = extracted.preservedUnsupportedSections;

    if (el.inputDescription) {
      el.inputDescription.value = overridesState.description;
    }

    if (typeof setPhase3ExpressionCandidates === 'function') {
      setPhase3ExpressionCandidates(extracted.expressionWeightAdjustments, {
        applyToViewports: true,
      });
    }

    if (!userToggledChainsManually) {
      showChains = true;
    }

    const importedPresetCats = Object.keys(overridesState.presetOverrides);
    if (importedPresetCats.length > 0 && !overridesState.presetOverrides[selectedParamCategory]) {
      selectedParamCategory = importedPresetCats[0];
    }

    renderAllPhase4UI();
    notifyOverridesUpdated();

    if (!isBusy()) {
      const pyVal = await runCliValidationInWorker(rawText);
      if (pyVal?.valid) {
        const sum = summarizeOverrides(buildCurrentOverridesObject());
        setStatus(
          el.statusLine,
          `上書き JSON を読み込み・CLI検証 OK (${sourceName}): ` +
            `チェーン上書き=${sum.chainTotal}件 (付け替え:${sum.chainReassignCount}, 対象外:${sum.chainExcludeCount}) / ` +
            `パラメータ=${sum.presetParamCount}項目 / 表情=${sum.expressionAdjustmentsCount}件 — ` +
            `「上書きを適用して SpringBone 再生成」で VRM に反映できます`,
          'ok'
        );
      }
    } else {
      const sum = summarizeOverrides(buildCurrentOverridesObject());
      setStatus(
        el.statusLine,
        `上書き JSON を読み込みました (${sourceName}): チェーン=${sum.chainTotal}件 / パラメータ=${sum.presetParamCount}項目 / 表情=${sum.expressionAdjustmentsCount}件`,
        'ok'
      );
    }
    return true;
  }

  async function importOverridesFromFile(file) {
    if (!file) return;
    try {
      const text = await file.text();
      await importOverridesFromText(text, file.name);
    } catch (err) {
      setStatus(
        el.statusLine,
        `ファイル読込エラー (${file.name}): ${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    }
  }

  function downloadPhase4Zip() {
    if (!lastApplyResult) return;
    const stem = getBaseStem(lastApplyResult.inputName);
    const files = [];
    if (lastApplyResult.outputProduced && lastApplyResult.outputBytes) {
      files.push({
        name: `${stem}_springbone_overrides${lastApplyResult.outputExt}`,
        data: lastApplyResult.outputBytes,
      });
    }
    if (lastApplyResult.springboneReportJson) {
      files.push({ name: 'springbone_report.json', data: lastApplyResult.springboneReportJson });
    }
    if (lastApplyResult.springboneReportText) {
      files.push({ name: 'springbone_report.txt', data: lastApplyResult.springboneReportText });
    }
    if (lastApplyResult.verifyReportJson) {
      files.push({ name: 'verify_report.json', data: lastApplyResult.verifyReportJson });
    }
    if (lastApplyResult.verifyReportText) {
      files.push({ name: 'verify_report.txt', data: lastApplyResult.verifyReportText });
    }
    files.push({
      name: 'himorogi_overrides.json',
      data: lastApplyResult.overridesJsonStr || buildCurrentOverridesJsonString({ includeEmptySpringboneSection: true }),
    });
    const blob = createZipBlob(files);
    triggerBlobDownload(blob, `himorogi_${stem}_springbone_overrides.zip`);
  }

  function selectChainByRootName(rootName, { scrollIntoTree = false, activateTab = false } = {}) {
    if (!rootName) return;
    const mapped = inspectData.chainByRoot.get(rootName) || inspectData.nodeNameToChain.get(rootName);
    selectedRootName = mapped ? mapped.rootBoneName : rootName;

    const effCat = mapped
      ? getEffectiveCategoryForChain(mapped)
      : overridesState.chainOverrides[selectedRootName] || null;
    if (effCat && VALID_SPRINGBONE_CATEGORY_SET.has(effCat)) {
      selectedParamCategory = effCat;
      if (el.selectParamCategory) el.selectParamCategory.value = selectedParamCategory;
    }

    if (activateTab && typeof onActivateSpringboneTab === 'function') {
      onActivateSpringboneTab();
    }

    renderSelectedChainInspector();
    renderParamSliders();
    renderBoneTree();
    syncAllViewportsOverlay();

    if (scrollIntoTree && el.treeContainer) {
      const safeEsc = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
        ? CSS.escape(selectedRootName)
        : selectedRootName.replace(/["\\]/g, '\\$&');
      const targetRow = el.treeContainer.querySelector(`[data-p4-select-root="${safeEsc}"]`);
      if (targetRow) {
        targetRow.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      }
    }
  }

  function setSelectedChainOverride(targetCategoryOrNull) {
    if (!selectedRootName) return;
    if (!targetCategoryOrNull) {
      delete overridesState.chainOverrides[selectedRootName];
    } else {
      overridesState.chainOverrides[selectedRootName] = targetCategoryOrNull;
      if (VALID_SPRINGBONE_CATEGORY_SET.has(targetCategoryOrNull)) {
        selectedParamCategory = targetCategoryOrNull;
        if (el.selectParamCategory) el.selectParamCategory.value = selectedParamCategory;
      }
    }
    renderSelectedChainInspector();
    renderParamSliders();
    renderBoneTree();
    notifyOverridesUpdated();
  }

  function setCategoryParamOverride(catId, paramKey, rawValue) {
    if (!VALID_SPRINGBONE_CATEGORY_SET.has(catId)) return;
    const clamped = clampParam(paramKey, rawValue, getBounds());
    const defVal = Number(getCategoryDefaultPreset(catId)[paramKey]);
    if (!overridesState.presetOverrides[catId]) {
      overridesState.presetOverrides[catId] = {};
    }
    if (Math.abs(clamped - defVal) < 1e-6) {
      delete overridesState.presetOverrides[catId][paramKey];
      if (Object.keys(overridesState.presetOverrides[catId]).length === 0) {
        delete overridesState.presetOverrides[catId];
      }
    } else {
      overridesState.presetOverrides[catId][paramKey] = clamped;
    }
    updateParamSliderReadout(catId, paramKey, clamped);
    notifyOverridesUpdated();
  }
  function refreshButtonsState() {
    const busy = isBusy();
    const src = resolveModelSource();
    if (el.btnInspectCore) el.btnInspectCore.disabled = busy || !src;
    if (el.btnApplyWorker) el.btnApplyWorker.disabled = busy || !src;
    if (el.btnValidateCli) el.btnValidateCli.disabled = busy;
    if (el.btnDownloadP4Zip) el.btnDownloadP4Zip.disabled = !lastApplyResult;
  }

  function renderLegendBar() {
    if (!el.legendBar) return;
    const counts = {};
    for (const ch of inspectData.chains) {
      const eff = getEffectiveCategoryForChain(ch);
      counts[eff] = (counts[eff] || 0) + 1;
    }

    const items = [
      { id: 'all', shortJa: `すべて (${inspectData.chains.length})`, colorHex: '#e2e8f0' },
      ...SPRINGBONE_CATEGORIES.map((c) => ({
        id: c.id,
        shortJa: `${c.shortJa} (${counts[c.id] || 0})`,
        colorHex: c.colorHex,
      })),
      {
        id: CHAIN_OVERRIDE_EXCLUDE,
        shortJa: `対象外 (${counts[CHAIN_OVERRIDE_EXCLUDE] || 0})`,
        colorHex: getCategoryStyle(CHAIN_OVERRIDE_EXCLUDE).colorHex,
      },
      {
        id: 'unclassified',
        shortJa: `未分類 (${counts.unclassified || 0})`,
        colorHex: getCategoryStyle('unclassified').colorHex,
      },
    ];

    el.legendBar.innerHTML = items
      .map(
        (it) =>
          `<button type="button" class="p4-legend-chip ${activeCategoryFilter === it.id ? 'active' : ''}" data-p4-cat-filter="${escapeHtml(it.id)}">` +
          `<span class="p4-color-dot" style="background:${escapeHtml(it.colorHex)}"></span>` +
          `<span>${escapeHtml(it.shortJa)}</span>` +
          `</button>`
      )
      .join('');
  }

  function renderExistingNotice() {
    if (!el.existingNotice) return;
    if (inspectData.vrmVersion === '0.x') {
      el.existingNotice.hidden = false;
      el.existingNotice.innerHTML =
        '<strong>ℹ VRM 0.x モデルを検出:</strong> Himorogi コアの <code>convert_springbone</code> は VRM 1.0 (<code>VRMC_springBone</code>) 出力向けです。' +
        '先に「パイプライン変換 (<code>vrm0-to-vrm1-full</code>)」または「個別段 (<code>version</code>)」で VRM 1.0 化した After モデルを対象にすると SpringBone 再生成をそのまま確認できます。';
      return;
    }
    if (inspectData.existingSpringsCount > 0) {
      el.existingNotice.hidden = false;
      el.existingNotice.innerHTML =
        `<strong>ℹ 既存 SpringBone 検出 (${inspectData.existingSpringsCount} 本):</strong> ` +
        'Himorogi コア既定は既存スプリングを保護（<code>existing_spring_overlap</code> で上書きスキップ）します。' +
        '既存スプリング付きモデル上で付け替え・対象外・パラメータ変更を After VRM へ反映したい場合は、右下の「既存 springs を置き換えて再生成」をチェックしてください（コライダは常に保護されます）。';
      return;
    }
    el.existingNotice.hidden = true;
    el.existingNotice.textContent = '';
  }

  function renderBoneTree() {
    if (!el.treeContainer) return;
    const query = treeSearchQuery.trim().toLowerCase();

    for (const btn of el.treeModeButtons) {
      btn.classList.toggle('active', btn.dataset.p4TreeMode === treeViewMode);
    }

    if (treeViewMode === 'chains') {
      const filtered = inspectData.chains.filter((ch) => {
        const eff = getEffectiveCategoryForChain(ch);
        if (activeCategoryFilter !== 'all' && eff !== activeCategoryFilter) return false;
        if (!query) return true;
        return (
          ch.rootBoneName.toLowerCase().includes(query) ||
          (ch.anchorHumanoidBone || '').toLowerCase().includes(query) ||
          eff.toLowerCase().includes(query)
        );
      });

      if (el.treeCountBadge) {
        el.treeCountBadge.textContent = `${filtered.length} / ${inspectData.chains.length} チェーン`;
      }

      if (filtered.length === 0) {
        el.treeContainer.innerHTML =
          '<div class="small muted-txt p4-empty-msg">該当する揺れものチェーンがありません（モデル読込後に「Pyodide でチェーン分類を解析」を実行してください）。</div>';
        return;
      }

      el.treeContainer.innerHTML = filtered
        .map((ch) => {
          const eff = getEffectiveCategoryForChain(ch);
          const style = getCategoryStyle(eff);
          const isSel = selectedRootName === ch.rootBoneName;
          const hasOv = Boolean(overridesState.chainOverrides[ch.rootBoneName]);
          return (
            `<div class="p4-tree-row selectable ${isSel ? 'selected' : ''} ${eff === CHAIN_OVERRIDE_EXCLUDE ? 'excluded' : ''}" data-p4-select-root="${escapeHtml(ch.rootBoneName)}">` +
            `<span class="p4-color-dot" style="background:${escapeHtml(style.colorHex)}"></span>` +
            `<span class="p4-bone-name mono">${escapeHtml(ch.rootBoneName)}</span>` +
            `<span class="p4-cat-pill" style="border-color:${escapeHtml(style.colorHex)};color:${escapeHtml(style.colorHex)}">${escapeHtml(style.shortJa)}</span>` +
            (hasOv ? '<span class="p4-ov-tag">上書き</span>' : '') +
            `<span class="p4-meta-mini mono">${ch.jointCount}j${ch.anchorHumanoidBone ? ` · ${escapeHtml(ch.anchorHumanoidBone)}` : ''}</span>` +
            `</div>`
          );
        })
        .join('');
      return;
    }

    const nodes = inspectData.nodes || [];
    if (nodes.length === 0) {
      if (el.treeCountBadge) el.treeCountBadge.textContent = '0 ノード';
      el.treeContainer.innerHTML =
        '<div class="small muted-txt p4-empty-msg">モデルを読み込むとボーン階層ツリーが表示されます。</div>';
      return;
    }

    const chainRootsByIdx = new Map();
    const chainMemberByIdx = new Map();
    for (const n of nodes) {
      const rootCh = inspectData.chainByRoot.get(n.name);
      if (rootCh) chainRootsByIdx.set(n.index, rootCh);
      const memCh = inspectData.nodeNameToChain.get(n.name);
      if (memCh) chainMemberByIdx.set(n.index, memCh);
    }

    const keepIdx = new Set();
    const addWithAncestors = (idx) => {
      let cur = idx;
      let guard = 0;
      while (cur >= 0 && cur < nodes.length && !keepIdx.has(cur) && guard < 128) {
        keepIdx.add(cur);
        cur = nodes[cur].parent;
        guard += 1;
      }
    };

    for (const n of nodes) {
      const ch = chainRootsByIdx.get(n.index) || chainMemberByIdx.get(n.index);
      const eff = ch ? getEffectiveCategoryForChain(ch) : null;
      const matchesCat =
        activeCategoryFilter === 'all' || (eff !== null && eff === activeCategoryFilter);
      const matchesQuery =
        !query ||
        n.name.toLowerCase().includes(query) ||
        (n.humanoidBone || '').toLowerCase().includes(query) ||
        (eff || '').toLowerCase().includes(query);

      if (treeViewMode === 'tree_all') {
        if (matchesCat && matchesQuery) addWithAncestors(n.index);
      } else if (ch && matchesCat && matchesQuery) {
        addWithAncestors(n.index);
      }
    }

    if (keepIdx.size === 0 && treeViewMode === 'tree_candidates' && !query && activeCategoryFilter === 'all') {
      for (const n of nodes) {
        if (n.humanoidBone) addWithAncestors(n.index);
      }
    }

    const rowsHtml = [];
    const roots = nodes.filter((n) => n.parent < 0 && keepIdx.has(n.index));
    const walk = (nodeIdx, depth) => {
      const n = nodes[nodeIdx];
      if (!n || !keepIdx.has(nodeIdx)) return;

      const rootCh = chainRootsByIdx.get(nodeIdx);
      const memCh = chainMemberByIdx.get(nodeIdx);
      const eff = rootCh
        ? getEffectiveCategoryForChain(rootCh)
        : memCh
          ? getEffectiveCategoryForChain(memCh)
          : overridesState.chainOverrides[n.name] || null;
      const style = eff ? getCategoryStyle(eff) : null;

      const selectableRoot = rootCh
        ? rootCh.rootBoneName
        : memCh
          ? memCh.rootBoneName
          : !n.humanoidBone && (n.children?.length || 0) > 0
            ? n.name
            : null;
      const isSel = Boolean(selectableRoot && selectedRootName === selectableRoot && (rootCh || !memCh));
      const isChainMemberSel = Boolean(memCh && selectedRootName === memCh.rootBoneName && !rootCh);
      const hasOv = Boolean(rootCh && overridesState.chainOverrides[rootCh.rootBoneName]) ||
        Boolean(!memCh && overridesState.chainOverrides[n.name]);

      const padPx = Math.min(depth * 14, 140);
      const dotHtml = style
        ? `<span class="p4-color-dot" style="background:${escapeHtml(style.colorHex)}"></span>`
        : '<span class="p4-tree-bullet">·</span>';
      const humBadge = n.humanoidBone
        ? `<span class="p4-hum-tag">${escapeHtml(n.humanoidBone)}</span>`
        : '';
      const catBadge = rootCh && style
        ? `<span class="p4-cat-pill" style="border-color:${escapeHtml(style.colorHex)};color:${escapeHtml(style.colorHex)}">${escapeHtml(style.shortJa)} (${rootCh.jointCount}j)</span>`
        : !memCh && overridesState.chainOverrides[n.name] && style
          ? `<span class="p4-cat-pill" style="border-color:${escapeHtml(style.colorHex)};color:${escapeHtml(style.colorHex)}">${escapeHtml(style.shortJa)}</span>`
          : '';
      const ovTag = hasOv ? '<span class="p4-ov-tag">上書き</span>' : '';

      const rowCls = [
        'p4-tree-row',
        isSel ? 'selected' : '',
        isChainMemberSel ? 'member-selected' : '',
        rootCh ? 'is-chain-root' : '',
        eff === CHAIN_OVERRIDE_EXCLUDE ? 'excluded' : '',
        selectableRoot ? 'selectable' : 'non-selectable',
      ]
        .filter(Boolean)
        .join(' ');

      const dataAttr = selectableRoot ? ` data-p4-select-root="${escapeHtml(selectableRoot)}"` : '';
      rowsHtml.push(
        `<div class="${rowCls}" style="padding-left:${padPx + 8}px"${dataAttr}>` +
          dotHtml +
          `<span class="p4-bone-name mono">${escapeHtml(n.name)}</span>` +
          humBadge +
          catBadge +
          ovTag +
          `</div>`
      );

      for (const chIdx of n.children || []) {
        if (keepIdx.has(chIdx)) walk(chIdx, depth + 1);
      }
    };

    for (const r of roots) {
      walk(r.index, 0);
    }

    if (el.treeCountBadge) {
      el.treeCountBadge.textContent = `${rowsHtml.length} ノード表示 / チェーン ${inspectData.chains.length} 本`;
    }

    el.treeContainer.innerHTML =
      rowsHtml.length > 0
        ? rowsHtml.join('')
        : '<div class="small muted-txt p4-empty-msg">検索条件に一致するボーンがありません。</div>';
  }

  function renderSelectedChainInspector() {
    if (!el.selectedSummary || !el.selectedDetail) return;

    const chain = selectedRootName ? inspectData.chainByRoot.get(selectedRootName) : null;
    const currentOv = selectedRootName ? overridesState.chainOverrides[selectedRootName] || null : null;

    if (!selectedRootName) {
      el.selectedSummary.innerHTML = '<span class="muted-txt">チェーン未選択 — 3D 画面のチェーンをクリックするか、左のボーン階層ツリーから選択してください。</span>';
      el.selectedDetail.innerHTML = '';
      updateCategoryButtonsActive(null, false);
      return;
    }

    const effCat = chain ? getEffectiveCategoryForChain(chain) : currentOv || 'unclassified';
    const style = getCategoryStyle(effCat);
    const autoStyle = chain?.autoCategory ? getCategoryStyle(chain.autoCategory) : null;

    el.selectedSummary.innerHTML =
      `<span class="p4-color-dot lg" style="background:${escapeHtml(style.colorHex)}"></span>` +
      `<strong class="mono">${escapeHtml(selectedRootName)}</strong>` +
      `<span class="p4-cat-pill" style="border-color:${escapeHtml(style.colorHex)};color:${escapeHtml(style.colorHex)}">${escapeHtml(style.labelJa)}</span>` +
      (currentOv ? '<span class="p4-ov-tag">上書き指定中</span>' : '<span class="badge">自動判定</span>');

    if (chain) {
      const lenStr = chain.chainLengthM != null ? `${chain.chainLengthM}m (${chain.lengthTier || '-'})` : '-';
      const nodesPreview = (chain.nodeNames || []).slice(0, 6).join(' → ') +
        ((chain.nodeNames?.length || 0) > 6 ? ` ... (全${chain.nodeNames.length}節)` : '');
      el.selectedDetail.innerHTML =
        `<div class="p4-detail-grid small mono">` +
        `<div>アンカー: <strong>${escapeHtml(chain.anchorHumanoidBone || 'なし')}</strong></div>` +
        `<div>ジョイント数: <strong>${chain.jointCount}</strong> / 長さ: <strong>${escapeHtml(lenStr)}</strong></div>` +
        `<div>自動分類: <strong>${escapeHtml(autoStyle ? autoStyle.labelJa : '未分類')}</strong> (${escapeHtml(chain.matchMethod || '-')})</div>` +
        `<div>種別: <strong>${escapeHtml(chain.source)}</strong></div>` +
        `</div>` +
        `<div class="small mono muted-txt">ボーン列: ${escapeHtml(nodesPreview)}</div>` +
        (chain.rationale ? `<div class="small muted-txt">${escapeHtml(chain.rationale)}</div>` : '');
    } else {
      el.selectedDetail.innerHTML =
        '<div class="small muted-txt">ボーン階層ツリーから選択された候補ルートボーンです。カテゴリを指定すると <code>springbone.chain_overrides</code> で強制分類対象にできます。</div>';
    }

    updateCategoryButtonsActive(effCat, Boolean(currentOv));
  }

  function updateCategoryButtonsActive(effCat, hasOverride) {
    if (el.categoryBtnGrid) {
      for (const btn of el.categoryBtnGrid.querySelectorAll('[data-p4-assign-cat]')) {
        const cat = btn.dataset.p4AssignCat;
        btn.classList.toggle('active', Boolean(selectedRootName && effCat === cat));
        btn.disabled = !selectedRootName;
      }
    }
    if (el.btnMarkExclude) {
      el.btnMarkExclude.disabled = !selectedRootName;
      el.btnMarkExclude.classList.toggle('active', Boolean(selectedRootName && effCat === CHAIN_OVERRIDE_EXCLUDE));
    }
    if (el.btnResetChainOverride) {
      el.btnResetChainOverride.disabled = !selectedRootName || !hasOverride;
    }
  }

  function renderChainOverridesChips() {
    if (!el.chainOverridesChips) return;
    const entries = Object.entries(overridesState.chainOverrides).sort((a, b) => a[0].localeCompare(b[0]));
    if (entries.length === 0) {
      el.chainOverridesChips.innerHTML =
        '<span class="small muted-txt">チェーン付け替え・対象外指定はまだありません（<code>springbone.chain_overrides</code> 空）。</span>';
      return;
    }
    el.chainOverridesChips.innerHTML = entries
      .map(([bn, tgt]) => {
        const st = getCategoryStyle(tgt);
        return (
          `<span class="p4-ov-chip">` +
          `<button type="button" class="p4-ov-chip-sel" data-p4-chip-select="${escapeHtml(bn)}">` +
          `<span class="p4-color-dot" style="background:${escapeHtml(st.colorHex)}"></span>` +
          `<span class="mono">${escapeHtml(bn)}</span> → <strong>${escapeHtml(st.shortJa)}</strong>` +
          `</button>` +
          `<button type="button" class="p4-ov-chip-del" data-p4-chip-remove="${escapeHtml(bn)}" title="上書き解除">×</button>` +
          `</span>`
        );
      })
      .join('');
  }
  function renderParamSliders() {
    if (!el.paramSlidersHost) return;
    const catId = selectedParamCategory;
    const style = getCategoryStyle(catId);
    const defPreset = getCategoryDefaultPreset(catId);
    const curOv = overridesState.presetOverrides[catId] || {};
    const bounds = getBounds();

    if (el.selectParamCategory) {
      el.selectParamCategory.value = catId;
    }
    if (el.paramCategoryDot) {
      el.paramCategoryDot.style.background = style.colorHex;
    }

    el.paramSlidersHost.innerHTML = PARAM_SLIDER_SPECS.map((spec) => {
      const [lo, hi] = bounds[spec.key] || [spec.min, spec.max];
      const defVal = Number(defPreset[spec.key] ?? lo);
      const isOverridden = curOv[spec.key] !== undefined;
      const val = isOverridden ? Number(curOv[spec.key]) : defVal;
      return (
        `<div class="p4-slider-row ${isOverridden ? 'overridden' : ''}" data-p4-param-row="${spec.key}">` +
        `<div class="p4-slider-label">` +
        `<span>${escapeHtml(spec.labelJa)}</span>` +
        `<span class="mono small muted-txt">既定: ${defVal.toFixed(spec.digits)} [${lo}–${hi}]</span>` +
        `</div>` +
        `<div class="p4-slider-inputs">` +
        `<input type="range" data-p4-param-slider="${spec.key}" min="${lo}" max="${hi}" step="${spec.step}" value="${val}" />` +
        `<input type="number" class="p4-num-input mono" data-p4-param-num="${spec.key}" min="${lo}" max="${hi}" step="${spec.step}" value="${val.toFixed(spec.digits)}" />` +
        `<span class="p4-ov-mark mono small" data-p4-param-tag="${spec.key}">${isOverridden ? '上書き' : '既定'}</span>` +
        `</div>` +
        `</div>`
      );
    }).join('');
  }

  function updateParamSliderReadout(catId, paramKey, val) {
    if (!el.paramSlidersHost || catId !== selectedParamCategory) return;
    const spec = PARAM_SLIDER_SPECS.find((s) => s.key === paramKey);
    if (!spec) return;
    const isOverridden = overridesState.presetOverrides[catId]?.[paramKey] !== undefined;
    const row = el.paramSlidersHost.querySelector(`[data-p4-param-row="${paramKey}"]`);
    const slider = el.paramSlidersHost.querySelector(`[data-p4-param-slider="${paramKey}"]`);
    const num = el.paramSlidersHost.querySelector(`[data-p4-param-num="${paramKey}"]`);
    const tag = el.paramSlidersHost.querySelector(`[data-p4-param-tag="${paramKey}"]`);
    if (row) row.classList.toggle('overridden', isOverridden);
    if (slider && Number(slider.value) !== val) slider.value = String(val);
    if (num && document.activeElement !== num) num.value = val.toFixed(spec.digits);
    if (tag) tag.textContent = isOverridden ? '上書き' : '既定';
  }

  function renderOverridesJsonPreview() {
    const obj = buildCurrentOverridesObject({ includeEmptySpringboneSection: true });
    const sum = summarizeOverrides(obj);
    if (el.jsonPreview) {
      el.jsonPreview.textContent = JSON.stringify(obj, null, 2);
    }
    if (el.overridesSummaryBadge) {
      el.overridesSummaryBadge.textContent =
        `チェーン:${sum.chainTotal} / パラメータ:${sum.presetParamCount} / 表情:${sum.expressionAdjustmentsCount}`;
      el.overridesSummaryBadge.className = sum.hasAny ? 'badge warn' : 'badge';
    }
  }

  function renderPipelineOverridesBanner() {
    if (!el.pipelineOverridesRow) return;
    const obj = buildCurrentOverridesObject();
    const sum = summarizeOverrides(obj);
    el.pipelineOverridesRow.hidden = !sum.hasAny;
    if (el.pipelineOverridesBadge) {
      el.pipelineOverridesBadge.textContent =
        `上書き設定あり: チェーン ${sum.chainTotal}件 / パラメータ ${sum.presetParamCount}項目 / 表情 ${sum.expressionAdjustmentsCount}件（ZIPに himorogi_overrides.json 同梱）`;
    }
  }

  function renderApplyReportBox(res) {
    if (!el.applyReportBox) return;
    if (!res) {
      el.applyReportBox.innerHTML = '';
      return;
    }
    const s = res.springboneReport?.summary || {};
    const ovRec = res.springboneReport?.overrides_applied;
    const chainRecs = ovRec?.springbone?.chain_overrides || [];
    const clampedRecs = ovRec?.springbone?.clamped_parameters || [];
    const vSum = res.verifyReport?.summary;

    const chainRows = chainRecs
      .map(
        (r) =>
          `<li><span class="mono">${escapeHtml(r.bone_name)}</span> → <strong>${escapeHtml(r.target)}</strong> ` +
          `<span class="badge ${r.status === 'applied' ? 'ok' : r.status === 'excluded' ? 'warn' : ''}">${escapeHtml(r.status_label_ja || r.status)}</span> ` +
          `<span class="small muted-txt">${escapeHtml(r.reason || '')}</span></li>`
      )
      .join('');

    const clampRows = clampedRecs
      .map(
        (c) =>
          `<li class="small">⚠ ${escapeHtml(c.category)}.${escapeHtml(c.parameter)}: ${c.requested} → ${c.after} (bounds ${JSON.stringify(c.bounds)})</li>`
      )
      .join('');

    el.applyReportBox.innerHTML =
      `<div class="p4-apply-card">` +
      `<div class="p4-apply-head">` +
      `<strong>再生成レポート (${res.execMs}ms)</strong>` +
      `<span class="badge ${vSum?.ok === false ? 'err' : 'ok'}">${vSum ? (vSum.ok ? 'Verify OK' : `Verify ISSUE (${vSum.total_broken_refs})`) : 'Verify未実行'}</span>` +
      `</div>` +
      `<div class="mono small">生成スプリング: ${s.springs_generated ?? 0}本 / 既存維持: ${s.springs_existing_before ?? 0}本 / 合計: ${s.springs_total_after ?? 0}本 / ジョイント生成: ${s.joints_generated ?? 0}` +
      (res.replacedExistingSprings > 0 ? ` / 置換クリア済既存: ${res.replacedExistingSprings}本` : '') +
      `</div>` +
      (chainRows ? `<ul class="p4-rec-list">${chainRows}</ul>` : '') +
      (clampRows ? `<ul class="p4-rec-list">${clampRows}</ul>` : '') +
      `<details class="p4-details-inline"><summary class="small">convert_springbone テキストレポート全文</summary>` +
      `<pre class="p3-json-preview">${escapeHtml(res.springboneReportText || '')}</pre></details>` +
      `</div>`;
  }

  function renderValidationResultBox(res) {
    if (!el.validationResultBox) return;
    if (!res) {
      el.validationResultBox.innerHTML = '';
      return;
    }
    const badgeCls = res.valid ? 'ok' : 'err';
    const label = res.valid ? 'VALID (CLI himorogi_overrides.py 準拠)' : 'INVALID';
    el.validationResultBox.innerHTML =
      `<div class="p4-val-card ${badgeCls}">` +
      `<div class="p4-apply-head"><span class="badge ${badgeCls}">${label}</span>` +
      (res.execMs != null ? `<span class="mono small muted-txt">${res.execMs}ms</span>` : '') +
      `</div>` +
      `<pre class="p3-json-preview">${escapeHtml(res.reportText || res.error || '')}</pre>` +
      `</div>`;
  }

  function renderAllPhase4UI() {
    renderLegendBar();
    renderExistingNotice();
    renderBoneTree();
    renderSelectedChainInspector();
    renderChainOverridesChips();
    renderParamSliders();
    renderOverridesJsonPreview();
    renderPipelineOverridesBanner();
    refreshButtonsState();
    syncAllViewportsOverlay();
  }

  function buildStaticButtons() {
    if (el.categoryBtnGrid) {
      el.categoryBtnGrid.innerHTML = SPRINGBONE_CATEGORIES.map(
        (c) =>
          `<button type="button" class="p4-cat-assign-btn" data-p4-assign-cat="${c.id}" disabled>` +
          `<span class="p4-color-dot" style="background:${c.colorHex}"></span>` +
          `<span>${escapeHtml(c.shortJa)}</span>` +
          `</button>`
      ).join('');
    }
    if (el.selectParamCategory) {
      el.selectParamCategory.innerHTML = SPRINGBONE_CATEGORIES.map(
        (c) => `<option value="${c.id}">${escapeHtml(c.labelJa)}</option>`
      ).join('');
      el.selectParamCategory.value = selectedParamCategory;
    }
  }

  function setShowChains(enabled, isManual = true) {
    showChains = Boolean(enabled);
    if (isManual) userToggledChainsManually = true;
    syncAllViewportsOverlay();
  }

  function setShowColliders(enabled) {
    showColliders = Boolean(enabled);
    syncAllViewportsOverlay();
  }

  comparison.setSpringBonePickHandler((hit, paneId) => {
    if (!hit?.rootBoneName) return;
    selectChainByRootName(hit.rootBoneName, { scrollIntoTree: true, activateTab: false });
    const ch = inspectData.chainByRoot.get(hit.rootBoneName);
    const eff = ch ? getEffectiveCategoryForChain(ch) : overridesState.chainOverrides[hit.rootBoneName] || 'unclassified';
    setStatus(
      el.statusLine,
      `3D 画面 (${paneId === 'right' ? 'After' : 'Before'}) からチェーン選択: ${hit.rootBoneName} [${getCategoryStyle(eff).labelJa}]`,
      'ok'
    );
  });

  if (el.chkShowChains) {
    el.chkShowChains.addEventListener('change', () => setShowChains(el.chkShowChains.checked, true));
  }
  if (el.chkToolbarChains) {
    el.chkToolbarChains.addEventListener('change', () => setShowChains(el.chkToolbarChains.checked, true));
  }
  if (el.chkShowColliders) {
    el.chkShowColliders.addEventListener('change', () => setShowColliders(el.chkShowColliders.checked));
  }
  if (el.chkToolbarColliders) {
    el.chkToolbarColliders.addEventListener('change', () => setShowColliders(el.chkToolbarColliders.checked));
  }

  if (el.selectSource) {
    el.selectSource.addEventListener('change', () => {
      refreshRuntimeFallbackInspect();
      renderAllPhase4UI();
    });
  }

  if (el.btnInspectCore) {
    el.btnInspectCore.addEventListener('click', () => runCoreInspect({ silent: false }));
  }

  if (el.legendBar) {
    el.legendBar.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-p4-cat-filter]');
      if (!btn) return;
      const cat = btn.dataset.p4CatFilter;
      activeCategoryFilter = activeCategoryFilter === cat ? 'all' : cat;
      if (VALID_SPRINGBONE_CATEGORY_SET.has(cat)) {
        selectedParamCategory = cat;
        renderParamSliders();
      }
      renderLegendBar();
      renderBoneTree();
    });
  }

  for (const btn of el.treeModeButtons) {
    btn.addEventListener('click', () => {
      treeViewMode = btn.dataset.p4TreeMode || 'tree_candidates';
      renderBoneTree();
    });
  }

  if (el.treeSearch) {
    el.treeSearch.addEventListener('input', () => {
      treeSearchQuery = el.treeSearch.value || '';
      renderBoneTree();
    });
  }

  if (el.treeContainer) {
    el.treeContainer.addEventListener('click', (e) => {
      const row = e.target.closest('[data-p4-select-root]');
      if (!row) return;
      selectChainByRootName(row.dataset.p4SelectRoot, { scrollIntoTree: false });
    });
  }

  if (el.categoryBtnGrid) {
    el.categoryBtnGrid.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-p4-assign-cat]');
      if (!btn || btn.disabled) return;
      setSelectedChainOverride(btn.dataset.p4AssignCat);
    });
  }

  if (el.btnMarkExclude) {
    el.btnMarkExclude.addEventListener('click', () => {
      setSelectedChainOverride(CHAIN_OVERRIDE_EXCLUDE);
    });
  }

  if (el.btnResetChainOverride) {
    el.btnResetChainOverride.addEventListener('click', () => {
      setSelectedChainOverride(null);
    });
  }

  if (el.chainOverridesChips) {
    el.chainOverridesChips.addEventListener('click', (e) => {
      const del = e.target.closest('[data-p4-chip-remove]');
      if (del) {
        delete overridesState.chainOverrides[del.dataset.p4ChipRemove];
        renderSelectedChainInspector();
        renderBoneTree();
        notifyOverridesUpdated();
        return;
      }
      const sel = e.target.closest('[data-p4-chip-select]');
      if (sel) {
        selectChainByRootName(sel.dataset.p4ChipSelect, { scrollIntoTree: true });
      }
    });
  }

  if (el.selectParamCategory) {
    el.selectParamCategory.addEventListener('change', () => {
      selectedParamCategory = el.selectParamCategory.value || 'hair';
      renderParamSliders();
    });
  }

  if (el.paramSlidersHost) {
    el.paramSlidersHost.addEventListener('input', (e) => {
      const sl = e.target.closest('[data-p4-param-slider]');
      if (sl) {
        setCategoryParamOverride(selectedParamCategory, sl.dataset.p4ParamSlider, Number(sl.value));
        return;
      }
      const num = e.target.closest('[data-p4-param-num]');
      if (num && num.value !== '') {
        const parsed = Number(num.value);
        if (Number.isFinite(parsed)) {
          setCategoryParamOverride(selectedParamCategory, num.dataset.p4ParamNum, parsed);
        }
      }
    });
  }

  if (el.btnResetCatParams) {
    el.btnResetCatParams.addEventListener('click', () => {
      delete overridesState.presetOverrides[selectedParamCategory];
      renderParamSliders();
      notifyOverridesUpdated();
    });
  }

  if (el.btnResetAllParams) {
    el.btnResetAllParams.addEventListener('click', () => {
      overridesState.presetOverrides = {};
      renderParamSliders();
      notifyOverridesUpdated();
    });
  }

  if (el.btnApplyWorker) {
    el.btnApplyWorker.addEventListener('click', runApplyOverridesInWorker);
  }
  if (el.btnDownloadP4Zip) {
    el.btnDownloadP4Zip.addEventListener('click', downloadPhase4Zip);
  }

  if (el.inputDescription) {
    el.inputDescription.addEventListener('input', () => {
      overridesState.description = el.inputDescription.value || '';
      renderOverridesJsonPreview();
    });
  }

  if (el.btnExportJson) {
    el.btnExportJson.addEventListener('click', exportOverridesJsonFile);
  }
  if (el.btnCopyJson) {
    el.btnCopyJson.addEventListener('click', copyOverridesJsonToClipboard);
  }
  if (el.btnValidateCli) {
    el.btnValidateCli.addEventListener('click', () => runCliValidationInWorker(null));
  }
  if (el.btnClearAllOverrides) {
    el.btnClearAllOverrides.addEventListener('click', () => {
      overridesState.description = '';
      overridesState.chainOverrides = {};
      overridesState.presetOverrides = {};
      overridesState.keywordOverrides = {};
      overridesState.preservedExtraExpressionKeys = {};
      overridesState.preservedUnsupportedSections = {};
      if (el.inputDescription) el.inputDescription.value = '';
      if (typeof setPhase3ExpressionCandidates === 'function') {
        setPhase3ExpressionCandidates({}, { applyToViewports: true });
      }
      lastValidationReport = null;
      renderValidationResultBox(null);
      renderAllPhase4UI();
      notifyOverridesUpdated();
      setStatus(el.statusLine, 'すべての上書き設定（SpringBone + 表情手調整）をクリアしました。', '');
    });
  }

  if (el.inputImportJson) {
    el.inputImportJson.addEventListener('change', async () => {
      const f = el.inputImportJson.files?.[0];
      if (f) await importOverridesFromFile(f);
      el.inputImportJson.value = '';
    });
  }

  if (el.importDropZone) {
    const stop = (e) => {
      e.preventDefault();
      e.stopPropagation();
    };
    el.importDropZone.addEventListener('dragenter', (e) => {
      stop(e);
      el.importDropZone.classList.add('drag-over');
    });
    el.importDropZone.addEventListener('dragover', stop);
    el.importDropZone.addEventListener('dragleave', (e) => {
      stop(e);
      el.importDropZone.classList.remove('drag-over');
    });
    el.importDropZone.addEventListener('drop', async (e) => {
      stop(e);
      el.importDropZone.classList.remove('drag-over');
      if (typeof hideGlobalDropOverlay === 'function') hideGlobalDropOverlay();
      const f = e.dataTransfer?.files?.[0];
      if (f) await importOverridesFromFile(f);
    });
  }

  buildStaticButtons();
  renderAllPhase4UI();
  initPresetsConfig();

  return {
    onTabActivated() {
      if (!userToggledChainsManually && !showChains) {
        showChains = true;
      }
      if (!inspectData.fromCore) {
        refreshRuntimeFallbackInspect();
      }
      renderAllPhase4UI();
    },
    onModelsChanged({ paneSide = 'both' } = {}) {
      if (paneSide === 'before' || paneSide === 'both') {
        lastApplyResult = null;
        renderApplyReportBox(null);
      }
      refreshRuntimeFallbackInspect();
      if (selectedRootName && !inspectData.chainByRoot.has(selectedRootName)) {
        selectedRootName = inspectData.chains[0]?.rootBoneName || null;
      } else if (!selectedRootName && inspectData.chains.length > 0) {
        selectedRootName = inspectData.chains[0].rootBoneName;
      }
      renderAllPhase4UI();
    },
    onPhase3ExpressionsChanged() {
      renderOverridesJsonPreview();
      renderPipelineOverridesBanner();
    },
    refreshStates() {
      refreshButtonsState();
    },
    getOverridesObject(opts) {
      return buildCurrentOverridesObject(opts);
    },
    getOverridesJsonString(opts) {
      return buildCurrentOverridesJsonString(opts);
    },
    hasActiveSpringBoneOverrides() {
      return hasSpringBoneOverrides(buildCurrentOverridesObject());
    },
    shouldApplyOverridesInPipeline() {
      return (
        hasSpringBoneOverrides(buildCurrentOverridesObject()) &&
        (el.chkPipelineApplyOverrides ? el.chkPipelineApplyOverrides.checked : true)
      );
    },
    shouldReplaceExistingSprings() {
      return Boolean(el.chkReplaceExisting?.checked);
    },
    importOverridesFromFile,
    importOverridesFromText,
    runCoreInspect,
    setShowChains,
    setShowColliders,
  };
}