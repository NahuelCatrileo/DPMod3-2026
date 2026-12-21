"""Configuración del módulo. Todo llega por variables de entorno (12-factor).

Nada de valores reales aquí: los defaults son de desarrollo local y
deben poder sobrescribirse desde .env / docker-compose.
"""

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.domain.errors import ErrorCode

# Los JWT se firman con una clave compartida con el Módulo 4 (gateway,
# dashboard-api y notifications-service), así que solo sirven algoritmos HMAC.
# Una lista cerrada evita, además, que un JWT_ALGORITHM=none emita tokens sin
# firma.
JWT_HMAC_ALGORITHMS = frozenset({"HS256", "HS384", "HS512"})
# Valores de ejemplo de este archivo y de .env.example: son públicos, así que
# firmar con ellos equivale a publicar la clave.
JWT_EXAMPLE_KEYS = frozenset({"cambiame-en-.env", "genere-uno-con-openssl-rand-hex-32"})
# RFC 7518 §3.2: la clave de HS256 debe tener al menos 256 bits.
JWT_MIN_KEY_BYTES = 32


def jwt_key_is_insecure(key: str) -> bool:
    """La clave es un valor de ejemplo o tiene menos de 256 bits."""
    return key in JWT_EXAMPLE_KEYS or len(key.encode()) < JWT_MIN_KEY_BYTES


def read_secret_file(path: str) -> str:
    """Lee un secreto de Docker con la misma regla que el Módulo 4.

    El gateway, dashboard-api y notifications-service hacen
    `Path(JWT_SECRET_FILE).read_text(encoding="utf-8").strip()`. Si este módulo
    leyera el archivo de otra forma (por ejemplo con `$(cat ...)`, que solo
    quita los saltos de línea finales), un archivo con CRLF o espacios
    terminaría en dos claves distintas y el gateway rechazaría todos los tokens.
    """
    try:
        secret = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        # Solo el tipo de error: nunca el contenido del archivo.
        raise ValueError(
            f"No se pudo leer JWT_SECRET_FILE={path} ({type(exc).__name__}). "
            "Revise que exista y que el usuario del contenedor (app, uid 999) pueda leerlo."
        ) from exc
    if not secret:
        raise ValueError(f"JWT_SECRET_FILE={path} está vacío.")
    return secret


class AuthClient(BaseModel):
    """Cliente de servicio autorizado a pedir tokens (ADR-0007)."""

    # Hash del client_secret, generado con scripts/generar_cliente.py.
    # El secreto en claro nunca se guarda.
    secret_hash: str
    # Va en el claim `role` del token.
    role: str = "service"

    @field_validator("role")
    @classmethod
    def _no_es_rol_de_usuario(cls, value: str) -> str:
        # "user" es el rol de las cuentas de personas (ADR-0009): un sistema
        # con ese rol se confundiría con un usuario.
        if value == "user":
            raise ValueError("un cliente de servicio no puede tener role 'user'")
        return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Un error de configuración no debe copiar al log los valores que
        # recibió: entre ellos están JWT_SECRET_KEY, DATABASE_URL y AUTH_CLIENTS.
        hide_input_in_errors=True,
    )

    # --- Identidad del módulo -------------------------------------------
    MODULE_NAME: str = "module-3"
    APP_ENV: Literal["dev", "test", "prod"] = "dev"
    LOG_LEVEL: str = "INFO"

    # --- Base de datos ---------------------------------------------------
    DATABASE_URL: str = "postgresql+psycopg2://pubtube:pubtube@postgres:5432/pubtube_m3"

    # --- Publicador (US-C4) ----------------------------------------------
    # mock    -> MockPublisher, no toca la red
    # youtube -> YouTubePublisher, requiere OAuth (Sprint 3)
    PUBLISHER_MODE: Literal["mock", "youtube"] = "mock"
    MOCK_LATENCY_SECONDS: float = 0.5
    # 0.0 = el mock nunca falla. 0.2 = ~20% de los contentId fallan,
    # de forma DETERMINISTA (mismo contentId -> mismo resultado siempre).
    MOCK_FAILURE_RATE: float = 0.0

    # --- Transporte de eventos -------------------------------------------
    # amqp -> RabbitMQ real: topic exchange durable 'pubtube.events' y mensajes
    #         persistentes. Es el DEFAULT porque la integración con M2 (Event
    #         Store) y M4 (q.m4.experience) necesita los eventos en el broker,
    #         no en stdout.
    # log  -> doble de prueba: escribe el envelope a stdout y a memoria. Para
    #         desarrollo local sin RabbitMQ y para la suite de tests.
    EVENT_TRANSPORT: Literal["log", "amqp"] = "amqp"
    # Con usuario, contraseña, host, puerto y vhost. Nunca en el repositorio:
    # sale de .env o de las variables del despliegue.
    AMQP_URL: str = "amqp://guest:guest@rabbitmq:5672/"
    AMQP_EXCHANGE: str = "pubtube.events"
    # Latido de la conexión: detecta un broker caído a medias.
    AMQP_HEARTBEAT_SECONDS: int = Field(default=30, ge=0)
    # Intentos de publicación (con reconexión) antes de dar el evento por no
    # publicado y dejarlo en el buffer.
    AMQP_PUBLISH_RETRIES: int = Field(default=3, ge=1)
    # Espera entre reintentos: backoff lineal (1x, 2x, 3x...).
    AMQP_RETRY_BACKOFF_SECONDS: float = Field(default=1.0, ge=0)
    # Cuántos eventos se retienen en memoria mientras el broker no responde.
    AMQP_PENDING_MAX: int = Field(default=100, ge=1)

    # --- Scheduler (US-C2) ------------------------------------------------
    SCHEDULER_ENABLED: bool = True
    # Si el contenedor estuvo caído cuando tocaba disparar, APScheduler
    # ejecuta igual si el atraso es menor a este margen (en segundos).
    SCHEDULER_MISFIRE_GRACE_SECONDS: int = 3600
    SCHEDULER_TIMEZONE: str = "UTC"
    # Cada cuánto se reconcilia la tabla publication con el job store
    # (ADR-0004). Además corre una vez al arrancar.
    SCHEDULER_RECONCILE_SECONDS: int = 60

    # --- US-C5: política de reintentos y clasificación de errores ----------
    # Intentos totales (el primero + los reintentos) antes de declarar el
    # fallo definitivo y emitir publish.failed.
    PUBLISH_MAX_ATTEMPTS: int = Field(default=3, ge=1)
    # Backoff para errores TRANSITORIOS. Exponencial: con 60 los reintentos
    # caen a los 60 s, 120 s, 240 s... desde el intento anterior.
    PUBLISH_RETRY_BACKOFF_SECONDS: int = Field(default=60, ge=0)
    # Delay para errores DIFERIBLES (cuota). La cuota de la YouTube Data API
    # se restablece por ventana, no por minuto: reintentar cada minuto solo
    # consume cuota en llamadas que van a fallar igual.
    PUBLISH_QUOTA_RETRY_SECONDS: int = Field(default=3600, ge=0)
    # Código con el que MOCK_FAILURE_RATE simula el fallo. Permite ensayar
    # los tres caminos en la demo: OAUTH_ERROR (definitivo, falla ya),
    # PUBLISH_FAILED (transitorio, reintenta con backoff) o QUOTA_EXCEEDED
    # (diferible, reintenta con delay de cuota).
    MOCK_FAILURE_CODE: ErrorCode = ErrorCode.QUOTA_EXCEEDED

    # --- OAuth 2.0 con Google para publicar en YouTube (US-C3, ADR-0008) ----
    # Cliente OAuth de tipo "Aplicación web" de Google Cloud (paso a paso en
    # docs/oauth-youtube.md). Vacíos = OAuth sin configurar: GET /oauth2/status
    # lo informa y publicar en YouTube falla con OAUTH_ERROR.
    GOOGLE_CLIENT_ID: str | None = None
    GOOGLE_CLIENT_SECRET: str | None = None
    # Debe ser idéntica a una de las URI de redirección autorizadas del cliente.
    OAUTH_REDIRECT_URI: str = "http://localhost:8000/oauth2/callback"
    # Clave Fernet que cifra los tokens de Google guardados en la base. Si
    # cambia, los tokens guardados no se pueden descifrar y hay que volver a
    # autorizar la cuenta.
    OAUTH_TOKEN_ENCRYPTION_KEY: str | None = None

    # --- US-C3.4: metadatos del Módulo 1 ----------------------------------
    # URL interna del M1 para GET /api/content/{contentId}/metadata.
    # Se usa la red interna de los módulos, no el Gateway: así M3 no necesita
    # un JWT de servicio para una lectura interna.
    MODULE1_BASE_URL: str = "http://module1-api:8000"
    MODULE1_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0)

    # --- US-C3.5: subida real a YouTube ------------------------------------
    # De dónde sale el archivo del video (issue #31):
    #   m1    -> GET /api/content/{contentId}/download-url del M1 y descarga de
    #            la URL prefirmada de Garage a un archivo temporal, que se borra
    #            después de subir. Es lo que usa el entorno integrado.
    #   local -> <YOUTUBE_VIDEO_DIR>/<contentId>.<ext>, para desarrollo sin
    #            Garage. Los metadatos salen del M1 en los dos modos.
    YOUTUBE_VIDEO_SOURCE: Literal["m1", "local"] = "m1"
    # Carpeta de los videos con YOUTUBE_VIDEO_SOURCE=local.
    YOUTUBE_VIDEO_DIR: str = "videos"
    # Carpeta de los archivos temporales con YOUTUBE_VIDEO_SOURCE=m1. Vacía =
    # la carpeta temporal del sistema (/tmp en el contenedor). Tiene que tener
    # espacio para el video más grande (M1 acepta hasta 2 GB) y poder escribirla
    # el usuario app.
    YOUTUBE_DOWNLOAD_DIR: str | None = None
    # Timeout de cada lectura de la descarga (no del total), en segundos.
    YOUTUBE_DOWNLOAD_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0)

    # --- Autenticación de la API con JWT (ADR-0005) ------------------------
    # Los tokens los emite este módulo (ADR-0007) y los verifican el API
    # Gateway (Equipo D, US-D1), dashboard-api, notifications-service y este
    # módulo, con la misma clave compartida (en el M4 se llama JWT_SECRET o se
    # lee de JWT_SECRET_FILE). El default no sirve fuera de desarrollo: en .env
    # va uno generado con `openssl rand -hex 32`, y con APP_ENV=prod el módulo
    # no arranca con una clave de ejemplo o corta.
    JWT_SECRET_KEY: str = "cambiame-en-.env"
    # Ruta a un archivo con la clave, como el Docker Secret `jwt_secret` del
    # M4 (/run/secrets/jwt_secret). Si se define, reemplaza a JWT_SECRET_KEY y
    # se lee igual que en el M4: UTF-8 y sin espacios ni saltos de línea en los
    # extremos.
    JWT_SECRET_FILE: str | None = None
    JWT_ALGORITHM: str = "HS256"
    # Si se completan, el token debe traer exactamente estos `iss` / `aud`, y
    # este módulo los pone en cada token que emite. Tienen que valer lo mismo
    # aquí y en el gateway, dashboard-api y notifications-service: con PyJWT,
    # quien espera un `aud` rechaza un token sin él, y quien no espera ninguno
    # rechaza un token que lo trae.
    JWT_ISSUER: str | None = None
    JWT_AUDIENCE: str | None = None
    # Tolerancia de reloj entre el gateway y este módulo, en segundos.
    JWT_LEEWAY_SECONDS: int = 30

    # --- Emisión de tokens a clientes de servicio (ADR-0007) ---------------
    # JSON {client_id: {"secret_hash": "...", "role": "..."}}. Vacío = nadie
    # puede pedir tokens y POST /api/auth/token siempre responde 401.
    AUTH_CLIENTS: Annotated[dict[str, AuthClient], NoDecode] = Field(default_factory=dict)
    # Vigencia del token emitido, en minutos. Vale también para los tokens
    # de usuario (ADR-0009).
    JWT_ACCESS_TOKEN_MINUTES: int = Field(default=30, ge=1, le=1440)

    # --- Cuentas de usuario y sesiones (issue #11, ADR-0009) ---------------
    # Vigencia del refresh token, en días. Cada refresh lo rota y reinicia el
    # plazo: una sesión que no se usa en ese tiempo se cierra sola.
    AUTH_REFRESH_TOKEN_DAYS: int = Field(default=7, ge=1, le=90)
    # Atributos de la cookie del refresh token. Secure exige HTTPS; los
    # navegadores la aceptan también en http://localhost. Un navegador
    # descarta una cookie Secure que llega por HTTP desde otro host: por eso
    # el despliegue necesita HTTPS en el borde (NGINX), y con APP_ENV=prod el
    # módulo no arranca con AUTH_COOKIE_SECURE=false. Desactivarla solo sirve
    # para desarrollo local, con APP_ENV=dev o test.
    # Con "strict" el navegador no la manda desde otro sitio (otro dominio
    # registrable o esquema; el puerto no cuenta), así que nadie puede forzar
    # un refresh o un logout con CSRF. Si la UI queda en un sitio distinto del
    # gateway hace falta "none", que a su vez exige Secure.
    AUTH_COOKIE_SECURE: bool = True
    AUTH_COOKIE_SAMESITE: Literal["strict", "lax", "none"] = "strict"
    # Orígenes (esquema://host[:puerto], separados por comas) desde los que el
    # navegador puede llamar a refresh y logout. Si la petición trae Origin y
    # no está aquí, se rechaza. Vacío = no se revisa Origin; sigue exigiéndose
    # la cabecera X-CSRF-Protection.
    AUTH_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("AUTH_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _origenes_separados_por_coma(cls, value):
        if isinstance(value, str):
            return [o.strip().rstrip("/") for o in value.split(",") if o.strip()]
        return value

    @field_validator("AUTH_CLIENTS", mode="before")
    @classmethod
    def _auth_clients_desde_json(cls, value):
        # Se decodifica aquí y no en pydantic-settings para que una variable
        # vacía (AUTH_CLIENTS=) signifique "sin clientes" y no un error.
        if isinstance(value, str):
            return json.loads(value) if value.strip() else {}
        return value

    @field_validator("JWT_ALGORITHM")
    @classmethod
    def _algoritmo_hmac(cls, value: str) -> str:
        if value not in JWT_HMAC_ALGORITHMS:
            raise ValueError(
                "JWT_ALGORITHM debe ser uno de " + ", ".join(sorted(JWT_HMAC_ALGORITHMS))
                + ": la clave es un secreto compartido con el Módulo 4."
            )
        return value

    @model_validator(mode="after")
    def _clave_y_cookie_seguras(self) -> "Settings":
        if self.JWT_SECRET_FILE:
            self.JWT_SECRET_KEY = read_secret_file(self.JWT_SECRET_FILE)

        # SameSite=None sin Secure: los navegadores rechazan la cookie en
        # cualquier entorno, también en localhost.
        if self.AUTH_COOKIE_SAMESITE == "none" and not self.AUTH_COOKIE_SECURE:
            raise ValueError("AUTH_COOKIE_SAMESITE=none exige AUTH_COOKIE_SECURE=true.")

        if self.APP_ENV == "prod":
            # Se revisa al arrancar y no solo al firmar: con una clave pública
            # cualquiera podría fabricar tokens que este módulo aceptaría.
            if jwt_key_is_insecure(self.JWT_SECRET_KEY):
                raise ValueError(
                    "Con APP_ENV=prod la clave JWT no puede ser un valor de ejemplo ni "
                    "tener menos de 32 bytes: genere una con openssl rand -hex 32."
                )
            if not self.AUTH_COOKIE_SECURE:
                raise ValueError(
                    "Con APP_ENV=prod la cookie de sesión debe ser Secure: sirva el "
                    "gateway por HTTPS. AUTH_COOKIE_SECURE=false solo vale con APP_ENV=dev o test."
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
