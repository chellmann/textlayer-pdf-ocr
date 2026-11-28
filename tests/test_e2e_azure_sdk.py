"""End-to-end: the official Azure SDK, called exactly like paperless-ngx does,
against this service, with a fake Mistral API behind it."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pymupdf
import pytest
import uvicorn
from fastapi import FastAPI, Request

pytest.importorskip("azure.ai.documentintelligence")

from azure.ai.documentintelligence import DocumentIntelligenceClient  # noqa: E402
from azure.ai.documentintelligence.models import (  # noqa: E402
    AnalyzeDocumentRequest,
    AnalyzeOutputOption,
    DocumentContentFormat,
)
from azure.core.credentials import AzureKeyCredential  # noqa: E402

import app.main as main  # noqa: E402
from app.config import Settings  # noqa: E402

from .samples import fake_ocr_factory, make_mixed_pdf  # noqa: E402


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serve(app, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return server
        time.sleep(0.05)
    raise RuntimeError("server did not start")


@pytest.fixture
def services(tmp_path, monkeypatch):
    pdf, gts = make_mixed_pdf()
    fake = fake_ocr_factory([gts[1], gts[2]])
    seen: list[dict] = []

    mistral = FastAPI()

    @mistral.post("/v1/ocr")
    async def ocr(request: Request):
        body = await request.json()
        seen.append({"auth": request.headers.get("authorization"), "body": body})
        import base64

        data = base64.b64decode(body["document"]["document_url"].split(",", 1)[1])
        return fake(data)

    mport, aport = _free_port(), _free_port()
    m_srv = _serve(mistral, mport)
    monkeypatch.setattr(main, "settings", Settings(
        mistral_api_key="mistral-secret",
        mistral_base_url=f"http://127.0.0.1:{mport}",
        api_key="paperless-key",
        work_dir=str(tmp_path / "work"),
    ))
    a_srv = _serve(main.app, aport)
    yield pdf, f"http://127.0.0.1:{aport}", seen
    a_srv.should_exit = True
    m_srv.should_exit = True


def _paperless_style_call(endpoint: str, key: str, file: Path, out: Path) -> str:
    """Copied from paperless-ngx src/paperless/parsers/remote.py."""
    client = DocumentIntelligenceClient(endpoint=endpoint, credential=AzureKeyCredential(key))
    try:
        with file.open("rb") as f:
            analyze_request = AnalyzeDocumentRequest(bytes_source=f.read())
            poller = client.begin_analyze_document(
                model_id="prebuilt-read",
                body=analyze_request,
                output_content_format=DocumentContentFormat.TEXT,
                output=[AnalyzeOutputOption.PDF],
                content_type="application/json",
            )
        poller.wait()
        result_id = poller.details["operation_id"]
        result = poller.result()
        with out.open("wb") as f:
            for chunk in client.get_analyze_result_pdf(model_id="prebuilt-read", result_id=result_id):
                f.write(chunk)
        return result.content
    finally:
        client.close()


def test_paperless_flow(services, tmp_path):
    pdf, endpoint, seen = services
    src = tmp_path / "in.pdf"
    src.write_bytes(pdf)
    out = tmp_path / "archive.pdf"

    content = _paperless_style_call(endpoint, "paperless-key", src, out)

    assert "Digitale Seite" in content
    assert "vierzehn Tagen" in content
    assert content.count("Kundennummer 4711") == 1
    assert len(seen) == 1 and seen[0]["auth"] == "Bearer mistral-secret"
    assert seen[0]["body"]["include_blocks"] is True

    doc = pymupdf.open(out)
    assert doc.page_count == 3
    assert "vierzehn" in doc[1].get_text()


def test_wrong_key_is_rejected(services, tmp_path):
    from azure.core.exceptions import ClientAuthenticationError, HttpResponseError

    pdf, endpoint, _ = services
    src = tmp_path / "in.pdf"
    src.write_bytes(pdf)
    with pytest.raises((ClientAuthenticationError, HttpResponseError)):
        _paperless_style_call(endpoint, "wrong", src, tmp_path / "x.pdf")
