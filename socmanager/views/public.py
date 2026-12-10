from urllib.parse import urlencode

from flask import Blueprint, abort, current_app, redirect, render_template, request

from ..forms import NewsletterForm, NewsletterUnsubscribeForm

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


@bp.route("/choir.html")
def choir() -> str:
    return render_template("public/choir.html")


@bp.route("/head.html")
def head() -> str:
    return render_template("public/head.html")


@bp.route("/press.html")
def press() -> str:
    return render_template("public/press.html")


@bp.route("/contact.html")
def contact() -> str:
    return render_template("public/contact.html")


@bp.route("/privacy.html")
def privacy() -> str:
    return render_template("public/privacy.html")


@bp.route("/press")
@bp.route("/press/")
def press_root_redirect():
    return redirect("/press.html")


@bp.route("/press/<slug>.html")
def press_article_redirect(slug: str):
    if slug == "index":
        return redirect("/press.html")
    if not (slug.isascii() and slug.isalpha() and slug.islower()):
        abort(404)
    query = urlencode({"next": f"/member/wiki/press/{slug}"})
    return redirect(f"/login.html?{query}")


@bp.route("/tickets.html")
def tickets() -> str:
    if current_app.config.get("SALE_TEMPORARILY_CLOSED", False):
        return render_template("public/tickets_closed.html")
    form = NewsletterForm()
    return render_template("public/tickets_info.html", form=form)


@bp.route("/newsletter.html", methods=["GET", "POST"])
def newsletter() -> str:
    remove_email = request.values.get("remove", "").strip()
    if remove_email:
        unsub_form = NewsletterUnsubscribeForm(remove=remove_email)
        if request.method == "POST" and unsub_form.validate_on_submit():
            # TODO(db): Delete matching entry from newsletter table once DB is connected.
            return render_template("public/newsletter_removed.html")
        return render_template(
            "public/newsletter_remove.html", form=unsub_form, email=remove_email
        )

    form = NewsletterForm()
    if form.validate_on_submit():
        # TODO(db): Persist newsletter subscription in DB once SQLAlchemy is connected.
        return render_template("public/newsletter_ok.html")
    return render_template("public/newsletter.html", form=form)


