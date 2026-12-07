# メタデータ振り分け（sort plan / 移動しない）

フォルダ内のファイルを **Exif 撮影日時・カメラ機種・動画のコンテナ/ファイル名**
から撮影日・カメラ別に分ける「案」を作る機能です。**移動・リネーム・コピーは
実装していません**（`safety.move_implemented=false`）。

- 実装: `backupkit/media.py`
- CLI: `backupctl sort plan --root PATH --dry-run [--json]`

---

## 1. 情報源と優先順位

| 優先 | 情報源 | 対象 | confidence |
| --- | --- | --- | --- |
| 1 | **Exif** `DateTimeOriginal` / `CreateDate` / `DateTime`、`Make` / `Model` | JPEG（APP1）、TIFF 系 RAW（ARW/CR2/CR3/NEF/RAF/RW2/DNG 等） | `high` |
| 2 | **コンテナ** `moov/mvhd` の creation_time（1904 起点 UTC） | MP4 / MOV / M4V / 3GP | `high` |
| 3 | **ファイル名** `20260503_160524`, `20260311_120610_*`, `A012_0424...` | 全ファイル | `medium` |
| 4 | **mtime** | 全ファイル（1980 年などの番兵値は不採用） | `low` |
| - | 不明 | `_undated` へ | `none` |

- Exif は自前の最小 TIFF パーサのみ（追加依存なし）。HEIC の Exif は未対応で、
  ファイル名 → mtime にフォールバックする。
- 動画の `mvhd` は先頭 64 MB までの `moov` を読み、`creation_time` を UTC として扱う。
- ファイル名の `A012_0424...` は年が無いため **mtime の年** を補い、
  `detail.filename_hint` にその旨を残す。
- 1980-01-02 のような番兵 mtime は日付に使わず `_undated` へ送る
  （`detail.mtime_suspicious`）。

---

## 2. 振り分け案の形

既定（`--by both`）は `年/YYYY-MM-DD/カメラ`:

```text
2026/2026-05-03/BMCC6K/A001.braw
2026/2026-05-03/Apple iPhone 17 Pro Max/IMG_0001.JPG
2026/2026-05-04/GoPro/GOPR0001.MP4
_undated/unknown/notes.txt
```

| `--by` | 形 |
| --- | --- |
| `both`（既定） | `<年>/<YYYY-MM-DD>/<カメラ>` |
| `date` | `<年>/<YYYY-MM-DD>` |
| `camera` | `<カメラ>` |

- カメラ名は Exif の Make/Model を優先。無ければファイル名・親フォルダの
  マーカー（`BMCC6K` / `S9` / `iPhone` / `FX3` / `GoPro`）、最後に拡張子
  （`.braw → BMCC6K` など）。
- フォルダ名に使えない文字は `_` に置換する。
- **ファイル名は変更しない。** 移動先フォルダだけを提案する。

---

## 3. CLI と JSON

```powershell
# 振り分け案を表示（Exif/コンテナも読む）
python -m backupkit sort plan --root "J:\0802-0807" --dry-run

# 高速な下見（ファイル名と mtime だけ）
python -m backupkit sort plan --root "J:\0802-0807" --no-metadata --json

# カメラ別だけ
python -m backupkit sort plan --root "J:\0802-0807" --by camera
```

JSON（`schema: backupkit.media-sort/v1`）の主なキー:

```text
ok / command / mode / schema / dry_run / roots / options
summary : files / dated / undated / bytes / folders / cameras /
          date_sources / files_skipped
groups  : folder / files / bytes / cameras / sources / samples
files   : path / size / taken_at / date / camera / source / confidence / detail
safety  : move_implemented=false / rename_implemented=false /
          dry_run_only=true / write_operations=[]
warnings
```

`safety.write_operations=[]` と `move_implemented=false` が、この機能が
ファイルを動かさないことの機械可読な表明です。

---

## 4. 制約と注意

- 対象は読み取り専用。Exif/コンテナを読むだけで、対象フォルダに書き込みません。
- 大量ファイルでは Exif 読み取りが支配的になる。まず `--no-metadata` で下見し、
  必要な範囲に `--max-files` を付けるのが安全。
- 撮影日時が無い素材（スクリーンショット、書き出し、1980 年 mtime）は
  `_undated` に寄せる。日付を推測して勝手に振り分けない。
- 同じ日・同じカメラのファイルが別フォルダに分かれることはない（案の段階）。
- **実際の移動を実装する場合も、所有者の承認とコピー検証（ハッシュ）を前提とする。**
  現時点では移動機能そのものが存在しない。
