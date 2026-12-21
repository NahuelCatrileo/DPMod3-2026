"""US-C3.4 e issue #31 · Metadatos y archivo del video desde el Módulo 1.

Las pruebas no hablan con M1 ni con Garage: reemplazan `urlopen` y comprueban
el parseo de las respuestas reales documentadas en `docs/contratos/rest.md`,
el token del dueño que viaja al M1 (ADR-0015) y la descarga a un temporal.
"""

from __future__ import annotations

import io
import json
import uuid
from collections import namedtuple
from urllib.error import HTTPError, URLError

import jwt
import pytest

import app.infra.publishers.youtube as youtube
from app.config import get_settings
from app.domain.errors import DomainError, ErrorCode
from app.infra.module1 import (
    ContentMetadata,
    DownloadUrl,
    download_video,
    get_content_metadata,
    get_download_url,
)

OWNER_ID = str(uuid.uuid4())
GARAGE_URL = (
    "http://garage:3900/videos/c-001/video.mp4"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=firma-secreta"
)


class _Respuesta:
    def __init__(self, payload: dict) -> None:
        self._cuerpo = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self) -> bytes:
        return self._cuerpo


def _payload(**metadata) -> dict:
    base = {
        "id": "version-1",
        "version": 1,
        "title": "Clase 1",
        "description": "Descripción de la clase",
        "tags": ["pubtube", "clase"],
        "visibility": "unlisted",
        "createdAt": "2026-10-23T12:00:00.000Z",
    }
    base.update(metadata)
    return {"status": 200, "contentId": "c-001", "metadata": base}


def _fake_urlopen(payload: dict, capturado: dict | None = None):
    def fake(request, timeout):
        if capturado is not None:
            capturado["url"] = request.full_url
            capturado["timeout"] = timeout
            capturado["headers"] = dict(request.header_items())
        return _Respuesta(payload)

    return fake


def test_get_content_metadata_parsea_la_respuesta_de_m1(monkeypatch):
    capturado: dict = {}
    monkeypatch.setattr(
        "app.infra.module1.urlopen", _fake_urlopen(_payload(), capturado)
    )

    metadata = get_content_metadata(
        "c-001", base_url="http://module1-api:8000/", timeout=2.5
    )

    assert metadata == ContentMetadata(
        content_id="c-001",
        version=1,
        title="Clase 1",
        description="Descripción de la clase",
        tags=("pubtube", "clase"),
        visibility="unlisted",
    )
    assert capturado["url"] == "http://module1-api:8000/api/content/c-001/metadata"
    assert capturado["timeout"] == 2.5
    assert cualquier_header(capturado["headers"], "x-correlation-id")


def cualquier_header(headers: dict, nombre: str) -> bool:
    return any(clave.lower() == nombre for clave in headers)


def test_metadata_null_es_invalid_metadata(monkeypatch):
    monkeypatch.setattr(
        "app.infra.module1.urlopen",
        _fake_urlopen({"status": 200, "contentId": "c-001", "metadata": None}),
    )

    with pytest.raises(DomainError) as exc:
        get_content_metadata("c-001", base_url="http://module1-api:8000")

    assert exc.value.code is ErrorCode.INVALID_METADATA


def test_titulo_vacio_es_invalid_metadata(monkeypatch):
    monkeypatch.setattr(
        "app.infra.module1.urlopen",
        _fake_urlopen(_payload(title="   ")),
    )

    with pytest.raises(DomainError) as exc:
        get_content_metadata("c-001", base_url="http://module1-api:8000")

    assert exc.value.code is ErrorCode.INVALID_METADATA


def test_visibilidad_desconocida_es_invalid_metadata(monkeypatch):
    monkeypatch.setattr(
        "app.infra.module1.urlopen",
        _fake_urlopen(_payload(visibility="friends")),
    )

    with pytest.raises(DomainError) as exc:
        get_content_metadata("c-001", base_url="http://module1-api:8000")

    assert exc.value.code is ErrorCode.INVALID_METADATA


def test_404_de_m1_es_content_not_found(monkeypatch):
    def urlopen_404(request, timeout):
        raise HTTPError(
            request.full_url,
            404,
            "Not Found",
            {},
            io.BytesIO(b'{"statusCode":404,"message":"Video no encontrado"}'),
        )

    monkeypatch.setattr("app.infra.module1.urlopen", urlopen_404)

    with pytest.raises(DomainError) as exc:
        get_content_metadata("c-inexistente", base_url="http://module1-api:8000")

    assert exc.value.code is ErrorCode.CONTENT_NOT_FOUND
    assert "Video no encontrado" in exc.value.message


def test_m1_caido_es_publish_failed(monkeypatch):
    def urlopen_caido(request, timeout):
        raise URLError("connection refused")

    monkeypatch.setattr("app.infra.module1.urlopen", urlopen_caido)

    with pytest.raises(DomainError) as exc:
        get_content_metadata("c-001", base_url="http://module1-api:8000")

    assert exc.value.code is ErrorCode.PUBLISH_FAILED


def test_metadata_manda_el_bearer_y_el_correlation_id(monkeypatch):
    capturado: dict = {}
    monkeypatch.setattr("app.infra.module1.urlopen", _fake_urlopen(_payload(), capturado))

    get_content_metadata(
        "c-001",
        bearer_token="token-del-dueno",
        correlation_id="corr-123",
        base_url="http://module1-api:8000",
    )

    headers = {k.lower(): v for k, v in capturado["headers"].items()}
    assert headers["authorization"] == "Bearer token-del-dueno"
    assert headers["x-correlation-id"] == "corr-123"


def test_metadata_sin_token_no_manda_authorization(monkeypatch):
    capturado: dict = {}
    monkeypatch.setattr("app.infra.module1.urlopen", _fake_urlopen(_payload(), capturado))

    get_content_metadata("c-001", base_url="http://module1-api:8000")

    assert not cualquier_header(capturado["headers"], "authorization")


def _urlopen_http(status: int, cuerpo: bytes = b"{}"):
    def fake(request, timeout):
        raise HTTPError(request.full_url, status, "error", {}, io.BytesIO(cuerpo))

    return fake


@pytest.mark.parametrize(
    ("status", "codigo"),
    [
        # 401: el dueño no existe o está desactivado. 403: no es un usuario.
        (401, ErrorCode.UNAUTHORIZED),
        (403, ErrorCode.UNAUTHORIZED),
        # 503: el M1 no pudo consultar /api/auth/me de M3. Es transitorio.
        (503, ErrorCode.PUBLISH_FAILED),
    ],
)
def test_errores_de_identidad_del_m1(monkeypatch, status, codigo):
    monkeypatch.setattr(
        "app.infra.module1.urlopen",
        _urlopen_http(status, b'{"statusCode":401,"message":"La sesion no es valida"}'),
    )

    with pytest.raises(DomainError) as exc:
        get_content_metadata("c-001", bearer_token="t", base_url="http://module1-api:8000")

    assert exc.value.code is codigo


# --- download-url -------------------------------------------------------------


def _descarga(**cambios) -> dict:
    base = {
        "url": GARAGE_URL,
        "expiresIn": 3600,
        "contentType": "video/mp4",
        "sizeBytes": 11,
    }
    base.update(cambios)
    return base


def test_download_url_parsea_la_respuesta_de_m1(monkeypatch):
    capturado: dict = {}
    monkeypatch.setattr("app.infra.module1.urlopen", _fake_urlopen(_descarga(), capturado))

    descarga = get_download_url(
        "c-001",
        bearer_token="token-del-dueno",
        correlation_id="corr-123",
        base_url="http://module1-api:8000/",
    )

    assert descarga == DownloadUrl(
        url=GARAGE_URL, expires_in=3600, content_type="video/mp4", size_bytes=11
    )
    assert capturado["url"] == "http://module1-api:8000/api/content/c-001/download-url"
    headers = {k.lower(): v for k, v in capturado["headers"].items()}
    assert headers["authorization"] == "Bearer token-del-dueno"


def test_download_url_sin_tipo_de_video_usa_uno_generico(monkeypatch):
    monkeypatch.setattr(
        "app.infra.module1.urlopen",
        _fake_urlopen(_descarga(contentType="application/octet-stream")),
    )

    descarga = get_download_url("c-001", base_url="http://module1-api:8000")

    assert descarga.content_type == "video/*"


@pytest.mark.parametrize(
    "cambios",
    [{"url": ""}, {"url": None}, {"sizeBytes": 0}, {"sizeBytes": "11"}, {"sizeBytes": True}],
)
def test_download_url_invalida_es_publish_failed(monkeypatch, cambios):
    monkeypatch.setattr("app.infra.module1.urlopen", _fake_urlopen(_descarga(**cambios)))

    with pytest.raises(DomainError) as exc:
        get_download_url("c-001", base_url="http://module1-api:8000")

    assert exc.value.code is ErrorCode.PUBLISH_FAILED


def test_download_url_404_es_content_not_found(monkeypatch):
    monkeypatch.setattr("app.infra.module1.urlopen", _urlopen_http(404))

    with pytest.raises(DomainError) as exc:
        get_download_url("c-001", base_url="http://module1-api:8000")

    assert exc.value.code is ErrorCode.CONTENT_NOT_FOUND
    assert "la URL de descarga" in exc.value.message


# --- Descarga del archivo -----------------------------------------------------


class _Flujo:
    """Respuesta de urlopen que entrega el cuerpo en bloques, como un socket."""

    def __init__(self, cuerpo: bytes) -> None:
        self._cuerpo = io.BytesIO(cuerpo)
        self.lecturas = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, tamano: int = -1) -> bytes:
        self.lecturas += 1
        return self._cuerpo.read(tamano)


def test_download_video_escribe_el_archivo_por_bloques(monkeypatch, tmp_path):
    monkeypatch.setattr("app.infra.module1._BLOQUE_DESCARGA", 4)
    flujo = _Flujo(b"video mp4!!")
    pedido: dict = {}

    def fake(request, timeout):
        pedido["url"] = request.full_url
        pedido["timeout"] = timeout
        return flujo

    monkeypatch.setattr("app.infra.module1.urlopen", fake)
    destino = tmp_path / "video.mp4"

    escritos = download_video(GARAGE_URL, destino, expected_size=11, timeout=7)

    assert escritos == 11
    assert destino.read_bytes() == b"video mp4!!"
    # 11 bytes en bloques de 4: tres lecturas con datos y una vacía.
    assert flujo.lecturas == 4
    assert pedido == {"url": GARAGE_URL, "timeout": 7}


def test_download_video_rechaza_esquemas_que_no_son_http(monkeypatch, tmp_path):
    def no_llamar(request, timeout):
        raise AssertionError("no debe abrir la URL")

    monkeypatch.setattr("app.infra.module1.urlopen", no_llamar)

    with pytest.raises(DomainError) as exc:
        download_video("file:///etc/passwd", tmp_path / "x")

    assert exc.value.code is ErrorCode.PUBLISH_FAILED


def test_download_video_incompleta_es_publish_failed(monkeypatch, tmp_path):
    monkeypatch.setattr("app.infra.module1.urlopen", lambda r, timeout: _Flujo(b"corto"))

    with pytest.raises(DomainError) as exc:
        download_video(GARAGE_URL, tmp_path / "x", expected_size=11)

    assert exc.value.code is ErrorCode.PUBLISH_FAILED
    assert "5 de 11" in exc.value.message


@pytest.mark.parametrize(
    ("status", "codigo"),
    [
        # El objeto ya no está en el bucket.
        (404, ErrorCode.CONTENT_NOT_FOUND),
        # Firma vencida: el reintento pide una URL nueva.
        (403, ErrorCode.PUBLISH_FAILED),
        (500, ErrorCode.PUBLISH_FAILED),
    ],
)
def test_download_video_errores_del_almacenamiento(monkeypatch, tmp_path, status, codigo):
    monkeypatch.setattr("app.infra.module1.urlopen", _urlopen_http(status))

    with pytest.raises(DomainError) as exc:
        download_video(GARAGE_URL, tmp_path / "x")

    assert exc.value.code is codigo
    # La firma de la URL no aparece en el error (termina en last_error y logs).
    assert "firma-secreta" not in exc.value.message
    assert "http://garage:3900/videos/c-001/video.mp4" in exc.value.message


def test_download_video_no_escribe_la_firma_en_el_log(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr("app.infra.module1.urlopen", lambda r, timeout: _Flujo(b"abc"))

    with caplog.at_level("INFO"):
        download_video(GARAGE_URL, tmp_path / "x", expected_size=3)

    assert "firma-secreta" not in caplog.text


# --- content_from_m1 ----------------------------------------------------------


def _metadata(content_id: str = "c-001", visibility: str = "unlisted") -> ContentMetadata:
    return ContentMetadata(
        content_id=content_id,
        version=3,
        title="Título real",
        description="Descripción real",
        tags=("tag1", "tag2"),
        visibility=visibility,
    )


class _M1Falso:
    """Responde metadata, download-url y la URL de Garage según la ruta."""

    def __init__(self, video: bytes = b"video mp4!!") -> None:
        self.video = video
        self.descarga = _descarga(sizeBytes=len(video))
        self.peticiones: list[tuple[str, dict]] = []
        self.falla_garage: Exception | None = None

    def __call__(self, request, timeout):
        headers = {k.lower(): v for k, v in request.header_items()}
        self.peticiones.append((request.full_url, headers))
        if request.full_url.endswith("/metadata"):
            return _Respuesta(_payload())
        if request.full_url.endswith("/download-url"):
            return _Respuesta(self.descarga)
        if self.falla_garage is not None:
            raise self.falla_garage
        return _Flujo(self.video)


@pytest.fixture
def m1(monkeypatch, tmp_path):
    falso = _M1Falso()
    monkeypatch.setattr("app.infra.module1.urlopen", falso)
    monkeypatch.setattr(get_settings(), "MODULE1_BASE_URL", "http://module1-api:8000")
    monkeypatch.setattr(get_settings(), "YOUTUBE_VIDEO_SOURCE", "m1")
    monkeypatch.setattr(get_settings(), "YOUTUBE_DOWNLOAD_DIR", str(tmp_path))
    return falso


def test_content_from_m1_descarga_el_video_a_un_temporal(m1, tmp_path):
    contenido = youtube.content_from_m1("c-001", owner_id=OWNER_ID, correlation_id="corr-9")

    assert contenido.title == "Clase 1"
    assert contenido.privacy_status == "unlisted"
    assert contenido.mime_type == "video/mp4"
    assert contenido.delete_after_upload is True
    assert contenido.file_path.parent == tmp_path
    assert contenido.file_path.read_bytes() == b"video mp4!!"

    rutas = [url for url, _ in m1.peticiones]
    assert rutas == [
        "http://module1-api:8000/api/content/c-001/metadata",
        "http://module1-api:8000/api/content/c-001/download-url",
        GARAGE_URL,
    ]
    # Las dos llamadas al M1 llevan el correlationId de la publicación.
    assert all(h["x-correlation-id"] == "corr-9" for _, h in m1.peticiones[:2])
    # El Bearer no viaja a Garage: la URL prefirmada ya autoriza la lectura.
    assert "authorization" not in m1.peticiones[2][1]


def test_el_token_que_recibe_el_m1_es_del_dueno_y_corto(m1):
    youtube.content_from_m1("c-001", owner_id=OWNER_ID)

    bearer = m1.peticiones[0][1]["authorization"].removeprefix("Bearer ")
    assert m1.peticiones[1][1]["authorization"] == f"Bearer {bearer}"
    settings = get_settings()
    claims = jwt.decode(bearer, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    assert claims["sub"] == OWNER_ID
    assert claims["kind"] == "user"
    assert claims["role"] == "user"
    assert claims["act"] == {"sub": settings.MODULE_NAME}
    assert claims["exp"] - claims["iat"] == 300


@pytest.mark.parametrize("owner_id", [None, "", "module-4", "test"])
def test_sin_usuario_dueno_no_se_llama_al_m1(m1, owner_id):
    with pytest.raises(DomainError) as exc:
        youtube.content_from_m1("c-001", owner_id=owner_id)

    assert exc.value.code is ErrorCode.UNAUTHORIZED
    assert m1.peticiones == []


def test_si_falla_la_descarga_no_queda_el_temporal(m1, tmp_path):
    m1.falla_garage = URLError("connection reset")

    with pytest.raises(DomainError) as exc:
        youtube.content_from_m1("c-001", owner_id=OWNER_ID)

    assert exc.value.code is ErrorCode.PUBLISH_FAILED
    assert list(tmp_path.iterdir()) == []


def test_sin_espacio_no_descarga(m1, monkeypatch, tmp_path):
    uso = namedtuple("uso", "total used free")
    monkeypatch.setattr(youtube.shutil, "disk_usage", lambda ruta: uso(100, 95, 5))

    with pytest.raises(DomainError) as exc:
        youtube.content_from_m1("c-001", owner_id=OWNER_ID)

    assert exc.value.code is ErrorCode.PUBLISH_FAILED
    assert "espacio" in exc.value.message
    # Pidió la URL pero no tocó Garage.
    assert len(m1.peticiones) == 2
    assert list(tmp_path.iterdir()) == []


def test_content_from_m1_local_combina_metadatos_y_archivo_local(monkeypatch, tmp_path):
    recibido: dict = {}

    def fake_metadata(content_id, **kwargs):
        recibido.update(kwargs)
        return _metadata(content_id, visibility="public")

    monkeypatch.setattr(get_settings(), "YOUTUBE_VIDEO_SOURCE", "local")
    monkeypatch.setattr(get_settings(), "YOUTUBE_VIDEO_DIR", str(tmp_path))
    monkeypatch.setattr(youtube, "get_content_metadata", fake_metadata)
    (tmp_path / "c-777.mp4").write_bytes(b"video")

    contenido = youtube.content_from_m1("c-777", owner_id=OWNER_ID, correlation_id="corr-1")

    assert contenido.title == "Título real"
    assert contenido.description == "Descripción real"
    assert contenido.tags == ("tag1", "tag2")
    assert contenido.privacy_status == "public"
    assert contenido.file_path == tmp_path / "c-777.mp4"
    # El archivo local no es una descarga: no se borra después de subir.
    assert contenido.delete_after_upload is False
    assert recibido["correlation_id"] == "corr-1"
    assert recibido["bearer_token"]


def test_content_from_m1_local_sin_archivo_es_content_not_found(monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "YOUTUBE_VIDEO_SOURCE", "local")
    monkeypatch.setattr(get_settings(), "YOUTUBE_VIDEO_DIR", str(tmp_path))
    monkeypatch.setattr(
        youtube,
        "get_content_metadata",
        lambda content_id, **_: _metadata(content_id, visibility="private"),
    )

    with pytest.raises(DomainError) as exc:
        youtube.content_from_m1("c-sin-video", owner_id=OWNER_ID)

    assert exc.value.code is ErrorCode.CONTENT_NOT_FOUND
    assert "YOUTUBE_VIDEO_SOURCE=m1" in exc.value.message
