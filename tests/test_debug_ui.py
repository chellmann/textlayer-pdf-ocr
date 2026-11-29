from __future__ import annotations

import time
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.config import Settings

from .samples import fake_ocr_factory, make_mixed_pdf

AZ = "/documentintelligence/documentModels/prebuilt-read"
KEY = {"Ocp-Apim-Subscription-Key": "k"}


class FakeClient:
    answer = None

    def __init__(self, s):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ocr_pdf(self, data):
        return FakeClient.answer(data)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    pdf, gts = make_mixed_pdf()
    FakeClient.answer = fake_ocr_factory([gts[1], gts[2]])
    monkeypatch.setattr(main, "MistralOCRClient", FakeClient)
    main.JOBS.clear()

    clients: list[TestClient] = []

    def configure(**kw):
        s = Settings(mistral_api_key="x", api_key="k", work_dir=str(tmp_path / "work"), **kw)
        monkeypatch.setattr(main, "settings", s)
        monkeypatch.setattr(main, "_sem", None)
        c = TestClient(main.app)
        c.__enter__()  # run the app's event loop between requests
        clients.append(c)
        return c

    yield configure, pdf, tmp_path / "work"
    for c in clients:
        c.__exit__(None, None, None)


def _azure_roundtrip(c: TestClient, pdf: bytes) -> tuple[str, dict, bytes]:
    r = c.post(f"{AZ}:analyze?api-version=2024-11-30", content=pdf,
               headers={**KEY, "Content-Type": "application/pdf"})
    assert r.status_code == 202
    jid = r.headers["apim-request-id"]
    for _ in range(100):
        res = c.get(f"{AZ}/analyzeResults/{jid}", headers=KEY).json()
        if res["status"] in ("succeeded", "failed"):
            break
        time.sleep(0.05)
    out = c.get(f"{AZ}/analyzeResults/{jid}/pdf", headers=KEY)
    return jid, res, out.content


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


def test_normal_mode_keeps_nothing(setup):
    configure, pdf, work = setup
    c = configure()
    jid, res, out = _azure_roundtrip(c, pdf)
    assert res["status"] == "succeeded" and out[:5] == b"%PDF-"
    assert jid not in main.JOBS  # dropped once the PDF was fetched
    assert c.get(f"{AZ}/analyzeResults/{jid}", headers=KEY).status_code == 404
    assert _files(work) == []
    for path in ("/debug", "/debug/documents", "/debug/logs"):
        assert c.get(path).status_code == 404
    assert c.post("/debug/process", content=pdf).status_code == 404


def test_failed_job_dropped_after_status_read(setup):
    configure, pdf, _ = setup
    c = configure()

    def boom(_):
        raise RuntimeError("mistral down")

    FakeClient.answer = boom
    jid, res, _ = _azure_roundtrip(c, pdf)
    assert res["status"] == "failed" and "mistral down" in res["error"]["message"]
    assert jid not in main.JOBS


def test_unfetched_results_expire(setup):
    configure, pdf, _ = setup
    c = configure(result_ttl_seconds=0)
    r = c.post(f"{AZ}:analyze", content=pdf, headers={**KEY, "Content-Type": "application/pdf"})
    jid = r.headers["apim-request-id"]
    for _ in range(100):
        if main.JOBS[jid].status == "succeeded":
            break
        time.sleep(0.05)
    main._cleanup()
    assert jid not in main.JOBS


def test_startup_removes_debug_data_in_normal_mode(setup):
    configure, _, work = setup
    (work / "debug" / "old").mkdir(parents=True)
    (work / "debug" / "old" / "input.bin").write_bytes(b"x")
    (work / "leftover.pdf").write_bytes(b"x")
    configure()
    main._startup_cleanup()
    assert _files(work) == []


def test_debug_mode_upload_without_key(setup):
    configure, pdf, _ = setup
    c = configure(debug=True)
    assert "OCR Debug" in c.get("/debug").text
    r = c.post("/debug/process?filename=brief.pdf", content=pdf, headers={"Content-Type": "application/pdf"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert [p["ocr"] for p in j["pages"]] == [False, True, True]
    assert j["ocr_pages"] == 2 and "vierzehn" in j["content"]
    assert j["source"] == "upload" and j["filename"] == "brief.pdf" and j["status"] == "succeeded"
    assert any("done in" in l["message"] for l in j["logs"])

    doc = c.get(f"/debug/documents/{j['id']}").json()
    assert doc["content"] == j["content"]
    out = c.get(f"/debug/documents/{j['id']}/output.pdf")
    assert "vierzehn" in pymupdf.open(stream=out.content, filetype="pdf")[1].get_text()
    assert c.get(f"/debug/documents/{j['id']}/input").content == pdf
    png = c.get(f"/debug/documents/{j['id']}/pages/2.png")
    assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
    assert c.get(f"/debug/documents/{j['id']}/pages/9.png").status_code == 404
    assert c.get("/debug/documents/..%2F..%2Fetc").status_code == 404
    lines = c.get("/debug/logs").json()["lines"]
    assert any(l["doc"] == j["id"] for l in lines)


def test_debug_mode_records_paperless_jobs_and_keeps_last_n(setup):
    configure, pdf, work = setup
    c = configure(debug=True, debug_keep=2)
    ids = []
    for _ in range(3):
        jid, res, out = _azure_roundtrip(c, pdf)
        assert res["status"] == "succeeded" and out[:5] == b"%PDF-"
        assert jid not in main.JOBS
        ids.append(jid)
        time.sleep(0.02)  # distinct mtimes
    docs = c.get("/debug/documents").json()["documents"]
    assert [d["id"] for d in docs] == ids[:0:-1]
    assert all(d["source"] == "paperless" for d in docs)
    assert c.get(f"/debug/documents/{ids[0]}").status_code == 404
    assert len(list((work / "debug").iterdir())) == 2


def test_debug_force_ocr(setup, monkeypatch):
    configure, pdf, _ = setup
    c = configure(debug=True)
    sent: list[int] = []

    def ocr(d):
        sent.append(pymupdf.open(stream=d, filetype="pdf").page_count)
        return {"pages": []}

    FakeClient.answer = ocr
    r = c.post("/debug/process?force_ocr=1", content=pdf)
    assert r.status_code == 200, r.text
    assert r.json()["force_ocr"] is True and sent == [3]
