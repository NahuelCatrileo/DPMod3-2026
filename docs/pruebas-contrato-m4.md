# Informe de pruebas — contrato de publicaciones para el M4

2026-12-13 · Módulo 3 (Equipo C) · ADR-0011 · Rama `feat/contrato-historico-m4`

## Resumen

**Los seis pasos de prueba del pedido del M4 pasan** contra PostgreSQL 16 y
RabbitMQ 3 reales, con el publicador simulado: 40 chequeos y ninguna falla.
La suite unitaria pasa completa (453 pruebas, 2 omitidas porque necesitan
RabbitMQ real o el canal de YouTube real), con 96,8 % de cobertura.

Lo que **no** se probó todavía: el paso por el gateway. `GET /api/publish` es
nuevo y el gateway del M4 tiene que enrutarlo; hasta entonces las llamadas van
directo al módulo.

## Cómo se reproduce

```bash
bash scripts/verificacion_m4/run.sh
```

El script levanta en una red propia PostgreSQL vacío, RabbitMQ y el M3 de este
working tree, con dos clientes de servicio efímeros: `module-4` con
`role: publish-reader` y `module-x` con `role: service`. Después corre
`scripts/verificacion_m4/verificar.py` dentro de la imagen del M3 y, al final,
baja la migración 0005 y la vuelve a subir.

## Resultados (2026-12-13)

| Paso del M4 | Chequeo | Resultado |
|---|---|---|
| — | El M3 arranca y migra PostgreSQL vacío a `0005 (head)` | OK |
| 6.1 | Registro y login de `ana` y `beto`; token de servicio de `module-4` y `module-x` | OK |
| 6.2 | Cada usuario programa dos publicaciones: una a +4 s y otra a +1 día | OK (4 × 202) |
| — | Llegan a una cola enlazada con `m3.publish.#`: 4 `publish.scheduled` y 2 `publish.completed` | OK |
| — | Routing key = `m3.` + `type`, y `message_id` AMQP = `envelope.id`, en los 6 eventos | OK |
| 6.3 | Cada evento, buscado con `contentId` + `correlationId`, resuelve a una sola publicación con el `ownerId` de quien la programó | OK (6 de 6) |
| 6.4 | `ana` y `beto` ven solo sus 2 publicaciones en `GET /api/publish` | OK |
| 6.4 | `module-4` filtra por `ownerId` de `ana` y obtiene solo las 2 de ella | OK |
| 6.4 | Las publicadas tienen `version: 3` y `attempts: 1` | OK |
| 6.4 | El cursor con `limit=1` recorre las 4 sin repetir ninguna | OK |
| 6.5 | `beto` filtrando por el `ownerId` de `ana` recibe `items: []` | OK |
| 6.5 | `beto` recibe 404 en `/status` de una publicación de `ana` | OK |
| — | `module-x` (servicio sin `publish-reader`) recibe 403 en `GET /api/publish` | OK |
| 6.6 | Un `publish.completed` reenviado al exchange llega con un `id` ya visto, así que se deduplica | OK |
| 6.6 | La `version` en M3 sigue en 3 después del reenvío | OK |
| 6.6 | Ningún evento distinto repite `id` | OK |
| — | `alembic downgrade 0004` y `upgrade head` sobre la base con datos | OK. Las 4 filas se conservan y su `version` vuelve a 1, como se espera al borrar y recrear la columna. |

## Pruebas unitarias agregadas

- `tests/test_publish_history.py` (21): alcance por usuario, admin y servicio; 401 sin token;
  403 sin `publish-reader`; campos de cada elemento; `version` en un recorrido
  normal (1 → 3) y con reintento (`pending`, 1 intento, versión 3); cursor sin
  repetir ni saltear; un cambio posterior que reaparece desde el último cursor;
  cursor, estado y `limit` inválidos (422); filtros por estado y por
  `updatedAt`; resolución de un evento a su publicación y su dueño.
- `tests/test_event_transport.py`: un reenvío desde el buffer AMQP conserva
  el `id` y el cuerpo.
- `tests/test_migraciones.py`: la migración 0005 deja las filas existentes en
  `version: 1` y se puede revertir.
