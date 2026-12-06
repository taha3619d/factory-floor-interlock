"""Transport layer: the Flask application factory.

``create_app()`` wires together the junction manager (runtime +
persistence), the API blueprint, the operator console (served from
``static/`` at the project root) and the domain-error handler that maps
``DomainError.http_status`` onto JSON error responses.
"""
from __future__ import annotations

import os
from pathlib import Path

from flask import Flask, jsonify, send_from_directory

from app.api.routes import bp as api_bp
from app.config import EngineConfig
from app.domain.models import DomainError
from app.runtime.manager import JunctionManager

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = PROJECT_ROOT / "static"


def create_app(
    config: EngineConfig | None = None,
    db_path: str | None = None,
    manager: JunctionManager | None = None,
) -> Flask:
    app = Flask(
        __name__,
        static_folder=str(STATIC_DIR),
        static_url_path="/static",
    )
    if manager is None:
        manager = JunctionManager(
            config=config,
            db_path=db_path
            or os.environ.get(
                "FACTORY_DB_PATH", str(PROJECT_ROOT / "factory_interlock.db")
            ),
        )
    app.extensions["junction_manager"] = manager
    app.register_blueprint(api_bp)

    @app.get("/")
    def index():
        return send_from_directory(STATIC_DIR, "index.html")

    @app.get("/healthz")
    def healthz():
        return jsonify({"status": "ok", "junctions": manager.junction_ids()})

    @app.errorhandler(DomainError)
    def handle_domain_error(err: DomainError):
        return jsonify({"error": str(err)}), err.http_status

    @app.errorhandler(404)
    def handle_404(_err):
        return jsonify({"error": "not found"}), 404

    return app
