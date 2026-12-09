"""Routing keys de los eventos del Módulo 3.

El envelope (`id`, `type`, `version`, `timestamp`, `correlationId`,
`causationId`, `source`, `payload`) no cambia: el `type` sigue siendo el nombre
lógico del catálogo (Doc 1 §6.1 / Doc 3 §3.3). Lo que agrega el prefijo es la
**routing key** con la que el mensaje viaja por RabbitMQ.

Por qué: la topología vigente del Módulo 2 bindea con el prefijo del módulo
(`m3.publish.*`). Si M3 publicara `publish.scheduled` a secas, el exchange
`pubtube.events` aceptaría el mensaje pero ningún binding lo enrutaría: llegaría
a cero colas y se perdería como `unroutable` (y con publisher confirms eso
además es un fallo visible, no silencioso).

Este módulo es la **única fuente** del mapeo tipo → routing key. Si M2 cambia
sus bindings, se cambia acá y en el contrato (`docs/contratos/eventos.md`); no
se dispersa el prefijo por los servicios.
"""

from __future__ import annotations

# Prefijo del módulo en la topología de M2 ("m3.<evento>").
ROUTING_PREFIX = "m3."

ROUTING_KEYS: dict[str, str] = {
    "publish.scheduled": f"{ROUTING_PREFIX}publish.scheduled",
    "publish.completed": f"{ROUTING_PREFIX}publish.completed",
    "publish.failed": f"{ROUTING_PREFIX}publish.failed",
}


class UnknownEventTypeError(ValueError):
    """El `type` del envelope no está en el catálogo acordado.

    Se lanza antes de tocar el broker: publicar con una routing key que no
    existe en la topología de M2 es perder el evento (o generar un unroutable),
    así que el fallo tiene que ser temprano y ruidoso.
    """


def routing_key_for(event_type: str) -> str:
    """Routing key de un `type` del catálogo. Lanza si no está acordado."""
    try:
        return ROUTING_KEYS[event_type]
    except KeyError as exc:
        raise UnknownEventTypeError(
            f"Tipo de evento sin routing key acordada: {event_type!r}. "
            f"Tipos del catálogo: {sorted(ROUTING_KEYS)}. "
            "Agregarlo requiere actualizar el contrato con M2."
        ) from exc
