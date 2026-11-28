from __future__ import annotations

import pymupdf

from app.config import Settings
from app.pdfproc import process_document
from app.textutil import content_to_lines

from .samples import PARA1, TITLE, fake_ocr_factory, make_mixed_pdf, make_scanned_pdf

S = Settings(mistral_api_key="x")


def _find(page: pymupdf.Page, word: str) -> pymupdf.Rect:
    hits = page.search_for(word)
    assert hits, f"'{word}' not found on page {page.number + 1}"
    return hits[0] * page.rotation_matrix


def test_content_to_lines():
    assert content_to_lines("# Titel **fett**") == ["Titel fett"]
    assert content_to_lines("- Punkt eins\n- Punkt zwei") == ["Punkt eins", "Punkt zwei"]
    assert content_to_lines("<table><tr><th>A</th><td>1</td></tr><tr><td>B</td><td>2</td></tr></table>") == [
        "A 1", "B 2"]
    assert content_to_lines("| a | b |\n|---|---|\n| 1 | 2 |") == ["a b", "1 2"]
    assert content_to_lines("Preis 5\\*3") == ["Preis 5*3"]


def test_scanned_page_gets_positioned_text_layer():
    pdf, gts = make_scanned_pdf()
    ocr = fake_ocr_factory(gts)
    res = process_document(pdf, S, ocr)
    assert ocr.calls == [1]
    assert TITLE in res.content and "vierzehn" in res.content
    doc = pymupdf.open(stream=res.pdf, filetype="pdf")
    page = doc[0]
    # The original renderer placed the title at y 80..102 and the paragraph from y 140.
    t = _find(page, "Rechnung")
    assert 70 < t.y0 < 110 and t.x0 < 90, t
    w = _find(page, "vierzehn")
    assert 140 < w.y0 < 230, w
    # "Sehr" starts the paragraph at the left margin
    s = _find(page, "Sehr")
    assert abs(s.x0 - 60) < 15 and abs(s.y0 - 140) < 15, s
    # text is invisible
    spans = [s for b in page.get_text("rawdict")["blocks"] for l in b.get("lines", []) for s in l["spans"]]
    assert spans
    assert "3 Tr" in doc[0].read_contents().decode("latin-1") or "3 Tr" in "".join(
        doc.xref_stream(x).decode("latin-1", "ignore") for x in page.get_contents())


def test_only_unreadable_pages_are_sent():
    pdf, gts = make_mixed_pdf()
    ocr = fake_ocr_factory([gts[1], gts[2]])
    res = process_document(pdf, S, ocr)
    assert ocr.calls == [2]  # pages 2 and 3, not page 1
    assert [p.ocr for p in res.pages] == [False, True, True]
    doc = pymupdf.open(stream=res.pdf, filetype="pdf")
    # page 1 unchanged
    assert "Digitale Seite" in doc[0].get_text()
    # page 3: digital header must not be duplicated, scan part added
    t3 = doc[2].get_text()
    assert t3.count("Kundennummer 4711") == 1, t3
    assert "vierzehn" in t3
    # content contains everything once
    assert res.content.count("Kundennummer 4711") == 1
    assert res.content.count("Digitale Seite") == 1


def test_born_digital_pdf_skips_ocr():
    doc = pymupdf.open()
    p = doc.new_page()
    p.insert_text((50, 80), "Nur digitaler Text auf dieser Seite, ganz ohne Bilder.", fontsize=12)
    pdf = doc.tobytes()
    ocr = fake_ocr_factory([])

    def never(_: bytes) -> dict:
        raise AssertionError("OCR must not be called")

    res = process_document(pdf, S, never)
    assert res.ocr_pages == 0
    assert "digitaler Text" in res.content


def test_image_input_and_rotation():
    pdf, gts = make_scanned_pdf()
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    png = doc[0].get_pixmap(matrix=pymupdf.Matrix(200 / 72, 200 / 72)).tobytes("png")
    res = process_document(png, S, fake_ocr_factory(gts))
    out = pymupdf.open(stream=res.pdf, filetype="pdf")
    assert "vierzehn" in out[0].get_text()

    # Rotated page: page content is rotated 90 deg, displayed upright
    rot = pymupdf.open()
    pg = rot.new_page(width=842, height=595)
    # put image rotated so that /Rotate 90 displays it upright
    pg.insert_image(pg.rect, stream=png, rotate=-90)
    pg.set_rotation(90)
    _check_rotated(rot.tobytes(), gts)

    rot = pymupdf.open()
    pg = rot.new_page(width=842, height=595)
    pg.insert_image(pg.rect, stream=png, rotate=90)
    pg.set_rotation(270)
    _check_rotated(rot.tobytes(), gts)


def _check_rotated(rpdf, gts):
    res = process_document(rpdf, S, fake_ocr_factory(gts))
    out = pymupdf.open(stream=res.pdf, filetype="pdf")
    page = out[0]
    assert page.rect.width < page.rect.height
    w = _find(page, "Rechnung")
    assert 70 < w.y0 < 110 and w.x0 < 90 and w.width > w.height, w
    s = _find(page, "Sehr")
    assert abs(s.x0 - 60) < 15 and abs(s.y0 - 140) < 15, s
