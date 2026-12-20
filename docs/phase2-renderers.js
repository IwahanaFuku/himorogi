/**
 * Himorogi Web Viewer — Phase 2 Report & Diagnostic Renderers.
 *
 * Renders:
 *  - PMX Terms Dictionary Link results (exact_sha256 / normalized_text / no_match)
 *    while explicitly preserving and confirming verdict_modified === false.
 *  - Lint 21-item Diagnostic Panel (all 21 checks incl. OK items, severity, evidence).
 *  - Standalone Verify Report (broken refs with JSON path + evidence, plus all checks).
 *  - Individual Stage Execution Report (all 13 subcommand equivalents).
 *  - Batch Multi-file Aggregate Report (CLI shape, explicit per-file failures).
 */

import {
  escapeHtml,
  formatBytes,
  extractStageItems,
} from './report-renderer.js';

const LINT_CATEGORY_LABELS = {
  structure: '構造 (structure)',
  expressions: '表情 (expressions)',
  spring_bone: '揺れもの (spring_bone)',
  textures: 'テクスチャ (textures)',
  meta: 'メタデータ (meta)',
  other: 'その他 (other)',
};

const LINT_CATEGORY_ORDER = [
  'structure',
  'expressions',
  'spring_bone',
  'textures',
  'meta',
  'other',
];

function formatEvidenceInline(evidence) {
  if (!evidence || typeof evidence !== 'object') return '';
  const parts = [];
  for (const [k, v] of Object.entries(evidence)) {
    if (v === null || typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') {
      parts.push(`${k}=${v}`);
    } else if (Array.isArray(v)) {
      if (v.length <= 5 && v.every((x) => typeof x === 'string' || typeof x === 'number')) {
        parts.push(`${k}=[${v.join(', ')}]`);
      } else {
        parts.push(`${k}=[${v.length}件]`);
      }
    } else if (typeof v === 'object') {
      const entries = Object.entries(v);
      if (entries.length <= 5 && entries.every(([, val]) => typeof val !== 'object' || val === null)) {
        parts.push(`${k}={${entries.map(([ek, ev]) => `${ek}:${ev}`).join(', ')}}`);
      } else {
        parts.push(`${k}={${entries.length}項目}`);
      }
    }
  }
  return parts.join(', ');
}

function safeHttpUrl(url) {
  if (typeof url !== 'string') return null;
  const trimmed = url.trim();
  if (trimmed.startsWith('https://') || trimmed.startsWith('http://')) {
    return trimmed;
  }
  return null;
}

// ============================================================================
// 1. PMX Terms Dictionary Link Renderer (pmx_terms_dict_link.py output)
// ============================================================================
export function renderDictLinkSectionHtml(dictLinkResult, meta = {}) {
  if (!dictLinkResult) return '';

  const statusOk = dictLinkResult.status === 'ok';
  const summary = dictLinkResult.summary || {};
  const stats = dictLinkResult.dictionary_stats || null;
  const dictLabel = meta.dictionaryLabel || '規約辞書';

  const verdictGuardHtml = `
    <div class="dict-guard-note">
      <strong>ゲート判定への影響: なし</strong>
      (<code>verdict_modified=${escapeHtml(String(dictLinkResult.verdict_modified === true ? 'true' : 'false'))}</code>
      — 規約辞書照合は参考表示のみであり、ゲート判定 <code>${escapeHtml(dictLinkResult.gate_verdict_ja || dictLinkResult.gate_verdict || '-')}</code> を変更しません)
    </div>
  `;

  if (!statusOk) {
    const errs = (dictLinkResult.errors || []).map((e) => `<li>${escapeHtml(e)}</li>`).join('');
    return `
      <div class="dict-link-section">
        <div class="dict-link-head">
          <strong>規約辞書連携の照合結果 (<code>pmx_terms_dict_link</code>)</strong>
          <span class="badge err">照合エラー (${escapeHtml(dictLinkResult.error_code || 'error')})</span>
        </div>
        ${verdictGuardHtml}
        <div class="alert-box err">
          <div>使用辞書: ${escapeHtml(dictLabel)}</div>
          <ul class="item-list">${errs || '<li>不明なエラー</li>'}</ul>
        </div>
      </div>
    `;
  }

  const exactCount = Number(summary.exact_sha256_count || 0);
  const normCount = Number(summary.normalized_text_count || 0);
  const unknownCount = Number(summary.unknown_count || 0);
  const totalCount = Number(summary.total_records || 0);

  const statsText = stats
    ? `使用辞書: ${dictLabel} (レコード ${stats.record_count}件 / 条文インデックス ${stats.indexed_clause_count}件 / 空条文スキップ ${stats.skipped_empty_clause_count}件)`
    : `使用辞書: ${dictLabel}`;

  const records = Array.isArray(dictLinkResult.record_matches) ? dictLinkResult.record_matches : [];

  const recordsHtml = records.length === 0
    ? '<div class="mono small">抽出された規約テキスト (terms_records) が 0 件のため照合対象がありません。</div>'
    : records.map((rec) => {
        const mt = String(rec.match_type || 'no_match');
        let badgeCls = 'muted';
        let badgeText = '未知 (no_match)';
        let normNotice = '';

        if (mt === 'exact_sha256') {
          badgeCls = 'ok';
          badgeText = '完全一致 (exact_sha256)';
          normNotice = '<div class="dict-norm-note ok">正規化なし — 抽出テキストの SHA-256 が辞書条文と完全一致しました。</div>';
        } else if (mt === 'normalized_text') {
          badgeCls = 'warn';
          badgeText = '正規化一致 (normalized_text)';
          normNotice = `
            <div class="dict-norm-note warn">
              ⚠ 正規化一致（<code>normalization_applied=true</code> / 規則: <code>${escapeHtml(rec.normalization_rule || 'whitespace_and_newline_only')}</code>）:
              空白・改行の差異のみを正規化した<strong>照合用コピー</strong>で一致しました（元の規約テキスト自体は一切改変していません）。
            </div>
          `;
        } else {
          badgeCls = 'unknown';
          badgeText = '未知 (unknown / no_match)';
          normNotice = '<div class="dict-norm-note unknown">辞書に完全一致・正規化一致のいずれも該当なし（未知として扱い、既知と推測しません）。</div>';
        }

        const entries = Array.isArray(rec.matched_entries) ? rec.matched_entries : [];
        const entriesHtml = entries.length > 0
          ? `
            <div class="dict-entries-list">
              ${entries.map((ent) => {
                const url = safeHttpUrl(ent.listing_url);
                const linkHtml = url
                  ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(url)}</a>`
                  : '';
                return `
                  <div class="dict-entry-row">
                    <div class="chip-row">
                      <span class="tag">${escapeHtml(ent.record_id)} #${escapeHtml(ent.clause_index)}</span>
                      ${ent.category ? `<span class="badge">${escapeHtml(ent.category)}${ent.sub_tag ? `/${escapeHtml(ent.sub_tag)}` : ''}</span>` : ''}
                      ${ent.clause_verdict ? `<span class="badge">${escapeHtml(ent.clause_verdict)}</span>` : ''}
                      ${ent.review_status ? `<span class="badge">${escapeHtml(ent.review_status)}</span>` : ''}
                    </div>
                    <div class="small">
                      <strong>${escapeHtml(ent.model_name || '(モデル名なし)')}</strong>
                      ${ent.model_author ? ` / 作者: ${escapeHtml(ent.model_author)}` : ''}
                      ${ent.character ? ` / キャラ: ${escapeHtml(ent.character)}` : ''}
                      ${ent.source_channel ? ` (${escapeHtml(ent.source_channel)})` : ''}
                    </div>
                    ${linkHtml ? `<div class="mono small">${linkHtml}</div>` : ''}
                    <div class="mono small muted-txt">quote_sha256: ${escapeHtml(ent.quote_sha256 || '')}</div>
                  </div>
                `;
              }).join('')}
            </div>
          `
          : '';

        const notesHtml = (rec.notes || []).length > 0
          ? `<div class="mono small muted-txt">notes: ${escapeHtml(rec.notes.join(' | '))}</div>`
          : '';

        return `
          <div class="dict-record-card dict-match-${escapeHtml(mt)}">
            <div class="sub-card-head">
              <strong>${escapeHtml(rec.terms_record_id || '(id)')}</strong>
              <span class="badge ${badgeCls}">${badgeText}</span>
              <span class="badge">${escapeHtml(rec.status_ja || rec.status || '')}</span>
              <span class="mono small">${escapeHtml(rec.origin || '')} (${escapeHtml(rec.source_type || '')})</span>
            </div>
            ${normNotice}
            <div class="mono small muted-txt">record_sha256: ${escapeHtml(rec.sha256 || '')}</div>
            ${entriesHtml}
            ${notesHtml}
          </div>
        `;
      }).join('');

  return `
    <div class="dict-link-section">
      <div class="dict-link-head">
        <strong>規約辞書連携の照合結果 (<code>pmx_terms_dict_link</code>)${meta.isDemo ? ' [3パターン動作確認デモ]' : ''}</strong>
        <div class="chip-row">
          <span class="badge">対象 ${totalCount}件</span>
          <span class="badge ok">完全一致: ${exactCount}件</span>
          <span class="badge warn">正規化一致: ${normCount}件</span>
          <span class="badge unknown">未知: ${unknownCount}件</span>
        </div>
      </div>
      ${verdictGuardHtml}
      <div class="mono small muted-txt">${escapeHtml(statsText)}</div>
      <div class="dict-records-wrap">${recordsHtml}</div>
      <details class="mini-details">
        <summary>辞書照合生 JSON (LinkResult)</summary>
        <pre class="code-pre">${escapeHtml(JSON.stringify(dictLinkResult, null, 2))}</pre>
      </details>
    </div>
  `;
}

// ============================================================================
// 2. Lint 21-Item Diagnostic Panel (vrm_lint.py output)
// ============================================================================
export function renderLintDiagnosticPanel(containerEl, lintReport, meta = {}) {
  if (!containerEl) return;
  if (!lintReport) {
    containerEl.innerHTML =
      '<div class="empty-note">モデルを読み込んで「Lint 診断を実行」を押すと、全 21 項目の品質診断結果（問題なし項目・重大度・evidence を含む）が表示されます。</div>';
    return;
  }

  const summary = lintReport.summary || {};
  const checks = Array.isArray(lintReport.checks) ? lintReport.checks : [];
  const overall = String(summary.overall_status || 'unknown').toLowerCase();
  const overallCls =
    overall === 'ok' ? 'ok' : overall === 'error' ? 'err' : overall === 'info' ? 'info' : 'warn';

  const byCat = new Map();
  for (const cat of LINT_CATEGORY_ORDER) {
    byCat.set(cat, []);
  }
  for (const chk of checks) {
    const c = chk.category || 'other';
    if (!byCat.has(c)) byCat.set(c, []);
    byCat.get(c).push(chk);
  }

  const buildCategoryHtml = (cat, catChecks) => {
    if (!catChecks || catChecks.length === 0) return '';
    const rowsHtml = catChecks.map((chk) => {
      const isOk = chk.status === 'ok';
      const sev = isOk ? 'ok' : String(chk.severity || 'info').toLowerCase();
      const badgeCls =
        sev === 'ok' ? 'ok' : sev === 'error' ? 'err' : sev === 'warning' ? 'warn' : 'info';
      const badgeLabel =
        sev === 'ok' ? 'OK' : sev === 'error' ? 'ERROR' : sev === 'warning' ? 'WARNING' : 'INFO';
      const evInline = formatEvidenceInline(chk.evidence);

      return `
        <div class="lint-check-card lint-sev-${escapeHtml(sev)}" data-lint-sev="${escapeHtml(sev)}" data-lint-cat="${escapeHtml(cat)}">
          <div class="lint-check-top">
            <span class="badge ${badgeCls}">${badgeLabel}</span>
            <code class="lint-check-id">${escapeHtml(chk.id || '')}</code>
            <strong class="lint-check-name">${escapeHtml(chk.name || '')}</strong>
            <span class="mono small muted-txt">status=${escapeHtml(chk.status || '')} / severity=${escapeHtml(chk.severity || '')}</span>
          </div>
          <div class="lint-check-msg">${escapeHtml(chk.message || '')}</div>
          ${evInline ? `<div class="lint-evidence-inline mono small">evidence: ${escapeHtml(evInline)}</div>` : ''}
          <details class="mini-details">
            <summary>evidence 詳細 JSON</summary>
            <pre class="code-pre">${escapeHtml(JSON.stringify(chk.evidence ?? {}, null, 2))}</pre>
          </details>
        </div>
      `;
    }).join('');

    return `
      <div class="lint-cat-group" data-lint-cat-group="${escapeHtml(cat)}">
        <div class="lint-cat-header">
          <strong>${escapeHtml(LINT_CATEGORY_LABELS[cat] || cat)}</strong>
          <span class="mono small">${catChecks.length}項目</span>
        </div>
        <div class="lint-cat-list">${rowsHtml}</div>
      </div>
    `;
  };

  const categoriesHtml = Array.from(byCat.entries())
    .map(([cat, list]) => buildCategoryHtml(cat, list))
    .join('');

  const unknownChunks = lintReport.glb_unknown_chunks || meta.glbUnknownChunks || [];
  const unknownChunksHtml = unknownChunks.length > 0
    ? `
      <div class="alert-box warn">
        <strong>GLB 未知チャンク検出 (${unknownChunks.length}件):</strong>
        ${unknownChunks.map((c) => `chunk#${c.index} type=${c.type_ascii || c.type_hex} (${c.length}B)`).join(', ')}
      </div>
    `
    : '';

  const timingNote = meta.execMs != null
    ? `対象: ${meta.inputName || '-'} | 実行 ${meta.execMs}ms`
    : meta.inputName
      ? `対象: ${meta.inputName}`
      : '';

  containerEl.innerHTML = `
    <div class="report-header-bar">
      <div class="chip-row">
        <span class="badge ${overallCls}">Lint: ${escapeHtml(overall.toUpperCase())}</span>
        <span class="badge">VRM: ${escapeHtml(lintReport.vrm_version || 'unknown')}</span>
        <span class="badge">全 ${summary.total_checks ?? checks.length} 項目</span>
        <span class="badge err">error: ${summary.error ?? 0}</span>
        <span class="badge warn">warning: ${summary.warning ?? 0}</span>
        <span class="badge info">info: ${summary.info ?? 0}</span>
        <span class="badge ok">ok: ${summary.ok ?? 0}</span>
      </div>
      <div class="mono small">${escapeHtml(timingNote)}</div>
    </div>

    ${unknownChunksHtml}

    <div class="lint-filter-bar" role="group" aria-label="Lint 重大度フィルタ">
      <span class="small muted-txt">表示フィルタ（既定は問題なし含む全 ${checks.length} 項目を表示）:</span>
      <button type="button" class="filter-pill active" data-filter-sev="all">すべて (${checks.length})</button>
      <button type="button" class="filter-pill" data-filter-sev="error">ERROR (${summary.error ?? 0})</button>
      <button type="button" class="filter-pill" data-filter-sev="warning">WARNING (${summary.warning ?? 0})</button>
      <button type="button" class="filter-pill" data-filter-sev="info">INFO (${summary.info ?? 0})</button>
      <button type="button" class="filter-pill" data-filter-sev="ok">OK (${summary.ok ?? 0})</button>
    </div>

    <div class="lint-categories-wrap">${categoriesHtml}</div>

    ${meta.textReport ? `
      <details class="report-details">
        <summary>Lint テキストレポート全文 (vrm_lint CLI 形式)</summary>
        <pre class="code-pre">${escapeHtml(meta.textReport)}</pre>
      </details>
    ` : ''}
    <details class="report-details">
      <summary>Lint JSON レポート全文</summary>
      <pre class="code-pre">${escapeHtml(JSON.stringify(lintReport, null, 2))}</pre>
    </details>
  `;

  // Wire client-side severity filter pills (all 21 shown by default)
  const pills = Array.from(containerEl.querySelectorAll('.filter-pill'));
  const cards = Array.from(containerEl.querySelectorAll('.lint-check-card'));
  const groups = Array.from(containerEl.querySelectorAll('.lint-cat-group'));

  for (const pill of pills) {
    pill.addEventListener('click', () => {
      const targetSev = pill.dataset.filterSev || 'all';
      for (const p of pills) p.classList.toggle('active', p === pill);
      for (const card of cards) {
        const show = targetSev === 'all' || card.dataset.lintSev === targetSev;
        card.hidden = !show;
      }
      for (const grp of groups) {
        const visibleCount = grp.querySelectorAll('.lint-check-card:not([hidden])').length;
        grp.hidden = visibleCount === 0;
      }
    });
  }
}
// ============================================================================
// 3. Standalone Verify Report Renderer (vrm_output_verify.py output)
// ============================================================================
export function renderStandaloneVerifyReport(containerEl, verifyReport, meta = {}) {
  if (!containerEl) return;
  if (!verifyReport) {
    containerEl.innerHTML =
      '<div class="empty-note">任意のファイルまたは読込中モデルに対して Verify を実行すると、参照整合性チェック全件と破損参照（JSON パス＋evidence）がここに表示されます。</div>';
    return;
  }

  const vs = verifyReport.summary || {};
  const ok = Boolean(vs.ok);
  const checks = Array.isArray(verifyReport.checks) ? verifyReport.checks : [];

  const brokenItems = [];
  for (const chk of checks) {
    const refs = chk.evidence?.broken_refs || [];
    for (const br of refs) {
      brokenItems.push({ checkId: chk.id, checkName: chk.title || chk.name || '', br, evidence: chk.evidence });
    }
  }

  const brokenHtml = brokenItems.length > 0
    ? `
      <div class="alert-box err">
        <strong>破損参照検出 (${brokenItems.length}件 — JSON パス＋evidence):</strong>
        <div class="broken-list">
          ${brokenItems.map(({ checkId, br }) => `
            <div class="broken-item">
              <div><span class="badge err">${escapeHtml(checkId)}</span> <code class="json-path">${escapeHtml(br.path)}</code></div>
              <div class="mono small">ref_type=${escapeHtml(br.ref_type)} | value=${escapeHtml(JSON.stringify(br.value))} | reason=${escapeHtml(br.reason)}</div>
              <details class="mini-details">
                <summary>evidence JSON</summary>
                <pre class="code-pre">${escapeHtml(JSON.stringify(br, null, 2))}</pre>
              </details>
            </div>
          `).join('')}
        </div>
      </div>
    `
    : `<div class="alert-box ok">参照整合性 OK: 全 ${vs.total_checks ?? checks.length} チェック通過 / 検査参照数 ${vs.total_refs_checked ?? 0} 件 / 破損参照 0 件</div>`;

  const allChecksHtml = checks.map((chk) => {
    const chkOk = chk.status === 'ok';
    const evInline = formatEvidenceInline(chk.evidence);
    return `
      <div class="verify-check-card ${chkOk ? 'verify-ok' : 'verify-issue'}">
        <div class="lint-check-top">
          <span class="badge ${chkOk ? 'ok' : 'err'}">${chkOk ? 'OK' : 'ISSUE'}</span>
          <code class="lint-check-id">${escapeHtml(chk.id)}</code>
          <strong>${escapeHtml(chk.title || chk.name || '')}</strong>
          <span class="mono small muted-txt">checked=${chk.evidence?.total_refs_checked ?? chk.checked_count ?? chk.evidence?.checked_count ?? '-'} / broken=${chk.evidence?.broken_count ?? chk.broken_count ?? (chk.evidence?.broken_refs?.length ?? 0)}</span>
        </div>
        <div class="lint-check-msg">${escapeHtml(chk.message || '')}</div>
        ${evInline ? `<div class="lint-evidence-inline mono small">evidence: ${escapeHtml(evInline)}</div>` : ''}
        <details class="mini-details">
          <summary>evidence 詳細 JSON</summary>
          <pre class="code-pre">${escapeHtml(JSON.stringify(chk.evidence ?? {}, null, 2))}</pre>
        </details>
      </div>
    `;
  }).join('');

  const unknownChunks = verifyReport.glb_unknown_chunks || meta.glbUnknownChunks || [];
  const unknownChunksHtml = unknownChunks.length > 0
    ? `
      <div class="alert-box warn">
        <strong>GLB 未知チャンク検出 (${unknownChunks.length}件):</strong>
        ${unknownChunks.map((c) => `chunk#${c.index} type=${c.type_ascii || c.type_hex} (${c.length}B)`).join(', ')}
      </div>
    `
    : '';

  const timingNote = meta.execMs != null
    ? `対象: ${meta.inputName || '-'} | 実行 ${meta.execMs}ms`
    : meta.inputName
      ? `対象: ${meta.inputName}`
      : '';

  containerEl.innerHTML = `
    <div class="report-header-bar">
      <div class="chip-row">
        <span class="badge ${ok ? 'ok' : 'err'}">Verify: ${ok ? 'OK' : 'ISSUE'}</span>
        <span class="badge">VRM: ${escapeHtml(verifyReport.vrm_version || 'unknown')}</span>
        <span class="badge">チェック: ${vs.ok_checks ?? 0}/${vs.total_checks ?? checks.length} OK (${vs.issue_checks ?? 0} ISSUE)</span>
        <span class="badge">参照数: ${vs.total_refs_checked ?? 0}</span>
        <span class="badge ${brokenItems.length > 0 ? 'err' : 'ok'}">破損参照: ${vs.total_broken_refs ?? brokenItems.length}</span>
      </div>
      <div class="mono small">${escapeHtml(timingNote)}</div>
    </div>

    ${unknownChunksHtml}
    ${brokenHtml}

    <section class="report-section">
      <h4>Verify 全チェック項目 (${checks.length}件 — 問題なし項目を含む)</h4>
      <div class="verify-checks-wrap">${allChecksHtml}</div>
    </section>

    ${meta.textReport ? `
      <details class="report-details">
        <summary>Verify テキストレポート全文 (vrm_output_verify CLI 形式)</summary>
        <pre class="code-pre">${escapeHtml(meta.textReport)}</pre>
      </details>
    ` : ''}
    <details class="report-details">
      <summary>Verify JSON レポート全文</summary>
      <pre class="code-pre">${escapeHtml(JSON.stringify(verifyReport, null, 2))}</pre>
    </details>
  `;
}

// ============================================================================
// 4. Individual Stage Execution Report Renderer
// ============================================================================
export function renderIndividualStageReport(containerEl, stageResult) {
  if (!containerEl) return;
  if (!stageResult) {
    containerEl.innerHTML =
      '<div class="empty-note">サブコマンドとパラメータを選択して「個別段を実行」を押すと、結果プレビュー（変換後の右画面表示）と詳細レポートが表示されます。</div>';
    return;
  }

  const stName = stageResult.stageName;
  const stStatus = String(stageResult.status || 'unknown').toLowerCase();
  const isOk = stStatus === 'ok' || stStatus === 'succeeded';

  // For lint and verify, embed their full specialized diagnostic panels!
  if (stName === 'lint' && stageResult.stageReport) {
    const errBanner = stageResult.stageError
      ? `<div class="alert-box err"><strong>段失敗条件に該当 (${escapeHtml(stageResult.stageError.type || stageResult.stageError.error_type || 'Error')}):</strong> ${escapeHtml(stageResult.stageError.message || stageResult.stageError.reason || '')}</div>`
      : '';
    containerEl.innerHTML = `
      <div class="cli-preview-box mono small">CLI 相当: ${escapeHtml(stageResult.cliPreview || '')}</div>
      ${errBanner}
      <div class="embedded-panel-host"></div>
    `;
    renderLintDiagnosticPanel(
      containerEl.querySelector('.embedded-panel-host'),
      stageResult.stageReport,
      {
        inputName: stageResult.inputName,
        execMs: stageResult.execMs,
        textReport: stageResult.stageReportText,
        glbUnknownChunks: stageResult.glbUnknownChunks,
      }
    );
    return;
  }

  if (stName === 'verify' && stageResult.stageReport) {
    const errBanner = stageResult.stageError
      ? `<div class="alert-box err"><strong>段失敗条件に該当 (${escapeHtml(stageResult.stageError.type || stageResult.stageError.error_type || 'Error')}):</strong> ${escapeHtml(stageResult.stageError.message || stageResult.stageError.reason || '')}</div>`
      : '';
    containerEl.innerHTML = `
      <div class="cli-preview-box mono small">CLI 相当: ${escapeHtml(stageResult.cliPreview || '')}</div>
      ${errBanner}
      <div class="embedded-panel-host"></div>
    `;
    renderStandaloneVerifyReport(
      containerEl.querySelector('.embedded-panel-host'),
      stageResult.stageReport,
      {
        inputName: stageResult.inputName,
        execMs: stageResult.execMs,
        textReport: stageResult.stageReportText,
        glbUnknownChunks: stageResult.glbUnknownChunks,
      }
    );
    return;
  }

  const { generated, unhandled } = extractStageItems(stName, stageResult.stageReport);
  const errObj = stageResult.stageError;
  const errHtml = errObj
    ? `
      <div class="alert-box err">
        <strong>段実行エラー (${escapeHtml(stName)}):</strong>
        ${escapeHtml(errObj.type || errObj.error_type || 'Error')}: ${escapeHtml(errObj.message || errObj.reason || JSON.stringify(errObj))}
      </div>
    `
    : '';

  const unknownChunks = stageResult.glbUnknownChunks || [];
  const unknownChunksHtml = unknownChunks.length > 0
    ? `
      <div class="alert-box warn">
        <strong>GLB 未知チャンク検出 (${unknownChunks.length}件):</strong>
        ${unknownChunks.map((c) => `chunk#${c.index} type=${c.type_ascii || c.type_hex} (${c.length}B)`).join(', ')}
      </div>
    `
    : '';

  const genHtml = generated.length > 0
    ? `
      <section class="report-section">
        <h4>生成・変更された項目 (${generated.length}件)</h4>
        <ul class="item-list">
          ${generated.slice(0, 150).map((g) => `<li><span class="tag">${escapeHtml(g.bucket)}</span> ${escapeHtml(g.text)}</li>`).join('')}
          ${generated.length > 150 ? `<li class="mono">... 他 ${generated.length - 150} 件（下の生 JSON に全件記録）</li>` : ''}
        </ul>
      </section>
    `
    : '';

  const unhandledHtml = unhandled.length > 0
    ? `
      <section class="report-section">
        <h4>対応できず落ちた項目 / 要確認 / スキップ / 情報欠落 / 警告 (${unhandled.length}件)</h4>
        <div class="alert-box warn">
          <ul class="item-list">
            ${unhandled.map((u) => `<li><span class="tag warn">${escapeHtml(u.bucket)}</span> ${escapeHtml(u.text)}</li>`).join('')}
          </ul>
        </div>
      </section>
    `
    : `
      <section class="report-section">
        <h4>対応できず落ちた項目 / 要確認 / スキップ / 警告</h4>
        <div class="alert-box ok">この段での対応不可・ドロップ・スキップ・警告項目は 0 件でした。</div>
      </section>
    `;

  const sizeInfo = stageResult.outputProduced
    ? `入力 ${formatBytes(stageResult.inputByteLength)} → 出力 ${formatBytes(stageResult.outputByteLength)}`
    : `入力 ${formatBytes(stageResult.inputByteLength)}（出力未生成）`;

  const timingInfo = `実行 ${stageResult.execMs}ms / 合計 ${stageResult.totalMs}ms (${stageResult.cachedBoot ? 'Pyodide常駐' : `初回起動 ${stageResult.bootStats?.totalInitMs ?? '?'}ms`})`;

  const verifyChip = stageResult.verifyReport
    ? stageResult.verifyReport.summary?.ok
      ? '<span class="badge ok">自動 Verify: OK</span>'
      : `<span class="badge err">自動 Verify: ISSUE (破損参照 ${stageResult.verifyReport.summary?.total_broken_refs ?? 0}件)</span>`
    : stageResult.verifyError
      ? '<span class="badge err">自動 Verify エラー</span>'
      : '';

  containerEl.innerHTML = `
    <div class="cli-preview-box mono small">CLI 相当: ${escapeHtml(stageResult.cliPreview || '')}</div>
    <div class="report-header-bar">
      <div class="chip-row">
        <span class="badge ${isOk ? 'ok' : 'err'}">Stage: ${escapeHtml(stName)} (${escapeHtml(stStatus.toUpperCase())})</span>
        ${verifyChip}
        <span class="badge">${escapeHtml(stageResult.inputName || '')}</span>
      </div>
      <div class="mono small">${escapeHtml(sizeInfo)} | ${escapeHtml(timingInfo)}</div>
    </div>
    ${stageResult.headline ? `<div class="stage-headline mono small">summary: ${escapeHtml(stageResult.headline)}</div>` : ''}
    ${errHtml}
    ${unknownChunksHtml}
    ${genHtml}
    ${unhandledHtml}
    <div id="stage-auto-verify-host"></div>
    ${stageResult.stageReportText ? `
      <details class="report-details">
        <summary>段テキストレポート全文</summary>
        <pre class="code-pre">${escapeHtml(stageResult.stageReportText)}</pre>
      </details>
    ` : ''}
    ${stageResult.stageReport ? `
      <details class="report-details">
        <summary>段レポート生 JSON（全フィールド）</summary>
        <pre class="code-pre">${escapeHtml(JSON.stringify(stageResult.stageReport, null, 2))}</pre>
      </details>
    ` : ''}
  `;

  if (stageResult.verifyReport) {
    const vHost = containerEl.querySelector('#stage-auto-verify-host');
    if (vHost) {
      const sec = document.createElement('section');
      sec.className = 'report-section';
      sec.innerHTML = '<h4>個別段実行後の自動 Verify 結果</h4><div class="v-inner"></div>';
      vHost.appendChild(sec);
      renderStandaloneVerifyReport(sec.querySelector('.v-inner'), stageResult.verifyReport, {
        inputName: `出力 (${stName})`,
        textReport: stageResult.verifyReportText,
      });
    }
  } else if (stageResult.verifyError) {
    const vHost = containerEl.querySelector('#stage-auto-verify-host');
    if (vHost) {
      vHost.innerHTML = `<div class="alert-box err">自動 Verify 実行エラー: ${escapeHtml(stageResult.verifyError)}</div>`;
    }
  }
}

// ============================================================================
// 5. Batch Multi-file Aggregate Report Renderer
// ============================================================================
export function renderBatchAggregateReport(containerEl, batchResult, onPreviewOutput) {
  if (!containerEl) return;
  if (!batchResult || !batchResult.aggregateReport) {
    containerEl.innerHTML =
      '<div class="empty-note">複数ファイルを投入して「一括実行 (Batch)」を押すと、集約レポート（成功・失敗の全ファイル詳細）がここに表示されます。</div>';
    return;
  }

  const agg = batchResult.aggregateReport;
  const s = agg.summary || {};
  const files = Array.isArray(agg.files) ? agg.files : [];
  const errors = Array.isArray(agg.errors) ? agg.errors : [];
  const outputsByRel = new Map();
  for (const out of batchResult.outputs || []) {
    outputsByRel.set(out.relativePath, out);
  }

  const hasFailures = Number(s.failed_files || 0) > 0 || errors.length > 0;
  const statusCls = hasFailures ? (s.succeeded_files > 0 ? 'warn' : 'err') : 'ok';
  const statusText = hasFailures
    ? s.succeeded_files > 0
      ? 'PARTIAL FAILURE (失敗あり・継続完走)'
      : 'ALL FAILED'
    : 'ALL SUCCEEDED';

  const chips = [
    `<span class="badge ${statusCls}">Batch: ${statusText}</span>`,
    `<span class="badge">Target: ${escapeHtml(agg.target || agg.mode || '')}</span>`,
    `<span class="badge ok">成功: ${s.succeeded_files ?? 0}/${s.total_files ?? files.length}</span>`,
    `<span class="badge ${hasFailures ? 'err' : 'ok'}">失敗: ${s.failed_files ?? errors.length}</span>`,
  ];

  if (s.total_materials !== undefined) {
    chips.push(
      `<span class="badge">マテリアル: ${s.converted_materials ?? 0}/${s.total_materials ?? 0} 変換 (skip=${s.skipped_materials ?? 0}, changes=${s.total_changes ?? 0}, dropped=${s.total_dropped ?? 0}, unmapped=${s.total_unmapped ?? 0})</span>`
    );
  }
  if (s.verify_checked_files !== undefined && s.verify_checked_files > 0) {
    chips.push(
      `<span class="badge ${s.total_broken_refs > 0 ? 'err' : 'ok'}">Verify: ${s.verify_ok_files ?? 0}/${s.verify_checked_files} OK (破損参照 ${s.total_broken_refs ?? 0}件)</span>`
    );
  }

  const failuresHtml = errors.length > 0
    ? `
      <section class="report-section">
        <h4>失敗ファイル一覧 (${errors.length}件 — 失敗を省略せず全件明示)</h4>
        <div class="alert-box err">
          <ul class="item-list">
            ${errors.map((e) => `
              <li>
                <strong>${escapeHtml(e.relative_path)}</strong>
                <span class="badge err">${escapeHtml(e.error_type || 'Error')}</span>
                <span>${escapeHtml(e.error || '')}</span>
              </li>
            `).join('')}
          </ul>
        </div>
      </section>
    `
    : `
      <section class="report-section">
        <div class="alert-box ok">全 ${s.total_files ?? files.length} ファイルがエラーなしで完了しました。</div>
      </section>
    `;

  const rowsHtml = files.map((entry, idx) => {
    const ok = entry.status === 'succeeded';
    const outObj = outputsByRel.get(entry.relative_path);
    const canPreview =
      ok &&
      outObj &&
      outObj.outputBytes &&
      (outObj.outputExt === '.vrm' || outObj.outputExt === '.glb');
    const verifyBadge = entry.verify_summary
      ? entry.verify_summary.ok
        ? '<span class="badge ok">Verify OK</span>'
        : `<span class="badge err">Verify ISSUE (${entry.verify_summary.total_broken_refs ?? 0})</span>`
      : '<span class="mono small muted-txt">-</span>';

    const detailMsg = ok
      ? escapeHtml(entry.headline || 'succeeded')
      : `<span class="txt-err">[${escapeHtml(entry.error_type || 'Error')}]</span> ${escapeHtml(entry.error || '')}`;

    return `
      <tr class="${ok ? '' : 'batch-row-fail'}">
        <td class="mono small">${idx + 1}</td>
        <td class="mono small">${escapeHtml(entry.relative_path)}</td>
        <td><span class="badge ${ok ? 'ok' : 'err'}">${ok ? 'OK' : 'FAIL'}</span></td>
        <td class="small">${detailMsg}</td>
        <td>${verifyBadge}</td>
        <td>
          ${canPreview ? `<button type="button" class="btn-batch-preview" data-rel="${escapeHtml(entry.relative_path)}">右画面プレビュー</button>` : '<span class="mono small muted-txt">-</span>'}
        </td>
      </tr>
    `;
  }).join('');

  const timingInfo = `実行 ${batchResult.execMs}ms / 合計 ${batchResult.totalMs}ms | エンジン: ${agg.engine || ''}`;

  containerEl.innerHTML = `
    <div class="report-header-bar">
      <div class="chip-row">${chips.join('')}</div>
      <div class="mono small">${escapeHtml(timingInfo)}</div>
    </div>

    ${failuresHtml}

    <section class="report-section">
      <h4>ファイル別結果一覧 (${files.length}件)</h4>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>#</th>
              <th>ファイルパス</th>
              <th>結果</th>
              <th>サマリー / 失敗理由</th>
              <th>Verify</th>
              <th>プレビュー</th>
            </tr>
          </thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    </section>

    <details class="report-details">
      <summary>一括集約テキストレポート (batch_report.txt)</summary>
      <pre class="code-pre">${escapeHtml(batchResult.batchReportText || '')}</pre>
    </details>
    <details class="report-details">
      <summary>一括集約 JSON レポート (batch_report.json)</summary>
      <pre class="code-pre">${escapeHtml(batchResult.batchReportJson || JSON.stringify(agg, null, 2))}</pre>
    </details>
  `;

  if (typeof onPreviewOutput === 'function') {
    for (const btn of containerEl.querySelectorAll('.btn-batch-preview')) {
      btn.addEventListener('click', () => {
        const rel = btn.dataset.rel;
        const outObj = outputsByRel.get(rel);
        if (outObj) onPreviewOutput(outObj);
      });
    }
  }
}