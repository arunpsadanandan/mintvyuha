"""Build the research-memory vector store from the knowledge-base YAML files.

Run:  uv run python -m mintvyuha.ingest

Steps
1. Load every record from data/kb/*.yaml and validate it.
2. Keep `text` as the document to embed; everything else becomes metadata
   (used later for filtering and for citations).
3. Embed with a local sentence-transformers model (no API cost) and store in a
   persistent Chroma collection. The collection is rebuilt from scratch on every run,
   so the store always matches the YAML files exactly.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import chromadb
import yaml
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction

from mintvyuha.config import PATHS, RETRIEVAL

REQUIRED = ("id", "type", "variable_id", "strategy", "regime", "date", "status", "text")


def load_records(kb_dir: Path) -> list[dict]:
    """Read all YAML files and check each record has the required fields."""
    records, seen = [], set()
    for path in sorted(kb_dir.glob("*.yaml")):
        for rec in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
            missing = [f for f in REQUIRED if f not in rec]
            if missing:
                raise ValueError(f"{path.name}: record {rec.get('id')} missing {missing}")
            if rec["id"] in seen:
                raise ValueError(f"Duplicate record id {rec['id']}")
            seen.add(rec["id"])
            rec["_file"] = path.name
            records.append(rec)
    return records


def to_metadata(rec: dict) -> dict:
    """Chroma metadata must be flat str/int/float/bool: convert dates and lists."""
    meta = {}
    for key, value in rec.items():
        if key == "text" or value is None:
            continue
        if isinstance(value, (dt.date, dt.datetime)):
            meta[key] = value.isoformat()
        elif isinstance(value, list):
            meta[key] = ",".join(str(v) for v in value)
        elif isinstance(value, (str, int, float, bool)):
            meta[key] = value
        else:
            meta[key] = str(value)
    return meta


def embedding_function() -> SentenceTransformerEmbeddingFunction:
    return SentenceTransformerEmbeddingFunction(model_name=RETRIEVAL["embedding_model"])


def build(verbose: bool = True) -> int:
    records = load_records(PATHS["kb_dir"])
    client = chromadb.PersistentClient(path=str(PATHS["vectordb_dir"]))

    name = RETRIEVAL["collection"]
    if name in [c.name for c in client.list_collections()]:
        client.delete_collection(name)            # full rebuild = no stale vectors
    collection = client.create_collection(
        name=name,
        embedding_function=embedding_function(),
        metadata={"hnsw:space": "cosine"},        # similarity = 1 - distance
    )
    collection.add(
        ids=[r["id"] for r in records],
        documents=[" ".join(str(r["text"]).split()) for r in records],
        metadatas=[to_metadata(r) for r in records],
    )

    if verbose:
        by_type: dict[str, int] = {}
        for r in records:
            by_type[r["type"]] = by_type.get(r["type"], 0) + 1
        print(f"Ingested {len(records)} records into '{name}' at {PATHS['vectordb_dir']}")
        for t, n in sorted(by_type.items()):
            print(f"  {t:<18} {n}")
    return len(records)


if __name__ == "__main__":
    build()
