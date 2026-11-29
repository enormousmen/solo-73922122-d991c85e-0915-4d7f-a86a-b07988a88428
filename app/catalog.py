"""Image catalog: layers, digests, sizes and their backing source files."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class CatalogError(ValueError):
    """Raised when the catalog file is malformed."""


@dataclass(frozen=True)
class LayerSpec:
    id: str
    digest: str
    size_bytes: int
    source: Path
    description: str = ""

    @property
    def hex(self) -> str:
        return self.digest.split(":", 1)[1]


@dataclass(frozen=True)
class ImageSpec:
    name: str
    layer_ids: tuple[str, ...]
    description: str = ""

    def total_bytes(self, layers: dict[str, LayerSpec]) -> int:
        return sum(layers[layer_id].size_bytes for layer_id in self.layer_ids)


@dataclass(frozen=True)
class Catalog:
    layers: dict[str, LayerSpec]
    images: dict[str, ImageSpec]
    image_order: tuple[str, ...] = field(default_factory=tuple)
    layers_by_digest: dict[str, LayerSpec] = field(default_factory=dict)

    def image_layers(self, name: str) -> tuple[LayerSpec, ...]:
        image = self.images[name]
        return tuple(self.layers[layer_id] for layer_id in image.layer_ids)

    @classmethod
    def load(cls, path: Path | str) -> "Catalog":
        path = Path(path)
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise CatalogError(f"catalog file not found: {path}") from exc
        except yaml.YAMLError as exc:
            raise CatalogError(f"catalog is not valid YAML: {exc}") from exc

        if not isinstance(raw, dict):
            raise CatalogError("catalog root must be a mapping")

        base = path.parent
        layers: dict[str, LayerSpec] = {}
        by_digest: dict[str, LayerSpec] = {}
        for layer_id, item in (raw.get("layers") or {}).items():
            if not isinstance(item, dict):
                raise CatalogError(f"layer {layer_id!r} must be a mapping")
            digest = str(item.get("digest", ""))
            if not _DIGEST_RE.fullmatch(digest):
                raise CatalogError(f"layer {layer_id!r} has invalid digest: {digest!r}")
            try:
                size = int(item["size_bytes"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CatalogError(f"layer {layer_id!r} has invalid size_bytes") from exc
            if size <= 0:
                raise CatalogError(f"layer {layer_id!r} size must be positive")
            source = Path(str(item.get("source", "")))
            if not source.is_absolute():
                source = base / source
            source = source.resolve()
            if not source.is_file():
                raise CatalogError(f"layer {layer_id!r} source missing: {source}")
            actual = source.stat().st_size
            if actual != size:
                raise CatalogError(
                    f"layer {layer_id!r} source is {actual} bytes, catalog says {size}"
                )
            if digest in by_digest:
                raise CatalogError(f"duplicate digest {digest} for layer {layer_id!r}")
            spec = LayerSpec(
                id=str(layer_id),
                digest=digest,
                size_bytes=size,
                source=source,
                description=str(item.get("description", "")),
            )
            layers[spec.id] = spec
            by_digest[digest] = spec

        if not layers:
            raise CatalogError("catalog contains no layers")

        images: dict[str, ImageSpec] = {}
        order: list[str] = []
        for item in raw.get("images") or []:
            if not isinstance(item, dict):
                raise CatalogError("each image must be a mapping")
            name = str(item.get("name", "")).strip()
            if not name:
                raise CatalogError("image name must not be empty")
            if name in images:
                raise CatalogError(f"duplicate image name: {name}")
            layer_ids = item.get("layers") or []
            if not isinstance(layer_ids, list) or not layer_ids:
                raise CatalogError(f"image {name!r} must list at least one layer")
            seen: set[str] = set()
            for layer_id in layer_ids:
                if layer_id not in layers:
                    raise CatalogError(f"image {name!r} references unknown layer {layer_id!r}")
                if layer_id in seen:
                    raise CatalogError(f"image {name!r} repeats layer {layer_id!r}")
                seen.add(layer_id)
            spec = ImageSpec(
                name=name,
                layer_ids=tuple(str(layer_id) for layer_id in layer_ids),
                description=str(item.get("description", "")),
            )
            images[name] = spec
            order.append(name)

        if not images:
            raise CatalogError("catalog contains no images")

        return cls(
            layers=layers,
            images=images,
            image_order=tuple(order),
            layers_by_digest=by_digest,
        )
