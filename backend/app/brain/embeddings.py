"""Meaning-based ("semantic") memory search with a small local model (Phase 2-E).

The model is BAAI/bge-small-en-v1.5 run by fastembed on the server's CPU: free, no key, about
70 MB downloaded once into the state folder (`brain-models/`). Each memory record's title and
start of its body become a 384-number vector stored in `record_embeddings`; a query is turned
into a vector the same way and compared by cosine similarity.

If the package or the model is missing (no download possible, `ATLAS_BRAIN_EMBEDDINGS=off`),
`available()` says why and search runs on keywords and the other signals only. Nothing ever
pretends a semantic match happened.

`record_embeddings` is a derived index, not history: rows can be rebuilt at any time and are
keyed by model, so a model change never mixes vectors.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, Protocol

import numpy as np

from app.brain.config import state_dir
from app.brain.db import iso, utcnow

MODEL = "BAAI/bge-small-en-v1.5"
DIM = 384
MAX_CHARS = 1500  # title + start of the body; the model reads ~512 tokens at most
BATCH = 64


class Embedder(Protocol):
    name: str

    def embed(self, texts: Sequence[str]) -> np.ndarray: ...


class FastEmbedder:
    def __init__(self, model: str = MODEL):
        from fastembed import TextEmbedding  # imported only when really used

        cache = state_dir() / "brain-models"
        cache.mkdir(parents=True, exist_ok=True)
        self.name = model
        self._m = TextEmbedding(model, cache_dir=str(cache))

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        return normalize(np.array(list(self._m.embed(list(texts))), dtype=np.float32))


_state: dict[str, Any] = {"embedder": None, "reason": None, "tried": False}


def normalize(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    n[n == 0] = 1.0
    return (v / n).astype(np.float32)


def set_embedder(e: Embedder | None, reason: str | None = None) -> None:
    """Tests (and callers that already hold a model) choose the embedder."""
    _state.update(embedder=e, reason=reason, tried=True)


def get() -> Embedder | None:
    if os.environ.get("ATLAS_BRAIN_EMBEDDINGS", "").strip().lower() in ("off", "0", "false"):
        return None
    if not _state["tried"]:
        try:
            _state["embedder"] = FastEmbedder()
        except ImportError:
            _state["reason"] = "the fastembed package is not installed"
        except Exception as exc:  # noqa: BLE001 - e.g. the model can't be downloaded
            _state["reason"] = f"model not available: {type(exc).__name__}: {str(exc)[:160]}"
        _state["tried"] = True
    return _state["embedder"]


def available() -> dict[str, Any]:
    if os.environ.get("ATLAS_BRAIN_EMBEDDINGS", "").strip().lower() in ("off", "0", "false"):
        return {"available": False, "reason": "turned off (ATLAS_BRAIN_EMBEDDINGS=off)"}
    e = get()
    if e is None:
        return {"available": False, "reason": _state["reason"] or "no embedding model"}
    return {"available": True, "model": e.name}


def text_of(rec: dict[str, Any]) -> str:
    return f"{rec.get('title') or ''}\n{rec.get('body') or ''}"[:MAX_CHARS]


def to_blob(v: np.ndarray) -> bytes:
    return np.asarray(v, dtype=np.float32).tobytes()


def from_blob(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float32)


def index(
    conn: sqlite3.Connection,
    limit: int | None = None,
    now: datetime | None = None,
    progress=None,
) -> dict[str, Any]:
    """Embed the latest version of every record that has no vector for this model yet."""
    e = get()
    if e is None:
        return {"skipped": available()["reason"]}
    sql = (
        "SELECT r.id, r.title, r.body FROM current_records r LEFT JOIN record_embeddings x"
        " ON x.record_id = r.id AND x.model = ? WHERE x.record_id IS NULL"
        " ORDER BY COALESCE(r.published_at, r.retrieved_at) DESC"
    )
    args: list[Any] = [e.name]
    if limit:
        sql += " LIMIT ?"
        args.append(limit)
    todo = [dict(r) for r in conn.execute(sql, args)]
    at = iso(now or utcnow())
    done = 0
    for i in range(0, len(todo), BATCH):
        chunk = todo[i : i + BATCH]
        vecs = e.embed([text_of(r) for r in chunk])
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO record_embeddings (record_id, model, dim, vector,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                [
                    (r["id"], e.name, int(v.shape[0]), to_blob(v), at)
                    for r, v in zip(chunk, vecs, strict=True)
                ],
            )
        done += len(chunk)
        if progress and done % (BATCH * 10) == 0:
            progress(f"embedded {done}/{len(todo)} records")
    total = conn.execute(
        "SELECT COUNT(*) FROM record_embeddings WHERE model = ?", (e.name,)
    ).fetchone()[0]
    return {"embedded": done, "total": total, "model": e.name}


def vectors(conn: sqlite3.Connection, ids: Iterable[str], model: str) -> dict[str, np.ndarray]:
    ids = list(ids)
    out: dict[str, np.ndarray] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT record_id, vector FROM record_embeddings WHERE model = ?"  # noqa: S608
            f" AND record_id IN ({marks})",
            [model, *chunk],
        ):
            out[r[0]] = from_blob(r[1])
    return out


def query_vector(text: str) -> tuple[np.ndarray | None, str | None]:
    e = get()
    if e is None:
        return None, None
    return e.embed([text[:MAX_CHARS]])[0], e.name
