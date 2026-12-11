from __future__ import annotations

from functools import wraps
import hashlib
import hmac
import os
from typing import Callable
from urllib.parse import urlencode, unquote

from flask import Response, abort, current_app, g, redirect, request
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from .db import get_db
from .models import Member
from .password import hash_password_scrypt, verify_password


def _cookie_secret() -> str:
    return str(
        current_app.config.get("SOC_SECRET") or current_app.config["SECRET_KEY"]
    )


def build_soclogin_cookie(member_id: int) -> str:
    salt = os.urandom(16).hex()
    secret = _cookie_secret()
    digest = hashlib.md5(f"{secret}{salt}{member_id}".encode("utf-8")).hexdigest()
    return f"{digest} {salt} {member_id}"


def set_login_cookie(response: Response, member: Member) -> Response:
    cookie_name = current_app.config["SOC_COOKIE_NAME"]
    cookie_val = build_soclogin_cookie(member.id)
    response.set_cookie(
        cookie_name,
        cookie_val,
        max_age=86400,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=not current_app.config.get("DEV", True),
    )
    return response


def clear_current_member() -> None:
    g.current_member_loaded = True
    g.current_member = None


def clear_login_cookie(response: Response) -> Response:
    clear_current_member()
    response.delete_cookie(current_app.config["SOC_COOKIE_NAME"], path="/")
    return response


def parse_soclogin_cookie(raw_cookie: str | None) -> int | None:
    if not raw_cookie:
        return None
    cleaned = unquote(raw_cookie).strip().strip('"')
    parts = cleaned.split()
    if len(parts) != 3:
        return None
    digest, salt, raw_id = parts
    try:
        member_id = int(raw_id)
    except ValueError:
        return None
    expected = hashlib.md5(
        f"{_cookie_secret()}{salt}{member_id}".encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(digest, expected):
        return None
    return member_id


def is_member_login_allowed(member: Member | None) -> bool:
    if member is None or not member.is_active:
        return False
    if current_app.config.get("ADMIN_ONLY_LOGIN", True) and not member.is_admin:
        return False
    return True


def get_current_member() -> Member | None:
    if "current_member_loaded" in g:
        return g.current_member

    g.current_member_loaded = True
    g.current_member = None

    cookie_name = current_app.config["SOC_COOKIE_NAME"]
    member_id = parse_soclogin_cookie(request.cookies.get(cookie_name))
    if member_id is None:
        return None

    session = get_db()
    member = session.scalar(
        select(Member)
        .options(selectinload(Member.tags))
        .where(Member.id == member_id)
    )
    if not is_member_login_allowed(member):
        return None

    g.current_member = member
    return member


def authenticate_member(login_name: str, raw_password: str) -> Member | None:
    session = get_db()
    member = session.scalar(
        select(Member)
        .options(selectinload(Member.tags))
        .where(Member.login == login_name)
    )
    if not is_member_login_allowed(member):
        return None
    assert member is not None

    valid, needs_upgrade = verify_password(raw_password, member.salt, member.passwd)
    if not valid:
        return None

    if needs_upgrade and current_app.config.get("UPGRADE_LEGACY_PASSWORDS", False):
        member.salt, member.passwd = hash_password_scrypt(raw_password)
        session.commit()

    return member


def login_required(view: Callable) -> Callable:
    @wraps(view)
    def wrapped(*args, **kwargs):
        member = get_current_member()
        if member is None:
            query = urlencode({"next": request.path})
            return redirect(f"/login.html?{query}")
        return view(*args, **kwargs)

    return wrapped


def admin_required(view: Callable) -> Callable:
    @wraps(view)
    def wrapped(*args, **kwargs):
        member = get_current_member()
        if member is None:
            query = urlencode({"next": request.path})
            return redirect(f"/login.html?{query}")
        if not member.is_admin:
            abort(403)
        return view(*args, **kwargs)

    return wrapped
