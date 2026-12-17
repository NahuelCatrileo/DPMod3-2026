"""Contratos de request/response. Guía Técnica §5."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class ScheduleRequest(BaseModel):
    """POST /api/publish/schedule"""

    contentId: str = Field(..., min_length=1, max_length=64)
    scheduleAt: datetime = Field(
        ...,
        description="ISO-8601. Si viene sin offset se interpreta en `timezone`.",
    )
    timezone: str = Field(..., min_length=1, max_length=64, examples=["America/Santiago"])

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "contentId": "c-0001",
                    "scheduleAt": "2026-09-17T18:30:00-03:00",
                    "timezone": "America/Santiago",
                }
            ]
        }
    }


class ScheduleResponse(BaseModel):
    """202 Accepted — Guía Técnica §5: { publishId, state }"""

    publishId: str
    state: str
    scheduleAt: datetime
    timezone: str
    correlationId: str


class StatusResponse(BaseModel):
    """GET /api/publish/{id}/status — Guía Técnica §5"""

    publishId: str
    state: str
    scheduleAt: datetime
    timezone: str
    attempts: int
    youtubeVideoId: str | None = None
    lastError: str | None = None
    correlationId: str
    # ADR-0011: sube con cada cambio de estado. Ante dos lecturas de la misma
    # publicación, vale la de versión más alta.
    version: int


class PublicationItem(BaseModel):
    """Una publicación en GET /api/publish (ADR-0011)."""

    publishId: str
    contentId: str
    # `sub` del token que la programó: el id de la cuenta o el client_id del
    # servicio. Nunca viene del cuerpo de una petición. `null` en las
    # publicaciones anteriores a la migración 0003.
    ownerId: str | None = None
    state: str
    scheduleAt: datetime
    timezone: str
    attempts: int
    version: int
    youtubeVideoId: str | None = None
    lastError: str | None = None
    correlationId: str
    createdAt: datetime
    updatedAt: datetime


class PublicationPage(BaseModel):
    """Página de GET /api/publish, en el orden en que se confirmaron los cambios."""

    items: list[PublicationItem]
    # Se manda tal cual en `cursor` para pedir lo siguiente. También es el
    # punto de corte (watermark) desde el que retomar la próxima
    # reconciliación: ningún cambio sin entregar queda antes de él (ADR-0014).
    # Solo es `null` si no hubo resultados y no se mandó cursor.
    nextCursor: str | None = None
    hasMore: bool


class ErrorResponse(BaseModel):
    """Sobre de error estándar — Doc 1 §6.3"""

    status: str = "error"
    code: str
    message: str
