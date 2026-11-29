"""Azure AI Document Intelligence compatible API backed by Mistral OCR.

Implements the subset of the Document Intelligence REST API (2024-11-30)
that paperless-ngx uses:

  POST /documentintelligence/documentModels/{modelId}:analyze
  GET  /documentintelligence/documentModels/{modelId}/analyzeResults/{resultId}
  GET  /documentintelligence/documentModels/{modelId}/analyzeResults/{resultId}/pdf

Data handling:
  Normal mode (DEBUG=false): documents and results live only in memory and
  are dropped as soon as the client has fetched the PDF (or the job failed
  and its status was read). Unfetched results expire after RESULT_TTL_SECONDS.
  Debug mode (DEBUG=true): additionally keeps input, output, report and logs
  of the last DEBUG_KEEP documents on disk and serves a web UI at /debug
  (no API key needed there).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import dataclasses
import logging
import os
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pymupdf
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from . import debugstore

from .config import settings
from .mistral import MistralOCRClient
from .pdfproc import ProcessResult, process_document

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("mistral_ocr_azure")
logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
LOGS = debugstore.LogBuffer()
logging.getLogger().addHandler(LOGS)

API_VERSION = "2024-11-30"
SUPPORTED_MODELS = {"prebuilt-read", "prebuilt-layout", "prebuilt-document"}
PREFIX = "/documentintelligence"



@asynccontextmanager
async def _lifespan(_: FastAPI):
    _startup_cleanup()
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Mistral OCR – Azure Document Intelligence compatible API", lifespan=_lifespan)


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
    pdf: bytes | None = None


JOBS: dict[str, Job] = {}
_sem: asyncio.Semaphore | None = None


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
    """Drop results nobody fetched within RESULT_TTL_SECONDS."""
    cutoff = time.time() - settings.result_ttl_seconds
    for jid in [j.id for j in JOBS.values() if j.created_ts < cutoff and j.status in ("succeeded", "failed")]:
        JOBS.pop(jid, None)
        logger.info("Job %s expired without being fetched, deleted", jid)


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(60)
        _cleanup()


def _debug_root() -> Path:
    return Path(settings.work_dir) / "debug"


def _store() -> debugstore.DebugStore:
    return debugstore.DebugStore(_debug_root(), settings.debug_keep)


def _startup_cleanup() -> None:
    """Remove files left by older versions and, in normal mode, any debug data."""
    wd = Path(settings.work_dir)
    if wd.is_dir():
        for f in wd.glob("*.pdf"):
            f.unlink(missing_ok=True)
    if not settings.debug:
        shutil.rmtree(_debug_root(), ignore_errors=True)
    else:
        try:
            _debug_root().mkdir(parents=True, exist_ok=True)
            probe = _debug_root() / ".write-test"
            probe.write_bytes(b"")
            probe.unlink()
            _store().prune()
        except OSError as e:
            logger.error("Debug mode: cannot write to %s (%s). Documents will not be kept; "
                         "check the owner of the volume (container user uid 10001).", _debug_root(), e)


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


def _process(doc_id: str, data: bytes, s: Any, source: str, filename: str | None
             ) -> tuple[ProcessResult | None, dict[str, Any] | None, Exception | None]:
    """Run the pipeline (in a worker thread). In debug mode the document is
    recorded in the debug store, successful or not."""
    debugstore.current_doc.set(doc_id)

    def ocr(pdf_bytes: bytes) -> dict[str, Any]:
        with MistralOCRClient(s) as client:
            return client.ocr_pdf(pdf_bytes)

    start = time.time()
    res: ProcessResult | None = None
    err: Exception | None = None
    logger.info("Document %s received from %s (%d bytes)", doc_id, source, len(data))
    try:
        res = process_document(data, s, ocr)
        logger.info("Document %s done in %.1fs: %d pages, %d sent to Mistral",
                    doc_id, time.time() - start, len(res.pages), res.ocr_pages)
    except Exception as e:  # noqa: BLE001
        logger.exception("Document %s failed", doc_id)
        err = e
    report = None
    if settings.debug:
        report = _debug_report(res, s, time.time() - start) if res else {
            "seconds": round(time.time() - start, 2), "force_ocr": s.force_ocr,
            "model": s.mistral_model, "ocr_pages": 0, "content": "", "pages": []}
        report.update({
            "id": doc_id, "created": _now(), "created_ts": time.time(), "source": source, "filename": filename,
            "status": "succeeded" if res else "failed",
            "error": f"{type(err).__name__}: {err}" if err else None,
            "logs": LOGS.since(0, doc=doc_id),
        })
        try:
            _store().save(doc_id, report, data, res.pdf if res else None)
        except OSError:
            logger.exception("Could not save debug record %s", doc_id)
    return res, report, err


def _semaphore() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(settings.max_concurrent_jobs)
    return _sem


async def _worker(job: Job, data: bytes) -> None:
    async with _semaphore():
        job.status = "running"
        job.updated = _now()
        res, _, err = await asyncio.to_thread(_process, job.id, data, settings, "paperless", None)
        del data
        if res is not None:
            job.pdf = res.pdf
            job.result = _analyze_result(job, res)
            job.status = "succeeded"
        else:
            job.status = "failed"
            job.error = {"code": "InternalServerError", "message": str(err)}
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
        JOBS.pop(job.id, None)  # nothing more to fetch
    headers = {} if job.status in ("succeeded", "failed") else {"Retry-After": "1"}
    return JSONResponse(body, headers=headers)


@app.get(PREFIX + "/documentModels/{model_id}/analyzeResults/{result_id}/pdf")
async def get_result_pdf(model_id: str, result_id: str, request: Request) -> Response:
    if (err := _check_auth(request)) is not None:
        return err
    job = _get_job(model_id, result_id)
    if isinstance(job, JSONResponse):
        return job
    if job.status != "succeeded" or job.pdf is None:
        return _error(404, "NotFound", "PDF result is not available.")
    # The PDF is the last thing paperless fetches: forget the job now.
    JOBS.pop(job.id, None)
    logger.info("Job %s fetched by client, deleted", job.id)
    return Response(job.pdf, media_type="application/pdf")


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "jobs": len(JOBS), "debug": settings.debug,
            "mistral_configured": bool(settings.mistral_api_key)}


# ----------------------------------------------------------------------
# Debug web UI (DEBUG=true only, no API key)
# ----------------------------------------------------------------------
_DEBUG_HTML = Path(__file__).with_name("static") / "debug.html"
_NOT_FOUND = lambda: _error(404, "NotFound", "Resource not found.")  # noqa: E731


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
    if not settings.debug:
        return _NOT_FOUND()
    return HTMLResponse(_DEBUG_HTML.read_text(encoding="utf-8"))


@app.post("/debug/process", include_in_schema=False)
async def debug_process(request: Request) -> Response:
    """Process the raw request body and return the debug report.
    ``?force_ocr=1`` overrides FORCE_OCR, ``?filename=`` is shown in the history."""
    if not settings.debug:
        return _NOT_FOUND()
    if not settings.mistral_api_key:
        return _error(500, "InternalServerError", "MISTRAL_API_KEY is not configured.")
    data = await request.body()
    if not data:
        return _error(400, "InvalidRequest", "Request body is empty.")
    s = settings
    force = request.query_params.get("force_ocr")
    if force is not None:
        s = dataclasses.replace(s, force_ocr=force.strip().lower() in ("1", "true", "yes", "on"))
    async with _semaphore():
        _, report, err = await asyncio.to_thread(
            _process, str(uuid.uuid4()), data, s, "upload", request.query_params.get("filename"))
    if report is None:  # pragma: no cover - debug switched off meanwhile
        return _error(500, "InternalServerError", str(err))
    return JSONResponse(report, status_code=200 if err is None else 500)


@app.get("/debug/documents", include_in_schema=False)
async def debug_documents() -> Response:
    if not settings.debug:
        return _NOT_FOUND()
    return JSONResponse({"keep": settings.debug_keep, "documents": _store().list()})


@app.get("/debug/documents/{doc_id}", include_in_schema=False)
async def debug_document(doc_id: str) -> Response:
    rep = _store().report(doc_id) if settings.debug else None
    return JSONResponse(rep) if rep else _NOT_FOUND()


@app.get("/debug/documents/{doc_id}/output.pdf", include_in_schema=False)
async def debug_output(doc_id: str) -> Response:
    p = _store().file(doc_id, "output.pdf") if settings.debug else None
    return FileResponse(p, media_type="application/pdf") if p else _NOT_FOUND()


@app.get("/debug/documents/{doc_id}/input", include_in_schema=False)
async def debug_input(doc_id: str) -> Response:
    p = _store().file(doc_id, "input.bin") if settings.debug else None
    if not p:
        return _NOT_FOUND()
    head = p.open("rb").read(1024)
    ctype = "application/pdf" if b"%PDF-" in head else "application/octet-stream"
    return FileResponse(p, media_type=ctype)


@app.get("/debug/documents/{doc_id}/pages/{number}.png", include_in_schema=False)
async def debug_page_png(doc_id: str, number: int) -> Response:
    p = _store().file(doc_id, "output.pdf") if settings.debug else None
    if not p:
        return _NOT_FOUND()

    def render() -> bytes | None:
        with pymupdf.open(p) as doc:
            if not 1 <= number <= doc.page_count:
                return None
            return doc[number - 1].get_pixmap(dpi=110).tobytes("png")

    png = await asyncio.to_thread(render)
    return Response(png, media_type="image/png") if png else _NOT_FOUND()


@app.get("/debug/logs", include_in_schema=False)
async def debug_logs(since: int = 0, doc: str | None = None) -> Response:
    if not settings.debug:
        return _NOT_FOUND()
    return JSONResponse({"lines": LOGS.since(since, doc)})
