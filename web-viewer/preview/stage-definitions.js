/**
 * Himorogi Web Viewer — Phase 2 Stage Definitions (All 13 CLI Subcommands).
 *
 * Declarative metadata, parameter form schema, option collectors, and
 * CLI-equivalent command preview builders matching py-core/himorogi_cli.py
 * and py-core/himorogi_pipeline.py without duplicating any conversion logic.
 */

export const STAGE_DEFINITIONS = [
  {
    id: 'lint',
    label: 'lint — 品質診断 (21項目 / 読取専用)',
    cliModule: 'vrm_lint.py',
    mutating: false,
    batchable: true,
    vrmDomain: 'both',
    description:
      'VRM 1.0 / 0.x・glTF の構造・表情・SpringBone・テクスチャ・メタデータ・その他の全 21 項目を重大度（error / warning / info / ok）と実測 evidence 付きで診断します。問題なし項目も省略せず出力します。',
    params: [
      {
        key: 'fail_on_error',
        type: 'checkbox',
        label: 'error 重大度の指摘が 1 件以上あれば失敗ステータスにする (--fail-on-error)',
        defaultValue: false,
      },
    ],
  },
  {
    id: 'verify',
    label: 'verify — 参照整合性検証 (読取専用)',
    cliModule: 'vrm_output_verify.py',
    mutating: false,
    batchable: true,
    vrmDomain: 'both',
    description:
      '変換後または任意の glTF / VRM ファイルに対して、ノード・メッシュ・マテリアル・スキン・SpringBone・表情等の参照整合性を検証し、壊れた参照を JSON パスと evidence で明示します。',
    params: [
      {
        key: 'fail_on_issue',
        type: 'checkbox',
        label: '破損参照・整合性問題があれば失敗ステータスにする (既定 ON)',
        defaultValue: true,
      },
    ],
  },
  {
    id: 'convert',
    label: 'convert — シェーダ規則変換 (lilToon / Poiyomi / UTS2 → MToon)',
    cliModule: 'convert_apply.py / convert_rules.py',
    mutating: true,
    batchable: true,
    vrmDomain: 'both',
    description:
      '外部ルールテーブル (rules/*_to_mtoon.json) に基づいてマテリアルパラメータを MToon へ dry-run 変換します。対応できない項目は dropped / unmapped として全件レポートします。',
    params: [
      {
        key: 'source_shader',
        type: 'select',
        label: '変換元シェーダ規則テーブル (--rules)',
        defaultValue: 'lilToon',
        options: [
          { value: 'lilToon', label: 'lilToon → MToon (rules/liltoon_to_mtoon.json)' },
          { value: 'Poiyomi', label: 'Poiyomi → MToon (rules/poiyomi_to_mtoon.json)' },
          { value: 'UTS2', label: 'UTS2 → MToon (rules/uts2_to_mtoon.json)' },
        ],
      },
    ],
  },
  {
    id: 'batch',
    label: 'batch — 複数ファイル一括適用 & 集約レポート',
    cliModule: 'convert_batch.py / himorogi_pipeline.py',
    mutating: true,
    batchable: false,
    isBatchRedirect: true,
    vrmDomain: 'both',
    description:
      '複数の VRM / GLB / glTF JSON ファイルを一括処理し、失敗ファイルがあっても継続して全失敗理由を集約レポートに明示します。専用「一括実行 (Batch)」タブで複数ファイルを投入して実行します。',
    params: [],
  },
  {
    id: 'twist',
    label: 'twist — 仮想ツイストボーン生成',
    cliModule: 'convert_twist.py',
    mutating: true,
    batchable: true,
    vrmDomain: 'both',
    description:
      '前腕・すね等の対象チェーンに仮想ツイストボーンと VRMC_node_constraint (Roll) を生成します。対象チェーンがターゲットスキンの joints に含まれない場合は明示的にエラー報告します。',
    params: [
      {
        key: 'chains',
        type: 'multicheck',
        label: '対象チェーン (--chains)',
        defaultValue: ['forearm'],
        options: [
          { value: 'forearm', label: 'forearm (左右前腕)' },
          { value: 'left_forearm', label: 'left_forearm' },
          { value: 'right_forearm', label: 'right_forearm' },
          { value: 'shin', label: 'shin (左右すね)' },
          { value: 'left_shin', label: 'left_shin' },
          { value: 'right_shin', label: 'right_shin' },
        ],
      },
      {
        key: 'twist_count',
        type: 'number',
        label: 'チェーンあたりのツイストボーン本数 (1〜3, --twist-count)',
        defaultValue: 2,
        min: 1,
        max: 3,
        step: 1,
        integer: true,
      },
      {
        key: 'skin_index',
        type: 'optional-int',
        label: '対象 skin インデックス (空欄=0, --skin-index)',
        defaultValue: '',
        min: 0,
        placeholder: '0 (既定)',
      },
      {
        key: 'interpolation',
        type: 'select',
        label: '軸方向ウェイト再分配カーブ (--interpolation)',
        defaultValue: 'smoothstep',
        options: [
          { value: 'smoothstep', label: 'smoothstep (既定)' },
          { value: 'linear', label: 'linear' },
        ],
      },
      {
        key: 'emit_constraints',
        type: 'checkbox',
        label: 'VRMC_node_constraint (Roll) ノードを生成する (既定 ON)',
        defaultValue: true,
      },
    ],
  },
  {
    id: 'expressions',
    label: 'expressions — VRM 1.0 表情プリセット自動割当',
    cliModule: 'convert_expressions.py',
    mutating: true,
    batchable: true,
    vrmDomain: '1.0',
    description:
      '外部辞書 (rules/expression_presets.json) を用いてモーフターゲットを VRM 1.0 表情プリセットへ自動対応付けします。',
    params: [
      {
        key: 'confidence_threshold',
        type: 'number',
        label: '自動適用しきい値 (0.0〜1.0, --threshold)',
        defaultValue: 0.70,
        min: 0.0,
        max: 1.0,
        step: 0.05,
      },
      {
        key: 'proposal_threshold',
        type: 'number',
        label: '候補提案しきい値 (0.0〜1.0, --proposal-threshold)',
        defaultValue: 0.40,
        min: 0.0,
        max: 1.0,
        step: 0.05,
      },
    ],
  },
  {
    id: 'expressions-v0',
    label: 'expressions-v0 — VRM 0.x BlendShapeMaster 自動割当',
    cliModule: 'convert_expressions_v0.py',
    mutating: true,
    batchable: true,
    vrmDomain: '0.x',
    description:
      'VRM 0.x の blendShapeMaster へモーフターゲットを自動対応付けします (rules/expression_presets_v0.json)。',
    params: [
      {
        key: 'confidence_threshold',
        type: 'number',
        label: '自動適用しきい値 (0.0〜1.0, --threshold)',
        defaultValue: 0.70,
        min: 0.0,
        max: 1.0,
        step: 0.05,
      },
      {
        key: 'proposal_threshold',
        type: 'number',
        label: '候補提案しきい値 (0.0〜1.0, --proposal-threshold)',
        defaultValue: 0.40,
        min: 0.0,
        max: 1.0,
        step: 0.05,
      },
    ],
  },
  {
    id: 'expression-fill',
    label: 'expression-fill — 欠損 VRM 1.0 表情プリセット補完合成',
    cliModule: 'convert_expression_fill.py',
    mutating: true,
    batchable: true,
    vrmDomain: '1.0',
    description:
      '既存表情やモーフターゲットの組み合わせ規則 (rules/expression_synthesis.json) に基づいて未割当の VRM 1.0 表情プリセットを補完合成します。',
    params: [
      {
        key: 'target_presets',
        type: 'csv-optional',
        label: '対象プリセット絞り込み (カンマ区切り・空欄で欠損全件)',
        defaultValue: '',
        placeholder: '例: happy,sad,angry (空欄=自動全件)',
      },
    ],
  },
  {
    id: 'mtoon',
    label: 'mtoon — 標準 PBR → VRM 1.0 MToon 変換',
    cliModule: 'convert_mtoon.py',
    mutating: true,
    batchable: true,
    vrmDomain: '1.0',
    description:
      '標準 PBR マテリアルを VRM 1.0 VRMC_materials_mtoon へ変換します（既存 MToon は維持、対象外マテリアルはレポートに明示）。',
    params: [
      {
        key: 'shade_darken_factor',
        type: 'number',
        label: '陰色暗化係数 (--shade-darken, 既定 0.70)',
        defaultValue: 0.70,
        min: 0.0,
        max: 1.0,
        step: 0.05,
      },
      {
        key: 'shading_shift_factor',
        type: 'number',
        label: 'シェーディングシフト (-1.0〜1.0, --shading-shift, 既定 0.0)',
        defaultValue: 0.0,
        min: -1.0,
        max: 1.0,
        step: 0.05,
      },
      {
        key: 'shading_toony_factor',
        type: 'number',
        label: 'トゥーン度 (0.0〜1.0, --shading-toony, 既定 0.9)',
        defaultValue: 0.9,
        min: 0.0,
        max: 1.0,
        step: 0.05,
      },
      {
        key: 'gi_equalization_factor',
        type: 'number',
        label: 'GI 均一化係数 (0.0〜1.0, --gi-equalization, 既定 0.9)',
        defaultValue: 0.9,
        min: 0.0,
        max: 1.0,
        step: 0.05,
      },
      {
        key: 'outline_width_mode',
        type: 'select',
        label: '輪郭線モード (--outline-mode)',
        defaultValue: 'none',
        options: [
          { value: 'none', label: 'none (輪郭線なし・既定)' },
          { value: 'worldCoordinates', label: 'worldCoordinates' },
          { value: 'screenCoordinates', label: 'screenCoordinates' },
        ],
      },
      {
        key: 'outline_width_factor',
        type: 'number',
        label: '輪郭線幅 (--outline-width, 既定 0.0)',
        defaultValue: 0.0,
        min: 0.0,
        max: 0.1,
        step: 0.002,
      },
      {
        key: 'outline_color_darken_factor',
        type: 'number',
        label: '輪郭線色暗化係数 (--outline-darken, 既定 0.50)',
        defaultValue: 0.50,
        min: 0.0,
        max: 1.0,
        step: 0.05,
      },
    ],
  },
  {
    id: 'annotate',
    label: 'annotate — FirstPerson / ボディコライダ自動生成',
    cliModule: 'convert_annotate.py',
    mutating: true,
    batchable: true,
    vrmDomain: '1.0',
    description:
      'VRM 1.0 の firstPerson meshAnnotations と SpringBone 用ボディコライダを自動生成します (rules/annotate_thresholds.json)。',
    params: [
      {
        key: 'generate_first_person',
        type: 'checkbox',
        label: 'firstPerson meshAnnotations を生成する (既定 ON)',
        defaultValue: true,
      },
      {
        key: 'generate_colliders',
        type: 'checkbox',
        label: 'SpringBone ボディコライダを生成する (既定 ON)',
        defaultValue: true,
      },
    ],
  },
  {
    id: 'springbone',
    label: 'springbone — VRM 1.0 SpringBone 自動生成',
    cliModule: 'convert_springbone.py',
    mutating: true,
    batchable: true,
    vrmDomain: '1.0',
    description:
      '揺れものボーンチェーンを 7 カテゴリへ自動分類し、VRMC_springBone スプリングと初期物理パラメータを生成します (rules/springbone_presets.json)。',
    params: [
      {
        key: 'categories',
        type: 'multicheck-optional',
        label: '生成対象カテゴリ絞り込み (全未選択=全カテゴリ対象, --categories)',
        defaultValue: [],
        options: [
          { value: 'hair', label: 'hair (髪)' },
          { value: 'skirt', label: 'skirt (スカート)' },
          { value: 'cape_coat', label: 'cape_coat (マント/コート)' },
          { value: 'ribbon_tie', label: 'ribbon_tie (リボン/ネクタイ)' },
          { value: 'ear_tail', label: 'ear_tail (耳/尻尾)' },
          { value: 'sleeve', label: 'sleeve (袖)' },
          { value: 'accessory', label: 'accessory (装飾)' },
        ],
      },
      {
        key: 'link_existing_collider_groups',
        type: 'checkbox',
        label: '既存 VRMC_springBone colliderGroups を生成スプリングに自動リンクする (既定 ON)',
        defaultValue: true,
      },
    ],
  },
  {
    id: 'skirt-collider',
    label: 'skirt-collider — 脚干渉対応スカートコライダ自動生成',
    cliModule: 'convert_skirt_collider.py',
    mutating: true,
    batchable: true,
    vrmDomain: '1.0',
    description:
      'hips 配下のスカートチェーンを検出し、脚との貫通を抑える VRMC_springBone コライダを自動生成します (rules/skirt_collider_thresholds.json)。',
    params: [
      {
        key: 'info',
        type: 'note',
        label: '既定の外部しきい値設定 (rules/skirt_collider_thresholds.json) を使用して実行します。追加の必須パラメータはありません。',
      },
    ],
  },
  {
    id: 'version',
    label: 'version — VRM 0.x ⇔ 1.0 双方向バージョン変換',
    cliModule: 'convert_version.py',
    mutating: true,
    batchable: true,
    vrmDomain: 'both',
    description:
      'VRM 0.x (VRM) と VRM 1.0 (VRMC_vrm / VRMC_springBone) を相互変換します。変換不可・情報欠落項目は全件レポートに明示します (rules/version_mapping.json)。',
    params: [
      {
        key: 'target_version',
        type: 'select',
        label: '変換先バージョン (--to)',
        defaultValue: 'auto',
        options: [
          { value: 'auto', label: 'auto (0.x → 1.0 / 1.0 → 0.x 自動反転・既定)' },
          { value: '1.0', label: '1.0 (VRM 1.0 へ変換)' },
          { value: '0.x', label: '0.x (VRM 0.x へ変換)' },
        ],
      },
    ],
  },
];

export const STAGE_DEF_MAP = new Map(STAGE_DEFINITIONS.map((d) => [d.id, d]));

function escapeAttr(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

/**
 * Render parameter controls for a given stage definition into a container element.
 */
export function renderStageParamsForm(containerEl, stageId, idPrefix = 'sp') {
  const def = STAGE_DEF_MAP.get(stageId);
  if (!containerEl) return;
  if (!def || !def.params || def.params.length === 0) {
    containerEl.innerHTML = '';
    return;
  }

  const blocks = def.params.map((p) => {
    const fieldId = `${idPrefix}-${stageId}-${p.key}`;
    if (p.type === 'note') {
      return `<div class="param-note">${escapeAttr(p.label)}</div>`;
    }
    if (p.type === 'checkbox') {
      return `
        <label class="param-check" for="${fieldId}">
          <input id="${fieldId}" type="checkbox" data-param-key="${p.key}" data-param-type="checkbox" ${p.defaultValue ? 'checked' : ''} />
          <span>${escapeAttr(p.label)}</span>
        </label>
      `;
    }
    if (p.type === 'select') {
      const opts = (p.options || [])
        .map(
          (o) =>
            `<option value="${escapeAttr(o.value)}" ${o.value === p.defaultValue ? 'selected' : ''}>${escapeAttr(o.label)}</option>`
        )
        .join('');
      return `
        <div class="param-field">
          <label for="${fieldId}">${escapeAttr(p.label)}</label>
          <select id="${fieldId}" data-param-key="${p.key}" data-param-type="select">${opts}</select>
        </div>
      `;
    }
    if (p.type === 'number') {
      return `
        <div class="param-field">
          <label for="${fieldId}">${escapeAttr(p.label)}</label>
          <input id="${fieldId}" type="number" data-param-key="${p.key}" data-param-type="${p.integer ? 'int' : 'float'}"
            value="${escapeAttr(p.defaultValue)}"
            ${p.min !== undefined ? `min="${p.min}"` : ''}
            ${p.max !== undefined ? `max="${p.max}"` : ''}
            ${p.step !== undefined ? `step="${p.step}"` : ''} />
        </div>
      `;
    }
    if (p.type === 'optional-int') {
      return `
        <div class="param-field">
          <label for="${fieldId}">${escapeAttr(p.label)}</label>
          <input id="${fieldId}" type="number" data-param-key="${p.key}" data-param-type="optional-int"
            value="${escapeAttr(p.defaultValue)}"
            ${p.min !== undefined ? `min="${p.min}"` : ''}
            step="1"
            placeholder="${escapeAttr(p.placeholder || '')}" />
        </div>
      `;
    }
    if (p.type === 'csv-optional') {
      return `
        <div class="param-field">
          <label for="${fieldId}">${escapeAttr(p.label)}</label>
          <input id="${fieldId}" type="text" data-param-key="${p.key}" data-param-type="csv-optional"
            value="${escapeAttr(p.defaultValue)}"
            placeholder="${escapeAttr(p.placeholder || '')}" />
        </div>
      `;
    }
    if (p.type === 'multicheck' || p.type === 'multicheck-optional') {
      const defaults = new Set(p.defaultValue || []);
      const checks = (p.options || [])
        .map(
          (o) => `
            <label class="param-chip">
              <input type="checkbox" data-param-key="${p.key}" data-param-type="${p.type}" value="${escapeAttr(o.value)}" ${defaults.has(o.value) ? 'checked' : ''} />
              <span>${escapeAttr(o.label)}</span>
            </label>
          `
        )
        .join('');
      return `
        <div class="param-field param-field-wide">
          <span class="param-group-label">${escapeAttr(p.label)}</span>
          <div class="param-chip-grid">${checks}</div>
        </div>
      `;
    }
    return '';
  });

  containerEl.innerHTML = `<div class="param-grid">${blocks.join('')}</div>`;
}

/**
 * Collect validated stage options object from a rendered parameter form container.
 */
export function collectStageOptions(containerEl, stageId) {
  const def = STAGE_DEF_MAP.get(stageId);
  if (!def || !containerEl) return {};

  const opts = {};
  if (stageId === 'convert') {
    opts.target_shader = 'MToon';
  }

  for (const p of def.params || []) {
    if (p.type === 'note') continue;

    if (p.type === 'multicheck' || p.type === 'multicheck-optional') {
      const inputs = Array.from(
        containerEl.querySelectorAll(`input[data-param-key="${p.key}"]`)
      );
      const checked = inputs.filter((el) => el.checked).map((el) => el.value);
      if (p.type === 'multicheck') {
        if (checked.length === 0) {
          throw new Error(`${p.label}: 1 つ以上選択してください。`);
        }
        opts[p.key] = checked;
      } else if (checked.length > 0) {
        opts[p.key] = checked;
      }
      continue;
    }

    const el = containerEl.querySelector(`[data-param-key="${p.key}"]`);
    if (!el) continue;

    if (p.type === 'checkbox') {
      opts[p.key] = Boolean(el.checked);
    } else if (p.type === 'select') {
      opts[p.key] = el.value;
    } else if (p.type === 'number') {
      const raw = el.value.trim();
      const num = p.integer ? parseInt(raw, 10) : parseFloat(raw);
      if (!Number.isFinite(num)) {
        throw new Error(`${p.label}: 数値が不正です (${raw})`);
      }
      opts[p.key] = num;
    } else if (p.type === 'optional-int') {
      const raw = el.value.trim();
      if (raw !== '') {
        const num = parseInt(raw, 10);
        if (!Number.isFinite(num) || num < 0) {
          throw new Error(`${p.label}: 0 以上の整数を指定してください (${raw})`);
        }
        opts[p.key] = num;
      }
    } else if (p.type === 'csv-optional') {
      const raw = el.value.trim();
      if (raw !== '') {
        const items = raw
          .split(',')
          .map((s) => s.trim())
          .filter(Boolean);
        if (items.length > 0) {
          opts[p.key] = items;
        }
      }
    }
  }

  if (
    (stageId === 'expressions' || stageId === 'expressions-v0') &&
    opts.proposal_threshold !== undefined &&
    opts.confidence_threshold !== undefined &&
    opts.proposal_threshold > opts.confidence_threshold
  ) {
    throw new Error(
      `候補提案しきい値 (${opts.proposal_threshold}) は自動適用しきい値 (${opts.confidence_threshold}) 以下にしてください。`
    );
  }

  return opts;
}

/**
 * Format an informational CLI-equivalent command preview string.
 */
export function formatCliPreview(stageId, options = {}, inputName = 'model.vrm') {
  const opts = options || {};
  switch (stageId) {
    case 'lint':
      return `himorogi lint "${inputName}" --format both${opts.fail_on_error ? ' --fail-on-error' : ''}`;
    case 'verify':
      return `himorogi verify "${inputName}" --format both${opts.fail_on_issue === false ? ' --no-fail-on-issue' : ''}`;
    case 'convert': {
      const ruleFile = `rules/${String(opts.source_shader || 'lilToon').toLowerCase()}_to_mtoon.json`;
      return `himorogi convert "${inputName}" -o output.vrm --rules ${ruleFile}`;
    }
    case 'batch':
      return `himorogi batch <input_dir> -o <output_dir> --recursive`;
    case 'twist': {
      const chains = (opts.chains || ['forearm']).join(' ');
      const si = opts.skin_index !== undefined && opts.skin_index !== null ? ` --skin-index ${opts.skin_index}` : '';
      const nc = opts.emit_constraints === false ? ' --no-constraints' : '';
      return `himorogi twist "${inputName}" -o output.vrm --chains ${chains} --twist-count ${opts.twist_count ?? 2} --interpolation ${opts.interpolation || 'smoothstep'}${si}${nc}`;
    }
    case 'expressions':
      return `himorogi expressions "${inputName}" -o output.vrm --threshold ${opts.confidence_threshold ?? 0.7} --proposal-threshold ${opts.proposal_threshold ?? 0.4}`;
    case 'expressions-v0':
      return `himorogi expressions-v0 "${inputName}" -o output.vrm --threshold ${opts.confidence_threshold ?? 0.7} --proposal-threshold ${opts.proposal_threshold ?? 0.4}`;
    case 'expression-fill':
      return `himorogi expression-fill "${inputName}" -o output.vrm`;
    case 'mtoon':
      return `himorogi mtoon "${inputName}" -o output.vrm --shade-darken ${opts.shade_darken_factor ?? 0.7} --shading-shift ${opts.shading_shift_factor ?? 0} --shading-toony ${opts.shading_toony_factor ?? 0.9} --outline-mode ${opts.outline_width_mode || 'none'}`;
    case 'annotate':
      return `himorogi annotate "${inputName}" -o output.vrm${opts.generate_first_person === false ? ' --no-first-person' : ''}${opts.generate_colliders === false ? ' --no-colliders' : ''}`;
    case 'springbone': {
      const cats = Array.isArray(opts.categories) && opts.categories.length > 0 ? ` --categories ${opts.categories.join(',')}` : '';
      const nl = opts.link_existing_collider_groups === false ? ' --no-link-colliders' : '';
      return `himorogi springbone "${inputName}" -o output.vrm${cats}${nl}`;
    }
    case 'skirt-collider':
      return `himorogi skirt-collider "${inputName}" -o output.vrm`;
    case 'version':
      return `himorogi version "${inputName}" -o output.vrm --to ${opts.target_version || 'auto'}`;
    default:
      return `himorogi ${stageId} "${inputName}"`;
  }
}