# backupkit 1017

カメラ素材・撮影カード向けの、指紋（fingerprint）ベースの差分バックアップツールです。
旧 `Auto File.py` / `Auto File - コピー.py` は触らず、B 分離新造として独立した Git プロジェクトにしました。

- 追加の Python 依存: **なし**（標準ライブラリのみ）
- UI: **ローカル デスクトップ UI**（`tkinter` / `ttk`、日本語、ネイティブコントロール、追加依存なし）
- Web UI: 従来版を `webui` サブコマンドとして残置（`http.server`、127.0.0.1 のみ）
- コピー: Windows 標準の `robocopy /E /Z`（`shell=False`）
- 既定の保存先: `J:\`（副: `E:\Ex-Cam`）
- `C:` と `S:` は常に除外。削除・世代削除は行いません

```
backupkit 1.0.0 / 1017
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
cd "D:\Documents\Codex\Orca-DSH-Go-1017\backupkit"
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
```

`--source` でフォルダを明示できます。複数指定は同じドライブ内に限ります。

```powershell
python -m backupkit plan --source "I:\DCIM" --dest "J:\"
python -m backupkit run --dry-run --source "I:\DCIM" --source "I:\PRIVATE" --dest "J:\"
```

### 終了コード

| code | 意味 |
| --- | --- |
| `0` | 既に「済」 / 実行成功 |
| `2` | 「未」または「部分（差分あり）」で、作業が必要（`plan` / `--dry-run` の正常系） |
| `1` | 設定・パス・robocopy・権限などのエラー |

`scan` は `--fingerprint` を付けた場合だけ、対象が「済」でなければ `2` を返します。
付けない場合は一覧取得の成功として `0` です。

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
- 「プラン作成」→「ドライラン」→「バックアップ実行」の順で確認できます。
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
- `FormatTests` / `ViewModelTests`（`tests/test_desktop_ui.py`）: デスクトップ UI の
  表示フォーマット・文言・理由コード・行マッピング（画面なしで実行可）

実コピーのテストは `backupkit\.tmp\` 配下だけで行い、`J:` / `E:` へはコピーしません。
テスト後の生成物は削除せず残します（既定は無変更）。

---

## 11. 今回の既定対象外（残課題）

- 自動起動・常駐・スケジューラ連携（デスクトップ UI は手動起動のまま）
- デスクトップ UI のウィンドウ位置・サイズ・分割位置の保存（現在は起動ごとに既定配置）
- ファイル内容のハッシュ検証（SHA-256 等）
- 世代保持・ローテーション・古いバックアップの削除
- ファイル単位の重複排除（robocopy の差分コピーのみ）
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
│  ├─ planner.py      ソース解決・安全検査・plan・robocopy 実行
│  ├─ service.py      CLI と UI の共通処理
│  ├─ cli.py          backupctl
│  ├─ desktop_ui.py   ローカル デスクトップ UI（tkinter/ttk、既定）
│  ├─ ui.py           ローカル Web サーバー（webui）
│  └─ web/            index.html / style.css / app.js
├─ tests/test_core.py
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

## License

MIT
