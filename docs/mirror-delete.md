# 承認付き削除（`mirror plan` / `mirror apply` / `mirror restore-plan`）

`mirror index` が「D 側と G 側のフル SHA-256 が一致した」と証明したファイルだけを、
**承認 CSV に明示列挙されたものに限って**削除する第 2 フェーズです。
実装は `backupkit/mirror_apply.py` に分離し、読み取り専用の `mirror.py` には
削除系の呼び出しを置いていません（テストで固定）。

## 流れ

```
mirror index  →  mirror plan  →  （承認）  →  mirror apply --apply  →  mirror restore-plan
```

1. `mirror plan` は `status=equal` の行から承認 CSV（`approval.csv`）と
   `plan.md` / `plan.json` を作る。何も削除しない
2. オーケストレーターが計画を確認して承認する
3. `mirror apply --approval <approval.csv>` は既定でドライラン。
   `--apply` を付けたときだけ、1 ファイルずつ再検証して `os.remove` する
4. `mirror restore-plan` は削除ログから復元一覧と robocopy 例を作る

## mirror plan

```
mirror plan --db <sqlite> --out <dir> [--top <name>] [--limit-files N] [--limit-bytes N]
```

- 出力: `approval.csv`（`path,size,sha256_d,sha256_g,dst_path`）/ `plan.md` / `plan.json`
- `--top` は D 直下のフォルダ名で絞る（直下ファイルは `(root)`）
- `--limit-files` / `--limit-bytes` は計画の上限。大きい順に載せる
- 出力先が `src` / `dst` の中、または C: / S: の場合は拒否

## mirror apply

```
mirror apply --db <sqlite> --approval <csv> [--apply] [--max-files N] [--max-bytes N]
             [--prune-empty] [--log <jsonl>] [--rehash-dst]
```

- `--approval` は必須。**CSV に無いパスは絶対に削除しない**
- `--apply` が無ければドライラン（件数・容量だけ。ファイルは開かない）
- 削除直前の再検証（1 つでも崩れたら skip して残す）:
  1. 通常ファイルで、再解析ポイントでない
  2. size が DB と一致
  3. mtime が DB と一致（±2 秒）
  4. D 側 SHA-256 を再計算して DB の値と一致
  5. G 側が存在し size が一致（`--rehash-dst` で G 側も SHA-256 再計算）
- DB に無いパス / `status` が `equal` でないパス / `src` の外を指すパス /
  `..` で外へ出るパスは削除しない
- `--max-files`（既定 5,000）/ `--max-bytes`（既定 100 GiB）は
  **承認順の先頭から数えて上限に達したら停止**します。残りは次回の実行に回します
- `--prune-empty`: 削除後に空ディレクトリを下から消す。
  **D の直下第 1 階層（プロジェクト名フォルダ）は残す**
- `--log`: JSONL を追記。1 ファイル 1 行
  `{"ts","src","dst","size","sha256","result":"deleted"/"skipped","reason"}`
- 最後に `<log>.summary.md` を書き、削除件数・バイト・skip 理由別・D: の空き容量を出す
- 終了コード: `0` 削除なし/全成功、`2` ドライランで削除予定あり、`1` skip/失敗あり

## mirror restore-plan

```
mirror restore-plan --db <sqlite> --log <jsonl> --out <dir | .md | .csv>
```

- ログの `result=deleted` だけを列挙し、G 側の同一コピーのパス・サイズ・SHA-256 を出す
- フォルダ単位の robocopy 復元コマンド例（20 ファイルずつ）を添える
- `.csv` を指定した場合は 1 行ごとに `restore_command` 列を持つ

## 安全設計

- 削除は `os.remove` のみ。ゴミ箱・移動・改名は使わない（D: の空きを増やすため）
- G: / J: へは読み取り以外しない。ログ・サマリは `src` / `dst` の外側にだけ書く
- Ctrl+C などで中断しても、flush 済みの JSONL 行はそのまま残る
- 実データに対する `--apply` は、承認後にオーケストレーターが実行する
- テスト（`tests/test_mirror_apply.py`）は TEMP 配下だけで、実データを削除しない

## テスト

- equal のみ削除され、missing / hash_diff / size_diff / error は削除されない
- 承認 CSV に無いファイルは削除されない
- 内容変更（mtime 維持）→ `hash_changed` で skip
- mtime 変更 → `mtime_changed` で skip
- `--apply` 無しでは 1 件も消えない
- `--max-files` / `--max-bytes` で先頭から打ち切られる
- JSONL の行数・result・必須キー
- `--prune-empty` で空ディレクトリは消え、第 1 階層は残る
- restore-plan が削除済み全件を列挙し、robocopy 例を出す
- G 側欠落 → `dst_missing`、`--rehash-dst` の有無で G 側変更を検出
- 対象外パスは `outside_src`、ログ先が対象内なら拒否
