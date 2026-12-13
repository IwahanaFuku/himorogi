# Himorogi — VRM Converter

Himorogi is a high-quality VRM converter. It converts VRChat avatars and
PMX/MMD models to VRM, and upgrades existing VRM files — shader conversion
(lilToon to MToon), automatic twist bones, expression preset mapping,
SpringBone setup, and quality lint — with a Unity-free CLI core plus a
Unity editor extension.

Himorogi（神籬）は、VRChat アバターや PMX/MMD モデルを VRM へ変換し、
既存の VRM を高品質化するコンバーターです。コアは Unity 不要の CLI、
Unity 上のアバターには Unity エディタ拡張から扱えます。

## 何ができるか

### VRChat アバター → VRM（Unity エディタ拡張／CLI コア）

- シェーダーを VRM 標準の MToon へ変換します。対応は lilToon から、
  Poiyomi・UTS2・Toon Standard へ広げる予定です
- パラメーターの対応付けは「読める JSON の対応表」で持ちます。
  表は利用者が自分で足したり直したりできます
- **対応付けできなかったパラメーターは、黙って捨てずに全てレポートします。**
  何が落ちて、何がどう変わったかが変換のたびに分かります

### PMX/MMD → VRM（CLI コア）

- PMX モデルを VRM へ変換します
- 変換の前に、モデルの利用規約を確認します（**規約ゲート**）。
  同梱 readme やモデルへの埋め込みで規約の出所が確認できないモデルは
  変換しません。作者の意図を守るための仕様です
- 規約の言い回しと判定の辞書は OSS として公開し、特殊なケースは
  Issue／PR で育てる形にします

### VRM → VRM の高品質化（CLI コア）

- **twist ボーンの自動生成**：twist ボーンの無い VRM に、関節の捻りに
  沿う補助ボーンを合成し、ウェイトを再配分します。合成モデルでの
  実測では、180° の捻りでの断面保持率が 1% 未満（キャンディラッパー状の
  潰れ）から、半径 約86.6%／面積 約75.0% まで回復しました
- **表情プリセットの自動対応付け**：モーフ名から VRM の表情プリセットへ
  対応付けます。確信の持てないものは勝手に決めず「提案」に留めます
- **MToon 化**：glTF 標準マテリアル等を MToon へ寄せます。
  落ちる情報は差分レポートに明示します
- **揺れものの自動付与**：SpringBone のコライダ生成と firstPerson 注釈の
  自動付与。閾値の近くのものは「要確認」として出します
- **品質診断（lint）**：表情の未割当、揺れものの既定値、meta の空欄など、
  「素の VRM」のままになっている箇所を洗い出します（診断のみ）
- **版変換**：VRM 0.x ⇔ 1.0 の相互変換（Unity 不要で往復できます）
- **一括処理とドライラン**：複数ファイルの一括変換と、適用前に
  差分レポートで内容を確認できるドライラン

## 設計の原則

- **黙って落とさない**：変換で対応できなかった項目・落ちた情報は、
  必ずレポートに出します
- **入力を壊さない**：変換は入力データを書き換えず、結果は別に出力します
- **規則は読める形で持つ**：シェーダー対応表のような規則は JSON の
  データとして持ち、コードと分離します

## 構成

- **CLI コア**（Python、標準ライブラリのみ）：glTF／VRM の JSON レベルで
  完結する変換群。Unity が無くても動きます
- **Unity エディタ拡張**：Unity 上の VRChat アバターの読み取り・変換の
  適用・プレビューと、UniVRM 経由の往復確認を担当します

## 状態

開発中です。CLI コアの変換規則エンジン・ドライラン・一括処理・twist
ボーン自動生成は実装とテストが進んでいます（テスト 157 件）。
Unity エディタ拡張と PMX 対応はこれからです。

## License

MIT
