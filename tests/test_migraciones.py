"""Issue #11 · Las migraciones funcionan sobre una base existente (ADR-0009).

Migra una base aparte de la de las pruebas: hasta 0003, con una cuenta, una
sesión y una publicación de esa cuenta; después a head, y de vuelta a 0003.
"""

import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from alembic import command
from alembic.config import Config
from app.infra.models import Publication, RefreshToken, User

ALEMBIC = Path(__file__).resolve().parent.parent / "alembic"
USER_ID = str(uuid.uuid4())
AHORA = datetime.now(timezone.utc).isoformat()


def _migrar(engine, accion, destino):
    # Sin archivo .ini: así no se reconfigura el logging de la suite.
    cfg = Config()
    cfg.set_main_option("script_location", str(ALEMBIC))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        accion(cfg, destino)


def _base_en_0003(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'existente.db'}")
    _migrar(engine, command.upgrade, "0003")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO app_user (id, email, username, password_hash, is_active,"
                " created_at, updated_at) VALUES (:id, 'ana@example.com', 'ana',"
                " '$argon2id$v=19$hash', 1, :t, :t)"
            ),
            {"id": USER_ID, "t": AHORA},
        )
        conn.execute(
            text(
                "INSERT INTO refresh_token (id, user_id, family_id, token_hash, persistent,"
                " expires_at, created_at) VALUES ('rt-1', :id, 'fam-1', :h, 1, :t, :t)"
            ),
            {"id": USER_ID, "h": "a" * 64, "t": AHORA},
        )
        conn.execute(
            text(
                "INSERT INTO publication (id, content_id, state, schedule_at, timezone,"
                " attempts, correlation_id, owner_id, created_at, updated_at) VALUES"
                " ('pub-1', 'c-1', 'pending', :t, 'UTC', 0, 'corr-1', :id, :t, :t)"
            ),
            {"id": USER_ID, "t": AHORA},
        )
    return engine


def test_0004_conserva_cuentas_sesiones_y_duenos(tmp_path):
    engine = _base_en_0003(tmp_path)

    _migrar(engine, command.upgrade, "head")

    with Session(engine) as s:
        user = s.get(User, uuid.UUID(USER_ID))
        assert user.email_normalized == "ana@example.com"
        assert user.display_name == "ana"
        assert user.password_hash == "$argon2id$v=19$hash"
        assert user.role == "user"
        assert user.is_active is True
        sesion = s.execute(select(RefreshToken)).scalars().one()
        assert sesion.user_id == user.id
        assert sesion.persistent is True
        assert s.get(Publication, "pub-1").owner_id == USER_ID


def test_0004_se_puede_revertir(tmp_path):
    engine = _base_en_0003(tmp_path)
    _migrar(engine, command.upgrade, "head")

    _migrar(engine, command.downgrade, "0003")

    with engine.connect() as conn:
        user = conn.execute(text("SELECT id, email, username FROM app_user")).one()
        sesion = conn.execute(text("SELECT user_id FROM refresh_token")).one()
    assert tuple(user) == (USER_ID, "ana@example.com", "ana")
    assert sesion.user_id == USER_ID


def test_0005_las_publicaciones_existentes_empiezan_en_version_1(tmp_path):
    engine = _base_en_0003(tmp_path)

    _migrar(engine, command.upgrade, "head")

    with Session(engine) as s:
        assert s.get(Publication, "pub-1").version == 1


def test_0005_se_puede_revertir(tmp_path):
    engine = _base_en_0003(tmp_path)
    _migrar(engine, command.upgrade, "head")

    _migrar(engine, command.downgrade, "0004")

    with engine.connect() as conn:
        columnas = {c[1] for c in conn.execute(text("PRAGMA table_info(publication)"))}
        publicacion = conn.execute(text("SELECT id, owner_id FROM publication")).one()
    assert "version" not in columnas
    assert tuple(publicacion) == ("pub-1", USER_ID)


def _publicacion_cruda(conn, publish_id, updated_at):
    conn.execute(
        text(
            "INSERT INTO publication (id, content_id, state, schedule_at, timezone,"
            " attempts, correlation_id, owner_id, version, created_at, updated_at) VALUES"
            " (:p, :p, 'pending', :t, 'UTC', 0, :p, :id, 1, :t, :u)"
        ),
        {"p": publish_id, "id": USER_ID, "t": AHORA, "u": updated_at},
    )


def test_0006_numera_las_filas_existentes_en_el_orden_del_listado(tmp_path):
    """Issue #23 · Las filas existentes reciben turno en el orden que ya tenía
    GET /api/publish, `(updated_at, id)`, y el contador sigue desde el último."""
    engine = _base_en_0003(tmp_path)  # pub-1 con updated_at = AHORA
    _migrar(engine, command.upgrade, "0005")
    with engine.begin() as conn:
        _publicacion_cruda(conn, "pub-0", "2000-01-01T00:00:00+00:00")
        _publicacion_cruda(conn, "pub-2", "2999-01-01T00:00:00+00:00")

    _migrar(engine, command.upgrade, "head")

    with engine.connect() as conn:
        turnos = dict(conn.execute(text("SELECT id, change_seq FROM publication")).all())
        contador = conn.execute(text("SELECT id, value FROM publication_change_counter")).all()
    assert turnos == {"pub-0": 1, "pub-1": 2, "pub-2": 3}
    assert [tuple(f) for f in contador] == [(1, 3)]

    with Session(engine) as s:
        nueva = Publication(
            id="pub-3",
            content_id="c-3",
            schedule_at=datetime.now(timezone.utc),
            timezone="UTC",
        )
        s.add(nueva)
        s.commit()
        assert nueva.change_seq == 4


def test_0006_se_puede_revertir(tmp_path):
    engine = _base_en_0003(tmp_path)
    _migrar(engine, command.upgrade, "head")

    _migrar(engine, command.downgrade, "0005")

    with engine.connect() as conn:
        columnas = {c[1] for c in conn.execute(text("PRAGMA table_info(publication)"))}
        tablas = {t[0] for t in conn.execute(text("SELECT name FROM sqlite_master"))}
        publicacion = conn.execute(text("SELECT id, owner_id, version FROM publication")).one()
    assert "change_seq" not in columnas
    assert "publication_change_counter" not in tablas
    assert "ix_publication_updated_at_id" in tablas
    assert tuple(publicacion) == ("pub-1", USER_ID, 1)
