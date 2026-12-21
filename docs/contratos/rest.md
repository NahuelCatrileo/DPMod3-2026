# Contrato REST — Módulo 3 (Equipo C)

Versión 3 · Sprint 4 · Última actualización: 2026-12-16

> Versión 2 (ADR-0011): agrega `GET /api/publish` (historial para la
> reconciliación del M4) y el campo `version` en `GET /api/publish/{id}/status`.
>
> Versión 3 (US-C7, ADR-0013): implementa `POST /api/publish/{id}/now`
> (reintento manual de una publicación fallida). No cambia ningún esquema.

El OpenAPI generado está en `http://localhost:8000/openapi.json` y la UI en
`http://localhost:8000/docs`. La copia versionada es
[`openapi.json`](openapi.json) (exportada el 2026-12-13 desde la rama
`feat/contrato-historico-m4` y regenerada el 2026-12-16 con
`POST /api/publish/{id}/now`, US-C7): sirve para generar tipos o un cliente
sin levantar el módulo.
Exportarlo de nuevo en cada PR que toque una firma:

```bash
python -c "import json; from app.main import app; print(json.dumps(app.openapi(), ensure_ascii=False, indent=2))" > docs/contratos/openapi.json
```

A través del gateway las rutas son las mismas, salvo la salud:
`GET /health` del módulo se publica como `GET /api/publish/health`. Las rutas
`/oauth2/*` no pasan por el gateway.

## Endpoints

| Método y ruta | Request | Response | Historia |
|---|---|---|---|
| `POST /api/publish/schedule` | `{ contentId, scheduleAt, timezone }` | `202 { publishId, state, scheduleAt, timezone, correlationId }` | US-C1 |
| `GET /api/publish/{id}/status` | — | `200 { publishId, state, scheduleAt, timezone, attempts, youtubeVideoId?, lastError?, correlationId, version }` | US-C6, ADR-0011 |
| `GET /api/publish` | query `from?`, `to?`, `state*`, `contentId?`, `correlationId?`, `ownerId?`, `cursor?`, `limit?` | `200 { items: [publicación], nextCursor, hasMore }` | ADR-0011 |
| `POST /api/publish/{id}/now` | — | `202 { publishId, state, scheduleAt, timezone, attempts, youtubeVideoId?, lastError?, correlationId, version }` (mismo formato que `/status`) | US-C7 |
| `GET /api/health` | — | `200 { status, data }` | — |
| `POST /api/auth/token` | formulario `grant_type=client_credentials`, `client_id`, `client_secret` (o HTTP Basic) | `200 { access_token, token_type, expires_in }` | ADR-0007 |
| `POST /api/auth/register` | `{ displayName, email, password }` (alias de `displayName`: `display_name`, `username`) | `201 { status, data: cuenta }` | ADR-0009 |
| `POST /api/auth/login` | `{ email, password, remember? }` | `200 { access_token, token_type, expires_in }` + cookie `pubtube_refresh` | ADR-0009 |
| `GET /api/auth/me` | — (JWT con `kind: user`) | `200 { status, data: cuenta }` | ADR-0009 |
| `POST /api/auth/refresh` | cookie `pubtube_refresh` + cabecera `X-CSRF-Protection` | `200 { access_token, token_type, expires_in }` + cookie rotada | ADR-0009 |
| `POST /api/auth/logout` | cookie `pubtube_refresh` + cabecera `X-CSRF-Protection` | `204` + cookie borrada | ADR-0009 |
| `POST /oauth2/authorize` | — (JWT con `role: admin`) | `200 { status, data: { authorizationUrl, expiresIn } }` | US-C3.3 |
| `GET /oauth2/callback` | query `state`, `code` o `error` (los pone Google) | `200 { status, data: conexión }` | US-C3.3 |
| `GET /oauth2/status` | — (JWT con `role: admin`) | `200 { status, data: conexión }` | US-C3 |
| `POST /oauth2/refresh` | — (JWT con `role: admin`) | `200 { status, data: conexión }` | US-C3.3 |
| `POST /oauth2/revoke` | — (JWT con `role: admin`) | `200 { status, data: conexión }` | US-C3.3 |

Todas las rutas `/api/publish/*` exigen la cabecera
`Authorization: Bearer <jwt>` (ADR-0005). `GET /api/health`,
`POST /api/auth/token`, `register`, `login`, `refresh` y `logout` quedan
públicos.

### Cuentas de usuario (ADR-0009)

La "cuenta" es `{ id, email, displayName, role, createdAt }`, con las
columnas de la sección 2 del issue #11 (`app_user`: `id` UUID,
`email_normalized`, `display_name`, `password_hash`, `role`, `is_active`).
Nunca incluye la contraseña ni su hash.

- `email`: hasta 255 caracteres. Se guarda sin espacios y en minúsculas, y es
  único.
- `displayName`: de 1 a 80 caracteres, sin espacios en los extremos. No es
  único. El registro también lo acepta como `display_name` o `username`, que
  es el campo del formulario de la UI.
- `password`: de 8 a 128 caracteres.
- `role`: lo fija la cuenta y no se elige al registrarse; los campos extra se
  ignoran. Es `user` salvo que se cambie en la base, por ejemplo a `admin`.

El login y el refresh responden con la misma forma que `POST /api/auth/token`
y `Cache-Control: no-store`. El JWT lleva `sub` (el UUID de la cuenta),
`role` (el de la cuenta), `kind: user`, `iat`, `exp`, `jti` e `iss` si se
configura. Los tokens de `POST /api/auth/token` llevan `kind: service`, y
ningún cliente de `AUTH_CLIENTS` puede tener `role: user`.

El refresh token viaja solo en la cookie
`pubtube_refresh; HttpOnly; Secure; SameSite=Strict; Path=/api/auth`, con
`Max-Age` solo si `remember` es `true`. Cada refresh lo rota, y presentar uno
ya rotado revoca toda la sesión. Un 401 de `refresh` también borra la cookie.

**CSRF.** `refresh` y `logout` exigen la cabecera `X-CSRF-Protection` con
cualquier valor (la UI manda `1`). Un formulario de otro sitio no puede
ponerla. Si la petición trae `Origin`, además tiene que estar en
`AUTH_ALLOWED_ORIGINS`. Si falta la cabecera o el origen no está permitido,
la respuesta es `403 UNAUTHORIZED` y la sesión no cambia. `register` y
`login` solo aceptan `application/json`.

**Qué ve cada token en `/api/publish/*`:**

| JWT | `POST /schedule` | `GET /{id}/status` | `GET /api/publish` |
|---|---|---|---|
| `kind: user` | Queda como dueño (`sub`) | Solo las suyas. La de otro: `404 CONTENT_NOT_FOUND` | Solo las suyas |
| `kind: user` con `role: admin` | Queda como dueño (`sub`) | Todas | Todas |
| `kind: service` con `role: publish-reader` o `admin` | Queda como dueño (`sub`) | Todas | Todas |
| Otro `kind: service` | Queda como dueño (`sub`) | Todas, como antes | `403 UNAUTHORIZED` |

Un token sin `kind`, emitido antes de ese claim, es de usuario si trae
`role: user` y de servicio en cualquier otro caso.

Las rutas de cuentas a través del gateway están en
[`../gateway-auth-usuarios.md`](../gateway-auth-usuarios.md).

Las rutas `/oauth2/*` conectan la cuenta de YouTube donde se publica
(ADR-0008). Son de operación del Equipo C: ningún otro módulo las llama, y
el gateway no las enruta. Exigen un JWT con `role: admin`, porque conectar
otra cuenta cambia el canal de todos los creadores. La excepción es
`GET /oauth2/callback`, que la llama el navegador redirigido por Google. Esa
ruta la protegen un `state` de un solo uso y PKCE.

La "conexión" es
`{ configured, connected, scopes, accessTokenExpiresAt, connectedAt, updatedAt }`.
Nunca incluye tokens. `configured` indica si están `GOOGLE_CLIENT_ID`,
`GOOGLE_CLIENT_SECRET` y `OAUTH_TOKEN_ENCRYPTION_KEY`. Paso a paso de uso en
`docs/oauth-youtube.md`.

El token lo emite este módulo: `POST /api/auth/token` lo entrega a los
clientes de servicio registrados en `AUTH_CLIENTS` (ADR-0007). El API Gateway
(Equipo D) lo valida con la misma clave (`JWT_SECRET` allá, `JWT_SECRET_KEY`
aquí) y este módulo lo verifica de nuevo. Sigue el flujo *client credentials*
de OAuth 2.0 (RFC 6749 §4.4), por eso el pedido va como formulario y la
respuesta usa `access_token` / `expires_in` en vez del sobre
`{ status, data }`. Los errores sí usan el sobre acordado.

Claims del token: `sub` (el `client_id`), `role`, `iat`, `exp`, `jti` e `iss`
si se configura `JWT_ISSUER`. No lleva `user_id`: el gateway usa `sub` cuando
falta. Tampoco `aud`, porque el gateway rechaza los tokens que la traen.
El gateway todavía no enruta `POST /api/auth/token`, así que el token se pide
directo al módulo.

Cabecera opcional `X-Correlation-Id`: si viene, se propaga a la publicación y
a todos sus eventos. Si no, generamos uno.

## Integración saliente con Módulo 1 (US-C3.4, issue #31)

M3 no comparte base de datos ni almacenamiento con M1. Para publicar le pide
al M1 los metadatos versionados y una URL de descarga del video, usando la
**URL interna** (no el Gateway). Las dos rutas exigen un Bearer de usuario:

```http
GET {MODULE1_BASE_URL}/api/content/{contentId}/metadata
GET {MODULE1_BASE_URL}/api/content/{contentId}/download-url
Accept: application/json
Authorization: Bearer <token delegado del dueño>
X-Correlation-Id: <correlationId de la publicación>
```

`MODULE1_BASE_URL` se configura en `.env` (por defecto
`http://module1-api:8000`) y `MODULE1_TIMEOUT_SECONDS` define el timeout.

### Identidad: token delegado del dueño (ADR-0015)

El M1 no valida el JWT: lo reenvía a `GET /api/auth/me` de M3
(`M3_AUTH_BASE_URL` en el M1) y usa `data.id` como dueño. Solo entrega el
contenido de ese dueño, o el `public`/`unlisted`. El job que publica no tiene
token, así que M3 firma uno para el `ownerId` de la publicación:
`kind: user`, `role: user`, 300 s de vigencia y `act: {"sub": "module-3"}`.

Si la publicación no tiene un usuario dueño (se programó con un token de
servicio, o es anterior a la migración 0003), M3 no llama al M1 y la
publicación falla con `UNAUTHORIZED`.

### `metadata`

Respuesta real del M1 (la que se parsea):

```json
{
  "status": 200,
  "contentId": "uuid-del-contenido",
  "metadata": {
    "id": "uuid-de-la-version",
    "version": 1,
    "title": "Clase 1",
    "description": "Descripción de la clase",
    "tags": ["pubtube", "clase"],
    "visibility": "unlisted",
    "createdAt": "2026-10-23T12:00:00.000Z"
  }
}
```

`metadata` puede ser `null` si el contenido todavía no tiene metadatos; en ese
caso M3 no publica y devuelve `INVALID_METADATA`.

### `download-url`

Publicado por el M1 en `develop` (`bb99c63`, PR #46, pedido en M1 #45):

```json
{
  "url": "http://garage:3900/videos/<contentId>/video.mp4?X-Amz-Signature=…",
  "expiresIn": 3600,
  "contentType": "video/mp4",
  "sizeBytes": 524288000
}
```

La URL está firmada con el endpoint **interno** de Garage, así que M3 tiene
que resolver `garage` y llegar al puerto 3900: el compose del M1 conecta
`garage` a la red compartida `pubtube-broker`. M3 la descarga sin cabeceras
de autenticación (la firma ya autoriza la lectura), por bloques de 1 MiB, a un
archivo de `YOUTUBE_DOWNLOAD_DIR` (vacío = `/tmp`). Comprueba el tamaño contra
`sizeBytes`, sube el archivo a YouTube y lo borra al terminar, haya salido
bien o mal. La URL no se escribe en logs ni en `last_error`, solo su
`esquema://host/ruta`.

Si `contentType` no empieza con `video/`, M3 sube con `video/*` y YouTube
detecta el formato.

### Dónde está usada

| Parte | Archivo | Qué hace |
|---|---|---|
| Cliente REST y descarga | `app/infra/module1.py` → `get_content_metadata()`, `get_download_url()`, `download_video()` | Llama a las dos rutas, valida las respuestas y descarga la URL prefirmada. |
| Token delegado | `app/services/tokens.py` → `sign_delegated_owner_token()` | Firma el Bearer del dueño (ADR-0015). |
| Adaptador al publicador | `app/infra/publishers/youtube.py` → `content_from_m1()` | Arma `VideoContent` con los metadatos y el archivo temporal. |
| Uso por defecto | `YouTubePublisher.__init__()` | Si no se inyecta otro `content_provider`, usa `content_from_m1`. |
| Configuración | `app/config.py` | `MODULE1_BASE_URL`, `MODULE1_TIMEOUT_SECONDS`, `YOUTUBE_VIDEO_SOURCE`, `YOUTUBE_DOWNLOAD_DIR`, `YOUTUBE_DOWNLOAD_TIMEOUT_SECONDS`. |
| Pruebas | `tests/test_module1_content.py`, `tests/test_token_delegado.py`, `tests/test_youtube_publisher.py` | Parseo, errores, descarga, borrado del temporal y que `/me` acepte el token delegado. |

Mapeo de la respuesta de M1 a YouTube:

| M1 | YouTube (`videos.insert`) |
|---|---|
| `title` | `snippet.title` |
| `description` | `snippet.description` |
| `tags` | `snippet.tags` |
| `visibility` (`public`, `private`, `unlisted`) | `status.privacyStatus` |
| `version` | Se registra/valida; no se envía a YouTube |
| `download-url` → `contentType` | `mimetype` de la subida |

Errores traducidos a códigos registrados (la clase de reintento es la de
ADR-0006):

| Respuesta | Código M3 |
|---|---|
| Sin usuario dueño; M1 `401` / `403` | `UNAUTHORIZED` |
| M1 `404`; Garage `404` | `CONTENT_NOT_FOUND` |
| M1 `400` / `422` | `INVALID_METADATA` |
| M1 `5xx` (incluido el `503` cuando no puede consultar `/me`), timeout, red caída, JSON ilegible | `PUBLISH_FAILED` |
| Garage `403` (firma vencida) u otro error, descarga incompleta, sin espacio en disco | `PUBLISH_FAILED` |

### Desarrollo sin Garage

Con `YOUTUBE_VIDEO_SOURCE=local`, el archivo se busca en
`<YOUTUBE_VIDEO_DIR>/<contentId>.<ext>` (mp4, mov, mkv, webm, avi o m4v) y no
se borra después de subir. Los metadatos salen igual del M1.

> `metadata.updated` sigue sin incluir `description` (ver
> `docs/contratos/eventos.md`). M3 usa REST para obtenerla. Si más adelante se
> implementa el consumidor de ese evento, habrá que ampliar el contrato o
> mantener esta consulta REST para la descripción.

## Sobre de error

```json
{ "status": "error", "code": "SCHEDULE_CONFLICT", "message": "..." }
```

## Historial de publicaciones (ADR-0011, ADR-0014)

`GET /api/publish` devuelve las publicaciones **en el orden en que se
confirmaron sus cambios**. Sirve para tres cosas: el detalle del Dashboard,
recuperar lo que pasó antes de conectarse a los eventos o durante una caída,
y mantener la proyección del M4.

Está en `dev` desde la PR #20 (merge `4bfc298`, 2026-12-13, migración 0005).
El punto de corte estable de ADR-0014 llega con la migración 0006 (issue #23).

```http
GET /api/publish?limit=50
Authorization: Bearer <jwt>
```

Respuesta con una publicación recién programada, tomada de
[`evidencia-historial.json`](evidencia-historial.json) (anonimizada):

```json
{
  "items": [
    {
      "publishId": "publish-1",
      "contentId": "c-dashboard-xxxx",
      "ownerId": "cuenta-A",
      "state": "pending",
      "scheduleAt": "2026-12-17T20:03:31Z",
      "timezone": "America/Santiago",
      "attempts": 0,
      "version": 1,
      "youtubeVideoId": null,
      "lastError": null,
      "correlationId": "correlation-1",
      "createdAt": "2026-12-17T18:03:31.797976Z",
      "updatedAt": "2026-12-17T18:03:31.797982Z"
    }
  ],
  "nextCursor": "eyJzIjoxfQ",
  "hasMore": false
}
```

| Parámetro | Significado |
|---|---|
| `from`, `to` | Rango sobre `updatedAt`: `from` incluido, `to` excluido. ISO-8601; sin offset se toma como UTC. |
| `state` | Uno o más de `pending`, `publishing`, `published`, `failed`, `cancelled` (`state=a&state=b`). |
| `contentId`, `correlationId` | Igualdad exacta. Juntos identifican la publicación de un evento `publish.*`. |
| `ownerId` | Filtra por dueño. Con un token de usuario solo puede reducir el resultado a lo propio. |
| `cursor` | El `nextCursor` de la respuesta anterior. Es opaco: no se arma a mano. |
| `limit` | De 1 a 200. Por defecto, 50. |

### Qué token usar

| Uso | Token | Qué devuelve |
|---|---|---|
| Detalle del Dashboard de una persona | El JWT de esa persona, que el gateway reenvía | Solo sus publicaciones. No hace falta `ownerId`. |
| Proyección del M4 | Cliente `module-4` con `role: publish-reader` (`POST /api/auth/token`) | Todas. El M4 filtra por `ownerId` y aplica su propia autorización. |
| Cuenta con `role: admin` | Su JWT | Todas |
| Cualquier otro servicio | — | `403 UNAUTHORIZED` |
| Sin token o con un token inválido | — | `401 UNAUTHORIZED` |

**Historial de otra cuenta.** Con un token de usuario,
`ownerId=<id de otra cuenta>` responde `200` con
`{"items": [], "nextCursor": null, "hasMore": false}`. El filtro reduce y
nunca amplía, y la respuesta no revela si la otra cuenta tiene publicaciones.
`GET /api/publish/{id}/status` sobre una publicación ajena responde `404`.

### Campos de cada fila

Los trece campos son parte del contrato: no se quitan ni se renombran sin el
procedimiento §5.4. «Fijo» significa que el valor no cambia después de
programar.

| Campo | Tipo | Semántica | ¿Cambia? |
|---|---|---|---|
| `publishId` | UUID | Id de la publicación. Una nueva programación del mismo contenido es otro `publishId`. | Fijo |
| `contentId` | string (≤ 64) | Id del contenido en M1. | Fijo |
| `ownerId` | string o `null` | `sub` del token que programó: el `id` de la cuenta (`GET /api/auth/me`) o el `client_id` de un servicio. `null` solo en filas anteriores a la migración 0003. | Fijo |
| `state` | enum | `pending`, `publishing`, `published`, `failed` o `cancelled`. | Cambia |
| `scheduleAt` | ISO-8601 UTC (`Z`) | Instante programado. El reintento manual no lo cambia. | Fijo |
| `timezone` | IANA | La zona que se pidió al programar, para mostrar `scheduleAt` en hora local. | Fijo |
| `attempts` | entero ≥ 0 | Intentos de publicación consumidos. | Cambia |
| `version` | entero ≥ 1 | Empieza en 1 y sube en 1 con cada cambio de estado, también con los que no emiten evento (`publishing`, reintentos). Ante dos lecturas, vale la mayor. | Cambia |
| `youtubeVideoId` | string o `null` | Id del video en YouTube, cuando `state` es `published`. | Cambia |
| `lastError` | string o `null` | `CODIGO: motivo` del último fallo. | Cambia |
| `correlationId` | string (≤ 36) | El `X-Correlation-Id` con que se programó, o uno generado. Es el mismo en todos los eventos de la publicación. | Fijo |
| `createdAt` | ISO-8601 UTC (`Z`) | Cuándo se programó. | Fijo |
| `updatedAt` | ISO-8601 UTC (`Z`) | Cuándo cambió la fila por última vez. Es lo que filtran `from` y `to`, pero no sirve para ordenar ni para paginar. | Cambia |

**Fechas.** Todas viajan en UTC con sufijo `Z`. `createdAt` y `updatedAt`
pueden traer microsegundos. Hay que leerlas como ISO-8601 y no compararlas
como texto.

**Estados.** El significado de cada combinación de `state` y `attempts` está
en «Semántica de `GET /status` con reintentos», más abajo. Los estados
finales son `published`, `failed` (salvo un reintento manual, US-C7) y
`cancelled`. La matriz completa está en
[`estados-publicacion.md`](estados-publicacion.md).

**Título.** M3 no guarda el título. Se obtiene de M1 con el `contentId`:
`GET /api/content/{contentId}/metadata` devuelve `metadata.title`. Es el
mismo endpoint que usa M3 para publicar (ver «Integración saliente con
Módulo 1»). M1 versiona los metadatos, así que el título que se muestra es el
de la versión actual y puede diferir del que se usó al publicar.

### Paginación y punto de corte (ADR-0014)

- Mientras `hasMore` sea `true`, hay más filas ya confirmadas: se piden con
  `cursor=nextCursor`. Con `hasMore: false` no queda nada por ahora; lo que
  cambie después aparece pidiendo desde el mismo `nextCursor`.
- **`nextCursor` es el punto de corte (watermark).** Ningún cambio sin
  entregar queda antes de él, aunque se haya confirmado mientras se
  paginaba. Si no hubo cambios, la respuesta trae `items: []` y el mismo
  cursor. Solo es `null` si no hubo resultados y no se mandó cursor.
- Una publicación aparece **una vez por recorrido, con su último estado**. Si
  cambia después de entregada, vuelve a aparecer más adelante con una
  `version` mayor. Si cambia antes de llegar a su página, aparece una sola
  vez, ya actualizada.
- El cursor vale para la misma combinación de filtros. Para mantener una
  proyección se pide **sin filtros o solo con `ownerId`**. Con `state`, una
  fila que cambia de estado sale del filtro y la proyección no se entera. Con
  `from`/`to` quedan afuera los cambios fuera del rango.
- Un cursor de antes del issue #23 (`(updatedAt, publishId)`) se sigue
  aceptando y la respuesta trae uno nuevo. Puede repetir alguna fila, que se
  descarta por `version`.
- **Eliminaciones: no existen.** Ningún flujo borra filas de `publication`.
  `cancelled` es el estado final que ocupa ese lugar (hoy sin endpoint). Si
  un día se agrega una baja, será un estado que llega por el mismo cursor, no
  un `DELETE`. El M4 no necesita detectar borrados.

Cómo combinar este historial con los eventos (arranque, sincronización por
evento y pasada periódica): [`eventos.md`](eventos.md) → «Identificar y
reconciliar publicaciones».

## Semántica de `GET /status` con reintentos (US-C5)

El esquema no cambia; sí cambia qué combinación de valores puede aparecer:

| Valor | Significado |
|---|---|
| `state: pending` con `attempts: 0` | Esperando su hora de publicación. |
| `state: pending` con `attempts > 0` | **Esperando un reintento** (automático de US-C5 o manual de US-C7). El último intento falló; `lastError` trae `CODIGO: motivo`. En el automático, el próximo intento se calcula como `updated_at` + backoff (el campo `updatedAt` no está en la respuesta, así que el momento exacto solo está en los logs con `correlationId`); en el manual, se programa para ya. |
| `state: publishing` con `attempts > 0` | Reintento en curso. |
| `state: failed` | Fallo definitivo o intentos agotados. `lastError` conserva el último error. Solo se sale con `POST /api/publish/{id}/now` (US-C7). |
| `lastError` | Formato `CODIGO: motivo`, con los códigos de la lista registrada. |

Reintentos automáticos: máximo `PUBLISH_MAX_ATTEMPTS` (3) intentos por
publicación; backoff exponencial de `PUBLISH_RETRY_BACKOFF_SECONDS`
(60 s, 120 s, 240 s…) para errores transitorios y `PUBLISH_QUOTA_RETRY_SECONDS`
(3600 s) para `QUOTA_EXCEEDED`. Detalle del mapeo en
`ADR/0006-clasificacion-errores-reintentos.md`.

## Reintento manual (US-C7)

`POST /api/publish/{id}/now` reintenta una publicación en estado `failed`.

- **Estado de origen:** solo `failed`. Desde `pending`, `publishing`,
  `published` o `cancelled` responde `409 SCHEDULE_CONFLICT` y no toca la
  fila.
- **Qué hace:** aplica la transición `failed → pending` (matriz de US-C6 +
  UPDATE condicional, así que sube `version`), programa el job para
  ejecutarse de inmediato y responde `202` con el mismo cuerpo que
  `GET /status`.
- **Dueño:** el token de usuario solo reintenta sus publicaciones; la de otro
  responde `404 CONTENT_NOT_FOUND` (igual que `/status`, para no confirmar que
  existe). Un token de servicio o un usuario `admin` pueden reintentar
  cualquiera.
- **Intento nuevo en la traza:** el reintento consume un intento más sobre
  `attempts` (no reinicia el contador; ADR-0013). El contador sube cuando el
  job handler toma la publicación. El log `publicacion_reintento_manual` lleva
  `publish_id`, `intentos_previos`, `solicitado_por` y el `correlationId` de la
  publicación.
- **Sin evento:** no se emite `publish.scheduled` ni ningún otro. El resultado
  se verá en `publish.completed` o `publish.failed` cuando el job termine.
- **Un solo intento si el contador ya estaba agotado:** si `attempts` ya era
  `PUBLISH_MAX_ATTEMPTS`, el intento manual la lleva a `attempts + 1`; si vuelve
  a fallar con un error transitorio, la política de US-C5 no reprograma más
  reintentos automáticos y queda `failed` otra vez.
- **`lastError`** conserva el error anterior mientras la publicación espera el
  reintento manual, igual que en el reintento automático.

Detalle de la decisión y su justificación en
`ADR/0013-reintento-manual-publicacion-fallida.md`. La matriz de estados está
en `docs/contratos/estados-publicacion.md`.

## Mapeo de códigos

| Situación | HTTP | `code` |
|---|---|---|
| `scheduleAt` en el pasado | 409 | `SCHEDULE_CONFLICT` |
| El contenido ya tiene una publicación en `pending`/`publishing` | 409 | `SCHEDULE_CONFLICT` |
| Transición de estado no permitida por la matriz (US-C6) | 409 | `SCHEDULE_CONFLICT` |
| Zona horaria inexistente | 422 | `INVALID_METADATA` |
| Campo faltante o mal formado | 422 | `INVALID_METADATA` |
| `publishId` inexistente | 404 | `CONTENT_NOT_FOUND` |
| Falta el JWT, está vencido, mal firmado o sin `sub`/`exp` | 401 | `UNAUTHORIZED` |
| `POST /api/auth/token`: cliente inexistente, secreto incorrecto o sin credenciales | 401 | `UNAUTHORIZED` |
| `POST /api/auth/token`: `grant_type` distinto de `client_credentials` o faltante | 422 | `INVALID_METADATA` |
| `register`: correo ya registrado (sin importar mayúsculas ni espacios) | 409 | `DUPLICATE_CONTENT` |
| `register` / `login`: campo faltante o mal formado, o cuerpo que no es JSON | 422 | `INVALID_METADATA` |
| `refresh` / `logout`: sin `X-CSRF-Protection`, o `Origin` fuera de `AUTH_ALLOWED_ORIGINS` | 403 | `UNAUTHORIZED` |
| `login`: correo desconocido, contraseña incorrecta o cuenta desactivada | 401 | `UNAUTHORIZED` |
| `refresh`: sin cookie, o cookie desconocida, vencida, revocada o reutilizada | 401 | `UNAUTHORIZED` |
| `GET /api/auth/me` con un JWT válido que no es de usuario (`kind: service`) | 403 | `UNAUTHORIZED` |
| `GET /api/auth/me` de una cuenta borrada o desactivada | 401 | `UNAUTHORIZED` |
| `GET /api/publish/{id}/status` de otro usuario (token `role: user`) | 404 | `CONTENT_NOT_FOUND` |
| `POST /api/publish/{id}/now` sobre una publicación que no está en `failed` | 409 | `SCHEDULE_CONFLICT` |
| `POST /api/publish/{id}/now` de una publicación de otro usuario (token `role: user`) | 404 | `CONTENT_NOT_FOUND` |
| `GET /api/publish` con un token de servicio sin `role: publish-reader` ni `admin` | 403 | `UNAUTHORIZED` |
| `GET /api/publish` con `cursor` alterado, `state` desconocido, fecha mal formada o `limit` fuera de 1–200 | 422 | `INVALID_METADATA` |
| `/oauth2/*` con un JWT válido pero sin `role: admin` | 403 | `UNAUTHORIZED` |
| Callback con `state` desconocido, vencido o ya usado; consentimiento rechazado (`error=access_denied`); código rechazado por Google; sin `youtube.upload` o sin refresh token | 400 | `OAUTH_ERROR` |
| `POST /oauth2/refresh` sin cuenta conectada, o Google rechazó el refresh token (`invalid_grant`) | 409 | `OAUTH_ERROR` |
| OAuth sin configurar, cliente rechazado por Google (`invalid_client`) o tokens que la clave no descifra | 503 | `OAUTH_ERROR` |
| Google no respondió al canjear, refrescar o revocar | 502 | `PUBLISH_FAILED` |

> **403 con `UNAUTHORIZED` (ADR-0008).** La lista registrada no tiene un
> código para "autenticado pero sin permiso". El HTTP 403 lo distingue del
> 401, y así no hace falta proponer un código nuevo por §5.4 para rutas que
> solo usa el Equipo C. Por la misma razón, la caída de Google se informa con
> `PUBLISH_FAILED`, que la política de reintentos ya trata como transitorio.

> **Cuentas sin códigos nuevos (ADR-0009).** Un correo ya registrado usa
> `DUPLICATE_CONTENT`, que en la lista ya significa "eso ya existe". La
> publicación de otro usuario responde 404 y no 403: un 403 confirmaría que
> ese `publishId` existe. Si el Equipo D prefiere un código propio para
> cuentas, se propone por §5.4.

> **Transición inválida (US-C6).** `InvalidTransitionError` hereda de
> `DomainError` y reutiliza `SCHEDULE_CONFLICT` en su sentido de "conflicto de
> estado"; no se agregó un código a la lista registrada porque eso obliga a los
> otros tres equipos a actualizar su catálogo por un caso que hoy **no cruza la
> API**: la matriz protege rutas internas (el job handler, la reconciliación y
> los reintentos). El reintento manual de US-C7 sí es un endpoint, y su rechazo
> por estado de origen responde `409 SCHEDULE_CONFLICT` con un mensaje propio
> (`ScheduleConflictError`), sin agregar códigos nuevos.

> **Decisión que conviene declarar en el Review.** La lista registrada no tiene
> un código para "dato de entrada inválido" en publicación. Usamos
> `INVALID_METADATA` para la zona horaria mal formada, reservando
> `SCHEDULE_CONFLICT` para su sentido literal (choque de programación).
> La alternativa era proponer un código nuevo vía Guía §5.4, pero eso obliga a
> los otros tres equipos a actualizar su catálogo por un caso menor.
> Si el docente o Equipo D prefieren otra cosa, es un cambio de una línea.

## Zona horaria

`scheduleAt` se acepta con o sin offset. Sin offset se interpreta en
`timezone`. Se **persiste siempre en UTC** y `timezone` se guarda aparte.
Motivo: `America/Santiago` cambia de offset dos veces al año; guardar hora
local haría que una publicación programada antes del cambio se dispare a la
hora equivocada.
