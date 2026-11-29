"""Azure AI Document Intelligence compatible API backed by Mistral OCR.

Implements the subset of the Document Intelligence REST API (2024-11-30)
that paperless-ngx uses:

  POST /documentintelligence/documentModels/{modelId}:analyze
  GET  /documentintelligence/documentModels/{modelId}/analyzeResults/{resultId}
  GET  /documentintelligence/documentModels/{modelId}/analyzeResults/{resultId}/pdf

Plus a small debug web UI at /debug (disable with DEBUG_UI=false).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import dataclasses
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pymupdf
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from .config import settings
from .mistral import MistralOCRClient
from .pdfproc import ProcessResult, process_document

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("mistral_ocr_azure")

API_VERSION = "2024-11-30"
SUPPORTED_MODELS = {"prebuilt-read", "prebuilt-layout", "prebuilt-document"}
PREFIX = "/documentintelligence"

app = FastAPI(title="Mistral OCR – Azure Document Intelligence compatible API")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


@dataclass
class Job:
    id: str
    model_id: str
    status: str = "notStarted"
    created: str = field(default_factory=_now)
    updated: str = field(default_factory=_now)
    created_ts: float = field(default_factory=time.time)
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    pdf_path: Path | None = None


JOBS: dict[str, Job] = {}
_sem: asyncio.Semaphore | None = None


def _work_dir() -> Path:
    p = Path(settings.work_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _check_auth(request: Request) -> JSONResponse | None:
    if not settings.api_key:
        return None
    key = request.headers.get("ocp-apim-subscription-key")
    if key is None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            key = auth[7:]
    if key != settings.api_key:
        return _error(401, "401", "Access denied due to invalid subscription key or wrong API endpoint.")
    return None


def _cleanup() -> None:
    cutoff = time.time() - settings.result_ttl_seconds
    for jid in [j.id for j in JOBS.values() if j.created_ts < cutoff and j.status in ("succeeded", "failed")]:
        job = JOBS.pop(jid)
        if job.pdf_path:
            job.pdf_path.unlink(missing_ok=True)


def _analyze_result(job: Job, res: ProcessResult) -> dict[str, Any]:
    pages = []
    offset = 0
    page_texts = [p.text.strip() for p in res.pages]
    for i, (pr, (w, h)) in enumerate(zip(res.pages, res.page_sizes)):
        text = page_texts[i]
        span_len = len(text)
        lines = []
        for rect, t in pr.lines:
            x0, y0, x1, y1 = (v / 72 for v in (rect.x0, rect.y0, rect.x1, rect.y1))
            lines.append({
                "content": t,
                "polygon": [round(v, 4) for v in (x0, y0, x1, y0, x1, y1, x0, y1)],
                "spans": [],
            })
        pages.append({
            "pageNumber": i + 1,
            "angle": 0,
            "width": round(w / 72, 4),
            "height": round(h / 72, 4),
            "unit": "inch",
            "words": [],
            "lines": lines,
            "spans": [{"offset": offset, "length": span_len}] if span_len else [],
        })
        if text:
            offset += span_len + 2  # "\n\n" separator
    return {
        "apiVersion": API_VERSION,
        "modelId": job.model_id,
        "stringIndexType": "textElements",
        "content": res.content,
        "pages": pages,
        "styles": [],
        "contentFormat": "text",
    }


def _run_job(job: Job, data: bytes) -> None:
    def ocr(pdf_bytes: bytes) -> dict[str, Any]:
        with MistralOCRClient(settings) as client:
            return client.ocr_pdf(pdf_bytes)

    start = time.time()
    res = process_document(data, settings, ocr)
    pdf_path = _work_dir() / f"{job.id}.pdf"
    pdf_path.write_bytes(res.pdf)
    job.pdf_path = pdf_path
    job.result = _analyze_result(job, res)
    logger.info(
        "Job %s done in %.1fs: %d pages, %d sent to Mistral",
        job.id, time.time() - start, len(res.pages), res.ocr_pages,
    )


async def _worker(job: Job, data: bytes) -> None:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(settings.max_concurrent_jobs)
    async with _sem:
        job.status = "running"
        job.updated = _now()
        try:
            await asyncio.to_thread(_run_job, job, data)
            job.status = "succeeded"
        except Exception as e:  # noqa: BLE001
            logger.exception("Job %s failed", job.id)
            job.status = "failed"
            job.error = {"code": "InternalServerError", "message": str(e)}
        job.updated = _now()


async def _read_document(request: Request) -> bytes | JSONResponse:
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    body = await request.body()
    if ctype in ("application/json", "text/json", ""):
        if not body:
            return _error(400, "InvalidRequest", "Request body is empty.")
        try:
            payload = await request.json()
        except Exception:
            return _error(400, "InvalidRequest", "Invalid JSON body.")
        b64 = payload.get("base64Source")
        if b64:
            try:
                return base64.b64decode(b64, validate=False)
            except (binascii.Error, ValueError):
                return _error(400, "InvalidContent", "base64Source is not valid base64.")
        if payload.get("urlSource"):
            return _error(400, "InvalidRequest", "urlSource is not supported, send base64Source.")
        return _error(400, "InvalidRequest", "Either base64Source or urlSource is required.")
    # Raw binary upload (application/pdf, image/*, application/octet-stream)
    if not body:
        return _error(400, "InvalidRequest", "Request body is empty.")
    return body


@app.post(PREFIX + "/documentModels/{model_spec:path}")
async def analyze(model_spec: str, request: Request) -> Response:
    if not model_spec.endswith(":analyze"):
        return _error(404, "NotFound", "Resource not found.")
    if (err := _check_auth(request)) is not None:
        return err
    model_id = model_spec[: -len(":analyze")]
    if model_id not in SUPPORTED_MODELS:
        return _error(404, "ModelNotFound", f"Model '{model_id}' is not supported by this service.")
    if not settings.mistral_api_key:
        return _error(500, "InternalServerError", "MISTRAL_API_KEY is not configured.")
    data = await _read_document(request)
    if isinstance(data, JSONResponse):
        return data

    _cleanup()
    job = Job(id=str(uuid.uuid4()), model_id=model_id)
    JOBS[job.id] = job
    asyncio.create_task(_worker(job, data))

    api_version = request.query_params.get("api-version", API_VERSION)
    base = str(request.base_url).rstrip("/")
    location = (
        f"{base}{PREFIX}/documentModels/{model_id}/analyzeResults/{job.id}?api-version={api_version}"
    )
    return Response(status_code=202, headers={"Operation-Location": location, "apim-request-id": job.id})


def _get_job(model_id: str, result_id: str) -> Job | JSONResponse:
    job = JOBS.get(result_id)
    if job is None or job.model_id != model_id:
        return _error(404, "NotFound", "Resource not found.")
    return job


@app.get(PREFIX + "/documentModels/{model_id}/analyzeResults/{result_id}")
async def get_result(model_id: str, result_id: str, request: Request) -> Response:
    if (err := _check_auth(request)) is not None:
        return err
    job = _get_job(model_id, result_id)
    if isinstance(job, JSONResponse):
        return job
    body: dict[str, Any] = {
        "status": job.status,
        "createdDateTime": job.created,
        "lastUpdatedDateTime": job.updated,
    }
    if job.status == "succeeded":
        body["analyzeResult"] = job.result
    elif job.status == "failed":
        body["error"] = job.error
    headers = {} if job.status in ("succeeded", "failed") else {"Retry-After": "1"}
    return JSONResponse(body, headers=headers)


@app.get(PREFIX + "/documentModels/{model_id}/analyzeResults/{result_id}/pdf")
async def get_result_pdf(model_id: str, result_id: str, request: Request) -> Response:
    if (err := _check_auth(request)) is not None:
        return err
    job = _get_job(model_id, result_id)
    if isinstance(job, JSONResponse):
        return job
    if job.status != "succeeded" or not job.pdf_path or not job.pdf_path.exists():
        return _error(404, "NotFound", "PDF result is not available.")
    return FileResponse(job.pdf_path, media_type="application/pdf")


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "jobs": len(JOBS), "mistral_configured": bool(settings.mistral_api_key)}


# ----------------------------------------------------------------------
# Debug web UI
# ----------------------------------------------------------------------
DEBUG_MODEL = "debug"
_DEBUG_HTML = Path(__file__).with_name("static") / "debug.html"


def _debug_job(result_id: str) -> Job | JSONResponse:
    job = JOBS.get(result_id)
    if job is None or job.model_id != DEBUG_MODEL or not job.pdf_path or not job.pdf_path.exists():
        return _error(404, "NotFound", "Debug result not found.")
    return job


def _debug_lines(lines: list) -> list[dict[str, Any]]:
    return [{"bbox": [round(v, 2) for v in (r.x0, r.y0, r.x1, r.y1)], "text": t} for r, t in lines]


def _debug_report(res: ProcessResult, s: Any, seconds: float) -> dict[str, Any]:
    return {
        "seconds": round(seconds, 2),
        "force_ocr": s.force_ocr,
        "model": s.mistral_model,
        "ocr_pages": res.ocr_pages,
        "content": res.content,
        "pages": [
            {
                "number": p.index + 1,
                "ocr": p.ocr,
                "reason": p.reason,
                "width": round(w, 2),
                "height": round(h, 2),
                "text": p.text.strip(),
                "lines": _debug_lines(p.lines),
                "existing": _debug_lines(p.existing),
            }
            for p, (w, h) in zip(res.pages, res.page_sizes)
        ],
    }


@app.get("/debug", include_in_schema=False)
async def debug_page() -> Response:
    if not settings.debug_ui:
        return _error(404, "NotFound", "Resource not found.")
    return HTMLResponse(_DEBUG_HTML.read_text(encoding="utf-8"))


@app.post("/debug/process", include_in_schema=False)
async def debug_process(request: Request) -> Response:
    """Process the raw request body synchronously and return a JSON report.
    ``?force_ocr=1`` overrides FORCE_OCR for this request."""
    if not settings.debug_ui:
        return _error(404, "NotFound", "Resource not found.")
    if (err := _check_auth(request)) is not None:
        return err
    if not settings.mistral_api_key:
        return _error(500, "InternalServerError", "MISTRAL_API_KEY is not configured.")
    data = await request.body()
    if not data:
        return _error(400, "InvalidRequest", "Request body is empty.")
    s = settings
    force = request.query_params.get("force_ocr")
    if force is not None:
        s = dataclasses.replace(s, force_ocr=force.strip().lower() in ("1", "true", "yes", "on"))

    def run() -> tuple[ProcessResult, float]:
        def ocr(pdf_bytes: bytes) -> dict[str, Any]:
            with MistralOCRClient(s) as client:
                return client.ocr_pdf(pdf_bytes)
        start = time.time()
        res = process_document(data, s, ocr)
        return res, time.time() - start

    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(settings.max_concurrent_jobs)
    _cleanup()
    try:
        async with _sem:
            res, seconds = await asyncio.to_thread(run)
    except Exception as e:  # noqa: BLE001
        logger.exception("Debug processing failed")
        return _error(500, "InternalServerError", f"{type(e).__name__}: {e}")

    job = Job(id=str(uuid.uuid4()), model_id=DEBUG_MODEL, status="succeeded")
    job.pdf_path = _work_dir() / f"{job.id}.pdf"
    job.pdf_path.write_bytes(res.pdf)
    JOBS[job.id] = job
    report = _debug_report(res, s, seconds)
    report["id"] = job.id
    logger.info("Debug job %s done in %.1fs: %d pages, %d sent to Mistral",
                job.id, seconds, len(res.pages), res.ocr_pages)
    return JSONResponse(report)


@app.get("/debug/results/{result_id}/pdf", include_in_schema=False)
async def debug_pdf(result_id: str, request: Request) -> Response:
    if (err := _check_auth(request)) is not None:
        return err
    job = _debug_job(result_id)
    if isinstance(job, JSONResponse):
        return job
    return FileResponse(job.pdf_path, media_type="application/pdf", filename="ocr.pdf")


@app.get("/debug/results/{result_id}/pages/{number}.png", include_in_schema=False)
async def debug_page_png(result_id: str, number: int, request: Request) -> Response:
    if (err := _check_auth(request)) is not None:
        return err
    job = _debug_job(result_id)
    if isinstance(job, JSONResponse):
        return job

    def render() -> bytes | None:
        with pymupdf.open(job.pdf_path) as doc:
            if not 1 <= number <= doc.page_count:
                return None
            return doc[number - 1].get_pixmap(dpi=110).tobytes("png")

    png = await asyncio.to_thread(render)
    if png is None:
        return _error(404, "NotFound", "Page not found.")
    return Response(png, media_type="image/png")
