"""Key/value website settings in TB_Web_Settings (site password hash + session version, model endpoints)."""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from lib.db_conn import Db_conn

db = Db_conn()


def get_setting(key: str) -> Optional[str]:
    row = db.fetch_one("SELECT value FROM TB_Web_Settings WHERE key = %s", (key,))
    return row["value"] if row else None


def set_setting(key: str, value: str) -> None:
    db.execute(
        """
        INSERT INTO TB_Web_Settings (key, value, updated_at) VALUES (%s, %s, NOW())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
        """,
        (key, value),
    )


# LLM / embedding endpoint overrides, read by the worker (polls every ~10 s) and by lib/embed.py.
# Keep in sync with MODEL_SETTING_KEYS in civic_tracker/worker.py. Empty/absent = the worker's .env value.
MODEL_KEYS = ("llm_base_url", "llm_model", "embed_base_url", "embed_model")
MODELS_IN_USE_KEY = "worker_models_in_use"


def get_settings(keys) -> Dict[str, str]:
    rows = db.fetch_all("SELECT key, value FROM TB_Web_Settings WHERE key = ANY(%s)", (list(keys),))
    return {r["key"]: r["value"] for r in rows}


def model_settings() -> Dict[str, str]:
    stored = get_settings(MODEL_KEYS)
    return {k: stored.get(k, "") for k in MODEL_KEYS}


def save_model_settings(values: Dict[str, str]) -> None:
    for k in MODEL_KEYS:
        set_setting(k, (values.get(k) or "").strip())


def models_in_use() -> Optional[Dict[str, Any]]:
    """What the worker reports it is using ({"in_use", "env_defaults", "applied_at"}), or None."""
    raw = get_setting(MODELS_IN_USE_KEY)
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def site_password_version() -> str:
    return get_setting("site_password_version") or ""


def site_password_is_set() -> bool:
    return bool(get_setting("site_password_hash"))
