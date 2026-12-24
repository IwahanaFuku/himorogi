/**
 * Renderers for the check, single-stage and batch views.
 * Problems come first; passing checks and raw evidence stay one click away.
 */

import {
  brokenRefsHtml,
  cappedList,
  escapeHtml,
  extractStageItems,
  rawDetails,
  unknownChunksHtml,
} from './report-renderer.js';
import { checkFinding, checkTitle, stageLabel } from './labels.js';

function safeHttpUrl(url) {
  if (typeof url !== 'string') return null;
  const trimmed = url.trim();
  return /^https?:\/\//.test(trimmed) ? trimmed : null;
}

// PMX terms dictionary (reference only; it never changes the verdict)
const MATCH_LABELS = {
  exact_sha256: '辞書の文章と完全に同じです。',
  normalized_text: '空白と改行を除くと、辞書の文章と同じです。',
};

export function renderDictLinkSectionHtml(dictLinkResult, meta = {}) {
  if (!dictLinkResult) return '';
  const label = meta.dictionaryLabel || '規約の辞書';

  if (dictLinkResult.status !== 'ok') {
    const errs = (dictLinkResult.errors || [dictLinkResult.error_code || '原因は分かりません。']);
    return `<div class="alert err"><strong>辞書と照合できませんでした</strong>${errs.map((e) => `<p>${escapeHtml(e)}</p>`).join('')}</div>`;
  }

  const records = dictLinkResult.record_matches || [];
  const rows = records.map((rec) => {
    const entries = (rec.matched_entries || []).map((ent) => {
      const url = safeHttpUrl(ent.listing_url);
      const name = escapeHtml(ent.model_name || ent.record_id || '');
      const facts = [ent.model_author && `作者 ${ent.model_author}`, ent.category, ent.clause_verdict, ent.review_status]
        .filter(Boolean).map(escapeHtml).join('、');
      return `<li>${url ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${name}</a>` : name} <span class="muted">${facts}</span></li>`;
    });
    return (
      `<li><strong>${escapeHtml(String(rec.origin || rec.terms_record_id || '').split('/').pop())}</strong><br />` +
      `${escapeHtml(MATCH_LABELS[rec.match_type] || '辞書にない文章です。')}` +
      cappedList(entries) +
      ((rec.notes || []).length ? `<p class="note expert-only">${escapeHtml(rec.notes.join('、'))}</p>` : '') +
      `</li>`
    );
  });

  return (
    `<h4>規約の辞書との照合</h4><p class="note">${escapeHtml(label)}。参考の情報で、開けるかどうかの判定は変わりません。</p>` +
    (rows.length ? cappedList(rows) : '<p class="note">照合する文章がありません。</p>') +
    rawDetails('照合の生データ', dictLinkResult)
  );
}

// Diagnosis
const SEVERITIES = [
  ['error', '直す必要があるもの', 'err'],
  ['warning', '直したほうがよいもの', 'warn'],
  ['info', '参考', ''],
];

function checkHtml(chk) {
  const ok = chk.status === 'ok';
  const plain = ok ? null : checkFinding(chk);
  return (
    `<li><strong>${escapeHtml(checkTitle(chk))}</strong>` +
    (plain ? `<br />${escapeHtml(plain)}` : '') +
    `<div class="note ${plain || ok ? 'expert-only' : ''}">${escapeHtml(chk.message || '')}</div>` +
    rawDetails('根拠', chk.evidence) +
    `</li>`
  );
}

function passedHtml(checks) {
  if (!checks.length) return '';
  return `<details class="more"><summary>問題なし ${checks.length} 項目</summary><ul class="item-list compact">${checks.map(checkHtml).join('')}</ul></details>`;
}

export function renderLintDiagnosticPanel(containerEl, lintReport, meta = {}) {
  if (!containerEl) return;
  if (!lintReport) {
    containerEl.innerHTML = '';
    return;
  }

  const checks = Array.isArray(lintReport.checks) ? lintReport.checks : [];
  const passed = checks.filter((c) => c.status === 'ok');
  const known = new Set(SEVERITIES.map(([id]) => id));
  const groups = SEVERITIES.map(([id, title, cls]) => ({
    id,
    title,
    cls,
    items: checks.filter((c) => {
      if (c.status === 'ok') return false;
      const sev = String(c.severity || 'info').toLowerCase();
      return sev === id || (id === 'info' && !known.has(sev));
    }),
  })).filter((g) => g.items.length > 0);

  const errors = groups.find((g) => g.id === 'error')?.items.length || 0;
  const warnings = groups.find((g) => g.id === 'warning')?.items.length || 0;
  const kind = errors ? 'err' : warnings ? 'warn' : 'ok';
  const headline = errors
    ? `直す必要があるものが ${errors} 件あります`
    : warnings
      ? `直したほうがよいものが ${warnings} 件あります`
      : '問題は見つかりませんでした';

  containerEl.innerHTML =
    `<div class="alert ${kind}" role="status"><strong>${headline}</strong>` +
    (meta.inputName ? `<p>${escapeHtml(meta.inputName)}</p>` : '') +
    `</div>` +
    unknownChunksHtml(lintReport.glb_unknown_chunks || meta.glbUnknownChunks) +
    groups.map((g) => `<h4>${g.title}</h4>${cappedList(g.items.map(checkHtml), 8)}`).join('') +
    passedHtml(passed) +
    rawDetails('レポート全文', meta.textReport) +
    rawDetails('生データ', lintReport);
}

// Reference check
export function renderStandaloneVerifyReport(containerEl, verifyReport, meta = {}) {
  if (!containerEl) return;
  if (!verifyReport) {
    containerEl.innerHTML = '';
    return;
  }

  const vs = verifyReport.summary || {};
  const checks = Array.isArray(verifyReport.checks) ? verifyReport.checks : [];
  const issues = checks.filter((c) => c.status !== 'ok');
  const broken = Number(vs.total_broken_refs || 0);
  const ok = Boolean(vs.ok);

  containerEl.innerHTML =
    `<div class="alert ${ok ? 'ok' : 'err'}" role="status"><strong>` +
    (ok ? '壊れた参照はありません' : broken > 0 ? `壊れた参照が ${broken} か所あります` : '問題が見つかりました') +
    `</strong>${meta.inputName ? `<p>${escapeHtml(meta.inputName)}</p>` : ''}</div>` +
    unknownChunksHtml(verifyReport.glb_unknown_chunks || meta.glbUnknownChunks) +
    brokenRefsHtml(verifyReport) +
    (issues.length ? `<h4>問題があった項目</h4>${cappedList(issues.map(checkHtml))}` : '') +
    passedHtml(checks.filter((c) => c.status === 'ok')) +
    rawDetails('レポート全文', meta.textReport) +
    rawDetails('生データ', verifyReport);
}

// One stage on its own (detail mode)
export function renderIndividualStageReport(containerEl, stageResult) {
  if (!containerEl) return;
  if (!stageResult) {
    containerEl.innerHTML = '';
    return;
  }

  const name = stageResult.stageName;
  const err = stageResult.stageError;
  const errHtml = err
    ? `<div class="alert err"><strong>${escapeHtml(stageLabel(name))}に失敗しました</strong><p>${escapeHtml(err.message || err.reason || JSON.stringify(err))}</p></div>`
    : '';
  const meta = {
    inputName: stageResult.inputName,
    textReport: stageResult.stageReportText,
    glbUnknownChunks: stageResult.glbUnknownChunks,
  };

  const embedded = { lint: renderLintDiagnosticPanel, verify: renderStandaloneVerifyReport }[name];
  if (embedded && stageResult.stageReport) {
    containerEl.innerHTML = `${errHtml}<div></div>`;
    embedded(containerEl.lastElementChild, stageResult.stageReport, meta);
    return;
  }

  const { generated, unhandled } = extractStageItems(name, stageResult.stageReport);
  const li = (it) => `<li><span class="tag">${escapeHtml(it.bucket)}</span> ${escapeHtml(it.text)}</li>`;
  containerEl.innerHTML =
    errHtml +
    unknownChunksHtml(stageResult.glbUnknownChunks) +
    (stageResult.headline ? `<p class="note">${escapeHtml(stageResult.headline)}</p>` : '') +
    (generated.length ? `<h4>変えたもの ${generated.length} 件</h4>${cappedList(generated.map(li))}` : '') +
    (unhandled.length ? `<h4>確認するもの ${unhandled.length} 件</h4>${cappedList(unhandled.map(li))}` : '') +
    (stageResult.verifyError ? `<div class="alert err">参照を検証できませんでした。${escapeHtml(stageResult.verifyError)}</div>` : '') +
    `<div data-verify-host></div>` +
    rawDetails('レポート全文', stageResult.stageReportText) +
    rawDetails('生データ', stageResult.stageReport);

  if (stageResult.verifyReport) {
    renderStandaloneVerifyReport(containerEl.querySelector('[data-verify-host]'), stageResult.verifyReport, {
      textReport: stageResult.verifyReportText,
    });
  }
}

// Batch
export function renderBatchAggregateReport(containerEl, batchResult, onPreviewOutput) {
  if (!containerEl) return;
  const agg = batchResult?.aggregateReport;
  if (!agg) {
    containerEl.innerHTML = '';
    return;
  }

  const s = agg.summary || {};
  const files = Array.isArray(agg.files) ? agg.files : [];
  const errors = Array.isArray(agg.errors) ? agg.errors : [];
  const listed = new Set(files.map((f) => f.relative_path));
  // An error whose file is missing from the list still has to be shown.
  const rows = [
    ...files,
    ...errors.filter((e) => !listed.has(e.relative_path)).map((e) => ({ ...e, status: 'failed' })),
  ];
  const outputs = new Map((batchResult.outputs || []).map((o) => [o.relativePath, o]));
  const total = Number(s.total_files ?? rows.length);
  const failedCount = Number(s.failed_files ?? errors.length);
  const broken = Number(s.total_broken_refs || 0);
  const kind = failedCount === 0 && broken === 0 ? 'ok' : failedCount >= total ? 'err' : 'warn';
  const headline = failedCount === 0
    ? `${total} 件すべて終わりました`
    : failedCount >= total
      ? '1 件も変換できませんでした'
      : `${total} 件のうち ${failedCount} 件に失敗しました`;

  const failureText = (f) => {
    const failed = f.report?.failed_stage;
    if (failed?.stage) return `「${stageLabel(failed.stage)}」で止まりました。${failed.reason || ''}`;
    // A Python traceback ends with the line that says what went wrong.
    const lines = String(f.error || f.error_type || '失敗しました。').trim().split('\n');
    return lines[lines.length - 1].replace(/^[\w.]+(Error|Exception): /, '');
  };

  const rowHtml = (f) => {
    const ok = f.status === 'succeeded';
    const out = outputs.get(f.relative_path);
    const canPreview = ok && out?.outputBytes && ['.vrm', '.glb'].includes(out.outputExt);
    const badRefs = Number(f.verify_summary?.total_broken_refs || 0);
    return (
      `<li class="batch-result"><div><span>${escapeHtml(f.relative_path)}</span>` +
      (ok ? '' : `<p class="err-text">${escapeHtml(failureText(f))}</p>`) +
      (badRefs ? `<p class="err-text">壊れた参照が ${badRefs} か所あります。</p>` : '') +
      (ok && f.headline ? `<p class="note expert-only">${escapeHtml(f.headline)}</p>` : '') +
      `</div>` +
      (canPreview ? `<button type="button" class="btn-batch-preview" data-rel="${escapeHtml(f.relative_path)}">表示する</button>` : '') +
      `</li>`
    );
  };
  const sorted = [...rows].sort((a, b) => Number(a.status === 'succeeded') - Number(b.status === 'succeeded'));

  containerEl.innerHTML =
    `<div class="alert ${kind}" role="status"><strong>${headline}</strong>${broken ? `<p>壊れた参照が合わせて ${broken} か所あります。</p>` : ''}</div>` +
    cappedList(sorted.map(rowHtml), Math.max(10, failedCount)) +
    rawDetails('レポート全文', batchResult.batchReportText) +
    rawDetails('生データ', batchResult.batchReportJson || agg);

  if (typeof onPreviewOutput !== 'function') return;
  for (const btn of containerEl.querySelectorAll('.btn-batch-preview')) {
    btn.addEventListener('click', () => {
      const out = outputs.get(btn.dataset.rel);
      if (out) onPreviewOutput(out);
    });
  }
}
