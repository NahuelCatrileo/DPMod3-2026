# Informe de pruebas — issue #27: cuenta viewer de prueba en DEV

2026-12-20 · Módulo 3 (Equipo C) · Pedido del Módulo 4 · Rama `feat/ISSUE-27-cuenta-viewer-dev`

## Qué pidió el M4

Para el E2E de US-D8.2, el gateway necesita una cuenta descartable de DEV con
`role=viewer` (matriz RBAC de US-D8.1,
[PubTube-Mod4#48](https://github.com/TilinInsano312/PubTube-Mod4/issues/48)).
El issue pide documentar y verificar cómo asignar ese rol con el mecanismo de
operación vigente: login y refresh deben emitir `kind=user`, `role=viewer` y el
mismo `sub`, el registro ordinario conserva `user` e ignora el rol que manda el
cliente, y no se agrega una API de administración.

## Qué cambió

| Dónde | Cambio |
|---|---|
| `docs/cuenta-viewer-dev.md` | Procedimiento: registro por el gateway, `UPDATE app_user SET role = 'viewer'` con psql (servicio `module3-db` en el compose del M4, `postgres` en el del M3), verificación de login, refresh y `/api/auth/me`, y desactivación al terminar. |
| `tests/test_user_auth.py` | El test de registro cubre `role` `admin` y `viewer`. Dos tests nuevos: login y dos refresh de una cuenta `viewer`, y el rol que llega en el próximo refresh de una sesión abierta antes del cambio. |
| `tests/test_publish_ownership.py` | Un `viewer` solo ve sus publicaciones, como `user`. |
| `scripts/verificacion_issue27/` | Verificación de extremo a extremo con PostgreSQL y el M3 reales. |
| `app/infra/models.py`, `docs/integracion-m4-publicaciones.md`, `docs/compatibilidad-auth-gateway.md`, `README.md` | Referencias a la guía y a `viewer` como rol de cuenta. |

**El código de autenticación no cambió.** El M3 ya copiaba al JWT el rol de la
columna `app_user.role` en cada login y cada refresh, y el registro ya ignoraba
el rol del cliente (ADR-0009). Lo que faltaba era documentarlo y probarlo para
`viewer`.

## Resultados

### Suite unitaria

`pytest` en `python:3.12-slim` (la base del `Dockerfile`): **565 pasan**, 3
omitidas (las dos pruebas contra RabbitMQ real y la del canal real de YouTube),
con 97 % de cobertura. `ruff check app tests scripts` sin hallazgos.

Las pruebas nuevas fallan con cada una de estas mutaciones del código:

| Mutación | Pruebas que fallan |
|---|---|
| El token lleva siempre `role=user` | 3: las dos de `viewer` y `test_el_rol_de_la_cuenta_va_en_el_jwt` |
| El refresh no relee el rol de la cuenta | 2: las dos de `viewer` |
| `viewer` ve todas las publicaciones, como `admin` | `test_un_usuario_viewer_solo_ve_lo_suyo` |
| El registro guarda otro rol que `user` | `test_registro_ignora_el_rol_que_manda_el_cliente` (`admin` y `viewer`) |

### De extremo a extremo

`bash scripts/verificacion_issue27/run.sh`: PostgreSQL 16 y el M3 de esta
rama, con el mismo SQL de la guía.

```text
--- 1. Registro por la API (guía, paso 1)
OK   registro con role=viewer en el cuerpo crea user (viewer-d82@example.com) -> 201 user
OK   registro con role=viewer en el cuerpo crea user (control-d82@example.com) -> 201 user
OK   login antes de asignar el rol -> 200
OK   JWT antes del cambio: sub de la cuenta, kind=user, role=user -> ('958284d8-…', 'user', 'user')
--- 2. Rol asignado con psql (guía, paso 2). Se repite: es idempotente
 958284d8-… | viewer-d82@example.com | viewer | t
UPDATE 1
OK   asignación
UPDATE 1
OK   asignación repetida
--- 3. Login, refresh y /api/auth/me (guía, paso 3)
OK   refresh de la sesión abierta antes del cambio -> 200
OK   esa sesión recibe role=viewer sin volver a iniciar sesión -> ('958284d8-…', 'user', 'viewer')
OK   login de la cuenta viewer -> 200
OK   login: kind=user, role=viewer, sub de la cuenta -> ('958284d8-…', 'user', 'viewer')
OK   refresh 1: 200 y cookie rotada -> 200
OK   refresh 1: kind=user, role=viewer, mismo sub -> ('958284d8-…', 'user', 'viewer')
OK   refresh 2: 200 y cookie rotada -> 200
OK   refresh 2: kind=user, role=viewer, mismo sub -> ('958284d8-…', 'user', 'viewer')
OK   /api/auth/me con el token del refresh -> 200 958284d8-… viewer
OK   la cuenta de control sigue en role=user -> ('67ba434c-…', 'user', 'user')
--- 4. Desactivar la cuenta al terminar (guía, paso 4)
 958284d8-… | viewer-d82@example.com | viewer | f
UPDATE 1
OK   desactivación
OK   cuenta desactivada: login rechazado -> 401
OK   cuenta desactivada: refresh rechazado -> 401
--- Todo verificado
```

Los JWT se verifican con la clave del módulo, no solo se decodifican.

### Los comandos de la guía, tal cual

Los cuatro bloques de `docs/cuenta-viewer-dev.md` se extrajeron del markdown y
se ejecutaron sin cambios contra un M3 real: los de curl y jq en un contenedor
Alpine, los de psql con `docker exec` en lugar de `docker compose exec`. El M3
corrió con `AUTH_COOKIE_SECURE=true`, así que la cookie llegó `Secure` por
HTTP, como en el DEV del M4.

```text
paso 1  {"status":"ok","data":{"id":"82f58dbb-…","role":"user",…}}
paso 2  82f58dbb-… | viewer-d82@example.com | viewer | t   UPDATE 1
paso 3  {"sub":"82f58dbb-…","kind":"user","role":"viewer"}   (login)
        {"sub":"82f58dbb-…","kind":"user","role":"viewer"}   (refresh)
        {"status":"ok","data":{"id":"82f58dbb-…","role":"viewer",…}}
paso 4  82f58dbb-… | viewer-d82@example.com | viewer | f   UPDATE 1
```

## Criterios del issue

| Criterio | Resultado | Evidencia |
|---|---|---|
| Documentar cómo asignar `viewer` con el mecanismo vigente | ✅ | `docs/cuenta-viewer-dev.md`; bloques ejecutados tal cual |
| Login emite `kind=user`, `role=viewer` | ✅ | E2E paso 3; `test_cuenta_viewer_login_y_refresh_con_el_mismo_sub` |
| Refresh emite lo mismo, con el mismo `sub` | ✅ | E2E: dos refresh seguidos y la sesión previa al cambio; tests unitarios |
| El registro conserva `user` e ignora el rol del cliente | ✅ | E2E paso 1 con `role=viewer` en el cuerpo; `test_registro_ignora_el_rol_que_manda_el_cliente[viewer]` |
| Sin API de administración | ✅ | Solo SQL sobre `app_user`; no se agregaron rutas |

## Fuera del alcance

- **El M3 no aplica la matriz de US-D8.1.** Un token `viewer` que llegue directo
  al módulo puede programar y reintentar, igual que `user`. Quien lo impide es
  el gateway (US-D8.2); `module3-api` solo está en la red interna. Si el M4
  quiere también esa defensa en el M3, es otro issue.
- **Cuentas `admin` de usuario en el gateway.** La matriz de US-D8.1 reconoce
  solo `user` y `viewer`. Cuando US-D8.2 la aplique, una cuenta de usuario con
  `role=admin` va a recibir 403 en las rutas de usuario del gateway. Hoy esas
  cuentas solo se usan para `/oauth2/*`, que el gateway no enruta.
