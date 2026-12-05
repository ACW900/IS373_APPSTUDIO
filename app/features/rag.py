"""RAG pages: ask a question, see the passages search found, open the cited source.

Visitors can ask (rate-limited). Importing is a trusted server command
(`python -m app.rag import`), never a public route. Admins can read the question log.
"""

from typing import Annotated

from fastapi import APIRouter, Form, Header, HTTPException, Path, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app import rag, security
from app.features.pages import render

router = APIRouter()

CsrfHeader = Annotated[str | None, Header()]
SourceId = Annotated[str, Path(pattern=r"^S\d{2}$")]


class Question(BaseModel):
    """JSON body for /api/rag/ask."""

    question: str = Field(min_length=1, max_length=rag.MAX_QUESTION)
    method: str = Field(default=rag.DEFAULT_METHOD, pattern="^(keyword|vector|hybrid)$")


def _visitor(request: Request) -> str:
    """The client address (behind Caddy, uvicorn's proxy headers supply it)."""
    return request.client.host if request.client else "unknown"


def _ask(request: Request, question: str, method: str = rag.DEFAULT_METHOD) -> dict:
    """Validate, apply the daily limit, then retrieve and answer."""
    question = " ".join(question.split())
    if not question or len(question) > rag.MAX_QUESTION:
        raise HTTPException(422, f"Questions use 1–{rag.MAX_QUESTION} characters.")
    settings = request.app.state.settings
    if not rag.consume_quota(settings, _visitor(request)):
        raise HTTPException(429, "Daily question limit reached. Try again tomorrow.")
    if method not in rag.METHODS:
        raise HTTPException(422, "Choose keyword, vector or hybrid search.")
    return rag.answer(
        settings,
        question,
        request.app.state.rag_model,
        method,
        request.app.state.rag_embed,
    )


def ask_page(
    request: Request,
    result=None,
    error: str = "",
    status_code: int = 200,
    method: str = rag.DEFAULT_METHOD,
):
    """The question form, plus the answer and passages when there is a result."""
    settings = request.app.state.settings
    return render(
        request,
        "ask.html",
        {
            "result": result,
            "error": error,
            "sources": rag.list_sources(settings),
            "max_question": rag.MAX_QUESTION,
            "methods": rag.METHODS,
            "method": method,
        },
        status_code,
    )


@router.get("/ask", include_in_schema=False)
def ask_form(request: Request):
    """Anyone can open the question form."""
    return ask_page(request)


@router.post("/ask", include_in_schema=False)
def ask_submit(
    request: Request,
    question: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
    method: Annotated[str, Form()] = rag.DEFAULT_METHOD,
):
    """Form submit: CSRF-checked, then answered on the same page."""
    try:
        security.require_csrf(request, csrf_token)
        result = _ask(request, question, method)
    except HTTPException as error:
        return ask_page(
            request, error=error.detail, status_code=error.status_code, method=method
        )
    return ask_page(request, result=result, method=method)


@router.post("/api/rag/ask")
def api_ask(payload: Question, request: Request, x_csrf_token: CsrfHeader = None):
    """JSON version of the question flow."""
    security.require_csrf(request, x_csrf_token)
    return _ask(request, payload.question, payload.method)


@router.get("/sources", include_in_schema=False)
def sources(request: Request):
    """Imported sources and the import record."""
    settings = request.app.state.settings
    manifest = rag.load_manifest()
    return render(
        request,
        "sources.html",
        {
            "sources": rag.list_sources(settings),
            "log": rag.import_log(settings),
            "permission": manifest["permission"],
            "method": rag.CHUNK_METHOD,
        },
    )


@router.get("/sources/{source_id}", include_in_schema=False)
def source_detail(source_id: SourceId, request: Request):
    """One source and its stored chunks; citations link here by chunk ID."""
    source = rag.get_source(request.app.state.settings, source_id)
    if source is None:
        raise HTTPException(404, "That source hasn't been imported.")
    return render(request, "source.html", {"source": source})


@router.get("/api/rag/sources")
def api_sources(request: Request):
    """Sources as JSON."""
    return {"sources": rag.list_sources(request.app.state.settings)}


@router.get("/admin/rag", include_in_schema=False)
def admin_questions(request: Request):
    """Admin-only question log."""
    user = security.authenticate(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if user["role"] != "admin":
        return render(request, "admin_denied.html", {}, 403)
    return render(
        request,
        "rag_admin.html",
        {"questions": rag.recent_questions(request.app.state.settings)},
    )
