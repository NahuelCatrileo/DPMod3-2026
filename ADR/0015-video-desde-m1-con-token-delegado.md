# ADR-0015 — Video desde el M1 con un token delegado del dueño

## Estado

Propuesta · 2026-12-21 · Sprint 4 · Issue #31

Cierra el pendiente de US-C3.4 (el archivo del video). No cambia eventos,
rutas REST de M3 ni la base de datos.

## Contexto

En la VPS integrada, con `PUBLISHER_MODE=youtube`, toda publicación terminaba
en error. Había dos causas:

1. **El archivo.** `content_from_m1` buscaba el video en
   `YOUTUBE_VIDEO_DIR/<contentId>.<ext>`, pero los videos que suben los
   usuarios quedan en Garage (S3), bucket `videos`, con la clave
   `<videoId>/<filename>`. Esa carpeta nunca los tiene: `CONTENT_NOT_FOUND`.
2. **La identidad.** Desde `d8ff51f` (2026-12-20), el M1 exige
   `Authorization: Bearer` en todas las rutas de contenido. No valida el JWT:
   lo reenvía a `GET /api/auth/me` de M3 y usa `data.id` como dueño. Solo
   entrega lo del dueño, o lo `public`/`unlisted`. M3 llamaba a `/metadata`
   sin cabecera, así que con el M1 actual el error habría sido `UNAUTHORIZED`
   antes de llegar al archivo.

El M1 publicó `GET /api/content/{contentId}/download-url` (PR #46, pedido en
M1 #45): devuelve una URL prefirmada de Garage, firmada con el endpoint
interno `http://garage:3900` y válida por 1 hora, con las mismas reglas de
acceso que `/metadata`.

El job que publica corre en un hilo de APScheduler, sin petición HTTP ni
token: solo conoce `publication.owner_id`, el `sub` de quien programó.

## Alternativas consideradas

**A. Leer Garage directo con credenciales de solo lectura.** M3 necesitaría
la clave del objeto, que está en la base del M1 (o en `m1.video.uploaded`,
que M3 no consume), credenciales S3 propias y una dependencia nueva (boto3).
Saltea las reglas de acceso del M1 y acopla M3 a cómo guarda el M1. Se
descarta.

**B. Un token de servicio de M3 hacia el M1.** El M1 responde 403 a un token
que no es de usuario (M3 `/me` lo rechaza) y no tiene forma de decir "a
nombre de". Requiere cambiar el M1 y su modelo de autorización. Se descarta
por ahora.

**C. Guardar el token del usuario al programar.** Los tokens de sesión duran
30 minutos y una publicación puede programarse para días después. Guardar el
refresh token sería guardar una sesión completa. Se descarta.

**D. M3 firma un token corto a nombre del dueño (elegida).** M3 ya es quien
emite los tokens de usuario (ADR-0007, ADR-0009) y quien los valida en
`/me`. Puede firmar uno para el dueño solo para estas dos consultas.

## Decisión

`content_from_m1` (`app/infra/publishers/youtube.py`) hace, por intento:

1. Si `owner_id` no es un UUID (publicación sin dueño, o programada con un
   token de servicio, cuyo `sub` es el `client_id`), falla con `UNAUTHORIZED`
   (definitivo) sin llamar al M1: no hay a nombre de quién pedir el video.
2. Firma un token delegado con `sign_delegated_owner_token`
   (`app/services/tokens.py`):
   - `sub` = dueño, `kind: user`, `role: user` aunque la cuenta sea admin.
   - Vigencia de 300 s (`DELEGATED_TOKEN_SECONDS`), no la de una sesión.
   - `act: {"sub": "module-3"}`, el claim de actor de RFC 8693, para
     distinguirlo de un token de login en una auditoría.
   - Mismo `iss`/`aud`/clave que el resto: `/me` lo valida sin cambios y
     rechaza (401) una cuenta borrada o desactivada.
3. `GET /metadata` y `GET /download-url` con ese Bearer y el
   `correlationId` de la publicación.
4. Revisa que el video quepa en `YOUTUBE_DOWNLOAD_DIR`, lo descarga por
   bloques de 1 MiB a un archivo de `mkstemp` (permisos 0600) y comprueba
   que el tamaño sea `sizeBytes`. Si algo falla, borra el archivo.
5. El publicador sube con la subida reanudable de siempre y borra el
   temporal al terminar, salga bien o mal.

Errores, con la política de ADR-0006:

| Situación | Código | Clase |
|---|---|---|
| Sin usuario dueño, M1 401/403 | `UNAUTHORIZED` | definitivo |
| M1 404, Garage 404 | `CONTENT_NOT_FOUND` | definitivo |
| M1 503 (no pudo consultar `/me`), M1 5xx, red, timeout | `PUBLISH_FAILED` | transitorio |
| Garage 403 (firma vencida), descarga incompleta, sin espacio | `PUBLISH_FAILED` | transitorio |

La URL prefirmada no se escribe en logs ni en `last_error`: solo esquema,
host y ruta, sin la firma.

`YOUTUBE_VIDEO_SOURCE=local` conserva la carpeta local para desarrollo sin
Garage. Los metadatos salen del M1 en los dos modos.

## Consecuencias

**Positivas**

- No hacen falta cambios en el M1 ni credenciales de Garage en M3.
- Se respetan las reglas de acceso del M1: M3 lee lo mismo que vería el
  dueño en la UI.
- No hay migración ni cambio de contrato de eventos o REST de M3.

**Negativas y riesgos**

- M3 puede actuar como cualquier usuario sin que esté presente. Es el mismo
  poder que ya tiene por firmar los tokens con la clave compartida, pero
  ahora se ejerce. Se acota con la vigencia corta, `role: user`, el claim
  `act` y porque el token solo viaja a `MODULE1_BASE_URL` (red interna) y de
  ahí a `/me` de M3.
- Un token delegado vale contra cualquier ruta que acepte tokens de usuario
  durante sus 5 minutos. Si el M1 o el gateway llegaran a registrar el
  `Authorization`, quedaría en sus logs.
- Las publicaciones programadas con un token de servicio no pueden publicarse
  en YouTube: fallan con `UNAUTHORIZED`. Hoy la UI programa con el token del
  usuario.
- El video ocupa disco mientras se sube (hasta 2 GB, el límite del M1).

**Para revisar con el M1**

- Si el M1 agrega una vía de servicio a servicio (por ejemplo, un token de
  servicio con rol propio que pueda leer cualquier contenido listo para
  publicar), M3 puede dejar de firmar tokens delegados: solo cambia
  `_token_del_dueno`.
