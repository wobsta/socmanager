from flask import Flask, current_app, g
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


def get_engine(app: Flask | None = None) -> Engine:
    target_app = app or current_app._get_current_object()  # type: ignore[attr-defined]
    engine = target_app.extensions.get("sqlalchemy_engine")
    if engine is None:
        db_url = target_app.config["DATABASE_URL"]
        if db_url.startswith("postgres://"):
            db_url = "postgresql+psycopg://" + db_url[len("postgres://") :]
        elif db_url.startswith("postgresql://"):
            db_url = "postgresql+psycopg://" + db_url[len("postgresql://") :]
        engine = create_engine(db_url, pool_pre_ping=True)
        target_app.extensions["sqlalchemy_engine"] = engine
        target_app.extensions["sqlalchemy_session_factory"] = sessionmaker(
            bind=engine, autoflush=False, expire_on_commit=False
        )
    return engine


def get_db() -> Session:
    if "db_session" not in g:
        factory = current_app.extensions.get("sqlalchemy_session_factory")
        if factory is None:
            get_engine()
            factory = current_app.extensions["sqlalchemy_session_factory"]
        g.db_session = factory()
    return g.db_session


def close_db(exc: BaseException | None = None) -> None:
    session: Session | None = g.pop("db_session", None)
    if session is not None:
        if exc is not None:
            session.rollback()
        session.close()


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)
