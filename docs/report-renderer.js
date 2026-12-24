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

import { checkFinding, checkTitle, isSuccess, secondsText, stageLabel } from './labels.js';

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
    const nameKeys = [
      'name', 'preset', 'material_name', 'material', 'bone', 'bone_name', 'chain_name', 'root_name',
      'morph_name', 'node_name', 'source_path', 'property', 'source_property', 'target_property',
      'status_label_ja', 'exclusion_label_ja', 'recommended_preset',
    ];
    const reasonKeys = ['reason_detail', 'detail', 'message', 'description', 'reason'];
    const values = nameKeys.map((k) => item[k]);
    values.push(reasonKeys.map((k) => item[k]).find(Boolean));
    const parts = [];
    for (const val of values) {
      if (val === undefined || val === null || val === '') continue;
      const text = typeof val === 'object' ? JSON.stringify(val) : String(val);
      if (!parts.includes(text)) parts.push(text);
    }
    if (parts.length > 0) {
      return parts.join('、');
    }
    return JSON.stringify(item);
  }
  return String(item);
}

const CHAIN_NAMES = {
  forearm: '前腕', left_forearm: '左の前腕', right_forearm: '右の前腕',
  shin: 'すね', left_shin: '左のすね', right_shin: '右のすね',
};

/** Why twist bones were not added. Everything else means the vertices are unreadable. */
const TWIST_REASONS = {
  target_chain_not_found: '腕の骨の並びが見つからない',
  already_has_twist_bones: '元からある',
  no_vertices_to_redistribute: '一緒に動く頂点がない',
  unsupported_extension: '形のデータが圧縮されていて読めない',
};

function twistNotAdded(entry, otherPartsDone = false) {
  const why = TWIST_REASONS[entry.reason] || '頂点のデータを読めない';
  if (otherPartsDone && entry.primitives) {
    return `${why}部品が ${entry.primitives.length} 個あります。その部品は、腕をひねると元のままつぶれます。`;
  }
  const where = entry.chain ? `${CHAIN_NAMES[entry.chain] || entry.chain}: ` : '';
  return `${where}${why}ので、ねじり用の骨は足していません。`;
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
      if (chk.status === 'ok') continue;
      const sev = String(chk.severity || chk.status || '').toLowerCase();
      if (sev === 'error' || sev === 'warning' || sev === 'info') {
        unhandled.push({
          bucket: `lint:${sev}`,
          text: `${checkTitle(chk)}: ${checkFinding(chk) || chk.message || ''}`,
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
          text: `${br.reason} ${br.path}`,
          raw: br,
        });
      }
    }
    return { generated, unhandled };
  }

  if (stageName === 'twist') {
    for (const chain of stageReport.chains || []) {
      const moved = chain.existing_twist_bones?.length
        ? `元からある ${chain.existing_twist_bones.join('、')} の分も移しています。`
        : '';
      generated.push({
        bucket: chain.name,
        text:
          `${CHAIN_NAMES[chain.name] || chain.name}: 骨を ${chain.added_bones.length} 本足し、` +
          `頂点 ${chain.redistributed_vertices} 個をその骨で動かします。${moved}`,
        raw: chain,
      });
    }
    for (const entry of stageReport.skipped || []) {
      unhandled.push({ bucket: entry.reason, text: twistNotAdded(entry, !stageReport.not_applied), raw: entry });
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
    ['converted', '変換項目'],
    ['assignments', '割り当てた表情'],
    ['generated_collider_groups', '当たり判定のまとまり'],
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
    ['proposals', '割り当てなかった候補'],
    ['unassigned_morphs', '割り当てていない変形'],
    ['unfilled_details', '補えなかった表情'],
    ['out_of_scope', '変えなかったもの'],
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
              text: `${mName} は変えていません。${mat.reason_detail || mat.reason || mat.message || ''}`,
              raw: mat,
            });
          } else {
            generated.push({
              bucket: 'マテリアル変換',
              text: mName,
              raw: mat,
            });
          }
          for (const subKey of ['dropped', 'unmapped', 'warnings', 'unsupported_properties', 'lossy_properties']) {
            if (Array.isArray(mat[subKey]) && mat[subKey].length > 0) {
              for (const sub of mat[subKey]) {
                unhandled.push({
                  bucket: `${mName} / ${subKey}`,
                  text: `${mName}: ${summarizeItem(sub)}`,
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
    // The per-material list above already covers these.
    if (key === 'out_of_scope' && Array.isArray(stageReport.materials)) continue;
    if (Array.isArray(val) && val.length > 0) {
      pushArrayItems(unhandled, val, label);
    }
  }

  // Also check nested report sections (e.g., annotate has first_person / colliders sub-objects)
  for (const subSectionKey of ['first_person', 'colliders', 'morphs', 'expressions']) {
    const sub = stageReport[subSectionKey];
    if (sub && typeof sub === 'object' && !Array.isArray(sub)) {
      for (const it of Array.isArray(sub.items) ? sub.items : []) {
        if (it.status === 'existing') continue;
        pushArrayItems(it.status === 'generated' ? generated : unhandled, [it], subSectionKey);
      }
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
 * Raw evidence for detail mode.
 */
export function rawDetails(title, text) {
  if (!text) return '';
  const body = typeof text === 'string' ? text : JSON.stringify(text, null, 2);
  return `<details class="raw expert-only"><summary>${escapeHtml(title)}</summary><pre class="code-pre">${escapeHtml(body)}</pre></details>`;
}

/**
 * A list that shows the first few entries and keeps the rest one click away.
 */
export function cappedList(itemsHtml, cap = 5) {
  if (itemsHtml.length === 0) return '';
  const head = `<ul class="item-list">${itemsHtml.slice(0, cap).join('')}</ul>`;
  if (itemsHtml.length <= cap) return head;
  return (
    head +
    `<details class="more"><summary>残り ${itemsHtml.length - cap} 件を表示</summary>` +
    `<ul class="item-list">${itemsHtml.slice(cap).join('')}</ul></details>`
  );
}

function itemHtml(item) {
  return `<li><span class="tag expert-only">${escapeHtml(item.bucket)}</span> ${escapeHtml(item.text)}</li>`;
}

export function brokenRefsHtml(verifyReport) {
  const rows = [];
  for (const chk of verifyReport?.checks || []) {
    for (const br of chk.evidence?.broken_refs || []) {
      rows.push(
        `<li>${escapeHtml(br.reason)}<br /><code>${escapeHtml(br.path)}</code> ` +
        `<span class="expert-only">${escapeHtml(chk.id)}、値 ${escapeHtml(JSON.stringify(br.value))}、正しい範囲 ${escapeHtml(br.expected_range || '不明')}</span></li>`
      );
    }
  }
  return cappedList(rows);
}

export function unknownChunksHtml(chunks) {
  if (!Array.isArray(chunks) || chunks.length === 0) return '';
  const names = chunks.map((c) => `${c.type_ascii || c.type_hex}（${formatBytes(c.length)}）`).join('、');
  return `<div class="alert warn">このファイルには、扱えないデータが ${chunks.length} 個入っています。${escapeHtml(names)}</div>`;
}

const GATE_REASONS = {
  no_terms_source: {
    why: '利用規約が見つかりませんでした。',
    next: '配布されたときの ZIP かフォルダを、README が入ったまま開いてください。',
  },
  ambiguous_readme_text: {
    why: '一緒に入っていた文書から、利用条件を読み取れませんでした。',
    next: '文書を読み、配布ページで利用条件を確かめてください。条件が書かれた README があれば、一緒に入れて開き直せます。',
  },
  readme_undecodable: {
    why: '一緒に入っていた文書が文字化けして読めませんでした。',
    next: 'README を UTF-8 か Shift_JIS で保存し直して、もう一度開いてください。',
  },
  ambiguous_embedded_text: {
    why: 'モデルの中に説明はありますが、利用条件を読み取れませんでした。',
    next: '配布されたときの ZIP かフォルダを、README が入ったまま開いてください。',
  },
  pmx_unreadable: {
    why: 'PMX ファイルを読み取れませんでした。',
    next: 'ファイルが壊れていないか確かめて、入手し直してください。',
  },
};

/**
 * Render the PMX terms result: what happened, why, and what to do next.
 * The verdict itself comes from the core and is never changed here.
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
  const allowed = verdict === 'convertible';
  const reason = GATE_REASONS[gateResult.reason_code];
  const grounds = (gateResult.grounds || []).map(String);
  const records = gateResult.terms_records || [];
  const documents = (gateResult.matched_readme_files || []).map((p) => p.split('/').pop());

  const recordsHtml = records.length > 0
    ? `<details class="terms"><summary>${allowed ? '規約を読む' : '見つかった文章を読む'}</summary>${records.map((rec) =>
        `<h5>${escapeHtml(String(rec.origin || rec.id).split('/').pop())}</h5>` +
        `<div class="terms-text">${escapeHtml(rec.text || '')}</div>` +
        `<p class="note expert-only">${escapeHtml(rec.id)}、${escapeHtml(rec.classification)}、${escapeHtml(rec.encoding || '文字コード不明')}、手がかり ${escapeHtml((rec.matched_signals || []).join(', ') || 'なし')}</p>`
      ).join('')}</details>`
    : '';

  const expertHtml =
    `<div class="expert-only">` +
    `<p class="note">${escapeHtml(gateResult.verdict_ja || verdict)}（${escapeHtml(verdict)}）、${escapeHtml(gateResult.reason_code || '')}、${escapeHtml(gateResult.source || '')}</p>` +
    (grounds.length ? `<ul class="item-list">${grounds.map((g) => `<li>${escapeHtml(g)}</li>`).join('')}</ul>` : '') +
    (meta.dictLinkHtml || '') +
    `</div>` +
    rawDetails('判定の生データ', gateResult);

  if (allowed) {
    containerEl.innerHTML =
      `<p>利用規約を確認できました。内容は使う前に読んでください。</p>${recordsHtml}${expertHtml}`;
    return;
  }

  const why = reason?.why || grounds[0] || '利用規約を確認できませんでした。';
  const next = reason?.next || '配布ページで利用条件を確かめてください。';
  containerEl.innerHTML =
    `<h3>${verdict === 'needs_confirmation' ? 'このモデルは、まだ開けません' : 'このモデルは開けません'}</h3>` +
    (meta.fileName ? `<p class="note">${escapeHtml(meta.fileName)}</p>` : '') +
    `<p>${escapeHtml(why)}</p>` +
    (documents.length ? `<p class="note">見つかった文書: ${escapeHtml(documents.join('、'))}</p>` : '') +
    `<h4>次にできること</h4><p>${escapeHtml(next)}</p>` +
    recordsHtml +
    expertHtml;
}

const FAILED_NEXT = {
  twist: '「変換のしかた」を「材質と表情だけ」にすると、この工程を通らずに変換できます。',
};

const EXPRESSION_NAMES = {
  happy: '喜び', angry: '怒り', sad: '悲しみ', relaxed: '安らぎ', surprised: '驚き', neutral: '通常',
  aa: '口（あ）', ih: '口（い）', ou: '口（う）', ee: '口（え）', oh: '口（お）',
  blink: 'まばたき', blinkLeft: '左ウィンク', blinkRight: '右ウィンク',
  lookUp: '視線（上）', lookDown: '視線（下）', lookLeft: '視線（左）', lookRight: '視線（右）',
};

/**
 * What the user should know about one stage, in a sentence or two.
 * The stage's own section below still lists every single item.
 */
function stageNotes(stage, report, unhandledCount) {
  if (!report) return [];
  const count = (key) => (Array.isArray(report[key]) ? report[key].length : 0);
  const notes = [];
  switch (stage) {
    case 'version':
      if (report.orientation?.status === 'rotated') {
        notes.push(`モデルを 180 度回して、VRM ${report.target_version} の向きに合わせました。形は変わっていません。`);
      } else if (report.orientation) {
        notes.push(`モデルの向きは変えられませんでした。VRM ${report.target_version} のアプリでは後ろ向きに表示されます。`);
      }
      if (count('information_loss')) notes.push(`変換先に置き場所がなく、失われた情報が ${count('information_loss')} 件あります。`);
      if (count('kept_unconvertible')) notes.push(`変換できない情報 ${count('kept_unconvertible')} 件は、ファイルの中に控えとして残しました。`);
      break;
    case 'mtoon':
      if (count('out_of_scope')) notes.push(`${count('out_of_scope')} 個の材質は、MToon にできないので元のままです。`);
      break;
    case 'twist':
      if (report.not_applied) {
        notes.push(twistNotAdded(report.not_applied));
      } else {
        notes.push(...(report.skipped || []).map((entry) => twistNotAdded(entry, true)));
        if (report.vrm0_note) {
          notes.push('VRM 0.x では、ねじり用の骨を動かせないアプリがあります。そのアプリでは、腕の見た目は元のままです。');
        }
      }
      break;
    case 'expressions':
    case 'expressions-v0':
      if (count('proposals')) notes.push(`似た名前の変形が ${count('proposals')} 個ありますが、確実ではないので割り当てていません。`);
      break;
    case 'expression-fill':
      if (count('missing_presets')) {
        notes.push(`まだない表情: ${report.missing_presets.map((n) => EXPRESSION_NAMES[n] || n).join('、')}`);
      }
      break;
    case 'springbone':
      if (count('preserved_existing_springs')) notes.push(`元からある揺れもの ${count('preserved_existing_springs')} 本は、そのまま残しました。`);
      if (count('needs_confirmation')) notes.push(`揺らすか判断できなかった骨の並びが ${count('needs_confirmation')} 本あります。`);
      break;
    case 'lint':
      if (unhandledCount) notes.push(`変換前のモデルに、気をつけたい点が ${unhandledCount} 件あります。「点検」で読めます。`);
      break;
    default:
      if (unhandledCount) notes.push(`「${stageLabel(stage)}」で、変えなかったものか注意が必要なものが ${unhandledCount} 件あります。`);
  }
  return notes.map((text) => ({ stage, text }));
}

/**
 * Render the conversion result: outcome first, then what to look at, then every stage.
 */
export function renderConversionReport(containerEl, payload) {
  if (!containerEl) return;
  if (!payload) {
    containerEl.innerHTML = '';
    return;
  }

  const pipe = payload.pipelineReport;
  const verify = payload.verifyReport;
  const ok = isSuccess(pipe?.status);
  const brokenCount = Number(verify?.summary?.total_broken_refs || 0);
  const failed = pipe?.failed_stage;
  const stages = pipe?.stages || [];

  let kind = 'ok';
  let headline = payload.outputProduced ? '変換しました' : '診断しました';
  let detail = `${secondsText(payload.execMs)}で終わりました。`;
  if (payload.outputProduced) {
    detail = `${formatBytes(payload.inputByteLength)} から ${formatBytes(payload.outputByteLength)} になりました。`;
  }
  if (!ok) {
    kind = 'err';
    headline = '変換できませんでした';
    detail = failed
      ? `「${stageLabel(failed.stage)}」で止まりました。${FAILED_NEXT[failed.stage] || ''}`
      : '途中で止まりました。';
  } else if (brokenCount > 0) {
    kind = 'err';
    headline = '変換しましたが、壊れた参照があります';
    detail = `${brokenCount} か所です。このまま使うと、表示や動きがおかしくなることがあります。`;
  } else if (payload.verifyError) {
    kind = 'warn';
    headline = '変換しましたが、検証できませんでした';
    detail = String(payload.verifyError);
  }

  const toCheck = [];
  const stagesHtml = stages.map((st) => {
    const status = String(st.status || 'unknown').toLowerCase();
    const report = st.stage_report || st.report;
    const { generated, unhandled } = extractStageItems(st.stage, report);
    toCheck.push(...stageNotes(st.stage, report, unhandled.length));
    const statusText = isSuccess(status) ? '' : status === 'failed' ? '失敗' : '未実行';
    return (
      `<details class="stage-result"><summary>${escapeHtml(stageLabel(st.stage))}` +
      (statusText ? ` <span class="badge ${status === 'failed' ? 'err' : 'warn'}">${statusText}</span>` : '') +
      `</summary>` +
      (st.error ? `<div class="alert err">${escapeHtml(st.error.message || st.error.type || '')}</div>` : '') +
      (generated.length ? `<h5>変えたもの ${generated.length} 件</h5>${cappedList(generated.map(itemHtml))}` : '') +
      (unhandled.length ? `<h5>変えなかったもの、注意するもの ${unhandled.length} 件</h5>${cappedList(unhandled.map(itemHtml))}` : '') +
      (!generated.length && !unhandled.length && !st.error ? '<p class="note">変えたものはありません。</p>' : '') +
      (st.headline ? `<p class="note expert-only">${escapeHtml(st.headline)}</p>` : '') +
      rawDetails('生データ', report) +
      `</details>`
    );
  }).join('');

  containerEl.innerHTML =
    `<div class="alert ${kind}" role="status"><strong>${escapeHtml(headline)}</strong><p>${escapeHtml(detail)}</p></div>` +
    (failed?.reason ? `<p class="note">原因: ${escapeHtml(failed.reason)}</p>` : '') +
    unknownChunksHtml(pipe?.glb_unknown_chunks) +
    (brokenCount > 0 ? brokenRefsHtml(verify) : '') +
    (toCheck.sort((a, b) => (a.stage === 'lint') - (b.stage === 'lint')).length
      ? '<h4>知っておくこと</h4>' +
        cappedList(toCheck.map((u) =>
          `<li>${escapeHtml(u.text)}</li>`
        ), 6)
      : '') +
    (stagesHtml ? `<h4>したこと</h4><div class="stage-results">${stagesHtml}</div>` : '') +
    rawDetails('レポート全文', [payload.pipelineReportText, payload.verifyReportText].filter(Boolean).join('\n'));
}
