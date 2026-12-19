#!/usr/bin/env python3
"""v9 と v11 の DB の blocks 表を全ブロック照合し、公開用の結果を書き出す。

使い方（DB のあるサーバーで。DB は読み取り専用で開くので、ノードは動かしたままでよい）:
  python3 compare_full.py --v9 <v9 の monaparty.db> --v11 <v11 の DB> --out ./result

比べるもの: 同じ block_index の block_hash・ledger_hash・txlist_hash（messages_hash は使わない）。
ledger_hash・txlist_hash は前のブロックの値を含む連鎖なので、あるブロックで一致すれば
それ以前の全ブロックの台帳も一致している。区切りの値は、誰でも自分の DB と突き合わせられる。

書き出すもの（--out）:
  summary.json      範囲・件数・一致数・不一致数・最初の不一致・両 DB の先端・実行時刻
  checkpoints.csv   --step（既定 10000）ごとと最後のブロックの block_index,block_hash,ledger_hash,txlist_hash
  mismatches.csv    違ったブロック（最大 1000 行。無ければ見出しだけ）
終了コード: 0=全部一致, 1=不一致あり, 2=比べられるブロックが無い
"""
import argparse
import csv
import datetime
import json
import os
import sqlite3
import sys

COLS = ("block_hash", "ledger_hash", "txlist_hash")


def open_ro(path):
    if not os.path.isfile(path):
        sys.exit(f"DB が見つかりません: {path}")
    return sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True)


def bounds(db):
    lo, hi = db.execute(
        "SELECT MIN(block_index), MAX(block_index) FROM blocks WHERE ledger_hash IS NOT NULL"
    ).fetchone()
    return lo, hi


def hexify(v):
    """v11 はハッシュを BLOB（バイト列）、v9 は 16 進の文字列で持つ。小文字の 16 進にそろえる。"""
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    return v.lower() if isinstance(v, str) else v


def rows(db, lo, hi):
    cur = db.execute(
        "SELECT block_index, block_hash, ledger_hash, txlist_hash FROM blocks "
        "WHERE block_index BETWEEN ? AND ? ORDER BY block_index",
        (lo, hi),
    )
    return ((r[0], *(hexify(x) for x in r[1:])) for r in cur)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--v9", required=True)
    p.add_argument("--v11", required=True)
    p.add_argument("--out", default="result")
    p.add_argument("--step", type=int, default=10000)
    p.add_argument("--confirmations", type=int, default=6,
                   help="両方の先端からこの数だけ手前までを比べる（reorg の揺れを避ける）")
    a = p.parse_args()

    v9, v11 = open_ro(a.v9), open_ro(a.v11)
    lo9, hi9 = bounds(v9)
    lo11, hi11 = bounds(v11)
    if lo9 is None or lo11 is None:
        print("ledger_hash の入ったブロックがありません"); return 2
    lo = max(lo9, lo11)
    hi = min(hi9, hi11) - a.confirmations
    if hi < lo:
        print("比べられるブロックがありません"); return 2

    os.makedirs(a.out, exist_ok=True)
    compared = matched = mismatched = 0
    missing = []
    first_bad = None
    checkpoints, bad_rows = [], []
    it9, it11 = rows(v9, lo, hi), rows(v11, lo, hi)
    r9, r11 = next(it9, None), next(it11, None)
    while r9 is not None or r11 is not None:
        if r11 is None or (r9 is not None and r9[0] < r11[0]):
            missing.append(("v11", r9[0])); r9 = next(it9, None); continue
        if r9 is None or r11[0] < r9[0]:
            missing.append(("v9", r11[0])); r11 = next(it11, None); continue
        idx = r9[0]
        compared += 1
        if r9[1:] == r11[1:]:
            matched += 1
        else:
            mismatched += 1
            first_bad = first_bad or idx
            if len(bad_rows) < 1000:
                bad_rows.append([idx, *r9[1:], *r11[1:]])
        if idx % a.step == 0 or idx == hi:
            checkpoints.append([idx, *r11[1:]])
        if compared % 500000 == 0:
            print(f"  … {idx}（{compared:,} ブロック）", file=sys.stderr)
        r9, r11 = next(it9, None), next(it11, None)

    with open(os.path.join(a.out, "checkpoints.csv"), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["block_index", *COLS])
        w.writerows(checkpoints)
    with open(os.path.join(a.out, "mismatches.csv"), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["block_index", *(f"v9_{c}" for c in COLS), *(f"v11_{c}" for c in COLS)])
        w.writerows(bad_rows)
    summary = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "range": {"from": lo, "to": hi},
        "confirmations": a.confirmations,
        "compared": compared,
        "matched": matched,
        "mismatched": mismatched,
        "first_mismatch": first_bad,
        "missing": {"in_v9": sum(1 for s, _ in missing if s == "v9"),
                    "in_v11": sum(1 for s, _ in missing if s == "v11")},
        "tips": {"v9": hi9, "v11": hi11},
        "compared_columns": list(COLS),
    }
    with open(os.path.join(a.out, "summary.json"), "w") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if mismatched or missing:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
