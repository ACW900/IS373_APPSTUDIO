"""RAG-001 to RAG-003 checks. Fixture text is synthetic (written for these tests),
shaped like Steam patch-note markup; no Valve text is stored in the repository."""

import re

import httpx
import pytest

from app import database, rag
from app.main import create_app
from fastapi.testclient import TestClient

PATCH_A = (
    "[p]- Fixed troopers walking too slowly in lane[/p][p][/p]"
    "[p]- Zephyr: Gale Step - Cooldown increased from 20s to 24s[/p]"
    "[p]- Zephyr: Gale Step - Damage reduced from 80 to 70[/p]"
    "[p]- Marlow: Iron Lantern - Radius increased from 6m to 7m[/p]"
)
PATCH_B = "[p]- Zephyr: Tailwind - Duration increased from 4s to 5s[/p]"


def meta(source_id, title="Test patch", published="2026-10-05"):
    return {
        "id": source_id,
        "title": title,
        "published": published,
        "url": f"https://example.test/{source_id}",
    }


def csrf(client):
    return {"X-CSRF-Token": client.get("/api/csrf").json()["csrf_token"]}


def form_token(client, path="/ask"):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text).group(
        1
    )


@pytest.fixture
def seeded(settings):
    create_app(settings)  # creates App Studio + RAG tables
    rag.import_source(
        settings, meta("S01", published="2026-08-12"), PATCH_B, "test fixture"
    )
    rag.import_source(settings, meta("S03"), PATCH_A, "test fixture")
    return settings


def test_prepare_and_chunk_one_chunk_per_hero_in_order():
    lines = rag.prepare(PATCH_A)
    assert lines[0] == "- Fixed troopers walking too slowly in lane"
    chunks = rag.chunk("S03", lines)
    assert [(c["id"], c["heading"]) for c in chunks] == [
        ("S03-C01", "General"),
        ("S03-C02", "Zephyr"),
        ("S03-C03", "Marlow"),
    ]
    assert chunks[1]["text"].count("\n") == 1  # both Zephyr lines stay together


def test_repeat_import_stores_nothing_new(seeded):
    again = rag.import_source(seeded, meta("S03"), PATCH_A, "test fixture")
    assert again["action"] == "unchanged"
    sources = {s["id"]: s for s in rag.list_sources(seeded)}
    assert sources["S03"]["chunks"] == 3
    assert [e["action"] for e in rag.import_log(seeded)][:2] == ["unchanged", "added"]


def test_changed_source_replaces_old_chunks(seeded):
    edited = PATCH_A.replace("from 6m to 7m", "from 6m to 9m")
    result = rag.import_source(seeded, meta("S03"), edited, "test fixture")
    assert result["action"] == "updated"
    marlow = rag.retrieve(seeded, "Marlow Iron Lantern radius")[0]
    assert marlow["chunk_id"] == "S03-C03" and "9m" in marlow["text"]
    assert "7m" not in marlow["text"]


def test_empty_source_is_rejected_and_nothing_is_stored(seeded):
    with pytest.raises(ValueError):
        rag.import_source(seeded, meta("S09"), "[p][/p]", "test fixture")
    assert "S09" not in {s["id"] for s in rag.list_sources(seeded)}
    assert rag.import_log(seeded)[0]["action"].startswith("rejected")


def test_retrieval_returns_expected_chunk_and_nothing_for_unknown(seeded):
    found = rag.retrieve(seeded, "Did Zephyr's Gale Step get weaker?")
    assert found[0]["chunk_id"] == "S03-C02"
    assert {p["chunk_id"] for p in found} >= {"S03-C02", "S01-C01"}
    assert rag.retrieve(seeded, "When is the next release coming out?") == []


def test_model_sees_only_retrieved_passages(seeded):
    seen = {}

    def stand_in(question, passages):
        seen["ids"] = [p["chunk_id"] for p in passages]
        seen["context"] = rag.build_context(passages)
        return "Gale Step got weaker [S03-C02]."

    result = rag.answer(seeded, "Zephyr Gale Step", stand_in)
    assert result["status"] == "answered"
    assert seen["ids"][0] == "S03-C02"
    assert "Marlow" not in seen["context"] or "S03-C03" in seen["ids"]
    assert rag.recent_questions(seeded)[0]["chunk_ids"].startswith("S03-C02")


def test_no_evidence_means_model_is_not_called(seeded):
    def must_not_run(*_):
        raise AssertionError("model called without evidence")

    result = rag.answer(seeded, "When is the next release coming out?", must_not_run)
    assert result["answer"] == rag.NOT_COVERED and result["passages"] == []


def test_model_failure_still_shows_passages(seeded):
    def broken(*_):
        raise httpx.ConnectError("offline")

    result = rag.answer(seeded, "Zephyr Gale Step", broken)
    assert result["status"].startswith("model unavailable")
    assert result["passages"]


def test_ask_page_end_to_end_with_recorded_model(seeded):
    app = create_app(seeded)
    app.state.rag_model = lambda q, p: f"Stand-in answer citing [{p[0]['chunk_id']}]"
    with TestClient(app, base_url=seeded.origin) as client:
        page = client.post(
            "/ask",
            data={
                "question": "Zephyr Gale Step cooldown",
                "csrf_token": form_token(client),
            },
        )
        assert page.status_code == 200
        assert "S03-C02" in page.text and 'href="/sources/S03#S03-C02"' in page.text
        source = client.get("/sources/S03")
        assert source.status_code == 200 and 'id="S03-C02"' in source.text
        assert client.get("/sources/S77").status_code == 404
        assert "Import record" in client.get("/sources").text


def test_ask_requires_csrf_and_limits_length(seeded):
    app = create_app(seeded)
    app.state.rag_model = lambda q, p: "stand-in"
    with TestClient(app, base_url=seeded.origin) as client:
        assert (
            client.post("/api/rag/ask", json={"question": "Zephyr"}).status_code == 403
        )
        too_long = client.post(
            "/api/rag/ask", json={"question": "x" * 301}, headers=csrf(client)
        )
        assert too_long.status_code == 422
        ok = client.post(
            "/api/rag/ask", json={"question": "Zephyr"}, headers=csrf(client)
        )
        assert ok.status_code == 200 and ok.json()["passages"]


def test_daily_limit_per_visitor(seeded):
    for _ in range(rag.PER_VISITOR_DAILY):
        assert rag.consume_quota(seeded, "203.0.113.9")
    assert not rag.consume_quota(seeded, "203.0.113.9")
    assert rag.consume_quota(seeded, "198.51.100.4")


def test_question_log_is_admin_only(seeded):
    with TestClient(create_app(seeded), base_url=seeded.origin) as client:
        assert client.get("/admin/rag", follow_redirects=False).status_code == 303


def test_question_log_member_403_admin_200(seeded):
    """RAG-004: a member is refused (403) and sees no questions; an admin sees the log."""
    rag.answer(seeded, "Zephyr Gale Step", lambda q, p: "stand-in")
    body = {"username": "log_reader", "password": "a disposable test password"}
    with TestClient(create_app(seeded), base_url=seeded.origin) as client:
        assert (
            client.post("/api/signup", json=body, headers=csrf(client)).status_code
            == 201
        )
        assert (
            client.post("/api/login", json=body, headers=csrf(client)).status_code
            == 200
        )
        member = client.get("/admin/rag", follow_redirects=False)
        assert member.status_code == 403
        assert "Zephyr Gale Step" not in member.text
        assert database.set_role(seeded, "log_reader", "admin")
        admin = client.get("/admin/rag", follow_redirects=False)
        assert admin.status_code == 200
        assert "Zephyr Gale Step" in admin.text
        database.set_role(seeded, "log_reader", "member")
        assert client.get("/admin/rag", follow_redirects=False).status_code == 403


def test_import_from_steam_reads_the_feed(settings, monkeypatch):
    create_app(settings)
    manifest = {
        "feed": "https://feed.test/news",
        "permission": "test",
        "sources": [
            {"id": "S03", "gid": "111", "title": "T", "published": "2026-10-05"},
            {"id": "S04", "gid": "222", "title": "T", "published": "2026-10-14"},
        ],
    }
    monkeypatch.setattr(rag, "load_manifest", lambda: manifest)
    feed = {"appnews": {"newsitems": [{"gid": "111", "contents": PATCH_A}]}}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=feed))
    with httpx.Client(transport=transport) as client:
        results = rag.import_from_steam(settings, client)
    assert results[0]["action"] == "added" and results[0]["chunks"] == 3
    assert results[1]["action"] == "missing from feed"
