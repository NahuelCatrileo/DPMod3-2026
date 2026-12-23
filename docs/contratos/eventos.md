# Contrato de eventos — Módulo 3 (Equipo C)

Versión 3 · Sprint 3 · Última actualización: 2026-12-17

Fuente: Doc 1 §6.1 y §6.3 · Doc 3 §3.

Desde la issue #29, el `type` de los mensajes AMQP coincide con la routing key
(`m3.publish.*`) para que M2 pueda procesarlos.

Cambios de la versión 3 (issue #24, pedido del Módulo 4):

- Los tres payloads llevan **`ownerId`**: el dueño persistido de la
  publicación. Vale `null` en las publicaciones sin dueño verificable. Detalle
  en [«`ownerId`»](#ownerid-dueño-de-la-publicación).
- Es un cambio **aditivo**: no se quita ni se renombra ningún campo. El
  `version` del envelope sigue en `1` y las routing keys no cambian.

Cambios de la versión 2 (issue de integración de eventos):

- Las **routing keys** llevan el prefijo del módulo (`m3.publish.*`), que es con
  lo que bindea la topología vigente de M2. El `type` del envelope sigue siendo
  el nombre lógico del catálogo.
- `EVENT_TRANSPORT=amqp` pasa a ser el **default**: los eventos llegan al
  exchange `pubtube.events`, no solo a stdout.
- Se documentan exchange, persistencia, publisher confirms y la política ante
  caída del broker.

## Envelope

```json
{
  "id": "uuid-v4",
  "type": "m3.publish.scheduled",
  "version": 1,
  "timestamp": "2026-10-22T20:00:00Z",
  "correlationId": "uuid",
  "causationId": "uuid",
  "source": "module-3",
  "payload": {}
}
```

`timestamp` en UTC con sufijo `Z`. Si el evento no tiene causa previa,
`causationId` == `id`.

### `type` vs. routing key

En RabbitMQ, el cuerpo JSON, la propiedad AMQP `type` y la routing key llevan
el mismo identificador. El transporte de log conserva el nombre lógico
(`publish.scheduled`, `publish.completed`, `publish.failed`).

| Campo | Dónde viaja | Valor | Para qué |
|---|---|---|---|
| `type` | Cuerpo (JSON) | `m3.publish.scheduled` | Identificador que consume M2. |
| routing key | Propiedad AMQP | `m3.publish.scheduled` | Enrutamiento en el exchange. Es con lo que bindean las colas de M2 y M4. |

El mapeo vive en un solo lugar: `app/infra/events/routing.py`
(`ROUTING_KEYS`). Agregar un tipo fuera de ese catálogo falla **antes** de
tocar el broker, para no publicar un mensaje que no rutea a ninguna cola.

> **Punto abierto de contrato.** El Doc 3 §3.1 incluye `source` y el modelo
> `event_store` del M2 tiene esa columna; el Doc 1 §6.3 lo omite. Nosotros lo
> enviamos. Confirmar con M2/M4 en la reunión de integración: obligatoriedad de
> `source`, regla de `causationId` en eventos raíz, formato/validación de
> `correlationId` y política frente a propiedades adicionales.

## Eventos que publicamos

| `type` | Routing key | Cuándo | Payload |
|---|---|---|---|
| `m3.publish.scheduled` | `m3.publish.scheduled` | Al aceptar `POST /api/publish/schedule` | `contentId`, `scheduleAt`, `timezone`, `ownerId` |
| `m3.publish.completed` | `m3.publish.completed` | Publicación exitosa | `contentId`, `youtubeVideoId`, `publishedAt`, `ownerId` |
| `m3.publish.failed` | `m3.publish.failed` | Fallo definitivo del intento: error no reintentable o intentos agotados (una publicación `failed` puede reintentarse manualmente, US-C7) | `contentId`, `errorCode`, `attempt`, `reason`, `ownerId` |

Ejemplos de payload:

```json
{ "contentId": "c-001", "scheduleAt": "2026-10-22T20:00:00Z", "timezone": "America/Santiago", "ownerId": "3d2a…" }
{ "contentId": "c-001", "youtubeVideoId": "6226af224c1", "publishedAt": "2026-10-22T20:01:00Z", "ownerId": "3d2a…" }
{ "contentId": "c-001", "errorCode": "QUOTA_EXCEEDED", "attempt": 3, "reason": "...", "ownerId": "3d2a…" }
```

Evidencia histórica de la issue #24, con los tipos anteriores a la issue #29:
[`evidencia-owner-id.json`](evidencia-owner-id.json).

### `ownerId`: dueño de la publicación

| | |
|---|---|
| Qué es | `publication.owner_id`: el `sub` del token que programó la publicación (ADR-0009). Con un token de usuario es el `id` de su cuenta, el mismo de `GET /api/auth/me`. Con un token de servicio es su `client_id`, que no corresponde a ninguna cuenta. |
| De dónde sale | Siempre de la fila persistida, nunca del token de la petición en curso. El job del scheduler, que corre sin token, emite el mismo valor que la API. Un reintento manual pedido por un admin o un servicio (US-C7) no cambia el dueño. |
| Cuándo cambia | Nunca. Se fija al programar. |
| Presencia | La clave está siempre en los tres eventos. |
| `null` | Solo en publicaciones anteriores a la migración 0003, que no guardaban dueño. |
| Qué no es | No es un dato personal: no lleva correo ni nombre. |

**Publicaciones sin dueño verificable (`ownerId: null`).** Tratamiento
propuesto al Módulo 4 (issue #24):

- M3 no completa el valor con ningún otro dato. No hay fuente confiable para
  saber quién programó esas filas, así que nunca se atribuyen a otra cuenta.
- El consumidor no las muestra en la Actividad privada de ninguna cuenta. Es lo
  que M4 ya hace con un evento sin dueño verificable.
- Siguen visibles en `GET /api/publish` para los administradores y los
  servicios con `role: publish-reader`, como establece ADR-0011.

**Confianza.** `source` lo declara quien publica. Un consumidor confía en
`ownerId` porque el mensaje llega por las routing keys `m3.publish.*`, y solo
el M3 debería tener credenciales para publicar en ellas. Esa restricción se
configura en RabbitMQ (M2), no en este repositorio.

> **Punto abierto con M2.** Si M2 valida los payloads con
> `additionalProperties: false`, tiene que aceptar `ownerId` antes de que este
> cambio llegue al entorno integrado. Si no, los eventos irían a su DLQ.

`errorCode` solo toma valores de la lista registrada (Doc 1 §6.3). El mapeo de
las respuestas de la YouTube Data API a esos códigos (HTTP + `reason` →
`ErrorCode`) está en `ADR/0008-oauth-youtube-consentimiento-tokens.md`
→ «Mapeo de errores de la YouTube Data API» (US-C3.6), y su prueba de contrato
en `tests/test_youtube_api.py`.

### Reintentos de publicación (US-C5)

No publicamos un evento por cada intento fallido:

- Errores **transitorios** (`PUBLISH_FAILED`, `EVENT_VALIDATION_ERROR`) y la
  cuota agotada (`QUOTA_EXCEEDED`) se **reintentan** hasta
  `PUBLISH_MAX_ATTEMPTS` (3) veces, con espera creciente. Mientras tanto no
  se emite nada; el detalle queda en el log con `correlationId` y en
  `GET /status` (`attempts`, `lastError`).
- `publish.failed` se emite **una sola vez**, cuando el fallo ya es
  definitivo: o el código no es reintentable (`OAUTH_ERROR`, `UNAUTHORIZED`,
  `INVALID_METADATA`, `CONTENT_NOT_FOUND`, `DUPLICATE_CONTENT`,
  `SCHEDULE_CONFLICT`) o se agotaron los intentos.
- `attempt` es el número de intentos consumidos en ese punto: `1` para un
  error definitivo en el primer intento, `PUBLISH_MAX_ATTEMPTS` cuando se
  agota la política, `0` para una publicación vencida que nunca se intentó
  (ADR-0004).

### Reintento manual (US-C7)

`POST /api/publish/{id}/now` devuelve una publicación en `failed` a `pending`
para reintentarla. **No emite ningún evento al aceptarse**: el catálogo no
tiene un evento de reintento y `publish.scheduled` es de la programación
original. El resultado aparece en `publish.completed` o en un nuevo
`publish.failed` cuando el job termina.

- El reintento manual **no reinicia `attempts`**: consume un intento más
  (ADR-0013). Por eso, tras uno o varios reintentos manuales, `attempt` del
  `publish.failed` puede ser mayor que `PUBLISH_MAX_ATTEMPTS`; en esos casos no
  hubo más reintentos automáticos, solo peticiones manuales.
- `correlationId` no cambia: sigue siendo el de la publicación original, así
  que un consumidor que correlaciona por él ve el reintento como parte de la
  misma publicación.
- La `version` sube por cada cambio de estado (incluido el `failed → pending`
  del reintento), sin evento; los huecos de `version` son normales.

El mapeo completo clase ↔ códigos está en `ADR/0006-clasificacion-errores-reintentos.md`.
**Los esquemas no cambian** (Guía §5.4): mismos eventos, mismos campos.

## Transporte AMQP

`EVENT_TRANSPORT=amqp` (default) publica en RabbitMQ. `EVENT_TRANSPORT=log` es
el doble de prueba para desarrollo sin broker y para la suite. Cambiar de uno a
otro es configuración, no código.

### Topología

| Elemento | Valor |
|---|---|
| Exchange | `pubtube.events` (`AMQP_EXCHANGE`), tipo `topic`, **durable** |
| Routing keys | `m3.publish.scheduled`, `m3.publish.completed`, `m3.publish.failed` |
| Colas consumidoras | De M2 (Event Store) y `q.m4.experience` de M4; M3 no las declara |
| Conexión | `AMQP_URL` con host, puerto, vhost y credenciales |
| Mensajes | **Persistentes** (`delivery_mode=2`), `content_type=application/json` |

El exchange se re-declara de forma idempotente al conectar: si M2 ya lo creó
con los mismos parámetros, no pasa nada; si no existe, M3 lo crea durable.

### Propiedades del mensaje

Además del cuerpo (el envelope completo):

| Propiedad AMQP | Valor |
|---|---|
| `message_id` | `envelope.id` |
| `correlation_id` | `envelope.correlationId` (se conserva desde la solicitud HTTP) |
| `type` | `envelope.type` |
| `app_id` | `envelope.source` (`module-3`) |
| `timestamp` | instante de publicación (epoch) |
| `delivery_mode` | `2` (persistente) |

### Publisher confirms y política ante fallos

El canal se abre con `confirm_delivery()` y cada `basic_publish` usa
`mandatory=True`:

- Si el broker **no confirma** el mensaje (`NackError`) o el mensaje **no rutea
  a ninguna cola** (`UnroutableError`, típico si los bindings de M2 no están),
  la publicación se considera fallida. No se registra como publicada.
- Ante un fallo (o una conexión caída) el publicador **descarta el canal, se
  reconecta y reintenta** hasta `AMQP_PUBLISH_RETRIES` veces, con backoff
  lineal (`AMQP_RETRY_BACKOFF_SECONDS`).
- Si aun así no puede publicar, el envelope queda en un **buffer en memoria**
  acotado (`AMQP_PENDING_MAX`) y se registra un **ERROR** con el evento completo
  (`evento_no_publicado`, con `message_id`, routing key, `correlationId` y
  payload). El buffer se reintenta en la siguiente publicación y al apagar.
- El apagado de la aplicación (`lifespan`) cierra el publicador: intenta
  publicar lo pendiente y cierra la conexión.

> **Limitación conocida (ADR-0010).** El buffer es en memoria. Si el proceso
> muere con eventos pendientes, se pierden; cerrar ese hueco requiere un
> patrón outbox transaccional (tabla de salida + relay), fuera del alcance de
> este issue. Lo que sí se garantiza es que la caída del broker **no** deja la
> aplicación irrecuperable (se reconecta sola) y que el fallo **no es
> silencioso** (ERROR con el evento completo).

### Variables de entorno

| Variable | Default | Qué hace |
|---|---|---|
| `EVENT_TRANSPORT` | `amqp` | `amqp` publica en el broker; `log` es el doble de prueba. |
| `AMQP_URL` | `amqp://guest:guest@rabbitmq:5672/` | Host, puerto, vhost y credenciales. El vhost va al final: `amqp://usuario:clave@host:5672/mi-vhost`. Nunca en el repositorio. |
| `AMQP_EXCHANGE` | `pubtube.events` | Exchange `topic` durable. |
| `AMQP_HEARTBEAT_SECONDS` | `30` | Latido de la conexión. |
| `AMQP_PUBLISH_RETRIES` | `3` | Intentos con reconexión antes de bufferizar. |
| `AMQP_RETRY_BACKOFF_SECONDS` | `1.0` | Base del backoff lineal entre intentos. |
| `AMQP_PENDING_MAX` | `100` | Tope del buffer en memoria. |

### Cómo verificarlo

Con `docker compose up`, el módulo publica en el RabbitMQ del compose. En la
consola de administración (<http://localhost:15672>, `guest`/`guest`):

1. **Exchanges** → `pubtube.events` debe existir como `topic` y `durable`.
2. **Queues** → crear una cola de prueba y bindearla a `m3.publish.#`.
3. Programar una publicación (`POST /api/publish/schedule`) y ver el mensaje en
   *Queues → Get messages*: la routing key debe ser `m3.publish.scheduled` y el
   mensaje debe seguir ahí tras reiniciar el broker (persistente).

Prueba automática contra RabbitMQ real (la corre el CI; en local necesita un
broker):

```bash
docker compose up -d rabbitmq
AMQP_URL=amqp://guest:guest@localhost:5672/ RABBITMQ_INTEGRATION=1 \
  pytest tests/test_event_transport.py -m integration -v
```

Sin `RABBITMQ_INTEGRATION=1` la prueba se salta sola; la suite normal usa
`EVENT_TRANSPORT=log` y no necesita broker.

## Eventos que consumimos

| Routing key | Emisor | Estado |
|---|---|---|
| `metadata.updated` | M1 (Equipo A) | **Pendiente como consumidor.** El payload declarado es `contentId, version, title, tags, visibility`. No incluye `description`, que YouTube sí necesita. A acordar con Equipo A. |

> **US-C3.4 — metadatos por REST.** Mientras el consumidor de
> `metadata.updated` no esté implementado, y para no bloquear la publicación
> por el campo `description`, M3 consulta `GET /api/content/{contentId}/metadata`
> en el M1 al momento de publicar. El detalle del contrato, los campos que se
> usan y el pendiente del archivo del video están en
> `docs/contratos/rest.md` → «Integración saliente con Módulo 1».

> El Doc 1 §2.2 dice que M3 "consume `publish.scheduled`". Es un error del
> documento: el catálogo §6.1 y el Doc 3 §2 son claros en que M3 **publica**
> `publish.*` y consume `metadata.*`. No implementamos ese consumidor.

## Identificar y reconciliar publicaciones (ADR-0011)

El dueño ya viaja en el payload (`ownerId`, issue #24). Agregar `publishId`,
`state` y `sequence` está propuesto por §5.4; mientras tanto, un consumidor
(M4) obtiene esos datos de `GET /api/publish` (ver
[`rest.md`](rest.md) → «Historial de publicaciones»).

### De un evento a su publicación y su dueño

Un contenido tiene a lo sumo **una** publicación activa (`pending` o
`publishing`) y todos los eventos de una publicación llevan su
`correlationId`. Por eso `payload.contentId` + `correlationId` del envelope
identifican la publicación:

```http
GET /api/publish?contentId=<payload.contentId>&correlationId=<correlationId>
Authorization: Bearer <token de servicio con role publish-reader>
```

La respuesta trae `publishId`, `ownerId`, `state` y `version`. El `ownerId` de
la API y el del payload son el mismo valor. Si trae más de
una fila (un cliente reutilizó el mismo `X-Correlation-Id` para el mismo
contenido), corresponde la de `createdAt` anterior más cercana al `timestamp`
del evento.

### Reglas

| Caso | Cómo se resuelve |
|---|---|
| Evento repetido | Deduplicar por `envelope.id` (también viaja como `message_id` AMQP). Un reenvío desde el buffer de M3 conserva el `id`. |
| Eventos fuera de orden | Cada publicación emite un solo `publish.scheduled`. Sin reintento manual hay a lo sumo **un** evento final (`publish.completed` o `publish.failed`); con el reintento manual de US-C7 una publicación `failed` puede volver a `pending` y emitir después `publish.completed` o un nuevo `publish.failed`. El estado actual lo manda la `version` más alta de la API, no el último evento. Un `scheduled` que llega después de un final no cambia la proyección. |
| Estado actual | Vale la `version` más alta de la API. El orden nunca se decide por la hora de recepción. |
| Varios intentos | Los reintentos automáticos y manuales no emiten eventos. `publish.failed.attempt` dice cuántos intentos se consumieron; la API muestra `attempts` en cualquier momento. |
| Huecos de `version` | Normales: `publishing` y los reintentos suben la versión sin emitir evento. |
| Reprogramación | No existe. Para cambiar la hora se cancela y se programa de nuevo, y eso crea otro `publishId`. |
| Cancelación | `cancelled` es un estado final, pero hoy no tiene endpoint ni evento (US-C2). Cuando exista, se verá en la API como `state: cancelled`. |
| Cambio de dueño | No se permite: `ownerId` se fija al programar. |
| Publicaciones borradas | No existen: ningún flujo borra filas y los estados finales quedan en el historial. No hace falta detectar borrados. |
| Publicaciones anteriores a M4 o perdidas en una caída | Sincronizar desde el último corte guardado (o desde el principio) y aplicar cada fila si su `version` es mayor que la de la proyección. Ver la sección siguiente. |

### Proyección del consumidor y punto de corte (issue #23, ADR-0014)

El `nextCursor` de `GET /api/publish` es el punto de corte (watermark) de la
proyección: ningún cambio sin entregar queda antes de él, aunque haya
escrituras concurrentes. M3 publica cada evento **después** del commit de su
cambio. Por eso, cuando un evento llega, una sincronización desde el último
corte ya trae ese cambio o uno posterior. El evento no necesita traer
`version`: alcanza con usarlo como aviso.

Con el cliente `module-4` (`role: publish-reader`):

1. **Arranque.** Declarar y enlazar la cola a `m3.publish.#` antes de leer
   el historial, así los eventos que lleguen mientras tanto quedan
   esperando. Después recorrer `GET /api/publish` desde el principio hasta
   `hasMore: false`.
2. **Aplicar una fila.** Upsert por `publishId`, solo si su `version` es
   mayor que la guardada. Guardar el `nextCursor` en la **misma transacción**
   que las filas. Si el proceso se cae a mitad de camino, retoma desde el
   último corte confirmado y lo repetido se descarta por `version`.
3. **Por cada evento.** Deduplicar por `envelope.id`. Para la Actividad
   alcanzan el `ownerId` y el `type` del evento. Para el estado, sincronizar
   desde el corte guardado (una página o más). Varios eventos seguidos se
   pueden resolver con una sola sincronización.
4. **Pasada periódica.** Sincronizar desde el corte cada tanto (por ejemplo,
   cada minuto) cubre los eventos que no llegaron: broker caído, cola
   borrada o un cambio que no emite evento (`publishing`, reintentos,
   `cancelled`).

Sin filtros (o solo con `ownerId`), el resultado es completo: al terminar
una sincronización, la proyección tiene cada publicación con su `version`
actual. Se verificó contra PostgreSQL y RabbitMQ reales, procesando cada
evento con una sincronización: 9 de 9 eventos reflejados y una proyección
idéntica a la base ([`pruebas-issue-23.md`](../pruebas-issue-23.md)).

## Integración y despliegue

- **M2/M4:** necesitan el exchange `pubtube.events` con bindings `m3.publish.#`
  (o por key exacta) y consumir con las routing keys de la tabla de arriba.
- **Red de Compose:** el contenedor de M3 resuelve `rabbitmq` por el nombre del
  servicio y usa el puerto `5672`. Para que M4 consuma, el `module3-api` debe
  estar en la red interna de M2 (`module2-internal`) o M2/M4 en la de M3;
  coordinar con M4 antes del despliegue integrado.
- **Credenciales:** viven en `.env` (`AMQP_URL`), nunca en el repositorio. El
  compose usa `guest`/`guest` solo para desarrollo local.

> **Pendiente de coordinación (no resuelto en este repo):** confirmar con M2 el
> exchange, los bindings y las credenciales definitivas, y con M4 la red del
> compose y la prueba del canal interno. Este issue deja el transporte y las
> routing keys listos de lado de M3.
