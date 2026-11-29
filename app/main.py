"""Production-ish entrypoint: waitress serving the Flask app."""

from __future__ import annotations

import os

from waitress import serve

from .config import Settings
from .web import create_app


def main() -> None:
    settings = Settings.from_env()
    app = create_app(settings)
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    threads = int(os.environ.get("SERVER_THREADS", "8"))
    print(
        f"edge layer cache on http://{host}:{port} "
        f"(quota={settings.quota_bytes} bytes, data={settings.data_dir})",
        flush=True,
    )
    serve(app, host=host, port=port, threads=threads)


if __name__ == "__main__":
    main()
