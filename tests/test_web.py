"""HTTP API tests against a real Flask test client."""

from __future__ import annotations

import pytest

from app.web import create_app
from tests.conftest import wait_until


@pytest.fixture
def client(build):
    manager, catalog = build(
        {"base": (64 * 1024, 1), "web": (64 * 1024, 2), "big": (400 * 1024, 3)},
        {"app": ["base", "web"], "heavy": ["base", "big"]},
        quota=300 * 1024,
        chunk=2048,
        delay_ms=1,
    )
    app = create_app(manager.settings, catalog=catalog, manager=manager)
    app.testing = True
    return app.test_client(), manager, catalog


def test_index_and_health(client):
    c, _, _ = client
    page = c.get("/")
    assert page.status_code == 200
    assert "镜像清单" in page.get_data(as_text=True)
    assert c.get("/api/health").get_json()["status"] == "ok"


def test_pull_cancel_and_state(client):
    c, manager, catalog = client
    created = c.post("/api/pulls", json={"image": "app"})
    assert created.status_code == 201
    order_id = created.get_json()["id"]
    wait_until(
        lambda: c.get("/api/state").get_json()["totals"]["complete_images"] == 1,
        timeout=10,
    )
    state = c.get("/api/state").get_json()
    assert "app" in state["complete_images"]
    assert state["quota"]["complete_bytes"] == 128 * 1024
    orders = {o["id"]: o for o in state["orders"]}
    assert orders[order_id]["status"] == "ready"


def test_quota_rejection_returns_507(client):
    c, manager, catalog = client
    # heavy needs base + big; big alone is 400KiB > quota 300KiB.
    response = c.post("/api/pulls", json={"image": "heavy"})
    assert response.status_code == 507
    body = response.get_json()
    assert "配额" in body["error"]
    assert body["details"]["shortfall_bytes"] > 0
    # Cache unchanged.
    assert c.get("/api/state").get_json()["quota"]["accounted_bytes"] == 0


def test_pause_resume_over_http(client):
    c, manager, catalog = client
    base_digest = catalog.layers["base"].digest
    c.post("/api/pulls", json={"image": "app"})
    response = c.post(
        f"/api/layers/{base_digest}/pause", json={"after_bytes": 8192}
    )
    assert response.status_code == 200
    wait_until(
        lambda: next(
            l for l in c.get("/api/state").get_json()["layers"]
            if l["digest"] == base_digest
        )["state"] == "paused",
        timeout=10,
    )
    paused = c.post(f"/api/layers/{base_digest}/resume").get_json()
    assert paused["state"] in ("copying", "complete")


def test_retain_endpoint_rules(client):
    c, _, catalog = client
    assert c.post("/api/images/app/retain", json={"retain": True}).status_code == 409
    c.post("/api/pulls", json={"image": "app"})
    wait_until(
        lambda: c.get("/api/state").get_json()["totals"]["complete_images"] == 1,
        timeout=10,
    )
    ok = c.post("/api/images/app/retain", json={"retain": True})
    assert ok.status_code == 200
    assert ok.get_json()["retained"] is True
    assert c.post("/api/images/app/retain", json={"retain": "yes"}).status_code == 400


def test_bad_requests(client):
    c, _, _ = client
    assert c.post("/api/pulls", json={}).status_code == 400
    assert c.post("/api/pulls", json={"image": "ghost"}).status_code == 404
    assert c.post("/api/pulls/P-9999/cancel").status_code == 404
    assert c.post("/api/images/ghost/retain", json={"retain": True}).status_code == 404
