#!/usr/bin/env python3
"""Parity gate for passage vectors computed outside the host (ADR-52).

usage: python3 scripts/embedding_parity.py --chunks CHUNKS --candidate OUT
           [--queries scripts/embedding_eval_queries.jsonl] [--tei URL]
           [--ref-cache FILE]

CHUNKS holds {"id", "book", "text"} per line, OUT is the out.jsonl of
scripts/colab_embed_job.py ({"digest", "embedding"}). The reference is the
local TEI embedder (`make dev backend`, http://127.0.0.1:8090) with the
production prompts. Exits 0 only when the candidate's cosine to the
reference clears the median, 1st percentile and minimum thresholds, and its
hit@3 on the query set (each query searched in its own book, a hit when one
of the top three passages holds the query's `expect` text) is at most 0.02
below the reference's.

Cosine thresholds come from the T4 spike in #255 (median 0.99978, minimum
0.99946): median >= 0.9995 and p1, minimum >= 0.999. The hit@3 check holds
the candidate to the reference, not to a fixed quality bar (the model's own
quality is ADR-49's): near-identical vectors still swap passages ranked 3rd
and 4th, so the 0.02 tolerance lets two of 100 queries cross that line. On
this set the reference scores 0.70.

scripts/embedding_eval_queries.jsonl targets three public domain books, each
query searched among that book's chunks. CHUNKS for the set is every chunk of
the three, as the worker's parse_epub cuts them (an upload in dev stores the
same chunks):
    War and Peace, Leo Tolstoy, trans. Louise and Aylmer Maude: Standard Ebooks
        epub (2,022 chunks)
    Pride and Prejudice, Jane Austen: Standard Ebooks epub (431 chunks)
    Azab dan Sengsara, Merari Siregar (Balai Pustaka 1920): Indonesian
        Wikisource, chapters Bab 1 to Bab 9 (136 chunks)
34 queries are English to the English books, 33 Indonesian to the English
books, 33 Indonesian to the Indonesian book; each `expect` occurs in exactly
one chunk of its book.

Standard library only.
"""
import argparse
import hashlib
import json
import math
import os
import sys
import urllib.request

MODEL = "onnx-community/embeddinggemma-300m-ONNX@5090578d9565bb06545b4552f76e6bc2c93e4a66/onnx/model_q4.onnx"
PASSAGE_PREFIX = "title: none | text: "
QUERY_PREFIX = "task: search result | query: "
TEI_BATCH = 16


def digest(text: str) -> str:
    """text_digest in python_worker/worker.py."""
    return hashlib.sha256(f"{MODEL}\n{PASSAGE_PREFIX}{text}".encode("utf-8")).hexdigest()


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def hit_at_3(queries: list[dict], query_vectors: list[list[float]], chunks: list[dict],
             vectors: dict[str, list[float]]) -> float:
    """Share of queries whose top three passages, within the query's book, hold its expect text."""
    hits = 0
    for query, qv in zip(queries, query_vectors):
        book = [c for c in chunks if c["book"] == query["book"]]
        ranked = sorted(book, key=lambda c: cosine(qv, vectors[c["id"]]), reverse=True)[:3]
        hits += any(query["expect"] in c["text"] for c in ranked)
    return hits / len(queries) if queries else 0.0


def verdict(cosines: list[float], hit_ref: float, hit_candidate: float, args) -> list[str]:
    """The failed conditions; empty means the gate passes."""
    failed = []
    for label, value, floor in (("median", percentile(cosines, 0.5), args.min_median),
                                ("p1", percentile(cosines, 0.01), args.min_p1),
                                ("min", min(cosines), args.min_cosine)):
        if not value >= floor:
            failed.append(f"cosine {label} {value:.5f} < {floor}")
    # The epsilon keeps 0.70 - 0.02 from landing a hair above 0.68 in floating point.
    if not hit_candidate >= hit_ref - args.hit_tolerance - 1e-9:
        failed.append(f"hit@3 {hit_candidate:.2f} more than {args.hit_tolerance} below the reference {hit_ref:.2f}")
    return failed


def tei(url: str, texts: list[str]) -> list[list[float]]:
    vectors = []
    for start in range(0, len(texts), TEI_BATCH):
        body = json.dumps({"inputs": texts[start : start + TEI_BATCH], "normalize": True, "truncate": True}).encode()
        request = urllib.request.Request(url.rstrip("/") + "/embed", data=body,
                                         headers={"content-type": "application/json"})
        with urllib.request.urlopen(request, timeout=600) as response:
            vectors.extend(json.load(response))
    return vectors


def read_jsonl(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def reference(chunks: list[dict], url: str, cache: str | None) -> dict[str, list[float]]:
    if cache and os.path.exists(cache):
        with open(cache, encoding="utf-8") as source:
            return json.load(source)
    vectors = dict(zip((c["id"] for c in chunks), tei(url, [PASSAGE_PREFIX + c["text"] for c in chunks])))
    if cache:
        with open(cache, "w", encoding="utf-8") as target:
            json.dump(vectors, target)
    return vectors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--chunks", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--queries", default=os.path.join(os.path.dirname(__file__), "embedding_eval_queries.jsonl"))
    parser.add_argument("--tei", default="http://127.0.0.1:8090")
    parser.add_argument("--ref-cache", help="reuse or store the TEI passage vectors here")
    parser.add_argument("--min-median", type=float, default=0.9995)
    parser.add_argument("--min-p1", type=float, default=0.999)
    parser.add_argument("--min-cosine", type=float, default=0.999)
    parser.add_argument("--hit-tolerance", type=float, default=0.02)
    args = parser.parse_args(argv)

    chunks = read_jsonl(args.chunks)
    by_digest = {row["digest"]: row["embedding"] for row in read_jsonl(args.candidate)}
    missing = [c["id"] for c in chunks if digest(c["text"]) not in by_digest]
    if missing:
        print(f"FAIL: {len(missing)} chunks have no candidate vector, first {missing[0]}")
        return 1
    candidate = {c["id"]: by_digest[digest(c["text"])] for c in chunks}
    ref = reference(chunks, args.tei, args.ref_cache)
    queries = [q for q in read_jsonl(args.queries) if any(c["book"] == q["book"] for c in chunks)]
    query_vectors = tei(args.tei, [QUERY_PREFIX + q["query"] for q in queries])

    cosines = [cosine(candidate[c["id"]], ref[c["id"]]) for c in chunks]
    hit_ref = hit_at_3(queries, query_vectors, chunks, ref)
    hit_candidate = hit_at_3(queries, query_vectors, chunks, candidate)
    failed = verdict(cosines, hit_ref, hit_candidate, args)

    print(f"passages {len(chunks)}, queries {len(queries)}")
    print(f"cosine vs TEI: median {percentile(cosines, 0.5):.5f}, p1 {percentile(cosines, 0.01):.5f}, "
          f"min {min(cosines):.5f}")
    print(f"hit@3: reference {hit_ref:.2f}, candidate {hit_candidate:.2f}")
    print("PASS" if not failed else "FAIL: " + "; ".join(failed))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
