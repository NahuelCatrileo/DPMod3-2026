# ADR-0014 — Cursor del historial por turno de cambio confirmado

## Estado

Propuesta · 2026-12-17 · Sprint 4 · Issue #23

Reemplaza el orden y el cursor de `GET /api/publish` que fijó ADR-0011.
No cambia la respuesta (`items`, `nextCursor`, `hasMore`), los campos de cada
fila, los filtros ni los permisos. No toca los eventos.

## Contexto

En el issue #23 el Módulo 4 pidió confirmar el contrato del historial y
agregó un requisito para su proyección en PostgreSQL: un listado completo y
consistente por propietario en varias páginas, con un punto de corte estable
(watermark) que se pueda coordinar con la `version` de la publicación y con
los mensajes de RabbitMQ.

ADR-0011 ordenaba por `(updatedAt, publishId)` y prometía que ninguna fila se
saltea, porque un cambio solo puede mover una fila hacia adelante. Eso es
cierto si los cambios se confirman en el mismo orden que sus `updatedAt`, y
no siempre pasa:

1. La escritura A toma `updatedAt = t1` (en Python, antes del `UPDATE`).
2. La escritura B, sobre otra fila, toma `t2 > t1` y confirma primero. Las
   dos corren a la vez: el request HTTP, los hilos del scheduler y la
   reconciliación periódica escriben en paralelo.
3. El M4 lee, recibe la fila de B y su cursor queda en `(t2, B)`.
4. A confirma con `t1 < t2`. Desde ese cursor nunca vuelve a aparecer.

Si A era el paso a `published` o `failed`, la proyección del M4 queda con un
estado viejo para siempre, porque esos estados son finales. Se reprodujo
contra PostgreSQL 16 con el código de `dev` (`ee74677`):
`M3_REF=origin/dev SOLO_CARRERA=1 bash scripts/verificacion_issue23/run.sh`
termina en `FALLA el cambio de P, confirmado después, aparece desde el corte`.
La ventana es de milisegundos, pero un sistema que reconstruye estado no
puede depender de que no ocurra.

## Alternativas consideradas

1. **Margen de seguridad sobre `updatedAt`.** Entregar solo lo anterior a
   `now() - N s`. No exige migración, pero agrega demora a todo y no garantiza
   nada: una escritura que espera un bloqueo puede tardar más que N.
2. **Secuencia de PostgreSQL (`nextval`).** El número se reparte al pedirlo y
   no al confirmar, así que tiene el mismo problema. Además, SQLite (los
   tests) no tiene secuencias.
3. **Identificadores de transacción (`xmin`, `pg_snapshot_xmin`).** Es
   correcto, pero solo existe en PostgreSQL. Las pruebas en SQLite no podrían
   cubrirlo y el cursor quedaría atado a detalles internos del motor.
4. **Contador en una fila con bloqueo hasta el commit.** Cada escritura de
   `publication` incrementa una fila única en su propia transacción y guarda
   el valor en la fila que cambia. El bloqueo de esa fila dura hasta el
   commit, así que la siguiente escritura espera. Funciona igual en
   PostgreSQL y en SQLite. A cambio, las escrituras de publicaciones se
   ordenan de a una. Elegida.

## Decisión

Alternativa 4 (migración `0006`):

- **`publication_change_counter`**, una sola fila (`id = 1`).
  `next_change_seq()` (`app/infra/models.py`) la incrementa con
  `UPDATE … RETURNING`.
- **`publication.change_seq`** (BIGINT, índice único): el turno del último
  cambio de la fila. Lo toman:
  - `transition_conditionally()` (US-C6), antes del `UPDATE` condicional y
    en la misma transacción. `updatedAt` se calcula después del turno;
  - los eventos de mapper `before_insert` y `before_update`, para la
    creación (`schedule_publication`) y cualquier cambio hecho por el ORM.

  El turno siempre se pide antes de escribir la publicación, así que todas
  las transacciones toman los bloqueos en el mismo orden y no pueden trabarse.
  Una transición perdida o una transacción revertida deja un hueco en el
  contador, que no afecta al cursor.
- **`GET /api/publish` ordena por `change_seq`** y el cursor es
  `{"s": <turno de la última fila>}` en base64 (sigue siendo opaco). Una
  página vacía devuelve el mismo cursor.
- **Cursores viejos:** uno `(updatedAt, publishId)` se sigue aceptando. Se
  traduce al menor turno de las filas posteriores a él, menos uno, en una
  sola consulta. Puede repetir filas, nunca omitirlas, y la respuesta ya
  devuelve un cursor nuevo.
- **Migración de datos:** las filas existentes reciben turno en el orden
  `(updated_at, id)`, el mismo que tenía el listado, y el contador arranca en
  el último. El índice `(updated_at, id)` se mantiene para `from`/`to`.

### Garantía que se promete

Al leer, todo cambio todavía no confirmado tiene un turno mayor que todos los
visibles. Una transacción con turno retiene la fila del contador hasta su
commit, y la siguiente no puede tomar turno hasta entonces. Por eso:

- lo visible es siempre un prefijo de los turnos, y `nextCursor` es un punto
  de corte estable: nada que falte por entregar queda antes de él;
- una fila aparece una vez por recorrido, con su último estado, y si cambia
  después de entregada vuelve a aparecer con su `version` nueva;
- como M3 publica cada evento después del commit de su cambio, cuando un
  evento llega al M4, una sincronización desde su último corte ya trae ese
  cambio o uno posterior.

## Consecuencias

- El M4 puede reconstruir su proyección sin omitir cambios: arranque,
  sincronización incremental por evento y una pasada periódica desde el corte
  guardado. Procedimiento en `docs/contratos/eventos.md` → «Proyección del
  consumidor y punto de corte».
- `items` ya no viene ordenado por `updatedAt`, sino por orden de
  confirmación. Solo se diferencian cuando dos escrituras se cruzan o si el
  reloj retrocede. `from`/`to` siguen filtrando por `updatedAt`.
- Las escrituras de publicaciones se hacen de a una. Cada transacción retiene
  el contador durante un `UPDATE` y su commit (milisegundos). Con el volumen
  de PubTube no se nota. Si algún día pesara, se puede reemplazar por la
  alternativa 3 sin cambiar el contrato, porque el cursor es opaco.
- Un `UPDATE` manual sobre `publication` que no pida turno (por ejemplo,
  desde `psql`) no aparece en el historial. Todo cambio tiene que pasar por
  `transition_conditionally()` o por el ORM.
- No hay eliminaciones: ningún flujo borra filas de `publication` y `owner_id`
  no tiene clave foránea que las borre en cascada. Si un día se agregan, se
  harán como un estado final (como `cancelled`), que toma turno y llega por el
  mismo cursor, y no como un `DELETE`.
- Pruebas: `tests/test_history_watermark.py` y
  `scripts/verificacion_issue23/` (informe en `docs/pruebas-issue-23.md`).
