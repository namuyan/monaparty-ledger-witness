"""scripts/witness.py のテスト（ネットワークを使わない）。 python3 -m unittest discover -s tests"""
import csv
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("witness", os.path.join(ROOT, "scripts", "witness.py"))
witness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(witness)

START = 1000  # 初回の記録の最後のブロック


def h(tag, i):
    return f"{tag}{i:x}".ljust(64, "0")


def row(i, tag=""):
    return (i, h("b", i), h("l" + tag, i), h("t", i))


class Fake:
    """v9・v11 の公開 API の代わり。テストごとに中身を変える。"""

    def __init__(self, tip=1300):
        self.tip9 = self.tip11 = tip
        self.v9_bad = set()  # 台帳のハッシュが違って返るブロック
        self.v9_bad_times = None  # None=ずっと違う、n=最初の n 回だけ違う
        self.v9_down = False
        self.calls = 0

    def v9_tip(self):
        if self.v9_down:
            raise witness.FetchError("v9: down")
        return self.tip9

    def v11_tip(self):
        return self.tip11

    def v9_blocks(self, lo, hi):
        if self.v9_down:
            raise witness.FetchError("v9: down")
        self.calls += 1
        bad = self.v9_bad_times is None or self.calls <= self.v9_bad_times
        return {i: row(i, "x" if (bad and i in self.v9_bad) else "") for i in range(lo, min(hi, self.tip9) + 1)}

    def v11_blocks(self, lo, hi):
        return {i: row(i) for i in range(lo, min(hi, self.tip11) + 1)}


class WitnessTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        with open(os.path.join(self.dir, "summary.json"), "w") as f:
            json.dump({"generated_at": "2026-12-19T00:00:00+00:00", "range": {"from": 1, "to": START},
                       "compared": START, "mismatched": 0}, f)
        with open(os.path.join(self.dir, "checkpoints.csv"), "w", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["block_index", *witness.COLS])
            w.writerow(row(START)[0:1] + row(START)[1:])
        with open(os.path.join(self.dir, "mismatches.csv"), "w") as f:
            f.write("block_index,v9_block_hash,v9_ledger_hash,v9_txlist_hash,"
                    "v11_block_hash,v11_ledger_hash,v11_txlist_hash\n")
        self.fake = Fake()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def run_once(self, max_blocks=100000):
        f = self.fake
        with mock.patch.multiple(witness, v9_tip=f.v9_tip, v11_tip=f.v11_tip, v9_blocks=f.v9_blocks,
                                 v11_blocks=f.v11_blocks, CHECKPOINT_STEP=100), \
                mock.patch.object(witness.time, "sleep"), \
                mock.patch.object(sys, "argv", ["witness.py", "--root", self.dir, "--max-blocks", str(max_blocks)]), \
                mock.patch("sys.stdout"):
            code = witness.main()
        with open(os.path.join(self.dir, "state.json")) as fh:
            return code, json.load(fh)

    def lines(self, name):
        with open(os.path.join(self.dir, name)) as fh:
            return list(csv.DictReader(fh))

    def test_continues_from_the_baseline(self):
        code, s = self.run_once()
        self.assertEqual(code, 0)
        self.assertEqual(s["status"], "ok")
        self.assertEqual(s["last_verified"]["block_index"], 1300 - witness.CONFIRMATIONS)
        self.assertEqual(s["compared_total"], START + 294)
        self.assertEqual([r["block_index"] for r in self.lines("checkpoints.csv")], ["1000", "1100", "1200"])
        self.assertEqual(self.lines("log.csv")[0]["compared"], "294")
        # 次の回は続きから
        self.fake.tip9 = self.fake.tip11 = 1350
        code, s = self.run_once()
        self.assertEqual(s["last_verified"]["block_index"], 1344)
        self.assertEqual(self.lines("log.csv")[1]["from"], "1295")

    def test_transient_wrong_answer_is_not_recorded(self):
        self.fake.v9_bad = {1100}
        self.fake.v9_bad_times = 1  # 最初の 1 回だけおかしな値
        code, s = self.run_once()
        self.assertEqual(code, 0)
        self.assertEqual(s["status"], "ok")
        self.assertEqual(self.lines("mismatches.csv"), [])

    def test_mismatch_is_recorded_after_rechecks_and_resolved_later(self):
        self.fake.v9_bad = set(range(1100, 2000))  # 連鎖するので以降ずっと違う
        code, s = self.run_once()
        self.assertEqual(code, 1)
        self.assertEqual(s["status"], "mismatch")
        self.assertEqual(s["last_verified"]["block_index"], 1099)
        self.assertEqual(s["open_mismatch"], 1100)
        m = self.lines("mismatches.csv")
        self.assertEqual(m[0]["block_index"], "1100")
        self.assertNotEqual(m[0]["v9_ledger_hash"], m[0]["v11_ledger_hash"])
        # 次の回も 1100 から。直して reparse された
        self.fake.v9_bad = set()
        code, s = self.run_once()
        self.assertEqual(code, 0)
        self.assertEqual(s["status"], "ok")
        self.assertIsNone(s["open_mismatch"])
        self.assertEqual(self.lines("log.csv")[1]["from"], "1100")

    def test_unreachable_records_nothing_new(self):
        self.fake.v9_down = True
        code, s = self.run_once()
        self.assertEqual(code, 0)
        self.assertEqual(s["status"], "unreachable")
        self.assertEqual(s["last_verified"]["block_index"], START)
        self.assertEqual(s["compared_total"], START)

    def test_v9_behind_compares_what_it_has(self):
        self.fake.tip9 = 1050
        code, s = self.run_once()
        self.assertEqual(s["last_verified"]["block_index"], 1050 - witness.CONFIRMATIONS)
        self.assertIn("遅れている", s["note"])
        self.assertEqual(s["status"], "partial")
        self.assertIn("v9 が v11 より 250 ブロック遅れている", s["note"])

    def test_v11_stopped_is_not_ok(self):
        self.run_once()  # 1294 まで照合
        self.fake.tip9 = 1676  # v11 は 1300 で止まったまま
        code, s = self.run_once()
        self.assertEqual(code, 0)
        self.assertEqual(s["status"], "partial")
        self.assertIn("v11 が v9 より 376 ブロック遅れている", s["note"])
        self.assertEqual(self.lines("log.csv")[1]["compared"], "0")
        # 復旧したら続きから照合して ok に戻る
        self.fake.tip11 = 1676
        code, s = self.run_once()
        self.assertEqual(s["status"], "ok")
        self.assertEqual(s["note"], "")
        self.assertEqual(self.lines("log.csv")[2]["from"], "1295")

    def test_small_lag_is_ok(self):
        self.fake.tip9 = 1300 + witness.CONFIRMATIONS
        code, s = self.run_once()
        self.assertEqual(s["status"], "ok")

    def test_max_blocks(self):
        code, s = self.run_once(max_blocks=50)
        self.assertEqual(s["last_verified"]["block_index"], START + 50)


if __name__ == "__main__":
    unittest.main()
