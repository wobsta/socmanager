from flask import Blueprint, render_template

bp = Blueprint("public", __name__)


@bp.route("/")
@bp.route("/index.html")
def index() -> str:
    return render_template("public/index.html")


@bp.route("/news.html")
def news() -> str:
    return render_template("public/news.html")


@bp.route("/project.html")
def project() -> str:
    return render_template("public/project.html")

