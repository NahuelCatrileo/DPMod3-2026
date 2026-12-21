# Compatibilidad de autenticación del M3 con el M4 y la UI

Diagnóstico del 2026-12-14 sobre los 401 que ve la UI en `GET /api/content` y
`GET /api/dashboard`, y sobre la compatibilidad de los JWT y la cookie de
sesión que emite el Módulo 3. La decisión que sale de aquí está en
[ADR-0012](../ADR/0012-secreto-jwt-y-guardas-de-produccion.md).

| Pieza | Versión revisada |
|---|---|
| M3 | `dev` en `4bfc298` (base de `feature/fix-m3-auth-gateway-compatibility`) |
| M4 | `develop` en `0db04fd`: `docker-compose.prod.yml` e imágenes `ghcr.io/tilininsano312/pubtube-mod4:{develop,dashboard-develop,notifications-develop}` |
| UI | `PubTube-ui` `develop` en `563fb94` |
| VPS | `http://168.129.179.107`, sondeada el 2026-12-14 |

## 1. Diagnóstico

**El M3 no causa los 401.** Un JWT de usuario emitido por el M3 pasa el
middleware del gateway, dashboard-api y notifications-service, tanto en la
VPS como con las imágenes de `0db04fd` (sección 8). Los 401 tienen tres
causas, ninguna en el M3:

1. **La UI pide el dashboard sin token.** `src/api/dashboard.api.ts` llama a
   `fetch` directamente, sin pasar por `apiFetch`, y nunca manda
   `Authorization`. El gateway responde 401 siempre.
2. **La UI pide el catálogo antes de recuperar la sesión.** `LibraryScreen`
   llama a `GET /api/content` en su `onMounted`, y Vue monta los hijos antes
   que el padre: `StudioWorkspace` recién llama a `restoreSession()` en su
   propio `onMounted`. La primera petición sale sin token. Además
   `content.api.ts` no usa `withSession`, así que no reintenta después del
   refresh.
3. **La VPS se sirve por HTTP.** El M3 marca la cookie `pubtube_refresh` como
   `Secure`, como corresponde en producción, y el navegador descarta una
   cookie `Secure` que llega por HTTP desde un host que no es `localhost`. El
   login funciona, pero al recargar la página `POST /api/auth/refresh` llega
   sin cookie y responde 401. La UI queda anónima y lo que sigue sale sin
   token.

Además se encontraron tres incompatibilidades latentes. Hoy no fallan en la
VPS, pero bastaba un cambio de despliegue para que el gateway rechazara todos
los tokens. Las tres se corrigen en esta rama o se documentan para el M4:

4. **Dos reglas para leer el secreto (M3, corregido).** El M4 lee
   `jwt_secret` con `.strip()`; el M3 lo recibía por
   `export JWT_SECRET_KEY="$(cat …)"`, que solo quita los `\n` finales. Con un
   archivo en CRLF las claves difieren y todo da 401.
5. **Arranque silencioso con una clave pública (M3, corregido).** Sin
   `JWT_SECRET_KEY`, el M3 arrancaba con `APP_ENV=prod` y la clave de ejemplo:
   `/health` en 200, el login en 500 y la API aceptando tokens firmados con
   esa clave pública.
6. **`iss`/`aud` sin una fuente común (M4, pendiente).** El compose fija
   `JWT_AUDIENCE: ""` al M3 y le pasa `${JWT_AUDIENCE:-}` al gateway, al
   dashboard y a las notificaciones. Si el `.env` del M4 define
   `JWT_AUDIENCE` o `JWT_ISSUER`, el M3 emite tokens sin esos claims y los
   tres los rechazan.

## 2. Topología de producción

```
navegador ──HTTP──▶ NGINX :80 (168.129.179.107)
                     ├─ /       → UI (PubTube Studio)
                     └─ /api/   → gateway:8000 ──▶ module3-api:8000
                                               ├─▶ dashboard-api:8004
                                               ├─▶ notifications-service:8005
                                               └─▶ module1-api:8000
```

La UI y el gateway comparten origen, así que hoy no hay peticiones
cross-origin ni cross-site, y CORS no interviene. No hay TLS en ningún tramo.

## 3. Matriz de compatibilidad JWT

| Claim / parámetro | M3 emite | Gateway | dashboard-api | notifications-service | M3 verifica |
|---|---|---|---|---|---|
| Algoritmo | `JWT_ALGORITHM`, solo HS256/384/512 (HS256 efectivo) | `algorithms=[JWT_ALGORITHM]`, HS256 | igual | igual | igual |
| Clave | `JWT_SECRET_FILE` (nuevo) o `JWT_SECRET_KEY` | `JWT_SECRET_FILE` con `.strip()` | igual | igual | la misma que firma |
| `sub` | UUID de la cuenta; `client_id` en servicios | obligatorio, texto no vacío | obligatorio, texto no vacío | obligatorio, **UUID** | obligatorio |
| `kind` | `user` / `service` | se guarda; sin él, se deduce de `role` | **exige `user`** (si no, 403) | **exige `user`** (si no, 403) | `user`/`service`; sin él, por `role` |
| `role` | el de la cuenta (`user`, `viewer`, `admin`) o del cliente | se guarda | — | — | `admin`, `publish-reader` |
| `iat` | entero, hora del M3 | PyJWT 2.10 lo rechaza si es futuro, sin tolerancia | igual | igual | tolerancia 30 s |
| `exp` | `iat + JWT_ACCESS_TOKEN_MINUTES·60` (30 min) | obligatorio | obligatorio | obligatorio | obligatorio, tolerancia 30 s |
| `jti` | UUID4 | no se revisa | no | no | no (va al log) |
| `iss` | solo si `JWT_ISSUER` | si `JWT_ISSUER`: obligatorio e igual | igual | igual | igual |
| `aud` | solo si `JWT_AUDIENCE` | si `JWT_AUDIENCE`: obligatorio e igual; **sin configurar, rechaza un token que lo trae** | igual | igual | igual |

Configuración efectiva en `docker-compose.prod.yml`: `JWT_ALGORITHM` sale de
`${JWT_ALGORITHM:-HS256}` para los cuatro servicios. El gateway, el dashboard
y las notificaciones toman `JWT_ISSUER` y `JWT_AUDIENCE` de `${…:-}`. El M3
toma `JWT_ISSUER` de `envmodulo3` y `JWT_AUDIENCE` fijo en `""`. Con los
valores por defecto (todo vacío) son compatibles, que es lo que corre hoy.

Resultado con las imágenes reales (sección 8):

| Token | Gateway | dashboard-api | notifications | M3 `/api/auth/me` | M3 `/api/publish/*` |
|---|---|---|---|---|---|
| Usuario (login) | acepta | acepta (503 `DASHBOARD_NOT_SYNCHRONIZED`: sin eventos) | 200 | 200 | solo lo propio |
| Servicio (client credentials) | acepta | 403 `USER_IDENTITY_REQUIRED` | 403 | 403 | todo |
| Vencido, otra firma, `alg: none`, sin `sub` | 401 | — | — | — | — |

Los dos tipos de token se firman igual y se distinguen solo por `kind`: un
servicio no pasa por persona en ningún servicio del M4 ni en el M3.

## 4. Matriz de compatibilidad de la cookie

| Atributo | M3 | Topología actual (HTTP, mismo origen) | Con HTTPS en NGINX |
|---|---|---|---|
| Nombre `pubtube_refresh` | fijo | OK: la UI no la lee (HttpOnly) | OK |
| `HttpOnly` | sí | OK | OK |
| `Secure` | sí; obligatorio con `APP_ENV=prod` | **el navegador la descarta: falla la recarga** | OK |
| `SameSite=strict` | por defecto | OK: misma página, mismo sitio | OK |
| `Domain` | sin `Domain`: solo el host que respondió | OK: es el host público de NGINX | OK |
| `Path=/api/auth` | fijo | OK: `refresh` y `logout` van por esa ruta, directo o por el gateway | OK |
| `Max-Age` | 7 días con `remember`; sin él, cookie de sesión | OK | OK |
| Rotación | cada refresh; reusar una revoca toda la familia | verificado | verificado |
| CSRF | `X-CSRF-Protection` obligatoria y `Origin` en `AUTH_ALLOWED_ORIGINS` | el gateway la deja pasar en CORS | igual |
| `Set-Cookie` por el gateway | — | se conserva (`headers.raw`) | igual |
| `Cookie` hacia el M3 | — | se reenvía | igual |
| `credentials: 'include'` | — | la UI lo usa en login, refresh y logout | igual |
| `X-Forwarded-Proto` | el M3 no lo usa: `Secure` sale de la configuración | — | NGINX puede terminar TLS sin cambios en el M3 |

Cross-origin y cross-site no son lo mismo. Si la UI pasara a otro puerto del
mismo host, sería **cross-origin pero same-site**, porque el puerto no cuenta
para el sitio: haría falta CORS con el origen exacto y credenciales (el
gateway ya lo soporta con `GATEWAY_CORS_ORIGINS`), y `SameSite=strict` seguiría
sirviendo. Si quedara en otro dominio registrable o con otro esquema, sería
**cross-site**: haría falta además `AUTH_COOKIE_SAMESITE=none`, que exige
`Secure` y HTTPS, y el origen en `AUTH_ALLOWED_ORIGINS`.

## 5. Causas raíz confirmadas

| # | Causa | Dueño | Evidencia | Estado |
|---|---|---|---|---|
| 1 | `dashboard.api.ts` sin `Authorization` | UI | código; VPS: `/api/dashboard` sin token 401, con token pasa la autenticación | pendiente (UI) |
| 2 | `/api/content` antes de `restoreSession` y sin `withSession` | UI | código: `LibraryScreen.onMounted` corre antes que `StudioWorkspace.onMounted` | pendiente (UI) |
| 3 | Borde solo HTTP: la cookie `Secure` se descarta | M4 | VPS: `Set-Cookie: …; Secure` por HTTP; curl tampoco la guarda | pendiente (M4: TLS) |
| 4 | Secreto leído con `$(cat)` en vez de `.strip()` | M3 (y M4) | variante 3a: 401 con CRLF | **corregido en el M3** (`JWT_SECRET_FILE`); el M4 debe usarlo |
| 5 | Arranque con clave de ejemplo en prod | M3 | variante 2 sobre `dev`: login 500 con `/health` en 200 | **corregido** |
| 6 | `iss`/`aud` sin fuente común | M4 | variante 4b: 401 | pendiente (M4) |

Fuera de la autenticación, en la VPS: `GET /api/content` con token responde
502 (`Upstream module unavailable: module1`), y el dashboard responde 503
porque no tiene configurada la proyección.

## 6. Cambios en el M3

| Archivo | Cambio |
|---|---|
| `app/config.py` | `JWT_SECRET_FILE` con la regla de lectura del M4. Validación al arrancar: clave de ejemplo o corta en prod, cookie sin `Secure` en prod, `SameSite=none` sin `Secure`, algoritmo fuera de HS256/384/512. `hide_input_in_errors=True` para que un error no copie secretos al log |
| `app/services/tokens.py` | usa las constantes compartidas; conserva la guarda al firmar |
| `tests/test_auth_gateway_compat.py` | 43 pruebas: configuración, contrato con los tres verificadores del M4, flujo de recarga y logs |
| `scripts/verificacion_gateway_auth/` | `run.sh` y `verificar.py`: prueba contra las imágenes reales del M4 |
| `scripts/verificacion_issue11/run.sh` | pasa a `APP_ENV=dev` (prueba por HTTP con curl) |
| `.env.example`, `README.md`, `docs/gateway-auth-usuarios.md` | `JWT_SECRET_FILE`, las nuevas reglas de producción y §4 actualizada |
| `ADR/0012-secreto-jwt-y-guardas-de-produccion.md` | la decisión |

No cambian rutas, cuerpos, claims ni atributos de la cookie: el contrato con
la UI y el M4 queda igual.

## 7. Variables de producción

Sin valores. Del M3 (`envsModulos/envmodulo3`, salvo las que el compose ya
fija):

| Variable | Nota |
|---|---|
| `APP_ENV` | `prod` (la fija el compose) |
| `PORT` | `8000` (la fija el compose) |
| `DATABASE_URL` | host `postgres:5432` |
| `JWT_SECRET_FILE` | recomendado: `/run/secrets/jwt_secret`. Si no, `JWT_SECRET_KEY` como hoy |
| `JWT_ALGORITHM` | igual al del M4 (`HS256`) |
| `JWT_ISSUER`, `JWT_AUDIENCE` | iguales a los del M4, o vacías en los cuatro servicios |
| `JWT_ACCESS_TOKEN_MINUTES` | opcional, 30 por defecto |
| `AUTH_CLIENTS` | clientes de servicio (`scripts/generar_cliente.py`) |
| `AUTH_REFRESH_TOKEN_DAYS` | opcional, 7 por defecto |
| `AUTH_COOKIE_SECURE` | no definirla (es `true`); `false` impide arrancar en prod |
| `AUTH_COOKIE_SAMESITE` | `strict` mientras la UI comparta sitio con el gateway |
| `AUTH_ALLOWED_ORIGINS` | origen público exacto de la UI (con HTTPS, `https://…`) |
| `EVENT_TRANSPORT`, `AMQP_URL`, `AMQP_EXCHANGE` | `amqp` y el broker de `messaging-internal`; hoy la VPS informa `log` |
| `PUBLISHER_MODE`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `OAUTH_REDIRECT_URI`, `OAUTH_TOKEN_ENCRYPTION_KEY` | solo para publicar en YouTube |
| `MODULE1_BASE_URL` | `http://module1-api:8000` |

Del lado del M4: `secrets/jwt_secret` legible por el uid 999,
`JWT_ALGORITHM`, `JWT_ISSUER`, `JWT_AUDIENCE`, `GATEWAY_CORS_ORIGINS` (solo
si la UI cambia de origen) y `M3_POSTGRES_*`.

## 8. Cambios que debe hacer el M4

1. **HTTPS en NGINX.** Es lo único que falta para que la sesión sobreviva a
   una recarga. Certificado para el dominio o la IP, redirección de HTTP a
   HTTPS y `X-Forwarded-Proto` como ya está.
2. **Arranque del M3 con `JWT_SECRET_FILE`** en vez de `$(cat)`, y `iss`/`aud`
   de la misma fuente que los demás servicios:

   ```diff
    module3-api:
      environment:
        APP_ENV: prod
        PORT: "8000"
        JWT_ALGORITHM: "${JWT_ALGORITHM:-HS256}"
   -    JWT_AUDIENCE: ""
   +    JWT_ISSUER: "${JWT_ISSUER:-}"
   +    JWT_AUDIENCE: "${JWT_AUDIENCE:-}"
   +    JWT_SECRET_FILE: /run/secrets/jwt_secret
      secrets:
        - jwt_secret
   -  command:
   -    - sh
   -    - -c
   -    - |
   -      set -eu
   -      export JWT_SECRET_KEY="$$(cat /run/secrets/jwt_secret)"
   -      test -n "$${JWT_SECRET_KEY}"
   -      alembic upgrade head
   -      exec uvicorn app.main:app --host 0.0.0.0 --port "$${PORT}"
   ```

   El `CMD` del Dockerfile ya corre `alembic upgrade head` y `uvicorn` en
   `${PORT}`. El comando actual sigue funcionando con esta rama: el cambio se
   puede hacer después del merge.
3. **Permisos del secreto.** Compose sin Swarm monta `secrets/jwt_secret` con
   los permisos del host. Las imágenes del M4 corren como root, pero el M3
   corre como `app` (uid 999): con `0600` de root no arranca (variante 5).
   Usar `0444`, o dueño o grupo 999.
4. **`AUTH_ALLOWED_ORIGINS`** en `envmodulo3` con el origen público de la UI.
5. Fuera de la autenticación: levantar el M1 (502), configurar la proyección
   del dashboard y los eventos AMQP del M3. Si se necesita, publicar
   `GET /api/publish` (historial, ADR-0011) y las rutas `/oauth2/*` para
   conectar YouTube.

## 9. Cambios que debe hacer la UI

Fuera del alcance de este repositorio:

- `dashboard.api.ts`: usar `apiFetch`/`apiRequest`, que agregan el token, y
  envolver la llamada en `withSession`.
- `content.api.ts`: envolver las llamadas en `withSession`.
- Recuperar la sesión antes de montar las pantallas (por ejemplo,
  `await restoreSession()` en `main.ts` antes de `app.mount`), o hacer que
  `LibraryScreen` espere a que `session.status` deje de ser `unknown` o
  `restoring`.

## 10. Evidencia

### Pruebas unitarias e integración del M3

`python:3.12-slim`, con las dependencias fijadas de `requirements-dev.txt`:

| | `dev` (4bfc298) | esta rama |
|---|---|---|
| `pytest` | 453 passed, 2 skipped | **496 passed, 2 skipped**, cobertura 97 % |
| `tests/test_auth_gateway_compat.py` | 21 passed, 22 failed (las de configuración) | 43 passed |
| `ruff check app tests scripts` | — | sin errores |

Las 21 pruebas de contrato y de flujo pasan también sobre `dev`: el contrato
JWT y la cookie ya eran compatibles. Las 22 que fallan en `dev` son las de la
corrección.

### Contra las imágenes reales del M4

`bash scripts/verificacion_gateway_auth/run.sh` (M4 `0db04fd`, clave efímera):

| Variante | `dev` | esta rama |
|---|---|---|
| 1. Arranque actual del compose: flujo completo y logs sin tokens ni clave (46 chequeos) | OK | OK |
| 2. `JWT_SECRET_FILE` | login 500 (lo ignora y firma con la clave de ejemplo) | OK |
| 3a. Secreto CRLF con `$(cat)` | 401 en el gateway | 401 en el gateway (lo corrige el punto 8.2) |
| 3b. Secreto CRLF con `JWT_SECRET_FILE` | login 500 | OK |
| 4a. `iss`/`aud` iguales en el M3 y el M4 | login 500 (ignora el archivo) | OK |
| 4b. `iss`/`aud` solo en el M4 | 401 | 401 (lo corrige el punto 8.2) |
| 5a/5b. Secreto `0600` de root | no arranca: `Permission denied` | no arranca y dice `PermissionError … uid 999` |
| 5c. `APP_ENV=prod` con `AUTH_COOKIE_SECURE=false` | arranca | no arranca |

El flujo completo cubre registro, login, claims, `/me`, notificaciones,
dashboard, publicación propia y ajena, recarga con rotación, reuso de cookie,
logout, CSRF, `Origin` no permitido, preflight CORS, tokens vencidos o con
otra firma, `alg: none`, sin `sub`, y token de servicio.

### En la VPS (2026-12-14)

- `POST /api/auth/login` → `Set-Cookie: pubtube_refresh=…; HttpOnly;
  Max-Age=604800; Path=/api/auth; SameSite=strict; Secure`, por HTTP.
- Con la cookie puesta a mano: refresh 200 con cookie rotada; reusar la
  anterior, 401; refresh sin `X-CSRF-Protection`, 403.
- Con el token de usuario: `/api/auth/me` 200, `/api/notifications` 200,
  `/api/dashboard` 503 (pasó la autenticación) y `/api/content` 502 (M1 caído).
  Sin token, los tres responden 401 en el gateway.
- `GET /api/publish/health`: `publisherMode: mock`, `eventTransport: log`.

## 11. Riesgos y dependencias pendientes

- **HTTPS del M4.** Sin él, la sesión se pierde en cada recarga. Bloquea el
  criterio "la sesión se recupera al recargar" en la VPS; el flujo funciona
  con HTTPS o en `localhost`.
- **Correcciones de la UI** (sección 9). Sin ellas, el dashboard da 401
  siempre y el catálogo puede darlo al cargar, aunque haya HTTPS.
- **Logout y JWT.** El logout revoca la cookie, pero el JWT emitido sigue
  valiendo hasta su `exp`, como máximo 30 minutos (ADR-0009). La UI lo
  descarta de la memoria.
- **Propiedad del contenido.** `POST /api/publish/schedule` no comprueba en el
  M1 que el `contentId` sea del usuario: un usuario puede programar un
  contenido ajeno si conoce su id. Requiere un contrato con el M1.
- **Rutas del gateway.** `POST /api/publish/{id}/now` está en el gateway pero
  el M3 no la implementa (404). `GET /api/publish` y `/oauth2/*` no están en el
  gateway.
- **Reloj.** El gateway valida `iat` sin tolerancia. En el mismo host no
  importa; si el M3 se mueve a otra máquina, hace falta NTP.
- **Cuenta de diagnóstico.** `diag-502-1797270414@example.com` quedó
  registrada en la base del M3 de la VPS durante el diagnóstico del 502.
