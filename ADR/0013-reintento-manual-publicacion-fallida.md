# ADR-0013 — Reintento manual de una publicación fallida (US-C7)

## Estado

Aceptada · 2026-12-16 · Sprint 4

Complementa a ADR-0006 (reintentos automáticos), ADR-0009 (dueño de la
publicación) y ADR-0011 (versión y reconciliación). Agrega la transición
`failed → pending` a la matriz de US-C6 y el endpoint `POST
/api/publish/{id}/now`.

## Contexto

US-C6 dejó `failed` como estado terminal a propósito: el reintento manual
pertenecía a US-C7 (Could, Sprint 4). En la matriz quedó declarada
`failed → publishing` desde el Sprint 1, pero ningún camino productivo la usa:
el job handler (`_claim`) solo actúa si la publicación está en `pending`.

US-C5 ya resuelve los fallos transitorios **antes** de llegar a `failed`
(`publishing → pending` con backoff). Lo que falta es el caso en que la
publicación llegó a `failed` —error definitivo o intentos agotados— y el
creador quiere recuperarse sin recrear la publicación. El contrato REST ya
reservaba `POST /api/publish/{id}/now` para eso.

Decisiones a tomar: qué transición usar, si se ejecuta en el request o vía
scheduler, si se reinicia `attempts`, si se emite algún evento y cómo se
registra el intento para la traza.

## Alternativas consideradas

1. **`failed → publishing` directo y ejecutar en el request.** Reutiliza una
   transición existente, pero salta `_claim` (la guarda de idempotencia),
   bloquea la petición HTTP durante la subida y no deja el intento en la
   cola del scheduler. Descartada.
2. **`failed → pending` + job inmediato (elegida).** Reutiliza todo el camino
   productivo: el handler toma la publicación con su `_claim`, incrementa
   `attempts`, aplica la política de US-C5 si vuelve a fallar y respeta la
   reconciliación. Es la transición que US-C6 había reservado para US-C7.
3. **Reiniciar `attempts` a 0 en el reintento manual.** Daría un ciclo
   completo de 3 intentos por cada clic manual. Se descarta: el contador deja
   de ser una traza fiable y un reintento manual puede consumir cuota de más.
4. **Emitir un evento al aceptar el reintento** (`publish.scheduled` de nuevo,
   o un `publish.retried` nuevo). `publish.scheduled` es de la programación
   original y un evento nuevo requiere el procedimiento §5.4 con M2/M4. No
   hace falta: el intento se ve en `version`, `attempts` y los logs.
5. **Agregar un estado `retrying`.** Innecesario: `pending` ya significa
   "esperando su próximo intento" para `GET /status` (ADR-0006).

## Decisión

Alternativa 2.

- **Matriz:** se agrega `failed → pending` (`app/domain/states.py`). El resto
  de las salidas de `failed` sigue prohibido. La transición pasa por
  `transition_conditionally` (matriz + UPDATE condicional sobre `failed`), así
  que sube `version` en la misma escritura y una carrera no deja estados
  parciales.
- **Endpoint:** `POST /api/publish/{id}/now`, JWT obligatorio como el resto de
  `/api/publish/*`.
  - Solo acepta una publicación en `failed`. Desde `pending`, `publishing`,
    `published` o `cancelled` responde `409 SCHEDULE_CONFLICT` y no toca la
    fila.
  - El dueño se valida con `owner_scope` (ADR-0009): un usuario solo
    reintenta lo suyo y la publicación de otro responde `404`; un servicio o
    un `admin` pueden reintentar cualquiera.
  - Responde `202` con el mismo cuerpo que `GET /status` (`state: pending`).
- **Ejecución:** después de la transición se registra el job con
  `schedule_job(publish_id, ahora)`: se ejecuta de inmediato, no a la hora
  original de programación. El endpoint no bloquea esperando la subida.
- **Traza:** el reintento manual no reinicia `attempts`; el handler lo
  incrementa cuando toma la publicación. Se registra el log
  `publicacion_reintento_manual` con `intentos_previos`, `proximo_intento`,
  `solicitado_por` y el `correlationId` de la publicación.
- **Sin evento:** no se emite nada al aceptar el reintento. `publish.completed`
  o un nuevo `publish.failed` aparecen cuando el job termina, con el mismo
  `correlationId`.
- **`lastError`** se conserva mientras la publicación espera el reintento,
  igual que en el reintento automático de US-C5.

## Consecuencias

- `failed` deja de ser terminal en la matriz, pero **solo** por esta vía
  explícita: los caminos automáticos no tienen salida desde `failed`.
- El `attempt` de `publish.failed` puede superar `PUBLISH_MAX_ATTEMPTS` si
  hubo reintentos manuales. Los consumidores deben leerlo como "intentos
  consumidos", no como "límite de la política".
- Un consumidor que asumía que `failed` era definitivo (M2/M4) debe
  reconciliar con `GET /api/publish` y la `version` (ADR-0011), no con el
  último evento recibido; el cambio está documentado en
  `docs/contratos/estados-publicacion.md` y en el contrato REST.
- Si `attempts` ya estaba en `PUBLISH_MAX_ATTEMPTS`, el reintento manual es de
  un solo intento: si vuelve a fallar con error transitorio, la política de
  US-C5 no reprograma reintentos automáticos.
- Si el scheduler no está activo, la publicación queda en `pending` tras el
  `202` y la reconciliación la toma cuando vuelva (igual que al programar).
- `failed → publishing` sigue en la matriz sin uso productivo; retirarla
  exige otra decisión.
- No se agregó ningún código de error ni campo nuevo en las respuestas.
- `docs/contratos/openapi.json` se regeneró desde la app con la operación
  nueva (`POST /api/publish/{id}/now`).
