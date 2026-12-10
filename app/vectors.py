"""RAG-006: meaning-based (vector) search, compared against the keyword baseline.

  embed_missing()   embeds every chunk that has no vector for the current model
                    and text (a trusted server command, like import)
  vector_search()   embeds the question and ranks chunks by cosine similarity
  hybrid_search()   merges keyword and vector rankings (reciprocal rank fusion)

Embeddings come from Google's Gemini API (gemini-embedding-001, 768 numbers per
text). The key is read from GEMINI_API_KEY on the server only. Vectors live in a
plain SQLite table; with about a hundred chunks, comparing every one in Python is
instant, so no vector extension is needed.
"""

from __future__ import annotations

import hashlib
import math
import os
import time
from array import array

import httpx

from app.database import connect
from app.settings import Settings

EMBED_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
)
DEFAULT_EMBED_MODEL = "gemini-embedding-001"
EMBED_DIM = 768
BATCH = 25  # texts per request
PER_MINUTE = 90  # the free tier counts every text; its limit is 100 a minute
# A vector match scoring below this is not treated as evidence.
# Tuned Dec 5, 2026 on Q1-Q5 (app/rag_eval.json): Q5 (unanswerable) tops out at
# 0.650 and Q4's Oct 14 chunk scores 0.654, so no cutoff gets vector-only search to
# 5/5. Hybrid gets 5/5 for any cutoff from 0.655 to 0.67; 0.66 is the middle.
MIN_SIMILARITY = float(os.environ.get("RAG_MIN_SIMILARITY", "0.66"))
RRF_K = 60

SCHEMA = """
    CREATE TABLE IF NOT EXISTS rag_vectors (
        chunk_id TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        vector BLOB NOT NULL
    );
"""


class EmbeddingError(RuntimeError):
    """The embedding service could not be reached or answered oddly."""


def embed_model() -> str:
    """The embedding model in use; overridable on the server with RAG_EMBED_MODEL."""
    return os.environ.get("RAG_EMBED_MODEL", DEFAULT_EMBED_MODEL)


def initialize(settings: Settings) -> None:
    """Create the vector table next to the RAG tables."""
    with connect(settings) as connection:
        connection.executescript(SCHEMA)


def normalize(vector: list[float]) -> list[float]:
    """Scale to length 1, so cosine similarity is a plain dot product."""
    length = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / length for x in vector]


def gemini_embed(texts: list[str], task: str) -> list[list[float]]:
    """One batch request. task is RETRIEVAL_DOCUMENT (chunks) or RETRIEVAL_QUERY."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise EmbeddingError("GEMINI_API_KEY is not set on the server")
    model = embed_model()
    body = {
        "requests": [
            {
                "model": f"models/{model}",
                "content": {"parts": [{"text": text}]},
                "taskType": task,
                "outputDimensionality": EMBED_DIM,
            }
            for text in texts
        ]
    }
    try:
        response = httpx.post(
            EMBED_URL.format(model=model),
            json=body,
            headers={"x-goog-api-key": key},
            timeout=40,
        )
        response.raise_for_status()
        items = response.json()["embeddings"]
        vectors = [normalize([float(x) for x in item["values"]]) for item in items]
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise EmbeddingError(f"embedding failed: {type(error).__name__}") from error
    if len(vectors) != len(texts):
        raise EmbeddingError("embedding reply had the wrong number of vectors")
    return vectors


def _pack(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def _unpack(blob: bytes) -> list[float]:
    values = array("f")
    values.frombytes(blob)
    return values.tolist()


def text_hash(text: str) -> str:
    """What a vector was made from, so edited chunks get re-embedded."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _store(settings: Settings, model: str, batch: list, embed) -> None:
    """Embed one batch of chunk rows and save (or replace) their vectors."""
    texts = [f"{row['heading']}\n{row['text']}" for row in batch]
    found = embed(texts, "RETRIEVAL_DOCUMENT")
    with connect(settings) as connection:
        for row, text, vector in zip(batch, texts, found):
            connection.execute(
                "INSERT INTO rag_vectors (chunk_id, model, text_hash, vector) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(chunk_id) DO UPDATE SET "
                "model = excluded.model, text_hash = excluded.text_hash, "
                "vector = excluded.vector",
                (row["id"], model, text_hash(text), _pack(vector)),
            )


def embed_missing(settings: Settings, embed=gemini_embed, sleep=time.sleep) -> dict:
    """Embed chunks that have no current vector; drop vectors for deleted chunks."""
    model = embed_model()
    with connect(settings) as connection:
        removed = connection.execute(
            "DELETE FROM rag_vectors WHERE chunk_id NOT IN (SELECT id FROM rag_chunks)"
        ).rowcount
        chunks = connection.execute(
            "SELECT c.id, c.heading, c.text, v.model, v.text_hash FROM rag_chunks c "
            "LEFT JOIN rag_vectors v ON v.chunk_id = c.id ORDER BY c.id"
        ).fetchall()
    todo = [
        row
        for row in chunks
        if row["model"] != model
        or row["text_hash"] != text_hash(f"{row['heading']}\n{row['text']}")
    ]
    sent_this_minute, minute_start = 0, time.monotonic()
    for start in range(0, len(todo), BATCH):
        batch = todo[start : start + BATCH]
        if sent_this_minute + len(batch) > PER_MINUTE:
            sleep(max(0.0, 61 - (time.monotonic() - minute_start)))
            sent_this_minute, minute_start = 0, time.monotonic()
        _store(settings, model, batch, embed)
        sent_this_minute += len(batch)
    return {
        "embedded": len(todo),
        "kept": len(chunks) - len(todo),
        "removed": removed,
        "model": model,
    }


def vector_count(settings: Settings) -> int:
    """How many chunks have a vector for the current model."""
    with connect(settings) as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM rag_vectors WHERE model = ?", (embed_model(),)
        ).fetchone()[0]


def vector_search(settings: Settings, question: str, k: int, embed=gemini_embed):
    """Rank every stored chunk by cosine similarity to the question."""
    query = embed([question], "RETRIEVAL_QUERY")[0]
    with connect(settings) as connection:
        rows = connection.execute(
            "SELECT v.chunk_id, v.vector, c.heading, c.text, c.source_id, s.title, "
            "s.published, s.url FROM rag_vectors v "
            "JOIN rag_chunks c ON c.id = v.chunk_id "
            "JOIN rag_sources s ON s.id = c.source_id WHERE v.model = ?",
            (embed_model(),),
        ).fetchall()
    scored = []
    for row in rows:
        similarity = sum(a * b for a, b in zip(query, _unpack(row["vector"])))
        item = {key: row[key] for key in row.keys() if key != "vector"}
        scored.append({**item, "score": round(similarity, 3), "method": "vector"})
    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:k]


def hybrid(keyword: list[dict], vector: list[dict], k: int) -> list[dict]:
    """Reciprocal rank fusion: a chunk ranked high by either method rises."""
    fused: dict[str, dict] = {}
    for results in (keyword, vector):
        for rank, item in enumerate(results, start=1):
            entry = fused.setdefault(item["chunk_id"], {**item, "rrf": 0.0})
            entry["rrf"] += 1.0 / (RRF_K + rank)
    ranked = sorted(fused.values(), key=lambda item: item["rrf"], reverse=True)[:k]
    out = []
    for item in ranked:
        rrf = item.pop("rrf")
        out.append({**item, "score": round(rrf * 1000, 2), "method": "hybrid"})
    return out
