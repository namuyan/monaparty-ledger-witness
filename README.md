# monaparty-ledger-witness

Monaparty の **v9**（いま動いている counterparty-lib 系）と **v11**（counterparty-core v11 系へのアップデート版）の台帳が同じであることを、毎日照合して記録するリポジトリです。**非公式**の記録で、Monaparty の運営とは関係ありません。

最新の状態は [`state.json`](state.json)、回ごとの記録は [`log.csv`](log.csv) にあります。

## 何を比べているか

Monaparty の各ブロックには、そのブロックまでの台帳を表すハッシュがあります。

| 列 | 内容 |
|---|---|
| `block_hash` | Monacoin のブロックのハッシュ（同じブロックを比べていることの確認） |
| `ledger_hash` | 台帳（残高・発行・注文などの変化）のハッシュ |
| `txlist_hash` | そのブロックで解釈した取引の一覧のハッシュ |

`ledger_hash` と `txlist_hash` は前のブロックの値を含む連鎖になっています。あるブロックで一致すれば、それ以前の台帳もすべて一致しています。

移行期間中は **v9 を参照実装** とします。違いが出たら v11 側の誤りとして原因を調べ、直して reparse します。

## 記録

| ファイル | 内容 |
|---|---|
| `summary.json` | 初回の全ブロック照合（2026-12-19、手元の v9・v11 の DB）。1,158,585〜4,185,839 の 3,027,255 ブロックが一致 |
| `checkpoints.csv` | 10,000 ブロックごとのハッシュ（照合済み）。毎日の照合で行が増える |
| `state.json` | 最後に一致を確かめたブロックとそのハッシュ、累計、最後の回の状態 |
| `log.csv` | 回ごとの範囲・件数・状態（`ok`・`partial`・`unreachable`・`mismatch`）・両方の先端 |
| `mismatches.csv` | 確定した不一致（無ければ見出しだけ） |

## 毎日の照合（GitHub Actions）

[`.github/workflows/witness.yml`](.github/workflows/witness.yml) が毎日 21:23 UTC に [`scripts/witness.py`](scripts/witness.py) を動かし、結果をコミットします。照合は GitHub 上で行い、コードも実行の記録も公開されています。秘密の値は使いません。

- **v9:** `https://monapa.electrum-mona.org/_api`（公開 counterblock の `get_blocks`。20 回/分に収まるように間を空ける）
- **v11:** `https://mb.monachaya.party`（API v2 の `/v2/blocks`）
- **比べる範囲:** 前回の続きから、両方の先端の 6 ブロック手前まで（再編成の揺れを避ける）。
- **公開ノードの一時的な不調:** 要求の失敗は間隔を空けて最大 3 回やり直します。値が違って見えたら 2 分おいて 2 回取り直し、それでも同じときだけ不一致として記録します。v9 に届かない・追いついていないときは、照合できたところまでを記録し、次の回に続きから照合します。
- **不一致を確定したとき:** `mismatches.csv` に記録し、`mismatch` ラベルの Issue を立てます。原因と修正の経過はその Issue に残します。

## 自分で確かめる

### 自分の DB で（全ブロック）

v9 と v11 のノードを持っていれば、[`scripts/compare_full.py`](scripts/compare_full.py) で同じ照合を再現できます（Python 3、標準ライブラリだけ。DB は読み取り専用で開きます）。

```sh
python3 scripts/compare_full.py --v9 <v9 の DB> --v11 <v11 の DB> --out ./result
```

`result/checkpoints.csv` がこのリポジトリの `checkpoints.csv` と同じ値なら、同じ台帳を持っています。片方のノードだけでも、自分の DB の `blocks` 表と `checkpoints.csv` を突き合わせれば確かめられます（v11 の DB はハッシュを BLOB で持つので、16 進にしてから比べてください）。

### 公開 API で（続きから）

```sh
python3 scripts/witness.py --dry-run
```

`state.json` の続きから照合し、書き込まずに結果だけ表示します。

## テスト

```sh
python3 -m unittest discover -s tests
```
