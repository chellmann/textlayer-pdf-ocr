from __future__ import annotations

import pymupdf

from app.config import Settings
from app.pdfproc import process_document, strip_text

from .samples import HEADER, fake_ocr_factory, make_letterhead_pdf

S = Settings(mistral_api_key="x")


def test_strip_text_keeps_graphics():
    pdf, _ = make_letterhead_pdf()
    for rot in (0, 90):
        doc = pymupdf.open(stream=pdf, filetype="pdf")
        doc[0].set_rotation(rot)
        g = strip_text(doc)
        assert g[0].get_text().strip() == ""
        assert g[0].get_images() and g[0].get_drawings()
        assert "Zelle 11" in doc[0].get_text()  # original untouched


def test_letterhead_image_goes_to_ocr_without_real_text():
    pdf, gt = make_letterhead_pdf()
    sent: list[str] = []
    fake = fake_ocr_factory([gt])

    def ocr(data: bytes) -> dict:
        sent.append(pymupdf.open(stream=data, filetype="pdf")[0].get_text())
        return fake(data)

    res = process_document(pdf, S, ocr)
    assert res.pages[0].ocr and "graphics" in res.pages[0].reason
    assert sent == [""]  # Mistral gets the page without its real text
    out = pymupdf.open(stream=res.pdf, filetype="pdf")[0]
    text = out.get_text()
    assert "Musterfirma" in text
    assert text.count("Zelle 11") == 1 and text.count("Damen") == 1
    hit = out.search_for("Musterfirma")[0]
    assert 25 < hit.y0 < 70 and hit.x0 < 120, hit
    assert HEADER.split()[0] in res.content and "Zelle 22" in res.content
    assert res.pages[0].existing  # existing lines reported for the debug UI


def test_tables_and_rules_alone_do_not_trigger_ocr():
    doc = pymupdf.open(stream=make_letterhead_pdf()[0], filetype="pdf")
    page = doc[0]
    # remove the letterhead image, keep text + table lines
    page.add_redact_annot(pymupdf.Rect(55, 25, 465, 75))
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_REMOVE)
    assert not page.get_images()

    def never(_: bytes) -> dict:
        raise AssertionError("OCR must not be called")

    res = process_document(doc.tobytes(), S, never)
    assert not res.pages[0].ocr, res.pages[0].reason


def test_graphics_check_can_be_disabled():
    pdf, _ = make_letterhead_pdf()

    def never(_: bytes) -> dict:
        raise AssertionError("OCR must not be called")

    res = process_document(pdf, Settings(mistral_api_key="x", graphics_ink_min=0), never)
    assert not res.pages[0].ocr
