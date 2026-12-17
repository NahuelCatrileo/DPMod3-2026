# Informe de pruebas — issue #23: historial de publicaciones para el Dashboard

2026-12-17 · Módulo 3 (Equipo C) · Pedido del Módulo 4 · Rama `feat/ISSUE-23-historial-watermark`

## Qué pidió el M4

En una prueba E2E local, el Dashboard mostró **1 programada** pero la tabla
de detalle quedó vacía. El historial de M3 respondió `200`. El M4 pidió
confirmar el contrato de `GET /api/publish`: versión, JWT y permisos,
`ownerId`, campos, estados, fechas y paginación, y de dónde sale el título.
En un comentario agregó un requisito para su proyección en PostgreSQL: un
listado completo y consistente en varias páginas, con un punto de corte
estable que se pueda coordinar con la `version` y con RabbitMQ. Pidió
validarlo con una publicación que cambia de estado entre dos páginas.

## Respuestas

| Pregunta | Respuesta | Detalle |
|---|---|---|
| Versión que expone `GET /api/publish` | Está en `dev` desde la PR #20 (merge `4bfc298`, 2026-12-13, migración 0005). El punto de corte estable llega con `f98e938` (esta rama, migración 0006). `main` sigue en el Sprint 1: la rama de integración es `dev`. | [ADR-0011](../ADR/0011-historial-y-version-para-reconciliacion.md), [ADR-0014](../ADR/0014-cursor-por-turno-de-cambio-confirmado.md) |
| JWT y permisos | Para el Dashboard de una persona alcanza con su JWT (el que reenvía el gateway): ve solo lo suyo. Para la proyección, el cliente `module-4` con `role: publish-reader` ve todo y filtra por `ownerId`. Otro servicio recibe `403`. | [rest.md → «Qué token usar»](contratos/rest.md#qué-token-usar) |
| Historial de otra cuenta | `ownerId=<otra cuenta>` con token de usuario responde `200` con `{"items": [], "nextCursor": null, "hasMore": false}`. `ownerId` reduce, nunca amplía. | Paso 2 de la verificación |
| Campos, estados y fechas | Los trece campos son parte del contrato. Los ocho que nombra el issue existen y tienen semántica fija. Todas las fechas van en UTC con `Z`. | [rest.md → «Campos de cada fila»](contratos/rest.md#campos-de-cada-fila) |
| Paginación | `limit` (1–200, por defecto 50), `cursor` = `nextCursor` anterior, `hasMore`. Una página vacía devuelve el mismo cursor. | [rest.md → «Paginación y punto de corte»](contratos/rest.md#paginación-y-punto-de-corte-adr-0014) |
| Título | M3 no lo guarda. Se pide a M1 con el `contentId`: `GET /api/content/{contentId}/metadata` → `metadata.title`. | [rest.md → «Campos de cada fila»](contratos/rest.md#campos-de-cada-fila) |
| ¿El contrato garantizaba un listado completo con un punto de corte? | **No.** El cursor `(updatedAt, publishId)` podía saltearse un cambio que confirmaba fuera de orden. Se reprodujo contra PostgreSQL con el código de `dev`. **Ahora sí:** `nextCursor` es el punto de corte, y ningún cambio sin entregar queda antes de él. | ADR-0014 |
| Coordinación con la versión y RabbitMQ | M3 publica cada evento después del commit. Al recibir un evento, el M4 sincroniza desde su corte guardado y obtiene ese cambio o uno posterior. Aplica cada fila si su `version` es mayor. | [eventos.md → «Proyección del consumidor y punto de corte»](contratos/eventos.md#proyección-del-consumidor-y-punto-de-corte-issue-23-adr-0014) |
| Eliminaciones | No existen. Ningún flujo borra filas de `publication` y `owner_id` no tiene una clave foránea que las borre en cascada. Se comprobó `n_tup_del = 0` en todo el flujo. | Paso 7 de la verificación |

## Qué cambió

| Dónde | Cambio |
|---|---|
| `alembic/versions/0006_publication_change_seq.py` | Tabla `publication_change_counter` (una fila) y columna `publication.change_seq` con índice único. Las filas existentes se numeran en el orden `(updated_at, id)`. |
| `app/infra/models.py` | `next_change_seq()` incrementa el contador con `UPDATE … RETURNING`. Los eventos de mapper `before_insert` y `before_update` le dan turno a toda escritura por el ORM. |
| `app/services/transitions.py` | `transition_conditionally()` pide turno antes del `UPDATE` condicional y en la misma transacción. `updatedAt` se toma después. |
| `app/services/history.py` | Ordena y pagina por `change_seq`. El cursor es `{"s": turno}` en base64. Uno anterior, `(updatedAt, publishId)`, se traduce sin perder filas. |
| Contrato | `docs/contratos/rest.md`, `eventos.md`, `openapi.json` y `docs/integracion-m4-publicaciones.md`. La respuesta, los campos, los filtros y los permisos no cambian. |

## Resultados

### Suite unitaria

`pytest`: **547 pasan**, 3 omitidas (las dos pruebas contra RabbitMQ real y
la del canal real de YouTube). `ruff check app tests scripts` sin hallazgos.
Cobertura: `app/services/history.py` 99 %, `app/services/transitions.py` y
`app/infra/models.py` 100 %.

Pruebas nuevas en `tests/test_history_watermark.py`:

- **Regresión del issue:** un cambio confirma con un `updatedAt` anterior al
  de una fila ya entregada y aun así aparece desde el corte. Con el código de
  `dev` esta prueba **falla**: devuelve `[]` en vez del cambio. Se comprobó
  corriéndola contra `origin/dev`.
- Un lector no avanza más allá de un cambio que tiene turno y todavía no
  confirmó (dos hilos, commit demorado).
- Una publicación ya entregada y otra todavía no cambian entre la página 1 y
  la 2. Las dos aparecen una sola vez y con su última versión, y la
  proyección queda igual a la base.
- Página vacía con el mismo corte y `null` sin resultados ni cursor.
- Turnos crecientes con cada cambio; inserciones y cambios por el ORM
  también toman turno; una transición perdida (US-C6) no mueve la fila.
- Un cursor anterior al issue se acepta, retoma sin perder filas y devuelve
  uno nuevo.

En `tests/test_migraciones.py`, la 0006 numera las filas existentes en el
orden del listado, deja el contador en el último turno y se puede revertir.
En `tests/test_publish_history.py` se agregaron cinco cursores inválidos más
(turno negativo, de texto o booleano, lista y cursor viejo sin zona).

### De extremo a extremo (PostgreSQL 16, RabbitMQ 3, scheduler real)

`bash scripts/verificacion_issue23/run.sh` con el código de `f98e938`:
**56 chequeos, 0 fallas**. El ejemplo anonimizado quedó en
[`contratos/evidencia-historial.json`](contratos/evidencia-historial.json).

1. Dos cuentas reales (registro, login, `GET /api/auth/me`), `module-4` con
   `publish-reader`, `module-1` sin ese rol y una cola enlazada a
   `m3.publish.#`.
2. **Validación para cerrar:** la cuenta A programa por la API, con los
   mismos endpoints que usa la UI. La publicación aparece una vez en su
   historial, con los trece campos y `ownerId` igual a su `id`; `pending`,
   `version 1`, `attempts 0`; `scheduleAt` igual al pedido y en UTC con `Z`.
   **No aparece en el historial de la cuenta B**, ni cuando B pide
   `ownerId` de A (`200` con la lista vacía), y B recibe `404` en su
   `/status`. `module-4` la encuentra por `contentId` + `correlationId` con
   su dueño. `module-1` recibe `403 UNAUTHORIZED` y sin token, `401`.
3. Paginación con cinco publicaciones y `limit=2`: tres páginas,
   `hasMore` true, true, false, sin repetidos. La página vacía devuelve el
   mismo cursor. Un cursor alterado, `limit=0` y `limit=201` responden `422`.
4. **Cambio entre páginas:** X (en 3 s) e Y (en 5 s). La página 1
   (`limit=1`) entrega X pendiente. El scheduler publica las dos. Desde ese
   cursor, Y aparece una sola vez, ya `published` con `version 3`, y X
   reaparece con `version 3`.
5. **Proyección guiada por eventos:** por cada evento de RabbitMQ se
   sincroniza desde el último corte. Los 9 eventos quedaron reflejados y al
   final la proyección es igual a la base (7 filas, misma `version`).
6. **Carrera:** P toma turno (`pending → cancelled`) y demora su commit.
   Mientras tanto, B programa Q y el M4 lee desde su corte. Q espera a P,
   el M4 no avanza y, cuando P confirma, las dos aparecen desde el corte.
7. **Eliminaciones:** `n_tup_del = 0` en `publication` (9 inserciones y 5
   cambios en todo el flujo).

### La misma carrera con el código de `dev`

`M3_REF=origin/dev SOLO_CARRERA=1 bash scripts/verificacion_issue23/run.sh`
(`ee74677`): **1 falla de 12.** Q confirma antes que P, el M4 avanza su
cursor hasta Q y el `cancelled` de P no aparece nunca:
`FALLA el cambio de P, confirmado después, aparece desde el corte (no se saltea) -> []`.
Es el caso que el M4 pidió descartar: con el contrato anterior, su
proyección podía quedar con un estado viejo para siempre.

## Cómo reproducir

```bash
docker compose --profile tools run --rm tests            # suite unitaria
bash scripts/verificacion_issue23/run.sh                 # extremo a extremo
M3_REF=origin/dev SOLO_CARRERA=1 \
  bash scripts/verificacion_issue23/run.sh               # la falla anterior
```

## Qué queda fuera del M3

- **Tabla vacía del Dashboard:** el M3 ya devolvía la fila. Falta que el M4
  incluya `data.items` en `GET /api/dashboard` y que la UI los muestre, con
  el título pedido a M1.
- **Proyección del M4 (M4 #33):** seguir el procedimiento de
  `eventos.md` y guardar el `nextCursor` en la misma transacción que las
  filas.
- **E2E desde la UI:** cuando el M4 y la UI entreguen filas, hay que
  programar desde la UI y verificar el detalle del Dashboard con dos
  cuentas. Del lado del M3, el paso 2 ya cubre el mismo recorrido por HTTP.
- **Despliegue:** la migración 0006 corre sola al arrancar
  (`alembic upgrade head`). Después del despliegue, conviene que el M4 haga
  una sincronización completa desde el principio. Sus cursores viejos siguen
  sirviendo, pero no recuperan un cambio que ya se haya perdido antes.
