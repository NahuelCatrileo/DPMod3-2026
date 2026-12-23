"""US-C3.4 — Metadatos y archivo del video desde el Módulo 1 (Gestión de Contenidos).

M3 no comparte base de datos ni almacenamiento con M1. Para publicar necesita
los metadatos versionados y el archivo del video que administra M1; este
cliente consulta los dos endpoints REST acordados (issue #31):

    GET {MODULE1_BASE_URL}/api/content/{contentId}/metadata
    GET {MODULE1_BASE_URL}/api/content/{contentId}/download-url

Los dos exigen `Authorization: Bearer <jwt de usuario>`: el M1 resuelve la
identidad con GET /api/auth/me de este módulo y solo entrega el contenido de
ese dueño (o el `public`/`unlisted`). El job que publica no tiene token, así
que el publicador firma uno corto a nombre del dueño (ADR-0015) y lo pasa en
`bearer_token`.

`download-url` devuelve una URL S3 prefirmada (Garage, red interna, 1 hora).
`download_video()` la descarga por bloques a un archivo local; no hacen falta
credenciales de Garage en M3.

La respuesta real de `metadata` es::

    {
      "status": 200,
      "contentId": "uuid",
      "metadata": {
        "id": "uuid-de-la-version",
        "version": 1,
        "title": "...",
        "description": "...",
        "tags": ["..."],
        "visibility": "public" | "private" | "unlisted",
        "createdAt": "..."
      }
    }

y la de `download-url`::

    {
      "url": "http://garage:3900/videos/<contentId>/video.mp4?X-Amz-...",
      "expiresIn": 3600,
      "contentType": "video/mp4",
      "sizeBytes": 524288000
    }

El contrato está documentado en `docs/contratos/rest.md` (sección
«Integración saliente con Módulo 1»).

Se usa `urllib` de la librería estándar a propósito: M3 no necesita otra
dependencia de runtime para dos GET y una descarga.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from app.config import get_settings
from app.domain.errors import DomainError, ErrorCode

logger = logging.getLogger(__name__)

_VISIBILIDADES = frozenset({"public", "private", "unlisted"})
# Bloque de lectura de la descarga: no se carga el video entero en memoria.
_BLOQUE_DESCARGA = 1024 * 1024


@dataclass(frozen=True)
class ContentMetadata:
    """Metadatos que M3 necesita para construir el `videos.insert`."""

    content_id: str
    version: int
    title: str
    description: str
    tags: tuple[str, ...]
    visibility: str


@dataclass(frozen=True)
class DownloadUrl:
    """Respuesta de `download-url`: dónde y qué descargar."""

    url: str
    expires_in: int
    content_type: str
    size_bytes: int


def get_content_metadata(
    content_id: str,
    *,
    bearer_token: str | None = None,
    correlation_id: str | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
) -> ContentMetadata:
    """Obtiene la versión vigente de metadatos de M1.

    Lanza `DomainError` con un código registrado para que el publicador lo
    convierta en `PublishResult.failure` (la política de reintentos es US-C5).
    """
    cuerpo = _get_m1(
        content_id,
        "metadata",
        "los metadatos",
        bearer_token=bearer_token,
        correlation_id=correlation_id,
        base_url=base_url,
        timeout=timeout,
    )
    return _parsear(cuerpo, content_id)


def get_download_url(
    content_id: str,
    *,
    bearer_token: str | None = None,
    correlation_id: str | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
) -> DownloadUrl:
    """Pide al M1 la URL prefirmada (red interna) para descargar el video."""
    cuerpo = _get_m1(
        content_id,
        "download-url",
        "la URL de descarga",
        bearer_token=bearer_token,
        correlation_id=correlation_id,
        base_url=base_url,
        timeout=timeout,
    )
    return _parsear_descarga(cuerpo, content_id)


def download_video(
    url: str,
    destino: Path,
    *,
    expected_size: int | None = None,
    timeout: float | None = None,
) -> int:
    """Descarga la URL prefirmada en `destino`, por bloques. Devuelve los bytes.

    Quien llama crea `destino` y lo borra si esto falla. La URL no se escribe
    en el log ni en los errores: su firma da acceso al video mientras dure.
    """
    partes = urlsplit(url)
    if partes.scheme not in ("http", "https") or not partes.netloc:
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            "El Módulo 1 devolvió una URL de descarga que no es http(s).",
        )
    # Sin query: la firma queda fuera del log.
    ubicacion = f"{partes.scheme}://{partes.netloc}{partes.path}"
    settings = get_settings()
    escritos = 0
    try:
        with (
            urlopen(
                Request(url, method="GET"),
                timeout=(
                    timeout if timeout is not None else settings.YOUTUBE_DOWNLOAD_TIMEOUT_SECONDS
                ),
            ) as respuesta,
            destino.open("wb") as archivo,
        ):
            while bloque := respuesta.read(_BLOQUE_DESCARGA):
                archivo.write(bloque)
                escritos += len(bloque)
    except HTTPError as exc:
        # 404: el objeto ya no está en el bucket. 403 suele ser una firma
        # vencida o de otro host: un reintento pide una URL nueva.
        codigo = (
            ErrorCode.CONTENT_NOT_FOUND if exc.code == 404 else ErrorCode.PUBLISH_FAILED
        )
        raise DomainError(
            codigo,
            f"El almacenamiento respondió {exc.code} al descargar el video de {ubicacion}.",
        ) from exc
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"No se pudo descargar el video de {ubicacion}: {type(exc).__name__}: {exc}",
        ) from exc

    if expected_size is not None and escritos != expected_size:
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"La descarga de {ubicacion} quedó incompleta: {escritos} de "
            f"{expected_size} bytes.",
        )
    logger.info("m1_video_descargado ubicacion=%s bytes=%s", ubicacion, escritos)
    return escritos


def _get_m1(
    content_id: str,
    recurso: str,
    descripcion: str,
    *,
    bearer_token: str | None,
    correlation_id: str | None,
    base_url: str | None,
    timeout: float | None,
) -> bytes:
    """GET a `/api/content/{contentId}/{recurso}` del M1; devuelve el cuerpo."""
    _validar_content_id(content_id)

    settings = get_settings()
    base = (base_url if base_url is not None else settings.MODULE1_BASE_URL).rstrip("/")
    if not base:
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"MODULE1_BASE_URL no está configurada: no se puede obtener {descripcion} "
            "del Módulo 1.",
        )

    headers = {
        "Accept": "application/json",
        # Mismo correlationId que la publicación, para seguir la traza entre
        # M3, M1 y el /api/auth/me que M1 consulta. Sin él, uno nuevo.
        "X-Correlation-Id": correlation_id or str(uuid4()),
    }
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"

    url = f"{base}/api/content/{quote(content_id, safe='')}/{recurso}"
    try:
        with urlopen(
            Request(url, headers=headers, method="GET"),
            timeout=timeout if timeout is not None else settings.MODULE1_TIMEOUT_SECONDS,
        ) as respuesta:
            return respuesta.read()
    except HTTPError as exc:
        raise _error_http(exc, content_id, descripcion) from exc
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"No se pudo consultar {descripcion} de {content_id} en el Módulo 1: {exc}",
        ) from exc


def _validar_content_id(content_id: str) -> None:
    if not content_id or content_id in {".", ".."}:
        raise DomainError(ErrorCode.INVALID_METADATA, "contentId vacío o inválido.")
    if any(separador in content_id for separador in ("/", "\\", "\x00")):
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"contentId inválido: {content_id!r} no puede contener separadores de ruta.",
        )


def _parsear(cuerpo: bytes, content_id: str) -> ContentMetadata:
    try:
        datos = json.loads(cuerpo.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"El Módulo 1 devolvió una respuesta ilegible para {content_id}.",
        ) from exc

    if not isinstance(datos, dict):
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"El Módulo 1 devolvió una respuesta inesperada para {content_id}.",
        )

    content_id_respuesta = datos.get("contentId")
    if content_id_respuesta is not None and content_id_respuesta != content_id:
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"El Módulo 1 devolvió metadatos de otro contenido: "
            f"{content_id_respuesta!r} (se pidió {content_id!r}).",
        )

    metadata = datos.get("metadata")
    if metadata is None:
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"El contenido {content_id} no tiene metadatos en el Módulo 1; "
            "no se puede publicar sin título ni visibilidad.",
        )
    if not isinstance(metadata, dict):
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"El Módulo 1 devolvió metadatos con formato inválido para {content_id}.",
        )

    version = metadata.get("version")
    if not isinstance(version, int) or version < 1:
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"Los metadatos de {content_id} no traen una versión válida.",
        )

    title = metadata.get("title")
    if not isinstance(title, str) or not title.strip():
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"Los metadatos de {content_id} no traen un título válido.",
        )

    description = metadata.get("description")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"La descripción de {content_id} no es un texto.",
        )

    tags = metadata.get("tags")
    if tags is None:
        tags = []
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"Las etiquetas de {content_id} no son una lista de textos.",
        )

    visibility = metadata.get("visibility")
    if not isinstance(visibility, str) or visibility not in _VISIBILIDADES:
        raise DomainError(
            ErrorCode.INVALID_METADATA,
            f"La visibilidad de {content_id} es inválida: {visibility!r}. "
            f"Valores esperados: {sorted(_VISIBILIDADES)}.",
        )

    return ContentMetadata(
        content_id=content_id,
        version=version,
        title=title.strip(),
        description=description,
        tags=tuple(tags),
        visibility=visibility,
    )


def _parsear_descarga(cuerpo: bytes, content_id: str) -> DownloadUrl:
    try:
        datos = json.loads(cuerpo.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"El Módulo 1 devolvió una URL de descarga ilegible para {content_id}.",
        ) from exc
    if not isinstance(datos, dict):
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"El Módulo 1 devolvió una URL de descarga inesperada para {content_id}.",
        )

    url = datos.get("url")
    size_bytes = datos.get("sizeBytes")
    expires_in = datos.get("expiresIn")
    content_type = datos.get("contentType")
    # bool es subclase de int: se descarta a mano.
    if (
        not isinstance(url, str)
        or not url
        or not isinstance(size_bytes, int)
        or isinstance(size_bytes, bool)
        or size_bytes < 1
    ):
        raise DomainError(
            ErrorCode.PUBLISH_FAILED,
            f"La URL de descarga de {content_id} no trae `url` o `sizeBytes` válidos.",
        )
    if not isinstance(content_type, str) or not content_type.startswith("video/"):
        # M1 deduce el tipo del objeto o de la extensión; si no lo sabe manda
        # application/octet-stream. YouTube detecta el formato por el contenido.
        content_type = "video/*"

    return DownloadUrl(
        url=url,
        expires_in=expires_in if isinstance(expires_in, int) else 0,
        content_type=content_type,
        size_bytes=size_bytes,
    )


def _error_http(exc: HTTPError, content_id: str, descripcion: str) -> DomainError:
    status = exc.code
    mensaje = _mensaje_http(exc) or str(exc.reason)
    codigo = _codigo_http(status)
    return DomainError(
        codigo,
        f"El Módulo 1 respondió {status} al pedir {descripcion} de {content_id}: {mensaje}",
    )


def _codigo_http(status: int) -> ErrorCode:
    if status == 404:
        return ErrorCode.CONTENT_NOT_FOUND
    if status in (400, 422):
        return ErrorCode.INVALID_METADATA
    if status in (401, 403):
        # 401: el dueño no existe o su cuenta está desactivada. 403: el token
        # no es de un usuario. Ninguno se arregla reintentando.
        return ErrorCode.UNAUTHORIZED
    # 5xx (incluido el 503 del M1 cuando no puede consultar /api/auth/me),
    # 409 inesperado, etc.: no es un error de datos del contenido.
    return ErrorCode.PUBLISH_FAILED


def _mensaje_http(exc: HTTPError) -> str:
    try:
        cuerpo = exc.read()
        datos = json.loads(cuerpo.decode("utf-8"))
    except (OSError, AttributeError, UnicodeDecodeError, ValueError):
        return ""
    if isinstance(datos, dict):
        return str(datos.get("message", ""))
    return ""
