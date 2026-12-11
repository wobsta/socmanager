from datetime import date
import os
from pathlib import Path

from flask import Flask, request
from flask_wtf.csrf import CSRFProtect
from markupsafe import Markup, escape
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import DefaultConfig

csrf = CSRFProtect()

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

    csrf.init_app(app)

    from . import db, seed

    db.init_app(app)
    seed.init_app(app)

    def contact_email(address: str | None = None) -> Markup:
        raw = address or app.config["FROM_EMAIL"]
        user, domain = raw.split("@", 1)
        u_esc = escape(user)
        d_esc = escape(domain)
        return Markup(
            f'<span class="soc-email" data-u="{u_esc}" data-d="{d_esc}">'
            f"<noscript>{u_esc} [at] {d_esc}</noscript></span>"
        )

    app.jinja_env.globals["contact_email"] = contact_email

    if not app.config.get("DEV", True):
        app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
            app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1
        )

    @app.context_processor
    def inject_layout_context() -> dict:
        from .auth import get_current_member

        active_path = "/index.html" if request.path == "/" else request.path
        return {
            "public_menu": PUBLIC_MENU,
            "active_path": active_path,
            "member": get_current_member(),
            "ticket_sale_open": bool(app.config.get("TICKET_SALE_OPEN", False)),
            "current_year": date.today().year,
        }

    from .views.admin import bp as admin_bp
    from .views.member import bp as member_bp
    from .views.public import bp as public_bp

    app.register_blueprint(public_bp)
    app.register_blueprint(member_bp)
    app.register_blueprint(admin_bp)
    return app
