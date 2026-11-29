"""Configuration from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    mistral_api_key: str | None = field(default_factory=lambda: os.getenv("MISTRAL_API_KEY"))
    mistral_base_url: str = field(
        default_factory=lambda: os.getenv("MISTRAL_BASE_URL", "https://api.mistral.ai").rstrip("/")
    )
    mistral_model: str = field(default_factory=lambda: os.getenv("MISTRAL_MODEL", "mistral-ocr-latest"))
    mistral_timeout: float = field(default_factory=lambda: float(os.getenv("MISTRAL_TIMEOUT", "300")))
    # Base64 data URLs above this size are uploaded through the Files API instead.
    mistral_inline_max_bytes: int = field(
        default_factory=lambda: int(os.getenv("MISTRAL_INLINE_MAX_BYTES", str(20 * 1024 * 1024)))
    )

    # Key that clients (paperless) must send as Ocp-Apim-Subscription-Key.
    # Empty / unset disables the check.
    api_key: str | None = field(default_factory=lambda: os.getenv("API_KEY") or None)

    # A page counts as machine-readable if it has at least this many
    # non-whitespace characters in its existing text layer ...
    min_page_chars: int = field(default_factory=lambda: int(os.getenv("MIN_PAGE_CHARS", "20")))
    # ... and no large image area without text on it.
    image_area_threshold: float = field(
        default_factory=lambda: float(os.getenv("IMAGE_AREA_THRESHOLD", "0.10"))
    )
    # A page with a text layer still goes to OCR if, after removing all real
    # text, at least this much ink (pt^2, outside existing words and long
    # lines) is left: letterheads as vector paths, logos, stamps, small scans.
    # 0 disables the check.
    graphics_ink_min: float = field(default_factory=lambda: float(os.getenv("GRAPHICS_INK_MIN", "150")))
    # Ignore existing text and OCR everything.
    force_ocr: bool = field(default_factory=lambda: _bool("FORCE_OCR", False))

    # Optional TTF/OTF for the invisible text layer; default: Noto Sans.
    font_path: str | None = field(default_factory=lambda: os.getenv("FONT_PATH") or None)
    work_dir: str = field(default_factory=lambda: os.getenv("WORK_DIR", "/tmp/mistral-ocr-azure"))
    # Results nobody fetches are dropped after this many seconds.
    result_ttl_seconds: int = field(default_factory=lambda: int(os.getenv("RESULT_TTL_SECONDS", "3600")))
    max_concurrent_jobs: int = field(default_factory=lambda: int(os.getenv("MAX_CONCURRENT_JOBS", "2")))
    # Debug mode: keep the last DEBUG_KEEP documents (input, output, report,
    # logs) under WORK_DIR/debug and serve the web UI at /debug without API
    # key. Off: nothing is written to disk, results are dropped once fetched.
    debug: bool = field(default_factory=lambda: _bool("DEBUG", False))
    debug_keep: int = field(default_factory=lambda: int(os.getenv("DEBUG_KEEP", "20")))


settings = Settings()
