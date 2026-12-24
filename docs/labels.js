/**
 * Plain-language names for presets, stages and common labels shown in the UI.
 * The ids stay the ones used by the converter core.
 */

const PRESET_LABELS = {
  default: ['標準', '揺れもの、ねじり用の骨、スカートの当たり判定を足します。'],
  'vrm1-rig-verified': ['標準と検証', '標準の内容に、参照の検証を加えます。'],
  'full-vrm1': ['すべて', '標準の内容に加えて、材質と表情も VRM 1.0 用に整えます。'],
  'vrm1-materials-and-expressions': ['材質と表情だけ', '材質と表情を VRM 1.0 用に整えます。骨と揺れものは変えません。'],
  'vrm0-to-vrm1-full': ['VRM 0.x を 1.0 に', 'VRM 0.x のモデルを 1.0 にして、材質、表情、揺れものも整えます。'],
  'vrm0-expressions': ['VRM 0.x の表情だけ', 'VRM 0.x のまま、表情の割り当てを補います。'],
  'qa-readonly': ['診断だけ', 'モデルは変えずに、問題がないかだけを調べます。'],
};

const STAGE_LABELS = {
  lint: '品質の診断',
  verify: '参照の検証',
  convert: 'シェーダーの変換',
  batch: 'まとめて変換',
  twist: 'ねじり用の骨',
  expressions: '表情の割り当て',
  'expressions-v0': '表情の割り当て（VRM 0.x）',
  'expression-fill': '足りない表情の補完',
  mtoon: '材質（MToon）',
  annotate: '一人称の表示と体の当たり判定',
  springbone: '揺れもの',
  'skirt-collider': 'スカートの当たり判定',
  version: 'VRM のバージョン変換',
};

export function presetLabel(name) {
  return PRESET_LABELS[name]?.[0] || name;
}

export function presetDescription(name, fallback = '') {
  return PRESET_LABELS[name]?.[1] || fallback;
}

export function stageLabel(stage) {
  return STAGE_LABELS[stage] || stage;
}

/** Drop a trailing parenthesised technical name: "喜び (happy)" -> "喜び". */
export function plainLabel(label) {
  return String(label || '').replace(/\s*[（(][^（()）]*[)）]\s*$/, '');
}

/** The core says "ok"; stages run one at a time by the worker say "succeeded". */
export function isSuccess(status) {
  return ['ok', 'success', 'succeeded'].includes(String(status || '').toLowerCase());
}

export function secondsText(ms) {
  const s = Number(ms || 0) / 1000;
  return s < 10 ? `${s.toFixed(1)} 秒` : `${Math.round(s)} 秒`;
}

/** Diagnosis items: plain name, and what a finding means. {n} is the measured count. */
const CHECK_TEXT = {
  'structure.polygon_count': ['ポリゴン数', '三角形が {n} 枚あります。多いほど動作が重くなります。'],
  'structure.mesh_count': ['メッシュの数', '{n} 個に分かれています。まとめると軽くなります。'],
  'structure.material_count': ['材質の数', '{n} 個あります。減らすと軽くなります。'],
  'structure.bone_count': ['骨の数', '{n} 本あります。多いほど動作が重くなります。'],
  'structure.max_bone_influences': ['1 頂点に効く骨の数', '1 つの頂点を動かす骨が多すぎます。アプリによっては形が崩れます。'],
  'expressions.required_presets': ['基本の表情', '足りない表情があります。その表情は動きません。'],
  'expressions.unused_morphs': ['使われていない変形', '{n} 個の変形データが使われていません。消すとファイルが小さくなります。'],
  'expressions.unassigned_morphs': ['表情に割り当てていない変形', '{n} 個あります。表情として使いたいものがないか確かめてください。'],
  'spring_bone.presence': ['揺れもの', '揺れものが設定されていません。髪や服は揺れません。'],
  'spring_bone.colliders': ['揺れものの当たり判定', '当たり判定が足りません。髪や服が体に入り込むことがあります。'],
  'spring_bone.joint_count': ['揺れる骨の数', '{n} 本あります。多いほど動作が重くなります。'],
  'textures.non_power_of_two': ['テクスチャの縦横', '2 の累乗ではない大きさの画像があります。圧縮できない環境があります。'],
  'textures.oversized': ['大きいテクスチャ', '大きすぎる画像があります。小さくすると軽くなります。'],
  'textures.format_skew': ['テクスチャの形式', '画像の形式が片寄っています。写真のような画像は JPEG にすると小さくなります。'],
  'meta.required_fields': ['作者や名前の情報', '必要な情報が入っていません。'],
  'meta.license_url': ['利用条件の URL', '利用条件の URL が入っていません。'],
  'meta.restrictive_settings': ['利用条件の制限', '使い方を制限する設定があります。公開や配布の前に確かめてください。'],
  'other.twist_bones': ['ねじり用の骨', 'ねじり用の骨がありません。腕をひねると細くつぶれます。'],
  'other.first_person': ['一人称の表示', '一人称で隠す部分が決まっていません。VR で自分の顔や髪が見えることがあります。'],
  'other.unused_nodes': ['使われていない骨や部品', '{n} 個あります。消しても見た目は変わりません。'],
  'other.unused_materials': ['使われていない材質', '{n} 個あります。消しても見た目は変わりません。'],
};

export function checkTitle(chk) {
  return CHECK_TEXT[chk.id]?.[0] || chk.title || chk.name || chk.id || '';
}

/** Plain sentence for a diagnosis finding; null when the item has no plain wording. */
export function checkFinding(chk) {
  const text = CHECK_TEXT[chk.id]?.[1];
  if (!text) return null;
  if (!text.includes('{n}')) return text;
  const count = String(chk.message || '').match(/\d[\d,]*/)?.[0];
  return count ? text.replace('{n}', count) : null;
}
