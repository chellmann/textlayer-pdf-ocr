"""PDF analysis and invisible text layer generation.

Pipeline:
  1. Load input (PDF or image) as a PDF.
  2. Build a copy of the document with all real text removed ("graphics
     copy"). It holds only what a reader sees but cannot search: scans,
     embedded images and text drawn as vector paths.
  3. Decide per page whether it needs OCR: no or unreadable text, or ink in
     the graphics copy that is not covered by existing text.
  4. Send only those pages to Mistral, taken from the graphics copy, so that
     Mistral does not return text the page already has.
  5. For every Mistral block that is not already covered by existing text,
     detect the visual text lines inside the block on the rendered page and
     place the block's words there as invisible text (render mode 3),
     stretched horizontally to the line width.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np
import pymupdf

from .config import Settings
from .textutil import content_to_lines

logger = logging.getLogger("mistral_ocr_azure.pdf")

# Block types whose content is not text on the page.
_SKIP_BLOCK_TYPES = {"image", "signature"}

_RENDER_ZOOM = 150 / 72  # line detection resolution


# ----------------------------------------------------------------------
# Loading
# ----------------------------------------------------------------------
def load_as_pdf(data: bytes) -> pymupdf.Document:
    """Open bytes as PDF; images (incl. multi-page TIFF) are converted."""
    if data[:5] == b"%PDF-" or data[:1024].find(b"%PDF-") != -1:
        doc = pymupdf.open(stream=data, filetype="pdf")
        if doc.needs_pass:
            raise ValueError("PDF is password protected")
        return doc
    img = pymupdf.open(stream=data)
    pdf_bytes = img.convert_to_pdf()
    img.close()
    return pymupdf.open(stream=pdf_bytes, filetype="pdf")


# ----------------------------------------------------------------------
# Graphics copy (all real text removed)
# ----------------------------------------------------------------------
def strip_text(doc: pymupdf.Document) -> pymupdf.Document:
    """Copy of ``doc`` without any text objects (visible or invisible).
    Images and vector graphics stay, so text that exists only as pixels or
    paths remains visible."""
    out = pymupdf.open(stream=doc.tobytes(), filetype="pdf")
    for page in out:
        if not page.get_text("words"):
            continue
        # Annotation coordinates are unrotated on some PyMuPDF versions and
        # rotated on others; covering both is harmless.
        for r in {tuple(page.rect), tuple(page.rect * page.derotation_matrix)}:
            page.add_redact_annot(pymupdf.Rect(r))
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_NONE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )
    return out


_INK_DPI = 72  # 1 px = 1 pt^2


def _runs_mask(dark: np.ndarray, length: int, axis: int) -> np.ndarray:
    """Pixels that belong to a straight run of at least ``length`` dark
    pixels along ``axis`` (table borders, rules, frames)."""
    a = dark if axis == 1 else dark.T
    h, w = a.shape
    if w < length:
        return np.zeros_like(dark)
    c = np.zeros((h, w + 1), dtype=np.int32)
    np.cumsum(a, axis=1, out=c[:, 1:])
    full = (c[:, length:] - c[:, :-length]) == length  # run starts here
    starts = np.zeros((h, w + 1), dtype=np.int32)
    starts[:, : full.shape[1]] = full
    cs = np.cumsum(starts, axis=1)
    covered = (cs[:, :w] - np.pad(cs, ((0, 0), (length, 0)))[:, :w]) > 0
    return covered if axis == 1 else covered.T


def uncovered_ink(gpage: pymupdf.Page, words: list[tuple[pymupdf.Rect, str]]) -> float:
    """Area in pt^2 of dark pixels on the graphics copy of a page that lie
    neither under an existing word nor on a long straight line."""
    pix = gpage.get_pixmap(dpi=_INK_DPI, colorspace=pymupdf.csGRAY, alpha=False)
    if pix.width < 2 or pix.height < 2:
        return 0.0
    gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, : pix.width]
    dark = gray < 160
    if not dark.any():
        return 0.0
    # Long straight lines, detected on a lighter threshold to catch their
    # anti-aliased edges, widened by one pixel.
    ink = gray < 235
    lines = _runs_mask(ink, 40, 1) | _runs_mask(ink, 40, 0)
    lines[1:] |= lines[:-1].copy()
    lines[:-1] |= lines[1:].copy()
    lines[:, 1:] |= lines[:, :-1].copy()
    lines[:, :-1] |= lines[:, 1:].copy()
    dark &= ~lines
    sx, sy = pix.width / gpage.rect.width, pix.height / gpage.rect.height
    for r, _ in words:  # words are in displayed coordinates, like the pixmap
        x0, y0 = max(0, int((r.x0 - 2) * sx)), max(0, int((r.y0 - 2) * sy))
        x1, y1 = int((r.x1 + 2) * sx) + 1, int((r.y1 + 2) * sy) + 1
        dark[y0:y1, x0:x1] = False
    return float(dark.sum()) / (sx * sy)


# ----------------------------------------------------------------------
# Page analysis
# ----------------------------------------------------------------------
@dataclass
class PageInfo:
    index: int
    needs_ocr: bool
    reason: str
    garbage: bool = False
    words: list[tuple[pymupdf.Rect, str]] = field(default_factory=list)

    @property
    def has_good_text(self) -> bool:
        return bool(self.words) and not self.garbage


def _is_garbage(text: str) -> bool:
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return False
    bad = 0
    for c in chars:
        cat = unicodedata.category(c)
        if c == "�" or cat in ("Co", "Cc", "Cn", "Cs"):
            bad += 1
    return bad / len(chars) > 0.3


def analyse_page(page: pymupdf.Page, s: Settings, gpage: pymupdf.Page | None = None) -> PageInfo:
    """``gpage`` is the same page from :func:`strip_text`."""
    # get_text() and get_image_info() report unrotated coordinates; Mistral
    # and the line detection work in displayed (rotated) coordinates.
    rot = page.rotation_matrix
    words = [(pymupdf.Rect(w[:4]) * rot, w[4]) for w in page.get_text("words")]
    text = "".join(w for _, w in words)
    nchars = len(text)
    garbage = _is_garbage(text)
    info = PageInfo(page.number, False, "", garbage, words)

    if s.force_ocr:
        info.needs_ocr, info.reason = True, "force_ocr"
        return info
    if garbage:
        info.needs_ocr, info.reason = True, "unreadable text layer"
        return info

    page_area = abs(page.rect) or 1.0
    images = [(pymupdf.Rect(i["bbox"]) * rot) & page.rect for i in page.get_image_info()]
    big_images = [r for r in images if not r.is_empty and abs(r) / page_area >= s.image_area_threshold]

    if nchars < s.min_page_chars:
        if big_images or page.get_cdrawings():
            info.needs_ocr, info.reason = True, f"only {nchars} chars of text"
        else:
            info.reason = "blank page"
        return info

    for r in big_images:
        inside = sum(len(w) for wr, w in words if r.contains((wr.tl + wr.br) / 2))
        # Rough text density expected for a text-bearing image: one char per
        # ~400 pt^2 (a 12pt line is ~ 12 x 6 per char = 72 pt^2, plus spacing).
        if inside < max(s.min_page_chars, abs(r) / 4000):
            info.needs_ocr, info.reason = True, "image area without text layer"
            return info

    if gpage is not None and s.graphics_ink_min > 0:
        ink = uncovered_ink(gpage, words)
        if ink >= s.graphics_ink_min:
            info.needs_ocr, info.reason = True, f"graphics without text layer ({ink:.0f} pt²)"
            return info

    info.reason = "has text layer"
    return info


# ----------------------------------------------------------------------
# Line detection
# ----------------------------------------------------------------------
def _otsu(gray: np.ndarray) -> float:
    hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    total = gray.size
    sum_all = np.dot(np.arange(256), hist)
    w_b = sum_b = 0.0
    best_t, best_var = 128.0, -1.0
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        var = w_b * w_f * (m_b - m_f) ** 2
        if var > best_var:
            best_var, best_t = var, t
    return best_t


def detect_lines(page: pymupdf.Page, rect: pymupdf.Rect) -> list[pymupdf.Rect]:
    """Find text line bands inside ``rect`` (page coordinates) by horizontal
    projection of dark pixels in the rendered page."""
    clip = rect & page.rect
    if clip.is_empty or clip.width < 2 or clip.height < 2:
        return []
    pix = page.get_pixmap(matrix=pymupdf.Matrix(_RENDER_ZOOM, _RENDER_ZOOM), clip=clip,
                          colorspace=pymupdf.csGRAY, alpha=False)
    if pix.width < 2 or pix.height < 2:
        return []
    gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, : pix.width]
    if int(gray.max()) - int(gray.min()) < 40:
        return []
    thr = min(_otsu(gray), 200)
    dark = gray < thr
    # Ignore long horizontal rules (table borders, underlines)
    row_ink = dark.sum(axis=1)
    rule_rows = row_ink > 0.85 * pix.width
    dark[rule_rows] = False
    row_ink = dark.sum(axis=1)

    min_ink = max(1, int(0.003 * pix.width))
    has_ink = row_ink >= min_ink
    bands: list[list[int]] = []
    y = 0
    while y < pix.height:
        if has_ink[y]:
            y0 = y
            while y < pix.height and has_ink[y]:
                y += 1
            bands.append([y0, y])
        else:
            y += 1
    if not bands:
        return []

    heights = sorted(b[1] - b[0] for b in bands)
    med = heights[len(heights) // 2]
    # Merge bands separated by tiny gaps (dots of i/ä, accents) and drop specks
    merged: list[list[int]] = []
    for b in bands:
        if merged and b[0] - merged[-1][1] <= max(1, 0.25 * med) and (b[1] - merged[-1][0]) < 1.8 * med:
            merged[-1][1] = b[1]
        else:
            merged.append(b)
    merged = [b for b in merged if b[1] - b[0] >= max(3, 0.35 * med)]

    out: list[pymupdf.Rect] = []
    for y0, y1 in merged:
        cols = np.nonzero(dark[y0:y1].any(axis=0))[0]
        if cols.size == 0:
            continue
        x0, x1 = int(cols[0]), int(cols[-1]) + 1
        out.append(pymupdf.Rect(
            clip.x0 + x0 / _RENDER_ZOOM,
            clip.y0 + y0 / _RENDER_ZOOM,
            clip.x0 + x1 / _RENDER_ZOOM,
            clip.y0 + y1 / _RENDER_ZOOM,
        ))
    return out


def distribute_words(lines: list[str], bands: list[pymupdf.Rect]) -> list[tuple[pymupdf.Rect, str]]:
    """Assign the text of ``lines`` to visual ``bands``."""
    lines = [l for l in lines if l.strip()]
    if not lines or not bands:
        return []
    if len(lines) == len(bands):
        return list(zip(bands, lines))

    words = " ".join(lines).split()
    if len(bands) > len(words):
        # More bands than words: keep the widest bands, in vertical order.
        keep = sorted(sorted(range(len(bands)), key=lambda i: -bands[i].width)[: len(words)])
        bands = [bands[i] for i in keep]
    total_w = sum(b.width for b in bands)
    total_c = sum(len(w) + 1 for w in words)
    out: list[tuple[pymupdf.Rect, str]] = []
    wi = 0
    cum_w = 0.0
    for bi, band in enumerate(bands):
        cum_w += band.width
        remaining_bands = len(bands) - bi - 1
        if remaining_bands == 0:
            chunk = words[wi:]
        else:
            target = total_c * cum_w / total_w
            done = sum(len(w) + 1 for w in words[:wi])
            chunk = []
            # leave at least one word for every remaining band
            while wi < len(words) - remaining_bands:
                nxt = done + len(words[wi]) + 1
                if chunk and abs(nxt - target) > abs(done - target):
                    break
                chunk.append(words[wi])
                done = nxt
                wi += 1
            if not chunk and wi < len(words):
                chunk = [words[wi]]
                wi += 1
        if chunk:
            out.append((band, " ".join(chunk)))
    return out


def _even_bands(rect: pymupdf.Rect, n: int) -> list[pymupdf.Rect]:
    n = max(1, n)
    h = rect.height / n
    return [pymupdf.Rect(rect.x0, rect.y0 + i * h, rect.x1, rect.y0 + (i + 1) * h) for i in range(n)]


# ----------------------------------------------------------------------
# Text layer
# ----------------------------------------------------------------------
def _load_font(font_path: str | None) -> pymupdf.Font:
    """FONT_PATH if set, else Noto Sans from pymupdf-fonts, else Helvetica."""
    if font_path:
        try:
            return pymupdf.Font(fontfile=font_path)
        except Exception:
            logger.warning("Font %s could not be loaded, using default font", font_path)
    try:
        return pymupdf.Font("notos")
    except Exception:  # pragma: no cover - pymupdf-fonts missing
        logger.warning("pymupdf-fonts not installed, falling back to Helvetica (Latin-1 only)")
        return pymupdf.Font("helv")


class TextLayerWriter:
    def __init__(self, font_path: str | None) -> None:
        self.font = _load_font(font_path)
        self.asc = self.font.ascender
        self.desc = self.font.descender  # negative
        if self.asc - self.desc <= 0:
            self.asc, self.desc = 0.9, -0.2

    def write_line(self, page: pymupdf.Page, rect: pymupdf.Rect, text: str) -> None:
        """Write ``text`` invisibly so that it covers ``rect`` (displayed page
        coordinates)."""
        text = text.strip()
        if not text or rect.width <= 0 or rect.height <= 0:
            return
        fontsize = rect.height / (self.asc - self.desc)
        length = self.font.text_length(text, fontsize=fontsize)
        if length <= 0:
            return
        sx = rect.width / length
        # Baseline in displayed coordinates -> unrotated page coordinates
        start = pymupdf.Point(rect.x0, rect.y1 + self.desc * fontsize) * page.derotation_matrix
        tw = pymupdf.TextWriter(page.rect)
        tw.append(start, text, font=self.font, fontsize=fontsize)
        morph = pymupdf.Matrix(sx, 1)
        if page.rotation:
            morph = morph * pymupdf.Matrix(page.rotation)
        tw.write_text(page, render_mode=3, morph=(start, morph))


@dataclass
class PageResult:
    index: int
    ocr: bool
    reason: str
    text: str
    lines: list[tuple[pymupdf.Rect, str]] = field(default_factory=list)
    # Lines of the text layer the page already had (only filled for OCR pages
    # that kept their text; for other pages ``lines`` is the existing text).
    existing: list[tuple[pymupdf.Rect, str]] = field(default_factory=list)


def apply_mistral_page(
    page: pymupdf.Page,
    info: PageInfo,
    mpage: dict[str, Any],
    writer: TextLayerWriter,
    gpage: pymupdf.Page | None = None,
) -> PageResult:
    """Place Mistral's text on ``page``. Line detection runs on ``gpage``
    (graphics copy) when given, so existing text does not create extra lines."""
    dims = mpage.get("dimensions") or {}
    pw, ph = page.rect.width, page.rect.height
    sx = pw / dims["width"] if dims.get("width") else 1.0
    sy = ph / dims["height"] if dims.get("height") else 1.0

    blocks = mpage.get("blocks")
    if not blocks:
        # Older model without blocks: whole page as one block.
        blocks = [{
            "type": "text",
            "content": mpage.get("markdown", ""),
            "top_left_x": 0, "top_left_y": 0,
            "bottom_right_x": dims.get("width") or pw, "bottom_right_y": dims.get("height") or ph,
        }]
    tables = {t.get("id"): t.get("content", "") for t in mpage.get("tables") or []}

    placed: list[tuple[pymupdf.Rect, str]] = []
    texts: list[str] = []
    for b in blocks:
        btype = b.get("type", "text")
        if btype in _SKIP_BLOCK_TYPES:
            continue
        content = b.get("content") or ""
        if btype == "table" and b.get("table_id") in tables and not content.strip().startswith("<"):
            content = tables[b["table_id"]] or content
        lines = content_to_lines(content)
        if not lines:
            continue
        rect = pymupdf.Rect(
            b["top_left_x"] * sx, b["top_left_y"] * sy,
            b["bottom_right_x"] * sx, b["bottom_right_y"] * sy,
        ) & page.rect
        if rect.is_empty:
            continue

        if info.has_good_text:
            inside = sum(len(w) for wr, w in info.words if rect.contains((wr.tl + wr.br) / 2))
            block_chars = sum(len(l.replace(" ", "")) for l in lines)
            if inside >= 0.3 * block_chars:
                continue  # already machine-readable

        bands = detect_lines(gpage if gpage is not None else page, rect)
        if not bands:
            bands = _even_bands(rect, len(lines))
        for brect, btext in distribute_words(lines, bands):
            writer.write_line(page, brect, btext)
            placed.append((brect, btext))
        texts.append("\n".join(lines))

    if info.has_good_text:
        # Mixed page: let the final text layer define the reading order.
        text = page.get_text(sort=True)
    else:
        text = "\n\n".join(texts)
    return PageResult(page.number, True, info.reason, text, placed)


def _page_text_lines(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, str]]:
    out = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            t = "".join(span["text"] for span in line["spans"]).strip()
            if t:
                out.append((pymupdf.Rect(line["bbox"]) * page.rotation_matrix, t))
    return out


@dataclass
class ProcessResult:
    pdf: bytes
    content: str
    pages: list[PageResult]
    page_sizes: list[tuple[float, float]]
    ocr_pages: int


def process_document(
    data: bytes,
    s: Settings,
    ocr_func: Callable[[bytes], dict[str, Any]],
) -> ProcessResult:
    """Full pipeline. ``ocr_func`` receives a PDF (only the pages that need
    OCR) and returns the Mistral OCR JSON response."""
    doc = load_as_pdf(data)
    gdoc = strip_text(doc)
    infos = [analyse_page(p, s, g) for p, g in zip(doc, gdoc)]
    todo = [i.index for i in infos if i.needs_ocr]
    logger.info(
        "Document with %d pages, %d need OCR: %s",
        len(infos), len(todo), ", ".join(f"{i.index + 1} ({i.reason})" for i in infos if i.needs_ocr) or "-",
    )

    mpages: dict[int, dict[str, Any]] = {}
    if todo:
        sub = pymupdf.open()
        for idx in todo:
            # Pages with good text go out without it: Mistral only sees what
            # is missing. Pages with no or garbage text go out as they are.
            src = gdoc if infos[idx].has_good_text and not s.force_ocr else doc
            sub.insert_pdf(src, from_page=idx, to_page=idx)
        sub_bytes = sub.tobytes(garbage=3, deflate=True)
        sub.close()
        resp = ocr_func(sub_bytes)
        for n, mp in enumerate(resp.get("pages", [])):
            sub_idx = mp.get("index", n)
            if 0 <= sub_idx < len(todo):
                mpages[todo[sub_idx]] = mp

    writer = TextLayerWriter(s.font_path)
    results: list[PageResult] = []
    for page, gpage, info in zip(doc, gdoc, infos):
        if info.index in mpages:
            existing = _page_text_lines(page) if info.has_good_text else []
            r = apply_mistral_page(page, info, mpages[info.index], writer, gpage)
            r.existing = existing
            results.append(r)
        else:
            results.append(PageResult(info.index, False, info.reason, page.get_text(sort=True)))

    for r, page in zip(results, doc):
        if not r.ocr:
            r.lines = _page_text_lines(page)

    if todo:
        try:
            doc.subset_fonts()
        except Exception as e:  # pragma: no cover
            logger.warning("Font subsetting failed: %s", e)
    gdoc.close()
    pdf = doc.tobytes(garbage=3, deflate=True)
    sizes = [(p.rect.width, p.rect.height) for p in doc]
    doc.close()

    content = "\n\n".join(r.text.strip() for r in results if r.text.strip())
    return ProcessResult(pdf, content, results, sizes, len(mpages))
