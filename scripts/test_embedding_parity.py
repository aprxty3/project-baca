"""Unit tests for embedding_parity.py; stdlib only, no embedder needed.

python3 -m unittest scripts/test_embedding_parity.py
"""
import argparse
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import embedding_parity as parity  # noqa: E402

THRESHOLDS = argparse.Namespace(min_median=0.9995, min_p1=0.999, min_cosine=0.999, hit_tolerance=0.02)


def axis(i: int) -> list[float]:
    return [1.0 if j == i else 0.0 for j in range(4)]


class ParityTest(unittest.TestCase):
    chunks = [{"id": "a", "book": "A", "text": "the storm at sea"},
              {"id": "b", "book": "A", "text": "a quiet garden"},
              {"id": "c", "book": "A", "text": "letters from home"},
              {"id": "d", "book": "A", "text": "the old mill"},
              {"id": "e", "book": "B", "text": "the storm at sea"}]
    vectors = {"a": axis(0), "b": axis(1), "c": axis(2), "d": axis(3), "e": axis(1)}

    def test_hit_at_3_searches_only_the_query_book(self):
        queries = [{"book": "A", "expect": "storm"}, {"book": "B", "expect": "storm"}]
        # Query 1 points at the storm passage; query 2 points away, but book B has one chunk.
        self.assertEqual(parity.hit_at_3(queries, [axis(0), axis(0)], self.chunks, self.vectors), 1.0)
        # Pointing at "the old mill" side ranks storm fourth of four in book A.
        far = [[-1.0, 0.1, 0.2, 0.9]]
        self.assertEqual(parity.hit_at_3(queries[:1], far, self.chunks, self.vectors), 0.0)

    def test_the_gate_passes_only_when_every_condition_holds(self):
        good = [1.0] * 99 + [0.9993]
        self.assertEqual(parity.verdict(good, 0.88, 0.88, THRESHOLDS), [])
        self.assertTrue(parity.verdict([0.999] * 100, 0.9, 0.9, THRESHOLDS)[0].startswith("cosine median"))
        self.assertTrue(any("min" in f for f in parity.verdict([1.0] * 99 + [0.98], 0.9, 0.9, THRESHOLDS)))
        self.assertEqual(parity.verdict(good, 0.70, 0.68, THRESHOLDS), [])
        self.assertTrue(any("below the reference" in f for f in parity.verdict(good, 0.70, 0.67, THRESHOLDS)))
        self.assertTrue(parity.verdict(good, 0.70, float("nan"), THRESHOLDS))
        self.assertTrue(parity.verdict([float("nan")] * 3, 0.9, 0.9, THRESHOLDS))

    def test_digest_matches_the_worker(self):
        self.assertEqual(parity.digest("Call me Ishmael."),
                         "40c46fe8b413a84bea529de9b78ca6ff986f2d6d3fb4a7c7c360d89cfb5ba292")


if __name__ == "__main__":
    unittest.main()
