from __future__ import annotations

import datetime
import hashlib
import re

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from socmanager.auth import build_soclogin_cookie, parse_soclogin_cookie
from socmanager.models import Entrance, Link, Member, Newsletter
from socmanager.views.public import is_safe_next_url

from .conftest import set_auth_cookie


def _extract_csrf_token(html: str) -> str:
    m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html)
    assert m is not None, "CSRF token input not found in form HTML"
    return m.group(1)


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/index.html",
        "/news.html",
        "/project.html",
        "/tickets.html",
        "/choir.html",
        "/head.html",
        "/press.html",
        "/contact.html",
        "/privacy.html",
        "/login.html",
    ],
)
def test_public_pages_render_cleanly(client, soc_world, path: str):
    resp = client.get(path)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Schwäbischer Oratorienchor" in html
    # Obfuscated contact_email helper prevents raw mailto address scraping
    assert "mailto:info@schwaebischer-oratorienchor.de" not in html


def test_public_fragment_identifiers_match_target_anchors(client):
    """Every #anchor link from index.html and news.html to project.html or press.html must exist."""
    index_html = client.get("/index.html").get_data(as_text=True)
    news_html = client.get("/news.html").get_data(as_text=True)
    project_html = client.get("/project.html").get_data(as_text=True)
    press_html = client.get("/press.html").get_data(as_text=True)

    project_ids = set(re.findall(r'\bid="([^"]+)"', project_html))
    press_ids = set(re.findall(r'\bid="([^"]+)"', press_html))
    assert len(project_ids) >= 35
    assert len(press_ids) >= 15

    combined_news = index_html + "\n" + news_html
    proj_refs = set(re.findall(r'href="/project\.html#([^"]+)"', combined_news))
    press_refs = set(re.findall(r'href="/press\.html#([^"]+)"', combined_news))
    assert proj_refs, "Expected fragment links to /project.html#<Tag> in news.html"

    missing_proj = proj_refs - project_ids
    missing_press = press_refs - press_ids
    assert missing_proj == set(), f"Missing project.html anchors: {missing_proj}"
    assert missing_press == set(), f"Missing press.html anchors: {missing_press}"


def test_ticket_sale_open_badge_and_temporarily_closed_page(make_app, soc_world):
    open_client = make_app(TICKET_SALE_OPEN=True).test_client()
    html_open = open_client.get("/index.html").get_data(as_text=True)
    assert "jetzt kaufen" in html_open

    closed_menu_html = make_app(TICKET_SALE_OPEN=False).test_client().get("/index.html").get_data(as_text=True)
    assert "jetzt kaufen" not in closed_menu_html

    temp_closed_client = make_app(SALE_TEMPORARILY_CLOSED=True).test_client()
    r_closed = temp_closed_client.get("/tickets.html")
    assert r_closed.status_code == 200
    assert "newsletter" not in r_closed.get_data(as_text=True).lower() or "geschlossen" in r_closed.get_data(as_text=True).lower()


def test_press_and_member_slash_redirects(client):
    assert client.get("/press").headers["Location"].endswith("/press.html")
    assert client.get("/press/").headers["Location"].endswith("/press.html")
    assert client.get("/press/index.html").headers["Location"].endswith("/press.html")
    assert client.get("/member").headers["Location"].endswith("/member/")

    r_art = client.get("/press/kritik.html")
    assert r_art.status_code == 302
    assert r_art.headers["Location"].endswith(
        "/login.html?next=%2Fmember%2Fwiki%2Fpress%2Fkritik"
    )

    # Following redirect shows press-specific hint on login page
    r_login = client.get(r_art.headers["Location"])
    assert r_login.status_code == 200
    assert "Presse" in r_login.get_data(as_text=True)

    # Invalid slugs return 404
    assert client.get("/press/BadSlug.html").status_code == 404
    assert client.get("/press/slug-123.html").status_code == 404


def test_newsletter_subscribe_unsubscribe_and_csrf(make_app, db_session: Session, soc_world):
    csrf_app = make_app(WTF_CSRF_ENABLED=True)
    c = csrf_app.test_client()

    # POST without CSRF token rejected with 400
    r_no_csrf = c.post(
        "/newsletter.html",
        data={"gender": "female", "name": "Muster", "email": "test@example.invalid"},
    )
    assert r_no_csrf.status_code == 400

    # Fetch CSRF token and subscribe (with leading/trailing mobile spaces)
    token = _extract_csrf_token(c.get("/newsletter.html").get_data(as_text=True))
    r_ok = c.post(
        "/newsletter.html",
        data={
            "csrf_token": token,
            "gender": "female",
            "name": "  Anna Muster  ",
            "email": "  anna@example.invalid  ",
        },
    )
    assert r_ok.status_code == 200
    rows = db_session.scalars(
        select(Newsletter).where(Newsletter.email == "anna@example.invalid")
    ).all()
    assert len(rows) == 1
    assert rows[0].name == "Anna Muster"

    # Re-subscribing same email replaces cleanly without creating duplicate rows
    token2 = _extract_csrf_token(c.get("/newsletter.html").get_data(as_text=True))
    c.post(
        "/newsletter.html",
        data={
            "csrf_token": token2,
            "gender": "female",
            "name": "Anna Neu",
            "email": "anna@example.invalid",
        },
    )
    rows_after = db_session.scalars(
        select(Newsletter).where(Newsletter.email == "anna@example.invalid")
    ).all()
    assert len(rows_after) == 1
    assert rows_after[0].name == "Anna Neu"

    # Unsubscribe confirmation GET + POST
    r_rem_get = c.get("/newsletter.html?remove=anna@example.invalid")
    assert r_rem_get.status_code == 200
    rem_token = _extract_csrf_token(r_rem_get.get_data(as_text=True))
    r_rem_post = c.post(
        "/newsletter.html",
        data={"csrf_token": rem_token, "remove": "anna@example.invalid"},
    )
    assert r_rem_post.status_code == 200
    assert (
        db_session.scalar(
            select(Newsletter).where(Newsletter.email == "anna@example.invalid")
        )
        is None
    )


def test_moinmoin_soclogin_cookie_contract_and_safe_next_url(make_app):
    app = make_app(SOC_SECRET="moin-shared-secret")
    with app.app_context():
        cookie = build_soclogin_cookie(42)
        parts = cookie.split(" ")
        assert len(parts) == 3
        digest, salt, raw_id = parts
        assert raw_id == "42"
        expected_md5 = hashlib.md5(
            f"moin-shared-secret{salt}42".encode("utf-8")
        ).hexdigest()
        assert digest == expected_md5

        assert parse_soclogin_cookie(cookie) == 42
        assert parse_soclogin_cookie(f'"{cookie}"') == 42
        assert parse_soclogin_cookie(f"{digest} {salt} 43") is None
        assert parse_soclogin_cookie(f"{'0' * 32} {salt} 42") is None
        assert parse_soclogin_cookie("malformed") is None
        assert parse_soclogin_cookie(None) is None

    assert is_safe_next_url("/member/wiki/press/gerontius") is True
    assert is_safe_next_url("/member/circulars.html?page=2") is True
    assert is_safe_next_url("https://evil.example/phish") is False
    assert is_safe_next_url("//evil.example/phish") is False
    assert is_safe_next_url("/\\evil.example") is False
    assert is_safe_next_url("") is False


def test_admin_only_login_gate_blocks_non_admins_everywhere(
    make_app, db_session: Session, soc_world: dict
):
    app = make_app(ADMIN_ONLY_LOGIN=True)
    client = app.test_client()
    inst = soc_world["instance"]
    admin_m: Member = soc_world["admin"]
    clara: Member = soc_world["member"]

    # Create valid magic links for both admin and clara
    ent = Entrance(
        url="/member/circulars.html",
        expire=datetime.date.today() + datetime.timedelta(days=7),
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_entrance(ent)
    db_session.flush()
    db_session.add(Link(uuid="uuid-admin", member_id=admin_m.id, entrance_id=ent.id))
    db_session.add(Link(uuid="uuid-clara", member_id=clara.id, entrance_id=ent.id))
    db_session.commit()

    # 1. Non-admin password login rejected
    r_clara = client.post(
        "/login.html", data={"login": "clara", "passwd": "memberpass"}
    )
    assert r_clara.status_code == 200  # stays on login form with failure alert
    assert "/member/data.html" not in r_clara.headers.get("Location", "")

    # 2. Non-admin magic link rejected
    r_link_clara = client.get("/link.html?uuid=uuid-clara")
    assert r_link_clara.status_code == 200
    assert "Set-Cookie" not in r_link_clara.headers

    # 3. Even a pre-signed soclogin cookie for non-admin is rejected
    set_auth_cookie(app, client, clara)
    r_protected = client.get("/member/data.html")
    assert r_protected.status_code == 302
    assert "/login.html" in r_protected.headers["Location"]
    client.delete_cookie("soclogin", domain="localhost")

    # 4. Admin login & magic link both succeed
    r_link_admin = client.get("/link.html?uuid=uuid-admin")
    assert r_link_admin.status_code == 302
    assert r_link_admin.headers["Location"].endswith("/member/circulars.html")
    assert client.get("/member/data.html").status_code == 200


def test_stage4_member_login_password_upgrade_gate_and_inactive_block(
    make_app, db_session: Session, soc_world: dict
):
    clara: Member = soc_world["member"]
    inactive_m: Member = soc_world["inactive"]
    inst = soc_world["instance"]
    original_md5 = clara.passwd
    assert original_md5 and not original_md5.startswith("scrypt$")

    # Expired vs active magic links
    ent_expired = Entrance(
        url="/member/data.html",
        expire=datetime.date.today() - datetime.timedelta(days=1),
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_entrance(ent_expired)
    ent_valid = Entrance(
        url="/member/tags.html",
        expire=datetime.date.today() + datetime.timedelta(days=5),
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_entrance(ent_valid)
    db_session.flush()
    db_session.add(Link(uuid="expired-clara", member_id=clara.id, entrance_id=ent_expired.id))
    db_session.add(Link(uuid="valid-inactive", member_id=inactive_m.id, entrance_id=ent_valid.id))
    db_session.commit()

    # A) ADMIN_ONLY_LOGIN=False, UPGRADE_LEGACY_PASSWORDS=False -> MD5 kept intact!
    app_no_upg = make_app(ADMIN_ONLY_LOGIN=False, UPGRADE_LEGACY_PASSWORDS=False)
    c1 = app_no_upg.test_client()

    # Expired link rejected
    assert c1.get("/link.html?uuid=expired-clara").status_code == 200

    # Inactive member rejected via password, magic link, AND pre-signed cookie
    assert (
        c1.post("/login.html", data={"login": "ehemalig", "passwd": "oldpass"}).status_code
        == 200
    )
    assert c1.get("/link.html?uuid=valid-inactive").status_code == 200
    set_auth_cookie(app_no_upg, c1, inactive_m)
    assert c1.get("/member/data.html").status_code == 302
    c1.delete_cookie("soclogin", domain="localhost")

    # Clara logs in with accidental mobile whitespace; next URL honored; MD5 preserved
    r_login = c1.post(
        "/login.html",
        data={
            "login": "  clara  ",
            "passwd": "  memberpass  ",
            "next": "/member/tags.html",
        },
    )
    assert r_login.status_code == 302
    assert r_login.headers["Location"].endswith("/member/tags.html")
    db_session.refresh(clara)
    assert clara.passwd == original_md5

    # Clara can access /member/... but receives 403 on /member/admin/...
    assert c1.get("/member/data.html").status_code == 200
    assert c1.get("/member/admin/recordings.html").status_code == 403

    # B) UPGRADE_LEGACY_PASSWORDS=True -> login transparently upgrades MD5 to scrypt!
    app_upg = make_app(ADMIN_ONLY_LOGIN=False, UPGRADE_LEGACY_PASSWORDS=True)
    c2 = app_upg.test_client()
    r_upg = c2.post("/login.html", data={"login": "clara", "passwd": "memberpass"})
    assert r_upg.status_code == 302
    db_session.refresh(clara)
    assert clara.passwd is not None and clara.passwd.startswith("scrypt$")


def test_navigation_bars_and_immediate_logout_menu_clearing(make_app, soc_world: dict):
    app = make_app(ADMIN_ONLY_LOGIN=False)
    c = app.test_client()

    # 1. Logged out: 1 grey hamburger, no member/admin bars
    anon_html = c.get("/index.html").get_data(as_text=True)
    assert "soc-nav-btn-grey" in anon_html
    assert "soc-nav-btn-blue" not in anon_html
    assert "soc-nav-btn-red" not in anon_html
    assert 'id="socMemberNav"' not in anon_html

    # 2. Regular member (no Verein, no admin): 2 hamburgers, no Verein link, no Verwaltung
    set_auth_cookie(app, c, soc_world["member"])
    mem_html = c.get("/member/data.html").get_data(as_text=True)
    assert "Clara Sängerin" in mem_html
    assert "soc-nav-btn-blue" in mem_html
    assert "soc-nav-btn-red" not in mem_html
    assert 'href="/member/verein/"' not in mem_html
    assert 'href="/member/admin/members.html"' not in mem_html

    # 3. Verein member: sees Verein link, still no Verwaltung
    set_auth_cookie(app, c, soc_world["verein"])
    ver_html = c.get("/member/data.html").get_data(as_text=True)
    assert 'href="/member/verein/"' in ver_html
    assert 'href="/member/admin/members.html"' not in ver_html

    # 4. Admin: 3 hamburgers, red Verwaltung link; admin route swaps active desktop bar
    set_auth_cookie(app, c, soc_world["admin"])
    adm_member_page = c.get("/member/data.html").get_data(as_text=True)
    assert "soc-nav-btn-red" in adm_member_page
    assert 'href="/member/admin/members.html"' in adm_member_page
    assert 'id="socAdminNav"\n           class="collapse soc-subbar soc-admin-bar soc-inactive-desktop"' in adm_member_page

    adm_admin_page = c.get("/member/admin/recordings.html").get_data(as_text=True)
    assert 'id="socMemberNav"\n           class="collapse soc-subbar soc-member-bar soc-inactive-desktop"' in adm_admin_page

    # 5. POST /logout.html clears request-scoped member BEFORE rendering logout template
    r_logout = c.post("/logout.html", data={"logout": "Ausloggen"})
    assert r_logout.status_code == 200
    logout_html = r_logout.get_data(as_text=True)
    assert "Stefan Testadmin" not in logout_html
    assert 'id="socMemberNav"' not in logout_html
    assert 'id="socAdminNav"' not in logout_html


def test_four_mode_view_switcher_and_nobanner_navbar_slot(make_app, soc_world: dict):
    app = make_app(ADMIN_ONLY_LOGIN=False)
    c = app.test_client()

    html = c.get("/index.html").get_data(as_text=True)
    assert 'sessionStorage.getItem("soc_fullscreen")' in html
    assert 'sessionStorage.getItem("soc_nobanner")' in html
    assert "soc-view-switcher-banner" in html
    assert "soc-view-switcher-nav" in html
    assert "soc-nav-view-slot ms-auto ms-lg-0 order-lg-last" in html
    for mode in ("full-banner", "framed-banner", "full-nobanner", "framed-nobanner"):
        assert f'data-view-mode="{mode}"' in html
        assert f'class="icon-{mode}"' in html

