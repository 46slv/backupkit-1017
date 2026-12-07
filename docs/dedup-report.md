# backupkit 重複検出の実装報告（dedup / 削除なし）

> この報告書は **1.1.0 時点**の記録です。1.2.0 で追加した j-drive-dedup 移植
> （`dedup propose`）、メタデータ振り分け（`sort plan`）、常駐インベントリと
> 変更履歴（`inventory` / `history`）、1.3.0 で追加した承認ゲート付き直接削除
> （`dedup delete`）は README §15〜17 と `docs/jdrive-port.md` /
> `docs/metadata-sort.md` / `docs/resident-inventory.md` / `docs/dedup-safety.md`
> を参照してください。

- 作業: backupkit に重複ファイルの自動検出（同名＋同サイズ → フルハッシュ → 1 本残しの
  削除候補提示）を追加し、デスクトップ UI に一覧表示を追加。**削除は実装しない**
- リポジトリ: `D:\Documents\Python tools\backupkit`（main）
- 実装コミット: `87e6447` `dedup: 重複検出（同名+同サイズ -> SHA-256 -> 1本残し）と表示のみUIを追加`
- バージョン: 1.0.0 → **1.1.0**
- 報告書（本ファイル）を含むコミットは `git log -1 --oneline` を参照

---

## 1. 変更ファイル一覧（各 1 行）

| ファイル | 変更 | 説明 |
| --- | --- | --- |
| `backupkit/dedup.py` | 新規 | 検出パイプライン本体（メタデータ束ね → サンプル高速判定 → フル SHA-256 → keeper/candidates、分類・ゼロ埋め検出・安全メタ情報）。読み取り専用 |
| `backupkit/cli.py` | 変更 | `backupctl dedup scan --root ... --dry-run [--json]` を追加。`--dry-run` なしはエラー、終了コード 0/2/1、人間向け表示と JSON 出力 |
| `backupkit/service.py` | 変更 | `service.dedup_scan()` を追加（CLI と UI の共通入口。実行系の対になる関数は意図的に無し） |
| `backupkit/desktop_ui.py` | 変更 | 「重複検出」タブ（グループ一覧＋メンバー一覧＋要確認警告、削除ボタンなし）、表示用ヘルパー、`Ctrl+Shift+D`、メニュー項目 |
| `backupkit/__init__.py` | 変更 | `__version__ = "1.1.0"` |
| `pyproject.toml` | 変更 | version 1.1.0 |
| `README.md` | 変更 | `dedup` の使い方・終了コード・JSON キー・重複パターン整理・安全設計の要点・構成・残課題を追記 |
| `docs/dedup-safety.md` | 新規 | 自動削除の安全設計書（必須条件・方式・実行モード・復元手順・監査・追加テスト・所有者判断待ち） |
| `docs/jscan-findings.md` | 新規 | `E:\CodexCache\Temp\jscan\` の読み取り整理（数値・7 パターン・ゼロ埋め 4 例） |
| `tests/test_dedup.py` | 新規 | 検出ロジック・CLI・「削除経路が無い」ことのテスト 17 件（TEMP 上） |
| `tests/test_desktop_ui.py` | 変更 | 重複検出タブの行変換テスト 4 件を追加（削除 UI が無いことの検査を含む） |

既存の `fingerprint.py` / `manifest.py` / `planner.py` / `config.py` / `drives.py` /
`ui.py` / `web/*` は**未変更**。plan/run/scan の判定ロジックは維持しています。

---

## 2. 検出 CLI

### `backupctl dedup --help`

```text
usage: backupctl dedup [-h] {scan} ...

重複ファイルの検出のみを行います。削除・移動・リネームは実装していません。 scan は --dry-run
が必須で、対象フォルダを読み取り専用で開きます。 C: と S: は常に対象外です。

positional arguments:
  {scan}
    scan      同名+同サイズで束ね、SHA-256 で照合し、1 本残しの候補を表示
```

### `backupctl dedup scan --help`

```text
usage: backupctl dedup scan [-h] [--config PATH] [--json] --root PATH
                            [--dry-run] [--min-size BYTES] [--include-zero]
                            [--exclude-cache] [--no-full-hash]
                            [--algorithm {sha256,sha1,md5,blake2b}]
                            [--sample-bytes BYTES] [--max-groups N]
                            [--max-files N]

  --root PATH           走査対象フォルダ（複数可。C:/S: は拒否）
  --dry-run             必須。検出のみ行い、対象へは書き込まない
  --min-size BYTES      対象にする最小サイズ（既定 0）
  --include-zero        0 バイトファイルも対象にする（既定は除外）
  --exclude-cache       Cache / Proxy / Gallery などのキャッシュ系フォルダを走査しない
  --no-full-hash        メタデータのみの下見（内容を読まない）。削除判断には使えません
  --algorithm {sha256,sha1,md5,blake2b}
  --sample-bytes BYTES  高速判定で各端から読むバイト数（既定 65536）
  --max-groups N        解析するグループ数の上限
  --max-files N         走査するファイル数の上限

終了コード:
  0 = 削除候補なし
  2 = 削除候補あり（dry-run の正常系。削除は実行しません）
  1 = エラー
```

`--dry-run` を付けない場合は `DedupError` で終了コード 1、`--json` 指定時は
`{"ok": false, "error": "削除の実行は実装していません。..."}` を返します。

### `--dry-run` の実行例（TEMP の合成データ）

```text
backupkit 1.1.0 / 1017 - 重複検出（dry-run のみ / 削除は未実装）
対象: E:\CodexCache\Temp\bk-dedup-demo
走査: files=5 / 同名同サイズ組=2 / 解析=2
照合: sha256 / フル=True / hash files=4 (683.6 KB)
削除候補: 2 ファイル / 341.8 KB を余分に保持
要確認グループ: 1（末尾ゼロ埋め等）

[dup-000001] CLIP_0001.braw  293.0 KB × 3  日付スナップショット / 一部のみ一致 / 要確認  余分 293.0 KB
    保持: ...\bmpcc\CLIP_0001.braw
    候補: ...\Cam_Backup\bmpcc\CLIP_0001.braw
[dup-000002] 0000000000.dvcc  48.8 KB × 2  キャッシュ / 内容一致  余分 48.8 KB
    保持: ...\bmpcc\0000000000.dvcc
    候補: ...\mona_imboid_251121\mona_imboid.dra\Cache\0000000000.dvcc
...
削除は実行していません（削除機能は未実装。設計は docs/dedup-safety.md）。
```

合成データでは、末尾をゼロ埋めしたスナップショット側コピーを keeper にせず、
`distinct`（別内容）＋「要確認」として扱っています。

### `--dry-run --json` の抜粋

```json
{
  "ok": true,
  "command": "dedup",
  "mode": "scan",
  "schema": "backupkit.dedup/v1",
  "dry_run": true,
  "roots": ["E:\\CodexCache\\Temp\\bk-dedup-demo"],
  "hash": {
    "algorithm": "sha256",
    "full_hash": true,
    "sample_bytes_per_end": 65536
  },
  "summary": {
    "files_seen": 5,
    "groups_metadata": 2,
    "groups": 2,
    "groups_by_status": {"split": 1, "verified": 1},
    "review_required_groups": 1,
    "candidate_files": 2,
    "candidate_bytes": 350000,
    "keeper_files": 2,
    "hashed_files": 4,
    "hashed_bytes": 700000,
    "sampled_files": 3,
    "sampled_bytes": 393216
  },
  "safety": {
    "delete_implemented": false,
    "delete_enabled": false,
    "dry_run_only": true,
    "requires_full_hash": true,
    "requires_owner_approval": true,
    "write_operations": [],
    "policy_doc": "docs/dedup-safety.md",
    "excluded_drives": ["C", "S"]
  },
  "groups": [
    {
      "id": "dup-000001",
      "name": "CLIP_0001.braw",
      "size": 300000,
      "copies": 3,
      "kind": "snapshot",
      "status": "split",
      "review_required": true,
      "hash_mismatch": true,
      "keeper": {"path": "...\\bmpcc\\CLIP_0001.braw", "hash": "sha256:b2495d..."},
      "candidates": [{"path": "...\\Cam_Backup\\bmpcc\\CLIP_0001.braw", "hash": "sha256:b2495d..."}],
      "reclaim_bytes": 300000,
      "members": [
        {"path": "...\\bmpcc\\CLIP_0001.braw", "role": "keeper", "risk": []},
        {"path": "...\\Cam_Backup\\bmpcc\\CLIP_0001.braw", "role": "candidate", "risk": []},
        {"path": "...\\20260311_120610_BMCC6K\\CLIP_0001.braw", "role": "distinct", "risk": ["zero_filled_tail"]}
      ]
    }
  ],
  "warnings": [
    "同名・同サイズは内容同一の保証ではありません。削除候補はフルハッシュ一致だけから作っています。",
    "削除は実装していません。...",
    "C: と S: は常に対象外です。..."
  ]
}
```

終了コードは候補ありで 2 を返しました（`=== EXIT: 2 ===`）。

---

## 3. デスクトップ UI（表示のみ）

- ノートブックに「重複検出」タブを追加（`差分プラン` / `重複検出` / `アクティビティ`）
- 「重複を検出（表示のみ）」ボタンとメニュー「操作 > 重複を検出（表示のみ）」、`Ctrl+Shift+D`
- 対象は「バックアップ対象」でチェック中のフォルダのみ。未チェックなら警告して走査しない
- 上段: グループ一覧（ID / 区分 / 名前 / 1 個のサイズ / コピー / 余分 / 判定）
- 下段: 選択グループのメンバー一覧（役割 / パス / サイズ / リスク / フルハッシュ）
- 要確認グループは赤字、keeper は緑、候補は橙で表示
- **削除ボタン・削除メニュー・削除メソッドは存在しません**（テストで静的検査）
- 解析上限 200 グループ（UI が長時間ブロックしないため。バックグラウンドスレッドで実行）

Tk を起動して `render_dedup()` を呼ぶ煙試験で、3 タブ構成・グループ行・メンバー 3 行
（保持 / 削除候補 / 別内容＋末尾ゼロ埋め）・警告表示を確認しました。

---

## 4. 自動削除の安全設計（要点）

全文: [`docs/dedup-safety.md`](dedup-safety.md)。**削除の実行は所有者承認待ちのため未実装**
（`safety.delete_implemented=false`、`safety.write_operations=[]`）。

- 削除候補はフル SHA-256 一致のみ。同名＋同サイズは根拠にしない
- keeper は「末尾ゼロ埋めなし」必須。削除直前にサイズ・mtime・ハッシュを再検証し、
  変化があれば中止
- 対象外: `C:` / `S:`、`$RECYCLE.BIN` / `System Volume Information`、システム
  メタデータ（`desktop.ini` 等）、シンボリックリンク / ジャンクション、Resolve 取込
  メディア、ネットワーク / クラウド同期、0 バイト、ハッシュ未計算のグループ
- 方式は **A. 隔離移動 → B. ごみ箱経由 → C. 直接削除** の順で段階導入。
  復元性・空き容量が増える時期・リスクを比較表で整理
- 実行モードは **都度確認が既定**。全自動はキャッシュ区分などに限定し、1 回の上限・
  クールダウン・ジャーナル・失敗時停止を必須化
- 誤削除時: 隔離ジャーナル → ごみ箱 → 保存先マニフェスト（`J:\backupkit\...`）→
  復旧ツールの順で復元。初動はジャーナル保全と keeper の無事確認
- 監査: plan（JSON、変更不可）＋追記専用ジャーナル（group id / path / size / mtime /
  sha256 / 方式 / 結果 / 時刻）。失敗 1 件でも非 0 終了
- 実装時に追加が必要なテスト: ごみ箱不可ドライブ、ロック中、scan 後の変更、ハードリンク、
  中断再開、復元、長いパス、keeper だけ破損、26,465 規模の進捗と上限停止

---

## 5. テスト結果

```text
python -m unittest discover -s tests
Ran 40 tests ... OK
```

- 既存 19 件（指紋・manifest・plan/run E2E・UI 表示）は**そのまま成功**（既存ロジック非破壊）
- 新規 21 件:
  - 3 コピー同一 → keeper 1 本・候補 2 本・余分容量一致、keeper は浅い非ミラーパス
  - 同名同サイズ・中央のみ相違 → `mismatch`、候補ゼロ
  - 末尾ゼロ埋め 1 本混在 → `split`＋要確認、ゼロ埋めを候補にしない
  - 0 バイト・`desktop.ini` / `Thumbs.db` / `._*` の除外（`--include-zero` でもシステムは除外）
  - キャッシュ区分と `--exclude-cache`、keeper が元コピー側になること
  - 分類（`backup_mirror` / `snapshot` / `project_media` / `cache` / `archive` / `camera_dump`）
  - C:/S: の即時拒否、ルートの重複排除
  - フルハッシュ = hashlib 一致、末尾ゼロ長、サンプルの中央無視・末尾検知
  - CLI: `--dry-run` 必須（JSON エラー）、候補あり 2 / なし 0、実行前後でファイル無変化
  - 静的安全: `dedup.py` に削除系 API・`subprocess`・書込み API が無い、`cli.py` に削除系が無い
  - UI: 行変換、要確認表記、`BackupkitApp` に delete/remove/purge メソッドが無い

テスト用の合成データは OS の TEMP（この環境では `E:\CodexCache\Temp\`）だけに作成し、
削除せず残しています（dedup は自分のテストデータも消さない方針）。

---

## 6. 確認済みと推測の切り分け

### 確認済み（この作業で実行・検証した）

- jscan 成果物（`report.md` / `duplicate_groups.csv` 等）を読んだ範囲の数値・7 パターン・
  ゼロ埋め 4 例（読み取りのみ。J: へは書き込みなし）
- 検出パイプラインの動作（TEMP の合成データ、40 テスト成功）
- `dedup scan --dry-run --json` の出力・終了コード・無書込み（前後のファイル一覧一致）
- デスクトップ UI の構築と一覧描画（Tk 煙試験）
- 既存 19 テストの成功＝既存判定・CLI ロジックの非破壊
- `docs/dedup-safety.md` に削除方式・復元手順・対象外を記載し、削除コードが無いこと

### 推測・未検証（断定していない）

- J: で実際に削除できる容量。1.76 TiB は同名同サイズ基準の上限で、フルハッシュ後の
  確定値ではない。J: 全体のフルハッシュ走査は実行していない（長時間 I/O になるため）
- J: の各グループがすべて自動削除可かどうか。ゼロ埋め・Resolve 参照・スナップショット
  意図の確認が必要
- ごみ箱が J:/E: で使えるか、隔離移動に必要な空き容量が確保できるか（未検証）
- ハードリンク（同一ファイルの別パス）検出は未実装。削除機能と同時に実装が必要
- UI の 200 グループ上限・`--max-groups` の妥当性（実データで未調整）

---

## 7. 制約の遵守

- 削除・移動・リネーム・フォーマットの実行: **なし**（コードにも実行経路なし）
- J: / E: / C: / S: への書込み: **なし**。テスト用の一時データは OS の TEMP
  （この環境では `E:\CodexCache\Temp\`）にのみ作成し、指示どおり TEMP 上で単体テストを実施
- リポジトリ（D:）への変更は上記ファイルのみ。秘密情報は扱っていない
- 既存の判定・CLI ロジックは維持（既存テスト 19 件が成功）
- リモートへの push は行っていない（ローカル main のコミットのみ）
