"""Two-drive USB export of cached images.

The duty operator selects at least two complete images and provides the byte
capacity of each of the two USB drives.  Every image travels on exactly one
drive together with all of its layers; a layer shared by several images on
the same drive is stored only once.  Each drive receives an uncompressed tar
containing a manifest (image and layer digests) plus the cached layer
payloads.

Split rule: every assignment of the selected images to the two drives (both
drives non-empty) is sized *as the finished product* — manifest and tar
padding included — and the assignment with the smallest combined size wins.
Only that assignment is written.  If it exceeds a drive limit the request is
rejected and nothing is written at all.

While packages are being written the cache keeps working: pulls are accepted
and layers may be reclaimed.  Source layers are deliberately **not** pinned;
if one is reclaimed before it has been packed, the export fails, records the
reason, and delivers neither package.  Downloads open only after both
packages are complete.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tarfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from .cache import Conflict, NotFound
from .catalog import Catalog, ImageSpec, LayerSpec

if TYPE_CHECKING:
    from .cache import CacheManager

BLOCK = 512
# tarfile pads a closed archive to a whole number of 10 KiB records.
RECORD = BLOCK * 20

# 2 ** (n - 1) assignments are enumerated; keep n sane.
MAX_IMAGES = 16
# How many finished jobs are kept for download / inspection.
MAX_KEPT_JOBS = 10


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ExportError(Exception):
    """Base class for export errors surfaced to the API."""


class ExportValidation(ExportError):
    """Bad request input (HTTP 400)."""


class ExportRejected(ExportError):
    """The minimal split does not fit the drive limits (HTTP 507)."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


class ExportFailed(ExportError):
    """A package could not be written; recorded on the job."""


def tar_size(entry_sizes: list[int]) -> int:
    """Exact size of an uncompressed tar with the given member sizes.

    Each member costs a 512-byte header plus its data padded to 512 bytes;
    the archive ends with two zero blocks and is padded to a 10 KiB record,
    matching what :mod:`tarfile` writes in ``"w"`` mode.
    """
    total = 0
    for size in entry_sizes:
        total += BLOCK + -(-size // BLOCK) * BLOCK
    total += 2 * BLOCK
    remainder = total % RECORD
    if remainder:
        total += RECORD - remainder
    return total


def _layer_entry(spec: LayerSpec) -> dict[str, Any]:
    return {
        "id": spec.id,
        "digest": spec.digest,
        "size_bytes": spec.size_bytes,
        "path": f"layers/{spec.hex}.layer",
    }


def manifest_bytes(
    export_id: str,
    drive: str,
    created_at: str,
    images: list[ImageSpec],
    catalog: Catalog,
) -> bytes:
    """Deterministic manifest for one drive (image and layer digests)."""
    seen: set[str] = set()
    unique_layers: list[dict[str, Any]] = []
    image_entries: list[dict[str, Any]] = []
    for image in images:
        specs = [catalog.layers[layer_id] for layer_id in image.layer_ids]
        image_entries.append(
            {
                "name": image.name,
                "description": image.description,
                "layers": [_layer_entry(spec) for spec in specs],
            }
        )
        for spec in specs:
            if spec.digest not in seen:
                seen.add(spec.digest)
                unique_layers.append(_layer_entry(spec))
    document = {
        "format": "edge-cache-export/1",
        "export_id": export_id,
        "drive": drive,
        "created_at": created_at,
        "images": image_entries,
        "layers": unique_layers,
        "layer_bytes": sum(entry["size_bytes"] for entry in unique_layers),
    }
    return json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")


@dataclass(frozen=True)
class DrivePlan:
    drive: str
    images: tuple[str, ...]
    layer_digests: tuple[str, ...]
    manifest: bytes
    size_bytes: int


def _drive_plan(
    export_id: str,
    created_at: str,
    drive: str,
    images: list[ImageSpec],
    catalog: Catalog,
) -> DrivePlan:
    digests: list[str] = []
    seen: set[str] = set()
    for image in images:
        for layer_id in image.layer_ids:
            digest = catalog.layers[layer_id].digest
            if digest not in seen:
                seen.add(digest)
                digests.append(digest)
    manifest = manifest_bytes(export_id, drive, created_at, images, catalog)
    entry_sizes = [len(manifest)] + [
        catalog.layers_by_digest[digest].size_bytes for digest in digests
    ]
    return DrivePlan(
        drive=drive,
        images=tuple(image.name for image in images),
        layer_digests=tuple(digests),
        manifest=manifest,
        size_bytes=tar_size(entry_sizes),
    )


def plan_split(
    export_id: str,
    created_at: str,
    images: list[ImageSpec],
    catalog: Catalog,
) -> tuple[DrivePlan, DrivePlan]:
    """Choose the two-drive assignment with the smallest combined tar size.

    The first image is fixed on drive A; mirror assignments are identical up
    to drive labels, so enumerating ``2 ** (n - 1)`` masks covers every
    distinct split with both drives non-empty.  Ties resolve to the earliest
    mask, keeping the choice deterministic.
    """
    best: tuple[tuple[int, int, int], DrivePlan, DrivePlan] | None = None
    rest = images[1:]
    for mask in range(1 << len(rest)):
        drive_a = [images[0]]
        drive_b = []
        for index, image in enumerate(rest):
            (drive_b if (mask >> index) & 1 else drive_a).append(image)
        if not drive_b:
            continue
        plan_a = _drive_plan(export_id, created_at, "a", drive_a, catalog)
        plan_b = _drive_plan(export_id, created_at, "b", drive_b, catalog)
        key = (
            plan_a.size_bytes + plan_b.size_bytes,
            plan_a.size_bytes,
            plan_b.size_bytes,
        )
        if best is None or key < best[0]:
            best = (key, plan_a, plan_b)
    if best is None:  # pragma: no cover - validation guarantees >= 2 images
        raise ExportValidation("至少选择两个齐备镜像")
    return best[1], best[2]


class _HashingReader:
    """File-like wrapper that hashes everything tarfile reads."""

    def __init__(self, raw: BinaryIO) -> None:
        self._raw = raw
        self.hasher = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self._raw.read(size)
        self.hasher.update(data)
        return data


@dataclass
class ExportJob:
    id: str
    created_at: str
    images: tuple[str, ...]
    limit_a: int
    limit_b: int
    plan_a: DrivePlan
    plan_b: DrivePlan
    status: str = "writing"  # writing | ready | failed
    finished_at: str | None = None
    error: str | None = None
    thread: threading.Thread | None = None


class ExportManager:
    """Plans splits and writes both packages in a background thread."""

    def __init__(self, cache: "CacheManager") -> None:
        self.cache = cache
        self.exports_dir = Path(cache.data_dir) / "exports"
        self._lock = threading.Lock()
        self._jobs: dict[str, ExportJob] = {}
        self._seq = 0
        # Packages from a previous run are undeliverable (their job records
        # are gone), so start clean.
        if self.exports_dir.exists():
            leftovers = list(self.exports_dir.iterdir())
            if leftovers:
                shutil.rmtree(self.exports_dir, ignore_errors=True)
                self.cache.log_activity(
                    "warn", f"启动清理：移除上次遗留的 {len(leftovers)} 个分装产物"
                )
        self.exports_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # validation + planning
    # ------------------------------------------------------------------
    def create(
        self, image_names: Any, limit_a: int | None, limit_b: int | None
    ) -> dict[str, Any]:
        names = self._validate_names(image_names)
        for label, limit in (("A", limit_a), ("B", limit_b)):
            if limit is None or limit <= 0:
                raise ExportValidation(f"盘{label}上限必须是正整数字节数")
        images = self.cache.require_complete_images(names)
        # Catalog order keeps the plan deterministic regardless of click order.
        selected = {image.name for image in images}
        ordered = [
            self.cache.catalog.images[name]
            for name in self.cache.catalog.image_order
            if name in selected
        ]
        with self._lock:
            if any(job.status == "writing" for job in self._jobs.values()):
                raise Conflict("已有分装任务正在写包，请等其结束")
            self._seq += 1
            export_id = f"E-{self._seq:04d}"
        created_at = _utcnow()
        plan_a, plan_b = plan_split(export_id, created_at, ordered, self.cache.catalog)
        self._check_fit(plan_a, limit_a, plan_b, limit_b)
        job = ExportJob(
            id=export_id,
            created_at=created_at,
            images=tuple(image.name for image in ordered),
            limit_a=limit_a,
            limit_b=limit_b,
            plan_a=plan_a,
            plan_b=plan_b,
        )
        with self._lock:
            # Re-check under the lock: two concurrent creates must not both
            # start writing.
            if any(j.status == "writing" for j in self._jobs.values()):
                raise Conflict("已有分装任务正在写包，请等其结束")
            self._jobs[job.id] = job
            self._prune_locked()
        thread = threading.Thread(
            target=self._run, args=(job,), name=f"export-{job.id}", daemon=True
        )
        job.thread = thread
        thread.start()
        self.cache.log_activity(
            "info",
            f"{job.id} 受理分装：盘A[{'、'.join(plan_a.images)}] {plan_a.size_bytes} B，"
            f"盘B[{'、'.join(plan_b.images)}] {plan_b.size_bytes} B",
        )
        return self._job_state(job)

    @staticmethod
    def _validate_names(image_names: Any) -> list[str]:
        if not isinstance(image_names, list) or not image_names:
            raise ExportValidation("images 必须是非空数组")
        names: list[str] = []
        for item in image_names:
            if not isinstance(item, str) or not item.strip():
                raise ExportValidation("镜像名必须是非空字符串")
            name = item.strip()
            if name in names:
                raise ExportValidation(f"镜像重复选择：{name}")
            names.append(name)
        if len(names) < 2:
            raise ExportValidation("至少选择两个齐备镜像")
        if len(names) > MAX_IMAGES:
            raise ExportValidation(f"一次最多分装 {MAX_IMAGES} 个镜像")
        return names

    def _check_fit(
        self, plan_a: DrivePlan, limit_a: int, plan_b: DrivePlan, limit_b: int
    ) -> None:
        problems: list[str] = []
        details: dict[str, Any] = {"packages": {}}
        for label, plan, limit in (("a", plan_a, limit_a), ("b", plan_b, limit_b)):
            overflow = max(0, plan.size_bytes - limit)
            details["packages"][label] = {
                "size_bytes": plan.size_bytes,
                "limit_bytes": limit,
                "overflow_bytes": overflow,
            }
            if overflow:
                problems.append(
                    f"盘{label.upper()} 需要 {plan.size_bytes} 字节，"
                    f"上限 {limit} 字节（超出 {overflow} 字节）"
                )
        if problems:
            message = "装不下：" + "；".join(problems)
            self.cache.log_activity("warn", f"分装请求被拒：{message}")
            raise ExportRejected(message, details=details)

    # ------------------------------------------------------------------
    # writing
    # ------------------------------------------------------------------
    def _run(self, job: ExportJob) -> None:
        try:
            for plan in (job.plan_a, job.plan_b):
                self._write_package(job, plan)
        except Exception as exc:  # noqa: BLE001 - recorded on the job
            reason = str(exc) or exc.__class__.__name__
            with self._lock:
                job.status = "failed"
                job.error = reason
                job.finished_at = _utcnow()
            self._cleanup_files(job)
            self.cache.log_activity(
                "error", f"{job.id} 分装失败：{reason}；两包均不交付"
            )
            return
        with self._lock:
            job.status = "ready"
            job.finished_at = _utcnow()
        self.cache.log_activity(
            "info",
            f"{job.id} 两包写齐（盘A {job.plan_a.size_bytes} B / "
            f"盘B {job.plan_b.size_bytes} B），开放下载",
        )

    def _write_package(self, job: ExportJob, plan: DrivePlan) -> None:
        base = f"{job.id.lower()}-drive-{plan.drive}"
        tmp_path = self.exports_dir / f"{base}.part"
        final_path = self.exports_dir / f"{base}.tar"
        try:
            with open(tmp_path, "wb") as raw:
                with tarfile.open(
                    fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT
                ) as tar:
                    info = tarfile.TarInfo("manifest.json")
                    info.size = len(plan.manifest)
                    tar.addfile(info, io.BytesIO(plan.manifest))
                    for digest in plan.layer_digests:
                        spec = self.cache.catalog.layers_by_digest[digest]
                        source = self.cache.open_cached_layer(digest)
                        if source is None:
                            raise ExportFailed(
                                f"源层 {spec.hex[:12]} 在入包前被回收，分装中止"
                            )
                        with source:
                            reader = _HashingReader(source)
                            entry = tarfile.TarInfo(f"layers/{spec.hex}.layer")
                            entry.size = spec.size_bytes
                            tar.addfile(entry, reader)
                        if reader.hasher.hexdigest() != spec.hex:
                            raise ExportFailed(
                                f"层 {spec.hex[:12]} 写入时内容校验失败"
                            )
                raw.flush()
                os.fsync(raw.fileno())
            actual = tmp_path.stat().st_size
            if actual != plan.size_bytes:
                raise ExportFailed(
                    f"成品大小 {actual} 与规划 {plan.size_bytes} 不符"
                )
            os.replace(tmp_path, final_path)
        except BaseException:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise

    def _cleanup_files(self, job: ExportJob) -> None:
        for path in self.exports_dir.glob(f"{job.id.lower()}-drive-*"):
            try:
                path.unlink()
            except OSError:
                pass

    def _prune_locked(self) -> None:
        if len(self._jobs) <= MAX_KEPT_JOBS:
            return
        finished = sorted(
            (job for job in self._jobs.values() if job.status != "writing"),
            key=lambda job: job.id,
        )
        for victim in finished[: len(self._jobs) - MAX_KEPT_JOBS]:
            self._cleanup_files(victim)
            self._jobs.pop(victim.id, None)

    # ------------------------------------------------------------------
    # read side
    # ------------------------------------------------------------------
    def state(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda job: job.id, reverse=True)
            return [self._job_state(job) for job in jobs]

    def _job_state(self, job: ExportJob) -> dict[str, Any]:
        return {
            "id": job.id,
            "status": job.status,
            "created_at": job.created_at,
            "finished_at": job.finished_at,
            "images": list(job.images),
            "limits": {"a": job.limit_a, "b": job.limit_b},
            "packages": {
                "a": self._package_state(job, job.plan_a, job.limit_a),
                "b": self._package_state(job, job.plan_b, job.limit_b),
            },
            "downloads_ready": job.status == "ready",
            "error": job.error,
        }

    @staticmethod
    def _package_state(job: ExportJob, plan: DrivePlan, limit: int) -> dict[str, Any]:
        return {
            "images": list(plan.images),
            "layer_count": len(plan.layer_digests),
            "size_bytes": plan.size_bytes,
            "limit_bytes": limit,
            "fits": plan.size_bytes <= limit,
            "file": f"{job.id.lower()}-drive-{plan.drive}.tar",
        }

    def package_file(self, export_id: str, drive: str) -> tuple[Path, str]:
        if drive not in ("a", "b"):
            raise NotFound(f"未知盘位：{drive}")
        with self._lock:
            job = self._jobs.get(export_id)
        if job is None:
            raise NotFound(f"未知分装单：{export_id}")
        if job.status != "ready":
            raise Conflict(f"分装单 {export_id} 未写齐（{job.status}），不能下载")
        name = f"{job.id.lower()}-drive-{drive}.tar"
        path = self.exports_dir / name
        if not path.is_file():
            raise NotFound(f"分装包文件缺失：{name}")
        return path, name
