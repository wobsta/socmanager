from __future__ import annotations

import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from socmanager.models import Attachment, Change, Circular, Instance, Member, Message
from socmanager.password import verify_password

from .conftest import set_auth_cookie


def test_member_overview_redirects_and_visible_tags(make_app, soc_world: dict):
    app = make_app(ADMIN_ONLY_LOGIN=False)
    c = app.test_client()
    set_auth_cookie(app, c, soc_world["admin"])

    assert c.get("/member/").headers["Location"].endswith("/member/data.html")
    assert c.get("/member/index.html").headers["Location"].endswith("/member/data.html")

    data_html = c.get("/member/data.html").get_data(as_text=True)
    assert "Persönliche Daten" in data_html
    assert "Login und Passwort" in data_html
    assert "Tenor" in data_html
    assert "Verein" in data_html
    # Hidden system tag 'admin' must not appear in the visible tag summary or /member/tags.html
    tags_html = c.get("/member/tags.html").get_data(as_text=True)
    assert "Meine Tags" in tags_html
    assert "Tenor" in tags_html
    assert "Administrator" not in tags_html

    # Clara has email_private=True and birthday_private=True -> privacy hints shown
    set_auth_cookie(app, c, soc_world["member"])
    clara_html = c.get("/member/data.html").get_data(as_text=True)
    assert "(E-Mail auf der Chorliste versteckt)" in clara_html
    assert "(auf der Chorliste versteckt)" in clara_html
    assert c.get("/member/privacy.html").status_code == 200


def test_member_data_edit_validation_stripping_and_audit_log(
    make_app, db_session: Session, soc_world: dict
):
    app = make_app(ADMIN_ONLY_LOGIN=False)
    c = app.test_client()
    admin_m: Member = soc_world["admin"]
    set_auth_cookie(app, c, admin_m)

    # Admin starts without coordinates and without c/o -> red missing-coords button & hidden #co-row
    form_html = c.get("/member/data_edit.html").get_data(as_text=True)
    assert "Positionsdaten fehlen" in form_html
    assert 'id="co-row" class="col-12 d-none"' in form_html
    assert form_html.count("form-check form-switch soc-privacy-switch") == 2
    assert form_html.count('role="switch"') == 2

    # Invalid coordinates & implausible birthday rejected without writing to DB
    r_bad = c.post(
        "/member/data_edit.html",
        data={
            "title": "Dr.",
            "street": "Maximilianstraße 3",
            "zip": "86150",
            "city": "Augsburg",
            "lateral": "99.123456",
            "longitudinal": "10.898500",
            "birthday": "2023-01-01",
            "email": "not-an-email",
        },
    )
    assert r_bad.status_code == 200
    bad_html = r_bad.get_data(as_text=True)
    assert "außerhalb des gültigen Bereichs" in bad_html
    assert "gültiges Geburtsdatum" in bad_html
    assert "Formatfehler in E-Mail-Adresse" in bad_html
    assert db_session.scalars(select(Change)).all() == []

    # Valid update strips whitespace, normalizes multi-email, ignores tampered firstname/lastname, writes Change
    r_save = c.post(
        "/member/data_edit.html",
        data={
            "title": "  Prof. Dr.  ",
            "firstname": "HACKED",
            "lastname": "NAME",
            "co": "  c/o Musikverein  ",
            "street": "  Ulrichsplatz 4  ",
            "zip": " 86150 ",
            "city": " Augsburg ",
            "lateral": "48.361234",
            "longitudinal": "10.900123",
            "phone": "  0821/111, 0170/222  ",
            "email": "  stefan1@example.invalid ,  stefan2@example.invalid  ",
            "email_private": "y",
            "birthday": "1975-05-14",
            "birthday_private": "y",
            "note": "  Probennotiz  ",
        },
    )
    assert r_save.status_code == 302
    db_session.refresh(admin_m)
    assert admin_m.firstname == "Stefan"
    assert admin_m.lastname == "Testadmin"
    assert admin_m.title == "Prof. Dr."
    assert admin_m.co == "c/o Musikverein"
    assert admin_m.street == "Ulrichsplatz 4"
    assert admin_m.lateral == Decimal("48.361234")
    assert admin_m.longitudinal == Decimal("10.900123")
    assert admin_m.email == "stefan1@example.invalid, stefan2@example.invalid"
    assert admin_m.email_private is True
    assert admin_m.birthday_private is True
    assert admin_m.note == "Probennotiz"

    changes = db_session.scalars(
        select(Change).where(Change.member_id == admin_m.id)
    ).all()
    assert len(changes) == 1
    assert changes[0].editor_id == admin_m.id
    assert changes[0].note == "Änderung von Mitgliederdaten"
    assert "\n\nwurde geändert in\n\n" in (changes[0].text or "")

    # Re-opening data_edit now shows expanded #co-row and saved coordinates badge
    updated_form_html = c.get("/member/data_edit.html").get_data(as_text=True)
    assert 'id="co-row" class="col-12"' in updated_form_html

    # Submitting identical data does NOT create a second Change row
    r_noop = c.post(
        "/member/data_edit.html",
        data={
            "title": "Prof. Dr.",
            "co": "c/o Musikverein",
            "street": "Ulrichsplatz 4",
            "zip": "86150",
            "city": "Augsburg",
            "lateral": "48.361234",
            "longitudinal": "10.900123",
            "phone": "0821/111, 0170/222",
            "email": "stefan1@example.invalid, stefan2@example.invalid",
            "email_private": "y",
            "birthday": "1975-05-14",
            "birthday_private": "y",
            "note": "Probennotiz",
        },
    )
    assert r_noop.status_code == 302
    assert (
        len(
            db_session.scalars(
                select(Change).where(Change.member_id == admin_m.id)
            ).all()
        )
        == 1
    )


def test_member_access_password_setup_and_change_flows(
    make_app, db_session: Session, soc_world: dict
):
    nopw: Member = soc_world["nopw"]
    clara: Member = soc_world["member"]

    # 1. Member WITHOUT existing password (UPGRADE_LEGACY_PASSWORDS=False -> stores MD5)
    app_legacy = make_app(ADMIN_ONLY_LOGIN=False, UPGRADE_LEGACY_PASSWORDS=False)
    c1 = app_legacy.test_client()
    set_auth_cookie(app_legacy, c1, nopw)

    get_html = c1.get("/member/access.html").get_data(as_text=True)
    assert "noch kein Passwort gesetzt" in get_html

    # Entering non-empty old_passwd when none exists is rejected
    r_nonempty_old = c1.post(
        "/member/access.html",
        data={
            "login": "miriam",
            "old_passwd": "something",
            "new_passwd": "neu123",
            "new_passwd2": "neu123",
        },
    )
    assert r_nonempty_old.status_code == 200
    assert "bitte dieses Feld leer lassen" in r_nonempty_old.get_data(as_text=True)

    # Taken username ('clara') is rejected
    r_taken = c1.post(
        "/member/access.html",
        data={
            "login": "clara",
            "old_passwd": "",
            "new_passwd": "neu123",
            "new_passwd2": "neu123",
        },
    )
    assert r_taken.status_code == 200
    assert "bereits von einem anderen Chormitglied verwendet" in r_taken.get_data(
        as_text=True
    )

    # Valid initial setup stores legacy MD5 (parallel web.py safety) + writes Change
    r_init_ok = c1.post(
        "/member/access.html",
        data={
            "login": "  miriam  ",
            "old_passwd": "",
            "new_passwd": "  meinNeuesPW  ",
            "new_passwd2": "  meinNeuesPW  ",
        },
    )
    assert r_init_ok.status_code == 302
    db_session.refresh(nopw)
    assert nopw.login == "miriam"
    assert nopw.passwd is not None and not nopw.passwd.startswith("scrypt$")
    assert verify_password("meinNeuesPW", nopw.salt, nopw.passwd) == (True, True)
    access_changes = db_session.scalars(
        select(Change).where(Change.member_id == nopw.id)
    ).all()
    assert len(access_changes) == 1
    assert access_changes[0].note == "Änderung von Zugangsdaten"

    # 2. Member WITH existing password (UPGRADE_LEGACY_PASSWORDS=True -> stores scrypt)
    app_modern = make_app(ADMIN_ONLY_LOGIN=False, UPGRADE_LEGACY_PASSWORDS=True)
    c2 = app_modern.test_client()
    set_auth_cookie(app_modern, c2, clara)

    assert "bereits ein Passwort gesetzt" in c2.get("/member/access.html").get_data(
        as_text=True
    )

    # Wrong old_passwd rejected
    r_wrong_old = c2.post(
        "/member/access.html",
        data={
            "login": "clara",
            "old_passwd": "falsch",
            "new_passwd": "modernPW!",
            "new_passwd2": "modernPW!",
        },
    )
    assert r_wrong_old.status_code == 200
    assert "stimmt nicht" in r_wrong_old.get_data(as_text=True)

    # Correct old_passwd updates to scrypt while keeping own login 'clara'
    r_chg_ok = c2.post(
        "/member/access.html",
        data={
            "login": "clara",
            "old_passwd": "memberpass",
            "new_passwd": "modernPW!",
            "new_passwd2": "modernPW!",
        },
    )
    assert r_chg_ok.status_code == 302
    db_session.refresh(clara)
    assert clara.passwd is not None and clara.passwd.startswith("scrypt$")
    assert verify_password("modernPW!", clara.salt, clara.passwd) == (True, False)


def test_member_circulars_pagination_personalization_neighbors_and_attachments(
    make_app, db_session: Session, soc_world: dict
):
    app = make_app(ADMIN_ONLY_LOGIN=False)
    c = app.test_client()
    inst: Instance = soc_world["instance"]
    clara: Member = soc_world["member"]
    admin_m: Member = soc_world["admin"]

    # Create 25 circulars addressed to Clara (so page 1 = 20, page 2 = 5) + 1 unaddressed circular
    circulars: list[Circular] = []
    base_dt = datetime.datetime(2025, 1, 1, 12, 0)
    for idx in range(1, 26):
        has_own_h1 = idx % 2 == 1
        body_prefix = f"<h1>Brief {idx:02d}</h1>" if has_own_h1 else ""
        # Include literal 100% on circular 25 to test safe fallback when unescaped % appears
        pct_note = " (100% Chorfreude)" if idx == 25 else ""
        circ = Circular(
            name=f"brief-{idx:02d}",
            title=f"Chorbrief Nr. {idx:02d}",
            html=f"{body_prefix}<p>%(salutation)s, willkommen zu Nr. {idx:02d}{pct_note}!</p>",
            email="%(salutation)s",
            created=base_dt + datetime.timedelta(days=idx),
            instance_id=inst.id,
            instance_order="",
        )
        inst.append_circular(circ)
        circulars.append(circ)

    unaddressed = Circular(
        name="nur-fuer-admin",
        title="Geheimer Adminbrief",
        html="<p>Nur Admin</p>",
        email="Nur Admin",
        created=base_dt + datetime.timedelta(days=40),
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_circular(unaddressed)
    db_session.flush()

    # Attach 2 files to newest circular (brief-25)
    att_pdf = Attachment(
        name="probenplan.pdf",
        mimetype="application/pdf",
        data=b"%PDF-1.4\nSample\n%%EOF\n",
        circular_id=circulars[-1].id,
        circular_order="",
    )
    circulars[-1].append_attachment(att_pdf)
    att_ics = Attachment(
        name="termine.ics",
        mimetype="text/calendar",
        data=b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
        circular_id=circulars[-1].id,
        circular_order="",
    )
    circulars[-1].append_attachment(att_ics)

    for idx, circ in enumerate(circulars, start=1):
        # Mark circular 24 as 'phone' to ensure member UI never leaks 'telefonisch' AND never overwrites it!
        access_by = "phone" if idx == 24 else ("snailmail" if idx == 23 else None)
        db_session.add(
            Message(
                member_id=clara.id,
                circular_id=circ.id,
                access_by=access_by,
                access_when=base_dt if access_by else None,
            )
        )
    db_session.add(Message(member_id=admin_m.id, circular_id=unaddressed.id))
    db_session.commit()

    set_auth_cookie(app, c, clara)

    # 1. Page 1: reverse chronological (brief-25 first, brief-06 20th), zero channel leak
    p1_html = c.get("/member/circulars.html").get_data(as_text=True)
    assert "Einträge 1–20 von 25" in p1_html
    assert p1_html.index("Chorbrief Nr. 25") < p1_html.index("Chorbrief Nr. 24")
    assert "Chorbrief Nr. 06" in p1_html
    assert "Chorbrief Nr. 05" not in p1_html
    assert "2 Anhänge" in p1_html
    assert 'title="gelesen"' in p1_html
    for leaked in ("telefonisch", "phone", "snailmail", "Brief ("):
        assert leaked not in p1_html

    # 2. Page 2 & clamping
    p2_html = c.get("/member/circulars.html?page=2").get_data(as_text=True)
    assert "Einträge 21–25 von 25" in p2_html
    assert "Chorbrief Nr. 05" in p2_html
    assert "Chorbrief Nr. 01" in p2_html
    assert "Einträge 21–25 von 25" in c.get("/member/circulars.html?page=999").get_data(
        as_text=True
    )

    # 3. Opening brief-25 substitutes %(salutation)s + handles literal 100%, marks online, single <h1>
    r_b25 = c.get("/member/message/brief-25/show.html")
    assert r_b25.status_code == 200
    b25_html = r_b25.get_data(as_text=True)
    assert "Liebe Clara, willkommen zu Nr. 25 (100% Chorfreude)!" in b25_html
    assert b25_html.count("<h1") == 1
    assert "Nächstjüngerer Chorbrief" not in b25_html
    assert "Nächstälterer Chorbrief →" in b25_html
    assert "/member/message/brief-24/show.html" in b25_html

    msg25 = db_session.scalar(
        select(Message).where(
            Message.member_id == clara.id, Message.circular_id == circulars[-1].id
        )
    )
    assert msg25 is not None and msg25.access_by == "online"

    # 4. Opening brief-24 (already marked 'phone', no own <h1>) adds <h1> and preserves access_by == 'phone'
    r_b24 = c.get("/member/message/brief-24/show.html")
    assert r_b24.status_code == 200
    b24_html = r_b24.get_data(as_text=True)
    assert b24_html.count("<h1") == 1
    assert "← Nächstjüngerer Chorbrief" in b24_html
    assert "Nächstälterer Chorbrief →" in b24_html
    msg24 = db_session.scalar(
        select(Message).where(
            Message.member_id == clara.id, Message.circular_id == circulars[23].id
        )
    )
    assert msg24 is not None and msg24.access_by == "phone"

    # 5. Opening brief-03 (on page 2, accessed by numeric Circular.id!) sets return_page=2 automatically
    r_b03 = c.get(f"/member/message/{circulars[2].id}/show.html")
    assert r_b03.status_code == 200
    assert 'href="/member/circulars.html?page=2"' in r_b03.get_data(as_text=True)

    # 6. Downloading attachment directly on unread brief marks message read & streams exact bytes
    r_att = c.get("/member/message/brief-25/probenplan.pdf")
    assert r_att.status_code == 200
    assert r_att.mimetype == "application/pdf"
    assert r_att.get_data() == b"%PDF-1.4\nSample\n%%EOF\n"
    r_att.close()

    # 7. Unaddressed circular & attachment return 404
    assert c.get("/member/message/nur-fuer-admin/show.html").status_code == 404
    assert c.get("/member/message/brief-25/unbekannt.pdf").status_code == 404
