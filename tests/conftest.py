from __future__ import annotations

import datetime
from decimal import Decimal
import os
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from socmanager import create_app
from socmanager.auth import build_soclogin_cookie
from socmanager.models import Instance, Member, Tag
from socmanager.password import hash_password_legacy_md5, hash_password_scrypt

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TEST_DB_URL = "postgresql+psycopg:///soc_test"


def _resolve_test_db_url() -> str:
    raw = os.environ.get("SOCMANAGER_TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)
    if raw.startswith("postgres://"):
        raw = "postgresql+psycopg://" + raw[len("postgres://") :]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+psycopg://" + raw[len("postgresql://") :]

    parsed = make_url(raw)
    db_name = parsed.database or ""
    if not db_name.endswith("_test"):
        raise RuntimeError(
            f"Refusing to run tests against non-test database {db_name!r}. "
            "SOCMANAGER_TEST_DATABASE_URL must point to a '*_test' database."
        )
    return raw


def _ensure_test_database_exists(db_url: str) -> None:
    parsed = make_url(db_url)
    db_name = parsed.database
    assert db_name and db_name.endswith("_test")

    probe_engine = create_engine(db_url)
    try:
        with probe_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return
    except Exception:
        pass
    finally:
        probe_engine.dispose()

    admin_url = parsed.set(database="postgres")
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            exists = conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": db_name},
            )
            if not exists:
                safe_ident = db_name.replace('"', '""')
                conn.execute(text(f'CREATE DATABASE "{safe_ident}"'))
    finally:
        admin_engine.dispose()


def make_alembic_config(
    *, db_url: str | None = None, connection: Connection | None = None
) -> AlembicConfig:
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.attributes["skip_logging_config"] = True
    if db_url is not None:
        cfg.attributes["sqlalchemy.url"] = db_url
        cfg.set_main_option("sqlalchemy.url", db_url)
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = _resolve_test_db_url()
    _ensure_test_database_exists(url)
    return url


@pytest.fixture(scope="session")
def db_engine(test_db_url: str):
    engine = create_engine(test_db_url, pool_pre_ping=True)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    alembic_cfg = make_alembic_config(db_url=test_db_url)
    command.upgrade(alembic_cfg, "head")
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_connection(db_engine: Engine):
    conn = db_engine.connect()
    outer_tx = conn.begin()
    try:
        yield conn
    finally:
        outer_tx.rollback()
        conn.close()


@pytest.fixture()
def session_factory(db_connection: Connection):
    return sessionmaker(
        bind=db_connection,
        autoflush=False,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


@pytest.fixture()
def db_session(session_factory) -> Session:
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def make_app(db_engine: Engine, session_factory, test_db_url: str):
    def _factory(**overrides):
        cfg = {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "DATABASE_URL": test_db_url,
            "SECRET_KEY": "pytest-secret-key",
            "DEV": True,
            "ADMIN_ONLY_LOGIN": True,
            "UPGRADE_LEGACY_PASSWORDS": False,
            "TICKET_SALE_OPEN": False,
        }
        cfg.update(overrides)
        application = create_app(cfg)
        application.extensions["sqlalchemy_engine"] = db_engine
        application.extensions["sqlalchemy_session_factory"] = session_factory
        return application

    return _factory


@pytest.fixture()
def app(make_app):
    return make_app()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def soc_world(db_session: Session) -> dict:
    """Populate a minimal, realistic SOC instance with system/project tags and test roles."""
    inst = Instance(
        name="soc",
        sale_temporarily_closed=False,
        bank_transfer_possible=True,
        shipment_possible=True,
        description="SOC Test Instance",
    )
    db_session.add(inst)
    db_session.flush()

    tags: dict[str, Tag] = {}

    def add_tag(
        name: str,
        description: str,
        visible: bool,
        recording: str | None = None,
    ) -> Tag:
        t = Tag(
            name=name,
            description=description,
            visible=visible,
            recording=recording,
            instance_id=inst.id,
            instance_order="",
        )
        inst.append_tag(t)
        tags[name] = t
        return t

    add_tag("admin", "Administrator", False)
    add_tag("Verein", "Vereinsmitglied", True)
    add_tag("inaktiv", "Inaktives Mitglied", False)
    add_tag("verstorben", "Verstorben", False)
    add_tag("Sopran", "Stimmgruppe Sopran", True)
    add_tag("Tenor", "Stimmgruppe Tenor", True)
    add_tag("Bass", "Stimmgruppe Bass", True)
    add_tag(
        "Gerontius",
        "Edward Elgar: The Dream of Gerontius (Herbst 2025)",
        True,
        recording="20251123_elgar_gerontius",
    )
    add_tag(
        "brahmsschubert",
        "J. Brahms: Schicksalslied / F. Schubert: Messe Es-Dur (Frühjahr 2026)",
        True,
        recording="20260426_brahms_schubert",
    )
    add_tag(
        "nachtliedperi",
        "Robert Schumann: Nachtlied / Das Paradies und die Peri (Herbst 2026)",
        True,
        recording="20261120_schumann_nachtlied_peri",
    )
    db_session.flush()

    admin_salt, admin_pw = hash_password_scrypt("adminpass")
    admin_member = Member(
        login="admin",
        salt=admin_salt,
        passwd=admin_pw,
        gender="male",
        title="Dr.",
        firstname="Stefan",
        lastname="Testadmin",
        street="Maximilianstraße 3",
        zip="86150",
        city="Augsburg",
        lateral=None,
        longitudinal=None,
        email="admin@example.invalid",
        email_private=False,
        phone="0821/123456",
        birthday=datetime.date(1975, 5, 14),
        birthday_private=False,
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_member(admin_member)
    admin_member.tags.extend(
        [tags["Tenor"], tags["admin"], tags["Verein"], tags["nachtliedperi"]]
    )

    md5_salt, md5_pw = hash_password_legacy_md5("memberpass")
    active_member = Member(
        login="clara",
        salt=md5_salt,
        passwd=md5_pw,
        gender="female",
        firstname="Clara",
        lastname="Sängerin",
        street="Mozartstraße 12",
        zip="86152",
        city="Augsburg",
        lateral=Decimal("48.371200"),
        longitudinal=Decimal("10.898500"),
        email="clara@example.invalid",
        email_private=True,
        phone="0821/654321",
        birthday=datetime.date(1988, 11, 3),
        birthday_private=True,
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_member(active_member)
    active_member.tags.extend([tags["Sopran"], tags["Gerontius"], tags["nachtliedperi"]])

    verein_salt, verein_pw = hash_password_scrypt("vereinpass")
    verein_member = Member(
        login="johannes",
        salt=verein_salt,
        passwd=verein_pw,
        gender="male",
        firstname="Johannes",
        lastname="Vereinsmitglied",
        email="johannes@example.invalid",
        email_private=False,
        birthday=datetime.date(1970, 2, 20),
        birthday_private=False,
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_member(verein_member)
    verein_member.tags.extend([tags["Bass"], tags["Verein"]])

    nopw_member = Member(
        login=None,
        salt=None,
        passwd=None,
        gender="female",
        firstname="Miriam",
        lastname="Ohnepasswort",
        email="miriam@example.invalid",
        email_private=False,
        birthday=datetime.date(1994, 7, 19),
        birthday_private=False,
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_member(nopw_member)
    nopw_member.tags.extend([tags["Sopran"]])

    inact_salt, inact_pw = hash_password_scrypt("oldpass")
    inactive_member = Member(
        login="ehemalig",
        salt=inact_salt,
        passwd=inact_pw,
        gender="female",
        firstname="Helga",
        lastname="Ehemalig",
        email="helga@example.invalid",
        email_private=False,
        birthday=datetime.date(1965, 9, 10),
        birthday_private=False,
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_member(inactive_member)
    inactive_member.tags.extend([tags["Sopran"], tags["Verein"], tags["inaktiv"]])

    db_session.commit()
    return {
        "instance": inst,
        "tags": tags,
        "admin": admin_member,
        "member": active_member,
        "verein": verein_member,
        "nopw": nopw_member,
        "inactive": inactive_member,
    }


def set_auth_cookie(app, client, member: Member) -> str:
    with app.app_context():
        cookie_val = build_soclogin_cookie(member.id)
        cookie_name = app.config["SOC_COOKIE_NAME"]
    client.set_cookie(cookie_name, cookie_val, domain="localhost")
    return cookie_val
