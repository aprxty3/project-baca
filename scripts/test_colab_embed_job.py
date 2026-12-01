"""Unit tests for colab_embed_job.py; stdlib only, no model needed.

python3 -m unittest scripts/test_colab_embed_job.py
"""
import io
import json
import math
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import colab_embed_job as job  # noqa: E402

MODEL = "onnx-community/embeddinggemma-300m-ONNX@5090578d9565bb06545b4552f76e6bc2c93e4a66/onnx/model_q4.onnx"
PREFIX = "title: none | text: "


def unit(seed: int) -> list[float]:
    vector = [0.0] * job.DIMENSIONS
    vector[seed % job.DIMENSIONS] = 1.0
    return vector


class PureTest(unittest.TestCase):
    def test_digest_matches_the_worker(self):
        # text_digest("Call me Ishmael.") in python_worker/worker.py.
        self.assertEqual(job.digest(MODEL, PREFIX, "Call me Ishmael."),
                         "40c46fe8b413a84bea529de9b78ca6ff986f2d6d3fb4a7c7c360d89cfb5ba292")

    def test_a_text_that_does_not_match_its_digest_is_refused(self):
        good = {"digest": job.digest(MODEL, PREFIX, "a"), "text": "a"}
        job.check_digests([good], MODEL, PREFIX)
        for row, prefix in (({"digest": good["digest"], "text": "b"}, PREFIX), (good, "title: none | text:")):
            with self.assertRaises(job.JobError) as caught:
                job.check_digests([row], MODEL, prefix)
            self.assertEqual(caught.exception.code, job.EXIT_DIGEST)

    def test_batches_cover_every_index_once_shortest_first(self):
        texts = ["x" * n for n in (5, 1, 70, 3)] * 20
        groups = job.batches(texts, size=32)
        self.assertEqual(sorted(i for g in groups for i in g), list(range(len(texts))))
        self.assertEqual([len(g) for g in groups], [32, 32, 16])
        lengths = [len(texts[i]) for g in groups for i in g]
        self.assertEqual(lengths, sorted(lengths))

    def test_vectors_must_be_768_finite_and_unit(self):
        job.check_vector(unit(0))
        job.check_vector([v * 1.009 for v in unit(1)])
        for bad in (unit(0)[:767], [math.nan] + unit(0)[1:], [v * 1.02 for v in unit(2)], [0.0] * 768):
            with self.assertRaises(job.JobError) as caught:
                job.check_vector(bad)
            self.assertEqual(caught.exception.code, job.EXIT_VECTOR)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.texts = [f"passage {n} " + "w" * n for n in range(40)]
        with open(f"{self.dir}/in.jsonl", "w", encoding="utf-8") as f:
            for text in self.texts:
                f.write(json.dumps({"digest": job.digest(MODEL, PREFIX, text), "text": text}) + "\n")
        with open(f"{self.dir}/canaries.jsonl", "w", encoding="utf-8") as f:
            f.write(json.dumps({"text": "canary one"}) + "\n" + json.dumps({"text": "canary two"}) + "\n")
        self.env = {"EMBED_WORKDIR": self.dir, "MODEL_DIR": "/unused", "EMBED_MODEL": MODEL,
                    "EMBED_PREFIX": PREFIX, "EMBED_PROVIDER": "cpu"}
        self.seen = []

    def fake_embedder(self, _model_dir, _provider):
        def embed(texts):
            self.seen.extend(texts)
            return [unit(len(text)) for text in texts]
        return embed, "CPUExecutionProvider"

    def main(self, env=None, embedder=None):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env or self.env, clear=True), \
             mock.patch.object(job, "embedder", embedder or self.fake_embedder), redirect_stdout(out):
            code = job.main()
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def test_writes_every_vector_by_digest_and_the_canaries_in_order(self):
        code, lines = self.main()
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1]["count"], 40)
        self.assertEqual(lines[-2], {"done": 42, "total": 42})
        self.assertTrue(all(t.startswith(PREFIX) for t in self.seen))
        with open(f"{self.dir}/out.jsonl", encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual([r["digest"] for r in rows], [job.digest(MODEL, PREFIX, t) for t in self.texts])
        self.assertEqual([r["embedding"] for r in rows], [unit(len(PREFIX + t)) for t in self.texts])
        with open(f"{self.dir}/canaries_out.json", encoding="utf-8") as f:
            self.assertEqual(json.load(f), [unit(len(PREFIX + "canary one")), unit(len(PREFIX + "canary two"))])
        self.assertEqual(sorted(os.listdir(self.dir)), ["canaries.jsonl", "canaries_out.json", "in.jsonl", "out.jsonl"])

    def test_a_wrong_prefix_exits_3_and_writes_nothing(self):
        code, lines = self.main({**self.env, "EMBED_PREFIX": "query: "})
        self.assertEqual((code, lines[-1]["ok"]), (job.EXIT_DIGEST, False))
        self.assertEqual(self.seen, [])
        self.assertFalse(os.path.exists(f"{self.dir}/out.jsonl"))

    def test_a_bad_vector_exits_5_and_writes_nothing(self):
        def broken(_model_dir, _provider):
            return (lambda texts: [unit(0)[:10] for _ in texts]), "CPUExecutionProvider"
        code, _ = self.main(embedder=broken)
        self.assertEqual(code, job.EXIT_VECTOR)
        self.assertFalse(os.path.exists(f"{self.dir}/out.jsonl"))

    def test_missing_cuda_exits_4(self):
        def no_gpu(_model_dir, _provider):
            raise job.JobError(job.EXIT_PROVIDER, "CUDA asked for, CPUExecutionProvider active")
        code, _ = self.main({**self.env, "EMBED_PROVIDER": "cuda"}, no_gpu)
        self.assertEqual(code, job.EXIT_PROVIDER)

    def test_missing_model_setting_exits_2(self):
        env = dict(self.env)
        del env["EMBED_MODEL"]
        code, _ = self.main(env)
        self.assertEqual(code, job.EXIT_SETTING)


if __name__ == "__main__":
    unittest.main()
