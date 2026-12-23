import os
import tempfile

# Debe ir ANTES de importar app.*, porque config.py se cachea al importarse.
_tmp_db = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp_db}")
os.environ.setdefault("PUBLISHER_MODE", "mock")
# Se FUERZA log (no setdefault): el servicio `tests` de docker compose carga
# .env, donde el transporte por defecto es amqp, y ningún test debe intentar
# hablar con RabbitMQ. La prueba de integración real se salta sola y arma su
# propio publicador (tests/test_event_transport.py).
os.environ["EVENT_TRANSPORT"] = "log"
os.environ.setdefault("AMQP_URL", "amqp://guest:guest@rabbitmq:5672/")
os.environ.setdefault("MOCK_LATENCY_SECONDS", "0")
os.environ.setdefault("MOCK_FAILURE_RATE", "0")
os.environ.setdefault("SCHEDULER_ENABLED", "false")
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-de-al-menos-32-bytes")
# US-C3 (ADR-0008). Se fuerzan en vez de setdefault: ningún test habla con
# Google (los que lo necesitan reemplazan app.oauth.google o la librería), y
# el servicio `tests` de docker compose carga .env, donde vienen vacías.
os.environ["GOOGLE_CLIENT_ID"] = "test-client.apps.googleusercontent.com"
os.environ["GOOGLE_CLIENT_SECRET"] = "test-client-secret"
# Clave Fernet pública, solo para tests: base64 de "test-key-de-32-bytes-para-fernet".
os.environ["OAUTH_TOKEN_ENCRYPTION_KEY"] = "dGVzdC1rZXktZGUtMzItYnl0ZXMtcGFyYS1mZXJuZXQ="

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.infra.models  # noqa: F401,E402  (registra la tabla en el metadata)
from app.infra.db import Base, SessionLocal, engine  # noqa: E402
from app.infra.events.publisher import (  # noqa: E402
    LogEventPublisher,
    set_event_publisher,
)
from app.infra.publishers.factory import set_publisher  # noqa: E402
from app.infra.publishers.mock import MockPublisher  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def events() -> LogEventPublisher:
    doble = LogEventPublisher()
    set_event_publisher(doble)
    yield doble
    set_event_publisher(None)


@pytest.fixture
def publisher() -> MockPublisher:
    p = MockPublisher(latency_seconds=0, failure_rate=0)
    set_publisher(p)
    yield p
    set_publisher(None)


@pytest.fixture
def session():
    s = SessionLocal()
    yield s
    s.close()


def make_token(**overrides) -> str:
    """JWT válido para la configuración de test; `overrides` cambia claims."""
    from datetime import datetime, timedelta, timezone

    import jwt

    from app.config import get_settings

    settings = get_settings()
    ahora = datetime.now(timezone.utc)
    claims = {"sub": "test", "iat": ahora, "exp": ahora + timedelta(minutes=5)}
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


@pytest.fixture
def anon_client(events, publisher):
    """Cliente sin cabecera Authorization (para probar el 401)."""
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def client(anon_client):
    """Cliente autenticado con un JWT válido (ADR-0005)."""
    anon_client.headers["Authorization"] = f"Bearer {make_token()}"
    yield anon_client


@pytest.fixture
def admin_client(anon_client):
    """Cliente con un JWT de role admin: el que piden las rutas /oauth2/* (ADR-0008)."""
    anon_client.headers["Authorization"] = f"Bearer {make_token(role='admin')}"
    yield anon_client


# --- US-C2 · Scheduler real (APScheduler + job store en la base de test) ----


def _drop_jobstore() -> None:
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS apscheduler_jobs"))


@pytest.fixture
def real_scheduler(monkeypatch, events, publisher):
    """Devuelve una función que arranca el scheduler real, igual que el
    lifespan de FastAPI. Se puede llamar de nuevo tras stop_scheduler() para
    simular un reinicio: el job store persiste en la base de test."""
    from app.config import get_settings
    from app.scheduler.scheduler import start_scheduler
    from tests.helpers_scheduler import stop_scheduler

    monkeypatch.setattr(get_settings(), "SCHEDULER_ENABLED", True)
    _drop_jobstore()
    yield start_scheduler
    stop_scheduler()
    _drop_jobstore()
