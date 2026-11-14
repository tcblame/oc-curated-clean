import tempfile
import unittest
from pathlib import Path

import 做法记录 as strategies


class StrategyRecordTests(unittest.TestCase):
    def test_attempt_verdict_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            strategies.record_attempt(root, task="S900.a", version="v001", panels=4, route="整页一次",
                                      refs=["身份"], writing="zh-comic-v1", ai="未过")
            strategies.record_attempt(root, task="S900.a", version="v002", panels=2, route="两格一张",
                                      refs=["身份", "服装", "画风"], writing="zh-comic-v1", ai="通过")
            strategies.record_attempt(root, task="S900.b", version="v001", panels=2, route="两格一张",
                                      refs=["画风", "服装", "身份"], writing="zh-comic-v1", ai="通过")
            strategies.record_verdict(root, task="S900.a", version="v002", user="认可")
            strategies.record_feedback(root, {"task_id": "S900.b", "version": "v001"}, "mixed")
            # 没被“记”过的尝试不补造做法
            self.assertIsNone(strategies.record_verdict(root, task="S900.x", version="v001", user="退回"))
            rows = strategies.stats(root)
            self.assertEqual(rows[0]["route"], "两格一张")
            self.assertEqual(rows[0]["refs"], "+".join(sorted(["身份", "服装", "画风"])))
            self.assertEqual(rows[0]["count"], 2)
            self.assertEqual(rows[0]["user_rate"], 0.75)
            self.assertIsNone(rows[1]["user_rate"])

    def test_later_verdict_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            strategies.record_attempt(root, task="S900.a", version="v001", panels=1, route="单格",
                                      refs=[], writing="zh-comic-v1", ai="通过")
            strategies.record_verdict(root, task="S900.a", version="v001", user="退回")
            strategies.record_verdict(root, task="S900.a", version="v001", user="认可")
            self.assertEqual(strategies.attempts(root)[("S900.a", "v001")]["user"], "认可")
            with self.assertRaises(ValueError):
                strategies.record_attempt(root, task="S900.a", version="v002", panels=1, route="单格",
                                          refs=[], writing="x", ai="好")


if __name__ == "__main__":
    unittest.main()
