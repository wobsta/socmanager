from datetime import date
import os
from pathlib import Path

from flask import Flask, request
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import DefaultConfig

PUBLIC_MENU = (
    {"url": "/index.html", "label": "Startseite"},
    {
        "label": "Projekte",
        "children": (
            ("/project.html", "Projekte"),
            ("/news.html", "Aktuelles"),
        ),
    },
    {"url": "/tickets.html", "label": "Karten"},
    {
        "label": "Chor",
        "children": (
            ("/choir.html", "Chor"),
            ("/head.html", "Leitung"),
        ),
    },
    {"url": "/press.html", "label": "Presse"},
    {"url": "/contact.html", "label": "Impressum"},
)


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_object(DefaultConfig)

    secrets_file = Path(app.config["BASE_DIR"]) / "secrets.py"
    if secrets_file.is_file():
        app.config.from_pyfile(secrets_file)

    settings_env = os.environ.get("SOCMANAGER_SETTINGS")
    if settings_env:
        app.config.from_pyfile(settings_env)

    if test_config is not None:
        app.config.update(test_config)

    if not app.config.get("DEV", True):
        app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
            app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1
        )

    @app.context_processor
    def inject_layout_context() -> dict:
        active_path = "/index.html" if request.path == "/" else request.path
        return {
            "public_menu": PUBLIC_MENU,
            "active_path": active_path,
            "member": None,
            "ticket_sale_open": bool(app.config.get("TICKET_SALE_OPEN", False)),
            "current_year": date.today().year,
        }

    from .views.public import bp as public_bp

    app.register_blueprint(public_bp)
    return app
