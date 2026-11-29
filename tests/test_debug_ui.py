from __future__ import annotations

import pymupdf
import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.config import Settings

from .samples import fake_ocr_factory, make_mixed_pdf


@pytest.fixture
def client(tmp_path, monkeypatch):
    pdf, gts = make_mixed_pdf()
    fake = fake_ocr_factory([gts[1], gts[2]])

    class FakeClient:
        def __init__(self, s):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ocr_pdf(self, data):
            return fake(data)

    monkeypatch.setattr(main, "MistralOCRClient", FakeClient)
    monkeypatch.setattr(main, "settings", Settings(
        mistral_api_key="x", api_key="k", work_dir=str(tmp_path / "work")))
    return TestClient(main.app), pdf


def test_debug_page_served(client):
    c, _ = client
    r = c.get("/debug")
    assert r.status_code == 200 and "OCR Debug" in r.text


def test_debug_process_roundtrip(client):
    c, pdf = client
    assert c.post("/debug/process", content=pdf).status_code == 401
    h = {"Ocp-Apim-Subscription-Key": "k"}
    r = c.post("/debug/process", content=pdf, headers={**h, "Content-Type": "application/pdf"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert [p["ocr"] for p in j["pages"]] == [False, True, True]
    assert j["ocr_pages"] == 2 and "vierzehn" in j["content"]
    assert all(p["lines"] for p in j["pages"])

    out = c.get(f"/debug/results/{j['id']}/pdf", headers=h)
    assert out.status_code == 200
    assert "vierzehn" in pymupdf.open(stream=out.content, filetype="pdf")[1].get_text()
    png = c.get(f"/debug/results/{j['id']}/pages/2.png", headers=h)
    assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
    assert c.get(f"/debug/results/{j['id']}/pages/9.png", headers=h).status_code == 404
    # debug results are not reachable through the Azure API and vice versa
    assert c.get(f"/documentintelligence/documentModels/prebuilt-read/analyzeResults/{j['id']}/pdf",
                 headers=h).status_code == 404


def test_debug_force_ocr(client, monkeypatch):
    c, pdf = client
    sent: list[int] = []

    def ocr(self, d):
        sent.append(pymupdf.open(stream=d, filetype="pdf").page_count)
        return {"pages": []}

    monkeypatch.setattr(main.MistralOCRClient, "ocr_pdf", ocr)
    r = c.post("/debug/process?force_ocr=1", content=pdf, headers={"Ocp-Apim-Subscription-Key": "k"})
    assert r.status_code == 200, r.text
    assert r.json()["force_ocr"] is True and sent == [3]


def test_debug_ui_can_be_disabled(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(main, "settings", Settings(debug_ui=False))
    assert c.get("/debug").status_code == 404
