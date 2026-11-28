"""Turn Mistral markdown / HTML block content into plain text lines."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_LIST_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_QUOTE_RE = re.compile(r"^\s*>\s?")
_EMPH_RE = re.compile(r"(\*\*|__|\*|_|~~|`)(?=\S)(.+?)(?<=\S)\1")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_ESC_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|<>~])")


class _TableText(HTMLParser):
    """Collect table rows as lines, cells separated by spaces."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self.outside: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None:
            if self._row is None:
                self._row = []
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if any(self._row):
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)
        else:
            self.outside.append(data)


def html_table_to_lines(content: str) -> list[str]:
    p = _TableText()
    p.feed(content)
    p.close()
    lines = [" ".join(c for c in row if c) for row in p.rows]
    if not lines:
        text = " ".join("".join(p.outside).split())
        return [text] if text else []
    return lines


def _clean_inline(line: str) -> str:
    line = _IMG_RE.sub("", line)
    line = _LINK_RE.sub(r"\1", line)
    line = _HEADING_RE.sub("", line)
    line = _QUOTE_RE.sub("", line)
    line = _LIST_RE.sub(lambda m: m.group(0) if m.group(0).strip()[0].isdigit() else "", line)
    for _ in range(2):
        line = _EMPH_RE.sub(r"\2", line)
    line = _ESC_RE.sub(r"\1", line)
    return " ".join(html.unescape(line).split())


def content_to_lines(content: str) -> list[str]:
    """Convert a block's markdown/html content to plain text lines.

    Each returned line is a *logical* line (a paragraph may be one line here
    and span several visual lines on the page).
    """
    if not content:
        return []
    if "<table" in content.lower() or "<tr" in content.lower():
        out: list[str] = []
        # Text around/between tables
        parts = re.split(r"(?is)(<table.*?</table>)", content)
        for part in parts:
            if part.lower().startswith("<table"):
                out.extend(html_table_to_lines(part))
            else:
                out.extend(content_to_lines(part))
        return out
    if "<" in content and ">" in content:
        content = re.sub(r"(?i)<br\s*/?>", "\n", content)
        content = re.sub(r"<[^>]+>", " ", content)
    lines: list[str] = []
    for raw in content.splitlines():
        if _MD_TABLE_SEP_RE.match(raw) and "-" in raw:
            continue
        if raw.strip().startswith("|") and raw.strip().endswith("|"):
            cells = [c.strip() for c in raw.strip().strip("|").split("|")]
            raw = " ".join(c for c in cells if c)
        line = _clean_inline(raw)
        if line:
            lines.append(line)
    return lines


def markdown_to_text(md: str) -> str:
    return "\n".join(content_to_lines(md))
