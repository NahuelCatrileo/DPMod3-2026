# Informe de pruebas — issue #11 (cuentas de usuario y sesiones)

2026-10-28 · Módulo 3 (Equipo C) · ADR-0009 · Actualizado 2026-12-07

## Resumen

**El flujo completo funciona a través del gateway desplegado en la VPS**
(2026-12-07): 25 chequeos pasan y ninguno falla. Con eso se cumple la condición
de cierre del issue #11.

- El Módulo 3 cumple los criterios que dependen de él, verificados sobre
  PostgreSQL 16 con `APP_ENV=prod` (2026-10-28, secciones siguientes).
- El 2026-12-07 el Equipo D integró en el gateway su propia implementación de
  las rutas de sesión (`PubTube-Mod4` `develop` en `baba783`, commit
  `3bab004`). Ya no hace falta `gateway-issue-11.patch`, que queda solo como
  referencia de la verificación de octubre.
- Quedan dos pendientes que no impiden cerrar el issue, pero sí que el login
  funcione completo **en un navegador** contra la VPS (ver
  [Pendiente](#pendiente-fuera-del-módulo-3)): la cookie `Secure` por HTTP y
  CORS.

### Verificación en la VPS (2026-12-07)

Gateway público `http://148.116.105.83:8000`, con el Módulo 3 desplegado en
modo mock. Pasos del mensaje del Equipo D y flujo de la sección 10 completo,
con dos cuentas y una publicación de prueba programada a +2 minutos:

| Paso | Resultado |
|---|---|
| `GET /api/health` | 200 |
| `register` · el mismo correo · `register` con el alias `username` | 201 · 409 `DUPLICATE_CONTENT` · 201 |
| Nombre con tildes enviado en UTF-8 (`José Muñoz`) | Se guarda tal cual |
| `login` con contraseña incorrecta · `login` | 401 sin `Set-Cookie` · 200 con `access_token`, `token_type: Bearer`, `expires_in: 1800`, `kind: user` |
| Cookie del login | `pubtube_refresh; HttpOnly; Max-Age=604800; Path=/api/auth; SameSite=strict; Secure` |
| `/api/auth/me` sin token · con token | 401 · 200 con la cuenta correcta |
| `/api/content/health`, `/api/events/health`, `/api/publish/health` | 401 sin token · 200 con token |
| Ana programa · Ana consulta · Beto consulta | 202 · 200 · 404 |
| `refresh` sin `X-CSRF-Protection` · con ella | 403 · 200 con JWT nuevo y cookie rotada |
| Reusar la cookie anterior · la nueva después del reuso | 401 · 401 (se revoca la sesión) |
| `logout` · `refresh` con la cookie de antes del logout | 204 con la cookie borrada · 401 |
| Token alterado | 401 |
| La publicación se ejecuta | `pending → published` |
| `POST /api/auth/token` por el gateway | Llega al Módulo 3 (401 con un cliente inexistente) |

Los pasos con cookie se probaron enviando la cookie explícita, como un
cliente por HTTPS. Por HTTP, un navegador no la guarda: ver Pendiente.

El mismo día, en local y sin Docker, se verificó el gateway `develop`
`baba783` contra el Módulo 3 de `dev` (`a258765`) con la cookie `Secure`
activada: sus 118 tests pasan y `flujo_gateway.sh` da 26 PASS, 0 FAIL, con
cliente de servicio incluido.

## Versiones probadas

| Componente | Versión |
|---|---|
| Módulo 3 anterior | `dev` en `8bd50b2` (migración `0003`) |
| Módulo 3 nuevo | rama `feat/ISSUE-11-modelo-usuario-csrf` (migración `0004`) |
| Gateway parcheado | `PubTube-Mod4` `develop` en `7b8b2b3` + `scripts/verificacion_issue11/gateway-issue-11.patch` |
| Gateway oficial | imagen `ghcr.io/tilininsano312/pubtube-mod4:develop` |
| Base de datos | `postgres:16-alpine` |

Estas son las versiones de la verificación de octubre. La del 2026-12-07 usó
el gateway de la VPS y, en local, `PubTube-Mod4` `develop` en `baba783` con el
Módulo 3 de `dev` en `a258765`.

## Pruebas automatizadas

| Suite | Resultado |
|---|---|
| Módulo 3: `pytest`, más `ruff check app tests` | 407 pasan, 1 omitida · cobertura 95,8 % (umbral de la DoD: 70 %) |
| Pruebas del issue #11 en el Módulo 3 | 93: `test_user_auth.py`, `test_publish_ownership.py`, `test_migraciones.py`, `test_auth_token.py`, `test_auth_jwt.py` |
| Gateway con el parche: `pytest`, más `ruff --select E4,E7,E9,F` | 108 pasan (103 que ya existían y 5 nuevos) |
| Mutaciones (¿los tests fallan si se quita la protección?) | 14 de 14 detectadas |

Las mutaciones quitaron, una por vez:
- el control de dueño;
- la detección de reuso del refresh;
- la revocación en el logout;
- el vencimiento del refresh;
- la restricción de `/me` a usuarios;
- el hash de la contraseña;
- la cabecera CSRF;
- la revisión de `Origin`;
- el claim `kind`;
- el rechazo de clientes con `role: user`;
- la excepción de admin;
- la conversión de UUID en la migración de SQLite;
- el alias `username`;
- el rol de la cuenta en el JWT.

En todos los casos la suite falló.

## Prueba de extremo a extremo

`bash scripts/verificacion_issue11/run.sh` simula la actualización que va a
hacer la VPS:

1. PostgreSQL con publicaciones y una credencial OAuth cargadas en la
   migración `0002`.
2. El Módulo 3 anterior (`0003`) registra dos cuentas, abre una sesión y
   programa una publicación, a través del gateway.
3. El Módulo 3 nuevo arranca sobre la misma base y migra a `0004`.
4. Todo lo de abajo se comprueba a través del gateway, con
   `MODULE3_URL=http://module3-api:8000`.

Para reproducir las condiciones de la VPS, el módulo corre con `APP_ENV=prod`
y `AUTH_COOKIE_SECURE=false`, porque la prueba va por HTTP, igual que la VPS
hoy. También corre con `AUTH_ALLOWED_ORIGINS=https://pubtube.example`. La
clave JWT y el cliente de servicio son efímeros: no son credenciales reales.

| Grupo | Chequeos | Resultado |
|---|---|---|
| Sección 10: flujo obligatorio a través del gateway | 17 | PASS |
| Migración 0003 → 0004 sobre la base existente (C14) | 14 | PASS |
| OpenAPI (C18) | 7 | PASS |
| Casos de error: registro, login, JWT vencido o alterado, `sub` faltante, reuso de refresh | 15 | PASS |
| CSRF | 5 | PASS |
| Servicios: `/api/auth/token`, `kind`, acceso a todas las publicaciones | 8 | PASS |
| Rol de la cuenta en el JWT | 2 | PASS |
| PostgreSQL, Argon2id y hash del refresh | 6 | PASS |
| **Total** | **74** | **74 PASS, 0 FAIL** |
| Gateway `develop` oficial, sin el parche (dependencia del M4) | 3 | `register` 401, `login` 401; el JWT de usuario en `/api/publish/*` sí pasa (200) |

<details>
<summary>Salida completa de la corrida</summary>

```text
== C14 · Migración 0003 → 0004 sobre la base existente
PASS | C14 | versión de alembic: 0004
PASS | C14 | columnas de app_user (sección 2): id:uuid:NO,email_normalized:character varying(255):NO,display_name:character varying(80):NO,password_hash:text:NO,is_active:boolean:NO,created_at:timestamp with time zone:NO,updated_at:timestamp with time zone:NO,role:character varying(30):NO
PASS | C14 | role por defecto 'user': 'user'::character varying
PASS | C14 | is_active por defecto true: true
PASS | C14 | única restricción UNIQUE: email_normalized: app_user_email_normalized_key
PASS | C14 | refresh_token.user_id es UUID con FK: uuid refresh_token_user_id_fkey
PASS | C14 | publicaciones previas a 0003 intactas y sin dueño: 2
PASS | C14 | credencial OAuth intacta: 1
PASS | C14 | cuentas de la versión anterior conservadas: vieja@example.com|vieja|user
PASS | C14 | la cuenta previa entra con su contraseña: 200
PASS | C14 | y conserva su id: 8266a2fe-a34f-4aab-9bf8-2fc362e59d4d
PASS | C14 | la sesión abierta antes de migrar sigue sirviendo: 200
PASS | C14 | el token previo (sin kind) ve su publicación: 200
PASS | C14 | el token previo de otro usuario no la ve: 404
== C18 · OpenAPI del módulo
PASS | C18 | OpenAPI documenta /api/auth/register: true
PASS | C18 | OpenAPI documenta /api/auth/login: true
PASS | C18 | OpenAPI documenta /api/auth/me: true
PASS | C18 | OpenAPI documenta /api/auth/refresh: true
PASS | C18 | OpenAPI documenta /api/auth/logout: true
PASS | C18 | OpenAPI documenta /api/auth/token: true
PASS | C18 | OpenAPI: registro con displayName: true
== S10 · Flujo obligatorio a través del gateway
PASS | S10 | POST /api/auth/register: 201
PASS | S10 | register guarda display_name y email normalizado: Ana Pérez ana@example.com user
PASS | S10 | register acepta username como alias: 201 beto
PASS | S10 | POST /api/auth/login: 200
PASS | S10 | login deja la refresh cookie (HttpOnly, Path=/api/auth): si
PASS | S10 | JWT: sub, role y kind: ca7ea409-547b-4a6f-a090-fadbcc838a05 user user
PASS | S10 | GET /api/auth/me: 200
PASS | S10 | /me identifica a ana: ca7ea409-547b-4a6f-a090-fadbcc838a05 Ana Pérez
PASS | S10 | POST /api/publish/schedule: 202
PASS | S10 | propietario asociado en PostgreSQL: ca7ea409-547b-4a6f-a090-fadbcc838a05
PASS | S10 | GET status: 200 para el propietario: 200
PASS | S10 | GET status: rechazo para otro usuario: 404
PASS | S10 | POST /api/auth/refresh: 200
PASS | S10 | refresh entrega un JWT nuevo: true
PASS | S10 | refresh rota la cookie: distinta
PASS | S10 | POST /api/auth/logout: 204
PASS | S10 | POST /api/auth/refresh tras logout: 401
== Casos de error
PASS | C04 | correo duplicado (espacios y mayúsculas): 409 DUPLICATE_CONTENT
PASS | ERR | display_name repetido sí se permite: 201
PASS | ERR | registro inválido (contraseña corta): 422 INVALID_METADATA
PASS | ERR | registro con display_name de 81 caracteres: 422
PASS | ERR | el registro no deja elegir rol: 201 user
PASS | ERR | contraseña incorrecta: 401 UNAUTHORIZED
PASS | ERR | login fallido no deja cookie: no
PASS | ERR | correo inexistente: 401 UNAUTHORIZED
PASS | C07 | /me sin token: 401
PASS | C07 | JWT alterado (role→admin) en el gateway: 401
PASS | C07 | JWT alterado directo al módulo: 401
PASS | C07 | JWT vencido: 401
PASS | GW | JWT sin sub: lo rechaza el gateway: gateway
PASS | C10 | reusar un refresh ya rotado: 401
PASS | C10 | el reuso revoca también el refresh vigente: 401
== CSRF (fase 2 del issue)
PASS | CSRF | refresh sin X-CSRF-Protection: 403 UNAUTHORIZED
PASS | CSRF | logout sin X-CSRF-Protection: 403
PASS | CSRF | Origin no permitido: 403
PASS | CSRF | la sesión sobrevive a los intentos rechazados (Origin de la UI): 200
PASS | CSRF | login solo acepta JSON (text/plain): 422
== C09 / C13 · Servicios (client credentials) y rol de la cuenta
PASS | C13 | /api/auth/token por el gateway oficial: 200
PASS | C13 | /api/auth/token por el gateway parcheado: 200
PASS | C09 | token de servicio: role y kind: service service
PASS | C13 | secreto de cliente incorrecto: 401
PASS | C13 | el servicio programa: 202
PASS | C13 | el servicio ve la publicación de ana: 200
PASS | C13 | el servicio ve una publicación previa a 0003: 200
PASS | C12 | un usuario no ve publicaciones sin dueño: 404
PASS | C09 | token de servicio en /me: 403 UNAUTHORIZED
PASS | ROL | role de la columna va al JWT: admin user
PASS | ROL | un usuario admin ve publicaciones ajenas: 200
== C02 / C03 · PostgreSQL y Argon2id
PASS | C02 | cuentas en app_user: 6
PASS | C03 | hashes que no son $argon2id$: 0
PASS | C03 | contraseñas en claro: 0
PASS | SEG | el valor de la cookie no está en la base: 0
PASS | SEG | sí está su SHA-256: 1
== Gateway develop sin el parche (dependencia del Módulo 4)
PEND | C15 | register por el gateway oficial: 401
PEND | C15 | login por el gateway oficial: 401
PEND | C15 | JWT de usuario por el gateway oficial (publish/status del dueño): 200
RESULTADO M3 + gateway parcheado: 74 PASS, 0 FAIL
```

</details>

### Downgrade de `0004` en PostgreSQL

Probado a mano sobre la base de la corrida anterior:

- **Con dos cuentas con el mismo `display_name`,** el downgrade falla al
  recrear `username` único. La base queda en `0004` sin cambios, porque
  PostgreSQL revierte todo el DDL de la migración.
- **Sin nombres repetidos,** vuelve a `0003`. Las 5 cuentas y las 12 sesiones
  conservan su FK.
- **Un `upgrade` posterior** vuelve a `0004` sin errores.

## Criterios de aceptación (sección 9 del issue)

| # | Criterio | Estado | Evidencia |
|---|---|---|---|
| 1 | Un usuario puede registrarse | ✅ | S10: `register` 201 |
| 2 | Los usuarios se guardan en PostgreSQL | ✅ | C02 y C14: columnas de la sección 2 en PostgreSQL 16 |
| 3 | Contraseñas como hash Argon2id | ✅ | C03: 0 hashes sin `$argon2id$`, 0 en claro |
| 4 | No se registran correos duplicados | ✅ | C04: 409, aunque cambien espacios y mayúsculas |
| 5 | Un usuario registrado puede iniciar sesión | ✅ | S10: `login` 200 |
| 6 | El login devuelve un JWT válido | ✅ | S10: `sub`, `role` y `kind`; lo aceptan el gateway y el módulo |
| 7 | JWT vencidos o alterados rechazados | ✅ | C07: vencido, `role` cambiado a `admin` (en el gateway y en el módulo), sin token. GW: sin `sub` |
| 8 | `/me` identifica al usuario | ✅ | S10: id y `displayName` correctos |
| 9 | Los tokens de servicio no se confunden con usuarios | ✅ | C09: `kind: service`, 403 en `/me`; la configuración rechaza clientes con `role: user` |
| 10 | Refresh renueva e invalida el anterior | ✅ | S10 y C10: cookie rotada; el reuso revoca toda la sesión |
| 11 | Logout impide reutilizar el refresh | ✅ | S10: 401 tras el logout |
| 12 | Publicaciones protegidas por propietario | ✅ | S10: 200 para el dueño y 404 para otro. C12, ROL |
| 13 | Los clientes de servicio mantienen su funcionalidad | ✅ | C13: `/api/auth/token` por los dos gateways; ven todas las publicaciones |
| 14 | Migraciones sobre una base existente | ✅ | C14: 0002 → 0003 → 0004 con datos, más el downgrade |
| 15 | El gateway expone las rutas nuevas | ✅ | VPS (2026-12-07): flujo de la sección 10 completo por el gateway, 25 PASS. `develop` `baba783` del Equipo D, implementación propia |
| 16 | Integración con JWT reales | ✅ | Todos los tokens del E2E los emite el módulo; el CI hace lo mismo con la imagen del gateway |
| 17 | Toda la suite termina correctamente | ✅ | 407 tests en M3; 108 en el gateway con el parche (octubre) y 118 en su `develop` `baba783` (2026-12-07) |
| 18 | Documentación y OpenAPI al día | ✅ | C18; `docs/contratos/rest.md`, `docs/contratos/openapi.json` (exportado el 07-12), `docs/gateway-auth-usuarios.md`, ADR-0009 |

## Pendiente, fuera del Módulo 3

Resueltos el 2026-12-07: el gateway publica las rutas (criterio 15) y el
Módulo 3 desplegado en la VPS ya tiene las cuentas (el registro y el login
funcionan, así que la migración `0004` está aplicada).

Siguen pendientes, y ninguno bloquea el cierre del issue:

1. **La cookie de sesión no funciona en un navegador por HTTP.** El Módulo 3
   de la VPS la marca `Secure` y el gateway se sirve por HTTP en una IP. Los
   navegadores no guardan una cookie `Secure` de un sitio HTTP que no sea
   `localhost`. El login funciona, pero al recargar se pierde la sesión, el
   logout no revoca la sesión en el servidor y a los 30 minutos hay que entrar
   de nuevo. Solución: HTTPS en la VPS. Mientras tanto,
   `AUTH_COOKIE_SECURE=false` en el `.env` del Módulo 3 de la VPS (por HTTP la
   cookie viaja sin cifrar de todos modos).
2. **CORS.** Antes del login, el navegador envía un `OPTIONS` de verificación
   y el gateway lo responde 401, sin cabeceras `Access-Control-*`. Una UI
   servida desde otro origen no puede llamar al gateway. Funciona si la UI se
   sirve en el mismo origen que el gateway (recomendado) o con el proxy de
   Vite en desarrollo. Opciones en `gateway-auth-usuarios.md`, sección 4.
3. **CI del Módulo 3.** El paso de sesión todavía crea la cuenta y la sesión
   directo en el módulo. Con el gateway actual puede ir entero por el gateway
   (`m3` → `$gw` en ese paso del workflow).
4. **Frontend.** Las vistas de sesión, programación y seguimiento están
   conectadas en la rama `feature/module3-publicaciones` del fork
   `Christian21321/PubTube-ui`, propuesta a `develop` de PubTube-ui
   (`docs/module3/frontend.md` en esa rama).

## Cómo reproducir

Contra un gateway que ya está corriendo (local, el `develop` del Equipo D o la
VPS), sin Docker. Solo usa `curl` y Python 3:

```bash
bash scripts/verificacion_issue11/flujo_gateway.sh http://148.116.105.83:8000
bash scripts/verificacion_issue11/flujo_gateway.sh http://localhost:8000 <client_id> <client_secret>   # incluye /api/auth/token
```

Crea dos cuentas de prueba y una publicación a +5 minutos, que en modo mock se
ejecuta y no deja un job pendiente. Envía la cookie de sesión explícita, así que
funciona también por HTTP con la cookie `Secure`. Entre dos corridas espere un
minuto: el gateway limita login y register a 10 por minuto.

La verificación completa de octubre, que además simula la actualización de la
base y prueba en PostgreSQL 16, sigue disponible con Docker y git:

```bash
GATEWAY_REF=develop GATEWAY_PATCH= bash scripts/verificacion_issue11/run.sh   # develop del M4 tal cual
bash scripts/verificacion_issue11/run.sh            # versión de octubre: develop 7b8b2b3 + parche
```

Construye las imágenes, levanta todo en una red propia y la borra al terminar.
