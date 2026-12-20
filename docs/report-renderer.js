/**
 * Himorogi Web Viewer — Conversion, Auto-Verify, and PMX Terms Gate Report Renderer.
 *
 * Design principles (SPEC.md):
 *  - Show per-stage success/failure and summaries.
 *  - Show EVERYTHING generated/changed AND EVERY item that could not be handled,
 *    dropped, skipped, excluded, needs confirmation, or suffered information loss
 *    (never silently drop anything).
 *  - Integrate automatic verify results with explicit JSON path + evidence for
 *    every broken reference (and also list OK checks).
 *  - Render PMX terms gate verdict, reason_code, grounds, and extracted records.
 */

export function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

export function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

function summarizeItem(item) {
  if (item === null || item === undefined) return String(item);
  if (typeof item === 'string' || typeof item === 'number' || typeof item === 'boolean') {
    return String(item);
  }
  if (typeof item === 'object') {
    const preferredKeys = [
      'id',
      'name',
      'preset',
      'material_name',
      'material',
      'bone',
      'bone_name',
      'chain_name',
      'category',
      'path',
      'property',
      'source_property',
      'target_property',
      'status',
      'severity',
      'reason',
      'message',
      'description',
    ];
    const parts = [];
    for (const k of preferredKeys) {
      if (item[k] !== undefined && item[k] !== null && item[k] !== '') {
        const val = typeof item[k] === 'object' ? JSON.stringify(item[k]) : String(item[k]);
        parts.push(`${k}=${val}`);
      }
    }
    if (parts.length > 0) {
      return parts.join(' | ');
    }
    return JSON.stringify(item);
  }
  return String(item);
}

/**
 * Extract generated/changed items and unhandled/dropped/skipped/issue items from any stage report.
 */
export function extractStageItems(stageName, stageReport) {
  const generated = [];
  const unhandled = [];

  if (!stageReport || typeof stageReport !== 'object') {
    return { generated, unhandled };
  }

  // Lint checks: surface error/warning/info explicitly, and keep OK count in summary
  if (stageName === 'lint' && Array.isArray(stageReport.checks)) {
    for (const chk of stageReport.checks) {
      const sev = String(chk.severity || chk.status || '').toLowerCase();
      if (sev === 'error' || sev === 'warning' || sev === 'info') {
        unhandled.push({
          bucket: `lint:${sev}`,
          text: `[${sev.toUpperCase()}] ${chk.id || ''}: ${chk.message || chk.title || ''}`,
          raw: chk.evidence ?? chk,
        });
      }
    }
    return { generated, unhandled };
  }

  // Verify checks: surface broken_refs with JSON path + evidence
  if (stageName === 'verify' && Array.isArray(stageReport.checks)) {
    for (const chk of stageReport.checks) {
      const broken = chk.evidence?.broken_refs || [];
      for (const br of broken) {
        unhandled.push({
          bucket: `verify:${chk.id}`,
          text: `${br.path} (${br.ref_type}=${JSON.stringify(br.value)}) — ${br.reason}`,
          raw: br,
        });
      }
    }
    return { generated, unhandled };
  }

  // Known generated / changed list keys across all Himorogi stages
  const generatedKeys = [
    ['springs', '生成 SpringBone'],
    ['generated_springs', '生成 SpringBone'],
    ['colliders', '生成コライダ'],
    ['generated_colliders', '生成コライダ'],
    ['collider_groups', 'コライダグループ'],
    ['added_bones', '追加ボーン'],
    ['bones_added', '追加ボーン'],
    ['twist_bones', 'ツイストボーン'],
    ['constraints', '生成 Constraint'],
    ['emitted_constraints', '生成 Constraint'],
    ['changes', '変更項目'],
    ['converted_materials', '変換マテリアル'],
    ['materials', 'マテリアル処理結果'],
    ['assigned_presets', '割当プリセット'],
    ['filled_presets', '補完プリセット'],
    ['synthesized_presets', '合成プリセット'],
    ['first_person_annotations', 'FirstPerson 注釈'],
    ['mesh_annotations', 'メッシュ注釈'],
    ['converted_items', '変換項目'],
    ['chains', '処理チェーン'],
  ];

  // Known unhandled / dropped / skipped / excluded / needs-confirmation / loss keys
  const unhandledKeys = [
    ['dropped', '対応不可・ドロップ'],
    ['dropped_properties', 'ドロッププロパティ'],
    ['unmapped', '未対応・未マップ'],
    ['unmapped_properties', '未マッププロパティ'],
    ['unmapped_morphs', '未マップモーフ'],
    ['skipped', 'スキップ'],
    ['skipped_materials', 'スキップマテリアル'],
    ['skipped_colliders', 'スキップコライダ'],
    ['skipped_chains', 'スキップチェーン'],
    ['out_of_scope_materials', '対象外マテリアル'],
    ['excluded_chains', '除外チェーン'],
    ['excluded_bones', '除外ボーン'],
    ['needs_confirmation', '要確認'],
    ['needs_confirmation_chains', '要確認チェーン'],
    ['missing_presets', '未割当プリセット'],
    ['remaining_missing_presets', '補完後も欠落したプリセット'],
    ['kept_unconvertible', '変換不可（維持）'],
    ['unconvertible', '変換不可'],
    ['information_loss', '情報欠落'],
    ['warnings', '警告'],
    ['errors', 'エラー'],
    ['issues', '問題'],
    ['unsupported', '未対応'],
  ];

  const pushArrayItems = (target, list, label) => {
    for (const entry of list) {
      target.push({
        bucket: label,
        text: summarizeItem(entry),
        raw: typeof entry === 'object' ? entry : null,
      });
    }
  };

  for (const [key, label] of generatedKeys) {
    const val = stageReport[key];
    if (Array.isArray(val) && val.length > 0) {
      // Special handling for per-material reports that contain nested changes/dropped/unmapped
      if (key === 'materials') {
        for (const mat of val) {
          if (!mat || typeof mat !== 'object') continue;
          const mName = mat.material_name || mat.name || `material#${mat.material_index ?? '?'}`;
          const mStatus = mat.status || mat.action || '';
          if (mStatus === 'skipped' || mStatus === 'out_of_scope' || mStatus === 'unsupported') {
            unhandled.push({
              bucket: 'マテリアル対象外/スキップ',
              text: `${mName} (${mStatus}): ${mat.reason || mat.message || ''}`,
              raw: mat,
            });
          } else {
            generated.push({
              bucket: 'マテリアル変換',
              text: `${mName} (${mStatus || 'processed'})`,
              raw: mat,
            });
          }
          for (const subKey of ['dropped', 'unmapped', 'warnings', 'unsupported_properties', 'lossy_properties']) {
            if (Array.isArray(mat[subKey]) && mat[subKey].length > 0) {
              for (const sub of mat[subKey]) {
                unhandled.push({
                  bucket: `${mName} / ${subKey}`,
                  text: summarizeItem(sub),
                  raw: typeof sub === 'object' ? sub : null,
                });
              }
            }
          }
        }
      } else {
        pushArrayItems(generated, val, label);
      }
    }
  }

  for (const [key, label] of unhandledKeys) {
    const val = stageReport[key];
    if (Array.isArray(val) && val.length > 0) {
      pushArrayItems(unhandled, val, label);
    }
  }

  // Also check nested report sections (e.g., annotate has first_person / colliders sub-objects)
  for (const subSectionKey of ['first_person', 'colliders', 'morphs', 'expressions']) {
    const sub = stageReport[subSectionKey];
    if (sub && typeof sub === 'object' && !Array.isArray(sub)) {
      for (const [k, label] of generatedKeys) {
        if (Array.isArray(sub[k]) && sub[k].length > 0) {
          pushArrayItems(generated, sub[k], `${subSectionKey}:${label}`);
        }
      }
      for (const [k, label] of unhandledKeys) {
        if (Array.isArray(sub[k]) && sub[k].length > 0) {
          pushArrayItems(unhandled, sub[k], `${subSectionKey}:${label}`);
        }
      }
    }
  }

  return { generated, unhandled };
}

/**
 * Render the PMX terms gate verdict card.
 */
export function renderPmxTermsGateReport(containerEl, gateResult, meta = {}) {
  if (!containerEl) return;
  if (!gateResult) {
    containerEl.hidden = true;
    containerEl.innerHTML = '';
    return;
  }

  containerEl.hidden = false;
  const verdict = String(gateResult.verdict || 'not_convertible');
  const verdictJa = String(gateResult.verdict_ja || verdict);
  const allowed = verdict === 'convertible';
  const badgeCls = allowed ? 'ok' : verdict === 'needs_confirmation' ? 'warn' : 'err';
  const actionMsg = allowed
    ? '規約ゲート通過（可）: PMX モデルの表示を許可しました。'
    : `規約ゲートでブロック（${verdictJa}）: 規約上「可」ではないため PMX モデルを開きません。`;

  const groundsHtml = (gateResult.grounds || [])
    .map((g) => `<li>${escapeHtml(g)}</li>`)
    .join('');

  const pmxMeta = gateResult.pmx_metadata;
  const metaHtml = pmxMeta
    ? `<div class="kv-grid">
        <div><span class="k">モデル名 (JP/EN)</span><span class="v">${escapeHtml(pmxMeta.model_name_jp || '(なし)')} / ${escapeHtml(pmxMeta.model_name_en || '(なし)')}</span></div>
        <div><span class="k">PMX バージョン / 文字コード</span><span class="v">v${escapeHtml(pmxMeta.version ?? '?')} / ${escapeHtml(pmxMeta.encoding ?? '?')}</span></div>
       </div>`
    : '';

  const recordsHtml = (gateResult.terms_records || []).length > 0
    ? `<details class="report-details">
        <summary>抽出された規約テキスト (${gateResult.terms_records.length}件)</summary>
        ${gateResult.terms_records.map((rec) => {
          const preview = String(rec.text || '').slice(0, 1200);
          const truncated = String(rec.text || '').length > 1200 ? '\n... (以下省略)' : '';
          return `<div class="sub-card">
            <div class="sub-card-head">
              <strong>${escapeHtml(rec.id)}</strong>
              <span class="badge">${escapeHtml(rec.classification)}</span>
              <span class="mono">${escapeHtml(rec.origin)} (${escapeHtml(rec.encoding || 'unknown')})</span>
            </div>
            <div class="mono small">signals: ${escapeHtml((rec.matched_signals || []).join(', ') || 'none')}</div>
            <pre class="code-pre">${escapeHtml(preview + truncated)}</pre>
          </div>`;
        }).join('')}
      </details>`
    : '';

  const matchedReadmes = (gateResult.matched_readme_files || []).map((p) => p.split('/').pop()).join(', ') || 'なし';
  const timingNote = meta.execMs != null
    ? `gate=${meta.execMs}ms (${meta.cachedBoot ? 'Pyodide常駐' : `Pyodide起動含む ${meta.totalMs}ms`})`
    : '';

  containerEl.innerHTML = `
    <div class="gate-box gate-${badgeCls}">
      <div class="gate-header">
        <div>
          <span class="badge ${badgeCls}">PMX規約ゲート判定: ${escapeHtml(verdictJa)} (${escapeHtml(verdict)})</span>
          <span class="badge">source: ${escapeHtml(gateResult.source || 'none')}</span>
          <span class="badge">reason: ${escapeHtml(gateResult.reason_code || '-')}</span>
        </div>
        <span class="mono small">${escapeHtml(timingNote)}</span>
      </div>
      <p class="gate-action">${escapeHtml(actionMsg)}</p>
      <ul class="grounds-list">${groundsHtml || '<li>理由情報なし</li>'}</ul>
      <div class="mono small">検出 readme 候補: ${escapeHtml(matchedReadmes)} | 検査同梱ファイル数: ${(gateResult.inspected_bundled_files || []).length}件</div>
      ${metaHtml}
      ${recordsHtml}
      ${meta.dictLinkHtml || ''}
    </div>
  `;
}

/**
 * Render the integrated conversion + auto-verify report.
 */
export function renderConversionReport(containerEl, payload) {
  if (!containerEl) return;
  if (!payload) {
    containerEl.innerHTML = '<div class="empty-note">変換を実行すると、各段の成否・変更項目・対応不可項目・自動 verify 結果がここに表示されます。</div>';
    return;
  }

  const pipe = payload.pipelineReport;
  const verify = payload.verifyReport;
  const pSummary = pipe?.summary || {};
  const pipeOk = pipe?.status === 'success';
  const verifyOk = verify ? Boolean(verify.summary?.ok) : null;

  // 1. Overall banner
  const statusChips = [
    `<span class="badge ${pipeOk ? 'ok' : 'err'}">Pipeline: ${escapeHtml(String(pipe?.status || 'unknown').toUpperCase())}</span>`,
    `<span class="badge">Preset: ${escapeHtml(pipe?.preset || payload.presetName)}</span>`,
    `<span class="badge">Stages: ${pSummary.succeeded_stages ?? 0}/${pSummary.total_stages ?? 0} 成功, ${pSummary.failed_stages ?? 0} 失敗, ${pSummary.skipped_stages ?? 0} スキップ</span>`,
  ];
  if (verify) {
    statusChips.push(
      `<span class="badge ${verifyOk ? 'ok' : 'err'}">自動 Verify: ${verifyOk ? 'OK' : `ISSUE (破損参照 ${verify.summary?.total_broken_refs ?? 0}件)`}</span>`
    );
  } else if (payload.verifyError) {
    statusChips.push(`<span class="badge err">自動 Verify エラー</span>`);
  }

  let failedStageHtml = '';
  if (pipe?.failed_stage) {
    const fs = pipe.failed_stage;
    failedStageHtml = `
      <div class="alert-box err">
        <strong>失敗段: Step ${escapeHtml(fs.step)} (${escapeHtml(fs.stage)})</strong> —
        <code>${escapeHtml(fs.error_type || 'Error')}</code>: ${escapeHtml(fs.reason || '')}
      </div>
    `;
  }

  let unknownChunksHtml = '';
  if (Array.isArray(pipe?.glb_unknown_chunks) && pipe.glb_unknown_chunks.length > 0) {
    unknownChunksHtml = `
      <div class="alert-box warn">
        <strong>未対応 GLB チャンク検出 (${pipe.glb_unknown_chunks.length}件 — 黙って破棄せず記録)</strong>:
        <code>${escapeHtml(JSON.stringify(pipe.glb_unknown_chunks))}</code>
      </div>
    `;
  }

  // 2. Integrated Automatic Verify section
  let verifyHtml = '';
  if (verify) {
    const vs = verify.summary || {};
    const allBrokenRefs = [];
    for (const chk of verify.checks || []) {
      const broken = chk.evidence?.broken_refs || [];
      for (const br of broken) {
        allBrokenRefs.push({ check: chk, br });
      }
    }

    const catRows = Object.entries(vs.by_category || {})
      .map(([cat, st]) => `
        <tr>
          <td>${escapeHtml(cat)}</td>
          <td>${st.ok}/${st.total}</td>
          <td>${st.refs_checked}</td>
          <td class="${st.broken_refs > 0 ? 'txt-err' : 'txt-ok'}">${st.broken_refs}</td>
        </tr>
      `)
      .join('');

    let brokenRefsHtml = '';
    if (allBrokenRefs.length > 0) {
      brokenRefsHtml = `
        <div class="alert-box err">
          <strong>壊れた参照 (${allBrokenRefs.length}件) — JSON パス + evidence</strong>
          <div class="broken-list">
            ${allBrokenRefs.map(({ check, br }) => `
              <div class="broken-item">
                <div>
                  <span class="badge err">${escapeHtml(check.id)}</span>
                  <code class="json-path">${escapeHtml(br.path)}</code>
                </div>
                <div class="mono small">
                  ref_type=${escapeHtml(br.ref_type)} | value=${escapeHtml(JSON.stringify(br.value))} | expected=${escapeHtml(br.expected_range || '-')}
                </div>
                <div>${escapeHtml(br.reason)}</div>
                <details class="mini-details">
                  <summary>evidence JSON</summary>
                  <pre class="code-pre">${escapeHtml(JSON.stringify(check.evidence, null, 2))}</pre>
                </details>
              </div>
            `).join('')}
          </div>
        </div>
      `;
    } else {
      brokenRefsHtml = `<div class="alert-box ok">壊れた参照は 0 件です（全 ${vs.total_refs_checked ?? 0} 参照・${vs.total_checks ?? 0} チェック通過、VRM ${escapeHtml(verify.vrm_version || 'unknown')}）。</div>`;
    }

    const checkListHtml = (verify.checks || [])
      .map((chk) => {
        const isOk = chk.status === 'ok';
        return `
          <div class="check-row">
            <span class="badge ${isOk ? 'ok' : 'err'}">${isOk ? 'OK' : 'ISSUE'}</span>
            <strong>${escapeHtml(chk.id)}</strong>
            <span>${escapeHtml(chk.message)}</span>
            <span class="mono small">(refs=${chk.evidence?.total_refs_checked ?? 0}, broken=${chk.evidence?.broken_count ?? 0})</span>
          </div>
        `;
      })
      .join('');

    verifyHtml = `
      <section class="report-section">
        <h4>自動 Verify 検証結果（変換後出力）</h4>
        ${brokenRefsHtml}
        <details class="report-details" ${allBrokenRefs.length > 0 ? 'open' : ''}>
          <summary>Verify カテゴリ集計 &amp; 全 ${vs.total_checks ?? 0} チェック項目（問題なし含む）</summary>
          <table class="data-table">
            <thead><tr><th>カテゴリ</th><th>OK/Total</th><th>検査参照数</th><th>破損参照数</th></tr></thead>
            <tbody>${catRows}</tbody>
          </table>
          <div class="check-list">${checkListHtml}</div>
        </details>
      </section>
    `;
  } else if (payload.verifyError) {
    verifyHtml = `
      <section class="report-section">
        <h4>自動 Verify 検証結果</h4>
        <div class="alert-box err">自動 Verify 実行エラー: ${escapeHtml(payload.verifyError)}</div>
      </section>
    `;
  }

  // 3. Per-stage detailed breakdown + aggregate unhandled items
  const allUnhandled = [];
  const stagesHtml = (pipe?.stages || [])
    .map((st) => {
      const stStatus = String(st.status || 'unknown').toLowerCase();
      const cls = stStatus === 'succeeded' ? 'ok' : stStatus === 'failed' ? 'err' : 'warn';
      const { generated, unhandled } = extractStageItems(st.stage, st.report);

      for (const u of unhandled) {
        allUnhandled.push({ step: st.step, stage: st.stage, ...u });
      }

      const genHtml = generated.length > 0
        ? `<div class="stage-list-block">
            <div class="stage-list-title">生成・変更された項目 (${generated.length}件)</div>
            <ul class="item-list">
              ${generated.slice(0, 120).map((g) => `<li><span class="tag">${escapeHtml(g.bucket)}</span> ${escapeHtml(g.text)}</li>`).join('')}
              ${generated.length > 120 ? `<li class="mono">... 他 ${generated.length - 120} 件（下の生 JSON に全件記録）</li>` : ''}
            </ul>
          </div>`
        : '';

      const unHtml = unhandled.length > 0
        ? `<div class="stage-list-block unhandled">
            <div class="stage-list-title">対応できず落ちた項目 / 要確認 / スキップ / 警告 (${unhandled.length}件)</div>
            <ul class="item-list">
              ${unhandled.map((u) => `<li><span class="tag warn">${escapeHtml(u.bucket)}</span> ${escapeHtml(u.text)}</li>`).join('')}
            </ul>
          </div>`
        : '<div class="mono small">対応不可・ドロップ・スキップ項目: 0件</div>';

      const errHtml = st.error
        ? `<div class="alert-box err">${escapeHtml(st.error.type || 'Error')}: ${escapeHtml(st.error.message || '')}</div>`
        : '';

      const rawJsonHtml = st.report
        ? `<details class="mini-details">
            <summary>段レポート生 JSON（全フィールド）</summary>
            <pre class="code-pre">${escapeHtml(JSON.stringify(st.report, null, 2))}</pre>
          </details>`
        : '';

      return `
        <div class="stage-card">
          <div class="stage-card-head">
            <span class="badge ${cls}">Step ${escapeHtml(st.step)}: ${escapeHtml(st.stage)} (${escapeHtml(stStatus.toUpperCase())})</span>
            <span class="mono small">${escapeHtml(st.headline || '')}</span>
          </div>
          ${errHtml}
          ${genHtml}
          ${unHtml}
          ${rawJsonHtml}
        </div>
      `;
    })
    .join('');

  const unhandledSummaryHtml = allUnhandled.length > 0
    ? `
      <section class="report-section">
        <h4>全段集約：対応できず落ちた項目・要確認・スキップ・Lint指摘 (${allUnhandled.length}件)</h4>
        <div class="alert-box warn">
          <ul class="item-list">
            ${allUnhandled.map((u) => `<li><span class="tag warn">Step ${escapeHtml(u.step)} ${escapeHtml(u.stage)} / ${escapeHtml(u.bucket)}</span> ${escapeHtml(u.text)}</li>`).join('')}
          </ul>
        </div>
      </section>
    `
    : `
      <section class="report-section">
        <h4>全段集約：対応できず落ちた項目・要確認・スキップ</h4>
        <div class="alert-box ok">全段で対応不可・ドロップ・スキップ・警告項目は 0 件でした。</div>
      </section>
    `;

  const sizeInfo = payload.outputProduced
    ? `入力 ${formatBytes(payload.inputByteLength)} → 出力 ${formatBytes(payload.outputByteLength)}`
    : `入力 ${formatBytes(payload.inputByteLength)}（出力ファイル未生成）`;

  const timingInfo = `実行 ${payload.execMs}ms / 合計 ${payload.totalMs}ms (${payload.cachedBoot ? 'Pyodide常駐' : `初回起動 ${payload.bootStats?.totalInitMs ?? '?'}ms`})`;

  containerEl.innerHTML = `
    <div class="report-header-bar">
      <div class="chip-row">${statusChips.join('')}</div>
      <div class="mono small">${escapeHtml(sizeInfo)} | ${escapeHtml(timingInfo)}</div>
    </div>
    ${failedStageHtml}
    ${unknownChunksHtml}
    ${verifyHtml}
    ${unhandledSummaryHtml}
    <section class="report-section">
      <h4>各段の成否と詳細 (${(pipe?.stages || []).length}段)</h4>
      <div class="stage-list">${stagesHtml}</div>
    </section>
    <details class="report-details">
      <summary>テキストレポート全文 (pipeline_report.txt / verify_report.txt)</summary>
      <pre class="code-pre">${escapeHtml(payload.pipelineReportText || '')}${payload.verifyReportText ? '\n' + escapeHtml(payload.verifyReportText) : ''}</pre>
    </details>
  `;
}