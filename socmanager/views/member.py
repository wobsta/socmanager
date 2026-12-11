from __future__ import annotations

import datetime
import io
import re

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from markupsafe import escape
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import selectinload

from ..auth import get_current_member, login_required
from ..db import get_db
from ..forms import MemberAccessForm, MemberDataForm, parse_coord_decimal
from ..models import Attachment, Change, Circular, Member, Message
from ..password import hash_password_for_storage, verify_password

bp = Blueprint("member", __name__, url_prefix="/member")

CIRCULARS_PER_PAGE = 20

ATTACHMENT_TYPE_INFO: dict[str, tuple[str, str]] = {
    "application/pdf": ("PDF-Dokument", "pdf"),
    "text/calendar": ("iCalendar-Termin", "calendar"),
    "application/vnd.google-earth.kml+xml": ("Google-Earth-KML", "map"),
    "image/jpeg": ("JPEG-Bild", "image"),
    "image/png": ("PNG-Bild", "image"),
}


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}".replace(".", ",") + " kB"
    return f"{size / (1024 * 1024):.1f}".replace(".", ",") + " MB"


def _render_circular_html(raw_html: str, member: Member) -> str:
    placeholders = {
        "firstname": str(escape(member.firstname)),
        "lastname": str(escape(member.lastname)),
        "salutation": str(escape(member.salutation)),
    }
    try:
        return raw_html % placeholders
    except (KeyError, ValueError, TypeError):
        return re.sub(
            r"%\((firstname|lastname|salutation)\)s",
            lambda m: placeholders[m.group(1)],
            raw_html,
        )


def _pagination_window(page: int, total_pages: int) -> list[int | None]:
    if total_pages <= 7:
        return list(range(1, total_pages + 1))
    pages: set[int] = {1, total_pages, page}
    for delta in (-2, -1, 1, 2):
        candidate = page + delta
        if 1 <= candidate <= total_pages:
            pages.add(candidate)
    ordered = sorted(pages)
    result: list[int | None] = []
    prev = 0
    for p in ordered:
        if prev and p - prev > 1:
            if p - prev == 2:
                result.append(prev + 1)
            else:
                result.append(None)
        result.append(p)
        prev = p
    return result


def _get_and_mark_member_message(
    session, member_id: int, circular_ref: str
) -> Message:
    if circular_ref.isdigit():
        cond = or_(Circular.id == int(circular_ref), Circular.name == circular_ref)
    else:
        cond = Circular.name == circular_ref

    msg = session.scalar(
        select(Message)
        .join(Circular)
        .options(selectinload(Message.circular))
        .where(Message.member_id == member_id, cond)
    )
    if msg is None:
        abort(404)
    if msg.access_by is None:
        msg.access_by = "online"
        msg.access_when = datetime.datetime.now()
        session.commit()
    return msg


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

    total_count = (
        session.scalar(
            select(func.count(Message.id)).where(Message.member_id == member.id)
        )
        or 0
    )
    total_pages = max(
        1, (total_count + CIRCULARS_PER_PAGE - 1) // CIRCULARS_PER_PAGE
    )
    raw_page = request.args.get("page", 1, type=int)
    page = 1 if raw_page is None or raw_page < 1 else min(raw_page, total_pages)

    messages = session.scalars(
        select(Message)
        .join(Circular)
        .options(selectinload(Message.circular))
        .where(Message.member_id == member.id)
        .order_by(desc(Circular.created), desc(Circular.id))
        .limit(CIRCULARS_PER_PAGE)
        .offset((page - 1) * CIRCULARS_PER_PAGE)
    ).all()

    circ_ids = [m.circular_id for m in messages]
    att_counts: dict[int, int] = {}
    if circ_ids:
        att_counts = dict(
            session.execute(
                select(Attachment.circular_id, func.count(Attachment.id))
                .where(Attachment.circular_id.in_(circ_ids))
                .group_by(Attachment.circular_id)
            ).all()
        )

    items = [
        {
            "circular": m.circular,
            "is_read": m.access_by is not None,
            "attachment_count": att_counts.get(m.circular_id, 0),
        }
        for m in messages
    ]

    start_idx = (page - 1) * CIRCULARS_PER_PAGE + 1 if total_count else 0
    end_idx = min(page * CIRCULARS_PER_PAGE, total_count)

    return render_template(
        "member/circulars.html",
        items=items,
        page=page,
        total_pages=total_pages,
        total_count=total_count,
        start_idx=start_idx,
        end_idx=end_idx,
        page_window=_pagination_window(page, total_pages),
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


@bp.route("/message/<name>/show.html", methods=["GET", "POST"])
@login_required
def message_show(name: str) -> str:
    member = get_current_member()
    assert member is not None
    session = get_db()
    msg = _get_and_mark_member_message(session, member.id, name)

    rendered_html = _render_circular_html(msg.circular.html, member)
    has_h1 = "<h1" in rendered_html.lower()

    att_rows = session.execute(
        select(
            Attachment.name,
            Attachment.mimetype,
            func.octet_length(Attachment.data).label("size"),
        )
        .where(Attachment.circular_id == msg.circular_id)
        .order_by(Attachment.circular_order, Attachment.id)
    ).all()

    attachments = []
    for att_name, att_mime, att_size in att_rows:
        type_label, icon_kind = ATTACHMENT_TYPE_INFO.get(
            att_mime, (att_mime, "file")
        )
        attachments.append(
            {
                "name": att_name,
                "mimetype": att_mime,
                "type_label": type_label,
                "icon_kind": icon_kind,
                "size_label": _format_bytes(int(att_size or 0)),
            }
        )

    # Determine neighbor circulars (newer / older) and exact archive page for this member
    ordered_nav = session.execute(
        select(
            Circular.id,
            Circular.name,
            Circular.title,
            Circular.created,
        )
        .join(Message, Message.circular_id == Circular.id)
        .where(Message.member_id == member.id)
        .order_by(desc(Circular.created), desc(Circular.id))
    ).all()

    newer_circular = None
    older_circular = None
    return_page: int | None = None
    for idx, nav_row in enumerate(ordered_nav):
        if nav_row.id == msg.circular_id:
            if idx > 0:
                newer_circular = ordered_nav[idx - 1]
            if idx + 1 < len(ordered_nav):
                older_circular = ordered_nav[idx + 1]
            page_for_item = (idx // CIRCULARS_PER_PAGE) + 1
            return_page = page_for_item if page_for_item > 1 else None
            break

    return render_template(
        "member/message.html",
        circular=msg.circular,
        rendered_html=rendered_html,
        has_h1=has_h1,
        attachments=attachments,
        newer_circular=newer_circular,
        older_circular=older_circular,
        return_page=return_page,
    )


@bp.route("/message/<name>/<path:filename>")
@login_required
def message_attachment(name: str, filename: str) -> Response:
    member = get_current_member()
    assert member is not None
    session = get_db()
    msg = _get_and_mark_member_message(session, member.id, name)

    att = session.scalar(
        select(Attachment).where(
            Attachment.circular_id == msg.circular_id,
            Attachment.name == filename,
        )
    )
    if att is None:
        abort(404)

    return send_file(
        io.BytesIO(att.data),
        mimetype=att.mimetype,
        as_attachment=True,
        download_name=att.name,
    )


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
