"""Prepare a balanced MIRACL subset with real 384-dimensional static embeddings."""

import gzip
import json
import struct
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
from tokenizers import Tokenizer

from basic_memory.repository.script_ngrams import build_script_ngrams

LANGUAGES = ("en", "ja", "ko", "ru", "zh")


class StaticEncoder:
    model_name = "sentence-transformers/static-similarity-mrl-multilingual-v1"
    dimensions = 384

    def __init__(self, root: Path) -> None:
        self.tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        self.tokenizer.no_padding()
        self.tokenizer.no_truncation()
        path = root / "model.safetensors"
        with path.open("rb") as stream:
            size = int.from_bytes(stream.read(8), "little")
            spec = json.loads(stream.read(size))["embedding.weight"]
        assert spec["dtype"] == "F32" and spec["data_offsets"][0] == 0
        self.weights = np.memmap(path, "<f4", "r", offset=8 + size, shape=tuple(spec["shape"]))

    def encode(self, text: str) -> np.ndarray:
        ids = self.tokenizer.encode(text, add_special_tokens=False).ids
        assert ids
        vector = self.weights[ids, : self.dimensions].mean(axis=0)
        norm = np.linalg.norm(vector)
        assert norm > 0
        return vector / norm

    async def embed_query(self, text: str) -> list[float]:
        return self.encode(text).tolist()

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.encode(t).tolist() for t in texts]

    def runtime_log_attrs(self) -> dict[str, Any]:
        return {"model": self.model_name}


def prepare(root: Path, lang: str, count: int) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    model = StaticEncoder(root)
    topics = dict(
        line.split("\t", 1) for line in (root / f"{lang}.topics").read_text().splitlines()
    )
    labels: dict[str, dict[str, int]] = defaultdict(dict)
    for line in (root / f"{lang}.qrels").read_text().splitlines():
        qid, _, key, score = line.split()
        labels[qid][key] = int(score)
    judged = {key for group in labels.values() for key in group}
    docs: dict[str, tuple[str, str]] = {}
    with gzip.open(root / f"{lang}.gz") as stream:
        for line in stream:
            doc = json.loads(line)
            key, title, body = doc["docid"], doc["title"], doc["text"]
            if 20 <= len(body) <= 900 and (key in judged or len(docs) < count):
                docs[key] = (title, body)
    # Retain every positive for each selected topic, plus available hard negatives.
    selected = {}
    include: dict[str, None] = {}
    for qid, group in labels.items():
        positives = [k for k, v in group.items() if v > 0]
        if positives and all(k in docs for k in positives):
            selected[qid] = [topics[qid], [f"{lang}/{k}" for k in positives]]
            include.update(dict.fromkeys(k for k in group if k in docs))
    assert len(selected) >= 5 and len(include) < count <= len(docs)
    (root / f"{lang}.json").write_text(json.dumps(selected, ensure_ascii=False))
    keys = list(include | dict.fromkeys(docs))[:count]
    output = root / f"{lang}.parquet"
    schema = pa.schema(
        [
            ("key", pa.string()),
            ("title", pa.string()),
            ("body", pa.string()),
            ("grams", pa.string()),
            ("vector", pa.binary()),
        ]
    )
    with pq.ParquetWriter(output, schema) as writer:
        for start in range(0, count, 1000):
            rows = []
            for key in keys[start : start + 1000]:
                title, body = docs[key]
                vec = model.encode(f"{title}\n{body}")
                rows.append(
                    dict(
                        key=f"{lang}/{key}",
                        title=title,
                        body=body,
                        grams=build_script_ngrams(title, body.lower()),
                        vector=struct.pack(">HH", 384, 0) + vec.astype(">f4").tobytes(),
                    )
                )
            writer.write_table(pa.Table.from_pylist(rows, schema=schema))
    print(lang, count, len(selected), flush=True)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("language", choices=LANGUAGES)
    parser.add_argument("--count", type=int, default=20000)
    args = parser.parse_args()
    prepare(args.root, args.language, args.count)
