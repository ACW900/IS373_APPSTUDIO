"""RAG-005: show the model's Markdown answer as readable HTML, safely.

The model writes short Markdown: paragraphs, bullet or numbered lists, **bold**,
`code`, the odd heading and simple pipe tables, plus citations like [S03-C03].
Every piece of text is HTML-escaped FIRST, then only this small, known set of
formatting is turned into tags, so nothing in an answer can inject HTML or
scripts. Citations become links to the stored chunk on the source page.
"""

from __future__ import annotations

import re

from markupsafe import Markup, escape

CHUNK_ID = r"S\d{2}-C\d{2}"
CITATION = re.compile(r"\[((?:" + CHUNK_ID + r")(?:\s*[,;]\s*" + CHUNK_ID + r")*)\]")
BULLET = re.compile(r"^\s*[-*•]\s+(.*)$")
NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
HEADING = re.compile(r"^\s*#{1,6}\s+(.*)$")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _link(chunk_id: str) -> str:
    return (
        f'<a class="text-link" href="/sources/{chunk_id[:3]}#{chunk_id}">{chunk_id}</a>'
    )


def inline(text: str) -> str:
    """Escape, then bold / italic / code / citation links. Returns HTML text."""
    html = str(escape(text))
    html = re.sub(r"`([^`]+)`", r"<code>\1</code>", html)
    html = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html)
    html = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", html)
    return CITATION.sub(
        lambda m: "["
        + ", ".join(_link(c) for c in re.findall(CHUNK_ID, m.group(1)))
        + "]",
        html,
    )


def _cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def _table(rows: list[str]) -> str:
    head, body = _cells(rows[0]), [_cells(r) for r in rows[2:]]
    out = ['<div class="table-wrap"><table><thead><tr>']
    out += [f"<th>{inline(c)}</th>" for c in head]
    out.append("</tr></thead><tbody>")
    for row in body:
        out.append("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in row) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def render_answer(text: str) -> Markup:
    """Markdown answer -> safe HTML (Markup), block by block."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if "|" in line and TABLE_RULE.match(nxt):
            rows = [line, nxt]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(lines[i])
                i += 1
            blocks.append(_table(rows))
            continue
        for pattern, tag in ((BULLET, "ul"), (NUMBERED, "ol")):
            if pattern.match(line):
                items = []
                while i < len(lines) and pattern.match(lines[i]):
                    items.append(f"<li>{inline(pattern.match(lines[i]).group(1))}</li>")
                    i += 1
                blocks.append(f"<{tag}>{''.join(items)}</{tag}>")
                break
        else:
            heading = HEADING.match(line)
            if heading:
                blocks.append(
                    f'<p class="answer-heading">{inline(heading.group(1))}</p>'
                )
                i += 1
                continue
            para = []
            while (
                i < len(lines)
                and lines[i].strip()
                and not any(p.match(lines[i]) for p in (BULLET, NUMBERED, HEADING))
                and not (
                    "|" in lines[i]
                    and i + 1 < len(lines)
                    and TABLE_RULE.match(lines[i + 1])
                )
            ):
                para.append(inline(lines[i].strip()))
                i += 1
            blocks.append("<p>" + "<br>".join(para) + "</p>")
    return Markup("".join(blocks))
