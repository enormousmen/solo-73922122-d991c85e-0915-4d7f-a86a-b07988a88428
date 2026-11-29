"""Generate the demo catalog and the layer payload files it references.

Layers are shared between images on purpose so the "copy once, serve many
orders" rule is visible in the UI.  Every payload is deterministic, which
keeps digests stable across regenerations.

Usage:
    python -m scripts.generate_catalog
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
LAYERS_DIR = ROOT / "catalog" / "layers"
CATALOG_PATH = ROOT / "catalog" / "catalog.yaml"

# chunk seed, size in MiB, human description
LAYER_DEFS = {
    "base-debian": (1, 2, "Debian slim 根文件系统"),
    "runtime-python": (2, 3, "Python 3.11 运行时"),
    "libs-openssl": (3, 1, "OpenSSL 共享库"),
    "libs-sqlite": (4, 1, "SQLite 共享库"),
    "app-web": (5, 2, "Web 应用代码"),
    "app-worker": (6, 2, "后台任务代码"),
    "assets-ui": (7, 3, "前端静态资源"),
    "model-weights": (8, 4, "推理模型权重"),
    "metrics-agent": (9, 1, "监控采集代理"),
}

IMAGES = [
    (
        "gateway:1.4",
        ["base-debian", "runtime-python", "libs-openssl", "app-web"],
        "反向代理网关",
    ),
    (
        "api-server:2.1",
        ["base-debian", "runtime-python", "libs-openssl", "libs-sqlite", "app-web"],
        "主 API 服务",
    ),
    (
        "worker:0.9",
        ["base-debian", "runtime-python", "libs-sqlite", "app-worker"],
        "异步任务处理",
    ),
    (
        "console:3.0",
        ["base-debian", "runtime-python", "assets-ui", "app-web"],
        "管理控制台",
    ),
    (
        "inference:1.2",
        ["base-debian", "runtime-python", "model-weights", "libs-openssl"],
        "离线推理服务",
    ),
    (
        "monitor:0.4",
        ["base-debian", "metrics-agent", "libs-openssl"],
        "边缘监控采集",
    ),
]

CHUNK = 64 * 1024


def payload(seed: int, size: int) -> bytes:
    """Deterministic pseudo-random payload with a readable size."""
    out = bytearray()
    counter = 0
    while len(out) < size:
        digest = hashlib.sha256(f"{seed}:{counter}".encode()).digest()
        out.extend(digest)
        counter += 1
    return bytes(out[:size])


def build_layer(seed: int, mib: int, marker: str) -> tuple[str, int]:
    LAYERS_DIR.mkdir(parents=True, exist_ok=True)
    size = mib * 1024 * 1024
    data = payload(seed, size)
    # Embed a human-readable marker at the start without changing the size.
    marker_bytes = json.dumps({"marker": marker}).encode()
    data = marker_bytes + data[len(marker_bytes):] if len(marker_bytes) < size else data
    digest = hashlib.sha256(data).hexdigest()
    path = LAYERS_DIR / f"{marker}.layer.bin"
    path.write_bytes(data)
    return digest, size


def main() -> None:
    layers: dict[str, dict] = {}
    for layer_id, (seed, mib, description) in LAYER_DEFS.items():
        digest, size = build_layer(seed, mib, layer_id)
        layers[layer_id] = {
            "digest": f"sha256:{digest}",
            "size_bytes": size,
            "source": f"layers/{layer_id}.layer.bin",
            "description": description,
        }

    images = [
        {"name": name, "layers": list(layer_ids), "description": description}
        for name, layer_ids, description in IMAGES
    ]

    document = {
        "version": 1,
        "generated_by": "scripts/generate_catalog.py",
        "layers": layers,
        "images": images,
    }
    CATALOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CATALOG_PATH.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    print(f"wrote {CATALOG_PATH} with {len(layers)} layers and {len(images)} images")


if __name__ == "__main__":
    main()
