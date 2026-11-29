"""Shared pytest fixtures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.cache import CacheManager  # noqa: E402
from app.catalog import Catalog, ImageSpec, LayerSpec  # noqa: E402
from app.config import Settings  # noqa: E402


def make_layer(root: Path, name: str, size: int, seed: int = 0) -> LayerSpec:
    """Write a deterministic payload and return its layer spec."""
    import hashlib

    data = bytes(((seed * 31 + i) % 251) for i in range(size))
    digest = hashlib.sha256(data).hexdigest()
    path = root / name
    path.write_bytes(data)
    return LayerSpec(
        id=name,
        digest=f"sha256:{digest}",
        size_bytes=size,
        source=path,
        description=name,
    )


@pytest.fixture
def build(tmp_path: Path):
    """Return a factory that builds a catalog and manager from compact specs."""

    def _build(
        layers: dict[str, tuple[int, int]],
        images: dict[str, list[str]],
        *,
        quota: int | None = None,
        chunk: int = 64 * 1024,
        delay_ms: int = 0,
    ):
        sources = tmp_path / "sources"
        sources.mkdir(exist_ok=True)
        layer_specs = {}
        for name, (size, seed) in layers.items():
            spec = make_layer(sources, f"{name}.bin", size, seed)
            spec = LayerSpec(
                id=name,
                digest=spec.digest,
                size_bytes=spec.size_bytes,
                source=spec.source,
                description=name,
            )
            layer_specs[spec.digest] = spec
        catalog = Catalog(
            layers={spec.id: spec for spec in layer_specs.values()},
            images={
                img: ImageSpec(name=img, layer_ids=tuple(ids))
                for img, ids in images.items()
            },
            image_order=tuple(images),
            layers_by_digest=layer_specs,
        )
        settings = Settings(
            quota_bytes=quota,
            data_dir=tmp_path / "data",
            catalog_path=tmp_path / "unused.yaml",
            chunk_bytes=chunk,
            delay_ms=delay_ms,
        )
        manager = CacheManager(catalog, settings)
        return manager, catalog

    return _build


def wait_until(predicate, timeout: float = 10.0, interval: float = 0.01):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not met within timeout")
