# three-mmd（SDEF 修正版）の同梱物

- 元: https://github.com/IwahanaFuku/three-mmd-loader のコミット `305c918`
  （`@takahirox/three-mmd` 0.1.4 に、SDEF の骨の行列の渡し方だけを直したもの。詳しくは同コミットの FORK-NOTES.md）
- 追加の直し: `sdef-local-space.patch`（`skinning/MMDSdef.js` だけが変わる）。
  元のままだと、親に拡大縮小があるとき SDEF の頂点が飛び散る。ビューワーは MMD の単位をメートルにするため
  モデルの親を 0.08 倍にしているので、この直しが必ず要る。フォーク側に入ったら、このパッチは消す
- 中身: 上のコミットに `git apply` でパッチを当て、`npm ci`、`npm run build` をして出来た `dist/` のうち、
  `index.js` からたどれる `.js` だけ
- 入れていないもの: 型定義、調査用の `MMDSdefDebug.js`、Bullet（`vendor/bullet`）、別スレッド用の `MMDPhysicsWorker.js`。
  このため、物理の `workerPhysics` は使えない（ビューワーは使っていない。Ammo.js は mmd-viewer.js が別に読む）
- ライセンス: MIT（`LICENSE`、`THIRD_PARTY_NOTICES.md`）。後者には、ここに入れていないものの表記も元のまま残している

フォルダ名は「コミット-手元の直しの番号」。更新するときは新しい名前のフォルダを作り、`index.html` と
`preview/index.html` の import map と版の表示を書き換えてから、古いフォルダを消す。
読み込みと動き（IK・物理）は必ず同じフォルダのものを使う。
