"""In-memory/on-disk layer cache with reservation-based quota accounting.

Design notes
------------
* A *layer* is identified by its digest.  It is stored once on disk no matter
  how many images or in-flight pulls reference it.
* An accepted pull reserves the full size of every layer of the image that is
  not already on disk and not already reserved by another pull.  Reservations
  are therefore counted **once per digest**.
* ``accounted = complete layers + active reservations``.  A pull is accepted
  only if ``accounted + new reservations <= quota``.
* If that does not fit, complete layers that are not used by any retained
  image, any active pull, or the incoming pull may be reclaimed.  Reclaim is
  planned first; if it is sufficient the layers are removed, otherwise the
  pull is rejected and the cache is left untouched.
* Every active pull holds a reference on each layer it still needs.  A layer
  copy is cancelled only when its last reference disappears.  Space is
  released only after the partial temp file has been deleted.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .catalog import Catalog, ImageSpec, LayerSpec
from .config import Settings


class CacheError(Exception):
    """Base class for cache errors surfaced to the API."""


class NotFound(CacheError):
    pass


class Conflict(CacheError):
    pass


class PullRejected(CacheError):
    def __init__(
        self,
        message: str,
        *,
        required_bytes: int = 0,
        free_bytes: int = 0,
        reclaimable_bytes: int = 0,
        quota_bytes: int | None = None,
    ) -> None:
        super().__init__(message)
        self.details = {
            "required_bytes": required_bytes,
            "free_bytes": free_bytes,
            "reclaimable_bytes": reclaimable_bytes,
            "quota_bytes": quota_bytes,
            "shortfall_bytes": max(0, required_bytes - free_bytes - reclaimable_bytes),
        }


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Order:
    id: str
    image: str
    status: str  # pulling | ready | cancelled | failed
    created_at: str
    layer_digests: tuple[str, ...] = ()
    finished_at: str | None = None
    error: str | None = None

    @property
    def active(self) -> bool:
        return self.status == "pulling"


class LayerJob:
    """One background copy of one layer."""

    def __init__(self, spec: LayerSpec, temp_path: Path, final_path: Path) -> None:
        self.spec = spec
        self.temp_path = temp_path
        self.final_path = final_path
        self.state = "copying"  # copying | paused | finalizing
        self.bytes_done = 0
        self.stop_requested = False
        self.paused = False
        self.pause_requested = False
        self.pause_after: int | None = None
        self.auto_pause_done = False
        # Set once the copy commits to verification + rename.  After this the
        # job can no longer be aborted, so accounting cannot diverge from disk.
        self.finalizing = False
        self.stop_event = threading.Event()
        self.done = threading.Event()
        self.hasher = hashlib.sha256()
        self.error: str | None = None
        self.thread: threading.Thread | None = None


@dataclass
class LayerRuntime:
    spec: LayerSpec
    complete: bool = False
    job: LayerJob | None = None


class CacheManager:
    def __init__(self, catalog: Catalog, settings: Settings) -> None:
        self.catalog = catalog
        self.settings = settings
        self.data_dir = Path(settings.data_dir)
        self.layers_dir = self.data_dir / "layers"
        self.tmp_dir = self.data_dir / "tmp"
        self.pins_file = self.data_dir / "pins.json"

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._layers: dict[str, LayerRuntime] = {
            digest: LayerRuntime(spec) for digest, spec in catalog.layers_by_digest.items()
        }
        # Reverse index: digest -> catalog images that use it.
        self._images_by_digest: dict[str, set[str]] = {}
        for image in catalog.images.values():
            for digest in self._image_layer_digests(image):
                self._images_by_digest.setdefault(digest, set()).add(image.name)
        self._orders: dict[str, Order] = {}
        self._order_seq = 0
        self._refs: dict[str, set[str]] = {}
        self._pins: set[str] = set()
        self._activity: deque[dict[str, str]] = deque(maxlen=100)

        self.layers_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._load_pins()
        self._recover()

    # ------------------------------------------------------------------
    # startup / persistence
    # ------------------------------------------------------------------
    def _load_pins(self) -> None:
        try:
            raw = json.loads(self.pins_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        names = raw.get("images") if isinstance(raw, dict) else None
        if isinstance(names, list):
            self._pins = {str(name) for name in names if name in self.catalog.images}

    def _save_pins_locked(self) -> None:
        payload = json.dumps({"images": sorted(self._pins)}, indent=2)
        tmp = self.pins_file.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.pins_file)

    def _recover(self) -> None:
        """Drop half-finished temp files and detect complete layers on disk."""
        for leftover in self.tmp_dir.glob("*.part"):
            try:
                leftover.unlink()
            except OSError:
                pass
        restored = 0
        for digest, rt in self._layers.items():
            path = self._final_path(digest)
            if not path.exists():
                continue
            if path.stat().st_size == rt.spec.size_bytes:
                rt.complete = True
                restored += 1
            else:
                # A file with an unexpected size cannot be trusted.
                try:
                    path.unlink()
                except OSError:
                    pass
        if restored:
            self._log_locked("info", f"启动恢复：磁盘上已有 {restored} 个完整层")

    # ------------------------------------------------------------------
    # paths / small helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _final_path_for(directory: Path, digest: str) -> Path:
        return directory / f"{digest.split(':', 1)[1]}.layer"

    def _final_path(self, digest: str) -> Path:
        return self._final_path_for(self.layers_dir, digest)

    def _temp_path(self, digest: str) -> Path:
        return self.tmp_dir / f"{digest.split(':', 1)[1]}.part"

    def _log_locked(self, level: str, message: str) -> None:
        self._activity.appendleft(
            {"time": _utcnow(), "level": level, "message": message}
        )

    def _order_id_locked(self) -> str:
        self._order_seq += 1
        return f"P-{self._order_seq:04d}"

    def _image_layer_digests(self, image: ImageSpec) -> tuple[str, ...]:
        return tuple(self.catalog.layers[layer_id].digest for layer_id in image.layer_ids)

    def _image_complete_locked(self, image: ImageSpec) -> bool:
        return all(self._layers[d].complete for d in self._image_layer_digests(image))

    # ------------------------------------------------------------------
    # accounting
    # ------------------------------------------------------------------
    def _accounted_locked(self) -> int:
        return sum(
            rt.spec.size_bytes
            for rt in self._layers.values()
            if rt.complete or rt.job is not None
        )

    def _protected_digests_locked(self) -> set[str]:
        protected: set[str] = set()
        for name in self._pins:
            image = self.catalog.images.get(name)
            if image is not None:
                protected.update(self._image_layer_digests(image))
        for order in self._orders.values():
            if order.status == "pulling":
                protected.update(order.layer_digests)
        return protected

    # ------------------------------------------------------------------
    # public read side
    # ------------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        with self._lock:
            quota = self.settings.quota_bytes
            accounted = self._accounted_locked()
            complete_bytes = sum(
                rt.spec.size_bytes for rt in self._layers.values() if rt.complete
            )
            temp_bytes = sum(
                rt.job.bytes_done
                for rt in self._layers.values()
                if rt.job is not None and not rt.complete
            )
            reserved = sum(
                rt.spec.size_bytes
                for rt in self._layers.values()
                if rt.job is not None and not rt.complete
            )
            free = max(0, quota - accounted) if quota is not None else None
            percent = (
                min(100.0, accounted / quota * 100.0) if quota else None
            )

            images = [
                self._image_state_locked(self.catalog.images[name])
                for name in self.catalog.image_order
            ]
            layers = [
                self._layer_state_locked(rt) for rt in self._layers.values()
            ]
            orders = self._orders_state_locked()
            complete_images = [img["name"] for img in images if img["complete"]]

            return {
                "generated_at": _utcnow(),
                "quota": {
                    "bytes": quota,
                    "accounted_bytes": accounted,
                    "complete_bytes": complete_bytes,
                    "reserved_bytes": reserved,
                    "temp_bytes": temp_bytes,
                    "actual_disk_bytes": complete_bytes + temp_bytes,
                    "free_bytes": free,
                    "percent_used": percent,
                },
                "config": {
                    "chunk_bytes": self.settings.chunk_bytes,
                    "delay_ms": self.settings.delay_ms,
                    "data_dir": str(self.data_dir),
                },
                "totals": {
                    "images": len(images),
                    "complete_images": len(complete_images),
                    "layers": len(layers),
                    "complete_layers": sum(1 for layer in layers if layer["state"] == "complete"),
                    "in_progress_layers": sum(
                        1 for layer in layers if layer["state"] in ("copying", "paused", "finalizing")
                    ),
                    "active_orders": sum(1 for order in orders if order["status"] == "pulling"),
                },
                "complete_images": complete_images,
                "images": images,
                "layers": layers,
                "orders": orders,
                "activity": list(self._activity),
            }

    def _layer_state_locked(self, rt: LayerRuntime) -> dict[str, Any]:
        if rt.complete:
            state = "complete"
            bytes_done = rt.spec.size_bytes
        elif rt.job is not None:
            state = "paused" if rt.job.paused else rt.job.state
            bytes_done = rt.job.bytes_done
        else:
            state = "absent"
            bytes_done = 0
        return {
            "id": rt.spec.id,
            "digest": rt.spec.digest,
            "short_digest": rt.spec.digest.split(":", 1)[1][:12],
            "size_bytes": rt.spec.size_bytes,
            "description": rt.spec.description,
            "source": rt.spec.source.name,
            "state": state,
            "bytes_done": bytes_done,
            "temp_bytes": 0 if rt.complete or rt.job is None else bytes_done,
            "reserved_bytes": (
                rt.spec.size_bytes if rt.job is not None and not rt.complete else 0
            ),
            # How many catalog images use this layer, and how many in-flight
            # orders currently hold a reference to it.
            "used_by_images": len(self._images_by_digest[rt.spec.digest]),
            "references": len(self._refs.get(rt.spec.digest, ())),
            "progress": (
                1.0
                if rt.complete
                else (bytes_done / rt.spec.size_bytes if rt.job else 0.0)
            ),
        }

    def _image_state_locked(self, image: ImageSpec) -> dict[str, Any]:
        digests = self._image_layer_digests(image)
        layers: list[dict[str, Any]] = []
        done_bytes = 0
        complete_layers = 0
        total_bytes = 0
        for layer_id in image.layer_ids:
            spec = self.catalog.layers[layer_id]
            rt = self._layers[spec.digest]
            layer_state = self._layer_state_locked(rt)
            layers.append(layer_state)
            total_bytes += spec.size_bytes
            if rt.complete:
                complete_layers += 1
                done_bytes += spec.size_bytes
            elif rt.job is not None:
                done_bytes += min(rt.job.bytes_done, spec.size_bytes)
        active = [
            order.id
            for order in self._orders.values()
            if order.image == image.name and order.status == "pulling"
        ]
        return {
            "name": image.name,
            "description": image.description,
            "layer_ids": list(image.layer_ids),
            "layer_digests": list(digests),
            "layers": layers,
            "total_bytes": total_bytes,
            "unique_bytes": sum(
                self._layers[digest].spec.size_bytes for digest in set(digests)
            ),
            "complete": complete_layers == len(image.layer_ids),
            "retained": image.name in self._pins,
            "active_orders": active,
            "progress": {
                "complete_layers": complete_layers,
                "total_layers": len(image.layer_ids),
                "bytes_done": done_bytes,
                "bytes_total": total_bytes,
                "percent": (done_bytes / total_bytes * 100.0) if total_bytes else 0.0,
            },
        }

    def _order_state_locked(self, order: Order) -> dict[str, Any]:
        total = 0
        done = 0
        complete_layers = 0
        for digest in order.layer_digests:
            rt = self._layers[digest]
            total += rt.spec.size_bytes
            if rt.complete:
                complete_layers += 1
                done += rt.spec.size_bytes
            elif rt.job is not None:
                done += min(rt.job.bytes_done, rt.spec.size_bytes)
        return {
            "id": order.id,
            "image": order.image,
            "status": order.status,
            "created_at": order.created_at,
            "finished_at": order.finished_at,
            "error": order.error,
            "progress": {
                "complete_layers": complete_layers,
                "total_layers": len(order.layer_digests),
                "bytes_done": done,
                "bytes_total": total,
                "percent": (done / total * 100.0) if total else 0.0,
            },
        }

    def _orders_state_locked(self) -> list[dict[str, Any]]:
        orders = [self._order_state_locked(o) for o in self._orders.values()]
        orders.sort(key=lambda o: o["id"], reverse=True)

        def rank(order: dict[str, Any]) -> int:
            return {"pulling": 0, "ready": 1, "failed": 2, "cancelled": 3}.get(
                order["status"], 4
            )

        orders.sort(key=rank)
        return orders[: self.settings.max_orders]

    # ------------------------------------------------------------------
    # pull lifecycle
    # ------------------------------------------------------------------
    def request_pull(self, image_name: str) -> dict[str, Any]:
        with self._lock:
            image = self.catalog.images.get(image_name)
            if image is None:
                raise NotFound(f"未知镜像：{image_name}")
            digests = self._image_layer_digests(image)

            additional = sum(
                self._layers[d].spec.size_bytes
                for d in digests
                if not self._layers[d].complete and self._layers[d].job is None
            )
            quota = self.settings.quota_bytes
            if quota is not None:
                accounted = self._accounted_locked()
                shortfall = accounted + additional - quota
                if shortfall > 0:
                    protected = self._protected_digests_locked() | set(digests)
                    candidates = [
                        rt
                        for digest, rt in self._layers.items()
                        if rt.complete and digest not in protected
                    ]
                    reclaimable = sum(rt.spec.size_bytes for rt in candidates)
                    if reclaimable < shortfall:
                        raise PullRejected(
                            "磁盘配额不足，且可回收层不足；已拒绝拉取并保留原缓存",
                            required_bytes=additional,
                            free_bytes=max(0, quota - accounted),
                            reclaimable_bytes=reclaimable,
                            quota_bytes=quota,
                        )
                    # Plan was sufficient: now actually reclaim, largest first.
                    reclaimed = 0
                    for rt in sorted(
                        candidates, key=lambda r: (-r.spec.size_bytes, r.spec.digest)
                    ):
                        if reclaimed >= shortfall:
                            break
                        self._evict_locked(rt)
                        reclaimed += rt.spec.size_bytes

            order = Order(
                id=self._order_id_locked(),
                image=image_name,
                status="pulling",
                created_at=_utcnow(),
                layer_digests=digests,
            )
            self._orders[order.id] = order

            for digest in digests:
                rt = self._layers[digest]
                if not rt.complete and rt.job is None:
                    self._start_job_locked(rt)
                if rt.job is not None:
                    self._refs.setdefault(digest, set()).add(order.id)

            self._log_locked("info", f"{order.id} 受理镜拉取 {image_name}")
            self._check_orders_ready_locked()
            self._prune_orders_locked()
            return self._order_state_locked(order)

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        jobs_to_wait: list[LayerJob] = []
        with self._lock:
            order = self._orders.get(order_id)
            if order is None:
                raise NotFound(f"未知工单：{order_id}")
            if order.status != "pulling":
                raise Conflict(f"工单 {order_id} 状态为 {order.status}，不能取消")
            order.status = "cancelled"
            order.finished_at = _utcnow()
            for digest in order.layer_digests:
                refs = self._refs.get(digest)
                if refs is not None:
                    refs.discard(order_id)
                rt = self._layers[digest]
                if (
                    rt.job is not None
                    and not rt.complete
                    and not rt.job.finalizing
                    and not self._refs.get(digest)
                ):
                    self._request_stop_locked(rt.job)
                    jobs_to_wait.append(rt.job)
                elif rt.job is not None and rt.job.finalizing:
                    # Too late to abort: the layer will be published as
                    # complete, and the reservation is released naturally.
                    self._log_locked(
                        "info",
                        f"层 {digest.split(':', 1)[1][:12]} 正在校验收尾，取消后仍将完成",
                    )
            self._log_locked("info", f"{order_id} 已取消")
            self._cond.notify_all()
        for job in jobs_to_wait:
            job.done.wait(timeout=10)
        with self._lock:
            return self._order_state_locked(order)

    def pause_layer(self, digest: str, after_bytes: int | None = None) -> dict[str, Any]:
        with self._lock:
            rt = self._layers.get(digest)
            if rt is None:
                raise NotFound(f"未知层：{digest}")
            if rt.job is None or rt.complete:
                raise Conflict("该层当前没有正在进行的复制")
            job = rt.job
            if after_bytes is not None and after_bytes > 0:
                job.pause_after = job.bytes_done + after_bytes
                job.auto_pause_done = False
                job.paused = False
                job.pause_requested = False
                if job.state == "paused":
                    job.state = "copying"
                self._log_locked(
                    "info",
                    f"层 {digest.split(':', 1)[1][:12]} 将在再写入 {after_bytes} 字节后暂停",
                )
            else:
                job.pause_requested = True
                self._log_locked(
                    "info", f"层 {digest.split(':', 1)[1][:12]} 请求暂停"
                )
            self._cond.notify_all()
            return self._layer_state_locked(rt)

    def resume_layer(self, digest: str) -> dict[str, Any]:
        with self._lock:
            rt = self._layers.get(digest)
            if rt is None:
                raise NotFound(f"未知层：{digest}")
            if rt.job is None or rt.complete:
                raise Conflict("该层当前没有暂停中的复制")
            job = rt.job
            job.paused = False
            job.pause_requested = False
            job.pause_after = None
            job.auto_pause_done = False
            if job.state == "paused":
                job.state = "copying"
            self._log_locked("info", f"层 {digest.split(':', 1)[1][:12]} 已放行")
            self._cond.notify_all()
            return self._layer_state_locked(rt)

    # ------------------------------------------------------------------
    # retention
    # ------------------------------------------------------------------
    def set_retained(self, image_name: str, retain: bool) -> dict[str, Any]:
        with self._lock:
            image = self.catalog.images.get(image_name)
            if image is None:
                raise NotFound(f"未知镜像：{image_name}")
            if retain and not self._image_complete_locked(image):
                raise Conflict("只能保留已齐备的镜像")
            if retain:
                self._pins.add(image_name)
            else:
                self._pins.discard(image_name)
            self._save_pins_locked()
            self._log_locked(
                "info", f"镜像 {image_name} {'设为保留' if retain else '取消保留'}"
            )
            return self._image_state_locked(image)

    # ------------------------------------------------------------------
    # export support (used by app.export)
    # ------------------------------------------------------------------
    def log_activity(self, level: str, message: str) -> None:
        """Append an entry to the activity feed from outside the manager."""
        with self._lock:
            self._log_locked(level, message)

    def require_complete_images(self, names: list[str]) -> list[ImageSpec]:
        """Return the catalog images, ensuring every one is fully cached."""
        with self._lock:
            images: list[ImageSpec] = []
            for name in names:
                image = self.catalog.images.get(name)
                if image is None:
                    raise NotFound(f"未知镜像：{name}")
                if not self._image_complete_locked(image):
                    raise Conflict(f"镜像 {name} 未齐备，不能分装")
                images.append(image)
            return images

    def open_cached_layer(self, digest: str) -> Any:
        """Open the cached layer payload for reading, or ``None``.

        ``None`` means the layer is not complete (any more).  Once the file
        is open its bytes stay readable even if the layer is reclaimed
        concurrently, so a reclaim only fails layers not yet opened.
        """
        with self._lock:
            rt = self._layers.get(digest)
            if rt is None or not rt.complete:
                return None
            path = self._final_path(digest)
        try:
            return open(path, "rb")
        except OSError:
            return None

    # ------------------------------------------------------------------
    # internals (called with lock held)
    # ------------------------------------------------------------------
    def _start_job_locked(self, rt: LayerRuntime) -> LayerJob:
        digest = rt.spec.digest
        job = LayerJob(
            spec=rt.spec,
            temp_path=self._temp_path(digest),
            final_path=self._final_path(digest),
        )
        rt.job = job
        thread = threading.Thread(
            target=self._copy_worker,
            args=(job,),
            name=f"copy-{digest.split(':', 1)[1][:8]}",
            daemon=True,
        )
        job.thread = thread
        thread.start()
        return job

    @staticmethod
    def _request_stop_locked(job: LayerJob) -> None:
        job.stop_requested = True
        job.stop_event.set()

    def _evict_locked(self, rt: LayerRuntime) -> None:
        path = self._final_path(rt.spec.digest)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        rt.complete = False
        self._log_locked(
            "warn",
            f"回收层 {rt.spec.digest.split(':', 1)[1][:12]}（{rt.spec.size_bytes} B）",
        )

    def _release_refs_locked(self, order: Order) -> None:
        for digest in order.layer_digests:
            refs = self._refs.get(digest)
            if refs is not None:
                refs.discard(order.id)
                if not refs:
                    self._refs.pop(digest, None)

    def _check_orders_ready_locked(self) -> None:
        for order in self._orders.values():
            if order.status != "pulling":
                continue
            if all(self._layers[d].complete for d in order.layer_digests):
                order.status = "ready"
                order.finished_at = _utcnow()
                self._release_refs_locked(order)
                self._log_locked("info", f"{order.id} 镜像 {order.image} 已齐备")

    def _fail_order_locked(self, order: Order, message: str) -> None:
        order.status = "failed"
        order.finished_at = _utcnow()
        order.error = message
        self._release_refs_locked(order)
        for digest in order.layer_digests:
            rt = self._layers[digest]
            if rt.job is not None and not self._refs.get(digest):
                self._request_stop_locked(rt.job)
        self._log_locked("error", f"{order.id} 失败：{message}")

    def _fail_orders_for_digest_locked(self, digest: str, message: str) -> None:
        for order in list(self._orders.values()):
            if order.status == "pulling" and digest in order.layer_digests:
                self._fail_order_locked(order, message)

    def _prune_orders_locked(self) -> None:
        finished = [
            o for o in self._orders.values() if o.status != "pulling"
        ]
        if len(finished) <= self.settings.max_orders:
            return
        finished.sort(key=lambda o: o.id)
        drop = len(finished) - self.settings.max_orders
        for order in finished[:drop]:
            self._orders.pop(order.id, None)

    # ------------------------------------------------------------------
    # background copy
    # ------------------------------------------------------------------
    def _maybe_pause_locked(self, job: LayerJob) -> bool:
        if job.paused:
            self._cond.wait()
            return True
        if job.pause_requested:
            job.pause_requested = False
            job.paused = True
            job.state = "paused"
            self._log_locked(
                "info", f"层 {job.spec.digest.split(':', 1)[1][:12]} 已暂停"
            )
            return True
        if (
            job.pause_after is not None
            and not job.auto_pause_done
            and job.bytes_done >= job.pause_after
        ):
            job.auto_pause_done = True
            job.paused = True
            job.state = "paused"
            self._log_locked(
                "info",
                f"层 {job.spec.digest.split(':', 1)[1][:12]} 写入 {job.bytes_done} 字节后暂停",
            )
            return True
        return False

    def _copy_worker(self, job: LayerJob) -> None:
        rt = self._layers[job.spec.digest]
        success = False
        error: str | None = None
        try:
            with open(job.spec.source, "rb") as src, open(job.temp_path, "wb") as dst:
                while True:
                    with self._lock:
                        if job.stop_requested:
                            break
                        if self._maybe_pause_locked(job):
                            continue
                    chunk = src.read(self.settings.chunk_bytes)
                    if not chunk:
                        break
                    dst.write(chunk)
                    dst.flush()
                    job.hasher.update(chunk)
                    with self._lock:
                        job.bytes_done += len(chunk)
                    if self.settings.delay_ms:
                        if job.stop_event.wait(self.settings.delay_ms / 1000.0):
                            break
                dst.flush()
                os.fsync(dst.fileno())

            with self._lock:
                # Finalization is the point of no return: once we commit to
                # verifying and renaming, cancellation can no longer abort the
                # copy (otherwise a complete layer could exist on disk while
                # its reservation was released).  This flag is read again under
                # the lock below before publishing the complete file.
                if job.stop_requested:
                    finalize = False
                else:
                    job.state = "finalizing"
                    job.finalizing = True
                    finalize = True

            if finalize:
                if job.hasher.hexdigest() != job.spec.hex:
                    error = "内容摘要校验失败"
                else:
                    with self._lock:
                        os.replace(job.temp_path, job.final_path)
                        success = True
        except Exception as exc:  # noqa: BLE001 - surfaced through order state
            error = f"复制失败：{exc}"

        if success:
            with self._lock:
                rt.complete = True
                rt.job = None
                job.state = "complete"
                self._refs.pop(job.spec.digest, None)
                self._log_locked(
                    "info",
                    f"层 {job.spec.digest.split(':', 1)[1][:12]} 复制完成",
                )
                self._check_orders_ready_locked()
                self._cond.notify_all()
            job.done.set()
            return

        # Failure / cancellation: the temp file must be gone before the
        # reservation is released.
        try:
            os.unlink(job.temp_path)
        except FileNotFoundError:
            pass
        except OSError:
            pass
        with self._lock:
            rt.job = None
            stopped = job.stop_requested
            job.state = "aborted" if stopped else "failed"
            job.error = error
            if error and not stopped:
                self._fail_orders_for_digest_locked(
                    job.spec.digest,
                    f"层 {job.spec.digest.split(':', 1)[1][:12]} {error}",
                )
            elif stopped:
                self._log_locked(
                    "info",
                    f"层 {job.spec.digest.split(':', 1)[1][:12]} 已停写并清理临时文件",
                )
            self._cond.notify_all()
        job.done.set()
