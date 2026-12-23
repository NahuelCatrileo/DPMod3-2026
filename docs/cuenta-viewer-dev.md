# Cuenta viewer de prueba en DEV

Issue #27 · Pedido del Módulo 4 para el E2E de US-D8.2

El gateway del M4 aplica la matriz RBAC `user`/`viewer` de US-D8.1
([PubTube-Mod4#48](https://github.com/TilinInsano312/PubTube-Mod4/issues/48),
`docs/gateway-rbac.md` del M4): exige `kind=user` y un `role` de su matriz.
Para probarla de extremo a extremo hace falta una cuenta cuyo JWT traiga
`kind=user` y `role=viewer`. Esta guía la crea en DEV, con una cuenta
desechable y con lo que el M3 ya tiene: no hay API de administración ni se
agrega una.

## Cómo funciona

- El registro (`POST /api/auth/register`) siempre crea `role=user`. Si el
  cuerpo trae `role`, se ignora.
- Cualquier otro rol se escribe en la columna `app_user.role`, igual que
  `admin` (ADR-0009).
- El M3 lee el rol de la cuenta en cada login y en cada refresh, y lo copia al
  claim `role`. `kind` es siempre `user` y `sub` es el UUID de la cuenta, el
  mismo en el login y en cada refresh.

## Paso 1 · Registrar la cuenta

Una cuenta nueva, nunca la de una persona. Por el gateway, como cualquier
usuario:

```bash
GW=http://localhost:8000          # URL del gateway en DEV
EMAIL=viewer-d82@example.com      # en minúsculas: así queda guardado
PASS='una-clave-desechable'

curl -s "$GW/api/auth/register" -H 'Content-Type: application/json' \
  -d "{\"displayName\":\"Viewer D8.2\",\"email\":\"$EMAIL\",\"password\":\"$PASS\"}"
```

Responde `201` con `"role":"user"`.

## Paso 2 · Asignar el rol

En la base del M3. El servicio se llama `module3-db` en el
`docker-compose.prod.yml` del M4 y `postgres` en el `docker-compose.yml` de
este repo. El comando toma el usuario y la base de las variables del propio
contenedor:

```bash
DB=module3-db                     # postgres con el compose del M3
docker compose exec -T $DB sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<SQL
UPDATE app_user SET role = 'viewer'
 WHERE email_normalized = '$EMAIL'
   AND role IN ('user', 'viewer')
RETURNING id, email_normalized, role, is_active;
SQL
```

Tiene que mostrar la fila con `viewer` y terminar en `UPDATE 1`. El `id` es el
`sub` que va a traer el JWT.

- `UPDATE 0`: el correo no coincide o la cuenta tiene otro rol. La condición
  `role IN ('user', 'viewer')` evita degradar por error una cuenta `admin`.
- Repetirlo no cambia nada: vuelve a dar `UPDATE 1`.
- La columna no valida el valor. Tiene que ser `viewer`, en minúsculas: el
  gateway responde 403 `INSUFFICIENT_PERMISSIONS` a un rol que no está en su
  matriz.

## Paso 3 · Verificar login y refresh

```bash
# sub, kind y role de un JWT (decodifica, no verifica la firma).
claims() {
  local p; p=$(cut -d. -f2 <<<"$1" | tr '_-' '/+')
  while [ $(( ${#p} % 4 )) -ne 0 ]; do p="$p="; done
  base64 -d <<<"$p" | jq -c '{sub, kind, role}'
}
# Valor de la cookie de sesión en las cabeceras guardadas con -D.
cookie() { grep -i '^set-cookie: pubtube_refresh=' "$1" | sed 's/^[^=]*=\([^;]*\).*/\1/' | tr -d '\r'; }

curl -s -D /tmp/login.h "$GW/api/auth/login" -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASS\"}" > /tmp/login.json
claims "$(jq -r .access_token /tmp/login.json)"

curl -s -D /tmp/refresh.h -X POST "$GW/api/auth/refresh" -H 'X-CSRF-Protection: 1' \
  -H "Cookie: pubtube_refresh=$(cookie /tmp/login.h)" > /tmp/refresh.json
claims "$(jq -r .access_token /tmp/refresh.json)"

curl -s "$GW/api/auth/me" -H "Authorization: Bearer $(jq -r .access_token /tmp/refresh.json)"
```

Las dos líneas de `claims` tienen que ser iguales a esta, y `/api/auth/me`
tiene que responder `"role":"viewer"`:

```json
{"sub":"<id del paso 2>","kind":"user","role":"viewer"}
```

Para otro refresh, use la cookie nueva (`cookie /tmp/refresh.h`): cada refresh
la rota, y presentar una ya usada cierra la sesión.

La cookie va en una cabecera y no en un cookie jar (`-c`/`-b`) porque es
`Secure`, y curl no la guarda si llega por HTTP desde un host que no es
`localhost` ([compatibilidad-auth-gateway.md](compatibilidad-auth-gateway.md),
causa 3).

## Paso 4 · Al terminar

Desactive la cuenta. Corta el login y el refresh y conserva la fila:

```bash
docker compose exec -T $DB sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<SQL
UPDATE app_user SET is_active = false
 WHERE email_normalized = '$EMAIL'
   AND role = 'viewer'
RETURNING id, email_normalized, role, is_active;
SQL
```

El último JWT emitido sigue valiendo hasta que vence (30 minutos,
`JWT_ACCESS_TOKEN_MINUTES`), porque el gateway no consulta la base. No borre la
fila: las publicaciones guardan a su dueño como texto (`publication.owner_id`)
y quedarían sin cuenta.

## Qué tener en cuenta

| Situación | Qué pasa |
|---|---|
| Sesión abierta antes del cambio | El próximo refresh ya trae `role=viewer`, sin volver a iniciar sesión. El JWT anterior conserva `role=user` hasta vencer. |
| Registro con `"role":"viewer"` en el cuerpo | Se ignora: la cuenta queda en `user`. |
| `viewer` dentro del M3 | Se comporta como `user`: ve solo sus publicaciones; no amplía el alcance como `admin`. El M3 no aplica la matriz de US-D8.1: un token `viewer` que llegue directo al módulo puede programar. Quien lo impide es el gateway (US-D8.2), y `module3-api` solo está en la red interna. |

## Verificación

- Tests en `tests/test_user_auth.py`: el registro ignora `role` (`admin` y
  `viewer`); login y dos refresh seguidos con `kind=user`, `role=viewer` y el
  mismo `sub`; el rol asignado llega en el próximo refresh de una sesión ya
  abierta. En `tests/test_publish_ownership.py`, un `viewer` solo ve lo suyo.
- De extremo a extremo: `bash scripts/verificacion_issue27/run.sh` levanta
  PostgreSQL y el M3 y corre esta guía con los mismos `UPDATE`. Resultados en
  [pruebas-issue-27.md](pruebas-issue-27.md).
