"""Punto de entrada del Módulo 3 — Publicación y Programación (Equipo C)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.errors import register_error_handlers
from app.api.routes_auth import router as auth_router
from app.api.routes_publish import router as publish_router
from app.api.routes_users import router as users_router
from app.config import get_settings
from app.infra.events.publisher import close_event_publisher
from app.infra.publishers.factory import get_publisher
from app.oauth.routes_oauth import router as oauth_router
from app.scheduler.scheduler import shutdown_scheduler, start_scheduler

settings = get_settings()

logging.basicConfig(
    level=settings.LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info(
        "modulo_iniciando publisher_mode=%s event_transport=%s",
        settings.PUBLISHER_MODE,
        settings.EVENT_TRANSPORT,
    )
    get_publisher()
    start_scheduler()
    yield
    shutdown_scheduler()
    # Cierre ordenado del transporte de eventos: intenta publicar lo pendiente
    # y cierra la conexión AMQP. Después del scheduler, para no cortar un
    # evento que un job todavía está emitiendo.
    close_event_publisher()
    logger.info("modulo_detenido")


app = FastAPI(
    title="PubTube · Módulo 3 — Publicación y Programación",
    description=(
        "Equipo C. Scheduler de publicaciones e integración con YouTube "
        "Data API v3 (modo simulado conmutable)."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

register_error_handlers(app)
app.include_router(publish_router)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(oauth_router)

@app.get("/health", tags=["health"])
@app.get("/api/health", tags=["health"], include_in_schema=False)
def health() -> dict:
    from app.scheduler.scheduler import get_scheduler, publication_jobs

    scheduler = get_scheduler()
    return {
        "status": "ok",
        "data": {
            "module": settings.MODULE_NAME,
            "publisherMode": settings.PUBLISHER_MODE,
            "eventTransport": settings.EVENT_TRANSPORT,
            "schedulerRunning": bool(scheduler and scheduler.running),
            "pendingJobs": len(publication_jobs()),
        },
    }