"""Flask application factory and JSON API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request

from .cache import CacheManager, Conflict, NotFound, PullRejected
from .catalog import Catalog, CatalogError
from .config import Settings


def create_app(
    settings: Settings | None = None,
    catalog: Catalog | None = None,
    manager: CacheManager | None = None,
) -> Flask:
    settings = settings or Settings.from_env()
    base = Path(__file__).resolve().parent
    app = Flask(
        __name__,
        template_folder=str(base / "templates"),
        static_folder=str(base / "static"),
    )
    app.config["JSON_SORT_KEYS"] = False

    if manager is None:
        catalog = catalog or Catalog.load(settings.catalog_path)
        manager = CacheManager(catalog, settings)
    app.extensions["cache_manager"] = manager
    app.extensions["settings"] = settings

    def conflict(message: str, status: int = 409):
        return jsonify({"error": message}), status

    @app.errorhandler(NotFound)
    def _not_found(exc: NotFound):
        return conflict(str(exc), 404)

    @app.errorhandler(Conflict)
    def _conflict(exc: Conflict):
        return conflict(str(exc), 409)

    @app.errorhandler(PullRejected)
    def _rejected(exc: PullRejected):
        return jsonify({"error": str(exc), "details": exc.details}), 507

    @app.errorhandler(CatalogError)
    def _catalog_error(exc: CatalogError):
        return conflict(str(exc), 500)

    def body() -> dict[str, Any]:
        data = request.get_json(silent=True)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise Conflict("请求体必须是 JSON 对象")
        return data

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok"})

    @app.get("/api/state")
    def state():
        return jsonify(manager.state())

    @app.post("/api/pulls")
    def create_pull():
        image = body().get("image")
        if not isinstance(image, str) or not image.strip():
            return conflict("缺少 image 字段", 400)
        return jsonify(manager.request_pull(image.strip())), 201

    @app.post("/api/pulls/<order_id>/cancel")
    def cancel_pull(order_id: str):
        return jsonify(manager.cancel_order(order_id))

    @app.post("/api/layers/<digest>/pause")
    def pause_layer(digest: str):
        after = body().get("after_bytes")
        if after is not None:
            try:
                after = int(after)
            except (TypeError, ValueError):
                return conflict("after_bytes 必须是整数", 400)
            if after < 0:
                return conflict("after_bytes 不能为负", 400)
        return jsonify(manager.pause_layer(digest, after))

    @app.post("/api/layers/<digest>/resume")
    def resume_layer(digest: str):
        return jsonify(manager.resume_layer(digest))

    @app.post("/api/images/<path:name>/retain")
    def retain_image(name: str):
        data = body()
        retain = data.get("retain", True)
        if not isinstance(retain, bool):
            return conflict("retain 必须是布尔值", 400)
        return jsonify(manager.set_retained(name, retain))

    return app
