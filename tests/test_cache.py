"""Behavioural tests for the cache accounting and lifecycle rules."""

from __future__ import annotations

import pytest

from app.cache import Conflict, NotFound, PullRejected
from tests.conftest import wait_until


def order_state(manager, order_id):
    return next(o for o in manager.state()["orders"] if o["id"] == order_id)


def layer_state(manager, digest):
    return next(l for l in manager.state()["layers"] if l["digest"] == digest)


def image_state(manager, name):
    return next(i for i in manager.state()["images"] if i["name"] == name)


def settle(manager, timeout=10.0):
    """Wait for all background copies to finish."""
    return wait_until(
        lambda: all(
            layer["state"] not in ("copying", "finalizing")
            for layer in manager.state()["layers"]
        ),
        timeout=timeout,
    )


def test_shared_layer_copied_once_and_digest_verified(build, tmp_path):
    manager, catalog = build(
        {"base": (4096, 1), "web": (4096, 2)},
        {"a": ["base", "web"], "b": ["base"]},
        quota=1_000_000,
    )
    base = catalog.layers["base"]
    o1 = manager.request_pull("a")
    o2 = manager.request_pull("b")
    settle(manager)

    assert order_state(manager, o1["id"])["status"] == "ready"
    assert order_state(manager, o2["id"])["status"] == "ready"
    # Only one copy of the shared layer exists on disk and in accounting.
    final = manager.layers_dir / f"{base.hex}.layer"
    assert final.exists()
    complete_files = list(manager.layers_dir.glob("*.layer"))
    assert len(complete_files) == 2
    assert manager.state()["quota"]["accounted_bytes"] == 8192
    # The stored bytes match the catalog digest.
    import hashlib

    assert hashlib.sha256(final.read_bytes()).hexdigest() == base.hex


def test_reservation_counted_once_per_digest(build):
    manager, catalog = build(
        {"base": (1000, 1), "web": (1000, 2)},
        {"a": ["base", "web"], "b": ["base"]},
        quota=10_000,
        chunk=16,
        delay_ms=30,
    )
    manager.request_pull("a")
    manager.request_pull("b")
    state = manager.state()
    # base + web, not base twice.
    assert state["quota"]["reserved_bytes"] == 2000
    assert state["quota"]["accounted_bytes"] == 2000
    settle(manager)
    assert manager.state()["quota"]["complete_bytes"] == 2000


def test_acceptance_requires_room_for_whole_image(build):
    manager, catalog = build(
        {"base": (600, 1), "web": (600, 2)},
        {"a": ["base", "web"]},
        quota=1000,
    )
    with pytest.raises(PullRejected) as excinfo:
        manager.request_pull("a")
    assert excinfo.value.details["required_bytes"] == 1200
    assert excinfo.value.details["shortfall_bytes"] == 200
    # Original cache untouched, nothing started.
    state = manager.state()
    assert state["quota"]["accounted_bytes"] == 0
    assert state["orders"] == []


def test_reclaim_only_unused_layers_and_refuse_when_insufficient(build):
    manager, catalog = build(
        {"keep": (400, 1), "old": (400, 2), "new": (700, 3)},
        {"kept": ["keep"], "stale": ["old"], "next": ["keep", "new"]},
        quota=1200,
        delay_ms=0,
    )
    # Fill with "kept" then retain it, then pull "stale" (not retained).
    manager.request_pull("kept")
    settle(manager)
    manager.set_retained("kept", True)
    manager.request_pull("stale")
    settle(manager)
    # keep(400) + old(400) = 800. Next needs new(700): 1500 > 1200.
    # keep is protected (retained), old is reclaimable (400).  Free is 400,
    # plus reclaimable 400 = 800 >= 700, so the pull succeeds by reclaiming
    # only the unused "old" layer.
    manager.request_pull("next")
    settle(manager)
    assert image_state(manager, "next")["complete"] is True
    # The retained image is still complete.
    assert image_state(manager, "kept")["complete"] is True
    # stale's layer was reclaimed.
    assert image_state(manager, "stale")["complete"] is False


def test_rejection_when_reclaimable_still_short(build):
    manager, catalog = build(
        {"keep": (400, 1), "old": (300, 2), "huge": (900, 3)},
        {"kept": ["keep"], "stale": ["old"], "next": ["keep", "huge"]},
        quota=800,
    )
    manager.request_pull("kept")
    settle(manager)
    manager.set_retained("kept", True)
    manager.request_pull("stale")
    settle(manager)
    # accounted = 700, free = 100. next needs huge=900, additional=900.
    # reclaimable only "old"=300 (keep retained). 100+300=400 < 900.
    before = manager.state()["quota"]
    with pytest.raises(PullRejected):
        manager.request_pull("next")
    after = manager.state()["quota"]
    assert after["accounted_bytes"] == before["accounted_bytes"]
    # No eviction happened as a side effect of the rejected pull.
    assert image_state(manager, "stale")["complete"] is True


def test_cancel_one_order_keeps_shared_copy_for_other(build):
    manager, catalog = build(
        {"base": (200_000, 1), "web": (200_000, 2)},
        {"a": ["base", "web"], "b": ["base"]},
        quota=10_000_000,
        chunk=2048,
        delay_ms=5,
    )
    o1 = manager.request_pull("a")
    o2 = manager.request_pull("b")
    wait_until(lambda: layer_state(manager, catalog.layers["base"].digest)["state"] == "copying")
    manager.cancel_order(o1["id"])
    # The shared base layer is still referenced by b, so it keeps copying.
    settle(manager, timeout=20)
    assert order_state(manager, o2["id"])["status"] == "ready"
    assert image_state(manager, "b")["complete"] is True
    assert image_state(manager, "a")["complete"] is False


def test_cancel_last_order_stops_copy_and_removes_temp(build):
    manager, catalog = build(
        {"base": (500_000, 1)},
        {"a": ["base"]},
        quota=10_000_000,
        chunk=1024,
        delay_ms=10,
    )
    base = catalog.layers["base"]
    o1 = manager.request_pull("a")
    wait_until(lambda: layer_state(manager, base.digest)["bytes_done"] > 0)
    manager.cancel_order(o1["id"])
    # No temp file remains and accounting is released.
    assert not list(manager.tmp_dir.glob("*.part"))
    state = manager.state()
    assert state["quota"]["reserved_bytes"] == 0
    assert state["quota"]["accounted_bytes"] == 0
    assert layer_state(manager, base.digest)["state"] == "absent"
    assert order_state(manager, o1["id"])["status"] == "cancelled"


def test_pause_after_partial_write_then_resume(build):
    manager, catalog = build(
        {"base": (400_000, 1)},
        {"a": ["base"]},
        quota=10_000_000,
        chunk=512,
        delay_ms=2,
    )
    base = catalog.layers["base"]
    o1 = manager.request_pull("a")
    manager.pause_layer(base.digest, after_bytes=50_000)
    wait_until(lambda: layer_state(manager, base.digest)["state"] == "paused")
    paused = layer_state(manager, base.digest)
    assert 0 < paused["bytes_done"] < base.size_bytes
    partial = paused["bytes_done"]
    # While paused the reserved space still counts.
    assert manager.state()["quota"]["reserved_bytes"] == base.size_bytes
    # It stays paused.
    import time

    time.sleep(0.2)
    assert layer_state(manager, base.digest)["state"] == "paused"
    assert layer_state(manager, base.digest)["bytes_done"] == partial

    manager.resume_layer(base.digest)
    settle(manager)
    assert order_state(manager, o1["id"])["status"] == "ready"
    assert layer_state(manager, base.digest)["state"] == "complete"


def test_pause_without_byte_budget_stops_between_chunks(build):
    manager, catalog = build(
        {"base": (400_000, 1)},
        {"a": ["base"]},
        quota=10_000_000,
        chunk=1024,
        delay_ms=1,
    )
    base = catalog.layers["base"]
    manager.request_pull("a")
    wait_until(lambda: layer_state(manager, base.digest)["bytes_done"] > 0)
    manager.pause_layer(base.digest)
    wait_until(lambda: layer_state(manager, base.digest)["state"] == "paused")
    manager.resume_layer(base.digest)
    settle(manager)
    assert layer_state(manager, base.digest)["state"] == "complete"


def test_retain_requires_complete_image(build):
    manager, catalog = build({"base": (100, 1)}, {"a": ["base"]}, quota=10_000)
    with pytest.raises(Conflict):
        manager.set_retained("a", True)
    manager.request_pull("a")
    settle(manager)
    manager.set_retained("a", True)
    assert image_state(manager, "a")["retained"] is True
    manager.set_retained("a", False)
    assert image_state(manager, "a")["retained"] is False


def test_reclaimable_uses_new_pull_layers(build):
    """Layers needed by the incoming pull are never reclaimed."""
    manager, catalog = build(
        {"a": (500, 1), "b": (500, 2)},
        {"first": ["a", "b"], "again": ["a"]},
        quota=1000,
    )
    manager.request_pull("first")
    settle(manager)
    # Everything is complete and nothing retained. A new pull of an already
    # complete image needs no extra space and must not evict anything.
    manager.request_pull("again")
    settle(manager)
    state = manager.state()
    assert state["quota"]["complete_bytes"] == 1000
    assert image_state(manager, "first")["complete"] is True


def test_unknown_identifiers(build):
    manager, _ = build({"a": (10, 1)}, {"img": ["a"]}, quota=1000)
    with pytest.raises(NotFound):
        manager.request_pull("nope")
    with pytest.raises(NotFound):
        manager.cancel_order("nope")
    with pytest.raises(NotFound):
        manager.pause_layer("sha256:" + "0" * 64)
    with pytest.raises(NotFound):
        manager.set_retained("nope", True)


def test_cancel_twice_conflicts(build):
    manager, catalog = build(
        {"a": (300_000, 1)}, {"img": ["a"]}, quota=10_000_000, chunk=1024, delay_ms=5
    )
    o = manager.request_pull("img")
    manager.cancel_order(o["id"])
    with pytest.raises(Conflict):
        manager.cancel_order(o["id"])


def test_restart_recovers_complete_layers_and_drops_temp(build, tmp_path):
    manager, catalog = build({"a": (5000, 1)}, {"img": ["a"]}, quota=10_000_000)
    manager.request_pull("img")
    settle(manager)
    digest = catalog.layers["a"].digest
    # Simulate a stray temp file and a fresh manager on the same data dir.
    (manager.tmp_dir / "leftover.part").write_bytes(b"junk")
    from app.cache import CacheManager

    reopened = CacheManager(catalog, manager.settings)
    assert not list(reopened.tmp_dir.glob("*.part"))
    assert layer_state(reopened, digest)["state"] == "complete"
    assert image_state(reopened, "img")["complete"] is True


def test_corrupt_source_fails_order_and_releases_space(build, tmp_path):
    manager, catalog = build({"a": (200_000, 1)}, {"img": ["a"]}, quota=10_000_000, chunk=4096)
    # Corrupt the source after the catalog hashed it.
    catalog.layers["a"].source.write_bytes(b"x" * 200_000)
    manager.request_pull("img")
    wait_until(lambda: order_state(manager, manager.state()["orders"][0]["id"])["status"] == "failed")
    state = manager.state()
    assert state["quota"]["accounted_bytes"] == 0
    assert not list(manager.tmp_dir.glob("*.part"))


def test_retained_persists_across_restart(build):
    manager, catalog = build({"a": (100, 1)}, {"img": ["a"]}, quota=10_000)
    manager.request_pull("img")
    settle(manager)
    manager.set_retained("img", True)
    from app.cache import CacheManager

    reopened = CacheManager(catalog, manager.settings)
    assert image_state(reopened, "img")["retained"] is True


def test_cancel_during_finalize_keeps_layer_accounted(build, monkeypatch):
    """Cancelling while the layer is being verified must not lose the file.

    The verify step is made observable with a blocking hook so the race is
    deterministic instead of timing-dependent.
    """
    import threading

    manager, catalog = build(
        {"base": (400_000, 1)}, {"a": ["base"]}, quota=1_000_000, chunk=400_000
    )
    entered = threading.Event()
    release = threading.Event()
    from app import cache as cache_mod

    original = cache_mod.hashlib.sha256

    class SlowHash:
        def __init__(self):
            self._inner = original()

        def update(self, data):
            self._inner.update(data)

        def hexdigest(self):
            entered.set()
            release.wait(timeout=10)
            return self._inner.hexdigest()

    monkeypatch.setattr(cache_mod.hashlib, "sha256", lambda: SlowHash())

    o = manager.request_pull("a")
    assert entered.wait(timeout=10)
    manager.cancel_order(o["id"])
    release.set()
    settle(manager)
    state = manager.state()
    on_disk = sum(p.stat().st_size for p in manager.layers_dir.glob("*.layer"))
    # Accounting must match what is actually on disk, one way or the other.
    assert state["quota"]["complete_bytes"] == on_disk
    assert state["quota"]["reserved_bytes"] == 0
    assert not list(manager.tmp_dir.glob("*.part"))


def test_disk_and_accounting_agree_after_mixed_operations(build):
    manager, catalog = build(
        {"a": (3000, 1), "b": (5000, 2), "c": (7000, 3)},
        {"one": ["a", "b"], "two": ["b", "c"], "three": ["a"]},
        quota=20_000,
        chunk=512,
        delay_ms=1,
    )
    o1 = manager.request_pull("one")
    manager.request_pull("two")
    manager.request_pull("three")
    wait_until(lambda: layer_state(manager, catalog.layers["b"].digest)["bytes_done"] > 0)
    manager.cancel_order(o1["id"])
    settle(manager)
    state = manager.state()
    on_disk = sum(p.stat().st_size for p in manager.layers_dir.glob("*.layer"))
    assert state["quota"]["complete_bytes"] == on_disk
    assert state["quota"]["reserved_bytes"] == 0


def test_concurrent_pulls_and_cancels_keep_accounting_consistent(build):
    """Stress shared layers with parallel pulls and cancellations."""
    import random
    import threading

    manager, catalog = build(
        {"a": (20_000, 1), "b": (30_000, 2), "c": (40_000, 3)},
        {
            "x": ["a", "b"],
            "y": ["b", "c"],
            "z": ["a", "b", "c"],
        },
        quota=200_000,
        chunk=1024,
        delay_ms=1,
    )

    errors = []

    def worker(name):
        try:
            for _ in range(5):
                try:
                    order = manager.request_pull(name)
                except Exception:
                    continue
                import time

                time.sleep(random.random() * 0.02)
                if random.random() < 0.4:
                    try:
                        manager.cancel_order(order["id"])
                    except Exception:
                        pass
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("x", "y", "z")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    settle(manager, timeout=20)

    assert not errors
    state = manager.state()
    on_disk = sum(p.stat().st_size for p in manager.layers_dir.glob("*.layer"))
    parts = list(manager.tmp_dir.glob("*.part"))
    assert state["quota"]["complete_bytes"] == on_disk
    assert state["quota"]["reserved_bytes"] == 0
    assert state["quota"]["accounted_bytes"] <= state["quota"]["bytes"]
    assert parts == []
    # Each digest appears at most once on disk.
    assert len(list(manager.layers_dir.glob("*.layer"))) <= len(catalog.layers)
