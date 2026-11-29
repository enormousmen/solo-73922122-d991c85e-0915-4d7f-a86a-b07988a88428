"""Behavioural tests for the two-drive USB export."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import threading

import pytest

from app.cache import Conflict, NotFound
from app.export import (
    ExportManager,
    ExportRejected,
    ExportValidation,
    manifest_bytes,
    tar_size,
)
from app.web import create_app
from tests.conftest import wait_until


def settle(manager, timeout=10.0):
    """Wait for all background copies to finish."""
    return wait_until(
        lambda: all(
            layer["state"] not in ("copying", "finalizing")
            for layer in manager.state()["layers"]
        ),
        timeout=timeout,
    )


def pull_all(manager, *names):
    for name in names:
        manager.request_pull(name)
    settle(manager)


def export_state(exports, job_id):
    return next(j for j in exports.state() if j["id"] == job_id)


def wait_job(exports, job_id, status, timeout=10.0):
    wait_until(lambda: export_state(exports, job_id)["status"] == status, timeout=timeout)
    return export_state(exports, job_id)


def block_first_open(manager, monkeypatch):
    """Make the first open_cached_layer call wait; returns (entered, release)."""
    entered = threading.Event()
    release = threading.Event()
    real = manager.open_cached_layer

    def wrapper(digest):
        if not entered.is_set():
            entered.set()
            release.wait(timeout=10)
        return real(digest)

    monkeypatch.setattr(manager, "open_cached_layer", wrapper)
    return entered, release


def read_tar(path):
    with tarfile.open(path, "r:") as tar:
        names = tar.getnames()
        members = {name: tar.extractfile(name).read() for name in names}
    return names, members


# ----------------------------------------------------------------------
# size model
# ----------------------------------------------------------------------
def test_tar_size_model_matches_tarfile_exactly():
    cases = [
        [0],
        [1],
        [511],
        [512],
        [513],
        [1000, 2000, 3000],
        [1] * 25,
        [1024 * 1024],
        [3, 5],
    ]
    for sizes in cases:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for index, size in enumerate(sizes):
                info = tarfile.TarInfo(f"member-{index}")
                info.size = size
                tar.addfile(info, io.BytesIO(b"x" * size))
        assert len(buf.getvalue()) == tar_size(sizes), sizes


# ----------------------------------------------------------------------
# split selection + package contents
# ----------------------------------------------------------------------
def test_min_total_split_and_finished_sizes(build):
    manager, catalog = build(
        {"l1": (1000, 1), "l2": (2000, 2), "l3": (4000, 3), "l4": (8000, 4)},
        {"img1": ["l1", "l2"], "img2": ["l2", "l3"], "img3": ["l4"]},
        quota=10_000_000,
    )
    pull_all(manager, "img1", "img2", "img3")
    exports = ExportManager(manager)
    job = exports.create(["img3", "img1", "img2"], 10_000_000, 10_000_000)
    job = wait_job(exports, job["id"], "ready")

    # Independent brute force over every split, using the same deterministic
    # manifest builder, must agree with the chosen total.
    images = [catalog.images[name] for name in ("img1", "img2", "img3")]
    best = None
    for mask in range(1, (1 << len(images)) - 1):
        drive_a = [img for i, img in enumerate(images) if (mask >> i) & 1]
        drive_b = [img for i, img in enumerate(images) if not (mask >> i) & 1]
        total = 0
        for drive, subset in (("a", drive_a), ("b", drive_b)):
            manifest = manifest_bytes("E-X", drive, "t", subset, catalog)
            digests = []
            for img in subset:
                for layer_id in img.layer_ids:
                    digest = catalog.layers[layer_id].digest
                    if digest not in digests:
                        digests.append(digest)
            sizes = [len(manifest)] + [
                catalog.layers_by_digest[d].size_bytes for d in digests
            ]
            total += tar_size(sizes)
        best = total if best is None else min(best, total)
    chosen_total = (
        job["packages"]["a"]["size_bytes"] + job["packages"]["b"]["size_bytes"]
    )
    assert chosen_total == best
    # Both drives carry at least one image.
    assert job["packages"]["a"]["images"] and job["packages"]["b"]["images"]
    # The first image (catalog order) is fixed on drive A.
    assert "img1" in job["packages"]["a"]["images"]

    # Finished files match the predicted sizes exactly, and only the chosen
    # split was written.
    files = sorted(p.name for p in exports.exports_dir.iterdir())
    assert files == [
        f"{job['id'].lower()}-drive-a.tar",
        f"{job['id'].lower()}-drive-b.tar",
    ]
    for drive in ("a", "b"):
        path = exports.exports_dir / f"{job['id'].lower()}-drive-{drive}.tar"
        assert path.stat().st_size == job["packages"][drive]["size_bytes"]


def test_shared_layer_stored_once_per_drive(build):
    mib = 1024 * 1024
    manager, catalog = build(
        {"l1": (1 * mib, 1), "l2": (2 * mib, 2), "l3": (4 * mib, 3), "l4": (8 * mib, 4)},
        {"img1": ["l1", "l2"], "img2": ["l2", "l3"], "img3": ["l4"]},
        quota=32 * mib,
    )
    pull_all(manager, "img1", "img2", "img3")
    exports = ExportManager(manager)
    job = wait_job(
        exports, exports.create(["img1", "img2", "img3"], 10_000_000, 10_000_000)["id"], "ready"
    )
    # Minimal split keeps img1+img2 (which share l2) together on drive A.
    assert set(job["packages"]["a"]["images"]) == {"img1", "img2"}
    assert job["packages"]["b"]["images"] == ["img3"]

    path_a = exports.exports_dir / f"{job['id'].lower()}-drive-a.tar"
    names, members = read_tar(path_a)
    # manifest first, then each shared layer exactly once.
    assert names[0] == "manifest.json"
    layer_names = [n for n in names if n.startswith("layers/")]
    assert len(layer_names) == len(set(layer_names)) == 3
    l2 = catalog.layers["l2"]
    assert f"layers/{l2.hex}.layer" in layer_names

    manifest = json.loads(members["manifest.json"])
    assert manifest["format"] == "edge-cache-export/1"
    assert manifest["drive"] == "a"
    assert [img["name"] for img in manifest["images"]] == ["img1", "img2"]
    # The manifest lists image and layer digests.
    assert len(manifest["layers"]) == 3
    assert {entry["digest"] for entry in manifest["layers"]} == {
        catalog.layers[lid].digest for lid in ("l1", "l2", "l3")
    }
    # Tar payloads are byte-identical to the cached layers.
    for entry in manifest["layers"]:
        digest = hashlib.sha256(members[entry["path"]]).hexdigest()
        assert digest == entry["digest"].split(":", 1)[1]

    path_b = exports.exports_dir / f"{job['id'].lower()}-drive-b.tar"
    names_b, _ = read_tar(path_b)
    assert names_b == ["manifest.json", f"layers/{catalog.layers['l4'].hex}.layer"]


def test_shared_layer_duplicated_across_drives_when_split(build):
    # Two images sharing one layer must each carry it on their own drive.
    manager, catalog = build(
        {"shared": (1000, 1), "x": (9000, 2), "y": (9000, 3)},
        {"img1": ["shared", "x"], "img2": ["shared", "y"]},
        quota=10_000_000,
    )
    pull_all(manager, "img1", "img2")
    exports = ExportManager(manager)
    job = wait_job(exports, exports.create(["img1", "img2"], 10_000_000, 10_000_000)["id"], "ready")
    shared = catalog.layers["shared"]
    for drive in ("a", "b"):
        path = exports.exports_dir / f"{job['id'].lower()}-drive-{drive}.tar"
        names, _ = read_tar(path)
        assert names.count(f"layers/{shared.hex}.layer") == 1


def test_fit_checked_against_finished_size_including_padding(build):
    manager, catalog = build(
        {"l1": (1000, 1), "l2": (2000, 2)},
        {"i1": ["l1"], "i2": ["l2"]},
        quota=10_000_000,
    )
    pull_all(manager, "i1", "i2")
    exports = ExportManager(manager)
    job = wait_job(exports, exports.create(["i1", "i2"], 10_000_000, 10_000_000)["id"], "ready")
    size_a = job["packages"]["a"]["size_bytes"]
    size_b = job["packages"]["b"]["size_bytes"]

    # Exact limits fit.
    ok = wait_job(exports, exports.create(["i1", "i2"], size_a, size_b)["id"], "ready")
    assert ok["packages"]["a"]["fits"] and ok["packages"]["b"]["fits"]

    # One byte short on either drive rejects the whole request (507) and
    # writes nothing.
    with pytest.raises(ExportRejected) as excinfo:
        exports.create(["i1", "i2"], size_a - 1, size_b)
    details = excinfo.value.details["packages"]
    assert details["a"]["overflow_bytes"] == 1
    assert details["b"]["overflow_bytes"] == 0
    with pytest.raises(ExportRejected):
        exports.create(["i1", "i2"], size_a, size_b - 1)
    # Only the two successful jobs' files exist; nothing half-written.
    tars = sorted(exports.exports_dir.glob("*.tar"))
    assert len(tars) == 4
    assert list(exports.exports_dir.glob("*.part")) == []
    # Rejections create no job.
    assert len(exports.state()) == 2


# ----------------------------------------------------------------------
# failure modes: nothing is delivered
# ----------------------------------------------------------------------
def test_reclaim_of_unpacked_source_fails_export(build, monkeypatch):
    manager, catalog = build(
        {"a": (1000, 1), "b": (1000, 2), "c": (1000, 3), "d": (2500, 4)},
        {"x": ["a", "b"], "y": ["c"], "z": ["d"]},
        quota=4500,
    )
    pull_all(manager, "x", "y")
    exports = ExportManager(manager)
    entered, release = block_first_open(manager, monkeypatch)

    job = exports.create(["x", "y"], 10_000_000, 10_000_000)
    assert entered.wait(timeout=10)
    # Pulls are still accepted while the export is writing; the quota forces
    # a reclaim of one of the export's not-yet-packed source layers.
    manager.request_pull("z")
    settle(manager)
    release.set()

    job = wait_job(exports, job["id"], "failed")
    assert "回收" in job["error"]
    # Neither package is delivered, not even a fully written drive A.
    assert list(exports.exports_dir.iterdir()) == []
    with pytest.raises(Conflict):
        exports.package_file(job["id"], "a")
    with pytest.raises(Conflict):
        exports.package_file(job["id"], "b")
    # The competing pull went through.
    assert next(
        i for i in manager.state()["images"] if i["name"] == "z"
    )["complete"] is True


def test_reclaim_of_unrelated_layer_does_not_fail_export(build, monkeypatch):
    manager, catalog = build(
        {"a": (1000, 1), "b": (1000, 2), "big": (1500, 3), "d": (2000, 4)},
        {"x": ["a"], "y": ["b"], "w": ["big"], "z": ["d"]},
        quota=4000,
    )
    pull_all(manager, "x", "y", "w")
    exports = ExportManager(manager)
    entered, release = block_first_open(manager, monkeypatch)

    job = exports.create(["x", "y"], 10_000_000, 10_000_000)
    assert entered.wait(timeout=10)
    # accounted=3500, z needs 2000 -> shortfall 1500, covered by evicting the
    # largest unprotected layer, which is the export-unrelated "big".
    manager.request_pull("z")
    settle(manager)
    release.set()

    wait_job(exports, job["id"], "ready")
    images = {i["name"]: i for i in manager.state()["images"]}
    assert images["z"]["complete"] is True
    assert images["w"]["complete"] is False
    assert images["x"]["complete"] and images["y"]["complete"]


def test_write_failure_cleans_up_and_delivers_nothing(build, monkeypatch):
    manager, catalog = build(
        {"l1": (1000, 1), "l2": (2000, 2)},
        {"i1": ["l1"], "i2": ["l2"]},
        quota=10_000_000,
    )
    pull_all(manager, "i1", "i2")
    exports = ExportManager(manager)

    import app.export as export_mod

    def boom(*args, **kwargs):
        raise OSError("模拟磁盘写失败")

    monkeypatch.setattr(export_mod.tarfile, "open", boom)
    job = exports.create(["i1", "i2"], 10_000_000, 10_000_000)
    job = wait_job(exports, job["id"], "failed")
    assert "模拟磁盘写失败" in job["error"]
    assert list(exports.exports_dir.iterdir()) == []
    with pytest.raises(Conflict):
        exports.package_file(job["id"], "b")


def test_corrupt_cached_layer_fails_export(build):
    manager, catalog = build(
        {"l1": (1000, 1), "l2": (2000, 2)},
        {"i1": ["l1"], "i2": ["l2"]},
        quota=10_000_000,
    )
    pull_all(manager, "i1", "i2")
    path = manager.layers_dir / f"{catalog.layers['l1'].hex}.layer"
    path.write_bytes(b"\x00" * 1000)
    exports = ExportManager(manager)
    job = wait_job(exports, exports.create(["i1", "i2"], 10_000_000, 10_000_000)["id"], "failed")
    assert "校验" in job["error"]
    assert list(exports.exports_dir.iterdir()) == []


# ----------------------------------------------------------------------
# lifecycle rules
# ----------------------------------------------------------------------
def test_download_only_after_both_packages_written(build, monkeypatch):
    manager, catalog = build(
        {"l1": (300_000, 1), "l2": (300_000, 2)},
        {"i1": ["l1"], "i2": ["l2"]},
        quota=10_000_000,
        chunk=1024,
        delay_ms=1,
    )
    pull_all(manager, "i1", "i2")
    exports = ExportManager(manager)
    entered, release = block_first_open(manager, monkeypatch)

    job = exports.create(["i1", "i2"], 10_000_000, 10_000_000)
    assert entered.wait(timeout=10)
    assert export_state(exports, job["id"])["status"] == "writing"
    for drive in ("a", "b"):
        with pytest.raises(Conflict):
            exports.package_file(job["id"], drive)
    release.set()
    wait_job(exports, job["id"], "ready")
    for drive in ("a", "b"):
        path, name = exports.package_file(job["id"], drive)
        assert path.is_file()
        assert name == f"{job['id'].lower()}-drive-{drive}.tar"


def test_concurrent_export_rejected(build, monkeypatch):
    manager, catalog = build(
        {"l1": (1000, 1), "l2": (2000, 2), "l3": (500, 3)},
        {"i1": ["l1"], "i2": ["l2"], "i3": ["l3"]},
        quota=10_000_000,
    )
    pull_all(manager, "i1", "i2", "i3")
    exports = ExportManager(manager)
    entered, release = block_first_open(manager, monkeypatch)
    exports.create(["i1", "i2"], 10_000_000, 10_000_000)
    assert entered.wait(timeout=10)
    with pytest.raises(Conflict):
        exports.create(["i2", "i3"], 10_000_000, 10_000_000)
    release.set()


def test_validation_rules(build):
    manager, catalog = build(
        {"l1": (1000, 1), "l2": (2000, 2)},
        {"i1": ["l1"], "i2": ["l2"]},
        quota=10_000_000,
    )
    pull_all(manager, "i1")  # i2 stays incomplete
    exports = ExportManager(manager)
    with pytest.raises(ExportValidation):
        exports.create("i1", 100, 100)  # not a list
    with pytest.raises(ExportValidation):
        exports.create(["i1"], 100, 100)  # fewer than two
    with pytest.raises(ExportValidation):
        exports.create(["i1", "i1"], 100, 100)  # duplicate
    with pytest.raises(ExportValidation):
        exports.create(["i1", "i2"], None, 100)  # missing limit
    with pytest.raises(ExportValidation):
        exports.create(["i1", "i2"], -5, 100)  # non-positive limit
    with pytest.raises(NotFound):
        exports.create(["i1", "ghost"], 100, 100)
    with pytest.raises(Conflict):
        exports.create(["i1", "i2"], 100, 100)  # i2 not complete


def test_startup_cleans_leftover_packages(build):
    manager, catalog = build(
        {"l1": (1000, 1), "l2": (2000, 2)},
        {"i1": ["l1"], "i2": ["l2"]},
        quota=10_000_000,
    )
    pull_all(manager, "i1", "i2")
    exports = ExportManager(manager)
    job = wait_job(exports, exports.create(["i1", "i2"], 10_000_000, 10_000_000)["id"], "ready")
    assert len(list(exports.exports_dir.iterdir())) == 2
    # A fresh manager (service restart) wipes undeliverable packages.
    restarted = ExportManager(manager)
    assert list(restarted.exports_dir.iterdir()) == []
    assert restarted.state() == []


# ----------------------------------------------------------------------
# HTTP surface
# ----------------------------------------------------------------------
@pytest.fixture
def client(build):
    manager, catalog = build(
        {"l1": (64 * 1024, 1), "l2": (64 * 1024, 2), "l3": (32 * 1024, 3)},
        {"i1": ["l1"], "i2": ["l2"], "i3": ["l3"]},
        quota=10_000_000,
        chunk=2048,
        delay_ms=1,
    )
    app = create_app(manager.settings, catalog=catalog, manager=manager)
    app.testing = True
    return app.test_client(), manager, catalog, app


def wait_http_job(client, job_id, status, timeout=10.0):
    def done():
        jobs = client.get("/api/state").get_json()["exports"]
        job = next((j for j in jobs if j["id"] == job_id), None)
        return job is not None and job["status"] == status

    wait_until(done, timeout=timeout)


def test_export_flow_over_http(client):
    c, manager, catalog, app = client
    c.post("/api/pulls", json={"image": "i1"})
    c.post("/api/pulls", json={"image": "i2"})
    wait_until(
        lambda: c.get("/api/state").get_json()["totals"]["complete_images"] == 2,
        timeout=10,
    )
    created = c.post(
        "/api/exports",
        json={"images": ["i1", "i2"], "limit_a": "10MiB", "limit_b": 10 * 1024 * 1024},
    )
    assert created.status_code == 201
    job = created.get_json()
    assert job["status"] in ("writing", "ready")
    wait_http_job(c, job["id"], "ready")

    state = c.get("/api/state").get_json()
    export = next(j for j in state["exports"] if j["id"] == job["id"])
    assert export["downloads_ready"] is True

    for drive in ("a", "b"):
        response = c.get(f"/api/exports/{job['id']}/packages/{drive}")
        assert response.status_code == 200
        assert "attachment" in response.headers["Content-Disposition"]
        expected = export["packages"][drive]["size_bytes"]
        assert len(response.data) == expected
        with tarfile.open(fileobj=io.BytesIO(response.data), mode="r:") as tar:
            assert tar.getnames()[0] == "manifest.json"


def test_export_oversize_returns_507_over_http(client):
    c, manager, catalog, app = client
    c.post("/api/pulls", json={"image": "i1"})
    c.post("/api/pulls", json={"image": "i2"})
    wait_until(
        lambda: c.get("/api/state").get_json()["totals"]["complete_images"] == 2,
        timeout=10,
    )
    response = c.post(
        "/api/exports", json={"images": ["i1", "i2"], "limit_a": 100, "limit_b": 100}
    )
    assert response.status_code == 507
    body = response.get_json()
    assert "装不下" in body["error"]
    assert body["details"]["packages"]["a"]["overflow_bytes"] > 0
    # Nothing was written and no job is listed.
    exports = app.extensions["export_manager"]
    assert list(exports.exports_dir.iterdir()) == []
    assert c.get("/api/state").get_json()["exports"] == []


def test_export_bad_requests_over_http(client):
    c, manager, catalog, app = client
    c.post("/api/pulls", json={"image": "i1"})
    wait_until(
        lambda: c.get("/api/state").get_json()["totals"]["complete_images"] == 1,
        timeout=10,
    )
    assert c.post("/api/exports", json={}).status_code == 400
    assert c.post("/api/exports", json={"images": ["i1"]}).status_code == 400
    assert (
        c.post(
            "/api/exports",
            json={"images": ["i1", "i2"], "limit_a": "abc", "limit_b": 100},
        ).status_code
        == 400
    )
    assert (
        c.post(
            "/api/exports",
            json={"images": ["i1", "ghost"], "limit_a": 100, "limit_b": 100},
        ).status_code
        == 404
    )
    # i2 is known but not complete.
    assert (
        c.post(
            "/api/exports",
            json={"images": ["i1", "i2"], "limit_a": 10_000_000, "limit_b": 10_000_000},
        ).status_code
        == 409
    )
    assert c.get("/api/exports/E-0001/packages/a").status_code == 404
    assert c.get("/api/exports/ghost/packages/a").status_code == 404
