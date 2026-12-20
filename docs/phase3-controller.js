/**
 * Himorogi Web Viewer — Phase 3 Controller (Pose / Motion / VMD & VRMA / Pose Edit / Expressions).
 *
 * Scope strictly follows SPEC.md Phase 3 & PROMPT_p3.md:
 *  - Preset poses & built-in Phase 3 test motions (synchronized across Before & After panes)
 *  - Local VMD / VRMA loading, binding report, and playback
 *  - Playback controls: play/pause, speed, loop, frame seek & step (Before/After lockstep)
 *  - Manual pose editing for sway/penetration inspection (NO pose saving or pose library)
 *  - Expression preset list playback + manual slider adjustment recorded as overrides JSON
 *    candidates (overrides JSON export itself is Phase 4)
 */

import {
  REFERENCE_FPS,
  EDITABLE_BONES,
  EDITABLE_BONE_MAP,
  PRESET_POSES,
  PRESET_POSE_MAP,
  TEST_MOTIONS,
  TEST_MOTION_MAP,
  EXPRESSION_PRESET_CATALOG,
  EXPRESSION_CATEGORY_LABELS_JA,
  mirrorEulerDeg,
  buildExpressionOverridesCandidate,
} from './pose-motion-presets.js';
import { loadMotionAssetFromFile } from './motion-loader.js';
import { loadPresetMotionsCatalog } from './preset-motions.js';

function escapeHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatTimeSec(sec) {
  const safe = Math.max(0, Number(sec) || 0);
  const mins = Math.floor(safe / 60);
  const rem = safe - mins * 60;
  return `${String(mins).padStart(2, '0')}:${rem.toFixed(2).padStart(5, '0')}`;
}

function setStatusLine(node, text, level = '') {
  if (!node) return;
  node.textContent = text;
  node.className = level ? `status-line ${level}` : 'status-line';
}

export function initPhase3Controller({
  comparison,
  setIntakeStatus = null,
  hideGlobalDropOverlay = null,
  onActivateMotionTab = null,
  onExpressionOverridesChanged = null,
  onOpenOverridesTab = null,
}) {
  const el = {
    // Phase 1 toolbar sync elements
    toolbarPlayPause: document.getElementById('btn-play-pause'),
    toolbarChkSway: document.getElementById('chk-sway'),
    toolbarSelectExpr: document.getElementById('select-expression'),

    // Stage-attached Phase 3 playback & timeline bar
    modeBadge: document.getElementById('p3-mode-badge'),
    btnPlayPause: document.getElementById('p3-btn-play-pause'),
    btnRewind: document.getElementById('p3-btn-rewind'),
    btnStepPrev: document.getElementById('p3-btn-step-prev'),
    btnStepNext: document.getElementById('p3-btn-step-next'),
    seekSlider: document.getElementById('p3-seek-slider'),
    timeReadout: document.getElementById('p3-time-readout'),
    speedSelect: document.getElementById('p3-speed-select'),
    speedRange: document.getElementById('p3-speed-range'),
    speedLabel: document.getElementById('p3-speed-label'),
    chkLoop: document.getElementById('p3-chk-loop'),

    // Bundled verification preset motions (presets/motions.json)
    presetMotionsBadge: document.getElementById('p3-preset-motions-badge'),
    presetMotionsStatus: document.getElementById('p3-preset-motions-status'),
    presetMotionsContainer: document.getElementById('p3-preset-motions-container'),
    presetMotionDetail: document.getElementById('p3-preset-motion-detail'),

    // Preset poses & built-in test motions
    btnModeSway: document.getElementById('p3-btn-mode-sway'),
    presetPoseGrid: document.getElementById('p3-preset-pose-grid'),
    testMotionGrid: document.getElementById('p3-test-motion-grid'),
    posePurpose: document.getElementById('p3-pose-purpose'),

    // User VMD / VRMA loader
    motionDropZone: document.getElementById('p3-motion-drop-zone'),
    inputMotionFile: document.getElementById('p3-input-motion-file'),
    btnClearMotion: document.getElementById('p3-btn-clear-motion'),
    motionStatus: document.getElementById('p3-motion-status'),
    motionReport: document.getElementById('p3-motion-report'),

    // Pose editor (no saving / no library)
    selectBone: document.getElementById('p3-select-bone'),
    boneX: document.getElementById('p3-bone-x'),
    boneY: document.getElementById('p3-bone-y'),
    boneZ: document.getElementById('p3-bone-z'),
    boneXVal: document.getElementById('p3-bone-x-val'),
    boneYVal: document.getElementById('p3-bone-y-val'),
    boneZVal: document.getElementById('p3-bone-z-val'),
    btnBoneReset: document.getElementById('p3-btn-bone-reset'),
    btnBoneMirror: document.getElementById('p3-btn-bone-mirror'),
    hipsY: document.getElementById('p3-hips-y'),
    hipsYVal: document.getElementById('p3-hips-y-val'),
    btnHipsReset: document.getElementById('p3-btn-hips-reset'),
    btnPoseResetAll: document.getElementById('p3-btn-pose-reset-all'),
    editedBonesList: document.getElementById('p3-edited-bones-list'),

    // Expression preset playback & manual sliders + overrides candidate recording
    exprSummary: document.getElementById('p3-expr-summary'),
    exprCategoryFilter: document.getElementById('p3-expr-category-filter'),
    btnExprCycle: document.getElementById('p3-btn-expr-cycle'),
    btnExprReset: document.getElementById('p3-btn-expr-reset'),
    exprPresetGrid: document.getElementById('p3-expr-preset-grid'),
    exprSlidersList: document.getElementById('p3-expr-sliders-list'),
    overridesCount: document.getElementById('p3-overrides-count'),
    btnOverridesClear: document.getElementById('p3-btn-overrides-clear'),
    btnJumpOverrides: document.getElementById('p3-btn-jump-overrides'),
    overridesList: document.getElementById('p3-overrides-list'),
    overridesPreview: document.getElementById('p3-overrides-preview'),
  };

  let isSeekingSlider = false;
  let selectedBone = 'leftUpperArm';
  let exprCategory = 'all';
  let activeExprWeights = {};
  let activePresetPreview = 'neutral';
  let exprOverrideCandidates = {}; // { [name]: { weight, updatedAt } }
  let exprCycleTimer = null;
  let exprCycleIdx = 0;
  let presetMotionsCatalog = null;
  let lastPresetDetailKey = '';

  // ==========================================================================
  // 1. Playback & Timeline Bar Synchronization
  // ==========================================================================
  function describeModeBadge(snap) {
    if (snap.mode === 'pose') {
      const p = PRESET_POSE_MAP[snap.presetPoseId];
      return `ポーズ: ${p ? p.nameJa : snap.presetPoseId}`;
    }
    if (snap.mode === 'preset') {
      const pr = presetMotionsCatalog?.presetMap?.[snap.presetMotionId];
      const catTag = pr?.category === 'twist' ? 'Twist' : pr?.category === 'spring' ? 'Spring' : 'Preset';
      return `確認用プリセット (${catTag}): ${pr ? pr.name : (snap.presetMotionName || snap.presetMotionId)}`;
    }
    if (snap.mode === 'motion') {
      const m = TEST_MOTION_MAP[snap.testMotionId];
      return `テストモーション: ${m ? m.nameJa : snap.testMotionId}`;
    }
    if (snap.mode === 'clip') {
      return `外部クリップ (${snap.clipFormat || 'CLIP'}): ${snap.clipName || '読込済み'}`;
    }
    return snap.swayEnabled ? '自動揺れ (Phase 1)' : '静止 (自動揺れ OFF)';
  }

  function renderPlaybackUI(snap) {
    if (!snap) return;
    const playLabel = snap.playing ? '一時停止' : '再生再開';
    if (el.btnPlayPause) el.btnPlayPause.textContent = playLabel;
    if (el.toolbarPlayPause) el.toolbarPlayPause.textContent = playLabel;
    if (el.toolbarChkSway) el.toolbarChkSway.checked = snap.mode === 'sway' && Boolean(snap.swayEnabled);

    if (el.modeBadge) {
      el.modeBadge.textContent = describeModeBadge(snap);
      el.modeBadge.className =
        snap.mode === 'clip' || snap.mode === 'preset'
          ? 'badge ok'
          : snap.mode === 'motion' || snap.mode === 'pose'
            ? 'badge warn'
            : 'badge';
    }

    const seekable = (snap.mode === 'motion' || snap.mode === 'preset' || snap.mode === 'clip') && snap.duration > 0;
    const totalFrames = Math.max(1, snap.totalFrames || Math.round((snap.duration || 0) * (snap.fps || REFERENCE_FPS)));
    const curFrame = Math.min(totalFrames, Math.max(0, snap.currentFrame || 0));

    if (el.seekSlider) {
      el.seekSlider.disabled = !seekable;
      el.seekSlider.max = String(totalFrames);
      if (!isSeekingSlider) {
        el.seekSlider.value = String(seekable ? curFrame : 0);
      }
    }
    if (el.btnStepPrev) el.btnStepPrev.disabled = !seekable;
    if (el.btnStepNext) el.btnStepNext.disabled = !seekable;

    if (el.timeReadout) {
      if (seekable) {
        el.timeReadout.textContent =
          `${formatTimeSec(snap.currentTime)} / ${formatTimeSec(snap.duration)} | ` +
          `Frame ${curFrame} / ${totalFrames} @${snap.fps || REFERENCE_FPS}fps`;
      } else if (snap.mode === 'pose') {
        el.timeReadout.textContent = '静止ポーズ表示中（シーク不要・2画面同期中）';
      } else {
        el.timeReadout.textContent = '自動揺れモード（確認用プリセット / テストモーション / VMD / VRMA 選択でフレームシーク有効）';
      }
    }

    const spd = Number(snap.playbackSpeed || 1.0);
    if (el.speedRange && document.activeElement !== el.speedRange) {
      el.speedRange.value = String(spd);
    }
    if (el.speedLabel) {
      el.speedLabel.textContent = `${spd.toFixed(2)}x`;
    }
    if (el.speedSelect) {
      const matchOpt = Array.from(el.speedSelect.options).find(
        (opt) => Math.abs(Number(opt.value) - spd) < 0.015
      );
      if (matchOpt) {
        el.speedSelect.value = matchOpt.value;
      }
    }
    if (el.chkLoop) {
      el.chkLoop.checked = Boolean(snap.loop);
    }

    updatePresetAndMotionActiveButtons(snap);
  }

  // ==========================================================================
  // 2. Preset Poses & Built-in Test Motions
  // ==========================================================================
  function buildPresetAndMotionButtons() {
    if (el.presetPoseGrid) {
      el.presetPoseGrid.innerHTML = PRESET_POSES.map(
        (p) =>
          `<button type="button" class="p3-chip-btn" data-pose-id="${escapeHtml(p.id)}" title="${escapeHtml(p.purpose)}">${escapeHtml(p.nameJa)}</button>`
      ).join('');
    }
    if (el.testMotionGrid) {
      el.testMotionGrid.innerHTML = TEST_MOTIONS.map(
        (m) =>
          `<button type="button" class="p3-chip-btn" data-motion-id="${escapeHtml(m.id)}" title="${escapeHtml(m.purpose)}">${escapeHtml(m.nameJa)} <span class="mono small">(${m.duration.toFixed(1)}s)</span></button>`
      ).join('');
    }
  }

  function updatePresetAndMotionActiveButtons(snap) {
    if (el.btnModeSway) {
      el.btnModeSway.classList.toggle('active', snap.mode === 'sway');
    }
    if (el.presetPoseGrid) {
      for (const btn of el.presetPoseGrid.querySelectorAll('[data-pose-id]')) {
        btn.classList.toggle('active', snap.mode === 'pose' && btn.dataset.poseId === snap.presetPoseId);
      }
    }
    if (el.testMotionGrid) {
      for (const btn of el.testMotionGrid.querySelectorAll('[data-motion-id]')) {
        btn.classList.toggle('active', snap.mode === 'motion' && btn.dataset.motionId === snap.testMotionId);
      }
    }
    if (el.presetMotionsContainer) {
      for (const btn of el.presetMotionsContainer.querySelectorAll('[data-preset-motion-id]')) {
        btn.classList.toggle('active', snap.mode === 'preset' && btn.dataset.presetMotionId === snap.presetMotionId);
      }
    }
    updatePresetMotionDetail(snap);
    if (el.posePurpose) {
      if (snap.mode === 'pose') {
        const p = PRESET_POSE_MAP[snap.presetPoseId];
        el.posePurpose.textContent = p ? `選択中ポーズ用途: ${p.purpose}` : '';
      } else if (snap.mode === 'preset') {
        const pr = presetMotionsCatalog?.presetMap?.[snap.presetMotionId];
        el.posePurpose.textContent = pr ? `確認用プリセット再生中: ${pr.name} — ${pr.purpose}` : '確認用プリセット再生中';
      } else if (snap.mode === 'motion') {
        const m = TEST_MOTION_MAP[snap.testMotionId];
        el.posePurpose.textContent = m ? `選択中テストモーション用途: ${m.purpose}` : '';
      } else if (snap.mode === 'clip') {
        el.posePurpose.textContent = `外部モーション再生中: ${snap.clipName} (${snap.clipFormat})`;
      } else {
        el.posePurpose.textContent = '自動揺れモード（Phase 1 互換の左右揺れ＋ひと揺らし）';
      }
    }
  }

  // ==========================================================================
  // 2b. Bundled Verification Preset Motions (presets/motions.json)
  // ==========================================================================
  function renderPresetMotionsList() {
    if (!el.presetMotionsContainer || !presetMotionsCatalog) return;
    const categories = presetMotionsCatalog.categories || [];
    const presets = presetMotionsCatalog.presets || [];
    const groupsHtml = categories.map((cat, idx) => {
      const catPresets = presets.filter((p) => p.category === cat.id);
      const prefix = idx === 0 ? 'A.' : idx === 1 ? 'B.' : `${idx + 1}.`;
      const cardsHtml = catPresets.map((pr) => {
        const points = Array.isArray(pr.checkPoints) ? pr.checkPoints : [String(pr.checkPoints || '')];
        const featuredBadge = pr.featured
          ? '<span class="p3-preset-featured-tag">本命</span>'
          : '';
        return (
          `<button type="button" class="p3-preset-card ${pr.featured ? 'featured' : ''}" data-preset-motion-id="${escapeHtml(pr.id)}" title="${escapeHtml(pr.purpose)}">` +
          `<div class="p3-preset-card-head">` +
          `<span class="p3-preset-card-title">${escapeHtml(pr.name)}${featuredBadge}</span>` +
          `<span class="mono small p3-preset-card-dur">${Number(pr.duration || 0).toFixed(1)}s ループ</span>` +
          `</div>` +
          `<div class="p3-preset-card-purpose">${escapeHtml(pr.purpose)}</div>` +
          `<div class="p3-preset-card-points">確認: ${escapeHtml(points.join(' / '))}</div>` +
          `</button>`
        );
      }).join('');
      return (
        `<div class="p3-preset-cat-group" data-preset-category="${escapeHtml(cat.id)}">` +
        `<div class="p3-preset-cat-head">` +
        `<strong>${escapeHtml(prefix)} ${escapeHtml(cat.name)} (${catPresets.length}本)</strong>` +
        (cat.description ? `<span class="small muted-txt">${escapeHtml(cat.description)}</span>` : '') +
        `</div>` +
        `<div class="p3-preset-card-grid">${cardsHtml}</div>` +
        `</div>`
      );
    }).join('');
    el.presetMotionsContainer.innerHTML = groupsHtml;
  }

  function updatePresetMotionDetail(snap) {
    if (!el.presetMotionDetail) return;
    const hasPmxNow =
      comparison.leftPane?.sessionInfo?.kind === 'pmx' ||
      comparison.rightPane?.sessionInfo?.kind === 'pmx';
    const detailKey = `${snap?.mode || ''}:${snap?.presetMotionId || ''}:${hasPmxNow ? 1 : 0}:${presetMotionsCatalog ? 1 : 0}`;
    if (detailKey === lastPresetDetailKey) return;
    lastPresetDetailKey = detailKey;
    if (snap?.mode !== 'preset') {
      el.presetMotionDetail.innerHTML =
        'プリセットをクリックすると VRM Humanoid に即時適用され、変換前／変換後の2画面同期でループ再生されます（SpringBone 揺れ物理も通常どおり動作）。速度変更・一時停止・フレームシークは上部再生バーで操作できます。';
      return;
    }
    const pr = presetMotionsCatalog?.presetMap?.[snap.presetMotionId];
    if (!pr) return;
    const cat = presetMotionsCatalog?.categoryMap?.[pr.category];
    const points = Array.isArray(pr.checkPoints) ? pr.checkPoints : [String(pr.checkPoints || '')];
    const hasPmx =
      comparison.leftPane?.sessionInfo?.kind === 'pmx' ||
      comparison.rightPane?.sessionInfo?.kind === 'pmx';
    const pmxNotice = hasPmx
      ? '<div class="p3-preset-pmx-note">※ 現在 PMX が読み込まれているペインにはプリセットは適用されず基準姿勢を維持します（VRM ペイン側で再生中）。</div>'
      : '';
    el.presetMotionDetail.innerHTML =
      `<div class="p3-preset-detail-head">` +
      `<strong>再生中: ${escapeHtml(pr.name)}</strong>` +
      `<span class="badge ok">${escapeHtml(cat?.name || pr.category)}</span>` +
      `<span class="mono small">${escapeHtml(pr.id)} | ${Number(pr.duration).toFixed(1)}s @${pr.fps || REFERENCE_FPS}fps | ${Object.keys(pr.bones || {}).length} ボーン | 2画面同期</span>` +
      `</div>` +
      `<div class="small"><strong>動き:</strong> ${escapeHtml(pr.purpose)}</div>` +
      `<ul class="p3-preset-detail-list">${points.map((pt) => `<li>${escapeHtml(pt)}</li>`).join('')}</ul>` +
      pmxNotice;
  }

  async function initPresetMotionsCatalog() {
    try {
      const catalog = await loadPresetMotionsCatalog('./presets/motions.json');
      presetMotionsCatalog = catalog;
      comparison.setPresetMotionCatalog(catalog);
      renderPresetMotionsList();
      const st = catalog.validation.stats;
      if (el.presetMotionsBadge) {
        el.presetMotionsBadge.textContent = `${st.presetCount}本読込済み・検証 OK`;
        el.presetMotionsBadge.className = 'badge ok';
      }
      setStatusLine(
        el.presetMotionsStatus,
        `presets/motions.json 読込・妥当性検証完了（全 ${st.presetCount} 本: spring ${st.categoryCounts.spring || 0} / twist ${st.categoryCounts.twist || 0}、${st.totalBoneTracks} トラック・エラー 0 件）。ワンクリックで2画面同期再生を開始できます。`,
        'ok'
      );
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (el.presetMotionsBadge) {
        el.presetMotionsBadge.textContent = '定義読込エラー';
        el.presetMotionsBadge.className = 'badge err';
      }
      setStatusLine(el.presetMotionsStatus, `確認用プリセット読込失敗: ${msg}`, 'err');
    }
  }

  // ==========================================================================
  // 3. User VMD / VRMA Motion Loader & Binding Report
  // ==========================================================================
  function renderSinglePaneMotionReport(sideTitle, report) {
    if (!report) {
      return (
        `<div class="p3-bind-card">` +
        `<div class="p3-bind-head"><strong>${escapeHtml(sideTitle)}</strong><span class="badge">モデル未読込 / 未バインド</span></div>` +
        `<div class="small muted-txt">モデルを読み込むと現在の外部モーションが自動バインドされます。</div>` +
        `</div>`
      );
    }
    const unmatchedBones = Array.isArray(report.unmatchedBones) ? report.unmatchedBones : [];
    const unmatchedMorphs = Array.isArray(report.unmatchedMorphs) ? report.unmatchedMorphs : [];
    return (
      `<div class="p3-bind-card">` +
      `<div class="p3-bind-head"><strong>${escapeHtml(sideTitle)}</strong>` +
      `<span class="badge ok">${escapeHtml(report.format || '')} → ${escapeHtml(report.target || '')}</span></div>` +
      `<div class="mono small">トラック数: ${report.trackCount ?? 0} | 一致ボーン: ${report.matchedBones ?? 0} (未一致: ${unmatchedBones.length}) | 一致モーフ/表情: ${report.matchedMorphs ?? 0} (未一致: ${unmatchedMorphs.length})</div>` +
      (report.note ? `<div class="small muted-txt">${escapeHtml(report.note)}</div>` : '') +
      (unmatchedBones.length > 0
        ? `<details class="p3-unmatched-details"><summary class="small">未一致ボーン (${unmatchedBones.length}件)</summary><div class="mono small">${escapeHtml(unmatchedBones.slice(0, 60).join(', '))}${unmatchedBones.length > 60 ? ' ...' : ''}</div></details>`
        : '') +
      (unmatchedMorphs.length > 0
        ? `<details class="p3-unmatched-details"><summary class="small">未一致モーフ (${unmatchedMorphs.length}件)</summary><div class="mono small">${escapeHtml(unmatchedMorphs.slice(0, 60).join(', '))}${unmatchedMorphs.length > 60 ? ' ...' : ''}</div></details>`
        : '') +
      `</div>`
    );
  }

  function renderExternalMotionReport() {
    if (!el.motionReport) return;
    const asset = comparison.externalMotionAsset;
    if (el.btnClearMotion) el.btnClearMotion.disabled = !asset;
    if (!asset) {
      el.motionReport.innerHTML = '';
      return;
    }
    const reps = comparison.externalMotionReports || { left: null, right: null };
    const st = asset.stats || {};
    const metaLine =
      asset.format === 'vmd'
        ? `形式: VMD | 時間: ${asset.duration.toFixed(2)}s (${asset.totalFrames}f @${asset.fps}fps) | ボーンKF: ${st.boneKeyframeCount} (${st.uniqueBoneCount}種) | モーフKF: ${st.morphKeyframeCount} (${st.uniqueMorphCount}種)` +
          (st.modelName ? ` | 対象モデル名: ${st.modelName}` : '')
        : `形式: VRMA | 時間: ${asset.duration.toFixed(2)}s (${asset.totalFrames}f @${asset.fps}fps) | 回転トラック: ${st.humanoidRotationTracks} | 移動トラック: ${st.humanoidTranslationTracks} | 表情トラック: ${st.expressionTracks}`;

    el.motionReport.innerHTML =
      `<div class="p3-motion-summary mono small">${escapeHtml(asset.name)} — ${escapeHtml(metaLine)}</div>` +
      `<div class="p3-bind-grid">` +
      renderSinglePaneMotionReport('変換前 (Before)', reps.left) +
      renderSinglePaneMotionReport('変換後 (After)', reps.right) +
      `</div>`;
  }

  async function loadMotionFile(file) {
    if (!file) return;
    setStatusLine(el.motionStatus, `モーション読込・解析中: ${file.name} ...`, 'warn');
    try {
      const asset = await loadMotionAssetFromFile(file);
      await comparison.attachExternalMotion(asset, { autoPlay: true });
      renderExternalMotionReport();
      renderPlaybackUI(comparison.getPlaybackSnapshot());
      const msg = `モーション読込完了: ${asset.name} (${String(asset.format).toUpperCase()}, ${asset.duration.toFixed(2)}s / ${asset.totalFrames}f) — 2画面同期再生中`;
      setStatusLine(el.motionStatus, msg, 'ok');
      if (setIntakeStatus) setIntakeStatus(msg, 'ok');
      if (onActivateMotionTab) onActivateMotionTab();
    } catch (err) {
      const msg = `モーション読込エラー (${file.name}): ${err instanceof Error ? err.message : String(err)}`;
      setStatusLine(el.motionStatus, msg, 'err');
      if (setIntakeStatus) setIntakeStatus(msg, 'err');
    }
  }

  // ==========================================================================
  // 4. Manual Pose Editing (Temporary Inspection Only — NO Save / NO Library)
  // ==========================================================================
  function populateBoneSelector() {
    if (!el.selectBone) return;
    const byGroup = new Map();
    for (const b of EDITABLE_BONES) {
      if (!byGroup.has(b.group)) byGroup.set(b.group, []);
      byGroup.get(b.group).push(b);
    }
    el.selectBone.innerHTML = '';
    for (const [groupName, bones] of byGroup.entries()) {
      const og = document.createElement('optgroup');
      og.label = groupName;
      for (const b of bones) {
        const opt = document.createElement('option');
        opt.value = b.name;
        opt.textContent = b.labelJa;
        og.appendChild(opt);
      }
      el.selectBone.appendChild(og);
    }
    el.selectBone.value = selectedBone;
  }

  function syncBoneSlidersFromState() {
    const cur = comparison.syncState.manualPoseOffsets?.[selectedBone] || [0, 0, 0];
    if (el.selectBone) el.selectBone.value = selectedBone;
    if (el.boneX) el.boneX.value = String(cur[0]);
    if (el.boneY) el.boneY.value = String(cur[1]);
    if (el.boneZ) el.boneZ.value = String(cur[2]);
    if (el.boneXVal) el.boneXVal.textContent = `${cur[0]}°`;
    if (el.boneYVal) el.boneYVal.textContent = `${cur[1]}°`;
    if (el.boneZVal) el.boneZVal.textContent = `${cur[2]}°`;

    const boneMeta = EDITABLE_BONE_MAP[selectedBone];
    if (el.btnBoneMirror) {
      el.btnBoneMirror.disabled = !boneMeta?.mirror;
      el.btnBoneMirror.title = boneMeta?.mirror
        ? `現在の角度を ${EDITABLE_BONE_MAP[boneMeta.mirror]?.labelJa || boneMeta.mirror} へ左右反転コピー`
        : '体幹・頭部ボーンには左右ミラー対象がありません';
    }

    const hy = Number(comparison.syncState.manualHipsY || 0);
    if (el.hipsY) el.hipsY.value = String(hy);
    if (el.hipsYVal) el.hipsYVal.textContent = `${hy >= 0 ? '+' : ''}${hy.toFixed(2)}m`;

    renderEditedBonesList();
  }

  function renderEditedBonesList() {
    if (!el.editedBonesList) return;
    const offsets = comparison.syncState.manualPoseOffsets || {};
    const hy = Number(comparison.syncState.manualHipsY || 0);
    const entries = Object.entries(offsets).filter(
      ([, deg]) => Array.isArray(deg) && (deg[0] !== 0 || deg[1] !== 0 || deg[2] !== 0)
    );
    if (entries.length === 0 && Math.abs(hy) < 1e-4) {
      el.editedBonesList.innerHTML =
        '<span class="small muted-txt">手動調整中のボーンはありません（現在のベース姿勢のまま）。</span>';
      return;
    }
    const chips = entries.map(([name, deg]) => {
      const meta = EDITABLE_BONE_MAP[name];
      const label = meta ? meta.labelJa : name;
      return (
        `<span class="p3-edited-chip ${name === selectedBone ? 'selected' : ''}">` +
        `<button type="button" class="p3-chip-select" data-select-bone="${escapeHtml(name)}">${escapeHtml(label)}: ${deg[0]}°, ${deg[1]}°, ${deg[2]}°</button>` +
        `<button type="button" class="p3-chip-x" data-clear-bone="${escapeHtml(name)}" title="このボーンをリセット">×</button>` +
        `</span>`
      );
    });
    if (Math.abs(hy) >= 1e-4) {
      chips.push(
        `<span class="p3-edited-chip">` +
        `<span class="mono small">腰高さY: ${hy >= 0 ? '+' : ''}${hy.toFixed(2)}m</span>` +
        `<button type="button" class="p3-chip-x" data-clear-hips="1" title="腰高さリセット">×</button>` +
        `</span>`
      );
    }
    el.editedBonesList.innerHTML = chips.join('');
  }

  // ==========================================================================
  // 5. Expressions: Preset List Playback + Manual Sliders + Overrides Candidates
  // ==========================================================================
  function collectExpressionInspect() {
    const leftInfo = comparison.leftPane.getExpressionInspectInfo();
    const rightInfo = comparison.rightPane.getExpressionInspectInfo();
    const customSet = new Set();
    for (const n of leftInfo?.customNames || []) customSet.add(n);
    for (const n of rightInfo?.customNames || []) customSet.add(n);
    const customNames = Array.from(customSet).sort((a, b) => a.localeCompare(b));
    return { leftInfo, rightInfo, customNames };
  }

  function stopExpressionCycle() {
    if (exprCycleTimer !== null) {
      clearInterval(exprCycleTimer);
      exprCycleTimer = null;
    }
    if (el.btnExprCycle) {
      el.btnExprCycle.textContent = 'プリセット順番再生';
      el.btnExprCycle.classList.remove('active');
    }
  }

  function applyExpressionStateToComparison(dominantForToolbar = null) {
    comparison.setExpressionWeightsMap(activeExprWeights);
    if (el.toolbarSelectExpr) {
      const dom = dominantForToolbar || comparison.syncState.expressionName || 'neutral';
      const hasOpt = Array.from(el.toolbarSelectExpr.options).some((o) => o.value === dom);
      el.toolbarSelectExpr.value = hasOpt ? dom : 'neutral';
    }
  }

  function previewSingleExpressionPreset(name) {
    activePresetPreview = name || 'neutral';
    activeExprWeights = activePresetPreview === 'neutral' ? {} : { [activePresetPreview]: 1.0 };
    applyExpressionStateToComparison(activePresetPreview);
    renderExpressionUI();
  }

  function setManualExpressionWeight(name, rawWeight, recordCandidate = true) {
    stopExpressionCycle();
    const w = Math.round(Math.max(0, Math.min(1, Number(rawWeight || 0))) * 100) / 100;
    if (w <= 0) {
      delete activeExprWeights[name];
    } else {
      activeExprWeights[name] = w;
    }
    activePresetPreview = 'custom';
    if (recordCandidate) {
      exprOverrideCandidates[name] = {
        weight: w,
        updatedAt: new Date().toISOString(),
      };
    }
    applyExpressionStateToComparison();
    renderOverridesCandidatesUI();
    updateExpressionRowReadouts(name, w);
    if (recordCandidate && typeof onExpressionOverridesChanged === 'function') {
      onExpressionOverridesChanged();
    }
  }

  function updateExpressionRowReadouts(name, w) {
    if (!el.exprSlidersList) return;
    const rows = el.exprSlidersList.querySelectorAll('[data-expr-row]');
    for (const row of rows) {
      if (row.dataset.exprRow !== name) continue;
      const slider = row.querySelector('input[type="range"]');
      const valNode = row.querySelector('.p3-expr-val');
      if (slider && document.activeElement !== slider) slider.value = String(w);
      if (valNode) valNode.textContent = w.toFixed(2);
      row.classList.toggle('recorded', Object.prototype.hasOwnProperty.call(exprOverrideCandidates, name));
      row.classList.toggle('nonzero', w > 0);
    }
  }

  function buildOverridesCandidateJson() {
    const label =
      comparison.rightPane.sessionInfo?.modelName ||
      comparison.leftPane.sessionInfo?.modelName ||
      comparison.leftPane.sessionInfo?.label ||
      '';
    return buildExpressionOverridesCandidate(exprOverrideCandidates, label);
  }

  function renderOverridesCandidatesUI() {
    const keys = Object.keys(exprOverrideCandidates).sort((a, b) => a.localeCompare(b));
    if (el.overridesCount) {
      el.overridesCount.textContent = `記録候補: ${keys.length} 件`;
      el.overridesCount.className = keys.length > 0 ? 'badge warn' : 'badge';
    }
    if (el.btnOverridesClear) {
      el.btnOverridesClear.disabled = keys.length === 0;
    }
    if (el.overridesList) {
      if (keys.length === 0) {
        el.overridesList.innerHTML =
          '<span class="small muted-txt">スライダーで手調整すると、ここに上書き JSON 候補（<code>expressions.weight_adjustments</code>）が記録され、Phase 4 タブおよび ZIP に統合出力されます。</span>';
      } else {
        el.overridesList.innerHTML = keys
          .map((k) => {
            const w = Number(exprOverrideCandidates[k]?.weight ?? 0);
            return (
              `<span class="p3-edited-chip">` +
              `<span class="mono small">${escapeHtml(k)}: ${w.toFixed(2)}</span>` +
              `<button type="button" class="p3-chip-x" data-remove-cand="${escapeHtml(k)}" title="候補から削除">×</button>` +
              `</span>`
            );
          })
          .join('');
      }
    }
    if (el.overridesPreview) {
      const obj = buildOverridesCandidateJson();
      el.overridesPreview.textContent = JSON.stringify(obj, null, 2);
    }
  }

  function renderExpressionUI() {
    const { leftInfo, rightInfo, customNames } = collectExpressionInspect();
    const leftCount = leftInfo?.totalCount ?? 0;
    const rightCount = rightInfo?.totalCount ?? 0;
    const candCount = Object.keys(exprOverrideCandidates).length;

    if (el.exprSummary) {
      el.exprSummary.textContent =
        `Before 表情/モーフ: ${leftCount}件 | After 表情/モーフ: ${rightCount}件 | 上書き記録候補: ${candCount}件`;
    }

    const availTag = (info, name) => {
      if (!info) return '<span class="p3-avail none">-</span>';
      const entry = info.available?.[name];
      if (!entry) return '<span class="p3-avail miss">無</span>';
      const extra = entry.morphAlias ? ` (${entry.morphAlias})` : '';
      return `<span class="p3-avail hit" title="bind=${entry.bindCount ?? 1}${escapeHtml(extra)}">有</span>`;
    };

    if (el.exprPresetGrid) {
      el.exprPresetGrid.innerHTML = EXPRESSION_PRESET_CATALOG.map((item) => {
        const isActive =
          (item.name === 'neutral' && Object.keys(activeExprWeights).length === 0) ||
          (activePresetPreview === item.name && Number(activeExprWeights[item.name] || 0) >= 0.99);
        return (
          `<button type="button" class="p3-expr-chip ${isActive ? 'active' : ''}" data-expr-preset="${escapeHtml(item.name)}">` +
          `<span>${escapeHtml(item.labelJa)}</span>` +
          `<span class="p3-avail-pair">B:${availTag(leftInfo, item.name)} A:${availTag(rightInfo, item.name)}</span>` +
          `</button>`
        );
      }).join('');
    }

    if (el.exprSlidersList) {
      const items = [];
      for (const item of EXPRESSION_PRESET_CATALOG) {
        if (item.name === 'neutral') continue;
        if (exprCategory !== 'all' && exprCategory !== item.category) continue;
        items.push({ name: item.name, labelJa: item.labelJa, category: item.category });
      }
      if (exprCategory === 'all' || exprCategory === 'custom') {
        for (const cn of customNames) {
          items.push({ name: cn, labelJa: `${cn} (カスタム)`, category: 'custom' });
        }
      }

      if (items.length === 0) {
        el.exprSlidersList.innerHTML =
          '<div class="small muted-txt">該当カテゴリの表情・モーフはありません。</div>';
      } else {
        const byCat = new Map();
        for (const it of items) {
          if (!byCat.has(it.category)) byCat.set(it.category, []);
          byCat.get(it.category).push(it);
        }
        let html = '';
        for (const [cat, list] of byCat.entries()) {
          html += `<div class="p3-expr-cat-head">${escapeHtml(EXPRESSION_CATEGORY_LABELS_JA[cat] || cat)}</div>`;
          for (const it of list) {
            const w = Number(activeExprWeights[it.name] || 0);
            const rec = Object.prototype.hasOwnProperty.call(exprOverrideCandidates, it.name);
            html +=
              `<div class="p3-expr-row ${rec ? 'recorded' : ''} ${w > 0 ? 'nonzero' : ''}" data-expr-row="${escapeHtml(it.name)}">` +
              `<div class="p3-expr-name">` +
              `<strong>${escapeHtml(it.labelJa)}</strong>` +
              `<span class="p3-avail-pair small">Before:${availTag(leftInfo, it.name)} After:${availTag(rightInfo, it.name)}</span>` +
              `</div>` +
              `<input type="range" class="p3-expr-slider" min="0" max="1" step="0.01" value="${w}" data-expr-slider="${escapeHtml(it.name)}" />` +
              `<span class="p3-expr-val mono small">${w.toFixed(2)}</span>` +
              `<div class="p3-expr-mini-btns">` +
              `<button type="button" data-expr-set="${escapeHtml(it.name)}" data-expr-val="1">1.0</button>` +
              `<button type="button" data-expr-set="${escapeHtml(it.name)}" data-expr-val="0">0</button>` +
              `</div>` +
              `</div>`;
          }
        }
        el.exprSlidersList.innerHTML = html;
      }
    }

    renderOverridesCandidatesUI();
  }

  // ==========================================================================
  // 6. Event Wiring
  // ==========================================================================
  if (el.btnPlayPause) {
    el.btnPlayPause.addEventListener('click', () => {
      comparison.setPlaying(!comparison.syncState.playing);
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.btnRewind) {
    el.btnRewind.addEventListener('click', () => {
      comparison.resetPlaybackPhase();
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.btnStepPrev) {
    el.btnStepPrev.addEventListener('click', () => {
      comparison.stepFrames(-1);
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.btnStepNext) {
    el.btnStepNext.addEventListener('click', () => {
      comparison.stepFrames(1);
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.seekSlider) {
    const startSeek = () => {
      isSeekingSlider = true;
    };
    const endSeek = () => {
      isSeekingSlider = false;
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    };
    el.seekSlider.addEventListener('pointerdown', startSeek);
    el.seekSlider.addEventListener('mousedown', startSeek);
    el.seekSlider.addEventListener('input', () => {
      isSeekingSlider = true;
      comparison.seekToFrame(Number(el.seekSlider.value));
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
    el.seekSlider.addEventListener('change', endSeek);
    el.seekSlider.addEventListener('pointerup', endSeek);
    el.seekSlider.addEventListener('mouseup', endSeek);
  }

  if (el.speedSelect) {
    el.speedSelect.addEventListener('change', () => {
      comparison.setPlaybackSpeed(Number(el.speedSelect.value));
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.speedRange) {
    el.speedRange.addEventListener('input', () => {
      comparison.setPlaybackSpeed(Number(el.speedRange.value));
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.chkLoop) {
    el.chkLoop.addEventListener('change', () => {
      comparison.setLoop(el.chkLoop.checked);
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.btnModeSway) {
    el.btnModeSway.addEventListener('click', () => {
      comparison.setAutoSwayMode();
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.presetPoseGrid) {
    el.presetPoseGrid.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-pose-id]');
      if (!btn) return;
      comparison.setPresetPose(btn.dataset.poseId);
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  if (el.presetMotionsContainer) {
    el.presetMotionsContainer.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-preset-motion-id]');
      if (!btn) return;
      const id = btn.dataset.presetMotionId;
      if (comparison.setPresetMotion(id, { autoPlay: true })) {
        renderPlaybackUI(comparison.getPlaybackSnapshot());
      }
    });
  }

  if (el.testMotionGrid) {
    el.testMotionGrid.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-motion-id]');
      if (!btn) return;
      comparison.setTestMotion(btn.dataset.motionId, { autoPlay: true });
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    });
  }

  // User VMD / VRMA Drop & File Picker
  if (el.inputMotionFile) {
    el.inputMotionFile.addEventListener('change', async () => {
      const file = el.inputMotionFile.files?.[0];
      el.inputMotionFile.value = '';
      if (file) await loadMotionFile(file);
    });
  }

  if (el.motionDropZone) {
    const stopEvt = (e) => {
      e.preventDefault();
      e.stopPropagation();
    };
    el.motionDropZone.addEventListener('dragenter', (e) => {
      stopEvt(e);
      el.motionDropZone.classList.add('drag-over');
    });
    el.motionDropZone.addEventListener('dragover', (e) => {
      stopEvt(e);
      el.motionDropZone.classList.add('drag-over');
    });
    el.motionDropZone.addEventListener('dragleave', (e) => {
      stopEvt(e);
      el.motionDropZone.classList.remove('drag-over');
    });
    el.motionDropZone.addEventListener('drop', async (e) => {
      stopEvt(e);
      el.motionDropZone.classList.remove('drag-over');
      if (hideGlobalDropOverlay) hideGlobalDropOverlay();
      const files = Array.from(e.dataTransfer?.files || []);
      const target =
        files.find((f) => /\.(vmd|vrma)$/i.test(f.name || '')) || files[0] || null;
      if (target) {
        await loadMotionFile(target);
      }
    });
  }

  if (el.btnClearMotion) {
    el.btnClearMotion.addEventListener('click', async () => {
      await comparison.attachExternalMotion(null);
      renderExternalMotionReport();
      renderPlaybackUI(comparison.getPlaybackSnapshot());
      setStatusLine(
        el.motionStatus,
        '外部モーションを解除しました（自動揺れモードへ復帰）。',
        ''
      );
    });
  }

  // Pose Editor (Temporary Sway Check Only — NO Save / NO Library)
  const applyBoneSliders = () => {
    const x = Number(el.boneX?.value || 0);
    const y = Number(el.boneY?.value || 0);
    const z = Number(el.boneZ?.value || 0);
    if (el.boneXVal) el.boneXVal.textContent = `${x}°`;
    if (el.boneYVal) el.boneYVal.textContent = `${y}°`;
    if (el.boneZVal) el.boneZVal.textContent = `${z}°`;
    comparison.setManualBoneOffset(selectedBone, [x, y, z]);
    renderEditedBonesList();
  };

  if (el.selectBone) {
    el.selectBone.addEventListener('change', () => {
      selectedBone = el.selectBone.value;
      syncBoneSlidersFromState();
    });
  }
  if (el.boneX) el.boneX.addEventListener('input', applyBoneSliders);
  if (el.boneY) el.boneY.addEventListener('input', applyBoneSliders);
  if (el.boneZ) el.boneZ.addEventListener('input', applyBoneSliders);

  if (el.btnBoneReset) {
    el.btnBoneReset.addEventListener('click', () => {
      comparison.setManualBoneOffset(selectedBone, [0, 0, 0]);
      syncBoneSlidersFromState();
    });
  }

  if (el.btnBoneMirror) {
    el.btnBoneMirror.addEventListener('click', () => {
      const meta = EDITABLE_BONE_MAP[selectedBone];
      if (!meta?.mirror) return;
      const cur = comparison.syncState.manualPoseOffsets?.[selectedBone] || [0, 0, 0];
      comparison.setManualBoneOffset(meta.mirror, mirrorEulerDeg(cur));
      renderEditedBonesList();
    });
  }

  if (el.hipsY) {
    el.hipsY.addEventListener('input', () => {
      const val = Number(el.hipsY.value || 0);
      comparison.setManualHipsY(val);
      if (el.hipsYVal) el.hipsYVal.textContent = `${val >= 0 ? '+' : ''}${val.toFixed(2)}m`;
      renderEditedBonesList();
    });
  }

  if (el.btnHipsReset) {
    el.btnHipsReset.addEventListener('click', () => {
      comparison.setManualHipsY(0);
      syncBoneSlidersFromState();
    });
  }

  if (el.btnPoseResetAll) {
    el.btnPoseResetAll.addEventListener('click', () => {
      comparison.resetManualPoseEdits();
      syncBoneSlidersFromState();
    });
  }

  if (el.editedBonesList) {
    el.editedBonesList.addEventListener('click', (e) => {
      const selBtn = e.target.closest('[data-select-bone]');
      if (selBtn) {
        selectedBone = selBtn.dataset.selectBone;
        syncBoneSlidersFromState();
        return;
      }
      const clrBtn = e.target.closest('[data-clear-bone]');
      if (clrBtn) {
        comparison.setManualBoneOffset(clrBtn.dataset.clearBone, [0, 0, 0]);
        syncBoneSlidersFromState();
        return;
      }
      const clrHips = e.target.closest('[data-clear-hips]');
      if (clrHips) {
        comparison.setManualHipsY(0);
        syncBoneSlidersFromState();
      }
    });
  }

  // Expression Preset List + Cycle Playback + Manual Sliders + Overrides Candidates
  if (el.exprCategoryFilter) {
    el.exprCategoryFilter.addEventListener('change', () => {
      exprCategory = el.exprCategoryFilter.value || 'all';
      renderExpressionUI();
    });
  }

  if (el.btnExprCycle) {
    const cycleOrder = EXPRESSION_PRESET_CATALOG.filter((it) => it.name !== 'neutral').map((it) => it.name);
    el.btnExprCycle.addEventListener('click', () => {
      if (exprCycleTimer !== null) {
        stopExpressionCycle();
        return;
      }
      if (cycleOrder.length === 0) return;
      exprCycleIdx = 0;
      previewSingleExpressionPreset(cycleOrder[exprCycleIdx]);
      el.btnExprCycle.textContent = '順番再生を停止';
      el.btnExprCycle.classList.add('active');
      exprCycleTimer = window.setInterval(() => {
        exprCycleIdx = (exprCycleIdx + 1) % cycleOrder.length;
        previewSingleExpressionPreset(cycleOrder[exprCycleIdx]);
      }, 1400);
    });
  }

  if (el.btnExprReset) {
    el.btnExprReset.addEventListener('click', () => {
      stopExpressionCycle();
      previewSingleExpressionPreset('neutral');
    });
  }

  if (el.exprPresetGrid) {
    el.exprPresetGrid.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-expr-preset]');
      if (!btn) return;
      stopExpressionCycle();
      previewSingleExpressionPreset(btn.dataset.exprPreset);
    });
  }

  if (el.exprSlidersList) {
    el.exprSlidersList.addEventListener('input', (e) => {
      const slider = e.target.closest('[data-expr-slider]');
      if (!slider) return;
      setManualExpressionWeight(slider.dataset.exprSlider, Number(slider.value), true);
    });
    el.exprSlidersList.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-expr-set]');
      if (!btn) return;
      setManualExpressionWeight(btn.dataset.exprSet, Number(btn.dataset.exprVal), true);
    });
  }

  if (el.overridesList) {
    el.overridesList.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-remove-cand]');
      if (!btn) return;
      const name = btn.dataset.removeCand;
      delete exprOverrideCandidates[name];
      renderOverridesCandidatesUI();
      updateExpressionRowReadouts(name, Number(activeExprWeights[name] || 0));
      if (typeof onExpressionOverridesChanged === 'function') onExpressionOverridesChanged();
    });
  }

  if (el.btnOverridesClear) {
    el.btnOverridesClear.addEventListener('click', () => {
      exprOverrideCandidates = {};
      renderExpressionUI();
      if (typeof onExpressionOverridesChanged === 'function') onExpressionOverridesChanged();
    });
  }

  if (el.btnJumpOverrides) {
    el.btnJumpOverrides.addEventListener('click', () => {
      if (typeof onOpenOverridesTab === 'function') onOpenOverridesTab();
    });
  }

  // ==========================================================================
  // 7. Initial Render & Public Controller API
  // ==========================================================================
  buildPresetAndMotionButtons();
  initPresetMotionsCatalog();
  populateBoneSelector();
  syncBoneSlidersFromState();
  renderExternalMotionReport();
  renderExpressionUI();
  renderPlaybackUI(comparison.getPlaybackSnapshot());

  return {
    onSyncTick(snap) {
      renderPlaybackUI(snap);
    },
    async onModelsChanged({ paneSide = 'both' } = {}) {
      if (comparison.externalMotionAsset) {
        if (paneSide === 'left' || paneSide === 'both') {
          await comparison.syncExternalMotionToPane('left');
        }
        if (paneSide === 'right' || paneSide === 'both') {
          await comparison.syncExternalMotionToPane('right');
        }
      }
      renderExternalMotionReport();
      renderExpressionUI();
      renderPlaybackUI(comparison.getPlaybackSnapshot());
    },
    syncToolbarExpressionChange(exprName) {
      stopExpressionCycle();
      previewSingleExpressionPreset(exprName || 'neutral');
    },
    loadMotionFile,
    getExpressionOverrideCandidates() {
      return { ...exprOverrideCandidates };
    },
    setExpressionOverrideCandidates(weightsMap, { applyToViewports = true } = {}) {
      stopExpressionCycle();
      exprOverrideCandidates = {};
      const nextActive = {};
      const nowIso = new Date().toISOString();
      for (const [k, rawVal] of Object.entries(weightsMap || {})) {
        const w = Math.max(0, Math.min(1, Number(typeof rawVal === 'number' ? rawVal : rawVal?.weight)));
        if (!k || !Number.isFinite(w)) continue;
        exprOverrideCandidates[k] = { weight: Math.round(w * 1000) / 1000, updatedAt: nowIso };
        if (w > 1e-4) nextActive[k] = w;
      }
      if (applyToViewports) {
        activeExprWeights = nextActive;
        activePresetPreview = Object.keys(nextActive).length > 0 ? 'custom' : 'neutral';
        applyExpressionStateToComparison();
      }
      renderExpressionUI();
    },
    getOverridesCandidateJson() {
      return buildOverridesCandidateJson();
    },
    dispose() {
      stopExpressionCycle();
    },
  };
}
