# PubTube · Módulo 3 — Publicación y Programación

**Equipo C** · Curso Dirección de Proyectos · 2026-2

Consume `metadata.*` (el consumidor de eventos sigue pendiente; US-C3.4
obtiene los metadatos y el video por REST del M1), publica `publish.scheduled`,
`publish.completed` y `publish.failed`. Programa publicaciones y las dispara a
su hora contra YouTube Data API v3 (con modo simulado conmutable).

---

## Levantar el módulo

Requisitos: Docker y Docker Compose. Nada más.

```bash
git clone <repo> && cd DPMod3-2026
cp .env.example .env
docker compose up --build
```

Las migraciones corren solas antes de arrancar la API. Verificar:

```bash
curl http://localhost:8000/api/health
```

Documentación interactiva: <http://localhost:8000/docs>

La [guía de publicación y despliegue](docs/publicacion-ghcr.md) describe la
imagen multiarch y el consumo desde M4.

> `.env` **no se versiona**. Genere `JWT_SECRET_KEY` con
> `openssl rand -hex 32` y cambie `POSTGRES_PASSWORD`. Para publicar en
> YouTube, siga [`docs/oauth-youtube.md`](docs/oauth-youtube.md).

Las rutas `/api/publish/*` exigen `Authorization: Bearer <jwt>` (ADR-0005).
Los tokens los emite este módulo (ADR-0007) y el API Gateway los valida, así
que `JWT_SECRET_KEY` debe tener el mismo valor que `JWT_SECRET` del gateway.
Detrás del M4 conviene `JWT_SECRET_FILE=/run/secrets/jwt_secret`, que lee el
Docker Secret con la misma regla que el gateway (ADR-0012). La compatibilidad
con el M4 y la UI está en
[`docs/compatibilidad-auth-gateway.md`](docs/compatibilidad-auth-gateway.md).

Registre un cliente por cada sistema que llame a la API con
`python scripts/generar_cliente.py --client-id <sistema>`, copie la línea
`AUTH_CLIENTS=...` a su `.env` y entregue el `client_secret` a ese equipo por
un canal privado. El gateway no necesita un cliente propio: reenvía el token
de quien llama. El token se pide en `POST /api/auth/token`, directo al módulo
o a través del gateway, que publica esa ruta sin JWT:

```bash
curl -X POST http://localhost:8000/api/auth/token \
  -d grant_type=client_credentials -d client_id=<sistema> -d client_secret=<secreto>
```

Para probar en local sin registrar un cliente, genere un token con
`python scripts/generar_jwt.py` y péguelo en Authorize, en `/docs`.

Las personas tienen cuenta propia (ADR-0009, issue #11):
`POST /api/auth/register`, `POST /api/auth/login` (correo y contraseña),
`GET /api/auth/me`, `POST /api/auth/refresh` y `POST /api/auth/logout`. El
login entrega un JWT con `kind: user` y el `role` de la cuenta, y deja la
sesión en una cookie HttpOnly. Con ese token, un usuario solo ve las
publicaciones que programó. Los tokens de servicio (`kind: service`) siguen
viendo todas. `refresh` y `logout` exigen la cabecera `X-CSRF-Protection`.
Qué tiene que cambiar el gateway para publicar estas rutas está en
[`docs/gateway-auth-usuarios.md`](docs/gateway-auth-usuarios.md), y el
resultado de las pruebas, en
[`docs/pruebas-issue-11.md`](docs/pruebas-issue-11.md).

```bash
curl -X POST http://localhost:8000/api/auth/register -H 'Content-Type: application/json' \
  -d '{"displayName":"Ana","email":"ana@example.com","password":"clave-segura-1"}'
curl -c sesion.txt -X POST http://localhost:8000/api/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"ana@example.com","password":"clave-segura-1"}'
curl -b sesion.txt -c sesion.txt -H 'X-CSRF-Protection: 1' -X POST http://localhost:8000/api/auth/refresh
```

## Correr los tests

```bash
docker compose --profile tools run --rm tests
```

O en local:

```bash
pip install -r requirements-dev.txt
pytest --cov=app --cov-report=term-missing
ruff check app tests
```

La suite normal no necesita RabbitMQ: `tests/conftest.py` fuerza
`EVENT_TRANSPORT=log`. La prueba de integración de eventos se salta sola y se
corre aparte, contra un broker real:

```bash
docker compose up -d rabbitmq
AMQP_URL=amqp://guest:guest@localhost:5672/ RABBITMQ_INTEGRATION=1 \
  pytest tests/test_event_transport.py -m integration -v
```

Estado actual: **430 tests** (407 previos + 23 de transporte de eventos; la
prueba de integración se salta sin `RABBITMQ_INTEGRATION=1`), **96 % de
cobertura**. El umbral de la DoD es 70 %.

---

## Configuración

| Variable | Valores | Qué hace |
|---|---|---|
| `PUBLISHER_MODE` | `mock` \| `youtube` | US-C4. Conmuta el publicador. `mock` no toca la red ni gasta cuota. |
| `MOCK_FAILURE_RATE` | `0.0`–`1.0` | Fracción de `contentId` que fallan, de forma determinista. `1.0` fuerza el camino de error. |
| `MOCK_LATENCY_SECONDS` | float | Latencia simulada. `0` en tests. |
| `MOCK_FAILURE_CODE` | código registrado | US-C5. Código con el que falla el mock: `QUOTA_EXCEEDED` (diferible, default), `OAUTH_ERROR` (definitivo) o `PUBLISH_FAILED` (transitorio). |
| `PUBLISH_MAX_ATTEMPTS` | int ≥ 1 | US-C5. Intentos por publicación antes de emitir `publish.failed`. |
| `PUBLISH_RETRY_BACKOFF_SECONDS` | int | US-C5. Base del backoff para errores transitorios (60 → 120 → 240…). |
| `PUBLISH_QUOTA_RETRY_SECONDS` | int | US-C5. Espera fija para `QUOTA_EXCEEDED` (la cuota se restablece por ventana). |
| `EVENT_TRANSPORT` | `amqp` \| `log` | **`amqp` por defecto** (ADR-0010): publica en RabbitMQ con routing keys `m3.publish.*`. `log` es el doble de prueba por stdout, para trabajar sin broker y para la suite. |
| `AMQP_URL` | URL AMQP | ADR-0010. Host, puerto, vhost y credenciales del broker. En el compose de desarrollo, `amqp://guest:guest@rabbitmq:5672/`. No versionar credenciales reales. |
| `AMQP_EXCHANGE` | texto | ADR-0010. Exchange `topic` durable. Por defecto `pubtube.events`. |
| `AMQP_HEARTBEAT_SECONDS` | int ≥ 0 | ADR-0010. Latido de la conexión. |
| `AMQP_PUBLISH_RETRIES` | int ≥ 1 | ADR-0010. Intentos con reconexión antes de dejar el evento en el buffer. |
| `AMQP_RETRY_BACKOFF_SECONDS` | float ≥ 0 | ADR-0010. Base del backoff lineal entre intentos. |
| `AMQP_PENDING_MAX` | int ≥ 1 | ADR-0010. Tope del buffer en memoria de eventos sin publicar. |
| `SCHEDULER_ENABLED` | bool | Apagar en tests. |
| `SCHEDULER_MISFIRE_GRACE_SECONDS` | int | Margen para ejecutar jobs atrasados tras un reinicio. |
| `JWT_SECRET_KEY` | `openssl rand -hex 32` | ADR-0005 y ADR-0007. Firma y verifica los JWT. Mismo valor que el secreto `jwt_secret` del M4. Con `APP_ENV=prod` el módulo no arranca con el valor de ejemplo ni con una clave de menos de 32 bytes (ADR-0012). |
| `JWT_SECRET_FILE` | ruta | ADR-0012. Archivo con la clave, como el Docker Secret del M4 (`/run/secrets/jwt_secret`). Reemplaza a `JWT_SECRET_KEY` y se lee igual que en el M4: UTF-8, sin espacios ni saltos de línea en los extremos. Lo tiene que poder leer el usuario `app` (uid 999). |
| `JWT_ALGORITHM` | `HS256` \| `HS384` \| `HS512` | ADR-0005. `HS256` por defecto; el mismo valor que en el M4. Otro valor impide arrancar. |
| `AUTH_CLIENTS` | JSON | ADR-0007. Clientes que pueden pedir tokens, con el hash de su secreto. Cada entrada sale de `scripts/generar_cliente.py`. |
| `JWT_ACCESS_TOKEN_MINUTES` | 1–1440 | ADR-0007 y ADR-0009. Vigencia del token emitido, de servicio o de usuario. 30 por defecto. |
| `AUTH_REFRESH_TOKEN_DAYS` | 1–90 | ADR-0009. Días que dura una sesión de usuario sin uso. Cada refresh reinicia el plazo. |
| `AUTH_COOKIE_SECURE` | bool | ADR-0009 y ADR-0012. Atributo `Secure` de la cookie de sesión. Con `APP_ENV=prod` tiene que ser `true`: el gateway se sirve por HTTPS. `false` solo con `APP_ENV=dev` o `test`, para pruebas por HTTP que no sean `localhost`. |
| `AUTH_COOKIE_SAMESITE` | `strict` \| `lax` \| `none` | ADR-0009. `strict` por defecto. `none` solo si la UI está en otro sitio que el gateway, y exige `AUTH_COOKIE_SECURE=true`. |
| `AUTH_ALLOWED_ORIGINS` | orígenes separados por comas | ADR-0009. Si `refresh` o `logout` traen `Origin`, tiene que estar aquí. Vacío = no se revisa `Origin`, pero sí la cabecera `X-CSRF-Protection`. |
| `JWT_ISSUER` / `JWT_AUDIENCE` | texto | Opcionales. Si se definen, el módulo los pone en cada token y los exige. Tienen que valer exactamente lo mismo que `JWT_ISSUER` y `JWT_AUDIENCE` del gateway, dashboard-api y notifications-service; vacíos en los cuatro es lo que usa hoy el M4. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | texto | US-C3, ADR-0008. Cliente OAuth "Aplicación web" de Google Cloud. Vacíos = OAuth sin configurar. |
| `OAUTH_REDIRECT_URI` | URL | US-C3. Idéntica a la URI de redirección registrada en el cliente. |
| `OAUTH_TOKEN_ENCRYPTION_KEY` | clave Fernet | US-C3.2. Cifra los tokens de Google en la base. Si cambia, hay que volver a autorizar la cuenta. |
| `MODULE1_BASE_URL` | URL interna | US-C3.4. Base del M1 para `GET /api/content/{contentId}/metadata` y `/download-url`. Por defecto `http://module1-api:8000`; no se usa el Gateway para esta lectura interna. M3 llama con un token corto del dueño de la publicación (ADR-0015). |
| `MODULE1_TIMEOUT_SECONDS` | float > 0 | US-C3.4. Timeout de las consultas al M1. |
| `YOUTUBE_VIDEO_SOURCE` | `m1` \| `local` | Issue #31. De dónde sale el video. `m1` (default): URL prefirmada de Garage que entrega el M1, descargada a un temporal que se borra después de subir. `local`: `YOUTUBE_VIDEO_DIR`, para desarrollo sin Garage. |
| `YOUTUBE_VIDEO_DIR` | ruta | US-C3.5. Con `YOUTUBE_VIDEO_SOURCE=local`, carpeta con los videos, nombrados `<contentId>.<ext>`. |
| `YOUTUBE_DOWNLOAD_DIR` | ruta | Issue #31. Carpeta de los temporales con `YOUTUBE_VIDEO_SOURCE=m1`. Vacía = `/tmp`. Necesita espacio para el video más grande (M1 acepta hasta 2 GB) y permiso de escritura para el usuario `app`. |
| `YOUTUBE_DOWNLOAD_TIMEOUT_SECONDS` | float > 0 | Issue #31. Timeout de cada lectura de la descarga (no del total). 60 por defecto. |

---

## Estado de las historias

| Historia | SP | Estado | Falta para DoD |
|---|---|---|---|
| US-C4 · Publicador simulado conmutable | 3 | **Completa** | — |
| US-C1 · Programar publicación | 5 | **Completa** | — |
| US-C2 · Scheduler de publicaciones | 8 | **Esqueleto — no comprometida** | Cancelación de jobs, pruebas de integración con reinicio real de contenedor |
| US-C5 · Manejo de cuotas y errores | 5 | **Completa (adelantada)** | — |
| US-C6 · Máquina de estados | 3 | **Completa** | — |
| US-C3 · YouTube real | 8 | **En curso**: OAuth listo (C3.1–C3.3), subida real con `videos.insert` reanudable (C3.5), metadatos y video del M1 por REST con token delegado (C3.4, issue #31, ADR-0015) | Probar `PUBLISHER_MODE=youtube` en la VPS, mapeo fino de errores (C3.6), pruebas y demo (C3.7–C3.8) |
| US-C7 · Reintento manual | 3 | **Completa** (ADR-0013) | — |
| Issue #11 · Cuentas de usuario y sesiones (pedido del Módulo 4) | — | **Completa y verificada a través del gateway en la VPS** (2026-12-07, ADR-0009, `docs/pruebas-issue-11.md`) | Nada para cerrar el issue. Para el navegador: HTTPS (o `AUTH_COOKIE_SECURE=false` en la VPS) y CORS o mismo origen (`docs/gateway-auth-usuarios.md` §4) |
| Issue #23 · Historial de publicaciones para el Dashboard (pedido del Módulo 4) | — | **Contrato confirmado y punto de corte estable** (2026-12-17, ADR-0014 en Propuesta, `docs/pruebas-issue-23.md`) | Aceptar ADR-0014. Del lado del M4 y la UI: mostrar `data.items` en el Dashboard y la proyección de M4 #33 |
| Issue #27 · Cuenta viewer de prueba en DEV (pedido del Módulo 4) | — | **Documentada y verificada** (2026-12-20, `docs/cuenta-viewer-dev.md`, `docs/pruebas-issue-27.md`) | Del lado del M4: correr la guía en su DEV para el E2E de US-D8.2 |

**`failed` solo sale con el reintento manual (US-C7).** `POST
/api/publish/{id}/now` devuelve una publicación `failed` a `pending` (matriz
`failed → pending`, ADR-0013) y la ejecuta de inmediato; el intento se ve en
`attempts`/`version` y en los logs, no emite evento y no reinicia el contador
de intentos. No confundir con el reintento automático de US-C5, que vuelve a
`pending` **sin pasar por `failed`**: ante un error transitorio o de cuota con
intentos disponibles, el handler hace `publishing → pending` y reprograma el
job con backoff. Una publicación solo llega a `failed` cuando el error es
definitivo o se agotaron los intentos; desde ahí, solo sale con el endpoint.
Ver [`docs/contratos/estados-publicacion.md`](docs/contratos/estados-publicacion.md)
y [`docs/contratos/rest.md`](docs/contratos/rest.md) → «Reintento manual (US-C7)».

**Comprometido en el Sprint 1: 8 SP** (US-C4 + US-C1), igual que el Plan de
Release del Doc 2 §7. El esqueleto del scheduler es tarea técnica, no historia.
US-C5 está en el backlog de Sprint 3 pero se entrega adelantada en este branch.

---

## Guion de la demo

Ensayar el día anterior, desde clon limpio, en la máquina de alguien que no
desarrolló esa parte (Guía §4.6).

1. **Clon limpio y arranque.** `docker compose up` sin pasos manuales.
   Mostrar `/api/health` con `publisherMode: mock` y `schedulerRunning: true`.

2. **US-C1 · Programar.** `POST /api/publish/schedule` con `scheduleAt` a
   +90 segundos. Mostrar el `202`, el `publishId` y el evento
   `publish.scheduled` en los logs con su `correlationId`.

3. **Validaciones.** Reenviar con fecha pasada → `409 SCHEDULE_CONFLICT`.
   Reenviar con `timezone: "Marte/Olympus_Mons"` → `422 INVALID_METADATA`.
   Reenviar el mismo `contentId` → `409 SCHEDULE_CONFLICT`.

4. **US-C4 + disparo.** Esperar el disparo. Mostrar `GET /status` pasando de
   `pending` a `published` y el evento `publish.completed` con el mismo
   `correlationId` que el paso 2.

5. **Camino de error (fallo definitivo).** Reiniciar con
   `MOCK_FAILURE_RATE=1.0 MOCK_FAILURE_CODE=OAUTH_ERROR`, programar de nuevo
   y mostrar `failed` + `publish.failed` con `errorCode: OAUTH_ERROR` y
   `attempt: 1`: al ser definitivo, no se reintenta.

6. **US-C5 · Reintentos.** Con `MOCK_FAILURE_RATE=1.0` y el default
   `MOCK_FAILURE_CODE=QUOTA_EXCEEDED`, programar otra vez. Mostrar
   `GET /status` en `pending` con `attempts: 1` y
   `lastError: QUOTA_EXCEEDED: ...`, y en los logs
   `publicacion_reintento ... error_class=diferible delay_s=3600`. No se
   emite `publish.failed` hasta agotar los 3 intentos.

7. **Recuperación tras reinicio** (opcional, declarar que US-C2 va como
   esqueleto). Programar a +5 minutos, `docker compose restart module3`,
   y mostrar en `/api/health` que `pendingJobs` sigue en 1.

> Detalle verificado en pruebas: si el job ya venció mientras el contenedor
> estaba caído, APScheduler lo dispara casi de inmediato al volver, así que
> `pendingJobs` marca 0 antes de que alcancen a consultarlo. Para exhibir el
> contador en positivo, usen una ventana de varios minutos.

8. **US-C3 · Conectar YouTube (OAuth).** Con un token `--role admin`:
   `GET /oauth2/status` en `connected: false`, luego `POST /oauth2/authorize`,
   abrir la URL y aceptar con la cuenta del canal. Mostrar el callback con
   `connected: true`, `POST /oauth2/refresh` con `accessTokenExpiresAt`
   avanzando, y la tabla `oauth_credential` sin tokens legibles. Paso a paso
   en [`docs/oauth-youtube.md`](docs/oauth-youtube.md). **Reconectar la
   cuenta el día anterior:** en modo Prueba el refresh token vence a los 7
   días.

9. **Issue #11 · Cuentas de usuario.** Registrar a Ana y a Beto y hacer login
   con los dos. Ana programa una publicación; con su token, `GET /status`
   responde 200 y con el de Beto, 404. Mostrar en la tabla `app_user` el hash
   `$argon2id$` y en `refresh_token` solo el SHA-256 de la cookie. Hacer
   refresh, después logout, y mostrar que la cookie anterior responde 401.

10. **Eventos en RabbitMQ.** Abrir <http://localhost:15672> (`guest`/`guest`),
    *Exchanges* → `pubtube.events` (`topic`, `durable`) y una cola de prueba
    bindeada a `m3.publish.#`. Programar una publicación y mostrar en
    *Queues → Get messages* la routing key `m3.publish.scheduled` y el envelope
    con `correlationId`. Reiniciar el broker (`docker compose restart
    rabbitmq`) y mostrar que el mensaje sigue ahí (persistente). Detalle en
    [`docs/contratos/eventos.md`](docs/contratos/eventos.md) y decisión en
    [`ADR/0010`](ADR/0010-transporte-amqp-y-routing-keys.md).

11. **US-C7 · Reintento manual.** Con `MOCK_FAILURE_CODE=OAUTH_ERROR` y
    `MOCK_FAILURE_RATE=1.0`, programar y esperar el disparo: la publicación
    queda `failed` (sin reintentos automáticos). Reiniciar con el publicador en
    modo éxito y llamar:

    ```bash
    curl -X POST -H "Authorization: Bearer $TOKEN" \
      http://localhost:8000/api/publish/<publishId>/now
    ```

    Mostrar el `202` con `state: pending`, que `attempts` sube cuando el job la
    toma, que `GET /status` termina en `published` y que en los logs aparece
    `publicacion_reintento_manual` con el mismo `correlationId`. Probar sobre
    una publicación `published` → `409 SCHEDULE_CONFLICT`. Detalle en
    [`docs/contratos/rest.md`](docs/contratos/rest.md) y decisión en
    [`ADR/0013`](ADR/0013-reintento-manual-publicacion-fallida.md).

---

## Puntos abiertos de contrato

Los puntos 1 y 2 van a la reunión de integración del jueves y deben quedar en
acta (Guía §5.4). No se resuelven por decisión unilateral.

1. **Campo `source` en el envelope.** El Doc 3 §3.1 lo incluye y el
   `event_store` del M2 tiene esa columna; el Doc 1 §6.3 lo omite. Nosotros lo
   enviamos. Si Equipo B valida con `additionalProperties: false`, nuestros
   eventos se van a la DLQ. Confirmar con Equipo B.

2. **Payload de `metadata.updated`.** No está definido qué hacemos al
   recibirlo. Acordar con Equipo A antes del Sprint 2.

3. **`publish.failed` diferido (US-C5).** Los errores transitorios y de cuota
   se reintenta hasta 3 veces antes de declarar el fallo, así que con la
   config por defecto el evento llega varios minutos después del primer
   error. **No cambia ningún esquema** (mismos campos y códigos), pero sí el
   momento: declararlo en la reunión por si Equipo D asume fallo inmediato.

4. **Emisión de tokens (ADR-0007).** Confirmado que los emite este módulo.
   Probado contra la imagen del gateway `pubtube-mod4:develop`: acepta
   nuestros tokens sin `user_id` (usa `sub`). El gateway publica
   `POST /api/auth/token` sin JWT y lo reenvía al módulo (verificado en la VPS
   el 2026-12-07). Falta acordar con Equipo D:
   - **`aud`.** Desde `baba783` el gateway la valida solo si se configura su
     `JWT_AUDIENCE`; sin eso rechaza los tokens que la traen. Por eso nuestro
     `JWT_AUDIENCE` queda vacío.
   - **Reloj.** El gateway valida `iat` sin margen: si su reloj va atrasado
     respecto del nuestro, un token recién emitido responde 401.

5. **Sesiones de usuario en el navegador (issue #11, ADR-0009).** El gateway
   ya publica `register`, `login`, `me`, `refresh` y `logout`, y el flujo
   completo funciona en la VPS. Para que funcione también en un navegador falta
   acordar con Equipo D (detalle en
   [`docs/gateway-auth-usuarios.md`](docs/gateway-auth-usuarios.md) §4):
   - **HTTPS.** La VPS sirve por HTTP y la cookie de sesión es `Secure`, así
     que el navegador no la guarda. Mientras no haya HTTPS:
     `AUTH_COOKIE_SECURE=false` en el `.env` del módulo en la VPS.
   - **Mismo origen o CORS.** Si la UI no se sirve bajo el mismo dominio que el
     gateway, hace falta CORS con credenciales y `AUTH_COOKIE_SAMESITE=none`.
     Hoy el gateway responde 401 al `OPTIONS` previo del navegador.

6. **Eventos en el broker (issue de eventos, ADR-0010).** Del lado de M3 ya
   está todo: `EVENT_TRANSPORT=amqp` por defecto, exchange `pubtube.events`
   durable, mensajes persistentes, confirms y routing keys `m3.publish.*`.
   Falta coordinar con M2 el exchange/bindings/credenciales definitivos y con
   M4 la red de Compose (`module3-api` en `module2-internal`) y la prueba de
   `q.m4.experience`. Hasta entonces, la prueba de integración del CI valida el
   transporte contra un RabbitMQ propio, no contra el broker de M2.

---

## Estructura

```
app/
├── config.py              Configuración por entorno (12-factor)
├── main.py                FastAPI + lifespan que arranca el scheduler
├── api/                   Rutas, schemas y sobre de error estándar
├── domain/                Máquina de estados y códigos de error registrados
├── infra/
│   ├── db.py models.py    Persistencia (publication, Doc 3 §6; cuentas y sesiones, ADR-0009)
│   ├── events/            Envelope + routing keys `m3.*` + publicador (doble y AMQP con confirms)
│   ├── module1.py         Cliente REST del M1: metadatos y descarga del video (US-C3.4)
│   └── publishers/        Publisher, MockPublisher, YouTubePublisher, factory
├── services/              Casos de uso: programar y ejecutar publicación; emitir tokens y sesiones
├── scheduler/             APScheduler con job store persistente
└── oauth/                 OAuth 2.0 con Google: consentimiento, refresh y tokens cifrados (US-C3)
```

## Documentación

- `docs/contratos/eventos.md` — envelope, eventos publicados y consumidos
- `docs/contratos/rest.md` — endpoints y mapeo de códigos de error
- `docs/contratos/openapi.json` — el mismo contrato en OpenAPI, para generar
  tipos o un cliente sin levantar el módulo
- `docs/contratos/estados-publicacion.md` — matriz de estados, decisión sobre
  `failed` y verificación contra el publicador mock (US-C6)
- `docs/oauth-youtube.md` — configurar Google Cloud y conectar la cuenta de
  YouTube (US-C3)
- `docs/gateway-auth-usuarios.md` — sesiones de usuario a través del gateway:
  cambios para el Equipo D, uso desde el frontend y criterios de extremo a
  extremo (issue #11)
- `docs/integracion-m4-publicaciones.md` — contrato de publicaciones para el
  Equipo D: eventos, historial (`GET /api/publish`), reconciliación y
  autenticación (ADR-0011). Pruebas en `docs/pruebas-contrato-m4.md`
- `docs/pruebas-issue-23.md` — confirmación del historial para el Dashboard,
  punto de corte de la paginación (ADR-0014) y verificación con dos cuentas
- `docs/cuenta-viewer-dev.md` — asignar `role=viewer` a una cuenta desechable
  de DEV para el E2E del RBAC del gateway (issue #27). Pruebas en
  `docs/pruebas-issue-27.md`
- `scrum/actas/` — actas de sprint, con las decisiones registradas
- `ADR/` — decisiones con alternativas evaluadas
- `USO-IA.md` — declaración de uso de IA generativa (Anexo D)

## Tablero

[Trello — Dirección de Proyecto Mod3](https://trello.com/invite/b/6a8ca74003698bb6600cb7b1/ATTI73e5d16898f38f25964b8446d76718219D28BB2E/direccion-de-proyecto-mod3)
