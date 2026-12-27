"""Flask application factory.

``create_app`` builds and configures the application, registers every extension,
imports the model registry so ``db.configure_mappers()`` resolves cleanly, and
mounts the route blueprints.
"""

import logging
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, url_for
from flask_login import current_user

from app.extensions import csrf, db, login_manager, migrate
from app.utils.decorators import wants_json
from app.utils.money import format_inr, format_inr_plain

logger = logging.getLogger("phoenix_broast")


def create_app(config_object: str = "config.Config") -> Flask:
    app = Flask(__name__)

    # --- configuration ---
    app.config.from_object(config_object)
    # The SQLite file lives next to the package, independent of the cwd.
    if str(app.config["SQLALCHEMY_DATABASE_URI"]).startswith("sqlite"):
        Path(app.root_path).parent.joinpath("instance").mkdir(exist_ok=True)

    # --- extensions ---
    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    csrf.init_app(app)

    # --- register all models so mappers resolve with zero missing-class errors ---
    from app import models  # noqa: F401  (import for side effects)

    with app.app_context():
        db.configure_mappers()

    # --- blueprints ---
    from app.routes.auth import bp as auth_bp
    from app.routes.cashier import bp as cashier_bp
    from app.routes.admin import bp as admin_bp
    from app.routes.payments import bp as payments_bp
    from app.routes.receipts import bp as receipts_bp
    from app.routes.ai_analytics import bp as ai_bp
    from app.routes.display import bp as display_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(cashier_bp, url_prefix="/pos")
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(payments_bp)
    app.register_blueprint(receipts_bp)
    app.register_blueprint(ai_bp, url_prefix="/admin")
    app.register_blueprint(display_bp)

    @app.route("/")
    def index():
        if not current_user.is_authenticated:
            return redirect(url_for("auth.login"))
        if current_user.role == "ADMIN":
            return redirect(url_for("admin.dashboard"))
        if current_user.role == "CASHIER":
            return redirect(url_for("cashier.pos"))
        return redirect(url_for("auth.login"))

    @app.route("/favicon.ico")
    def favicon():
        return send_from_directory(app.static_folder, "favicon.ico")

    @login_manager.unauthorized_handler
    def _unauthorized():
        if wants_json():
            return jsonify(error="unauthorized", message="Please sign in to continue."), 401
        return redirect(url_for("auth.login", next=request.path))

    # Service worker must be served from the origin root so its scope is /.
    @app.route("/sw.js")
    def service_worker():
        response = send_from_directory(app.static_folder, "sw.js")
        response.headers["Cache-Control"] = "no-cache"
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    # --- template context helpers ---
    @app.context_processor
    def inject_helpers():
        return {
            "format_inr": format_inr,
            "format_inr_plain": format_inr_plain,
            "app_config": app.config,
        }

    # --- error handlers ---
    @app.errorhandler(403)
    def _forbidden(_e):
        if wants_json():
            return jsonify(error="forbidden", message="Access denied."), 403
        return render_template("errors/403.html"), 403

    @app.errorhandler(500)
    def _server_error(_e):
        logger.exception("unhandled server error")
        return ("500 Internal Server Error", 500)

    return app
