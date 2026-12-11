from __future__ import annotations

import datetime

from flask import Blueprint, abort, redirect, render_template
from sqlalchemy import desc, select
from sqlalchemy.orm import selectinload

from ..auth import get_current_member, login_required
from ..db import get_db
from ..models import Circular, Message

bp = Blueprint("member", __name__, url_prefix="/member")


@bp.route("/")
@bp.route("/index.html")
@login_required
def index() -> str:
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
    visible_tags = [t for t in member.tags if t.visible]
    return render_template(
        "member/index.html",
        unread_circulars=unread_circulars,
        read_circulars=read_circulars,
        visible_tags=visible_tags,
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


@bp.route("/circulars.html")
@login_required
def circulars() -> str:
    return redirect("/member/index.html#chorbriefe")


@bp.route("/data.html")
@login_required
def data_placeholder() -> str:
    return render_template(
        "member/placeholder.html",
        page_title="Meine Daten & Zugang",
        heading="Meine Mitglieds- und Zugangsdaten",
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
