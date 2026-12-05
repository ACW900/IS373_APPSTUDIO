"""RAG-005 checks: answer formatting is safe, and the prompt carries the two fixes.

The model itself isn't called here (no key in tests). Whether the fixes change the
model's answers is checked by re-running Q4 and the "why" question on the hosted app.
"""

from app import rag
from app.answer_format import render_answer
from app.main import create_app
from fastapi.testclient import TestClient
from tests.test_rag import form_token, seeded  # noqa: F401  (pytest fixture)


def test_bullets_bold_and_citation_links():
    html = str(
        render_answer(
            "Yes, it got weaker:\n\n- **Damage** 80 → 70 [S03-C02]\n- Cooldown 20s → 24s [S03-C02, S04-C01]"
        )
    )
    assert html.startswith("<p>Yes, it got weaker:</p><ul>")
    assert "<strong>Damage</strong>" in html
    assert '<a class="text-link" href="/sources/S03#S03-C02">S03-C02</a>' in html
    assert 'href="/sources/S04#S04-C01"' in html
    assert html.count("<li>") == 2


def test_numbered_list_heading_and_table():
    text = "## Oct 14\n1. First\n2. Second\n\n| Change | Before | After |\n|---|---|---|\n| Radius | 6m | 7m |"
    html = str(render_answer(text))
    assert '<p class="answer-heading">Oct 14</p>' in html
    assert "<ol><li>First</li><li>Second</li></ol>" in html
    assert "<th>Change</th>" in html and "<td>7m</td>" in html


def test_html_in_an_answer_is_escaped():
    html = str(
        render_answer(
            "<script>alert(1)</script> **<b>x</b>** [<img src=x onerror=alert(1)>]"
        )
    )
    assert "<script>" not in html and "<img" not in html and "<b>" not in html
    assert "&lt;script&gt;" in html


def test_plain_and_empty_answers():
    assert (
        str(render_answer(rag.NOT_COVERED))
        == f"<p>{rag.NOT_COVERED.replace(chr(39), '&#39;')}</p>"
    )
    assert str(render_answer("")) == ""


def test_prompt_has_date_range_and_reason_rules():
    assert "EVERY passage" in rag.SYSTEM_PROMPT and "boundary date" in rag.SYSTEM_PROMPT
    assert (
        rag.NO_REASON in rag.SYSTEM_PROMPT
        and "Never guess a reason" in rag.SYSTEM_PROMPT
    )
    assert rag.NOT_COVERED in rag.SYSTEM_PROMPT


def test_context_lists_oldest_patch_first():
    passages = [
        {
            "chunk_id": "S05-C05",
            "heading": "Danny",
            "title": "Nov",
            "published": "2026-11-04",
            "text": "- b",
        },
        {
            "chunk_id": "S04-C04",
            "heading": "Danny",
            "title": "Oct",
            "published": "2026-10-14",
            "text": "- a",
        },
    ]
    context = rag.build_context(passages)
    assert context.index("S04-C04") < context.index("S05-C05")
    assert [p["chunk_id"] for p in passages] == [
        "S05-C05",
        "S04-C04",
    ]  # caller's order untouched


def test_ask_page_renders_markdown_answer(seeded):  # noqa: F811
    app = create_app(seeded)
    app.state.rag_model = (
        lambda q, p: f"- **Gale Step** cooldown 20s to 24s [{p[0]['chunk_id']}]"
    )
    with TestClient(app, base_url=seeded.origin) as client:
        page = client.post(
            "/ask",
            data={
                "question": "Zephyr Gale Step cooldown",
                "csrf_token": form_token(client),
            },
        )
    assert page.status_code == 200
    assert "<li><strong>Gale Step</strong> cooldown 20s to 24s" in page.text
    assert "**" not in page.text.split('id="answer-title"')[1].split("</section>")[0]
