"""Passage embedding job for a Colab VM or a CPU host (ADR-52).

usage: EMBED_MODEL=<lease model> EMBED_PREFIX=<lease prefix> EMBED_PROVIDER=cuda|cpu \
       python colab_embed_job.py

Reads $EMBED_WORKDIR/in.jsonl ({"digest", "text"} per line) and
canaries.jsonl ({"text"} per line), embeds them with the pinned model in
$MODEL_DIR (scripts/fetch_embedding_model.sh), and writes out.jsonl
({"digest", "embedding"}) and canaries_out.json atomically. One JSON line per
batch on stdout ({"done", "total"}) keeps `colab exec --timeout` alive; the
last line is {"ok": true, ...}.

Exit codes: 2 missing setting, 3 a text does not match its digest, 4 CUDA was
asked for but is not the active provider, 5 a vector is not a unit vector of
768 finite numbers.
"""
import hashlib
import json
import math
import os
import sys
import time

DIMENSIONS = 768
BATCH = 32
MAX_TOKENS = 2048
EXIT_SETTING, EXIT_DIGEST, EXIT_PROVIDER, EXIT_VECTOR = 2, 3, 4, 5


class JobError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def digest(model: str, prefix: str, text: str) -> str:
    """Same fingerprint as text_digest in python_worker/worker.py."""
    return hashlib.sha256(f"{model}\n{prefix}{text}".encode("utf-8")).hexdigest()


def check_digests(rows: list[dict], model: str, prefix: str) -> None:
    for number, row in enumerate(rows, 1):
        if digest(model, prefix, row["text"]) != row["digest"]:
            raise JobError(EXIT_DIGEST, f"line {number}: text does not match its digest")


def batches(texts: list[str], size: int = BATCH) -> list[list[int]]:
    """Indexes grouped by text length, so a batch pads to similar lengths."""
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    return [order[start : start + size] for start in range(0, len(order), size)]


def check_vector(vector: list[float]) -> None:
    if len(vector) != DIMENSIONS or not all(math.isfinite(x) for x in vector):
        raise JobError(EXIT_VECTOR, "vector is not 768 finite numbers")
    if abs(math.sqrt(sum(x * x for x in vector)) - 1.0) > 0.01:
        raise JobError(EXIT_VECTOR, "vector is not normalised")


def read_jsonl(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def write_atomic(path: str, text: str) -> None:
    partial = path + ".partial"
    with open(partial, "w", encoding="utf-8") as target:
        target.write(text)
    os.replace(partial, path)


def setting(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        raise JobError(EXIT_SETTING, f"{name} is not set")
    return value


def embedder(model_dir: str, provider: str):
    """Returns a function from texts to vectors, and the active provider."""
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(f"{model_dir}/tokenizer.json")
    tokenizer.enable_truncation(max_length=MAX_TOKENS)
    tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")
    providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if provider == "cuda" else ["CPUExecutionProvider"]
    session = ort.InferenceSession(f"{model_dir}/onnx/model.onnx", providers=providers)
    active = session.get_providers()[0]
    if provider == "cuda" and active != "CUDAExecutionProvider":
        raise JobError(EXIT_PROVIDER, f"CUDA asked for, {active} active")

    def embed(texts: list[str]) -> list[list[float]]:
        encoded = tokenizer.encode_batch(texts)
        feed = {
            "input_ids": np.array([e.ids for e in encoded], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in encoded], dtype=np.int64),
        }
        # Output 1 is sentence_embedding: pooled and normalised inside the graph.
        return session.run(None, feed)[1].tolist()

    return embed, active


def run() -> dict:
    workdir = setting("EMBED_WORKDIR", "/content/rotaria")
    model_dir = setting("MODEL_DIR", "/content/model")
    model, prefix = setting("EMBED_MODEL"), setting("EMBED_PREFIX")
    provider = setting("EMBED_PROVIDER", "cuda")
    if provider not in ("cuda", "cpu"):
        raise JobError(EXIT_SETTING, "EMBED_PROVIDER must be cuda or cpu")

    rows = read_jsonl(f"{workdir}/in.jsonl")
    canaries = read_jsonl(f"{workdir}/canaries.jsonl")
    check_digests(rows, model, prefix)

    started = time.perf_counter()
    embed, active = embedder(model_dir, provider)
    texts = [prefix + row["text"] for row in rows] + [prefix + row["text"] for row in canaries]
    vectors: list[list[float] | None] = [None] * len(texts)
    done = 0
    for group in batches(texts):
        for index, vector in zip(group, embed([texts[i] for i in group])):
            check_vector(vector)
            vectors[index] = vector
        done += len(group)
        print(json.dumps({"done": done, "total": len(texts)}), flush=True)

    passages = vectors[: len(rows)]
    write_atomic(f"{workdir}/out.jsonl",
                 "".join(json.dumps({"digest": row["digest"], "embedding": vector}) + "\n"
                         for row, vector in zip(rows, passages)))
    write_atomic(f"{workdir}/canaries_out.json", json.dumps(vectors[len(rows):]))
    return {"ok": True, "count": len(rows), "provider": active,
            "seconds": round(time.perf_counter() - started, 1)}


def main() -> int:
    try:
        print(json.dumps(run()), flush=True)
        return 0
    except JobError as error:
        print(json.dumps({"ok": False, "error": str(error)}), flush=True)
        return error.code


if __name__ == "__main__":
    # `colab exec -f` runs this in the Jupyter kernel, which shows any SystemExit as an error
    # and still exits 0, so the runner reads the last stdout line; exit only to signal a failure.
    code = main()
    if code:
        sys.exit(code)
