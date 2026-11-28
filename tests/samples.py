"""Generate sample PDFs with known ground truth for tests."""

from __future__ import annotations

import pymupdf

PARA1 = (
    "Sehr geehrte Damen und Herren, hiermit erhalten Sie die Rechnung für den Monat "
    "November. Bitte überweisen Sie den Betrag innerhalb von vierzehn Tagen auf das "
    "unten angegebene Konto."
)
TITLE = "Rechnung Nr. 2026-1147"


def _scan_of(build, zoom: float = 200 / 72, rotate: int = 0) -> tuple[bytes, dict]:
    """Render a page built by ``build`` into an image-only PDF page.

    Returns (png bytes, ground truth blocks in image pixel coords)."""
    src = pymupdf.open()
    page = src.new_page(width=595, height=842)
    blocks = build(page)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csGRAY)
    gt = []
    for kind, rect, content in blocks:
        gt.append({
            "type": kind,
            "content": content,
            "top_left_x": int(rect.x0 * zoom) - 4,
            "top_left_y": int(rect.y0 * zoom) - 4,
            "bottom_right_x": int(rect.x1 * zoom) + 4,
            "bottom_right_y": int(rect.y1 * zoom) + 4,
        })
    return pix.tobytes("png"), {"blocks": gt, "dimensions": {"dpi": 200, "width": pix.width, "height": pix.height}}


def _letter(page: pymupdf.Page) -> list:
    out = []
    r1 = pymupdf.Rect(60, 80, 535, 110)
    page.insert_textbox(r1, TITLE, fontsize=18, fontname="hebo")
    out.append(("title", pymupdf.Rect(60, 80, 320, 102), "# " + TITLE))
    r2 = pymupdf.Rect(60, 140, 400, 260)
    page.insert_textbox(r2, PARA1, fontsize=11, fontname="helv")
    # actual used height: approx 5 lines * 11*1.2
    used = pymupdf.Rect(60, 140, 400, 140 + 6 * 11 * 1.2)
    out.append(("text", used, PARA1))
    return out


def make_scanned_pdf() -> tuple[bytes, list[dict]]:
    png, gt = _scan_of(_letter)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, stream=png)
    return doc.tobytes(), [gt]


def make_mixed_pdf() -> tuple[bytes, list[dict | None]]:
    """Page 1 born-digital, page 2 scan, page 3 born-digital text + embedded scan."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((60, 100), "Digitale Seite mit echtem Text, der erhalten bleiben soll.", fontsize=12)
    p1.insert_text((60, 120), "Zweite Zeile mit noch mehr maschinenlesbarem Inhalt.", fontsize=12)

    png, gt2 = _scan_of(_letter)
    p2 = doc.new_page(width=595, height=842)
    p2.insert_image(p2.rect, stream=png)

    p3 = doc.new_page(width=595, height=842)
    p3.insert_text((60, 60), "Kopfzeile digital: Kundennummer 4711", fontsize=12)
    # embedded scan in the lower half
    p3.insert_image(pymupdf.Rect(0, 421, 595, 842), stream=png)
    # Mistral would see the whole page: digital header + scaled scan blocks
    z = gt2["dimensions"]["width"] / 595
    blocks3 = [{
        "type": "text", "content": "Kopfzeile digital: Kundennummer 4711",
        "top_left_x": int(58 * z), "top_left_y": int(48 * z),
        "bottom_right_x": int(300 * z), "bottom_right_y": int(64 * z),
    }]
    for b in gt2["blocks"]:
        nb = dict(b)
        nb["top_left_x"] = int(b["top_left_x"] * 0.5 + 0)  # not exact; scan was scaled into half page
        nb["bottom_right_x"] = int(b["bottom_right_x"] * 0.5)
        nb["top_left_y"] = int(421 * z + b["top_left_y"] * 0.5)
        nb["bottom_right_y"] = int(421 * z + b["bottom_right_y"] * 0.5)
        blocks3.append(nb)
    gt3 = {"blocks": blocks3, "dimensions": gt2["dimensions"]}
    return doc.tobytes(), [None, gt2, gt3]


def fake_ocr_factory(gts_for_ocr_pages: list[dict]):
    """Return an ocr_func that answers with the given ground truth per sub-page."""
    calls: list[int] = []

    def ocr(pdf_bytes: bytes) -> dict:
        sub = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        calls.append(sub.page_count)
        assert sub.page_count == len(gts_for_ocr_pages), (sub.page_count, len(gts_for_ocr_pages))
        pages = []
        for i, gt in enumerate(gts_for_ocr_pages):
            md = "\n\n".join(b["content"] for b in gt["blocks"])
            pages.append({"index": i, "markdown": md, "images": [], "dimensions": gt["dimensions"],
                          "blocks": gt["blocks"]})
        return {"pages": pages, "model": "mistral-ocr-fake"}

    ocr.calls = calls  # type: ignore[attr-defined]
    return ocr
