#!/usr/bin/env python3
"""v9（公開 counterblock）と v11（公開 API v2）の台帳のハッシュを、前回の続きから照合して記録する。

GitHub Actions で毎日動かす（.github/workflows/witness.yml）。手元でも動く（Python 3.9 以上、標準ライブラリだけ）:
  python3 scripts/witness.py            # リポジトリの直下で
  python3 scripts/witness.py --dry-run  # 書き込まずに結果だけ表示

照合のしかた:
- 比べるのは block_hash・ledger_hash・txlist_hash（messages_hash は使わない）。ledger_hash・txlist_hash は前のブロックの値を
  含む連鎖なので、あるブロックで一致すれば、それ以前の台帳もすべて一致している。
- 両方の先端から CONFIRMATIONS（6）ブロック手前までだけを比べる（再編成の揺れを避ける）。
- 公開ノードは一時的に失敗したり、おかしな値を返したりする。要求の失敗は間隔を空けて最大 3 回やり直す。
  値が違って見えたら、RECHECK_WAIT 秒おいて 2 回取り直し、それでも同じときだけ「不一致」として記録する。
- v9 に届かない・追いついていないときは、照合できたところまでを記録し、残りは次の回に続きから照合する（抜けを作らない）。

書き込むもの（リポジトリの直下）:
  state.json       最後に一致を確かめたブロックとそのハッシュ、累計の件数、最後の回の状態
  log.csv          回ごとの記録（範囲・件数・状態・両方の先端）
  checkpoints.csv  10,000 ブロックごとのハッシュ（既存の行に足す）
  mismatches.csv   確定した不一致（既存の行に足す。見つけた時刻は log.csv）
終了コード: 0=一致（または照合できたところまで一致）、1=不一致を確定、2=設定や記録の誤り
GitHub Actions では、$GITHUB_OUTPUT に status・summary・mismatch を書く。
"""
import argparse
import csv
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

V9_URL = os.environ.get("WITNESS_V9_URL", "https://monapa.electrum-mona.org/_api")
V11_URL = os.environ.get("WITNESS_V11_URL", "https://mb.monachaya.party").rstrip("/")
CONFIRMATIONS = 6
BATCH = 249  # counterblock の get_blocks の上限
MAX_BLOCKS_PER_RUN = 20000
V9_INTERVAL = 3.5  # 公開 counterblock は 20 回/分
V11_INTERVAL = 1.2  # monapablock の API v2 は 30 回/30 秒
RETRIES = 3
RETRY_WAITS = (10, 30, 60)
RECHECK_WAIT = int(os.environ.get("WITNESS_RECHECK_WAIT", "120"))
TIMEOUT = 60
CHECKPOINT_STEP = 10000
COLS = ("block_hash", "ledger_hash", "txlist_hash")
UA = "monaparty-ledger-witness/1 (+https://github.com/namuyan/monaparty-ledger-witness)"

_last_call = {"v9": 0.0, "v11": 0.0}


class FetchError(Exception):
    pass


def pace(kind):
    wait = (V9_INTERVAL if kind == "v9" else V11_INTERVAL) - (time.monotonic() - _last_call[kind])
    if wait > 0:
        time.sleep(wait)
    _last_call[kind] = time.monotonic()


def http_json(kind, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for attempt in range(RETRIES):
        pace(kind)
        req = urllib.request.Request(url, data=data, headers={
            "content-type": "application/json", "accept": "application/json", "user-agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                parsed = json.loads(r.read().decode())
            if isinstance(parsed, dict) and parsed.get("error") not in (None, ""):
                raise FetchError(f"{kind}: {str(parsed['error'])[:200]}")
            return parsed
        except (urllib.error.URLError, TimeoutError, ValueError, FetchError, OSError) as e:
            last = e
            print(f"  {kind} の要求に失敗（{attempt + 1}/{RETRIES}）: {e}", file=sys.stderr)
            if attempt + 1 < RETRIES:
                time.sleep(RETRY_WAITS[attempt])
    raise FetchError(f"{kind}: {last}")


def hexify(v):
    if isinstance(v, str):
        return v.lower()
    return v


def norm(b):
    return (int(b["block_index"]), *(hexify(b.get(c)) for c in COLS))


def v9_tip():
    r = http_json("v9", V9_URL, {"jsonrpc": "2.0", "id": 0, "method": "proxy_to_counterpartyd",
                                 "params": {"method": "get_running_info", "params": {}}})
    last = (r.get("result") or {}).get("last_block")
    if not last:
        raise FetchError("v9: get_running_info に last_block が無い")
    return int(last["block_index"])


def v11_tip():
    r = http_json("v11", f"{V11_URL}/v2/blocks/last")
    return int(r["result"]["block_index"])


def v9_blocks(lo, hi):
    r = http_json("v9", V9_URL, {"jsonrpc": "2.0", "id": 0, "method": "proxy_to_counterpartyd",
                                 "params": {"method": "get_blocks",
                                            "params": {"block_indexes": list(range(lo, hi + 1))}}})
    rows = r.get("result")
    if not isinstance(rows, list):
        raise FetchError("v9: get_blocks の結果がリストでない")
    return {x[0]: x for x in map(norm, rows)}


def v11_blocks(lo, hi):
    r = http_json("v11", f"{V11_URL}/v2/blocks?cursor={hi}&limit={hi - lo + 1}")
    rows = r.get("result")
    if not isinstance(rows, list):
        raise FetchError("v11: /v2/blocks の結果がリストでない")
    return {x[0]: x for x in map(norm, rows) if lo <= x[0] <= hi}


def compare(lo, hi):
    """lo..hi を比べる。(一致した最後の高さ, 理由, 違ったブロックの (v9, v11) または None) を返す。"""
    a, b = v9_blocks(lo, hi), v11_blocks(lo, hi)
    last = lo - 1
    for i in range(lo, hi + 1):
        x, y = a.get(i), b.get(i)
        if x is None or y is None:
            return last, ("v9 に無い" if x is None else "v11 に無い") + f"（{i}）", None
        if x[1] != y[1]:
            return last, f"ブロックハッシュが違う（{i}。再編成か、片方が別のチェーン）", None
        if not all(x[1:]) or not all(y[1:]):
            return last, f"ハッシュが空（{i}）", None
        if x[1:] != y[1:]:
            return last, f"台帳のハッシュが違う（{i}）", (x, y)
        last = i
    return last, None, None


def load_state(root):
    p = os.path.join(root, "state.json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    # 初回: 手元の DB での全ブロック照合（summary.json・checkpoints.csv）の続きから
    with open(os.path.join(root, "summary.json")) as f:
        s = json.load(f)
    if s.get("mismatched") != 0:
        sys.exit("summary.json に不一致がある。初回の記録を確かめてください")
    with open(os.path.join(root, "checkpoints.csv")) as f:
        rows = list(csv.DictReader(f))
    last = rows[-1]
    if int(last["block_index"]) != s["range"]["to"]:
        sys.exit("checkpoints.csv の最後の行が summary.json の範囲の終わりと違う")
    return {
        "first_block": s["range"]["from"],
        "last_verified": {"block_index": int(last["block_index"]), **{c: last[c] for c in COLS}},
        "compared_total": s["compared"],
        "baseline": {"source": "summary.json", "generated_at": s["generated_at"]},
        "status": "ok",
        "open_mismatch": None,
    }


def append_csv(path, header, rows):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        if new:
            w.writerow(header)
        w.writerows(rows)


def output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a") as f:
        for k, v in kv.items():
            f.write(f"{k}={v}\n")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--root", default=".")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--max-blocks", type=int, default=MAX_BLOCKS_PER_RUN)
    a = p.parse_args()

    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    state = load_state(a.root)
    start = state["last_verified"]["block_index"] + 1
    t9 = t11 = None
    status, note = "ok", ""
    verified_to = start - 1
    checkpoints, mismatch_rows = [], []
    try:
        t11 = v11_tip()
        t9 = v9_tip()
        hi = min(t9, t11) - CONFIRMATIONS
        hi = min(hi, start - 1 + a.max_blocks)
        lo = start
        retried = 0
        while lo <= hi:
            end = min(lo + BATCH - 1, hi)
            last, reason, bad = compare(lo, end)
            if bad is not None:
                # 公開ノードの一時的な不調かもしれない。間をおいて 2 回取り直す
                i = bad[0][0]
                still = True
                for k in range(2):
                    print(f"  {reason}: {RECHECK_WAIT} 秒後に取り直す（{k + 1}/2）", file=sys.stderr)
                    time.sleep(RECHECK_WAIT)
                    l2, r2, b2 = compare(i, i)
                    if b2 is None:
                        still = False
                        break
                if not still:
                    retried += 1
                    if retried <= 2:
                        continue  # 一時的な食い違いだった。同じ範囲をもう一度
                    status, note = "partial", f"{reason}。取り直すと一致するが、範囲を比べ直すとまた違う"
                    verified_to = last
                    break
                x, y = bad
                mismatch_rows.append([i, *x[1:], *y[1:]])
                status = "mismatch"
                note = f"block {i} で台帳のハッシュが v9 と違う"
                verified_to = last
                break
            for i in range(lo, last + 1):
                if i % CHECKPOINT_STEP == 0:
                    checkpoints.append(i)
            verified_to = last
            if reason is not None:
                status, note = "partial", reason
                break
            lo = end + 1
            retried = 0
            if status == "ok" and abs(t9 - t11) > CONFIRMATIONS:
                # 比べた範囲は一致したが、片方が遅れていて先端までは確かめられていない
                behind, ahead = ("v9", "v11") if t9 < t11 else ("v11", "v9")
                status, note = "partial", f"{behind} が {ahead} より {abs(t9 - t11)} ブロック遅れている"
    except FetchError as e:
        status = "partial" if verified_to >= start else "unreachable"
        note = str(e)[:300]

    # 一致を確かめた最後のブロックのハッシュ（v11 の値。照合済みなので v9 と同じ）
    last_row = state["last_verified"]
    cp_rows = []
    if verified_to >= start:
        want = sorted(set(checkpoints + [verified_to]))
        got = {}
        for i in want:
            try:
                got.update(v11_blocks(i, i))
            except FetchError as e:
                print(f"  チェックポイントのハッシュを取れない（{i}）: {e}", file=sys.stderr)
        cp_rows = [[i, *got[i][1:]] for i in checkpoints if i in got]
        if verified_to in got:
            last_row = {"block_index": verified_to, **dict(zip(COLS, got[verified_to][1:]))}
        else:
            verified_to = last_row["block_index"]  # ハッシュを書けないなら進めない

    compared = max(0, last_row["block_index"] - (start - 1))
    if status == "mismatch":
        open_mismatch = state.get("open_mismatch") or mismatch_rows[0][0]
    elif compared > 0:
        open_mismatch = None  # 不一致だったブロックを越えて一致した（直して reparse された）
    else:
        open_mismatch = state.get("open_mismatch")
    state.update({
        "last_verified": last_row,
        "compared_total": state["compared_total"] + compared,
        "status": status,
        "note": note,
        "updated_at": now,
        "tips": {"v9": t9, "v11": t11},
        "open_mismatch": open_mismatch,
    })
    summary = (f"{start}–{last_row['block_index']} の {compared} ブロックが一致" if compared
               else "新しく照合できたブロックなし")
    if status != "ok":
        summary += f"（{status}: {note}）"
    elif note:
        summary += f"（{note}）"
    print(summary)
    print(json.dumps(state, ensure_ascii=False, indent=2))

    if not a.dry_run:
        with open(os.path.join(a.root, "state.json"), "w") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")
        append_csv(os.path.join(a.root, "log.csv"),
                   ["run_at", "from", "to", "compared", "status", "v9_tip", "v11_tip", "note"],
                   [[now, start if compared else "", last_row["block_index"] if compared else "",
                     compared, status, t9 or "", t11 or "", note]])
        if cp_rows:
            append_csv(os.path.join(a.root, "checkpoints.csv"), ["block_index", *COLS], cp_rows)
        if mismatch_rows:
            append_csv(os.path.join(a.root, "mismatches.csv"),
                       ["block_index", *(f"v9_{c}" for c in COLS), *(f"v11_{c}" for c in COLS)],
                       mismatch_rows)
    output(status=status, summary=summary, mismatch="true" if status == "mismatch" else "false",
           mismatch_block=state["open_mismatch"] or "")
    return 1 if status == "mismatch" else 0


if __name__ == "__main__":
    sys.exit(main())
