# j-drive-dedup スキルの移植（検出エンジン・提案形式）

`C:\Users\shiro\.orca\bots\orca\skills\j-drive-dedup\`（Read-only の重複調査ツール）の
検出エンジンと提案形式を backupkit に移植した記録です。移植元は読み取りのみで、
一切変更していません。移植先は `backupkit/jdrive.py` / `backupkit/scoring.py` と
`backupctl dedup propose` です。

削除はスキルから移植していません。移植元の `90-delete-approved.ps1` に相当する
処理は `backupkit/delete.py` として別途実装しました（承認ファイル + 実行直前の
再ハッシュ + 削除ログ。`docs/dedup-safety.md`）。

---

## 1. 移植したロジック

| 移植元 | 移植先 | 内容 |
| --- | --- | --- |
| `JGroup.cs` `GroupFiles` | `group_files_two_pass()` | `(小文字名, サイズ)` の**2 パス**グループ化（1 パス目で件数、2 パス目で min-copies 以上のものだけ収集） |
| `JGroup.cs` `GroupDirs` | `scan_dirs()` + `group_dirs()` | フォルダを `(小文字名, 累計サイズ)` で束ねる。累計サイズ・累計項目数は後行順走査で算出 |
| `40-proposals.ps1` `Get-Score` | `scoring.keeper_score()` | 「残す 1 本」の重み（下表） |
| `40-proposals.ps1` 安全検査 | `validate_keep_delete()` | 1 グループ **KEEP ちょうど 1 本**、KEEP が候補に混入したら全体中止 |
| `40-proposals.ps1` 出力 | `write_outputs()` | `keep_delete_proposals.csv` / `proposals.md`、`file_groups.tsv` / `dir_groups.tsv`（G/M 形式） |
| `30-report.ps1` のサマリ | `_render_report_md()` | 走査件数・グループ数・余分容量・区分別・上位グループ・実行ガード |
| `50-spotcheck.ps1` の考え方 | `verify_proposals()` | 候補と KEEP のフルハッシュ照合（`--verify`）。一致したものだけ `SAFE_TO_DELETE` |
| `JScan.cs` の走査方針 | `dedup.scan_tree()`（既存） | 再帰列挙、ジャンクション不追跡、`$RECYCLE.BIN` / `System Volume Information` を除外 |

### 「残す 1 本」スコア（小さいほど KEEP に有利）

| 条件 | 加点 |
| --- | --- |
| `\$RECYCLE.BIN\` | +200 |
| ルート直下の日付スナップショット `X:\YYYYMMDD_HHMMSS_*` | +100 |
| `\Cache\` | +90 |
| `\Cam_Backup\` | +80 |
| `\Camera_BU\` | +75 |
| `\MediaFiles\` | +70 |
| パスの深さ | +0.1 × セグメント数 |

同スコアの場合は **更新日時が古い方** → 短いパス → 辞書順で決定的に選ぶ。
ゼロ埋め末尾（`zero_filled_tail`）のコピーは `dedup scan` では keeper にしない
（`scoring.keeper_sort_key` に +1000 のペナルティ）。`dedup propose` は
メタデータのみの提案なので、この判定は `--verify` と `dedup scan` に委ねる。

---

## 2. 出力形式（移植元と合わせた部分）

`file_groups.tsv` / `dir_groups.tsv` は移植元と同じ G/M 形式:

```text
G<TAB>小文字名<TAB>代表名<TAB>サイズ<TAB>件数
M<TAB>パス<TAB>サイズ<TAB>更新日時        … ファイル
M<TAB>パス<TAB>累計サイズ<TAB>項目数<TAB>更新日時 … フォルダ
```

`keep_delete_proposals.csv`（UTF-8 BOM、Excel 用）:

```text
GroupId,Name,SizeBytes,Copies,DupBytes,Action,TopRoot,Path,LastWrite,KeeperPath,Verified
1,CLIP.MP4,1000,2,1000,KEEP,...            ,...\bmpcc\2024\CLIP.MP4,2026-12-07 11:03:05,...\bmpcc\2024\CLIP.MP4,false
1,CLIP.MP4,1000,2,1000,SAFE_TO_DELETE,...  ,...\Cam_Backup\CLIP.MP4,2026-12-07 11:03:05,...\bmpcc\2024\CLIP.MP4,true
```

`Action` は `KEEP` / `DELETE_CANDIDATE`（未検証）/ `SAFE_TO_DELETE`（フルハッシュ一致）/
`KEEP_HASH_MISMATCH`（内容不一致）/ `KEEP_ERROR`（読取失敗）。
`--verify` なしでは `DELETE_CANDIDATE` のままで、削除根拠にならない。

`proposals.md` には「実行はしていません」「同名＋同サイズの判定であり内容一致は
未確認」「承認の書式」を必ず含める。

`verification.csv` は `--verify` 時のみ。候補パス・KEEP パス・両ハッシュ・判定・理由。

---

## 3. 移植元との意図的な違い

| 項目 | 移植元 | backupkit |
| --- | --- | --- |
| 削除スクリプト | `90-delete-approved.ps1` がある | 無い（削除は `dedup delete` が承認ゲート付きで実装） |
| 出力先 | 既定 `%TEMP%\jdrive-dedup` | `--out` を明示した時だけ書く。C:/S: と走査対象の中は拒否 |
| KEEP の同スコア | 更新日時が古い方 | 古い方 → 短いパス → 辞書順（決定的） |
| 検証 | `50-spotcheck` は部分ハッシュ | `--verify` は**フル**ハッシュ、`dedup scan` はサンプル→フル 2 段 |
| 対象外 | ルート直下のシステム領域 | 加えて C:/S: を常時拒否、ジャンクション不追跡、システムファイル除外 |
| 状態 | ファイル出力のみ | 常駐用の事前記録・変更履歴（`inventory` / `history`）と連携可能 |

---

## 4. CLI

```powershell
# 提案のみ（メタデータ判定・内容未確認）
python -m backupkit dedup propose --root "J:\0802-0807" --dry-run --out "$env:TEMP\dedup-proposals"

# フルハッシュ検証まで（読み取りのみ。削除はしない）
python -m backupkit dedup propose --root "J:\0802-0807" --dry-run --verify --json

# フォルダ単位の重複を除く / キャッシュを除く
python -m backupkit dedup propose --root "J:\" --dry-run --no-dirs --exclude-cache --verify
```

終了コード: `0` 候補なし / `2` 候補あり / `1` エラー。
`--dry-run` なしはエラー（削除の実行は未実装）。

### JSON（`schema: backupkit.jdrive-proposals/v1`）

`summary`（file_groups / keep / delete_candidates / dup_bytes / by_root /
safe_to_delete / hash_mismatch / hash_error）、`groups`、`proposals`、
`dir_groups`、`verification`、`by_kind`、`safety`、`warnings` を返す。
`safety.delete_implemented=true`（削除は `dedup delete` に分離）、`delete_enabled=false`、
`write_operations=[]` を必ず含む。

---

## 5. テスト（TEMP のみ）

`tests/test_jdrive.py` の 12 件で確認:

- 2 パスグループ化と KEEP 1 本の検査、KEEP 混入時の中止
- スコア重み（+200 / +100 / +90 / +80 / +75 / +70 / 深さ）
- フォルダの累計サイズ一致（同一サイズのみグループ化）
- `--verify` が一致だけ `SAFE_TO_DELETE`、中央相違を `KEEP_HASH_MISMATCH` にすること
- CSV / TSV / proposals.md / report.md / verification.csv の形式
- 出力先ガード（走査対象の中・C: を拒否）
- CLI の `--dry-run` 必須・終了コード・`--out` なしでは書かないこと
- モジュールに削除・移動・subprocess が無いこと（静的検査）

J:\ への実走査は行っていません（別作業が稼働中のため）。
