"""Runtime configuration.

All values can be supplied through environment variables so the same code
runs locally and inside the Docker Compose service.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgt]?i?b?)$", re.IGNORECASE)
_SIZE_SUFFIX = {
    "": 1,
    "b": 1,
    "k": 1000,
    "kb": 1000,
    "ki": 1024,
    "kib": 1024,
    "m": 1_000_000,
    "mb": 1_000_000,
    "mi": 1024**2,
    "mib": 1024**2,
    "g": 1_000_000_000,
    "gb": 1_000_000_000,
    "gi": 1024**3,
    "gib": 1024**3,
    "t": 1_000_000_000_000,
    "tb": 1_000_000_000_000,
    "ti": 1024**4,
    "tib": 1024**4,
}


def parse_size(value: object, default: int | None = None) -> int | None:
    """Parse ``"24MiB"``, ``"25165824"`` etc. into bytes."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"invalid size: {value!r}")
    if isinstance(value, (int, float)):
        return int(value)
    match = _SIZE_RE.fullmatch(str(value).strip())
    if not match:
        raise ValueError(f"invalid size: {value!r}")
    number, suffix = match.groups()
    return int(float(number) * _SIZE_SUFFIX[suffix.lower()])


def parse_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


@dataclass(frozen=True)
class Settings:
    """Immutable settings object, easy to construct explicitly in tests."""

    quota_bytes: int | None = None
    data_dir: Path = Path("data")
    catalog_path: Path = Path("catalog/catalog.yaml")
    chunk_bytes: int = 256 * 1024
    delay_ms: int = 50
    default_pause_after_bytes: int | None = None
    # Limits how much order history the API returns, keeps the UI readable.
    max_orders: int = 30

    def __post_init__(self) -> None:
        if self.chunk_bytes <= 0:
            raise ValueError("chunk_bytes must be positive")
        if self.delay_ms < 0:
            raise ValueError("delay_ms must not be negative")
        if self.quota_bytes is not None and self.quota_bytes <= 0:
            raise ValueError("quota_bytes must be positive")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        return cls(
            quota_bytes=parse_size(env.get("CACHE_QUOTA_BYTES")),
            data_dir=Path(env.get("CACHE_DATA_DIR", "data")),
            catalog_path=Path(env.get("CACHE_CATALOG", "catalog/catalog.yaml")),
            chunk_bytes=parse_size(env.get("COPY_CHUNK_BYTES"), 256 * 1024) or 256 * 1024,
            delay_ms=int(env.get("COPY_DELAY_MS", "50")),
            default_pause_after_bytes=parse_size(env.get("COPY_AUTO_PAUSE_BYTES")),
            max_orders=int(env.get("MAX_ORDERS", "30")),
        )
