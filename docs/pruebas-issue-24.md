# Informe de pruebas — issue #24: `ownerId` en los eventos de publicación

2026-12-17 · Módulo 3 (Equipo C) · Pedido del Módulo 4 · Rama `feat/ISSUE-24-owner-id-eventos`

## Qué pidió el M4

En una prueba E2E local, M4 recibió `publish.scheduled` desde RabbitMQ y lo
descartó con `rabbitmq event ignored because owner is unverified`, porque el
payload no traía el dueño. El issue pide incluir `payload.ownerId` en los
eventos programado, completado y fallido, tomado del dueño persistido en la
publicación. Pide también acordar qué pasa con las publicaciones antiguas sin
dueño, sin atribuirlas a otra cuenta.

## Qué cambió

| Dónde | Cambio |
|---|---|
| `app/infra/events/envelope.py` | Los tres constructores de payload reciben `owner_id` como argumento obligatorio y lo emiten como `ownerId`. La clave siempre está presente; vale `null` si no hay dueño. |
| `app/services/scheduling.py` | `publish.scheduled` lleva `publication.owner_id`, el `sub` del token, ya guardado en la fila. |
| `app/services/publishing.py` | `publish.completed` y `publish.failed` del job del scheduler leen `owner_id` de la fila que acaba de refrescar la transición. |
| `app/services/recovery.py` | El `publish.failed` de la reconciliación (vencidas e interrumpidas) también lleva el dueño de la fila. |
| Contrato | `docs/contratos/eventos.md` pasa a la versión 3. El `version` del envelope sigue en `1` y las routing keys no cambian. |

**Publicaciones sin dueño verificable.** Son las anteriores a la migración
0003. Emiten `ownerId: null`. M3 no completa el valor con ningún otro dato, así
que nunca se atribuyen a otra cuenta. La propuesta para M4 es no mostrarlas en
la Actividad de ninguna cuenta, que es lo que ya hace con un evento sin dueño.
Siguen visibles en `GET /api/publish` para admin y `publish-reader`.

## Resultados

### Suite unitaria

`pytest`: **529 pasan**, 3 omitidas (las dos pruebas contra RabbitMQ real y la
del canal real de YouTube), con 97 % de cobertura. `ruff check app tests scripts`
sin hallazgos.

Pruebas nuevas en `tests/test_event_owner.py` y en `tests/test_reconciliacion.py`:

- Los tres constructores emiten `ownerId`. Con `None`, la clave viaja como
  `null`. Llamarlos sin `owner_id` falla, así que un nuevo punto de emisión no
  puede olvidarlo.
- `publish.scheduled` lleva el `sub` del token que programó, igual al
  persistido.
- El job del scheduler, que corre sin token, emite `completed` y `failed` con
  el dueño persistido. Las routing keys y el `correlationId` no cambian.
- Un `failed` por intentos agotados (tres jobs) conserva el dueño.
- Un reintento manual pedido por un servicio o por un admin (US-C7) no cambia
  el dueño del evento siguiente.
- Con dos cuentas a la vez, ningún evento de una lleva el id de la otra.
- Una publicación programada por un servicio lleva su `client_id`.
- Una fila sin dueño emite `ownerId: null`, aunque en el mismo ciclo haya una
  publicación de otra cuenta.
- Reconciliación: la vencida con y sin dueño y la interrumpida sin intentos
  emiten el dueño de la fila, o `null`.

Las pruebas nuevas **fallan sin el cambio** en `app/` (se comprobó con
`git stash` de `app/`) y pasan con él. También se actualizaron las pruebas de
contrato que fijaban los campos exactos del payload: `test_schedule_api.py`,
`test_publishing_job.py`, `test_youtube_api.py` y `test_youtube_publisher.py`.

### Integración con RabbitMQ real

`tests/test_event_owner.py::test_rabbitmq_real_owner_id_de_los_tres_eventos`
usa el publicador AMQP real. Programa por la API cuatro publicaciones de dos
cuentas, dos que se publican y dos que fallan con el publicador simulado, y
lee los 8 mensajes de una cola enlazada a `m3.publish.#`. En cada mensaje
compara la routing key, el `correlationId` (cuerpo y propiedad AMQP) y el
`ownerId` con la fila persistida. **Pasa** contra `rabbitmq:3-alpine`. El CI la
corre en el paso «Integration tests (RabbitMQ)».

```bash
RABBITMQ_INTEGRATION=1 AMQP_URL=amqp://guest:guest@localhost:5672/ \
  pytest tests/test_event_transport.py tests/test_event_owner.py -m integration -v
```

### Extremo a extremo con el M3 desplegado

```bash
bash scripts/verificacion_issue24/run.sh
```

Levanta PostgreSQL 16, RabbitMQ 3 y el M3 de este working tree, con el
scheduler real, AMQP y el publicador simulado. Este falla con `OAUTH_ERROR` en
la mitad de los `contentId`, siempre en los mismos, así que el script elige
cuáles se publican y cuáles fallan. Resultado: **83 chequeos, 0 fallas**.

| Chequeo | Resultado |
|---|---|
| Registro y login de `ana` y `beto`; token de `module-4` (`publish-reader`) | OK |
| `ana` programa una que se publica, una que falla y una lejana; `beto`, una que se publica y una que falla | OK (5 × 202) |
| Dos filas sin dueño en la base: una sin job, que la reconciliación periódica reprograma y se publica, y otra vencida, que la reconciliación marca `failed` | OK |
| Llegan los 11 eventos esperados a una cola `m3.publish.#`: 5 `scheduled`, 3 `completed` y 3 `failed` | OK |
| En cada evento: routing key `m3.<type>`, `correlationId` enviado = cuerpo = propiedad AMQP, envelope v1 de `module-3` y `message_id` = `id` | OK (11 de 11) |
| En cada evento: `payload.ownerId` presente, igual al `owner_id` de la fila en PostgreSQL y al `ownerId` de `GET /api/publish` | OK (11 de 11) |
| Actividad armada como M4 (eventos de `module-3` por `ownerId`): `ana` ve solo lo suyo y nada de `beto`, y al revés | OK |
| Las dos publicaciones sin dueño salen con `ownerId: null` y no aparecen en ninguna Actividad | OK |

Los envelopes anonimizados (un ejemplo por tipo, con y sin dueño) están en
[`contratos/evidencia-owner-id.json`](contratos/evidencia-owner-id.json).

**Regresión.** `bash scripts/verificacion_m4/run.sh`
([`pruebas-contrato-m4.md`](pruebas-contrato-m4.md)) sigue pasando completo
con este cambio.

## Qué no se probó

- **La UI y el consumidor reales del M4.** La Actividad se simuló con la misma
  regla que describe el issue. Falta que el Equipo D repita su E2E (programar
  desde la UI, un caso exitoso y uno fallido, y una segunda cuenta) contra esta
  rama, con M4 configurado para confiar en `module-3`.
- **La validación del M2.** Si M2 valida los payloads con
  `additionalProperties: false`, tiene que aceptar `ownerId` antes del
  despliegue integrado.
