from __future__ import annotations

import datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from socmanager.models import Recording, RecordingFile, Tag
from tests.conftest import set_auth_cookie
from tests.test_recordings_helper import create_sample_recording_tree


def test_admin_tags_requires_admin(make_app, soc_world):
    app = make_app(ADMIN_ONLY_LOGIN=False)
    client = app.test_client()
    set_auth_cookie(app, client, soc_world["member"])

    resp = client.get("/member/admin/tags.html")
    assert resp.status_code == 403


def test_admin_tags_list_displays_recording_status_badges(
    make_app, db_session: Session, soc_world, tmp_path: Path
):
    rec_root = tmp_path / "cds"
    app = make_app(RECORDING_PATH=rec_root)
    client = app.test_client()
    set_auth_cookie(app, client, soc_world["admin"])

    tags = soc_world["tags"]
    # Gerontius: ungescannt (0 RecordingFile rows)
    # brahmsschubert: 2 healthy files
    # nachtliedperi: 1 healthy, 1 broken checksum
    now = datetime.datetime(2026, 11, 20, 21, 0, 0)
    db_session.add_all(
        [
            RecordingFile(
                tag_id=tags["brahmsschubert"].id,
                filename="01_intro.flac",
                timestamp=now,
                duration=42,
                size=1024,
                sha256="a" * 64,
                checksum_ok=True,
            ),
            RecordingFile(
                tag_id=tags["brahmsschubert"].id,
                filename="brahmsschubert_flac.zip",
                timestamp=now,
                duration=42,
                size=2048,
                sha256="b" * 64,
                checksum_ok=True,
            ),
            RecordingFile(
                tag_id=tags["nachtliedperi"].id,
                filename="01_peri.flac",
                timestamp=now,
                duration=60,
                size=4096,
                sha256="c" * 64,
                checksum_ok=False,
            ),
        ]
    )
    db_session.commit()

    resp = client.get("/member/admin/tags.html")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert "Tags &amp; Projekte" in html
    assert "System" in html
    assert "ungescannt" in html
    assert "2&nbsp;Dateien ✓" in html
    assert "1 Prüfsumme fehlerhaft!" in html
    # Gerontius (unscanned) + nachtliedperi (1 bad checksum) => 2 pending
    assert "Fehlende / fehlerhafte Aufnahmen scannen (2)" in html


def test_admin_tag_create_validation_and_redirect_to_scan(
    make_app, db_session: Session, soc_world, tmp_path: Path
):
    rec_root = tmp_path / "cds"
    (rec_root / "flac" / "20270509_beethoven_missa").mkdir(parents=True)
    app = make_app(RECORDING_PATH=rec_root)
    client = app.test_client()
    set_auth_cookie(app, client, soc_world["admin"])

    # GET shows directory suggestions
    get_resp = client.get("/member/admin/tag/new.html")
    assert get_resp.status_code == 200
    assert "20270509_beethoven_missa" in get_resp.get_data(as_text=True)

    # Duplicate name rejected
    dup_resp = client.post(
        "/member/admin/tag/new.html",
        data={"name": "Sopran", "description": "Dopplung", "visible": "y"},
    )
    assert dup_resp.status_code == 200
    assert "existiert bereits" in dup_resp.get_data(as_text=True)

    # Invalid characters (whitespace) rejected
    bad_name_resp = client.post(
        "/member/admin/tag/new.html",
        data={"name": "missa solemnis", "description": "Mit Leerzeichen"},
    )
    assert bad_name_resp.status_code == 200
    assert "keine Leerzeichen" in bad_name_resp.get_data(as_text=True)

    # Path traversal in recording directory rejected
    bad_rec_resp = client.post(
        "/member/admin/tag/new.html",
        data={
            "name": "missasolemnis2",
            "description": "Beethoven Missa Solemnis",
            "recording": "../outside",
        },
    )
    assert bad_rec_resp.status_code == 200
    assert "Ungültiger Verzeichnisname" in bad_rec_resp.get_data(as_text=True)

    # Plain tag without recording -> redirects to tags.html
    plain_resp = client.post(
        "/member/admin/tag/new.html",
        data={
            "name": "noten2027",
            "description": "Notenbestellung Missa Solemnis",
            "visible": "y",
        },
    )
    assert plain_resp.status_code == 302
    assert plain_resp.headers["Location"].endswith("/member/admin/tags.html")
    created_plain = db_session.scalar(select(Tag).where(Tag.name == "noten2027"))
    assert created_plain is not None
    assert created_plain.recording is None

    # Project tag WITH recording -> redirects directly to streaming scan page
    rec_resp = client.post(
        "/member/admin/tag/new.html",
        data={
            "name": "missasolemnis2",
            "description": "L. v. Beethoven: Missa Solemnis (2027)",
            "visible": "y",
            "recording": "20270509_beethoven_missa",
        },
    )
    assert rec_resp.status_code == 302
    created_rec = db_session.scalar(
        select(Tag).where(Tag.name == "missasolemnis2")
    )
    assert created_rec is not None
    assert rec_resp.headers["Location"].endswith(
        f"/member/admin/tag/{created_rec.id}/scan.html"
    )


def test_admin_tag_edit_protects_system_tag_and_clears_removed_recording_files(
    make_app, db_session: Session, soc_world, tmp_path: Path
):
    app = make_app(RECORDING_PATH=tmp_path / "cds")
    client = app.test_client()
    set_auth_cookie(app, client, soc_world["admin"])

    admin_tag = soc_world["tags"]["admin"]
    # Attempt to rename system tag "admin" via POST tampering
    resp = client.post(
        f"/member/admin/tag/{admin_tag.id}/edit.html",
        data={
            "name": "superuser",
            "description": "System-Administrator",
        },
    )
    assert resp.status_code == 302
    db_session.refresh(admin_tag)
    assert admin_tag.name == "admin"
    assert admin_tag.description == "System-Administrator"

    # Clearing recording slug removes stale RecordingFile rows
    peri_tag = soc_world["tags"]["nachtliedperi"]
    db_session.add(
        RecordingFile(
            tag_id=peri_tag.id,
            filename="01_track.flac",
            timestamp=datetime.datetime(2026, 11, 20, 20, 0, 0),
            duration=30,
            size=500,
            sha256="f" * 64,
            checksum_ok=True,
        )
    )
    db_session.commit()

    clear_resp = client.post(
        f"/member/admin/tag/{peri_tag.id}/edit.html",
        data={
            "name": "nachtliedperi",
            "description": peri_tag.description,
            "visible": "y",
            "recording": "",
        },
    )
    assert clear_resp.status_code == 302
    remaining = db_session.scalar(
        select(func.count(RecordingFile.id)).where(
            RecordingFile.tag_id == peri_tag.id
        )
    )
    assert remaining == 0


def test_admin_streaming_recording_scan_single_and_bulk(
    make_app, db_session: Session, soc_world, tmp_path: Path
):
    rec_root = tmp_path / "cds"
    peri_tag = soc_world["tags"]["nachtliedperi"]
    brahms_tag = soc_world["tags"]["brahmsschubert"]

    create_sample_recording_tree(
        rec_root,
        peri_tag.recording,
        [("01_nachtlied", 44100, 1763668800), ("02_peri", 88200, 1763672400)],
    )
    create_sample_recording_tree(
        rec_root,
        brahms_tag.recording,
        [("01_schicksalslied", 44100, 1745694000)],
    )

    # Pre-seed a broken checksum row on peri_tag to ensure scan repairs checksum_ok
    db_session.add(
        RecordingFile(
            tag_id=peri_tag.id,
            filename="01_nachtlied.flac",
            timestamp=datetime.datetime(2026, 1, 1, 0, 0, 0),
            duration=1,
            size=1,
            sha256="0" * 64,
            checksum_ok=False,
        )
    )
    db_session.commit()

    app = make_app(RECORDING_PATH=rec_root)
    client = app.test_client()
    set_auth_cookie(app, client, soc_world["admin"])

    # Scan wrapper page renders progress_frame and auto-submit form
    page_resp = client.get(f"/member/admin/tag/{peri_tag.id}/scan.html")
    assert page_resp.status_code == 200
    assert 'id="progress_frame"' in page_resp.get_data(as_text=True)

    # Single-tag streaming scan
    stream_resp = client.post(
        f"/member/admin/tag/{peri_tag.id}/scan-recording.txt",
        data={},
    )
    assert stream_resp.status_code == 200
    assert stream_resp.headers.get("X-Accel-Buffering") == "no"
    log_text = stream_resp.get_data(as_text=True)
    assert "[nachtliedperi]" in log_text
    assert "Scan abgeschlossen." in log_text

    peri_files = db_session.scalars(
        select(RecordingFile).where(RecordingFile.tag_id == peri_tag.id)
    ).all()
    # 2 tracks * 3 formats (mp3, flac, wav) + 3 zips = 9 files, all checksum_ok
    assert len(peri_files) == 9
    assert all(rf.checksum_ok for rf in peri_files)

    # Bulk scan of remaining missing/broken tags picks up brahmsschubert (and skips missing Gerontius dir cleanly)
    bulk_resp = client.post(
        "/member/admin/tags/scan-recordings.txt",
        data={"scan_all": "0"},
    )
    assert bulk_resp.status_code == 200
    bulk_log = bulk_resp.get_data(as_text=True)
    assert "[brahmsschubert]" in bulk_log
    assert "[Gerontius] Übersprungen" in bulk_log
    assert "Gesamt-Scan abgeschlossen (1 Aufnahme(n) aktualisiert)." in bulk_log

    brahms_files = db_session.scalars(
        select(RecordingFile).where(RecordingFile.tag_id == brahms_tag.id)
    ).all()
    # 1 track * 3 formats + 3 zips = 6 files
    assert len(brahms_files) == 6
    assert all(rf.checksum_ok for rf in brahms_files)


def test_admin_tag_delete_blocks_system_and_linked_tags_and_deletes_unused(
    make_app, db_session: Session, soc_world
):
    app = make_app()
    client = app.test_client()
    set_auth_cookie(app, client, soc_world["admin"])

    # 1. System tag redirects immediately and cannot be deleted
    admin_tag = soc_world["tags"]["admin"]
    sys_resp = client.post(f"/member/admin/tag/{admin_tag.id}/delete.html")
    assert sys_resp.status_code == 302
    assert db_session.get(Tag, admin_tag.id) is not None

    # 2. Tag with a purchased single recording is blocked cleanly
    peri_tag = soc_world["tags"]["nachtliedperi"]
    db_session.add(
        Recording(
            member_id=soc_world["member"].id,
            tag_id=peri_tag.id,
            amount=10,
            account_holder="Clara Sängerin",
            account_iban="",
            account_bic="",
            created=datetime.datetime(2026, 12, 1, 12, 0, 0),
            payed=datetime.datetime(2026, 12, 5, 12, 0, 0),
        )
    )
    db_session.commit()

    blocked_get = client.get(f"/member/admin/tag/{peri_tag.id}/delete.html")
    assert blocked_get.status_code == 200
    assert "1 gekaufte Einzelaufnahme(n)" in blocked_get.get_data(as_text=True)

    blocked_post = client.post(f"/member/admin/tag/{peri_tag.id}/delete.html")
    assert blocked_post.status_code == 302
    assert db_session.get(Tag, peri_tag.id) is not None

    # 3. Newly created unused tag can be deleted cleanly
    temp_tag = Tag(
        name="wegwerfnoten",
        description="Temporärer Noten-Tag",
        visible=False,
        instance_id=soc_world["instance"].id,
        instance_order="",
    )
    soc_world["instance"].append_tag(temp_tag)
    db_session.commit()
    temp_id = temp_tag.id

    del_resp = client.post(f"/member/admin/tag/{temp_id}/delete.html")
    assert del_resp.status_code == 302
    assert del_resp.headers["Location"].endswith("/member/admin/tags.html")
    db_session.expire_all()
    assert db_session.get(Tag, temp_id) is None
