"""RAG-006 checks: vector and hybrid search, with a fake embedder (no network).

The fake turns text into a 4-number vector by counting topic words, so the tests
can say exactly which chunk should rank first. Real Gemini vectors are compared
against keyword search with `python -m app.rag compare` once the key is set.
"""

import pytest

from app import rag, vectors
from app.main import create_app
from fastapi.testclient import TestClient
from tests.test_rag import PATCH_A, csrf, form_token, meta, seeded  # noqa: F401

TOPICS = (
    ("zephyr", "gale", "tailwind", "wind"),
    ("marlow", "lantern"),
    ("trooper", "lane"),
)


def fake_embed(texts, task):
    """Count topic words; a text with none points at a 4th, unrelated axis."""
    assert task in ("RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY")
    out = []
    for text in texts:
        low = text.lower()
        counts = [float(sum(low.count(word) for word in words)) for words in TOPICS]
        out.append(vectors.normalize(counts + [0.0 if any(counts) else 1.0]))
    return out


def broken_embed(texts, task):
    raise vectors.EmbeddingError("embedding failed: ConnectError")


@pytest.fixture
def embedded(seeded):  # noqa: F811
    vectors.embed_missing(seeded, fake_embed, sleep=lambda s: None)
    return seeded


def test_embed_missing_only_embeds_new_or_changed_chunks(seeded):  # noqa: F811
    first = vectors.embed_missing(seeded, fake_embed, sleep=lambda s: None)
    assert first["embedded"] == 4 and first["kept"] == 0
    assert vectors.vector_count(seeded) == 4
    again = vectors.embed_missing(seeded, fake_embed, sleep=lambda s: None)
    assert again["embedded"] == 0 and again["kept"] == 4

    edited = PATCH_A.replace("from 6m to 7m", "from 6m to 9m")
    rag.import_source(seeded, meta("S03"), edited, "test fixture")
    changed = vectors.embed_missing(seeded, fake_embed, sleep=lambda s: None)
    assert changed["embedded"] == 1 and changed["kept"] == 3  # only Marlow changed


def test_embed_missing_removes_vectors_for_deleted_chunks(embedded):
    shorter = "[p]- Zephyr: Gale Step - Cooldown increased from 20s to 24s[/p]"
    rag.import_source(embedded, meta("S03"), shorter, "test fixture")
    result = vectors.embed_missing(embedded, fake_embed, sleep=lambda s: None)
    assert result["removed"] == 2  # S03 went from 3 chunks to 1
    assert vectors.vector_count(embedded) == 2


def test_embed_missing_paces_requests_under_the_rate_limit(
    seeded, monkeypatch
):  # noqa: F811
    monkeypatch.setattr(vectors, "BATCH", 1)
    monkeypatch.setattr(vectors, "PER_MINUTE", 2)
    waits = []
    vectors.embed_missing(seeded, fake_embed, sleep=waits.append)
    assert len(waits) == 1 and waits[0] > 50  # 4 texts at 2 a minute -> 1 pause


def test_vector_search_ranks_by_meaning(embedded):
    found = vectors.vector_search(
        embedded, "How did the lantern change?", 3, fake_embed
    )
    assert found[0]["chunk_id"] == "S03-C03" and found[0]["score"] == 1.0
    assert found[0]["method"] == "vector" and "vector" not in found[0]


def test_low_similarity_means_no_evidence_and_no_model_call(embedded):
    def must_not_run(question, passages):
        raise AssertionError("model should not be called without evidence")

    result = rag.answer(
        embedded, "When is the next release?", must_not_run, "vector", fake_embed
    )
    assert result["answer"] == rag.NOT_COVERED and result["passages"] == []
    assert result["method"] == "vector"


def test_hybrid_merges_both_rankings(embedded):
    found, used = rag.find_passages(
        embedded, "Zephyr Gale Step cooldown", "hybrid", fake_embed
    )
    assert used == "hybrid"
    assert found[0]["chunk_id"] == "S03-C02"  # first in both lists
    assert all(p["method"] == "hybrid" and "rrf" not in p for p in found)


def test_rrf_scores():
    keyword = [{"chunk_id": "A"}, {"chunk_id": "B"}]
    vector = [{"chunk_id": "B"}, {"chunk_id": "C"}]
    fused = vectors.hybrid(keyword, vector, 3)
    assert [p["chunk_id"] for p in fused] == ["B", "A", "C"]


def test_falls_back_to_keyword_when_embedding_fails(embedded):
    found, used = rag.find_passages(embedded, "Gale Step", "vector", broken_embed)
    assert used == "keyword (embedding service unavailable)"
    assert found[0]["chunk_id"] == "S03-C02" and found[0]["method"] == "keyword"


def test_falls_back_to_keyword_before_anything_is_embedded(seeded):  # noqa: F811
    found, used = rag.find_passages(seeded, "Gale Step", "hybrid", fake_embed)
    assert used == "keyword (no vectors stored yet)" and found


def test_missing_key_is_an_embedding_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(vectors.EmbeddingError):
        vectors.gemini_embed(["x"], "RETRIEVAL_QUERY")


def test_ask_page_and_api_take_a_method(embedded):
    app = create_app(embedded)
    app.state.rag_model = lambda q, p: f"Answer [{p[0]['chunk_id']}]"
    app.state.rag_embed = fake_embed
    with TestClient(app, base_url=embedded.origin) as client:
        page = client.post(
            "/ask",
            data={
                "question": "lantern radius",
                "csrf_token": form_token(client),
                "method": "vector",
            },
        )
        api = client.post(
            "/api/rag/ask",
            json={"question": "lantern radius", "method": "hybrid"},
            headers=csrf(client),
        )
        bad = client.post(
            "/api/rag/ask",
            json={"question": "lantern radius", "method": "magic"},
            headers=csrf(client),
        )
    assert page.status_code == 200
    assert "search: vector" in page.text and 'value="vector" selected' in page.text
    assert api.json()["method"] == "hybrid"
    assert api.json()["passages"][0]["chunk_id"] == "S03-C03"
    assert bad.status_code == 422


def test_eval_file_lists_the_five_review_questions():
    questions = rag.load_eval()
    assert [q["id"] for q in questions] == ["Q1", "Q2", "Q3", "Q4", "Q5"]
    assert questions[4]["expected"] == []


def test_compare_runs_every_question_through_every_method(embedded, monkeypatch):
    monkeypatch.setattr(
        rag,
        "load_eval",
        lambda: [
            {"id": "T1", "question": "Iron Lantern", "expected": ["S03-C03"]},
            {"id": "T2", "question": "next release date", "expected": []},
        ],
    )
    rows = rag.compare_methods(embedded, fake_embed)
    assert len(rows) == 6
    assert all(row["hit_all"] for row in rows)
