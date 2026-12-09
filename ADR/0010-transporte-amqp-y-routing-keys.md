# ADR-0010 — Transporte AMQP por defecto y routing keys con prefijo `m3.`

## Estado

Aceptada · 2026-12-08 · Sprint 3

Complementa a ADR-0001 (elección de broker) y ADR-0006 (reintentos de
publicación). No cambia los payloads ni el envelope: cambia por dónde y con qué
routing key viajan los eventos.

## Contexto

Hasta ahora `EVENT_TRANSPORT` tenía `log` por defecto y la integración con M2
dependía de que alguien se acordara de cambiarlo. En la práctica, los eventos
quedaban en stdout/memoria y no llegaban al exchange `pubtube.events`, al Event
Store de M2 ni a `q.m4.experience` de M4.

Además, el publicador usaba `envelope["type"]` como routing key
(`publish.scheduled`), mientras la topología vigente de M2 bindea con el
prefijo del módulo (`m3.publish.*`). Un mensaje publicado con la key sin
prefijo entra al exchange pero **no rutea a ninguna cola**: se pierde.

El publicador AMQP existente tampoco tenía publisher confirms, ni
`mandatory`, ni reintentos: un fallo del broker quedaba solo en el log.

## Alternativas consideradas

1. **Dejar `log` por defecto y documentar `amqp`.** Es lo que había y es
   exactamente el problema reportado: la integración queda apagada salvo que
   alguien la active a mano.
2. **Que M2/M4 consulten la API de M3 en vez de consumir eventos.** Rompe el
   contrato de eventos y acopla M4 a M3 en tiempo de ejecución. Descartada.
3. **AMQP con confirms, reconexión y buffer acotado en memoria.** Mantiene el
   contrato, hace visible el fallo y no deja la aplicación irrecuperable.
4. **Outbox transaccional** (tabla de salida en la misma transacción que el
   cambio de estado + relay que publica). Es la solución completa para "no
   perder eventos si el proceso muere", pero agrega tabla, migración, relay y
   pruebas de recuperación. Fuera del alcance de este issue.
5. **Cambiar también el `type` del envelope a `m3.publish.*`.** Descartada: el
   catálogo del Doc 1 §6.1 fija el nombre lógico del evento y M2 lo guarda como
   `type`. El issue pide alinear las *routing keys*, no renombrar los eventos.

## Decisión

Alternativa 3, con estas reglas:

- **`EVENT_TRANSPORT=amqp` por defecto.** `log` queda para desarrollo sin broker
  y para la suite; la prueba de integración arma su propio publicador.
- **Routing keys con prefijo** en un único módulo,
  `app/infra/events/routing.py`: `m3.publish.scheduled`,
  `m3.publish.completed`, `m3.publish.failed`. El `type` del envelope no cambia.
  Un tipo fuera del catálogo falla antes de tocar el broker.
- **Exchange `topic` durable** (`pubtube.events`, configurable por
  `AMQP_EXCHANGE`), re-declarado de forma idempotente. Si M2 lo creó, no se
  altera.
- **Mensajes persistentes** (`delivery_mode=2`) con `content_type`,
  `message_id`, `correlation_id`, `type`, `app_id` y `timestamp`.
- **Publisher confirms + `mandatory=True`**: un mensaje no confirmado o no
  ruteado se trata como fallo, no como publicado.
- **Reconexión con reintentos y backoff lineal** (`AMQP_PUBLISH_RETRIES`,
  `AMQP_RETRY_BACKOFF_SECONDS`) y **buffer en memoria acotado**
  (`AMQP_PENDING_MAX`) si el broker sigue caído. El evento no publicado se
  registra como ERROR con su contenido completo y se reintenta en la siguiente
  publicación y al apagar.
- **Cierre ordenado** en el `lifespan` de FastAPI: publica lo pendiente y cierra
  la conexión después de detener el scheduler.
- **Credenciales solo por entorno** (`AMQP_URL` en `.env`); nunca en el
  repositorio.

## Consecuencias

- Un `docker compose up` publica en RabbitMQ sin pasos manuales; el default dejó
  de ser "solo stdout".
- M2 tiene que tener el exchange `pubtube.events` con bindings
  `m3.publish.#` (o las keys exactas) y M4 consumir `q.m4.experience`. La red de
  Compose entre `module3-api` y `module2-internal` se coordina con M4.
- La suite normal no necesita broker: `EVENT_TRANSPORT` se fuerza a `log` en
  `tests/conftest.py` y la prueba de integración se salta sola salvo
  `RABBITMQ_INTEGRATION=1`.
- Los confirms bloquean la publicación hasta que el broker responde: agrega
  latencia al camino de emisión. Es el precio de no dar por publicado lo que no
  llegó.
- **Limitación asumida:** el buffer es en memoria. Si el proceso muere con
  eventos pendientes, se pierden. La solución completa es el outbox
  (alternativa 4), que se deja como trabajo posterior si el equipo lo prioriza.
- El lock del publicador serializa la publicación entre el hilo del scheduler y
  el de la API: `pika.BlockingConnection` no es thread-safe. Alcanza porque el
  módulo corre en una sola instancia (ADR-0003).
- Cambiar de broker o de credenciales es configuración; cambiar las routing keys
  o el exchange exige actualizar este ADR, el contrato (`docs/contratos/eventos.md`)
  y coordinarlo con M2.
