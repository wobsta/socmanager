from __future__ import annotations

import datetime
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
import pytest
from sqlalchemy import Connection, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from socmanager import create_app
from socmanager.db import Base
from socmanager.helpers import iban, passwd, strorder
from socmanager.models import Attachment, Circular, Instance, Member, Message, Tag, Ticket
from socmanager.password import (
    hash_password_for_storage,
    hash_password_legacy_md5,
    hash_password_scrypt,
    verify_password,
)
from socmanager.seed import _make_sample_pdf, make_german_iban

from .conftest import make_alembic_config


def test_alembic_metadata_has_zero_drift(db_connection: Connection):
    """Ensure SQLAlchemy models in models.py match the Alembic baseline 1:1."""
    migration_ctx = MigrationContext.configure(
        db_connection,
        opts={"compare_type": True},
    )
    diffs = compare_metadata(migration_ctx, Base.metadata)
    assert diffs == []


def test_alembic_downgrade_and_upgrade_roundtrip(db_connection: Connection):
    """Verify baseline migration can downgrade cleanly to base and upgrade back to head."""
    nested = db_connection.begin_nested()
    try:
        cfg = make_alembic_config(connection=db_connection)
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
        migration_ctx = MigrationContext.configure(
            db_connection, opts={"compare_type": True}
        )
        assert compare_metadata(migration_ctx, Base.metadata) == []
    finally:
        nested.rollback()


def test_create_app_test_config_ignores_external_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ext_cfg = tmp_path / "override_settings.py"
    ext_cfg.write_text(
        'DATABASE_URL = "postgresql+psycopg:///must_never_be_loaded"\n'
        "ADMIN_ONLY_LOGIN = False\n"
        "UPGRADE_LEGACY_PASSWORDS = True\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SOCMANAGER_SETTINGS", str(ext_cfg))

    app = create_app({"TESTING": True, "DATABASE_URL": "postgresql+psycopg:///soc_test"})
    assert app.config["DATABASE_URL"] == "postgresql+psycopg:///soc_test"
    assert app.config["ADMIN_ONLY_LOGIN"] is True
    assert app.config["UPGRADE_LEGACY_PASSWORDS"] is False


def test_iban_validation_rules():
    valid_de = "DE14 7315 0000 0030 2096 05"
    assert iban.ibanvalid(valid_de) is True
    assert iban.ibanvalid(valid_de.lower(), germany_only=True) is True

    # Generated synthetic German IBANs
    for idx in (1, 42, 9999):
        gen = make_german_iban(idx)
        assert iban.ibanvalid(gen, germany_only=True) is True

    # Valid Austrian IBAN accepted globally, rejected when germany_only=True
    valid_at = "AT611904300234573201"
    assert iban.ibanvalid(valid_at) is True
    assert iban.ibanvalid(valid_at, germany_only=True) is False

    # Bad check digit, wrong length, unknown country, non-alphanumeric
    assert iban.ibanvalid("DE15731500000030209605") is False
    assert iban.ibanvalid("DE1473150000003020960") is False
    assert iban.ibanvalid("XX14731500000030209605") is False
    assert iban.ibanvalid("DE147315000000302096$5") is False
    assert iban.ibanvalid("") is False


def test_seed_sample_pdf_structure_and_xref_offset():
    pdf = _make_sample_pdf("SOC Probenplan", "Missa Solemnis 2027")
    assert pdf.startswith(b"%PDF-1.4\n")
    assert pdf.endswith(b"%%EOF\n")
    tail = pdf.decode("latin-1").splitlines()
    startxref_idx = tail.index("startxref")
    xref_offset = int(tail[startxref_idx + 1])
    assert pdf[xref_offset : xref_offset + 5] == b"xref\n"


def test_passwd_generators():
    for _ in range(30):
        pin = passwd.generate()
        assert len(pin) == 4 and pin.isdigit()

        pw = passwd.generate_alphanumeric()
        assert len(pw) == 4
        assert any(c.islower() for c in pw)
        assert any(c.isupper() for c in pw)
        assert any(c.isdigit() for c in pw)
        for ambiguous in ("0", "1", "l", "I", "O"):
            assert ambiguous not in pw


def test_strorder_key_ordering():
    k0 = strorder.init_key()
    for _ in range(25):
        kb = strorder.before_key(k0)
        ka = strorder.after_key(k0)
        km = strorder.middle_key(kb, ka)
        assert kb < km < ka

    # Adjacent ASCII characters force multi-character middle key
    m_adj = strorder.middle_key("A", "B")
    assert "A" < m_adj < "B"
    m_pref = strorder.middle_key("A", "A~")
    assert "A" < m_pref < "A~"


def test_password_hashing_scrypt_and_legacy_md5():
    secret = "Chörli-ß-Passwort-2027!"

    s_salt, s_hash = hash_password_scrypt(secret)
    assert s_hash.startswith("scrypt$")
    assert verify_password(secret, s_salt, s_hash) == (True, False)
    assert verify_password("wrong", s_salt, s_hash) == (False, False)

    m_salt, m_hash = hash_password_legacy_md5(secret)
    assert not m_hash.startswith("scrypt$")
    assert len(m_hash) == 32
    assert verify_password(secret, m_salt, m_hash) == (True, True)
    assert verify_password("wrong", m_salt, m_hash) == (False, False)

    # Storage selector respects UPGRADE_LEGACY_PASSWORDS gate
    _, h_legacy = hash_password_for_storage(secret, use_scrypt=False)
    _, h_modern = hash_password_for_storage(secret, use_scrypt=True)
    assert not h_legacy.startswith("scrypt$")
    assert h_modern.startswith("scrypt$")

    # Edge cases / malformed inputs never raise
    assert verify_password(secret, None, None) == (False, False)
    assert verify_password(secret, "", s_hash) == (False, False)
    assert verify_password(secret, s_salt, "scrypt$bad") == (False, False)
    assert verify_password(secret, "not-hex", s_hash) == (False, False)


def test_member_role_properties_salutation_and_audit_snapshot(soc_world: dict):
    admin_m: Member = soc_world["admin"]
    clara: Member = soc_world["member"]
    verein_m: Member = soc_world["verein"]
    inactive_m: Member = soc_world["inactive"]
    tags: dict[str, Tag] = soc_world["tags"]

    assert admin_m.is_admin is True
    assert admin_m.is_verein is True
    assert admin_m.is_active is True
    assert admin_m.is_deceased is False
    assert admin_m.salutation == "Lieber Stefan"

    assert clara.is_admin is False
    assert clara.is_verein is False
    assert clara.is_active is True
    assert clara.salutation == "Liebe Clara"

    assert verein_m.is_verein is True
    assert verein_m.is_admin is False
    assert verein_m.is_active is True

    assert inactive_m.is_active is False
    assert inactive_m.is_verein is True  # still has Verein tag, but inactive

    # Deceased tag also marks member as inactive even if checked independently
    verein_m.tags.append(tags["verstorben"])
    assert verein_m.is_deceased is True
    assert verein_m.is_active is False

    # System tag protection flag
    assert tags["admin"].is_system_tag is True
    assert tags["Verein"].is_system_tag is True
    assert tags["inaktiv"].is_system_tag is True
    assert tags["verstorben"].is_system_tag is True
    assert tags["Sopran"].is_system_tag is False
    assert tags["Gerontius"].is_system_tag is False

    # Audit snapshot matches legacy format and omits subscription_* fields
    snap = clara.audit_snapshot()
    assert "member.firstname=Clara" in snap
    assert "member.lastname=Sängerin" in snap
    assert "subscription_" not in snap
    assert snap.splitlines()[-1] == "tags=Sopran Gerontius nachtliedperi"


def test_database_constraints_enforced(db_session: Session, soc_world: dict):
    inst: Instance = soc_world["instance"]
    clara: Member = soc_world["member"]
    gerontius: Tag = soc_world["tags"]["Gerontius"]

    # 1. Invalid gender rejected by PostgreSQL CheckConstraint
    with db_session.begin_nested():
        bad_member = Member(
            gender="other",
            firstname="X",
            lastname="Y",
            email_private=False,
            birthday_private=False,
            instance_id=inst.id,
            instance_order="zzz1",
        )
        db_session.add(bad_member)
        with pytest.raises(IntegrityError):
            db_session.flush()

    # 2. Invalid message.access_by rejected by CheckConstraint
    circ = Circular(
        name="constraint-test",
        title="Test",
        html="<p>Hi</p>",
        email="Hi",
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_circular(circ)
    att = Attachment(
        name="info.pdf",
        mimetype="application/pdf",
        data=b"%PDF-1.4\n",
        circular_id=0,
        circular_order="",
    )
    circ.append_attachment(att)
    db_session.flush()

    with db_session.begin_nested():
        db_session.add(
            Message(member_id=clara.id, circular_id=circ.id, access_by="carrier_pigeon")
        )
        with pytest.raises(IntegrityError):
            db_session.flush()

    # 3. Invalid ticket.wheelchair state rejected by CheckConstraint
    with db_session.begin_nested():
        db_session.add(
            Ticket(
                block="Mitte",
                row="1",
                seat="1",
                cathegory="1",
                wheelchair="invalid_state",
                regular=38,
                image_light=b"x",
                image_strong=b"y",
                left=0,
                right=10,
                top=0,
                bottom=10,
                tag_id=gerontius.id,
            )
        )
        with pytest.raises(IntegrityError):
            db_session.flush()

    assert db_session.scalar(select(Circular).where(Circular.id == circ.id)) is not None
