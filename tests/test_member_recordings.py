from __future__ import annotations

import hashlib
import io
from pathlib import Path
import smtplib
import subprocess
import zipfile

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from socmanager.helpers.recordings import scan_tag_recording
from socmanager.helpers.sepa import mask_iban_x
from socmanager.models import Member, Recording, RecordingFile, Subscription, Tag
from socmanager.seed import make_german_iban

from .conftest import set_auth_cookie
from .test_recordings_helper import create_sample_recording_tree


def test_member_recordings_purchase_downloads_metadata_and_live_sha256(
    tmp_path: Path, make_app, db_session: Session, soc_world: dict
):
    cds_dir = tmp_path / "cds"
    passwd_file = tmp_path / "spool" / "webdav-passwd"

    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    gerontius_tag: Tag = soc_world["tags"]["Gerontius"]
    peri_slug = peri_tag.recording
    gerontius_slug = gerontius_tag.recording
    assert peri_slug and gerontius_slug

    create_sample_recording_tree(
        cds_dir,
        peri_slug,
        [
            ("01_nachtlied", 66150, 1763668800),
            ("02_peri_teil1", 66150, 1763672400),
        ],
    )
    create_sample_recording_tree(
        cds_dir,
        gerontius_slug,
        [
            ("01_prelude", 44100, 1763928000),
        ],
    )

    list(scan_tag_recording(db_session, peri_tag, cds_dir))
    list(scan_tag_recording(db_session, gerontius_tag, cds_dir))
    db_session.commit()

    app = make_app(
        ADMIN_ONLY_LOGIN=False,
        RECORDING_PATH=cds_dir,
        SUBSCRIPTION_PASSWDFILE=passwd_file,
    )
    c = app.test_client()
    clara: Member = soc_world["member"]
    set_auth_cookie(app, c, clara)

    # 1. Non-subscriber starts with order buttons, sees full archive stats (excluding ZIPs!), and gets 403 on unpurchased recordings
    r_home = c.get("/member/recordings.html")
    assert r_home.status_code == 200
    home_html = r_home.get_data(as_text=True)
    assert "Einzelne Aufnahme kaufen (10&nbsp;€)" in home_html
    assert "Aufnahmen-Abo bestellen" in home_html
    assert home_html.count('class="btn btn-primary"') >= 2

    # Verify archive-wide bragging stats are visible even without subscription / purchases,
    # counting single-format track duration (2s + 2s + 1s = 0:05) and MP3/FLAC/WAV track sizes without ZIPs:
    all_rfs = db_session.scalars(select(RecordingFile)).all()
    expected_mp3_sum = sum(
        rf.size for rf in all_rfs if rf.filename.endswith(".mp3")
    )
    expected_flac_sum = sum(
        rf.size for rf in all_rfs if rf.filename.endswith(".flac")
    )
    expected_wav_sum = sum(
        rf.size for rf in all_rfs if rf.filename.endswith(".wav")
    )
    assert expected_mp3_sum > 0
    assert expected_flac_sum > 0
    assert expected_wav_sum > 0
    assert "Gesamtbestand im Aufnahmen-Archiv" in home_html
    assert "2&nbsp;Aufnahmen" in home_html
    assert "3&nbsp;Titel" in home_html
    assert ">0:05<" in home_html
    assert "Summe MP3-Dateien" in home_html
    assert "Summe FLAC-Dateien" in home_html
    assert "Summe WAV-Dateien" in home_html
    from socmanager.helpers.recordings import format_exact_bytes

    assert format_exact_bytes(expected_mp3_sum) in home_html
    assert format_exact_bytes(expected_flac_sum) in home_html
    assert format_exact_bytes(expected_wav_sum) in home_html

    assert c.get(f"/member/recording/{peri_slug}/index-mp3.html").status_code == 403
    assert c.get(f"/member/recording/{peri_slug}/01_nachtlied.mp3").status_code == 403
    assert c.get(f"/member/recording/{peri_slug}_mp3.zip").status_code == 403

    # 2. Invalid IBAN & mismatched BIC country rejected on single-recording form
    valid_iban = make_german_iban(8101)
    r_bad_bic = c.post(
        "/member/recording_form.html",
        data={
            "recording": peri_slug,
            "holder": "Clara Sängerin",
            "iban": valid_iban,
            "bic": "BKAUATWW",  # Austrian BIC for German IBAN -> rejected!
        },
    )
    assert r_bad_bic.status_code == 200
    assert "Ländercode im BIC passt nicht" in r_bad_bic.get_data(as_text=True)

    # 3. Valid single-recording purchase unlocks peri_tag while gerontius_tag stays 403
    spaced_iban = " ".join(
        valid_iban[i : i + 4] for i in range(0, len(valid_iban), 4)
    )
    r_buy = c.post(
        "/member/recording_form.html",
        data={
            "recording": peri_slug,
            "holder": "  Clara Sängerin  ",
            "iban": spaced_iban.lower(),
            "bic": " byladem1mlm ",
        },
        follow_redirects=True,
    )
    assert r_buy.status_code == 200
    after_buy_html = r_buy.get_data(as_text=True)
    assert "Deine Aufnahmen" in after_buy_html
    assert "Robert Schumann: Nachtlied / Das Paradies und die Peri" in after_buy_html
    assert "2&nbsp;Titel" in after_buy_html
    assert "0:04" in after_buy_html  # 2s + 2s integer sum!

    rec_order = db_session.scalar(
        select(Recording).where(
            Recording.member_id == clara.id, Recording.tag_id == peri_tag.id
        )
    )
    assert rec_order is not None
    assert rec_order.account_iban == valid_iban
    assert rec_order.account_bic == "BYLADEM1MLM"
    assert rec_order.amount == 10

    # Other unpurchased recording remains forbidden
    assert (
        c.get(f"/member/recording/{gerontius_slug}/index-flac.html").status_code
        == 403
    )

    # 4. Track listing page shows per-track timestamps, durations, sizes, and SHA-256
    for fmt in ("mp3", "flac", "wav"):
        r_idx = c.get(f"/member/recording/{peri_slug}/index-{fmt}.html")
        assert r_idx.status_code == 200
        idx_html = r_idx.get_data(as_text=True)
        assert "Erstellt" in idx_html
        assert "Aufnahmeende" not in idx_html
        assert "soc-size-toggle" in idx_html
        assert "Bytes" in idx_html
        assert f"01_nachtlied.{fmt}" in idx_html
        assert f"02_peri_teil1.{fmt}" in idx_html
        assert f"{peri_slug}_{fmt}.zip" in idx_html
        assert "0:02" in idx_html
        assert "0:04" in idx_html

    # 5. Download single WAV (on-the-fly) and WAV ZIP (on-the-fly): Content-Length & SHA-256 match DB!
    meta_by_name = {
        rf.filename: rf
        for rf in db_session.scalars(
            select(RecordingFile).where(RecordingFile.tag_id == peri_tag.id)
        ).all()
    }

    r_wav = c.get(f"/member/recording/{peri_slug}/01_nachtlied.wav")
    assert r_wav.status_code == 200
    assert r_wav.mimetype == "audio/wav"
    assert r_wav.headers.get("Content-Length") == str(
        meta_by_name["01_nachtlied.wav"].size
    )
    wav_data = r_wav.get_data()
    assert len(wav_data) == meta_by_name["01_nachtlied.wav"].size
    assert (
        hashlib.sha256(wav_data).hexdigest()
        == meta_by_name["01_nachtlied.wav"].sha256
    )

    r_wzip = c.get(f"/member/recording/{peri_slug}_wav.zip")
    assert r_wzip.status_code == 200
    assert r_wzip.mimetype == "application/zip"
    zip_meta = meta_by_name[f"{peri_slug}_wav.zip"]
    assert r_wzip.headers.get("Content-Length") == str(zip_meta.size)
    zip_bytes = r_wzip.get_data()
    assert hashlib.sha256(zip_bytes).hexdigest() == zip_meta.sha256
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        assert sorted(zf.namelist()) == [
            f"{peri_slug}/01_nachtlied.wav",
            f"{peri_slug}/02_peri_teil1.wav",
        ]

    # 6. Bit-rot / altered file on disk flips RecordingFile.checksum_ok = False on download!
    mp3_rf = meta_by_name["01_nachtlied.mp3"]
    assert mp3_rf.checksum_ok is True
    mp3_path = cds_dir / "mp3" / peri_slug / "01_nachtlied.mp3"
    # Mutate 1 byte in place (same size, different SHA-256)
    orig_bytes = bytearray(mp3_path.read_bytes())
    orig_bytes[-1] ^= 0xFF
    mp3_path.write_bytes(bytes(orig_bytes))

    r_corrupt = c.get(f"/member/recording/{peri_slug}/01_nachtlied.mp3")
    assert r_corrupt.status_code == 200
    _ = r_corrupt.get_data()
    db_session.refresh(mp3_rf)
    assert mp3_rf.checksum_ok is False

    # Subsequent download of a checksum_ok=False file omits Content-Length safely
    r_after_corrupt = c.get(f"/member/recording/{peri_slug}/01_nachtlied.mp3")
    assert r_after_corrupt.status_code == 200
    assert "Content-Length" not in r_after_corrupt.headers
    _ = r_after_corrupt.get_data()

    # 7. Path traversal / unknown format / missing track -> 404
    assert c.get(f"/member/recording/{peri_slug}/index-ogg.html").status_code == 404
    assert c.get(f"/member/recording/{peri_slug}_ogg.zip").status_code == 404
    assert c.get(f"/member/recording/{peri_slug}/99_missing.mp3").status_code == 404
    assert c.get("/member/recording/unknown_slug/index-mp3.html").status_code == 404


def test_member_subscription_signup_htpasswd_masked_bank_and_cancel_email(
    tmp_path: Path,
    make_app,
    db_session: Session,
    soc_world: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    passwd_file = tmp_path / "spool" / "webdav-passwd"
    app = make_app(
        ADMIN_ONLY_LOGIN=False,
        DEV=False,
        RECORDING_PATH=tmp_path / "cds",
        SUBSCRIPTION_PASSWDFILE=passwd_file,
    )
    c = app.test_client()
    clara: Member = soc_world["member"]
    set_auth_cookie(app, c, clara)

    # Cannot visit subscription_bank before subscribing
    assert c.get("/member/subscription_bank.html").status_code == 302

    iban_first = make_german_iban(8201)
    r_sub = c.post(
        "/member/subscription_form.html",
        data={
            "holder": "Clara Abo-Inhaberin",
            "iban": iban_first,
            "bic": "BYLADEM1MLM",
        },
        follow_redirects=True,
    )
    assert r_sub.status_code == 200
    sub_html = r_sub.get_data(as_text=True)
    assert "WebDAV-Zugang:" in sub_html
    assert f"m{clara.id}" in sub_html

    db_session.refresh(clara)
    assert clara.subscription_active is True
    assert clara.subscription_iban == iban_first
    assert clara.subscription_pw is not None and len(clara.subscription_pw) == 4

    subs = db_session.scalars(
        select(Subscription).where(Subscription.member_id == clara.id)
    ).all()
    assert len(subs) == 1
    assert subs[0].amount == 50

    # htpasswd entry works against real /usr/bin/htpasswd -vb
    verify_ht = subprocess.run(
        [
            "/usr/bin/htpasswd",
            "-vb",
            str(passwd_file),
            f"m{clara.id}",
            clara.subscription_pw,
        ],
        capture_output=True,
    )
    assert verify_ht.returncode == 0

    # Visiting subscription_form again redirects without creating a duplicate 50€ Subscription!
    assert c.get("/member/subscription_form.html").status_code == 302
    assert c.post(
        "/member/subscription_form.html",
        data={"holder": "X", "iban": iban_first, "bic": "BYLADEM1MLM"},
    ).status_code == 302
    assert (
        len(
            db_session.scalars(
                select(Subscription).where(Subscription.member_id == clara.id)
            ).all()
        )
        == 1
    )

    # Self-service bank update shows X-masked IBAN above blank inputs (never leaks full IBAN!)
    expected_masked = mask_iban_x(iban_first)
    assert expected_masked.startswith("DEXX XXXX XXXX XXXX XX")
    assert expected_masked.endswith(f"{iban_first[-4:-2]} {iban_first[-2:]}")

    bank_form_html = c.get("/member/subscription_bank.html").get_data(as_text=True)
    assert iban_first not in bank_form_html
    assert expected_masked in bank_form_html
    assert "Clara Abo-Inhaberin" in bank_form_html
    assert 'value="Clara Abo-Inhaberin"' not in bank_form_html

    iban_new = make_german_iban(8202)
    r_upd = c.post(
        "/member/subscription_bank.html",
        data={
            "holder": "Clara Neue-Bank",
            "iban": iban_new,
            "bic": "BYLADEM1MLM",
        },
        follow_redirects=True,
    )
    assert r_upd.status_code == 200
    db_session.refresh(clara)
    assert clara.subscription_holder == "Clara Neue-Bank"
    assert clara.subscription_iban == iban_new

    # Year-end subscription cancellation sends email to info@ without altering DB flag prematurely
    r_cancel_unconfirmed = c.post(
        "/member/subscription_cancel.html",
        data={"note": "Ohne Häkchen"},
    )
    assert r_cancel_unconfirmed.status_code == 200
    assert "Bitte bestätige die Kündigung" in r_cancel_unconfirmed.get_data(
        as_text=True
    )

    sent_cancels = []

    class DummySMTP:
        def __init__(self, host: str):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def send_message(self, msg, from_addr=None, to_addrs=None):
            sent_cancels.append((msg, from_addr, to_addrs))

    monkeypatch.setattr(smtplib, "SMTP", DummySMTP)
    r_cancel_ok = c.post(
        "/member/subscription_cancel.html",
        data={"confirm_cancel": "y", "note": "Bitte zum Jahresende beenden, danke!"},
        follow_redirects=True,
    )
    assert r_cancel_ok.status_code == 200
    assert len(sent_cancels) == 1
    c_msg, c_from, c_to = sent_cancels[0]
    assert c_to == ["info@schwaebischer-oratorienchor.de"]
    assert c_msg["Reply-To"] == "clara@example.invalid"
    assert f"m{clara.id}-abo" in c_msg.get_content()
    assert "Bitte zum Jahresende beenden, danke!" in c_msg.get_content()
    db_session.refresh(clara)
    assert clara.subscription_active is True
