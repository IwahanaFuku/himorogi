# web-viewer/ — Himorogi Web ビューワーのソース置き場

ここが Web ビューワーの正本です。ここを更新して main へ push すると、
GitHub Actions（`.github/workflows/deploy-viewer.yml`）が `docs/` へ同期し、
GitHub Pages（https://iwahanafuku.github.io/himorogi/）へ自動でデプロイされます。

- `docs/` は配信専用です。直接編集しないでください（次回同期で上書きされます）。
- 初期中身は 2026-12-14 公開の試作ビューワーです。本実装（web-viewer-full）が
  検証を通ったら、ここへ差し替えます。
