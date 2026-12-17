# ADR-0011 — Historial de publicaciones y versión para la reconciliación del M4

## Estado

Aceptada · 2026-12-13 · Sprint 3

Complementa a ADR-0009 (dueño de cada publicación) y ADR-0010 (transporte AMQP).
No cambia el envelope ni los payloads de `publish.*`.

## Contexto

El Módulo 4 pidió (mensaje del 2026-12-12) lo necesario para mostrar datos
reales en el dashboard, avisar al usuario correcto y reconstruir el historial:

1. identificar en cada transición la publicación (`publishId`), su dueño y su
   orden (versión o secuencia);
2. una consulta autenticada de publicaciones anteriores, incluidas las que
   existían antes de que M4 consumiera eventos o que se perdieron durante una
   caída, sin que M4 pueda leer datos de terceros;
3. reglas de reconciliación entre su proyección y el estado de M3.

Agregar campos a los payloads es un cambio de contrato con M2, que valida y
guarda los eventos (Guía §5.4: propuesta escrita, aviso de 3 días, acuerdo en
la reunión de integración). Esperar ese acuerdo bloquea a M4 más de lo que
podemos permitirnos este sprint.

Dos hechos del modelo actual permiten avanzar sin tocar el payload:

- **Un contenido tiene a lo sumo una publicación activa** (`pending` o
  `publishing`), sin importar el dueño (`_assert_no_active_schedule`). Todo
  evento `publish.*` se emite mientras su publicación es la activa de ese
  `contentId`.
- **Todos los eventos de una publicación llevan su `correlationId`**, guardado
  en la fila desde que se programa.

## Alternativas consideradas

1. **Agregar `publishId`, `ownerId`, `status` y `sequence` al payload ya.**
   Es lo que pidió M4 y lo correcto a mediano plazo, pero depende de M2.
   Queda propuesto por §5.4, en paralelo.
2. **Poner esos datos en cabeceras AMQP.** No toca el cuerpo, pero si M2
   reenvía o reconstruye los mensajes las cabeceras se pierden, y M4 no tendría
   cómo saberlo. Descartada como contrato; se puede agregar como ayuda.
3. **Historial por REST con versión por fila.** Solo depende de M3. M4 resuelve
   cada evento a su publicación con `contentId` + `correlationId` y reconcilia
   comparando versiones. Elegida.
4. **Paginación por offset.** Simple, pero las filas cambian mientras se
   recorren: un cambio de estado puede hacer que se repita o se saltee una fila.
   Descartada.

## Decisión

Alternativa 3:

- **`publication.version`** (migración 0005): empieza en 1 al programar y
  `transition_conditionally()` la incrementa en el mismo `UPDATE` condicional
  que cambia el estado, así dos ejecuciones no pueden escribir la misma versión.
  Como toda escritura de estado pasa por ahí (US-C6), cuenta todos los cambios,
  también los reintentos (`publishing → pending`) que no emiten evento. Las
  filas anteriores a la migración quedan en 1.
- **`GET /api/publish`**, ordenado por `(updatedAt, publishId)`, con cursor
  opaco por clave y filtros `from`/`to` (sobre `updatedAt`), `state`,
  `contentId`, `correlationId` y `ownerId`. Una fila que cambia después de
  entregada vuelve a aparecer más adelante con su versión nueva; ninguna se
  saltea. El mismo cursor sirve para paginar y para retomar la siguiente
  reconciliación.
  **Reemplazado por ADR-0014 (issue #23):** el orden por `updatedAt` podía
  saltearse un cambio confirmado fuera de orden. Ahora se ordena por el turno
  en que se confirmó cada cambio, y los cursores viejos se siguen aceptando.
- **`version` también en `GET /api/publish/{id}/status`**, como campo nuevo de
  la respuesta.
- **Alcance del listado:**

  | Token | Ve |
  |---|---|
  | `kind: user` | Solo lo suyo. `ownerId` puede reducir, no ampliar. |
  | `kind: user` con `role: admin` | Todo |
  | `kind: service` con `role: publish-reader` o `admin` | Todo (M4 reconstruye su proyección y aplica su propia autorización por destinatario) |
  | Cualquier otro `kind: service` | `403 UNAUTHORIZED` |

  `/status` conserva el alcance de ADR-0009: ahí se consulta una publicación
  cuyo id ya se conoce, mientras que el listado entrega datos de todos.
- **`ownerId`** es el `sub` del token que programó la publicación. Nunca viene
  del cuerpo de la petición y no cambia después.

## Consecuencias

- M4 puede conectarse hoy: resuelve el dueño de cada evento contra la API y
  recupera lo anterior o lo perdido con el cursor.
- Resolver un evento le cuesta a M4 una llamada REST (o una por lote) mientras
  el payload no traiga `publishId` y `ownerId`. Cuando §5.4 se apruebe, esos
  campos y `sequence` (= `version`) se agregan al payload y la consulta queda
  solo para reconciliar.
- **Actualización (issue #24):** `ownerId` ya viaja en los tres payloads, a
  pedido del M4, que sin él no podía ubicar los eventos en la Actividad de su
  dueño. Es el mismo valor que entrega la API y vale `null` en las
  publicaciones sin dueño. `publishId` y `sequence` siguen en la propuesta
  §5.4. Contrato: `docs/contratos/eventos.md`, versión 3.
- **Actualización (issue #23, ADR-0014):** el cursor ahora es un punto de
  corte estable. Ningún cambio sin entregar queda antes de `nextCursor`,
  aunque haya escrituras concurrentes. El M4 lo usa como watermark de su
  proyección.
- Mientras el payload no traiga la versión, el orden entre eventos de una
  misma publicación se deduce del tipo: cada publicación emite un solo
  `publish.scheduled` y a lo sumo un evento final (`completed` o `failed`,
  nunca los dos). El final siempre gana. La `version` de la API cuenta
  también los cambios que no emiten evento (`publishing`, reintentos), así
  que tendrá saltos respecto de los eventos recibidos, y eso es normal.
- **Actualización (ADR-0013, US-C7):** con el reintento manual una publicación
  `failed` puede volver a `pending` y emitir después `publish.completed` o un
  nuevo `publish.failed`. Para esas publicaciones la deducción por tipo ya no
  alcanza: el estado actual se resuelve con la `version` más alta de la API,
  como en el punto anterior.
- Si un cliente reutiliza el mismo `X-Correlation-Id` para el mismo contenido
  en dos programaciones distintas, la búsqueda por `contentId` +
  `correlationId` devuelve más de una fila. M4 elige la que estaba activa en el
  `timestamp` del evento (la de `createdAt` anterior más cercana).
- Las publicaciones anteriores a la migración 0003 tienen `ownerId: null` y
  solo las ven los servicios lectores y los administradores.
- M4 necesita un cliente en `AUTH_CLIENTS` con `role: publish-reader`
  (`scripts/generar_cliente.py --client-id module-4 --role publish-reader`), y
  el gateway tiene que enrutar `GET /api/publish`.
