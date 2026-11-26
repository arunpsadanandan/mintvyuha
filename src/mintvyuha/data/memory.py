"""Research memory: search by meaning over shared seed records and one user's own records (FSD KB-003 to KB-009).

Two places hold records:
  shared   data/kb/*.yaml          seed records, the same for everyone
  user     usr.research_records    what one user's runs produced; protected by the database like all user data

Chroma is only the search index. It keeps one collection for the shared records and one per user, and a
search for a user reads exactly two: the shared one and that user's. The acting user is given by code,
never by the model.

How a search works
1. Metadata filter first: only active records matching strategy / timeframe / regime (or "any").
2. Similarity: the closest `fetch_k` candidates from each collection, by cosine similarity of meaning.
3. Matches weaker than `min_similarity` are dropped.
4. MMR picks the final `k`: relevant, and not near-copies of each other.
Every hit carries its record ID, so an agent can cite it.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import yaml

from mintvyuha.config import PATHS, RETRIEVAL

SHARED = RETRIEVAL["collection"]
ID_PREFIX = {"variable_card": "VAR", "research_finding": "FND", "change_outcome": "OUT",
             "incident": "INC", "market_event": "EVT"}
REQUIRED = ("id", "type", "variable_id", "strategy", "regime", "date", "status", "text")
COLUMNS = ("record_id", "type", "variable_id", "strategy", "timeframe", "regime", "symbol", "record_date",
           "status", "priority", "evidence_count", "body", "source")


class MemoryNotIndexed(RuntimeError):
    """The shared collection has not been built on this machine yet."""


@dataclass
class Hit:
    id: str
    type: str
    similarity: float
    text: str
    meta: dict = field(default_factory=dict)
    scope: str = "shared"                      # "shared" (seed record) or "user" (the acting user's own)

    def cite(self) -> str:
        m = self.meta
        return (f"[{self.id}] ({self.type}, regime={m.get('regime')}, date={m.get('date')}, "
                f"evidence={m.get('evidence_count')}) {self.text}")


def user_collection(user_id: int) -> str:
    return f"{SHARED}_user_{int(user_id)}"


# ----------------------------------------------------------------------------- embedding
_embedder: Callable[[list[str]], list[list[float]]] | None = None


def set_embedder(fn: Callable[[list[str]], list[list[float]]] | None) -> None:
    """Replace the embedding model. Tests use a small stand-in so they need no model download."""
    global _embedder
    _embedder = fn


def embed(texts: Sequence[str]) -> list[list[float]]:
    """Texts -> vectors. The model is local (no API cost) and is loaded the first time it is needed."""
    global _embedder
    if _embedder is None:
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(RETRIEVAL["embedding_model"])
        _embedder = lambda batch: model.encode(batch, normalize_embeddings=True).tolist()
    return _embedder(list(texts))


# ----------------------------------------------------------------------------- the index
def _client():
    import chromadb
    return chromadb.PersistentClient(path=str(PATHS["vectordb_dir"]))


def _get(client, name: str):
    try:
        return client.get_collection(name, embedding_function=None)
    except Exception:                          # Chroma raises different error types across versions
        return None


def _write(col, entries: list[tuple[str, str, dict]]) -> None:
    if entries:
        ids, docs, metas = zip(*entries)
        col.upsert(ids=list(ids), documents=list(docs), metadatas=list(metas), embeddings=embed(docs))


def _rebuild(name: str, entries: list[tuple[str, str, dict]]) -> int:
    """Drop the collection and build it again, so the index always matches its source exactly."""
    client = _client()
    if _get(client, name) is not None:
        client.delete_collection(name)
    col = client.create_collection(name, embedding_function=None, metadata={"hnsw:space": "cosine"})
    _write(col, entries)
    return len(entries)


def _metadata(fields: dict) -> dict:
    """Chroma metadata must be flat text / number / true-false: dates and lists become text, empty values go."""
    meta = {}
    for key, value in fields.items():
        if value is None:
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


def _clean(text: str) -> str:
    return " ".join(str(text).split())


# ----------------------------------------------------------------------------- shared seed records
def load_seed_records(kb_dir: Path | None = None) -> list[dict]:
    """Read every YAML file and check each record has the required fields and a unique ID."""
    records, seen = [], set()
    for path in sorted((kb_dir or PATHS["kb_dir"]).glob("*.yaml")):
        for rec in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
            missing = [f for f in REQUIRED if f not in rec]
            if missing:
                raise ValueError(f"{path.name}: record {rec.get('id')} is missing {missing}")
            if rec["id"] in seen:
                raise ValueError(f"duplicate record id {rec['id']}")
            seen.add(rec["id"])
            records.append({**rec, "_file": path.name})
    return records


def index_shared(kb_dir: Path | None = None) -> int:
    """Rebuild the shared collection from the YAML files. Run after any seed record changes (KB-005)."""
    entries = [(r["id"], _clean(r["text"]), _metadata({k: v for k, v in r.items() if k != "text"}))
               for r in load_seed_records(kb_dir)]
    return _rebuild(SHARED, entries)


# ----------------------------------------------------------------------------- one user's records
def _entry(row: dict) -> tuple[str, str, dict]:
    meta = {k: row[k] for k in COLUMNS if k not in ("record_id", "body", "record_date")}
    return row["record_id"], _clean(row["body"]), _metadata({**meta, "date": row["record_date"]})


def _rows(c, user_id: int, record_id: str | None = None) -> list[dict]:
    sql = f"SELECT {', '.join(COLUMNS)} FROM usr.research_records WHERE user_id = %s"
    args: list = [user_id]
    if record_id:
        sql, args = sql + " AND record_id = %s", args + [record_id]
    return [dict(zip(COLUMNS, r)) for r in c.execute(sql + " ORDER BY record_id", args).fetchall()]


def add_record(c, user_id: int, *, type: str, variable_id: str, text: str, source: str, strategy: str = "all",
               timeframe: str = "any", regime: str = "any", symbol: str | None = None,
               record_date: dt.date | None = None, evidence_count: int | None = None, priority: int = 0) -> str:
    """Store one record in the user's space and add it to that user's index. `c` comes from user_session()."""
    if type not in ID_PREFIX:
        raise ValueError(f"unknown record type {type!r}")
    n = c.execute("SELECT count(*) FROM usr.research_records WHERE user_id = %s AND type = %s",
                  (user_id, type)).fetchone()[0]
    record_id = f"{ID_PREFIX[type]}-U{n + 1:04d}"          # the U keeps user IDs apart from seed IDs
    c.execute(
        "INSERT INTO usr.research_records (user_id, record_id, type, variable_id, strategy, timeframe, regime, "
        "symbol, record_date, priority, evidence_count, body, source) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (user_id, record_id, type, variable_id, strategy, timeframe, regime, symbol,
         record_date or dt.date.today(), priority, evidence_count, text, source))
    _reindex_one(c, user_id, record_id)
    return record_id


def update_record(c, user_id: int, record_id: str, *, status: str | None = None, priority: int | None = None) -> None:
    """Later evidence changes a record's status or priority (KB-009). The text of a record never changes."""
    done = c.execute(
        "UPDATE usr.research_records SET status = COALESCE(%s, status), priority = COALESCE(%s, priority), "
        "updated_at = now() WHERE user_id = %s AND record_id = %s", (status, priority, user_id, record_id))
    if done.rowcount == 0:
        raise ValueError(f"no record {record_id!r} in this user's memory")
    _reindex_one(c, user_id, record_id)


def _reindex_one(c, user_id: int, record_id: str) -> None:
    client = _client()
    col = client.get_or_create_collection(user_collection(user_id), embedding_function=None,
                                          metadata={"hnsw:space": "cosine"})
    _write(col, [_entry(r) for r in _rows(c, user_id, record_id)])


def reindex_user(c, user_id: int) -> int:
    """Rebuild one user's collection from the database, which is the source of truth."""
    return _rebuild(user_collection(user_id), [_entry(r) for r in _rows(c, user_id)])


# ----------------------------------------------------------------------------- search
def _where(record_type, variable_id, strategy, timeframe, regime, include_inactive, symbols) -> dict | None:
    """Translate filters into a Chroma `where` clause."""
    clauses = []
    if not include_inactive:
        clauses.append({"status": "active"})
    if record_type:
        clauses.append({"type": {"$in": list(record_type)} if isinstance(record_type, (list, tuple)) else record_type})
    if variable_id:
        clauses.append({"variable_id": variable_id})
    if strategy:
        clauses.append({"strategy": {"$in": [strategy, "all"]}})
    if timeframe:
        clauses.append({"timeframe": {"$in": [timeframe, "any"]}})
    if regime:
        clauses.append({"regime": {"$in": [regime, "any"]}})
    if symbols:
        clauses.append({"symbol": {"$in": list(symbols)}})
    if not clauses:
        return None
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def _mmr(query_vec, cand_vecs, k: int, lam: float) -> list[int]:
    """Greedy MMR: maximise lam * relevance - (1 - lam) * redundancy with the hits already picked."""
    q = query_vec / np.linalg.norm(query_vec)
    c = cand_vecs / np.linalg.norm(cand_vecs, axis=1, keepdims=True)
    relevance = c @ q
    picked: list[int] = []
    while len(picked) < min(k, len(c)):
        best, best_score = None, -1e9
        for i in range(len(c)):
            if i in picked:
                continue
            redundancy = max((float(c[i] @ c[j]) for j in picked), default=0.0)
            score = lam * relevance[i] - (1 - lam) * redundancy
            if score > best_score:
                best, best_score = i, score
        picked.append(best)
    return picked


def search(user_id: int | None, query: str, *, record_type: str | list[str] | None = None,
           variable_id: str | None = None, strategy: str | None = None, timeframe: str | None = None,
           regime: str | None = None, include_inactive: bool = False, symbols: list[str] | None = None,
           k: int | None = None, min_similarity: float | None = None) -> list[Hit]:
    """Search the shared records and, when `user_id` is given, that user's own. No other user's are opened."""
    k = k or RETRIEVAL["k"]
    floor = RETRIEVAL["min_similarity"] if min_similarity is None else min_similarity
    where = _where(record_type, variable_id, strategy, timeframe, regime, include_inactive, symbols)
    client = _client()
    shared = _get(client, SHARED)
    if shared is None:
        raise MemoryNotIndexed("research memory is not indexed yet: run `python -m mintvyuha.cli memory-index`")
    sources = [("shared", shared)]
    if user_id is not None and (own := _get(client, user_collection(user_id))) is not None:
        sources.append(("user", own))

    query_vec = embed([query])[0]
    found = []                                 # (similarity, scope, id, text, meta, vector)
    for scope, col in sources:
        if col.count() == 0:
            continue
        res = col.query(query_embeddings=[query_vec], n_results=RETRIEVAL["fetch_k"], where=where,
                        include=["documents", "metadatas", "distances", "embeddings"])
        for i, rid in enumerate(res["ids"][0]):
            similarity = 1.0 - float(res["distances"][0][i])
            if similarity >= floor:
                found.append((similarity, scope, rid, res["documents"][0][i], res["metadatas"][0][i],
                              res["embeddings"][0][i]))
    if not found:
        return []
    order = _mmr(np.array(query_vec), np.array([f[5] for f in found]), k, RETRIEVAL["mmr_lambda"])
    return [Hit(id=found[j][2], type=found[j][4].get("type", ""), similarity=round(found[j][0], 3),
                text=found[j][3], meta=found[j][4], scope=found[j][1]) for j in order]
