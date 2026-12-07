# 常駐インベントリ・NAS 定期検出・軽量変更履歴（設計と実装範囲）

この文書は「起動のたびに数百万ファイルを再スキャンしない」ための設計です。
backupkit 1.2.0 で実装したのは **記録形式・状態レイアウト・更新トリガー・
差分履歴・CLI** までで、常駐デーモン（バックグラウンド常駐プロセス）自体は
実装していません。常駐側は OS のスケジューラ等から `inventory update` を
呼ぶ形にします。

---

## 1. 分担（常駐側 / 読み取り側）

| 役割 | 主体 | やること |
| --- | --- | --- |
| 事前記録（更新） | 常駐プロセス / スケジュールタスク | フォルダのメタデータを走査し、記録と履歴を書く |
| 読み取り | CLI / UI / 承認フロー | 記録を読むだけ。再スキャンしない |
| 重複の本判定 | `dedup scan` / `dedup propose --verify` | 記録ではなく実ファイルをフルハッシュで照合 |
| 削除 | `dedup delete`（常駐は関与しない） | 承認ファイル + 再ハッシュ + 削除ログ。`docs/dedup-safety.md` |

**常駐側も削除はしない。** 常駐が行うのは検出・記録・一覧の更新だけです。

---

## 2. 状態ディレクトリと記録形式

### 2-1. 場所

- 既定: `<repo>/.state`（環境変数 `BACKUPKIT_STATE`、または `--state-dir` で変更）
- `C:` / `S:` は拒否。走査対象フォルダの中も拒否（対象への書込み防止）
- 記錄はすべてこのディレクトリ配下にだけ書く

```text
<state>/
├─ inventory/
│  ├─ <label>-<sha256先頭16>.json   ルートごとの最新記録
│  └─ index.json                    全ルートの要約（高速表示用）
└─ history/
   ├─ changes.jsonl                 追記専用の変更履歴
   └─ state.json                    現在状態の O(1) インデックス
```

### 2-2. 記録（`backupkit.inventory/v1`）

```json
{
  "schema": "backupkit.inventory/v1",
  "root": "J:\\0802-0807",
  "generated_at": "2026-12-07T10:02:00Z",
  "trigger": "scheduled",
  "duration_sec": 4.2,
  "fingerprint": {
    "file_count": 21521,
    "bytes": 600295596658,
    "latest_mtime": "2026-12-07T09:59:59Z",
    "tree_digest": "sha256:..."
  },
  "duplicates": {
    "groups": 735,
    "candidate_files": 812,
    "candidate_bytes": 123456789,
    "by_kind": {"backup_mirror": 700, "cache": 35}
  },
  "entries": [["bmpcc\\2024\\A001.braw", 38465529395, 1748120000000000000], ...],
  "skipped": {"excluded_dir": 0, "system_file": 3, "...": 0},
  "tool": {"name": "backupkit", "version": "1.2.0", "identity": "1017"}
}
```

- `entries` は **相対パス・サイズ・mtime(ns) の 3 要素配列**。JSON オブジェクトの
  繰り返しより大幅に軽く、214k ファイルでも 15 MB 前後に収まる。
- `tree_digest` は `(相対パス, サイズ, mtime)` の SHA-256。全走査をせずに
  「前回と同じか」を判定するための指紋。
- `duplicates` は **名前＋サイズだけ** の下見。内容一致は保証しない（削除不可）。
- ハッシュは保存しない（巨大ファイルのハッシュを常駐で回すと重いため）。
  本判定は `dedup` が読み取り専用で行う。

### 2-3. 更新の書き込み手順

1. 走査（読み取りのみ）→ レコードを一時ファイルに書く → `os.replace` で原子的に置換
2. 前回レコードと `(path, size, mtime)` を比較して差分を計算
3. 差分を `history/changes.jsonl` に 1 行追記（fsync）
4. `history/state.json` と `inventory/index.json` を原子的に更新

途中で失敗しても、古い記録は壊れません（置換前のファイルは残る）。

---

## 3. 更新トリガー

`inventory update --trigger <name>` で種別を記録します。

| トリガー | 起動方法（実装/想定） | 用途 |
| --- | --- | --- |
| `manual` | 人が `backupctl inventory update` を実行（**実装済み**） | 任意の再記録・手動更新 |
| `startup` | ログオン時タスク、または常用ツール起動時のフック（想定） | 起動時に 1 回だけ更新 |
| `interval` | 一定間隔（例: 6 時間）のタスク（想定） | 定期更新 |
| `scheduled` | NAS 側の夜間バッチ（下記 §4、想定） | 夜間の一括更新 |
| `fs-change` | ファイル監視（ReadDirectoryChangesW 等、想定） | 変更時に debounce して更新 |

`inventory status --interval-hours 24` は、記録が古いルートを「要更新」として
返します（終了コード 2）。スケジューラはこの終了コードで再記録の要否を判断できます。

### 鮮度の考え方

- 既定の更新期限は 24 時間（`--interval-hours` で変更）。
- 記録が古い／存在しない場合でも、**CLI/UI は勝手に再スキャンしない**。
  「要更新」と表示し、`inventory update` を促す。
- ドライブが未接続のときは更新をスキップし、古い記録を残す（削除しない）。

---

## 4. NAS 定期検出（常駐サーバー方式）

この PC 上で動く NAS サーバーが、定期的にファイルを検出・リスト化しておき、
CLI / UI はそのリストを読むだけにする分担です。

### 4-1. 設計

| 項目 | 既定案 |
| --- | --- |
| 実行主体 | NAS サーバー上の常駐プロセス、または OS のタスクスケジューラ |
| スキャン間隔 | 夜間 1 回（例: 02:00）＋ 6 時間ごとの軽量更新（任意） |
| 対象 | `J:\`、接続時のみ `I:\`。C:/S: は常に対象外 |
| 記録場所 | `<state>/inventory/` と `<state>/history/`（NAS 側のローカルディスク） |
| 手動更新 | `backupctl inventory update --root J:\ --trigger manual` |
| 読み取り | `inventory show` / `inventory status` / `inventory candidates` / UI |
| 重複の確定 | 夜間バッチでは行わない。必要時に `dedup propose --verify` を別途実行 |

### 4-2. 手順（想定）

1. 常駐側が `inventory update --root J:\ --trigger scheduled` を実行する。
2. 失敗（ドライブ未接続・権限なし）時は記録を更新せず、ログに残して次回に回す。
3. 読み取り側は `inventory status` で鮮度を確認し、`inventory candidates` で
   メタデータだけの候補一覧を表示する。
4. 候補を実際に削除する場合は、必ず `dedup scan` / `dedup propose --verify` で
   フルハッシュを掛け直し、所有者の承認を得る（常駐リストは削除根拠にならない）。

### 4-3. 同時実行の注意

- 走査中に別プロセスが書き込むと数値は動く（J:\ の Robocopy 事例）。
  記録の `generated_at` と `tree_digest` を必ず表示し、古い記録で判断しない。
- 同一ルートの更新が重ならないよう、常駐側は「実行中ロック」（例:
  `<state>/inventory/<key>.lock` を排他作成）で直列化する（実装は常駐側の責務）。

---

## 5. 軽量な変更履歴（`history`）

### 5-1. 形式

`history/changes.jsonl` に 1 変更 = 1 行を追記します。全ファイル一覧は入れず、
件数と先頭 20 件のサンプルだけを残します。

```json
{"schema":"backupkit.history/v1","id":"chg-...","ts":"...","root":"J:\\...",
 "trigger":"scheduled","fingerprint":"sha256:...","files":21521,"bytes":600295596658,
 "added":12,"removed":0,"changed":3,"unchanged":21506,
 "sample_added":["..."],"sample_removed":[],"sample_changed":["..."],
 "record_path":"...","delta":{"initial":false}}
```

`history/state.json` はルートごとの最新状態（ファイル数・バイト数・指紋・
変更回数・記録数）を保持し、**履歴を再生しなくても O(1) で現在状態を読める**ように
しています。

### 5-2. 使い方

```powershell
python -m backupkit inventory update --root "J:\0802-0807" --trigger manual
python -m backupkit inventory show --json
python -m backupkit inventory status --interval-hours 24
python -m backupkit inventory candidates --limit 20
python -m backupkit history show --limit 10
python -m backupkit history state
```

### 5-3. サイズと保全

- 履歴は 1 変更あたり数百バイト〜数 KB。日次 1 回なら 1 年で 1 MB 未満。
- ログは追記のみで自動削除しない（“重くしない”ため、全ファイル一覧を持たない）。
- 肥大化した場合は `changes.jsonl` を月次で別名保存し、`state.json` は残す
  （ローテーションは未実装。必要になったら追加する）。

---

## 6. 実装済み / 未実装

| 項目 | 状態 |
| --- | --- |
| 記録形式（inventory schema） | 実装済み |
| 状態ディレクトリ・原子的書込み・C:/S: と走査対象の拒否 | 実装済み |
| 更新トリガー（manual/startup/interval/scheduled/fs-change の記録） | 実装済み |
| 鮮度判定（`inventory status`、終了コード 2） | 実装済み |
| 記録からの候補下見（`inventory candidates`） | 実装済み |
| 差分計算と JSONL 履歴・O(1) 状態 | 実装済み |
| 常駐デーモン本体・スケジューラ登録・fs 監視 | **未実装（設計のみ）** |
| 履歴のローテーション | **未実装** |
| 削除 | `dedup delete`（承認ファイル必須）に委ねる。常駐は削除しない |
