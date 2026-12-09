# backupkit 1017

カメラ素材・撮影カード向けの、指紋（fingerprint）ベースの差分バックアップツールです。
旧 `Auto File.py` / `Auto File - コピー.py` は触らず、B 分離新造として独立した Git プロジェクトにしました。

- 追加の Python 依存: **なし**（標準ライブラリのみ）
- UI: **ローカル デスクトップ UI**（`tkinter` / `ttk`、日本語、ネイティブコントロール、追加依存なし）
- Web UI: 従来版を `webui` サブコマンドとして残置（`http.server`、127.0.0.1 のみ）
- コピー: Windows 標準の `robocopy /E /Z`（`shell=False`）
- 既定の保存先: `J:\`（副: `E:\Ex-Cam`）
- `C:` と `S:` は常に除外
- 重複検出: `dedup scan`（同名+同サイズ → SHA-256 → 1 本残しの候補）
- 重複提案: `dedup propose`（j-drive-dedup スキルの KEEP/DELETE_CANDIDATE 提案）
- 重複削除: `dedup delete`（**承認ファイル + 実行直前の再ハッシュ + 削除ログ**。
  直接削除・都度確認のみ。全自動なし）
- メタデータ振り分け: `sort plan`（Exif/コンテナ/ファイル名から撮影日・カメラ別の案。
  **移動はしない**）
- 常駐用の事前記録と軽量履歴: `inventory` / `history`（起動時の再スキャン不要）
- ミラー照合: `mirror index` / `mirror report`（D/G の同一内容コピーを SHA-256 で
  確認し、削除候補を一覧化。読み取り専用）
- 承認付き削除: `mirror plan` / `mirror apply` / `mirror restore-plan`（承認 CSV と
  削除直前の再検証が必須。実データ実行はオーケストレーターの承認後）

```
backupkit 1.5.0 / 1017
```

「1017」は OpenCode-Go / DeepSeek V4.1 Flash 1017 系列の作業識別子です。マニフェストと UI に記録されます。

---

## 1. 何を解決したか

旧ツールにあった次の問題を、判定と実行を分離して解決しています。

| 旧ツールの問題 | backupkit の扱い |
| --- | --- |
| 毎回新しいタイムスタンプフォルダを作り、同じカードを何度も全コピー | ボリューム指紋 + `backup-manifest.json` で「済 / 部分 / 未」を判定し、差分だけコピー |
| バックアップ済み判定がない | 保存先の manifest と現在の指紋を比較 |
| `$RECYCLE.BIN` / `System Volume Information` もコピー | 指紋計算と robocopy の両方で除外 |
| USB カードリーダーが `DriveType=3`（固定）になる | `IOCTL_STORAGE_QUERY_PROPERTY` で BusType を取得し、BusType=USB を USB 判定に併用 |
| `simpledialog` の import 漏れ、shell=True、UI ブロック | 依存を整理し、`shell=False`、UI はジョブを別スレッドで実行 |
| 保存先の空き容量・再開・部分状態が曖昧 | 容量警告、`backup-state.json`、robocopy 終了コード、manifest の原子的更新 |

---

## 2. 必要環境

- Windows 10 / 11
- Python 3.10 以上（検証は 3.12 / 3.13）
- `robocopy`（Windows 標準。`C:\Windows\System32\robocopy.exe`）
- 追加パッケージのインストール不要

インストールせずにリポジトリ直下で実行できます。

```powershell
cd "D:\Documents\Python tools\backupkit"
python -m backupkit --help
```

`backupctl.cmd` を PATH の通った場所に置くか、次のように呼ぶと `backupctl` 名で使えます。

```powershell
.\backupctl.cmd --help
```

任意で `pip install -e .` すると `backupctl` コマンドが入ります（この検証では未実施）。

---

## 3. クイックスタート

```powershell
# 1) 接続ボリュームとカメラ候補を一覧（高速。指紋はまだ計算しない）
python -m backupkit scan

# 2) 特定ドライブの指紋と保存先判定まで計算
python -m backupkit scan --json --fingerprint --drive I

# 3) 差分プラン（コピーしない）
python -m backupkit plan --drive I

# 4) 実行内容のプレビュー（書込みなし）
python -m backupkit run --dry-run --drive I

# 5) 実コピー（既定の保存先 J:\）
python -m backupkit run --drive I --yes

# 6) デスクトップ UI
python -m backupkit ui

# 7) 従来の Web UI（任意。127.0.0.1 のみ）
python -m backupkit webui

# 8) 重複検出（読み取りのみ。--dry-run が必須）
python -m backupkit dedup scan --root "J:\0802-0807" --dry-run --json

# 9) 重複の KEEP / DELETE_CANDIDATE 提案（j-drive-dedup 移植）
python -m backupkit dedup propose --root "J:\0802-0807" --dry-run --verify --json

# 10) 承認済み候補の削除プレビュー（何も削除しません）
python -m backupkit dedup delete --plan plan.json --approval approval.json --dry-run

# 11) 承認済み候補の直接削除（承認ファイル + 確認語 + 再ハッシュ）
python -m backupkit dedup delete --plan plan.json --approval approval.json --execute --confirm DELETE-APPROVED

# 12) 撮影日・カメラ別の振り分け案（移動しない）
python -m backupkit sort plan --root "J:\0802-0807" --dry-run --json

# 13) 常駐用の事前記録と変更履歴（対象は読み取りのみ）
python -m backupkit inventory update --root "J:\0802-0807" --trigger manual
python -m backupkit inventory status --interval-hours 24
python -m backupkit history show --limit 10
```

`--source` でフォルダを明示できます。複数指定は同じドライブ内に限ります。

```powershell
python -m backupkit plan --source "I:\DCIM" --dest "J:\"
python -m backupkit run --dry-run --source "I:\DCIM" --source "I:\PRIVATE" --dest "J:\"
```

### 終了コード

| code | 意味 |
| --- | --- |
| `0` | 既に「済」 / 実行成功 / 重複の削除候補なし |
| `2` | 「未」または「部分（差分あり）」で、作業が必要（`plan` / `--dry-run` の正常系）／`dedup scan` で削除候補あり |
| `1` | 設定・パス・robocopy・権限などのエラー |

`scan` は `--fingerprint` を付けた場合だけ、対象が「済」でなければ `2` を返します。
付けない場合は一覧取得の成功として `0` です。
`dedup scan` は削除候補が 1 件以上あれば `2`、無ければ `0` を返します（削除は行いません）。

---

## 4. 設定

探索順（最初に見つかったものを使います）:

1. `--config <絶対パス>`
2. 環境変数 `BACKUPKIT_CONFIG`
3. `%APPDATA%\backupkit\config.json`（存在する場合のみ読む）
4. ツール同梱の `config.json`（このリポジトリ直下）

**設定ファイルは自動作成しません。** また、この検証では `C:` への書込みを避けるため
`%APPDATA%` を作っていません。必要なら手動で置いてください。

設定内のパスは、絶対パスに展開されます（相対値は設定ファイルのフォルダ基準）。
`config.json` の主な項目:

```json
{
  "default_destination": "J:\\",
  "secondary_destinations": ["E:\\Ex-Cam"],
  "destination_subdir": "backupkit",
  "excluded_drives": ["C", "S"],
  "camera_presets": ["FX3", "BMCC6K", "S9", "iPhone17promax"],
  "camera_markers": ["DCIM", "M4ROOT", "PRIVATE", "AVCHD", "XDROOT", "MP_ROOT"],
  "camera_extensions": [".braw", ".r3d", ".mov", ".mp4", ".mxf", ".arw", ".cr2"],
  "robocopy_args": ["/E", "/Z", "/R:2", "/W:1", "/NP", "/NFL", "/NDL", "/MT:8"],
  "ui": {"host": "127.0.0.1", "port": 8765}
}
```

- `C:` と `S:` は設定を書き換えてもハードコード側で除外されます。
- `robocopy_args` は許可リスト方式です。`/MIR`、`/PURGE`、`/MOV`、`/DEL` など
  削除・移動を伴うオプションは設定エラーになります。
- `ui.host` / `ui.port` は **Web UI（`webui`）専用**です。Web UI は `127.0.0.1` /
  `localhost` / `::1` 以外にバインドできません。デスクトップ UI は画面内のウィンドウだけで動作し、
  ポートを使いません。

---

## 5. 保存先レイアウトと判定

```text
<dest>\backupkit\<ボリュームシリアル>_<ラベル>\
  ├─ files\
  │   └─ <ソースの相対パス>\...
  ├─ backup-manifest.json
  ├─ backup-state.json
  └─ logs\robocopy-NN.log
```

例: `J:\backupkit\32B517F2_A314\`

- コピーは `robocopy <source> <target> /E /Z ...`。`/E` は空フォルダも含む全階層、
  `/MIR` ではないので保存先の余分なファイルを削除しません。
- `$RECYCLE.BIN` と `System Volume Information` は指紋計算・コピーの両方から除外。
- manifest はコピー成功後にだけ原子的に書き込みます。
- コピー中は `backup-state.json` が `in_progress`。中断・失敗は「部分」と判定します。

### 判定（保存先スキャン）

| 状態 | 条件 |
| --- | --- |
| **済** (`complete`) | manifest が有効で、現在の指紋と一致し、`files\` が存在する |
| **部分** (`partial`) | ファイルはあるが manifest がない / 不正 / 前回と指紋が違う / 状態が進行中・失敗 |
| **未** (`missing`) | 保存先フォルダがない、または空 |
| **不明** (`unknown`) | manifest はあるが、現在の指紋をまだ計算していない（quick scan） |

---

## 6. 指紋（fingerprint）

指紋は次の 5 項目の正規化 JSON の SHA-256 です。

1. ボリュームシリアル（8 桁 hex）
2. ボリュームラベル
3. ボリューム総バイト数
4. ソース範囲のファイル件数
5. ソース範囲の最新 mtime（UTC, 秒精度）

```json
{
  "volume_serial": "32B517F2",
  "volume_label": "A314",
  "total_bytes": 2000333438976,
  "file_count": 21521,
  "latest_mtime": "2026-08-14T08:16:08Z",
  "source_bytes": 600295596658,
  "key": "sha256:852f7a9f..."
}
```

- ファイル内容のハッシュではありません。メタデータのみなので、数 TB のカメラディスクでも実用的です。
- `source_bytes`・`sources`・`scopes` は参考情報で、キーには 5 項目だけを使います。
- ファイル件数と最新 mtime が同じでも内容が変わるケースは理論上あります。
  内容ハッシュ検証は今回の既定対象外です（残課題）。

---

## 7. カメラ判定と USB 判定

### カメラ判定（ルート + 1 階層だけを走査）

1. ルート直下または 1 階層下に `DCIM` / `M4ROOT` / `PRIVATE` / `AVCHD` / `XDROOT` / `MP_ROOT`
2. ルート直下フォルダ名にカメラプリセット（`FX3`, `BMCC6K`, `S9`, `iPhone17promax`）を含む
3. ルート直下のファイルの 50% 以上（かつ 3 件以上）がカメラ拡張子

3 の場合はボリューム全体をカードとして扱います。1・2 の場合はマーカーのフォルダ
（例: `J:\CARD\DCIM` なら `J:\CARD`）を対象にします。全階層は走査しないため、
7 TB のアーカイブでも一覧表示は高速です。

### USB 判定

`GetDriveTypeW` は USB SSD / カードリーダーを `DRIVE_FIXED (3)` と返すことがあります。
そこで `IOCTL_STORAGE_QUERY_PROPERTY`（`STORAGE_DEVICE_DESCRIPTOR.BusType`）を併用します。

実測例（このマシン）:

- `I: A314` → `DriveType=3`、`BusType=7 (USB)` → **USB と判定**
- `J: Cam` → `DriveType=3`、`BusType=11 (SATA)` → 内蔵
- `G: Backup Drive` → `BusType=11 (SATA)`、空き 0 GB のため既定保存先にはしない

SCSI/SAS ブリッジ経由の外付けは BusType が SCSI/SAS と報告されることがあり、
USB と判定できない場合があります（既知の限界）。

---

## 8. UI（デスクトップ既定 / Web 任意）

### デスクトップ UI（既定）

```powershell
python -m backupkit ui
```

- 1 ウィンドウのワークスペース。左が **接続ボリューム**（一覧）、右が **保存先・バックアップ対象・
  プラン概要・操作**、下段が **差分プラン / アクティビティ**。左右・上下の境界はドラッグで調整できます。
- 起動時に自動でスキャンし、USB のカメラボリュームを自動選択します。
- 「1. プラン作成」→「2. ドライラン」→「3. バックアップ実行」の順で確認できます。処理中はリアルタイム進捗と「キャンセル」ボタンで中断可能です。
- 保存先の容量バー・参照/フォルダを開くボタン、対象フォルダの追加・全選択/解除を備えています。
- 下段タブに「差分プラン」「重複検出（フィルタ・検索・キャッシュ除外・パスコピー・プラン JSON 保存。削除ボタンなし）」「振り分け案（Exif/コンテナのプレビューのみ・移動なし）」「アクティビティ」を備えています。
- ウィンドウ位置・サイズ・分割位置は `<repo>/.state/ui-state.json` に自動保存されます（`C:` には書き込みません）。
- 実コピーは確認ダイアログのチェックが必要です（チェックするまで「実行する」は無効）。
- コピーはスレッドで実行し、UI は `after` ポーリングで状態を更新します（描画が固まりません）。
- キーボード: `F5` 再スキャン、`Ctrl+P` プラン作成、`Ctrl+D` ドライラン、`Ctrl+Enter` バックアップ実行。
- ネイティブの `ttk` コントロール（Treeview / Checkbutton / Combobox / Notebook / Button）を使うため、
  フォーカス・キーボード移動・スクリーンリーダーはプラットフォーム標準のままです。
- 罫線・背景・余白は DPI とフォント実測から算出し、100% / 125% / 150% スケールで破綻しないようにしています。

### Web UI（従来版、任意）

```powershell
python -m backupkit webui
# 既に 8765 が使用中なら 8766... と自動で次のポートを試します
```

- `http://127.0.0.1:8765/` をブラウザで開きます（`--no-browser` で抑止）。
- 画面構成・操作はデスクトップ UI と同じ（左にボリューム、右に保存先・対象・プラン・アクティビティ）。
- CSP、`localhost` Host チェック、JSON ボディ上限、静的ファイルのホワイトリストを実装。

### UI 種別の選定理由

- **デスクトップ（既定）**: 追加依存 0。`ttk` の標準コントロールで、スケール・キーボード・
  アクセシビリティがプラットフォーム標準になる。ローカルポートを開かない。
- ttkbootstrap 等の依存 1 種は採らなかった: pip 導入が `C:\...\site-packages` への書込みを伴い、
  この開発環境の `C:` 書込み禁止と衝突するため。配色は `ttk` のネイティブテーマで足りる。
- Web UI は削除せず `webui` として残置（既存の受入済み機能・レイアウト・経路を壊さないため）。

---

## 9. 安全設計

- `C:` と `S:` はソース・保存先の両方でハード除外
- 保存先がソース内／ソースが保存先内になる再帰コピーを拒否
- `shell=False`。robocopy は argv 配列で起動
- `robocopy /E /Z`。`/MIR`・`/PURGE`・`/MOV`・`/DEL` は設定でも禁止
- backupkit 自身はファイル削除・世代削除・ごみ箱移動をしない
- 重複検出（`dedup scan` / `dedup propose`）は読み取り専用。`--dry-run` 必須
- 削除は `dedup delete` のみ。承認ファイルにパスを明示列挙し、`--execute` と
  `--confirm DELETE-APPROVED` が必要。実行直前に対象と KEEP を再ハッシュし、
  一致しないものは削除しない。C:/S:・システムファイル・KEEP・plan 外のパスは拒否
- 削除ログ（日時・パス・ハッシュ・承認者）を `<repo>/.state/delete-logs/` に残す
- 重複判定に同名＋同サイズだけを使わない。フル SHA-256 一致だけを削除対象にする
- 末尾ゼロ埋め（未完コピー）は削除候補にせず「要確認」として表示する
- `sort plan` はメタデータを読むだけで移動・リネーム・コピーをしない
- `inventory` / `history` は対象フォルダを読み取り専用で扱い、記録は状態
  ディレクトリ（既定 `<repo>/.state`）へだけ書く。C:/S: と走査対象の中は拒否
- 全自動削除・スケジューラからの無承認削除は実装しない
- manifest / state は同一フォルダ内の一時ファイル + `os.replace` で原子的に更新
- 実コピーは CLI では `--yes`、UI では確認チェックが必要
- 実コピー前に容量不足の可能性を警告（差分コピーのためブロックはしない）
- 設定に秘密情報（トークン等）は持たない

---

## 10. テスト

```powershell
python -m unittest discover -s tests -v
```

- `FingerprintTests`: 件数・除外・mtime・キー安定性・ネスト重複排除
- `ManifestTests`: 未 → 部分 → 済、in_progress、指紋差分、ラベル sanitize
- `EndToEndTests`: 合成カメラフォルダ → plan → dry-run（無変更）→ 実 robocopy →
  manifest 済 → 再 plan が skip
- `FormatTests` / `ViewModelTests` / `DedupViewTests`（`tests/test_desktop_ui.py`）:
  デスクトップ UI の表示フォーマット・文言・理由コード・行マッピング・
  重複検出タブの行変換（画面なしで実行可）
- `GroupingAndKeeperTests` / `ScanFilterTests` / `HashingTests` / `CliTests` /
  `NoDeletionPathTests`（`tests/test_dedup.py`）: 重複検出のグループ化・keeper 選定・
  ゼロ埋め除外・フルハッシュ・CLI の `--dry-run --json`・削除経路が無いことの静的検査
- `KeeperScoreTests` / `GroupingTests` / `VerificationTests` / `OutputTests` /
  `CliTests`（`tests/test_jdrive.py`）: j-drive-dedup 移植（2 パス分類・スコア・
  KEEP 1 本検査・`--verify`・提案出力形式・`--out` ガード）
- `ExifTests` / `SortPlanTests` / `CliTests`（`tests/test_media.py`）: Exif/コンテナ/
  ファイル名の日付・カメラ推定、振り分け案、無変更の確認
- `InventoryTests` / `HistoryTests` / `CliTests`（`tests/test_inventory.py`）:
  事前記録・鮮度・状態ディレクトリのガード・差分履歴・O(1) 状態・CLI
- `PreviewTests` / `ValidationTests` / `ExecuteTests` / `ModuleSafetyTests`
  （`tests/test_delete.py`）: 承認なし拒否・KEEP 混入拒否・再ハッシュ不一致の見送り・
  上限停止・直接削除は TEMP フィクスチャのみ・削除ログ・`--dry-run` が
  `os.remove` を呼ばないこと
- `IndexClassificationTests` / `ResumeTests` / `ReportTests` / `CliTests` /
  `SafetyGuardTests`（`tests/test_mirror.py`）: 内容一致・サイズ差・1 バイト差・
  ゼロ埋め・missing・大小文字差・読めないファイル・再解析ポイント・hardlink フラグ・
  中断からの `--resume` 同一結果・集計の手計算一致・削除経路が無いことの静的検査
- `ApplyVerificationTests` / `DryRunAndLimitTests` / `PruneEmptyTests` /
  `RestorePlanTests` / `PlanTests` / `CliTests` / `SafetyGuardTests`
  （`tests/test_mirror_apply.py`）: 承認 CSV 外の不削除・equal のみ削除・
  内容/mtime 変更の skip・ドライラン無削除・上限打ち切り・JSONL ログ・
  `--prune-empty` の第1階層保持・restore-plan 全件列挙・削除は apply モジュールのみ

実コピーのテストは `backupkit\.tmp\` 配下だけで行い、`J:` / `E:` へはコピーしません。
重複検出・提案・削除・振り分け・インベントリ・ミラー照合のテストは OS の TEMP 配下
（`tempfile.mkdtemp()`）だけで行い、J:/E:/D:/G: の実データは削除・変更しません。

---

## 11. 今回の既定対象外（残課題）

- 自動起動・常駐・スケジューラ連携（デスクトップ UI は手動起動のまま）
- 削除の承認ファイル署名・複数人承認（現在は `approver` 文字列のみ）
- 削除の中断・再開（失敗時はログを残して停止する。再開は plan を作り直す）
- ロック中・読み取り専用属性ファイルの自動リトライ（現在はスキップ/失敗記録）
- 常駐デーモン本体・fs 監視・履歴ローテーション（記録形式と CLI は実装済み）
- メタデータ振り分けの実行（移動・リネームは未実装。案の提示のみ）
- HEIC の Exif 読み取り（現在はファイル名 → mtime にフォールバック）
- 世代保持・ローテーション・古いバックアップの削除
- クラウド / ネットワーク認証、NAS への転送最適化
- 途中再開の robocopy ジョブ管理（`/Z` による再開は robocopy 任せ）
- USB ブリッジが SCSI/SAS を報告する場合の USB 判定
- `%APPDATA%\backupkit\config.json` の自動作成

---

## 12. 構成

```text
backupkit/
├─ backupkit/
│  ├─ config.py       設定・絶対パス解決・許可リスト
│  ├─ drives.py       ctypes によるボリューム列挙・BusType・カメラ判定
│  ├─ fingerprint.py  指紋計算・キー
│  ├─ manifest.py     manifest / state / 済・部分・未判定
│  ├─ dedup.py        重複検出（同名+同サイズ → SHA-256 → 1 本残し。読み取り専用）
│  ├─ scoring.py      残す1本のスコア（j-drive-dedup の重み）
│  ├─ jdrive.py       j-drive-dedup 移植（2 パス分類・提案 CSV/MD・検証）
│  ├─ delete.py       承認ゲート付きの直接削除（再ハッシュ・削除ログ）
│  ├─ media.py        Exif/コンテナ/ファイル名による撮影日・カメラ推定と振り分け案
│  ├─ inventory.py    常駐用の事前記録（状態ディレクトリ・トリガー・鮮度）
│  ├─ history.py      軽量な変更履歴（追記 JSONL + O(1) 状態）
│  ├─ mirror.py       D/G のミラー照合（SHA-256・SQLite・中断再開・レポート。読み取り専用）
│  ├─ mirror_apply.py 承認 CSV 付き削除・直前再検証・JSONL ログ・復元計画
│  ├─ planner.py      ソース解決・安全検査・plan・robocopy 実行
│  ├─ service.py      CLI と UI の共通処理
│  ├─ cli.py          backupctl
│  ├─ desktop_ui.py   ローカル デスクトップ UI（tkinter/ttk、既定）
│  ├─ ui.py           ローカル Web サーバー（webui）
│  └─ web/            index.html / style.css / app.js
├─ docs/
│  ├─ dedup-safety.md        直接削除・都度確認の安全設計（実装済み）
│  ├─ jdrive-port.md         j-drive-dedup スキルの移植記録
│  ├─ jscan-findings.md      J:\ 重複調査の読み取り整理
│  ├─ metadata-sort.md       撮影日・カメラ別の振り分け設計
│  ├─ resident-inventory.md  常駐インベントリ・NAS 定期検出・履歴の設計
│  ├─ mirror-verify.md       ミラー照合（読み取り専用）の設計・安全・出力
│  ├─ mirror-delete.md       承認付き削除（plan/apply/restore-plan）の安全設計
│  └─ dedup-report.md        1.1.0 時点の実装報告
├─ tests/test_core.py
├─ tests/test_dedup.py
├─ tests/test_jdrive.py
├─ tests/test_delete.py
├─ tests/test_media.py
├─ tests/test_inventory.py
├─ tests/test_mirror.py
├─ tests/test_mirror_apply.py
├─ tests/test_desktop_ui.py
├─ config.json
├─ backupctl.cmd
├─ pyproject.toml
├─ LICENSE
└─ README.md
```

---

## 13. 旧ツールとの関係

旧ファイルは `D:\Documents\Python tools\auto File Back up\` にそのまま残しています。
着手前に `D:\Documents\Python tools\_backup_20261207_092901\` へ退避コピーを作成し、
4 ファイルの SHA-256 一致を確認済みです。backupkit はこの旧フォルダを変更しません。

---

## 14. 重複検出（dedup scan / 表示のみ）

J:\ の重複調査（26,465 グループ / 62,101 ファイル / 余分 1.76 TiB）で分かった
「同名＋同サイズは内容同一の保証にならない」という結果を受けた機能です。
**検出・提案を実装し、削除は `dedup delete`（承認ファイル必須）に分離しています。**

### パイプライン

1. **グループ化**: 同名（既定は大文字小文字を区別しない）＋同サイズで 2 件以上を束ねる
2. **高速判定**: 各ファイルの先頭 64 KiB と末尾 64 KiB の SHA-256 を比較する。
   サンプルが全員異なるグループは「内容一致の組が無い」と確定できるので打ち切る
3. **フル照合**: サンプルが衝突した組だけ、SHA-256 で全ファイルを照合する
4. **1 本残し**: フルハッシュが一致したコピー群ごとに keeper を 1 本選び、残りを
   削除候補として提示する（この段階では何も削除しない）

keeper の優先順位は決定的です: 末尾ゼロ埋めなし → j-drive-dedup と同じ重み
（`$RECYCLE.BIN` +200 / 日付スナップショット +100 / `Cache` +90 / `Cam_Backup` +80 /
`Camera_BU` +75 / `MediaFiles` +70 / 深さ ×0.1）→ 古い mtime → 短いパス。
重みの実装は `backupkit/scoring.py` です。

### 重複提案（j-drive-dedup 移植）

```powershell
# 提案のみ（メタデータ判定。内容は未確認）
python -m backupkit dedup propose --root "J:\0802-0807" --dry-run --out "$env:TEMP\dedup-proposals"

# フルハッシュ検証まで（読み取りのみ。SAFE_TO_DELETE を付与）
python -m backupkit dedup propose --root "J:\0802-0807" --dry-run --verify --json
```

- `(小文字名, サイズ)` の 2 パス分類、フォルダは `(小文字名, 累計サイズ)`
- 1 グループ **KEEP ちょうど 1 本** を検査し、KEEP が候補に混ざったら全体中止
- 出力: `keep_delete_proposals.csv` / `proposals.md` / `file_groups.tsv` /
  `dir_groups.tsv` / `report.md` / `verification.csv`（`--verify` 時）
- 出力は `--out` を明示した時だけ。C:/S: と走査対象の中は拒否
- 詳細: [`docs/jdrive-port.md`](docs/jdrive-port.md)


### 使い方

```powershell
# まず下見（内容を読まない）。削除判断には使えません
python -m backupkit dedup scan --root "J:\0802-0807" --dry-run --json --no-full-hash

# フル SHA-256 で照合して候補を表示（読み取りのみ）
python -m backupkit dedup scan --root "J:\0802-0807" --root "J:\wtskrp" --dry-run --json

# キャッシュを除いて走査
python -m backupkit dedup scan --root "J:\mona_imboid_251121" --dry-run --exclude-cache
```

| オプション | 意味 |
| --- | --- |
| `--root PATH` | 走査対象（複数可）。C: / S: は拒否 |
| `--dry-run` | **必須**。このコマンドは削除しません |
| `--json` | JSON のみを stdout に出力 |
| `--min-size BYTES` | 対象にする最小サイズ（既定 0） |
| `--include-zero` | 0 バイトも対象（既定は除外） |
| `--exclude-cache` | Cache / Proxy / Gallery 等を走査しない |
| `--no-full-hash` | メタデータだけの下見（内容を読まない） |
| `--algorithm` | sha256（既定）/ sha1 / md5 / blake2b |
| `--sample-bytes` | 高速判定で各端から読むバイト数（既定 65536） |
| `--max-groups` / `--max-files` | 解析グループ数 / 走査ファイル数の上限 |
| `--workers N` | 並列ハッシュのスレッド数（既定 `0` = 自動、最大 4 / `1` で直列） |

終了コードは `0`（候補なし）/ `2`（候補あり）/ `1`（エラー）です。

### JSON の主なキー（`schema: backupkit.dedup/v1`）

```text
ok / command / mode / schema / tool / generated_at / dry_run / roots / options
hash        : algorithm / full_hash / sample_bytes_per_end
summary     : files_seen / files_skipped / groups_metadata / groups /
              groups_by_status / review_required_groups / duplicate_files /
              candidate_files / candidate_bytes / keeper_files /
              hashed_files / hashed_bytes / sampled_files / sampled_bytes / elapsed_sec
groups[]    : id / name / size / copies / kind / status / review_required /
              hash_mismatch / keeper / keepers / candidates / reclaim_bytes /
              subgroups / members
safety      : delete_implemented=true / delete_command=dedup delete /
              delete_enabled=false / dry_run_only=true /
              requires_full_hash=true / requires_owner_approval=true /
              write_operations=[] / policy_doc=docs/dedup-safety.md
warnings[]  : 判定の限界・ゼロ埋め・C:/S: 除外などの注意
```

`groups[].status` は `verified`（全コピー内容一致）/ `split`（一部のみ一致）/
`mismatch`（内容不一致）/ `unverified`（未照合）です。`members[].role` は
`keeper` / `candidate` / `distinct` / `unverified` で、`risk` には
`zero_filled_tail`（末尾ゼロ埋め = 未完コピー疑い）などが入ります。

### デスクトップ UI

「重複検出」タブで、選択中ドライブのチェック済みフォルダを対象に検出できます。
グループ一覧（区分・名前・コピー数・余分容量・判定）と、選択グループの
メンバー一覧（役割・パス・サイズ・リスク・フルハッシュ）を表示するだけで、
**削除ボタンはありません**。UI の解析上限は 200 グループです。

### 重複パターンの整理（J:\ 調査より）

J:\ の調査結果の詳細（数値・抜き取り検証・7 パターン）は
[`docs/jscan-findings.md`](docs/jscan-findings.md) に整理しています。

| パターン | 区分 | 扱い |
| --- | --- | --- |
| `Cam_Backup` / `Camera_BU` の丸ごと複製 | `backup_mirror` | keeper にしない（元フォルダを優先） |
| Resolve の `MediaFiles\Jdisk` / `Kdisk` | `project_media` | 再リンク前提。自動削除対象外 |
| `20260311_120610_BMCC6K` 等の日付スナップショット | `snapshot` | 所有者判断。ゼロ埋めは要確認 |
| `Cache\0000000000.dvcc` 等の連番キャッシュ | `cache` | 再生成可能。自動化の最初の候補 |
| ルート直下 zip の 2〜3 重 | `archive` | 同一内容なら 1 本残し |
| `A011_/A012_/A222_*.braw` のカードダンプ | `camera_dump` | 内容一致時のみ 1 本残し |
| `desktop.ini` / `IndexerVolumeGuid` 等 | `system_metadata` | 常に対象外 |

---

## 15. 削除（直接削除・都度確認 / `dedup delete`）

所有者の決定: **直接削除（ごみ箱経由なし）・都度確認（候補一覧 → 承認 → 承認分のみ
実行）・全自動なし**。`dedup delete` として実装済みです。設計と運用の全文は
[`docs/dedup-safety.md`](docs/dedup-safety.md) にあります。

### 承認フロー

```powershell
# 1) 証拠付きの plan を作る（フルハッシュ必須）
python -m backupkit dedup scan --root "J:\0802-0807" --dry-run --json > plan.json

# 2) 承認ファイル（パスを明示列挙。ワイルドカード不可）
#    {"schema":"backupkit.dedup-approval/v1","approver":"owner",
#     "paths":["J:\\..."],"plan_sha256":"sha256:..."}

# 3) プレビュー（再ハッシュするが削除しない）
python -m backupkit dedup delete --plan plan.json --approval approval.json --dry-run

# 4) 実行（再ハッシュ + KEEP 健全性確認 + 削除ログ）
python -m backupkit dedup delete --plan plan.json --approval approval.json `
  --execute --confirm DELETE-APPROVED
```

- 削除対象は **承認ファイルに列挙されたパスだけ**。plan の候補外・KEEP・
  ワイルドカード・重複パスは全体中止
- 実行直前に対象と KEEP を再ハッシュし、`hash_changed_since_plan` /
  `keeper_hash_changed_since_plan` / `hardlink_to_keeper` などは見送り
- `C:` / `S:`、`$RECYCLE.BIN`、`System Volume Information`、システムメタデータ、
  plan の対象外パスは拒否
- 1 回の上限は既定 **1,000 ファイル / 100 GiB**（`--max-files` / `--max-bytes`）
- 削除ログ: `<repo>/.state/delete-logs/delete-log-<run-id>.json` と
  `delete-summary-<run-id>.md`（日時・パス・ハッシュ・keeper・承認者・結果）
- 終了コード: `0` 削除成功 / `2` `--dry-run` で削除予定あり / `1` 見送り・失敗
- UI には削除ボタンを置かない（承認は CLI の明示操作のみ）

---

## 16. メタデータ振り分け（`sort plan` / 移動しない）

Exif 撮影日時・カメラ機種、動画のコンテナ（`moov/mvhd`）とファイル名から、
撮影日・カメラ別の振り分け案を作ります。**移動・リネーム・コピーは未実装**です。

```powershell
python -m backupkit sort plan --root "J:\0802-0807" --dry-run
python -m backupkit sort plan --root "J:\0802-0807" --by camera --json
python -m backupkit sort plan --root "J:\0802-0807" --no-metadata   # 高速な下見
```

- 優先順位: Exif → コンテナ → ファイル名 → mtime（1980 年の番兵は不採用）
- 既定の案: `年/YYYY-MM-DD/カメラ`、日付不明は `_undated/unknown`
- `summary.date_sources` で日付の出所別件数、`files[].confidence` で信頼度を確認
- 詳細: [`docs/metadata-sort.md`](docs/metadata-sort.md)

---

## 17. 常駐インベントリ・履歴（`inventory` / `history`）

起動のたびに数百万ファイルを再スキャンしないための事前記録です。常駐側（または
NAS 上のスケジュールタスク）が `inventory update` を実行し、CLI/UI は記録を
読むだけにします。

```powershell
python -m backupkit inventory update --root "J:\0802-0807" --trigger scheduled
python -m backupkit inventory show --json
python -m backupkit inventory status --interval-hours 24   # 要更新なら終了コード 2
python -m backupkit inventory candidates --limit 20        # 記録からの下見（内容未確認）
python -m backupkit history show --limit 10
python -m backupkit history state
```

- 記録先: `<repo>/.state`（`BACKUPKIT_STATE` / `--state-dir` で変更）。C:/S: と
  走査対象の中は拒否
- 記録は相対パス・サイズ・mtime の 3 要素配列（214k ファイルで 15 MB 前後）
- 変更履歴は追記 JSONL（`history/changes.jsonl`）＋ O(1) 状態（`history/state.json`）
- 常駐デーモン本体・fs 監視・履歴ローテーションは未実装（設計のみ）
- 詳細: [`docs/resident-inventory.md`](docs/resident-inventory.md)

---

## 18. ミラー照合（`mirror index` / `mirror report`）

「D 側ファイルのうち、G 側に同一内容のコピーが存在すると SHA-256 で確認できた
もの」だけを削除候補として一覧化します。この 2 コマンドは読み取り専用で、
DB・進捗・レポートは走査対象の外側にだけ書きます。削除は第 2 フェーズの
`mirror apply`（承認 CSV 必須）だけが行います。

```powershell
# 1) 走査とハッシュ照合（中断しても --resume で再開できる）
python -m backupkit mirror index `
  --src "D:\Projects" --dst "G:\2ndSSD_Backup\Projects" `
  --db "E:\CodexCache\Temp\dspace\mirror.sqlite3" `
  --progress "E:\CodexCache\Temp\dspace\progress.jsonl" --resume

# 2) Markdown / CSV / JSON を生成（DB は読み取り専用で開く）
python -m backupkit mirror report `
  --db "E:\CodexCache\Temp\dspace\mirror.sqlite3" `
  --out "E:\CodexCache\Temp\dspace\report"
```

- 対応付け: 相対パスの大小文字無視。dst に無い → `missing`、file/dir の種別
  不一致 → `kind_mismatch`、サイズ不一致 → `size_diff`（ハッシュしない）
- サイズ一致の組だけ両側フル SHA-256（4 MiB `readinto`、スレッド並列、既定 4）→
  `equal` / `hash_diff`
- 読めない・stat 失敗・照合中のサイズ変化 → `error`（削除候補にしない）
- 再解析ポイント / ジャンクションは辿らず `reparse` として keep
- D 側 `st_nlink > 1` は hardlink フラグ（削除しても容量が空かない場合がある）
- SQLite は `--resume` でハッシュ済みの組を再利用（サイズと mtime が一致する組だけ）
- レポート: `mirror-report.md` / `mirror-files.csv` / `mirror-deletable.csv` /
  `mirror-hash-diff.csv` / `mirror-error.csv` / `mirror-plan.json`。
  `hash_diff` と `error` は必ず独立した一覧で出力
- 終了コード: index 0=完了 / 2=途中（--resume で再開）/ 1=エラー。
  report 0=候補なし / 2=候補あり / 1=エラー
- テスト: `tests/test_mirror.py`（TEMP 配下のみ。一致・サイズ差・1 バイト差・
  ゼロ埋め・missing・大小文字差・読めない・再開・集計の手計算一致）

---

## 19. 承認付き削除（`mirror plan` / `mirror apply` / `mirror restore-plan`）

`mirror index` が内容一致を証明したファイルだけを、**承認 CSV に列挙された
ものに限って**削除します。実装は `backupkit/mirror_apply.py` に分離し、
読み取り専用の `mirror.py` には削除系の呼び出しを置いていません。

```powershell
# 1) 削除計画（承認 CSV と Markdown/JSON。何も削除しない）
python -m backupkit mirror plan --db "E:\...\mirror.sqlite3" --out "E:\...\plan"

# 2) ドライラン（--apply を付けない限り 1 件も削除しない）
python -m backupkit mirror apply --db "E:\...\mirror.sqlite3" `
  --approval "E:\...\plan\approval.csv"

# 3) 承認後のみ実行（1 ファイルずつ再検証して os.remove）
python -m backupkit mirror apply --db "E:\...\mirror.sqlite3" `
  --approval "E:\...\plan\approval.csv" --apply `
  --log "E:\...\apply.jsonl" --max-files 5000 --max-bytes 107374182400

# 4) 復元一覧と robocopy 例（削除はしない）
python -m backupkit mirror restore-plan --db "E:\...\mirror.sqlite3" `
  --log "E:\...\apply.jsonl" --out "E:\...\restore"
```

- 削除直前の再検証: 通常ファイル / 再解析ポイントでない / size / mtime（±2 秒）/
  D 側 SHA-256 再計算 / G 側の存在と size（`--rehash-dst` で G 側も再ハッシュ）
- 承認 CSV に無いパス、DB に無いパス、`status` が `equal` でないパス、`src` の外を
  指すパスは削除しません
- 1 ファイル 1 行の JSONL（`result=deleted/skipped`、理由付き）を追記。
  Ctrl+C でも追記済みの行は残ります
- `--max-files`（既定 5,000）/ `--max-bytes`（既定 100 GiB）は承認順の先頭から
  数えて上限で停止し、残りは次回に回します
- `--prune-empty` は空ディレクトリを下から消します（D 直下の第 1 階層は保持）
- G: / J: へは書き込みません。ログ・サマリは `src` / `dst` の外側にだけ書きます
- 終了コード: apply 0=削除なし/全成功 / 2=ドライランで削除予定あり / 1=skip または失敗
- 詳細: [`docs/mirror-delete.md`](docs/mirror-delete.md)

---

## License

MIT
