"""Minimal client for the Mistral OCR API."""

from __future__ import annotations

import base64
import logging
import time
from typing import Any

import httpx

from .config import Settings

logger = logging.getLogger("mistral_ocr_azure.mistral")


class MistralError(RuntimeError):
    pass


class MistralOCRClient:
    def __init__(self, settings: Settings) -> None:
        if not settings.mistral_api_key:
            raise MistralError("MISTRAL_API_KEY is not set")
        self.s = settings
        self._client = httpx.Client(
            base_url=settings.mistral_base_url,
            headers={"Authorization": f"Bearer {settings.mistral_api_key}"},
            timeout=settings.mistral_timeout,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "MistralOCRClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        delay = 2.0
        for attempt in range(5):
            try:
                r = self._client.request(method, url, **kw)
            except httpx.TransportError as e:
                if attempt == 4:
                    raise MistralError(f"Mistral API not reachable: {e}") from e
                logger.warning("Mistral transport error (%s), retrying in %.0fs", e, delay)
            else:
                if r.status_code < 400:
                    return r
                if r.status_code not in (429, 500, 502, 503, 504) or attempt == 4:
                    raise MistralError(f"Mistral API error {r.status_code}: {r.text[:500]}")
                logger.warning("Mistral API returned %s, retrying in %.0fs", r.status_code, delay)
            time.sleep(delay)
            delay *= 2
        raise MistralError("unreachable")  # pragma: no cover

    def _document_url(self, pdf_bytes: bytes) -> tuple[str, str | None]:
        """Return (document_url, uploaded_file_id)."""
        if len(pdf_bytes) <= self.s.mistral_inline_max_bytes:
            b64 = base64.b64encode(pdf_bytes).decode("ascii")
            return f"data:application/pdf;base64,{b64}", None
        r = self._request(
            "POST",
            "/v1/files",
            data={"purpose": "ocr"},
            files={"file": ("document.pdf", pdf_bytes, "application/pdf")},
        )
        file_id = r.json()["id"]
        r = self._request("GET", f"/v1/files/{file_id}/url", params={"expiry": 1})
        return r.json()["url"], file_id

    def ocr_pdf(self, pdf_bytes: bytes) -> dict[str, Any]:
        """Run OCR on a PDF and return the raw JSON response."""
        url, file_id = self._document_url(pdf_bytes)
        try:
            body = {
                "model": self.s.mistral_model,
                "document": {"type": "document_url", "document_url": url},
                "include_blocks": True,
                "include_image_base64": False,
                "table_format": "html",
            }
            r = self._request("POST", "/v1/ocr", json=body)
            return r.json()
        finally:
            if file_id:
                try:
                    self._client.delete(f"/v1/files/{file_id}")
                except httpx.HTTPError:
                    logger.warning("Could not delete uploaded file %s", file_id)
