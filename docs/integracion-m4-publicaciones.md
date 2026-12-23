# Contrato de publicaciones para el Módulo 4

Para el Equipo D (Módulo 4). Responde los seis pasos de su pedido del
2026-12-12: qué eventos publica el Módulo 3, cómo identificar la publicación y
su dueño, cómo recuperar el historial, cómo reconciliar, cómo autenticarse y
qué se probó. La decisión y sus motivos están en
[ADR-0011](../ADR/0011-historial-y-version-para-reconciliacion.md).

**Resumen:** desde el issue #24, los tres eventos llevan `payload.ownerId`,
el dueño persistido de la publicación. Con eso, M4 puede ubicar cada evento en
la Actividad de su dueño sin consultar al M3. Agregar `publishId`, `state` y
`sequence` se propone por el procedimiento §5.4, porque M2 también valida esos
eventos. Mientras tanto, lo que falta en el evento se obtiene de
`GET /api/publish`, que ya está disponible.

## Paso 1 · Transiciones y eventos

Exchange `pubtube.events` (topic, durable). En AMQP, el `type` coincide con la routing key, que corresponde al
binding `m3.publish.#` de M2 y M4. M4 también reconoce el formato anterior
`publish.*` en eventos históricos.

| Transición | Estado resultante | `type` | Routing key |
|---|---|---|---|
| Programada | `pending` | `m3.publish.scheduled` | `m3.publish.scheduled` |
| Iniciada | `publishing` | — (el estado existe, no emite evento) | — |
| Completada | `published` | `m3.publish.completed` | `m3.publish.completed` |
| Fallida (definitiva) | `failed` | `m3.publish.failed` | `m3.publish.failed` |
| Reintento automático | `pending` | — (no emite evento) | — |
| Cancelación | `cancelled` | — (el estado existe; sin endpoint ni evento) | — |
| Reprogramación | — | No se soporta: se cancela y se programa de nuevo, con otro `publishId` | — |

Matriz completa de estados: [`contratos/estados-publicacion.md`](contratos/estados-publicacion.md).
Envelope y payloads: [`contratos/eventos.md`](contratos/eventos.md).

## Paso 2 · Identificadores

| Dato pedido | Dónde está hoy |
|---|---|
| id único del evento | `envelope.id` (también como `message_id` AMQP) |
| `correlationId` | `envelope.correlationId`. Es el mismo en todos los eventos de una publicación. |
| Fecha de la transición | `envelope.timestamp` (UTC). En la API, `updatedAt`. |
| `contentId` | `payload.contentId` |
| `publishId` | API: `GET /api/publish?contentId=…&correlationId=…` |
| `ownerId` | `payload.ownerId` en los tres eventos (issue #24), y también en la API. Es el `sub` del token que programó: el `id` de la cuenta (`GET /api/auth/me`) o el `client_id` del servicio. Nunca viene del cliente y no cambia. Vale `null` solo en publicaciones anteriores a la migración 0003: esas no se atribuyen a ninguna cuenta ([contrato](contratos/eventos.md#ownerid-dueño-de-la-publicación)). |
| Estado | Implícito en el `type`; en la API, `state` (`pending`, `publishing`, `published`, `failed`, `cancelled`). |
| Versión / secuencia | API: `version`, que sube con cada cambio de estado. |
| Intento | `publish.failed.payload.attempt`; en la API, `attempts`. |

Por qué alcanza con `contentId` + `correlationId`: un contenido tiene a lo
sumo una publicación activa a la vez, y todos los eventos se emiten mientras
la suya es la activa.

## Paso 3 · API histórica

```http
GET /api/publish?from=&to=&state=&contentId=&correlationId=&ownerId=&cursor=&limit=
Authorization: Bearer <token>
```

Devuelve `{ items, nextCursor, hasMore }` en el orden en que se confirmaron
los cambios, con paginación por cursor. `nextCursor` es el punto de corte de
la proyección: ningún cambio sin entregar queda antes de él (issue #23,
[ADR-0014](../ADR/0014-cursor-por-turno-de-cambio-confirmado.md)). Cada
elemento trae `publishId`,
`contentId`, `ownerId`, `state`, `scheduleAt`, `timezone`, `attempts`,
`version`, `youtubeVideoId`, `lastError`, `correlationId`, `createdAt` y
`updatedAt`. Detalle de parámetros y ejemplo:
[`contratos/rest.md`](contratos/rest.md) → «Historial de publicaciones».

| Token | Qué ve |
|---|---|
| De usuario | Solo sus publicaciones. `ownerId` puede reducir, no ampliar. |
| De usuario con `role: admin` | Todas |
| De servicio con `role: publish-reader` | Todas, para reconstruir la proyección. M4 aplica después su autorización por destinatario. |
| Otro token de servicio | `403 UNAUTHORIZED` |

Para el detalle del Dashboard de una persona alcanza con su propio JWT, el
que reenvía el gateway: M3 limita el resultado a sus publicaciones. Si esa
persona pide el `ownerId` de otra cuenta, recibe `200` con la lista vacía. El
título no está en M3: se pide a M1 con el `contentId`
(`GET /api/content/{contentId}/metadata` → `metadata.title`). Semántica de
cada campo, fechas y paginación: [`contratos/rest.md`](contratos/rest.md) →
«Historial de publicaciones».

## Paso 4 · Reconciliación

Reglas completas en [`contratos/eventos.md`](contratos/eventos.md) →
«Identificar y reconciliar publicaciones». En corto:

- **Repetidos:** deduplicar por `envelope.id`.
- **Fuera de orden:** una publicación emite un `publish.scheduled`. Sin
  reintento manual hay a lo sumo un evento final (`completed` o `failed`); con
  `POST /api/publish/{id}/now` (US-C7) una publicación `failed` puede volver a
  `pending` y emitir después `completed` o un nuevo `failed`. El estado actual
  siempre lo manda la `version` más alta de la API, no el último evento.
- **Estado actual:** gana la `version` más alta de la API. Nunca la hora de
  recepción.
- **Varios intentos:** no emiten eventos al aceptarse; se ven en `attempts`.
- **Reprogramación:** no existe; una nueva programación es otro `publishId`.
- **Cambio de dueño:** no se permite.
- **Canceladas:** `cancelled` es final y hoy ningún flujo de la API lo
  produce.
- **Borradas:** no existen; ningún flujo borra filas.
- **Lo anterior a M4 o lo perdido en una caída:** sincronizar desde el último
  `nextCursor` guardado (o desde el principio) y aplicar cada fila cuya
  `version` sea mayor que la de la proyección. Arranque, sincronización por
  evento y pasada periódica, paso a paso:
  [`contratos/eventos.md`](contratos/eventos.md) → «Proyección del
  consumidor y punto de corte».

## Paso 5 · Autenticación

| Operación | Ruta | Notas |
|---|---|---|
| Registro | `POST /api/auth/register` | JSON `{ displayName, email, password }` |
| Login | `POST /api/auth/login` | Devuelve `access_token` (JWT) y la cookie `pubtube_refresh` |
| Perfil | `GET /api/auth/me` | Solo con un token de usuario |
| Refresh / logout | `POST /api/auth/refresh`, `POST /api/auth/logout` | Cookie + cabecera `X-CSRF-Protection: 1`; si viene `Origin`, tiene que estar en `AUTH_ALLOWED_ORIGINS` |
| Token de servicio | `POST /api/auth/token` | `client_credentials` con un cliente registrado en `AUTH_CLIENTS`. El gateway no enruta esta ruta: se pide a la URL interna del M3. |

**Validación del JWT:** HS256 con la clave compartida (`JWT_SECRET` en el
gateway, `JWT_SECRET_KEY` en el M3). Se exigen firma, `exp` y `sub`. `iss` va
y se valida solo si se configura `JWT_ISSUER` (hoy vacío). No lleva `aud`,
porque el gateway rechaza los tokens que la traen. Vigencia: 30 minutos
(`JWT_ACCESS_TOKEN_MINUTES`).

**Usuario o servicio:** el claim `kind` vale `user` (login) o `service`
(`/api/auth/token`). Un token sin `kind`, anterior a ese claim, es de usuario
si trae `role: user`.

**Cliente de servicio del M4:** el Equipo C lo genera con
`python scripts/generar_cliente.py --client-id module-4 --role publish-reader`
y entrega el secreto al Equipo D por un canal privado.

**Cuenta `viewer` para el E2E de US-D8.2:** el registro siempre crea
`role=user`; el rol `viewer` se asigna en la base, sin API de administración.
Procedimiento y verificación: [`cuenta-viewer-dev.md`](cuenta-viewer-dev.md)
(issue #27).

Cookies, CORS y lo que necesita el frontend:
[`gateway-auth-usuarios.md`](gateway-auth-usuarios.md).

**Modo simulado oficial:** `PUBLISHER_MODE=mock`. Emite los mismos eventos que
el publicador real. `MOCK_LATENCY_SECONDS` fija la demora,
`MOCK_FAILURE_RATE` (0 a 1) la proporción de fallos y `MOCK_FAILURE_CODE` el
código con que fallan (por defecto `QUOTA_EXCEEDED`, que se reintenta).

## Paso 6 · Prueba con dos usuarios

Ver [`pruebas-contrato-m4.md`](pruebas-contrato-m4.md): 40 chequeos contra
PostgreSQL y RabbitMQ reales, reproducibles con
`bash scripts/verificacion_m4/run.sh`.

## Qué falta del lado del M4

- Enrutar `GET /api/publish` en el gateway, con la query string completa.
- Usar el cliente `module-4` con `role: publish-reader` para la proyección.
- Tomar el dueño de `payload.ownerId` y no mostrar en ninguna Actividad los
  eventos con `ownerId: null`.
- Resolver cada evento a su `publishId` con `contentId` + `correlationId`
  hasta que el payload lo traiga (propuesta §5.4).
- Guardar el `nextCursor` como punto de corte, en la misma transacción que
  las filas de la proyección (M4 #33).
- Devolver `data.items` en `GET /api/dashboard` y que la UI los muestre en la
  tabla de detalle. En la prueba del issue #23 el M3 ya respondía `200` con
  la fila. El título se pide a M1.
