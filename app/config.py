"""Brand configuration loader and Pydantic v2 validation."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

REPO_ROOT = Path(__file__).resolve().parent.parent
ALL_ACTIONS = ("reattempt", "address", "prepaid", "rto")
ALL_LANGUAGES = ("en", "hinglish", "hi", "ta", "tanglish")
VALID_TONES = ("warm", "formal", "concise")


class BrandConfig(BaseModel):
    actions: list[str] = Field(default_factory=lambda: list(ALL_ACTIONS))
    languages: list[str] = Field(default_factory=lambda: list(ALL_LANGUAGES))
    tone: Literal["warm", "formal", "concise"] = "warm"
    voice_fallback: bool | None = None

    @field_validator("actions")
    @classmethod
    def _validate_actions(cls, value: list[str]) -> list[str]:
        invalid = [a for a in value if a not in ALL_ACTIONS]
        if invalid:
            raise ValueError(f"Unsupported actions: {invalid}")
        return list(dict.fromkeys(value))

    @field_validator("languages")
    @classmethod
    def _validate_languages(cls, value: list[str]) -> list[str]:
        invalid = [lang for lang in value if lang not in ALL_LANGUAGES]
        if invalid:
            raise ValueError(f"Unsupported languages: {invalid}")
        return list(dict.fromkeys(value))


def load_brands(path: str | Path | None = None) -> dict[str, BrandConfig]:
    target = Path(path) if path is not None else Path(os.getenv("BRANDS_CONFIG") or (REPO_ROOT / "config" / "brands.json"))
    if not target.exists():
        return {}
    with open(target, encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("Brands config must be a JSON object mapping brand name to config.")
    return {str(name): BrandConfig.model_validate(cfg or {}) for name, cfg in raw.items()}


def get_brand_config(brands: dict[str, BrandConfig], name: str | None) -> BrandConfig:
    if name and name in brands:
        return brands[name]
    return BrandConfig()
