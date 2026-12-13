"""Probe the OpenAI-compatible LLM / embedding servers for the admin Settings page."""
from __future__ import annotations

from typing import Dict, List, Optional
from urllib.parse import urlparse

import httpx


def valid_base_url(url: str) -> bool:
    p = urlparse(url.strip())
    return p.scheme in ("http", "https") and bool(p.netloc)


def served_models(base_url: Optional[str], timeout: float = 3.0) -> Dict:
    """GET {base_url}/models -> {"ok": bool, "models": [ids], "error": str|None}. Short timeout: page render."""
    if not base_url:
        return {"ok": False, "models": [], "error": "no URL"}
    try:
        r = httpx.get(base_url.rstrip("/") + "/models", timeout=timeout,
                      headers={"Authorization": "Bearer local"})
        r.raise_for_status()
        models: List[str] = [m.get("id") for m in r.json().get("data", []) if m.get("id")]
        return {"ok": True, "models": models, "error": None}
    except Exception as exc:  # noqa: BLE001 - shown to the admin as-is
        return {"ok": False, "models": [], "error": f"{type(exc).__name__}: {exc}"[:200]}
