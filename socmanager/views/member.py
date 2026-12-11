from __future__ import annotations

import datetime

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import desc, select
from sqlalchemy.orm import selectinload

from ..auth import get_current_member, login_required
from ..db import get_db
from ..forms import MemberAccessForm, MemberDataForm, parse_coord_decimal
from ..models import Change, Circular, Member, Message
from ..password import hash_password_for_storage, verify_password

bp = Blueprint("member", __name__, url_prefix="/member")


def _clean_text(new_raw: str | None, old_val: str | None) -> str | None:
    cleaned = (new_raw or "").strip()
    if not cleaned:
        return "" if old_val == "" else None
    return cleaned


@bp.route("/")
@bp.route("/index.html")
@login_required
def index() -> Response:
    return redirect(url_for("member.data"))


@bp.route("/data.html")
@login_required
def data() -> str:
    member = get_current_member()
    assert member is not None
    visible_tags = [t for t in member.tags if t.visible]
    has_password = bool(member.passwd)
    return render_template(
        "member/data.html",
        visible_tags=visible_tags,
        has_password=has_password,
    )


@bp.route("/data_edit.html", methods=["GET", "POST"])
@login_required
def data_edit():
    member = get_current_member()
    assert member is not None

    if request.method == "GET":
        form = MemberDataForm(
            title=member.title or "",
            co=member.co or "",
            street=member.street or "",
            zip=member.zip or "",
            city=member.city or "",
            lateral=f"{member.lateral:.6f}" if member.lateral is not None else "",
            longitudinal=(
                f"{member.longitudinal:.6f}"
                if member.longitudinal is not None
                else ""
            ),
            phone=member.phone or "",
            email=member.email or "",
            email_private=bool(member.email_private),
            birthday=member.birthday,
            birthday_private=bool(member.birthday_private),
            note=member.note or "",
        )
    else:
        form = MemberDataForm()

    if form.validate_on_submit():
        session = get_db()
        old_snapshot = member.audit_snapshot()

        member.title = _clean_text(form.title.data, member.title)
        member.co = _clean_text(form.co.data, member.co)
        member.street = _clean_text(form.street.data, member.street)
        member.zip = _clean_text(form.zip.data, member.zip)
        member.city = _clean_text(form.city.data, member.city)
        member.lateral = parse_coord_decimal(
            form.lateral.data, min_val=-90, max_val=90, label="Breitengrad"
        )
        member.longitudinal = parse_coord_decimal(
            form.longitudinal.data, min_val=-180, max_val=180, label="Längengrad"
        )
        member.phone = _clean_text(form.phone.data, member.phone)
        member.email = _clean_text(form.email.data, member.email)
        member.email_private = bool(form.email_private.data)
        member.birthday = form.birthday.data
        member.birthday_private = bool(form.birthday_private.data)
        member.note = _clean_text(form.note.data, member.note)

        new_snapshot = member.audit_snapshot()
        if old_snapshot != new_snapshot:
            session.add(
                Change(
                    text=f"{old_snapshot}\n\nwurde geändert in\n\n{new_snapshot}",
                    note="Änderung von Mitgliederdaten",
                    member_id=member.id,
                    editor_id=member.id,
                )
            )
            session.commit()
            flash("Deine Mitgliederdaten wurden gespeichert.", "success")
        else:
            flash("Keine Änderungen an Deinen Mitgliederdaten vorgenommen.", "info")
        return redirect(url_for("member.data"))

    return render_template("member/data_edit.html", form=form)


@bp.route("/access.html", methods=["GET", "POST"])
@login_required
def access():
    member = get_current_member()
    assert member is not None
    has_password = bool(member.passwd)

    if request.method == "GET":
        form = MemberAccessForm(login=member.login or "")
    else:
        form = MemberAccessForm()

    if form.validate_on_submit():
        session = get_db()
        desired_login = (form.login.data or "").strip()
        old_pw = form.old_passwd.data or ""
        new_pw = form.new_passwd.data or ""

        ok = True
        if not desired_login:
            form.login.errors.append("Bitte einen Benutzernamen angeben.")
            ok = False
        else:
            existing = session.scalar(
                select(Member).where(
                    Member.login == desired_login, Member.id != member.id
                )
            )
            if existing is not None:
                form.login.errors.append(
                    "Dieser Benutzername wird bereits von einem anderen Chormitglied verwendet."
                )
                ok = False

        if has_password:
            if not old_pw:
                form.old_passwd.errors.append(
                    "Bitte Dein bisheriges Passwort zur Bestätigung eingeben."
                )
                ok = False
            else:
                valid_old, _ = verify_password(old_pw, member.salt, member.passwd)
                if not valid_old:
                    form.old_passwd.errors.append(
                        "Das bisherige Passwort stimmt nicht."
                    )
                    ok = False
        else:
            if old_pw:
                form.old_passwd.errors.append(
                    "Es ist bisher noch kein Passwort hinterlegt – bitte dieses Feld leer lassen."
                )
                ok = False

        if ok:
            old_snapshot = member.audit_snapshot()
            use_scrypt = bool(
                current_app.config.get("UPGRADE_LEGACY_PASSWORDS", False)
            )
            member.login = desired_login
            member.salt, member.passwd = hash_password_for_storage(
                new_pw, use_scrypt=use_scrypt
            )
            new_snapshot = member.audit_snapshot()
            if old_snapshot != new_snapshot:
                session.add(
                    Change(
                        text=f"{old_snapshot}\n\nwurde geändert in\n\n{new_snapshot}",
                        note="Änderung von Zugangsdaten",
                        member_id=member.id,
                        editor_id=member.id,
                    )
                )
            session.commit()
            flash("Deine Zugangsdaten (Benutzername & Passwort) wurden gespeichert.", "success")
            return redirect(url_for("member.data"))

    return render_template(
        "member/access.html",
        form=form,
        has_password=has_password,
    )


@bp.route("/circulars.html")
@login_required
def circulars() -> str:
    member = get_current_member()
    assert member is not None
    session = get_db()
    messages = session.scalars(
        select(Message)
        .join(Circular)
        .options(selectinload(Message.circular))
        .where(Message.member_id == member.id)
        .order_by(desc(Circular.created), desc(Circular.id))
    ).all()
    unread_circulars = [m.circular for m in messages if m.access_by is None]
    read_circulars = [m.circular for m in messages if m.access_by is not None]
    return render_template(
        "member/circulars.html",
        unread_circulars=unread_circulars,
        read_circulars=read_circulars,
    )


@bp.route("/privacy.html")
@login_required
def privacy() -> str:
    return render_template("member/privacy.html")


@bp.route("/tags.html")
@login_required
def tags() -> str:
    member = get_current_member()
    assert member is not None
    visible_tags = [t for t in member.tags if t.visible]
    return render_template("member/tags.html", visible_tags=visible_tags)


@bp.route("/message/<name>/show.html")
@login_required
def message_show(name: str) -> str:
    member = get_current_member()
    assert member is not None
    session = get_db()
    msg = session.scalar(
        select(Message)
        .join(Circular)
        .options(selectinload(Message.circular).selectinload(Circular.attachments))
        .where(Message.member_id == member.id, Circular.name == name)
    )
    if msg is None:
        abort(404)
    if msg.access_by is None:
        msg.access_by = "online"
        msg.access_when = datetime.datetime.now()
        session.commit()
    return render_template("member/message.html", circular=msg.circular)


@bp.route("/recordings.html")
@login_required
def recordings_placeholder() -> str:
    return render_template(
        "member/placeholder.html",
        page_title="Aufnahmen",
        heading="Konzertmitschnitte & Aufnahmen-Abo",
    )


@bp.route("/photos.html")
@login_required
def photos_placeholder() -> str:
    return render_template(
        "member/placeholder.html",
        page_title="Fotoalben",
        heading="Fotoalben & Who-is-Who",
    )
