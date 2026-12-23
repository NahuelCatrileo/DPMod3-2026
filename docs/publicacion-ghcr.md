# Publicación GHCR del Módulo 3

`dev` es la rama de integración de PubTube y la fuente de la imagen del entorno
compartido. Solo un `push` a `dev` en `NahuelCatrileo/DPMod3-2026` puede publicar.
Las comprobaciones de PR, `main` y ejecuciones manuales siguen usando el CI.

## Flujo y referencias de imagen

1. El job original ejecuta Ruff, Pytest con cobertura mínima del 70 %, integración
   con RabbitMQ y pruebas de Gateway y autenticación.
2. Buildx construye `linux/amd64` y `linux/arm64` con QEMU para el build ARM64
   y sube el índice candidato por digest. Un reintento reutiliza el digest de
   `sha-<SHA completo>` si el commit ya tiene un tag.
3. Runners Linux nativos AMD64 y ARM64 descargan el candidato por digest y
   verifican el índice, el manifiesto de su plataforma, el digest registrado
   tras la descarga y las etiquetas OCI. Cada uno ejecuta el CMD sobre PostgreSQL
   16 y RabbitMQ 4 desechables, como en el Compose de M4. El smoke prueba el
   backfill de una fila de la revisión Alembic `0005`, `/health`, un token de M3
   aceptado por el Gateway, programación y consulta por Gateway, publicación
   simulada por el scheduler, entrega de `publish.scheduled` y
   `publish.completed` en RabbitMQ y reinicio sobre la misma base.
4. Con ambos smokes en verde, la promoción registra `sha-<SHA completo>` y
   actualiza `develop` si el commit sigue siendo la punta de `dev`. Las
   promociones son seriales y el CI comprueba el digest de los tags escritos.
   El tag por commit se conserva en reintentos. GHCR permite a administradores
   cambiar tags, así que el digest es la referencia inmutable para despliegue
   y rollback. El resumen de Actions registra cada digest y arquitectura.

```bash
image=ghcr.io/nahuelcatrileo/dpmod3-2026
docker buildx imagetools inspect "$image:develop"
docker buildx imagetools inspect "$image:sha-$sha"
ref="$image@$digest" # digest del índice, sha256:…
docker pull --platform linux/arm64 "$ref"
docker image inspect "$ref" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'
docker image inspect "$ref" --format '{{index .Config.Labels "org.opencontainers.image.source"}}'
```

El índice tiene un digest propio y contiene un manifiesto por arquitectura, más
las attestations de Buildx cuando correspondan. Usa el **digest del índice**
para conservar la selección de arquitectura. El valor de `revision` debe
coincidir con el SHA completo y `source` debe apuntar a este repositorio.
La ejecución en runners acredita esas arquitecturas en CI. La VPS requiere
una comprobación de instalación por su operador.

## Configuración de ejecución

| Componente | Configuración |
| --- | --- |
| API | `APP_ENV=prod`, `PORT=8000` o el puerto acordado con Gateway. Ver [.env.example](../.env.example) para los valores auxiliares. |
| PostgreSQL | PostgreSQL 16 y `DATABASE_URL=postgresql+psycopg2://…@postgres:5432/…`. Base persistente dedicada y lista antes de iniciar M3. El rol de M3 necesita permisos para DDL de Alembic, el job store y las operaciones de la API. |
| RabbitMQ | `EVENT_TRANSPORT=amqp`, `AMQP_URL` con vhost, usuario y contraseña del broker, y `AMQP_EXCHANGE=pubtube.events`. La red debe alcanzar el broker. El rol requiere declarar el exchange topic durable y publicar. Los consumidores enlazan sus colas a `m3.publish.#`. `EVENT_TRANSPORT=log` sirve para pruebas sin broker. |
| JWT y clientes | `JWT_SECRET_KEY` o `JWT_SECRET_FILE` con la misma clave que Gateway (en producción, al menos 32 bytes). Alinear `JWT_ALGORITHM`, `JWT_AUDIENCE` y `JWT_ISSUER`. Configurar `AUTH_CLIENTS` para clientes de servicio que soliciten tokens. |
| Scheduler | `SCHEDULER_ENABLED=true` y una sola instancia activa por base de datos. El job store reside en PostgreSQL. |
| YouTube simulado | `PUBLISHER_MODE=mock`, `MOCK_LATENCY_SECONDS=0`, `MOCK_FAILURE_RATE=0`. El CI usa credenciales efímeras y no configura acceso a Google ni al broker compartido. |
| YouTube real | Los operadores que lo habiliten deben configurar OAuth, la clave de cifrado y el acceso a M1 y al vídeo según [OAuth de YouTube](oauth-youtube.md) y [.env.example](../.env.example). |

Consulta `GET /health` en M3 y `GET /api/health` en el Gateway.
`/api/publish/health` en Gateway verifica la ruta autenticada a M3.
Para comprobar servicio completo usa además una publicación simulada y su evento
en un entorno aislado. El transporte AMQP conecta al publicar, así que el
healthcheck por sí solo no acredita que el broker acepte eventos.

### Activación de RabbitMQ en la VPS (issue #29)

En el despliegue de M4, configura `envsModulos/envmodulo3` en la VPS:

```dotenv
EVENT_TRANSPORT=amqp
AMQP_URL=amqp://m3:CLAVE_AMQP_CODIFICADA@rabbitmq:5672/
AMQP_EXCHANGE=pubtube.events
```

Usa la contraseña del usuario `m3` provisionado por el equipo de M4 y codifica
sus caracteres reservados como parte de la URL. El usuario requiere permisos
de configuración y escritura sobre `pubtube.events`. M2 prepara el exchange
y las colas consumidoras. Comprueba que `module3-api` comparte la red
`messaging-internal` con `rabbitmq`.

Con la imagen de esta corrección publicada, valida el Compose y recrea M3
desde el directorio del despliegue:

```sh
docker compose -f docker-compose.prod.yml config --quiet
docker compose -f docker-compose.prod.yml up -d --no-deps --pull always --wait module3-api
```

Comprueba `eventTransport=amqp` en `GET /health` de M3. En una publicación
de prueba acordada, verifica que M2 recibe el evento con `type` igual a su
routing key y que M4 muestra la actividad o notifica al usuario cuyo ID
coincide con `payload.ownerId`. Para cubrir los tres tipos, prueba una
programación con éxito y otra con fallo definitivo en un entorno aislado.

### Activación de `PUBLISHER_MODE=youtube` en la VPS (issue #31)

Requisitos que ya están en la VPS según M4 y M1:

- OAuth conectado: `GET /oauth2/status` de M3 responde `configured: true,
  connected: true` con el scope `youtube.upload`.
- El M1 corre con `M3_AUTH_BASE_URL=http://module3-api:8000` y publica
  `GET /api/content/{contentId}/download-url` (M1 `develop`, PR #46).
- `garage` está conectado a la red compartida (`pubtube-broker` en el
  compose del M1), porque la URL prefirmada apunta a `http://garage:3900`.

Agrega en `envsModulos/envmodulo3`:

```dotenv
PUBLISHER_MODE=youtube
MODULE1_BASE_URL=http://module1-api:8000
YOUTUBE_VIDEO_SOURCE=m1
# Vacío = /tmp del contenedor. Si /tmp es chico, monta un volumen y apúntalo aquí.
YOUTUBE_DOWNLOAD_DIR=
YOUTUBE_DOWNLOAD_TIMEOUT_SECONDS=60
```

No hacen falta credenciales de Garage en M3: la URL prefirmada ya autoriza la
lectura. Antes de recrear, comprueba que M3 resuelve los dos nombres:

```sh
docker compose -f docker-compose.prod.yml exec module3-api \
  python -c "import socket; print(socket.gethostbyname('module1-api'), socket.gethostbyname('garage'))"
```

Prueba con un video corto: súbelo desde la UI con una cuenta de usuario,
márcalo como listo y programa la publicación con esa misma cuenta (una
publicación programada con un token de servicio falla con `UNAUTHORIZED`,
ver ADR-0015). En los logs de M3 deben aparecer, en orden,
`m1_video_descargado`, `youtube_upload_progreso`, `youtube_publish_ok`,
`youtube_temporal_borrado` y `evento_publicado(amqp) ... m3.publish.completed`.
Para volver atrás basta `PUBLISHER_MODE=mock` y recrear el contenedor.

## Migraciones y rollback

El CMD ejecuta `alembic upgrade head` antes de Uvicorn y sale si Alembic falla.
PostgreSQL usa DDL transaccional. Cuando la revisión ya es `head`, un nuevo
arranque no vuelve a aplicar las migraciones. La revisión `0006` recorre
publicaciones existentes para calcular `change_seq`, exige el valor y construye
su índice único. Puede tomar bloqueos y tiempo en bases grandes. Comprueba
la duración sobre una copia representativa y haz un respaldo recuperable antes
del despliegue. Detén la instancia anterior para serializar Alembic y evitar
dos schedulers sobre el mismo job store. Alembic no toma un bloqueo de
coordinación entre instancias.

1. Guarda el digest anterior y la revisión de `alembic_version` antes del cambio.
   Comprueba sobre una copia que el binario anterior reconoce la revisión
   aplicada y que puede leer y escribir con ese esquema. Para la cabeza
   actual, un binario que solo conoce `0005` puede fallar en `upgrade head`
   sobre `0006` y sus escrituras no proporcionan `change_seq`.
2. Si es compatible, detén M3 y arranca una sola instancia con
   `ghcr.io/nahuelcatrileo/dpmod3-2026@sha256:…` del despliegue anterior.
   Comprueba health, Gateway, scheduler y entrega de eventos.
3. Si el esquema es incompatible, prioriza una corrección hacia adelante.
   Una restauración del respaldo requiere una ventana acordada y conciliar
   publicaciones, escrituras y eventos posteriores al respaldo. Valídala en
   una copia antes de sustituir la base. Evita un `alembic downgrade`
   automático, que puede eliminar datos o columnas.

## Consumo desde M4

El [Compose de integración de M4](https://github.com/TilinInsano312/PubTube-Mod4/blob/feature/rabbitmq-events-integration/docker-compose.prod.yml)
utiliza `ghcr.io/nahuelcatrileo/dpmod3-2026:develop` para `module3-api` y
tiene `wud.watch: "false"`. El host necesita acceso a GHCR para descargar la
imagen. Coordina la recreación de una sola instancia y verifica Gateway y
RabbitMQ después del cambio. Para fijar una versión, usa el digest del
índice verificado.
