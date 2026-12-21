/**
 * Himorogi Web Viewer — Promo Video Auto-Edit Composer & Single-Video Recorder.
 *
 * Builds on top of Phase 5's canvas capture + MediaRecorder architecture:
 *   - Direct 2D canvas compositing (chosen method: native captureStream without DOM tainting)
 *   - Camera preset positioning with VRM humanoid bone world-space targeting & bounds fallback
 *   - Two before/after comparison layouts:
 *       (a) side_by_side — permanent "変換前 (Before)" / "変換後 (After)" badges
 *       (b) wipe         — full-screen animated horizontal wipe boundary
 *   - Fixed-template telops (font/position/color fixed; text editable with variable interpolation)
 *   - Title card & End card rendering (both toggleable)
 *   - Speed ramps (constant 1.0x default; slow windows for seg_springbone & seg_twist)
 *   - Continuous playback across selected segments exported as ONE single mp4/WebM video
 *     (zero intermediate per-segment files, 100% browser-local, no server, no audio)
 */

import * as THREE from 'three';
import { resolveVideoMimeChoice } from './media-exporter.js';
import {
  evaluateSegmentSpeed,
  computeWipeAfterRatio,
} from './promo-segments.js';

const _vTmpA = new THREE.Vector3();
const _vTmpB = new THREE.Vector3();

function clampInt(v, min, max, fallback) {
  const n = Math.round(Number(v));
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, n));
}

function sanitizeFileStem(name) {
  return String(name || 'himorogi')
    .replace(/\.[^.]+$/, '')
    .replace(/[^a-zA-Z0-9_\-\u3040-\u30ff\u4e00-\u9faf]+/g, '_')
    .replace(/^_+|_+$/g, '') || 'himorogi';
}

function makeTimestampTag() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
}

function roundRectPath(ctx, x, y, w, h, r) {
  const radius = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  if (typeof ctx.roundRect === 'function') {
    ctx.roundRect(x, y, w, h, radius);
  } else {
    ctx.moveTo(x + radius, y);
    ctx.lineTo(x + w - radius, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
    ctx.lineTo(x + w, y + h - radius);
    ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
    ctx.lineTo(x + radius, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
    ctx.lineTo(x, y + radius);
    ctx.quadraticCurveTo(x, y, x + radius, y);
    ctx.closePath();
  }
}

function getBoneWorldPos(pane, boneName, outVec) {
  const vrm = pane?.session?.vrm;
  if (!vrm || !vrm.humanoid) return null;
  const node =
    vrm.humanoid.getRawBoneNode?.(boneName) ||
    vrm.humanoid.getNormalizedBoneNode?.(boneName) ||
    null;
  if (!node) return null;
  vrm.scene?.updateMatrixWorld(true);
  node.updateWorldMatrix(true, false);
  outVec.setFromMatrixPosition(node.matrixWorld);
  return outVec;
}

/**
 * Apply a named camera preset from `promo_segments.json` to both Left & Right panes
 * in exact camera lockstep. Uses VRM humanoid bones when available, with bounds fallback.
 */
export function applyPromoCameraPreset(comparison, cameraPreset, { azimuthOffsetDeg = 0 } = {}) {
  if (!comparison || !cameraPreset) return false;
  const refPane =
    (comparison.rightPane?.session ? comparison.rightPane : null) ||
    (comparison.leftPane?.session ? comparison.leftPane : null) ||
    comparison.leftPane;
  if (!refPane || !refPane.camera || !refPane.controls) return false;

  const bounds = refPane.sessionInfo?.bounds || comparison.leftPane?.sessionInfo?.bounds || null;
  const center = bounds?.center || { x: 0, y: 0.85, z: 0 };
  const height = Math.max(bounds?.size?.y || 1.65, 0.45);
  const minY = center.y - height * 0.5;

  let targetX = center.x + Number(cameraPreset.offset_x_ratio || 0) * height;
  let targetY = minY + height * Number(cameraPreset.target_height_ratio ?? 0.5);
  let targetZ = center.z;

  const anchor = cameraPreset.anchor || 'bounds_center';
  if (anchor === 'head') {
    const p = getBoneWorldPos(refPane, 'head', _vTmpA);
    if (p) {
      targetX = p.x;
      targetY = p.y + height * 0.03;
      targetZ = p.z;
    }
  } else if (anchor === 'upperChest') {
    const p =
      getBoneWorldPos(refPane, 'upperChest', _vTmpA) ||
      getBoneWorldPos(refPane, 'chest', _vTmpA);
    if (p) {
      targetX = p.x;
      targetY = p.y + height * 0.05;
      targetZ = p.z;
    }
  } else if (anchor === 'hips') {
    const p = getBoneWorldPos(refPane, 'hips', _vTmpA);
    if (p) {
      targetX = p.x;
      targetY = p.y - height * 0.10;
      targetZ = p.z;
    }
  } else if (anchor === 'rightForearm') {
    const pLow = getBoneWorldPos(refPane, 'rightLowerArm', _vTmpA);
    const pHand = getBoneWorldPos(refPane, 'rightHand', _vTmpB);
    if (pLow && pHand) {
      targetX = (pLow.x + pHand.x) * 0.5;
      targetY = (pLow.y + pHand.y) * 0.5;
      targetZ = (pLow.z + pHand.z) * 0.5;
    } else if (pLow) {
      targetX = pLow.x;
      targetY = pLow.y;
      targetZ = pLow.z;
    }
  }

  const dist = Math.max(height * Number(cameraPreset.distance_height_mult || 1.8), 0.42);
  const azRad = ((Number(cameraPreset.azimuth_deg || 0) + Number(azimuthOffsetDeg || 0)) * Math.PI) / 180;
  const elRad = (Number(cameraPreset.elevation_deg || 0) * Math.PI) / 180;

  const cosEl = Math.cos(elRad);
  const camX = targetX + Math.sin(azRad) * cosEl * dist;
  const camY = targetY + Math.sin(elRad) * dist;
  const camZ = targetZ + Math.cos(azRad) * cosEl * dist;

  const prevSyncing = comparison.isSyncingCamera;
  comparison.isSyncingCamera = true;
  try {
    const applyToPane = (pane) => {
      if (!pane || !pane.camera || !pane.controls) return;
      pane.controls.target.set(targetX, targetY, targetZ);
      pane.camera.position.set(camX, camY, camZ);
      pane.camera.near = Math.max(0.02, dist / 180);
      pane.camera.far = Math.max(50, dist * 40);
      pane.camera.updateProjectionMatrix();
      pane.controls.update();
    };
    applyToPane(comparison.leftPane);
    applyToPane(comparison.rightPane);
  } finally {
    comparison.isSyncingCamera = prevSyncing;
  }
  return true;
}

function drawCanvasContain(ctx, srcCanvas, dstX, dstY, dstW, dstH) {
  if (!srcCanvas || srcCanvas.width <= 0 || srcCanvas.height <= 0) return;
  const srcAspect = srcCanvas.width / srcCanvas.height;
  const dstAspect = dstW / dstH;
  let drawW = dstW;
  let drawH = dstH;
  let drawX = dstX;
  let drawY = dstY;
  if (srcAspect > dstAspect) {
    drawH = dstW / srcAspect;
    drawY = dstY + (dstH - drawH) / 2;
  } else {
    drawW = dstH * srcAspect;
    drawX = dstX + (dstW - drawW) / 2;
  }
  ctx.drawImage(srcCanvas, drawX, drawY, drawW, drawH);
}

function drawCornerBadge(ctx, text, x, y, { accent = '#4c8dff', alignRight = false, scale = 1 } = {}) {
  ctx.save();
  const fontSize = Math.round(16 * scale);
  ctx.font = `700 ${fontSize}px "Noto Sans JP", "Yu Gothic UI", system-ui, sans-serif`;
  const metrics = ctx.measureText(text);
  const padX = Math.round(12 * scale);
  const dotR = Math.round(4.5 * scale);
  const boxW = metrics.width + padX * 2 + dotR * 2 + Math.round(8 * scale);
  const boxH = Math.round(30 * scale);
  const bx = alignRight ? x - boxW : x;

  ctx.fillStyle = 'rgba(10, 15, 28, 0.82)';
  ctx.strokeStyle = 'rgba(148, 163, 184, 0.45)';
  ctx.lineWidth = Math.max(1, scale);
  roundRectPath(ctx, bx, y, boxW, boxH, Math.round(7 * scale));
  ctx.fill();
  ctx.stroke();

  ctx.fillStyle = accent;
  ctx.beginPath();
  ctx.arc(bx + padX + dotR, y + boxH / 2, dotR, 0, Math.PI * 2);
  ctx.fill();

  ctx.fillStyle = '#f8fafc';
  ctx.textBaseline = 'middle';
  ctx.fillText(text, bx + padX + dotR * 2 + Math.round(8 * scale), y + boxH / 2 + 0.5);
  ctx.restore();
}

function drawCardBackdrop(ctx, outW, outH) {
  const grad = ctx.createRadialGradient(
    outW * 0.5, outH * 0.35, outW * 0.05,
    outW * 0.5, outH * 0.5, outW * 0.78
  );
  grad.addColorStop(0, '#172546');
  grad.addColorStop(0.55, '#0d1426');
  grad.addColorStop(1, '#070b14');
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, outW, outH);

  // Subtle decorative grid
  ctx.save();
  ctx.strokeStyle = 'rgba(76, 141, 255, 0.07)';
  ctx.lineWidth = 1;
  const step = Math.max(36, Math.round(outW / 24));
  for (let gx = 0; gx < outW; gx += step) {
    ctx.beginPath();
    ctx.moveTo(gx, 0);
    ctx.lineTo(gx, outH);
    ctx.stroke();
  }
  for (let gy = 0; gy < outH; gy += step) {
    ctx.beginPath();
    ctx.moveTo(0, gy);
    ctx.lineTo(outW, gy);
    ctx.stroke();
  }
  ctx.restore();
}

function drawWrappedCenteredText(ctx, text, centerX, startY, maxWidth, lineHeight) {
  const chars = Array.from(String(text || ''));
  const lines = [];
  let line = '';
  for (const ch of chars) {
    const test = line + ch;
    if (ctx.measureText(test).width > maxWidth && line.length > 0) {
      lines.push(line);
      line = ch;
    } else {
      line = test;
    }
  }
  if (line) lines.push(line);

  let y = startY;
  for (const ln of lines) {
    ctx.fillText(ln, centerX, y);
    y += lineHeight;
  }
  return y;
}

export function drawTitleCardFrame(ctx, outW, outH, item, localFrac, telopTemplate) {
  const scale = outH / 720;
  const fontFam = telopTemplate?.font_family || '"Noto Sans JP", "Yu Gothic UI", system-ui, sans-serif';
  const fade = localFrac < 0.14 ? localFrac / 0.14 : localFrac > 0.88 ? (1 - localFrac) / 0.12 : 1;

  drawCardBackdrop(ctx, outW, outH);
  ctx.save();
  ctx.globalAlpha = Math.max(0.08, Math.min(1, fade));
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';

  // Top accent badge
  ctx.font = `700 ${Math.round(15 * scale)}px ${fontFam}`;
  ctx.fillStyle = '#7db1ff';
  ctx.fillText(item.kicker || 'HIMOROGI WEB VIEWER', outW * 0.5, outH * 0.30);

  // Decorative accent bar
  const barW = Math.round(92 * scale);
  ctx.fillStyle = '#4c8dff';
  roundRectPath(ctx, outW * 0.5 - barW / 2, outH * 0.345, barW, Math.max(3, Math.round(4 * scale)), 2);
  ctx.fill();

  // Main headline
  ctx.font = `800 ${Math.round(36 * scale)}px ${fontFam}`;
  ctx.fillStyle = '#f8fafc';
  const nextY = drawWrappedCenteredText(
    ctx,
    item.headline,
    outW * 0.5,
    outH * 0.45,
    outW * 0.82,
    Math.round(48 * scale)
  );

  // Subline (model name / conversion preset)
  ctx.font = `600 ${Math.round(20 * scale)}px ${fontFam}`;
  ctx.fillStyle = '#cbd5e1';
  ctx.fillText(item.subline || '', outW * 0.5, Math.max(outH * 0.62, nextY + Math.round(16 * scale)));

  // Footer
  if (item.footer) {
    ctx.font = `500 ${Math.round(14 * scale)}px ${fontFam}`;
    ctx.fillStyle = '#94a3b8';
    ctx.fillText(item.footer, outW * 0.5, outH * 0.84);
  }
  ctx.restore();
}

export function drawEndCardFrame(ctx, outW, outH, item, localFrac, telopTemplate) {
  const scale = outH / 720;
  const fontFam = telopTemplate?.font_family || '"Noto Sans JP", "Yu Gothic UI", system-ui, sans-serif';
  const fade = localFrac < 0.16 ? localFrac / 0.16 : 1;

  drawCardBackdrop(ctx, outW, outH);
  ctx.save();
  ctx.globalAlpha = Math.max(0.08, Math.min(1, fade));
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';

  // Product name
  ctx.font = `800 ${Math.round(52 * scale)}px ${fontFam}`;
  ctx.fillStyle = '#f8fafc';
  ctx.fillText(item.productName || 'Himorogi', outW * 0.5, outH * 0.34);

  // Headline
  if (item.headline) {
    ctx.font = `600 ${Math.round(22 * scale)}px ${fontFam}`;
    ctx.fillStyle = '#cbd5e1';
    ctx.fillText(item.headline, outW * 0.5, outH * 0.47);
  }

  // Repository URL pill
  if (item.repoUrl) {
    ctx.font = `600 ${Math.round(19 * scale)}px "Consolas", "SFMono-Regular", monospace`;
    const urlW = ctx.measureText(item.repoUrl).width;
    const pillW = Math.min(outW * 0.86, urlW + Math.round(48 * scale));
    const pillH = Math.round(46 * scale);
    const px = outW * 0.5 - pillW / 2;
    const py = outH * 0.58 - pillH / 2;

    ctx.fillStyle = 'rgba(76, 141, 255, 0.18)';
    ctx.strokeStyle = 'rgba(76, 141, 255, 0.65)';
    ctx.lineWidth = Math.max(1.5, 1.5 * scale);
    roundRectPath(ctx, px, py, pillW, pillH, Math.round(10 * scale));
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = '#93c5fd';
    ctx.fillText(item.repoUrl, outW * 0.5, outH * 0.58 + 1);
  }

  // Meta summary
  if (item.metaLine) {
    ctx.font = `500 ${Math.round(15 * scale)}px ${fontFam}`;
    ctx.fillStyle = '#94a3b8';
    ctx.fillText(item.metaLine, outW * 0.5, outH * 0.76);
  }
  ctx.restore();
}
function drawSegmentVisualOverlay(ctx, outW, outH, item, localSec, runtimeData, telopTemplate) {
  const seg = item.segment;
  const mode = seg?.visual_mode;
  const scale = outH / 720;
  const fontFam = telopTemplate?.font_family || '"Noto Sans JP", "Yu Gothic UI", system-ui, sans-serif';
  const dur = Math.max(0.1, item.durationSec || 4.0);
  const localFrac = Math.max(0, Math.min(1, localSec / dur));

  if (mode === 'collider_toggle_motion' && runtimeData.colliderOverlayActive) {
    drawCornerBadge(ctx, 'コライダ表示 ON (自動生成)', outW * 0.5 + Math.round(14 * scale), Math.round(52 * scale), {
      accent: '#34d399',
      scale,
    });
    return;
  }

  if (mode === 'expression_cycle' && runtimeData.activeExpressionLabel) {
    drawCornerBadge(
      ctx,
      `表情テスト: ${runtimeData.activeExpressionLabel}`,
      outW * 0.5,
      Math.round(14 * scale),
      { accent: '#f5c04a', scale }
    );
    return;
  }

  if (mode === 'badge_showcase' && item.badgeCard) {
    ctx.save();
    const cardW = Math.round(370 * scale);
    const cardH = Math.round(112 * scale);
    const cx = outW - cardW - Math.round(24 * scale);
    const cy = Math.round(62 * scale);

    ctx.fillStyle = 'rgba(10, 18, 34, 0.88)';
    ctx.strokeStyle = 'rgba(52, 211, 153, 0.65)';
    ctx.lineWidth = Math.max(1.5, 1.5 * scale);
    roundRectPath(ctx, cx, cy, cardW, cardH, Math.round(10 * scale));
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = '#34d399';
    ctx.font = `700 ${Math.round(15 * scale)}px ${fontFam}`;
    ctx.textBaseline = 'top';
    ctx.fillText('✓ ' + item.badgeCard.status, cx + Math.round(16 * scale), cy + Math.round(14 * scale));

    ctx.fillStyle = '#f8fafc';
    ctx.font = `700 ${Math.round(19 * scale)}px ${fontFam}`;
    ctx.fillText(item.badgeCard.title, cx + Math.round(16 * scale), cy + Math.round(42 * scale));

    ctx.fillStyle = '#cbd5e1';
    ctx.font = `500 ${Math.round(13.5 * scale)}px ${fontFam}`;
    ctx.fillText(item.badgeCard.detail, cx + Math.round(16 * scale), cy + Math.round(74 * scale));
    ctx.restore();
    return;
  }

  if (mode === 'lint_overlay') {
    const lintReport = runtimeData.lintReport || null;
    const rawChecks = Array.isArray(lintReport?.checks) ? lintReport.checks : [];
    const displayRows = rawChecks.length > 0
      ? rawChecks.slice(0, 5).map((c) => ({
          sev: String(c.severity || 'ok').toUpperCase(),
          title: String(c.id || c.check_id || c.name || 'check'),
          evidence: String(c.message || c.summary || (c.evidence ? JSON.stringify(c.evidence).slice(0, 34) : '計測OK')),
        }))
      : [
          { sev: 'OK', title: 'structure.humanoid', evidence: '必須ボーン 100% 整合' },
          { sev: 'WARN', title: 'springbone.colliders', evidence: '未設定チェーンを数値検出' },
          { sev: 'INFO', title: 'expressions.presets', evidence: '不足プリセット候補を抽出' },
          { sev: 'OK', title: 'materials.mtoon', evidence: 'シェーダ種別とテクスチャ診断' },
          { sev: 'OK', title: 'metadata.license', evidence: '必須ライセンス項目を確認' },
        ];

    const activeIdx = Math.min(displayRows.length - 1, Math.floor(localFrac * displayRows.length));
    const s = lintReport?.summary || null;
    const headerSummary = s
      ? `全${s.total_checks ?? 21}項目 | err:${s.error ?? 0} warn:${s.warning ?? 0} ok:${s.ok ?? 0}`
      : '全 21 項目 診断パネル (重大度 + evidence)';

    ctx.save();
    const cardW = Math.round(410 * scale);
    const rowH = Math.round(34 * scale);
    const cardH = Math.round(58 * scale) + displayRows.length * rowH + Math.round(12 * scale);
    const cx = outW - cardW - Math.round(24 * scale);
    const cy = Math.round(56 * scale);

    ctx.fillStyle = 'rgba(10, 15, 28, 0.90)';
    ctx.strokeStyle = 'rgba(76, 141, 255, 0.55)';
    ctx.lineWidth = Math.max(1.5, 1.5 * scale);
    roundRectPath(ctx, cx, cy, cardW, cardH, Math.round(10 * scale));
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = '#93c5fd';
    ctx.font = `700 ${Math.round(15 * scale)}px ${fontFam}`;
    ctx.textBaseline = 'top';
    ctx.fillText('HIMOROGI LINT DIAGNOSTICS', cx + Math.round(14 * scale), cy + Math.round(12 * scale));

    ctx.fillStyle = '#cbd5e1';
    ctx.font = `500 ${Math.round(12.5 * scale)}px ${fontFam}`;
    ctx.fillText(headerSummary, cx + Math.round(14 * scale), cy + Math.round(33 * scale));

    for (let i = 0; i < displayRows.length; i += 1) {
      const r = displayRows[i];
      const ry = cy + Math.round(56 * scale) + i * rowH;
      const isHi = i === activeIdx;
      if (isHi) {
        ctx.fillStyle = 'rgba(76, 141, 255, 0.28)';
        roundRectPath(ctx, cx + Math.round(8 * scale), ry, cardW - Math.round(16 * scale), rowH - Math.round(4 * scale), Math.round(6 * scale));
        ctx.fill();
      }
      const sevColor =
        r.sev === 'ERROR' ? '#f87171' : r.sev === 'WARN' || r.sev === 'WARNING' ? '#f5c04a' : r.sev === 'INFO' ? '#60a5fa' : '#34d399';
      ctx.fillStyle = sevColor;
      ctx.font = `700 ${Math.round(11.5 * scale)}px "Consolas", monospace`;
      ctx.textBaseline = 'middle';
      ctx.fillText(r.sev.slice(0, 5), cx + Math.round(16 * scale), ry + (rowH - 4 * scale) / 2);

      ctx.fillStyle = isHi ? '#ffffff' : '#e2e8f0';
      ctx.font = `600 ${Math.round(12.5 * scale)}px ${fontFam}`;
      const lineTxt = `${r.title} — ${r.evidence}`.slice(0, 38);
      ctx.fillText(lineTxt, cx + Math.round(68 * scale), ry + (rowH - 4 * scale) / 2);
    }
    ctx.restore();
    return;
  }

  if (mode === 'annotate_overlay') {
    const colliderCount = runtimeData.colliderCountLabel || '自動生成済み';
    ctx.save();
    const cardW = Math.round(380 * scale);
    const cardH = Math.round(122 * scale);
    const cx = outW - cardW - Math.round(24 * scale);
    const cy = Math.round(58 * scale);

    ctx.fillStyle = 'rgba(10, 15, 28, 0.88)';
    ctx.strokeStyle = 'rgba(56, 189, 248, 0.6)';
    ctx.lineWidth = Math.max(1.5, 1.5 * scale);
    roundRectPath(ctx, cx, cy, cardW, cardH, Math.round(10 * scale));
    ctx.fill();
    ctx.stroke();

    ctx.textBaseline = 'top';
    ctx.fillStyle = '#38bdf8';
    ctx.font = `700 ${Math.round(14.5 * scale)}px ${fontFam}`;
    ctx.fillText('AUTO ANNOTATE & COLLIDERS', cx + Math.round(16 * scale), cy + Math.round(12 * scale));

    ctx.fillStyle = '#f8fafc';
    ctx.font = `600 ${Math.round(14 * scale)}px ${fontFam}`;
    ctx.fillText('✓ VRMC_vrm firstPerson.meshAnnotations 自動分類', cx + Math.round(16 * scale), cy + Math.round(40 * scale));
    ctx.fillText(`✓ ボディ・コライダ自動配置: ${colliderCount}`, cx + Math.round(16 * scale), cy + Math.round(66 * scale));
    ctx.fillStyle = '#94a3b8';
    ctx.font = `500 ${Math.round(12.5 * scale)}px ${fontFam}`;
    ctx.fillText('右画面に生成コライダをオーバーレイ表示中', cx + Math.round(16 * scale), cy + Math.round(93 * scale));
    ctx.restore();
    return;
  }

  if (mode === 'batch_showcase') {
    const batchItems = Array.isArray(runtimeData.batchItems) && runtimeData.batchItems.length > 0
      ? runtimeData.batchItems.slice(0, 4)
      : [
          { name: `${runtimeData.modelName || 'Avatar'}_01.vrm`, status: 'success' },
          { name: 'Avatar_02_VRM0.vrm', status: 'success' },
          { name: 'Avatar_03_Outfit.vrm', status: 'success' },
          { name: 'Avatar_04_Extra.vrm', status: 'success' },
        ];
    const activeIdx = Math.min(batchItems.length - 1, Math.floor(localFrac * batchItems.length));

    ctx.save();
    const cardW = Math.round(390 * scale);
    const rowH = Math.round(34 * scale);
    const cardH = Math.round(64 * scale) + batchItems.length * rowH + Math.round(12 * scale);
    const cx = outW - cardW - Math.round(24 * scale);
    const cy = Math.round(56 * scale);

    ctx.fillStyle = 'rgba(10, 15, 28, 0.90)';
    ctx.strokeStyle = 'rgba(167, 139, 250, 0.6)';
    ctx.lineWidth = Math.max(1.5, 1.5 * scale);
    roundRectPath(ctx, cx, cy, cardW, cardH, Math.round(10 * scale));
    ctx.fill();
    ctx.stroke();

    ctx.textBaseline = 'top';
    ctx.fillStyle = '#c4b5fd';
    ctx.font = `700 ${Math.round(14.5 * scale)}px ${fontFam}`;
    ctx.fillText('BATCH PIPELINE & AGGREGATE REPORT', cx + Math.round(14 * scale), cy + Math.round(12 * scale));

    const doneCount = Math.min(batchItems.length, activeIdx + 1);
    ctx.fillStyle = '#cbd5e1';
    ctx.font = `500 ${Math.round(12.5 * scale)}px ${fontFam}`;
    ctx.fillText(`一括処理進行: ${doneCount} / ${batchItems.length} ファイル完了・集約レポート生成`, cx + Math.round(14 * scale), cy + Math.round(34 * scale));

    for (let i = 0; i < batchItems.length; i += 1) {
      const b = batchItems[i];
      const ry = cy + Math.round(60 * scale) + i * rowH;
      const isActive = i === activeIdx;
      const isDone = i <= activeIdx;
      if (isActive) {
        ctx.fillStyle = 'rgba(167, 139, 250, 0.25)';
        roundRectPath(ctx, cx + Math.round(8 * scale), ry, cardW - Math.round(16 * scale), rowH - Math.round(4 * scale), Math.round(6 * scale));
        ctx.fill();
      }
      ctx.textBaseline = 'middle';
      ctx.fillStyle = isDone ? (b.status === 'error' ? '#f87171' : '#34d399') : '#64748b';
      ctx.font = `700 ${Math.round(13 * scale)}px ${fontFam}`;
      ctx.fillText(isDone ? (b.status === 'error' ? '✕' : '✓') : '…', cx + Math.round(18 * scale), ry + (rowH - 4 * scale) / 2);

      ctx.fillStyle = isActive ? '#ffffff' : '#e2e8f0';
      ctx.font = `600 ${Math.round(12.5 * scale)}px ${fontFam}`;
      ctx.fillText(String(b.name || `Model_${i + 1}.vrm`).slice(0, 34), cx + Math.round(40 * scale), ry + (rowH - 4 * scale) / 2);
    }
    ctx.restore();
    return;
  }

  if (mode === 'verify_showcase') {
    const verifyReport = runtimeData.verifyReport || null;
    const broken = verifyReport?.summary?.total_broken_refs ?? 0;
    const checks = [
      'glTF ノード・親子階層整合',
      'メッシュ・プリミティブ参照整合',
      'スキン・ジョイント参照整合',
      'VRMC_springBone 参照整合',
      '表情モーフ・マテリアル参照整合',
    ];
    const revealed = Math.min(checks.length, Math.floor(localFrac * (checks.length + 1)) + 1);

    ctx.save();
    const cardW = Math.round(390 * scale);
    const rowH = Math.round(30 * scale);
    const cardH = Math.round(66 * scale) + checks.length * rowH + Math.round(12 * scale);
    const cx = outW - cardW - Math.round(24 * scale);
    const cy = Math.round(56 * scale);

    ctx.fillStyle = 'rgba(10, 15, 28, 0.90)';
    ctx.strokeStyle = broken === 0 ? 'rgba(52, 211, 153, 0.65)' : 'rgba(248, 113, 113, 0.65)';
    ctx.lineWidth = Math.max(1.5, 1.5 * scale);
    roundRectPath(ctx, cx, cy, cardW, cardH, Math.round(10 * scale));
    ctx.fill();
    ctx.stroke();

    ctx.textBaseline = 'top';
    ctx.fillStyle = broken === 0 ? '#34d399' : '#f87171';
    ctx.font = `700 ${Math.round(15 * scale)}px ${fontFam}`;
    ctx.fillText(
      broken === 0 ? '✓ AUTO VERIFY — 全項目通過 (破損参照 0 件)' : `⚠ AUTO VERIFY — 破損参照 ${broken} 件検出`,
      cx + Math.round(14 * scale),
      cy + Math.round(12 * scale)
    );

    ctx.fillStyle = '#94a3b8';
    ctx.font = `500 ${Math.round(12 * scale)}px ${fontFam}`;
    ctx.fillText('vrm_output_verify.py 参照整合性チェック', cx + Math.round(14 * scale), cy + Math.round(36 * scale));

    for (let i = 0; i < checks.length; i += 1) {
      const ry = cy + Math.round(60 * scale) + i * rowH;
      const done = i < revealed;
      ctx.textBaseline = 'middle';
      ctx.fillStyle = done ? '#34d399' : '#64748b';
      ctx.font = `700 ${Math.round(13 * scale)}px ${fontFam}`;
      ctx.fillText(done ? '✓' : '…', cx + Math.round(18 * scale), ry + rowH / 2);

      ctx.fillStyle = done ? '#f8fafc' : '#94a3b8';
      ctx.font = `600 ${Math.round(12.5 * scale)}px ${fontFam}`;
      ctx.fillText(checks[i], cx + Math.round(40 * scale), ry + rowH / 2);
    }
    ctx.restore();
  }
}
/**
 * Draw fixed-template lower-third telop bar onto the 2D compositing canvas.
 * Font, position, and colors are fixed by `telopTemplate`; only text varies.
 */
export function drawFixedTemplateTelopBar(ctx, outW, outH, item, { speedInfo, overallFrac, telopTemplate }) {
  const scale = outH / 720;
  const tpl = telopTemplate || {};
  const fontFam = tpl.font_family || '"Noto Sans JP", "Yu Gothic UI", system-ui, sans-serif';
  const accent = item.segment?.featured
    ? (tpl.featured_accent_color || '#f5c04a')
    : (tpl.accent_color || '#4c8dff');

  const marginX = Math.round(outW * 0.03);
  const marginBottom = Math.round(outH * 0.032);
  const barW = outW - marginX * 2;
  const barH = Math.round(108 * scale);
  const barX = marginX;
  const barY = outH - marginBottom - barH;

  ctx.save();

  ctx.fillStyle = tpl.backdrop_rgba || 'rgba(10, 15, 28, 0.84)';
  ctx.strokeStyle = tpl.border_rgba || 'rgba(148, 163, 184, 0.34)';
  ctx.lineWidth = Math.max(1, scale);
  roundRectPath(ctx, barX, barY, barW, barH, Math.round(12 * scale));
  ctx.fill();
  ctx.stroke();

  const stripeW = Math.max(5, Math.round(7 * scale));
  ctx.fillStyle = accent;
  roundRectPath(ctx, barX + Math.round(10 * scale), barY + Math.round(14 * scale), stripeW, barH - Math.round(28 * scale), 3);
  ctx.fill();

  const textX = barX + Math.round(28 * scale);
  const maxTextW = barW - Math.round(260 * scale);

  ctx.textBaseline = 'top';
  ctx.fillStyle = tpl.headline_color || '#f8fafc';
  ctx.font = `800 ${Math.round(30 * scale)}px ${fontFam}`;
  ctx.fillText(item.headline || '', textX, barY + Math.round(14 * scale), maxTextW);

  ctx.fillStyle = tpl.subline_color || '#cbd5e1';
  ctx.font = `600 ${Math.round(19 * scale)}px ${fontFam}`;
  ctx.fillText(item.subline || '', textX, barY + Math.round(54 * scale), maxTextW);

  ctx.textAlign = 'right';
  const rightX = barX + barW - Math.round(18 * scale);
  if (item.metaLine) {
    ctx.fillStyle = '#94a3b8';
    ctx.font = `500 ${Math.round(13.5 * scale)}px ${fontFam}`;
    ctx.fillText(item.metaLine, rightX, barY + Math.round(62 * scale), Math.round(380 * scale));
  }

  const segTag = `${(item.segmentIndex ?? 0) + 1} / ${item.segmentTotal ?? 1}`;
  ctx.fillStyle = '#93c5fd';
  ctx.font = `700 ${Math.round(13.5 * scale)}px "Consolas", monospace`;
  ctx.fillText(segTag, rightX, barY + Math.round(16 * scale));

  if (speedInfo && speedInfo.inRamp) {
    const label = speedInfo.label || `${speedInfo.speed.toFixed(1)}x`;
    ctx.font = `700 ${Math.round(13 * scale)}px ${fontFam}`;
    const tw = ctx.measureText(label).width;
    const pillW = tw + Math.round(22 * scale);
    const pillH = Math.round(24 * scale);
    const pillX = rightX - Math.round(64 * scale) - pillW;
    const pillY = barY + Math.round(12 * scale);
    ctx.fillStyle = 'rgba(245, 192, 74, 0.22)';
    ctx.strokeStyle = 'rgba(245, 192, 74, 0.85)';
    ctx.lineWidth = Math.max(1, scale);
    roundRectPath(ctx, pillX, pillY, pillW, pillH, Math.round(6 * scale));
    ctx.fill();
    ctx.stroke();

    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#ffd670';
    ctx.fillText(label, pillX + pillW / 2, pillY + pillH / 2 + 0.5);
  }

  const progH = Math.max(3, Math.round(4 * scale));
  const progY = barY + barH - progH;
  ctx.fillStyle = 'rgba(148, 163, 184, 0.18)';
  ctx.fillRect(barX + Math.round(10 * scale), progY, barW - Math.round(20 * scale), progH);
  ctx.fillStyle = accent;
  ctx.fillRect(
    barX + Math.round(10 * scale),
    progY,
    Math.max(0, Math.min(1, overallFrac || 0)) * (barW - Math.round(20 * scale)),
    progH
  );

  ctx.restore();
}

/**
 * Draw one composited segment frame in either:
 *   - 'side_by_side': Left=Before, Right=After with permanent Before/After labels
 *   - 'wipe': Full-screen Before & After with animated horizontal wipe divider
 */
export function drawSegmentComparisonFrame(
  ctx,
  outW,
  outH,
  leftCanvas,
  rightCanvas,
  item,
  localSec,
  { backdropColor = '#131722', speedInfo, overallFrac, runtimeData = {}, telopTemplate } = {}
) {
  const scale = outH / 720;
  ctx.fillStyle = backdropColor;
  ctx.fillRect(0, 0, outW, outH);

  const hasAfterCanvas = Boolean(rightCanvas && rightCanvas.width > 0 && rightCanvas.height > 0);
  const afterSrc = hasAfterCanvas ? rightCanvas : leftCanvas;

  if (item.layout === 'wipe') {
    const afterRatio = computeWipeAfterRatio(localSec, item.durationSec);
    const splitX = Math.round(outW * afterRatio);

    drawCanvasContain(ctx, leftCanvas, 0, 0, outW, outH);

    if (splitX > 0) {
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, 0, splitX, outH);
      ctx.clip();
      ctx.fillStyle = backdropColor;
      ctx.fillRect(0, 0, splitX, outH);
      drawCanvasContain(ctx, afterSrc, 0, 0, outW, outH);
      ctx.restore();
    }

    if (splitX > 2 && splitX < outW - 2) {
      ctx.save();
      ctx.fillStyle = '#f8fafc';
      ctx.shadowColor = 'rgba(76, 141, 255, 0.85)';
      ctx.shadowBlur = Math.round(10 * scale);
      ctx.fillRect(splitX - Math.max(1, Math.round(1.5 * scale)), 0, Math.max(2, Math.round(3 * scale)), outH);
      ctx.shadowBlur = 0;

      const hr = Math.round(16 * scale);
      ctx.fillStyle = 'rgba(15, 23, 42, 0.92)';
      ctx.strokeStyle = '#f8fafc';
      ctx.lineWidth = Math.max(2, 2 * scale);
      ctx.beginPath();
      ctx.arc(splitX, outH * 0.44, hr, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = '#f8fafc';
      ctx.font = `700 ${Math.round(13 * scale)}px system-ui, sans-serif`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('◀▶', splitX, outH * 0.44 + 0.5);
      ctx.restore();
    }

    if (afterRatio > 0.08) {
      drawCornerBadge(ctx, '変換後 (After)', Math.round(16 * scale), Math.round(16 * scale), {
        accent: '#34d399',
        scale,
      });
    }
    if (afterRatio < 0.92) {
      drawCornerBadge(ctx, '変換前 (Before)', outW - Math.round(16 * scale), Math.round(16 * scale), {
        accent: '#94a3b8',
        alignRight: true,
        scale,
      });
    }
  } else {
    const halfW = Math.floor(outW / 2);
    const rightW = outW - halfW;

    drawCanvasContain(ctx, leftCanvas, 0, 0, halfW, outH);
    drawCanvasContain(ctx, afterSrc, halfW, 0, rightW, outH);

    ctx.fillStyle = 'rgba(148, 163, 184, 0.42)';
    ctx.fillRect(halfW - 1, 0, 2, outH);

    drawCornerBadge(ctx, '変換前 (Before)', Math.round(16 * scale), Math.round(16 * scale), {
      accent: '#94a3b8',
      scale,
    });
    drawCornerBadge(ctx, '変換後 (After)', halfW + Math.round(16 * scale), Math.round(16 * scale), {
      accent: '#34d399',
      scale,
    });
  }

  drawSegmentVisualOverlay(ctx, outW, outH, item, localSec, runtimeData, telopTemplate);

  drawFixedTemplateTelopBar(ctx, outW, outH, item, {
    speedInfo,
    overallFrac,
    telopTemplate,
  });
}
/**
 * Continuous Promo Video Preview & Single-Video Recording Session.
 * Plays selected timeline items sequentially and (when `record=true`) exports ONE video
 * via canvas.captureStream() + MediaRecorder with zero intermediate files.
 */
export class PromoVideoSession {
  constructor(comparison) {
    this.comparison = comparison;
    this.running = false;
    this.recording = false;
    this.cancelled = false;
    this._mediaRecorder = null;
    this._stream = null;
    this._chunks = [];
    this._savedState = null;
    this._finishResolve = null;
    this._finishReject = null;
    this._pendingFinalMeta = null;
  }

  isRunning() {
    return this.running;
  }

  isRecording() {
    return this.recording;
  }

  cancel() {
    if (!this.running) return;
    this.cancelled = true;
    this._stopAndFinalize({ cancelled: true });
  }

  run({
    catalog,
    timeline,
    record = false,
    format = 'auto',
    width = 1280,
    height = 720,
    fps = 30,
    bitrateMbps = 8,
    hideHelpers = true,
    backdropColor = '#131722',
    modelStem = 'himorogi',
    previewCanvas = null,
    runtimeData = {},
    onProgress = null,
  } = {}) {
    if (this.running) {
      return Promise.reject(new Error('売り動画のプレビューまたは書き出しがすでに実行中です。'));
    }
    if (!timeline || !Array.isArray(timeline.items) || timeline.items.length === 0) {
      return Promise.reject(new Error('再生するセグメントまたはカードが 1 件も選択されていません。'));
    }

    let mimeChoice = null;
    if (record) {
      mimeChoice = resolveVideoMimeChoice(format);
      if (!mimeChoice.ok || !mimeChoice.mimeType) {
        return Promise.reject(new Error(mimeChoice.fallbackNote || 'このブラウザは動画録画に対応していません。'));
      }
    }

    const outW = clampInt(width, 320, 2560, 1280);
    const outH = clampInt(height, 320, 2560, 720);
    const outFps = clampInt(fps, 15, 60, 30);
    const bitsPerSecond = clampInt(Number(bitrateMbps || 8) * 1_000_000, 1_000_000, 24_000_000, 8_000_000);

    const recordCanvas = document.createElement('canvas');
    recordCanvas.width = outW;
    recordCanvas.height = outH;
    const recordCtx = recordCanvas.getContext('2d', { alpha: false });
    if (!recordCtx) {
      return Promise.reject(new Error('合成用 2D キャンバスの初期化に失敗しました。'));
    }
    if (record && typeof recordCanvas.captureStream !== 'function') {
      return Promise.reject(new Error('このブラウザは canvas.captureStream() に対応していません。'));
    }

    let previewCtx = null;
    if (previewCanvas) {
      previewCanvas.width = outW;
      previewCanvas.height = outH;
      previewCtx = previewCanvas.getContext('2d', { alpha: false });
    }

    this._captureViewerState(hideHelpers);

    this.running = true;
    this.recording = Boolean(record);
    this.cancelled = false;
    this._chunks = [];

    const totalDurationSec = Math.max(0.5, Number(timeline.totalDurationSec || 1));
    const telopTemplate = catalog?.telop_template || {};
    const leftPane = this.comparison.leftPane;
    const rightPane = this.comparison.rightPane;

    let activeItemIndex = -1;
    let secondaryMotionSwitched = false;
    let lastColliderOverlayOn = null;
    let lastExprName = null;
    let framesRendered = 0;
    let startedMs = performance.now();
    let finalMime = mimeChoice?.mimeType || 'video/webm';
    let finalExt = mimeChoice?.ext || '.webm';
    let finalFallbackNote = mimeChoice?.fallbackNote || '';

    const activateItem = (item) => {
      secondaryMotionSwitched = false;
      lastColliderOverlayOn = null;
      lastExprName = null;

      if (item.kind === 'title_card' || item.kind === 'end_card') {
        this.comparison.setPlaybackSpeed(1.0);
        this.comparison.setExpressionPreview('neutral', 1.0);
        leftPane.setSpringBoneOverlayVisibleForCapture(false);
        rightPane.setSpringBoneOverlayVisibleForCapture(false);
        return;
      }

      const seg = item.segment;
      this.comparison.setCameraLinked(true);
      this.comparison.setLoop(true);
      this.comparison.setPlaybackSpeed(1.0);
      this.comparison.setExpressionPreview('neutral', 1.0);

      if (seg.preset_motion) {
        const applied = this.comparison.setPresetMotion(seg.preset_motion, { autoPlay: true });
        if (!applied) {
          this.comparison.setPresetPose(seg.pose_id || 'apose');
        }
      } else {
        this.comparison.setPresetPose(seg.pose_id || 'apose');
        this.comparison.setPlaying(true);
      }

      try {
        leftPane.session?.update(0, this.comparison.syncState);
        rightPane.session?.update(0, this.comparison.syncState);
      } catch {
        // Ignore when pane has no loaded session
      }

      if (item.cameraPreset) {
        applyPromoCameraPreset(this.comparison, item.cameraPreset);
      }

      if (seg.visual_mode === 'annotate_overlay') {
        leftPane.setSpringBoneOverlayVisibleForCapture(false);
        rightPane.setSpringBoneOverlayVisibleForCapture(true);
        rightPane.setSpringBoneOverlayState({
          showChains: Boolean(seg.overlay_options?.show_chains),
          showColliders: true,
        });
        lastColliderOverlayOn = true;
      } else {
        leftPane.setSpringBoneOverlayVisibleForCapture(false);
        rightPane.setSpringBoneOverlayVisibleForCapture(false);
        lastColliderOverlayOn = false;
      }
    };

    const stepAndCompositeFrame = () => {
      if (!this.running || this.cancelled) return;

      const elapsedSec = Math.max(0, (performance.now() - startedMs) / 1000);
      if (elapsedSec >= totalDurationSec) {
        this._stopAndFinalize({
          cancelled: false,
          meta: {
            outW,
            outH,
            outFps,
            finalMime,
            finalExt,
            finalFallbackNote,
            modelStem,
            elapsedSec: totalDurationSec,
            framesRendered,
          },
        });
        return;
      }

      let itemIdx = timeline.items.length - 1;
      for (let i = 0; i < timeline.items.length; i += 1) {
        if (elapsedSec >= timeline.items[i].startSec && elapsedSec < timeline.items[i].endSec) {
          itemIdx = i;
          break;
        }
      }
      const item = timeline.items[itemIdx];
      const localSec = Math.max(0, elapsedSec - item.startSec);
      const localFrac = Math.max(0, Math.min(1, localSec / Math.max(0.1, item.durationSec)));
      const overallFrac = Math.max(0, Math.min(1, elapsedSec / totalDurationSec));

      if (itemIdx !== activeItemIndex) {
        activeItemIndex = itemIdx;
        activateItem(item);
      }

      if (item.kind === 'title_card') {
        drawTitleCardFrame(recordCtx, outW, outH, item, localFrac, telopTemplate);
      } else if (item.kind === 'end_card') {
        drawEndCardFrame(recordCtx, outW, outH, item, localFrac, telopTemplate);
      } else {
        const seg = item.segment;

        if (
          seg.secondary_preset_motion &&
          !secondaryMotionSwitched &&
          localSec >= Number(seg.secondary_switch_sec ?? seg.duration_sec * 0.5)
        ) {
          secondaryMotionSwitched = true;
          this.comparison.setPresetMotion(seg.secondary_preset_motion, { autoPlay: true });
        }

        const speedInfo = evaluateSegmentSpeed(seg, localSec);
        if (Math.abs((this.comparison.syncState.playbackSpeed || 1) - speedInfo.speed) > 1e-3) {
          this.comparison.setPlaybackSpeed(speedInfo.speed);
        }

        let colliderActive = Boolean(lastColliderOverlayOn);
        if (seg.visual_mode === 'collider_toggle_motion') {
          const win = seg.overlay_options?.toggle_window_sec || [1.1, 3.6];
          const shouldShow = localSec >= Number(win[0]) && localSec <= Number(win[1]);
          if (shouldShow !== lastColliderOverlayOn) {
            lastColliderOverlayOn = shouldShow;
            rightPane.setSpringBoneOverlayVisibleForCapture(shouldShow);
            if (shouldShow) {
              rightPane.setSpringBoneOverlayState({
                showChains: Boolean(seg.overlay_options?.show_chains),
                showColliders: true,
              });
            }
          }
          colliderActive = shouldShow;
        }

        let activeExprLabel = '';
        if (seg.visual_mode === 'expression_cycle') {
          const seq = Array.isArray(seg.expression_sequence) && seg.expression_sequence.length > 0
            ? seg.expression_sequence
            : ['happy', 'surprised', 'angry', 'sad', 'relaxed'];
          const eIdx = Math.min(seq.length - 1, Math.floor(localFrac * seq.length));
          const exprName = seq[eIdx];
          activeExprLabel = exprName;
          if (exprName !== lastExprName) {
            lastExprName = exprName;
            this.comparison.setExpressionPreview(exprName, 1.0);
          }
        }

        if (seg.visual_mode === 'batch_showcase' && item.cameraPreset) {
          const sweepDeg = Math.sin(localFrac * Math.PI * 2) * 18;
          applyPromoCameraPreset(this.comparison, item.cameraPreset, { azimuthOffsetDeg: sweepDeg });
        }

        const frameRuntimeData = {
          ...runtimeData,
          colliderOverlayActive: colliderActive,
          activeExpressionLabel: activeExprLabel,
        };

        drawSegmentComparisonFrame(
          recordCtx,
          outW,
          outH,
          leftPane.renderer?.domElement,
          rightPane.renderer?.domElement,
          item,
          localSec,
          {
            backdropColor,
            speedInfo,
            overallFrac,
            runtimeData: frameRuntimeData,
            telopTemplate,
          }
        );
      }

      if (previewCtx) {
        previewCtx.drawImage(recordCanvas, 0, 0, outW, outH);
      }

      framesRendered += 1;
      if (typeof onProgress === 'function') {
        onProgress({
          isRecording: this.recording,
          itemId: item.id,
          itemKind: item.kind,
          currentLabel: item.label,
          itemIndex: itemIdx,
          totalItems: timeline.items.length,
          overallFraction: overallFrac,
          elapsedSec,
          totalDurationSec,
          framesRendered,
        });
      }
    };

    return new Promise((resolve, reject) => {
      this._finishResolve = resolve;
      this._finishReject = reject;

      if (record) {
        const stream = recordCanvas.captureStream(outFps);
        this._stream = stream;

        let recorder;
        try {
          recorder = new MediaRecorder(stream, {
            mimeType: mimeChoice.mimeType,
            videoBitsPerSecond: bitsPerSecond,
          });
        } catch {
          recorder = new MediaRecorder(stream, { mimeType: mimeChoice.mimeType });
        }

        finalMime = recorder.mimeType || mimeChoice.mimeType;
        finalExt = finalMime.startsWith('video/mp4') ? '.mp4' : (mimeChoice.ext || '.webm');
        this._mediaRecorder = recorder;

        recorder.ondataavailable = (evt) => {
          if (evt.data && evt.data.size > 0) {
            this._chunks.push(evt.data);
          }
        };

        recorder.onerror = (evt) => {
          const err = evt?.error || new Error('売り動画の MediaRecorder 録画中にエラーが発生しました。');
          this._cleanupAndRestore();
          if (this._finishReject) {
            const rej = this._finishReject;
            this._finishResolve = null;
            this._finishReject = null;
            rej(err);
          }
        };

        recorder.onstop = () => {
          const wasCancelled = this.cancelled;
          const stopMeta = this._pendingFinalMeta || {
            outW,
            outH,
            outFps,
            finalMime,
            finalExt,
            finalFallbackNote,
            modelStem,
            elapsedSec: Math.max(0.1, (performance.now() - startedMs) / 1000),
            framesRendered,
          };
          const chunksCopy = this._chunks.slice();
          this._cleanupAndRestore();

          if (this._finishResolve) {
            const res = this._finishResolve;
            this._finishResolve = null;
            this._finishReject = null;
            if (wasCancelled) {
              res({ cancelled: true, recorded: true });
            } else {
              const blob = new Blob(chunksCopy, { type: stopMeta.finalMime });
              const stem = sanitizeFileStem(stopMeta.modelStem);
              const fileName = `${stem}_promo_${stopMeta.outW}x${stopMeta.outH}_${makeTimestampTag()}${stopMeta.finalExt}`;
              res({
                cancelled: false,
                recorded: true,
                blob,
                fileName,
                mimeType: stopMeta.finalMime,
                ext: stopMeta.finalExt,
                width: stopMeta.outW,
                height: stopMeta.outH,
                fps: stopMeta.outFps,
                durationSec: stopMeta.elapsedSec,
                framesRecorded: stopMeta.framesRendered,
                byteLength: blob.size,
                fallbackNote: stopMeta.finalFallbackNote,
              });
            }
          }
        };

        startedMs = performance.now();
        stepAndCompositeFrame();
        this.comparison.setPostRenderHook(stepAndCompositeFrame);
        recorder.start(250);
      } else {
        startedMs = performance.now();
        stepAndCompositeFrame();
        this.comparison.setPostRenderHook(stepAndCompositeFrame);
      }
    });
  }

  _stopAndFinalize({ cancelled = false, meta = null } = {}) {
    this._pendingFinalMeta = meta;
    if (this.comparison) {
      this.comparison.setPostRenderHook(null);
    }

    if (this.recording && this._mediaRecorder && this._mediaRecorder.state !== 'inactive') {
      try {
        this._mediaRecorder.stop();
        return;
      } catch {
        // Fall through
      }
    }

    this._cleanupAndRestore();
    if (this._finishResolve) {
      const res = this._finishResolve;
      this._finishResolve = null;
      this._finishReject = null;
      res({
        cancelled: Boolean(cancelled),
        recorded: false,
        durationSec: meta?.elapsedSec || 0,
        framesRendered: meta?.framesRendered || 0,
      });
    }
  }

  _captureViewerState(hideHelpers) {
    const leftPane = this.comparison.leftPane;
    const rightPane = this.comparison.rightPane;
    const snap = this.comparison.getPlaybackSnapshot();

    this._savedState = {
      hideHelpers: Boolean(hideHelpers),
      leftHelpers: leftPane.getHelpersVisible(),
      rightHelpers: rightPane.getHelpersVisible(),
      cameraLinked: this.comparison.cameraLinked,
      leftCamPos: leftPane.camera ? leftPane.camera.position.clone() : null,
      leftCamTarget: leftPane.controls ? leftPane.controls.target.clone() : null,
      rightCamPos: rightPane.camera ? rightPane.camera.position.clone() : null,
      rightCamTarget: rightPane.controls ? rightPane.controls.target.clone() : null,
      playback: {
        mode: snap.mode,
        playing: snap.playing,
        playbackSpeed: snap.playbackSpeed,
        loop: snap.loop,
        presetPoseId: snap.presetPoseId,
        testMotionId: snap.testMotionId,
        presetMotionId: snap.presetMotionId,
        currentTime: snap.currentTime,
        expressionName: snap.expressionName,
        expressionWeight: snap.expressionWeight,
        expressionWeights: { ...(snap.expressionWeights || {}) },
      },
    };

    if (hideHelpers) {
      leftPane.setHelpersVisible({ grid: false, axes: false });
      rightPane.setHelpersVisible({ grid: false, axes: false });
    }
    leftPane.setDiagnosticsHudHiddenForCapture(true);
    rightPane.setDiagnosticsHudHiddenForCapture(true);
  }

  _cleanupAndRestore() {
    this.running = false;
    this.recording = false;
    if (this.comparison) {
      this.comparison.setPostRenderHook(null);
    }
    if (this._stream) {
      for (const track of this._stream.getTracks()) {
        try {
          track.stop();
        } catch {
          // Ignore
        }
      }
      this._stream = null;
    }
    this._mediaRecorder = null;
    this._chunks = [];
    this._pendingFinalMeta = null;

    const st = this._savedState;
    if (st && this.comparison) {
      const leftPane = this.comparison.leftPane;
      const rightPane = this.comparison.rightPane;

      if (st.hideHelpers) {
        leftPane.setHelpersVisible(st.leftHelpers);
        rightPane.setHelpersVisible(st.rightHelpers);
      }
      leftPane.setDiagnosticsHudHiddenForCapture(false);
      rightPane.setDiagnosticsHudHiddenForCapture(false);
      leftPane.setSpringBoneOverlayVisibleForCapture(true);
      rightPane.setSpringBoneOverlayVisibleForCapture(true);

      const prevSync = this.comparison.isSyncingCamera;
      this.comparison.isSyncingCamera = true;
      try {
        if (st.leftCamPos && leftPane.camera) leftPane.camera.position.copy(st.leftCamPos);
        if (st.leftCamTarget && leftPane.controls) {
          leftPane.controls.target.copy(st.leftCamTarget);
          leftPane.controls.update();
        }
        if (st.rightCamPos && rightPane.camera) rightPane.camera.position.copy(st.rightCamPos);
        if (st.rightCamTarget && rightPane.controls) {
          rightPane.controls.target.copy(st.rightCamTarget);
          rightPane.controls.update();
        }
      } finally {
        this.comparison.isSyncingCamera = prevSync;
      }
      this.comparison.setCameraLinked(st.cameraLinked);

      const pb = st.playback;
      this.comparison.setPlaybackSpeed(pb.playbackSpeed);
      this.comparison.setLoop(pb.loop);
      if (pb.mode === 'preset' && pb.presetMotionId) {
        this.comparison.setPresetMotion(pb.presetMotionId, { autoPlay: pb.playing });
      } else if (pb.mode === 'motion' && pb.testMotionId) {
        this.comparison.setTestMotion(pb.testMotionId, { autoPlay: pb.playing });
      } else if (pb.mode === 'pose' && pb.presetPoseId) {
        this.comparison.setPresetPose(pb.presetPoseId);
      } else if (pb.mode === 'sway') {
        this.comparison.setAutoSwayMode();
      }
      this.comparison.setPlaying(pb.playing);
      if (pb.expressionWeights && Object.keys(pb.expressionWeights).length > 0) {
        this.comparison.setExpressionWeightsMap(pb.expressionWeights);
      } else {
        this.comparison.setExpressionPreview(pb.expressionName || 'neutral', pb.expressionWeight ?? 1.0);
      }

      this._savedState = null;
    }
  }
}