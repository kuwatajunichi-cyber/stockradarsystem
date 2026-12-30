# 日次レポート XLSX の生成

日次ジョブの `publish` 段が、確定した日次入力から XLSX を作る。単独の workflow はない。

- 実装: `src/stockradar/pipeline/render.py` の `render_xlsx(csv, day)`
- 設定: `config/render_sheet.yaml`
- テンプレート: `template_path` で指定する `config/templates/` の XLSX
- 契約: [adr006_pipeline.md](contracts/adr006_pipeline.md) 第 5 節

## テンプレート

- ブック全体の名前定義 `headerAnchor` で、見出し行の左端のセルを指す。複数シートを指せる。
- 見出しは CSV の列名と一致させる。右へたどって最初の空セルまでを列とみなす。
- データは見出しの次の行から書く。テンプレートに残った値は消える。
- 行が足りないときは書式と条件付き書式を延ばす。

## 設定

| 項目 | 内容 |
|---|---|
| `template_path` | テンプレートのパス |
| `sort_column`、`sort_ascending` | 並び順。欠損は末尾 |
| `sheet_protection` | 誤操作防止のシート保護。パスワードは使わない |
| `link_label_map` | URL 列に表示するラベル |
| `hyperlink_source_map` | 表示列に埋め込む URL 列 |

リンクにするのは `config/link_policy.json` を通る URL だけ。

## 確認

```bash
uv run python scripts/stockradar.py preflight daily.yml
uv run pytest tests/adr006/test_pipeline_render.py
```

実データで試すには `--mode replay` で日次を実行し、`run_artifact` の `xlsx` を取り出す（[運用手順](operations/adr006_runbook.md)）。
