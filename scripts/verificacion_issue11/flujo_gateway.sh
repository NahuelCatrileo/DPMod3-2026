#!/usr/bin/env bash
# Flujo obligatorio del issue #11 (sección 10) contra un gateway ya levantado.
#
# A diferencia de run.sh, no construye nada ni necesita Docker: sirve para
# comprobar el gateway local, el develop del Equipo D o la VPS. Solo usa curl
# y Python 3.
#
# Uso:
#   bash scripts/verificacion_issue11/flujo_gateway.sh <url-del-gateway> [client_id client_secret]
#
# Con un cliente de servicio registrado en AUTH_CLIENTS del Módulo 3
# (scripts/generar_cliente.py) también se prueba que /api/auth/token sigue
# funcionando. Sale con código 1 si algún chequeo falla.
#
# La cookie de sesión se envía explícita en la cabecera Cookie, como lo haría
# un navegador por HTTPS. Así el flujo se puede comprobar también por HTTP,
# aunque el Módulo 3 marque la cookie Secure (un navegador por HTTP no la
# guardaría: ver docs/gateway-auth-usuarios.md §4).
#
# Límites del gateway: 60 peticiones por minuto por IP y 10 por minuto para
# login y register. Cada corrida usa unas 25 peticiones y 7 de login/register:
# entre dos corridas espere un minuto o verá respuestas 429.
set -u
GW=${1:?Uso: flujo_gateway.sh <url-del-gateway> [client_id client_secret]}
GW=${GW%/}
CLIENT_ID=${2:-}; CLIENT_SECRET=${3:-}
PY=$(command -v python3 || command -v python)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
pass=0; fail=0; limited=0

check() { # nombre esperado obtenido
  [ "$3" = 429 ] && limited=1
  if [ "$2" = "$3" ]; then pass=$((pass+1)); printf 'PASS  %-58s %s\n' "$1" "$3"
  else fail=$((fail+1)); printf 'FAIL  %-58s esperado %s, obtuvo %s\n' "$1" "$2" "$3"; fi
}
code() { curl -s -m 15 -o "$TMP/body" -D "$TMP/headers" -w '%{http_code}' "$@"; }
field() { "$PY" -c "import sys,json;d=json.load(sys.stdin);print(eval(sys.argv[1]))" "$1" < "$TMP/body" 2>/dev/null; }
claim() { "$PY" -c "import sys,json,base64;t=json.load(sys.stdin)['access_token'].split('.')[1];t+='='*(-len(t)%4);print(json.loads(base64.urlsafe_b64decode(t)).get(sys.argv[1]))" "$1" < "$TMP/body" 2>/dev/null; }
# Valor de la cookie pubtube_refresh que dejó la última respuesta (vacío si no hubo).
set_cookie() { grep -i '^set-cookie: pubtube_refresh=' "$TMP/headers" | head -1 | sed -E 's/^[^=]*=([^;]*).*/\1/' | tr -d '\r'; }
cookie() { printf 'Cookie: pubtube_refresh=%s' "$1"; }
json=(-H 'Content-Type: application/json'); csrf=(-H 'X-CSRF-Protection: 1')
SUFIJO="$(date +%s)-$$"; E="ana-$SUFIJO@issue11.test"; E2="beto-$SUFIJO@issue11.test"

check "1. register" 201 "$(code "${json[@]}" -d "{\"displayName\":\"Ana\",\"email\":\"$E\",\"password\":\"clave-segura-1\"}" "$GW/api/auth/register")"
check "1b. register con username (formulario de la UI)" 201 "$(code "${json[@]}" -d "{\"username\":\"Beto\",\"email\":\"$E2\",\"password\":\"clave-segura-2\"}" "$GW/api/auth/register")"
check "2. register con correo repetido" 409 "$(code "${json[@]}" -d "{\"displayName\":\"Ana\",\"email\":\"$E\",\"password\":\"clave-segura-1\"}" "$GW/api/auth/register")"
check "3. login con contraseña incorrecta" 401 "$(code "${json[@]}" -d "{\"email\":\"$E\",\"password\":\"mala-clave-1\"}" "$GW/api/auth/login")"
check "3b. ... sin Set-Cookie" 0 "$(grep -ci '^set-cookie' "$TMP/headers")"
check "4. login" 200 "$(code "${json[@]}" -d "{\"email\":\"$E\",\"password\":\"clave-segura-1\",\"remember\":true}" "$GW/api/auth/login")"
T=$(field "d['access_token']"); C1=$(set_cookie)
check "4b. JWT de usuario (kind)" user "$(claim kind)"
check "4c. Set-Cookie pubtube_refresh HttpOnly Path=/api/auth" 1 "$(grep -i '^set-cookie: pubtube_refresh=' "$TMP/headers" | grep -i httponly | grep -ci 'path=/api/auth')"
check "5. /me sin token" 401 "$(code "$GW/api/auth/me")"
check "5b. /me con token" 200 "$(code -H "Authorization: Bearer $T" "$GW/api/auth/me")"
check "5c. /me devuelve a Ana" Ana "$(field "d['data']['displayName']")"
# +5 minutos: en modo mock la publicación se ejecuta y no deja un job pendiente.
AT=$("$PY" -c "from datetime import datetime,timedelta,timezone;print((datetime.now(timezone.utc)+timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%S'))")
check "6. Ana programa" 202 "$(code -H "Authorization: Bearer $T" "${json[@]}" -d "{\"contentId\":\"issue11-$SUFIJO\",\"scheduleAt\":\"$AT\",\"timezone\":\"UTC\"}" "$GW/api/publish/schedule")"
P=$(field "d['publishId']")
check "6b. Ana consulta su publicación" 200 "$(code -H "Authorization: Bearer $T" "$GW/api/publish/$P/status")"
code "${json[@]}" -d "{\"email\":\"$E2\",\"password\":\"clave-segura-2\"}" "$GW/api/auth/login" > /dev/null
T2=$(field "d['access_token']")
check "6c. Beto consulta la de Ana" 404 "$(code -H "Authorization: Bearer $T2" "$GW/api/publish/$P/status")"
check "7. refresh sin cabecera CSRF" 403 "$(code -H "$(cookie "$C1")" -X POST "$GW/api/auth/refresh")"
check "7b. refresh con CSRF" 200 "$(code -H "$(cookie "$C1")" "${csrf[@]}" -X POST "$GW/api/auth/refresh")"
C2=$(set_cookie)
check "7c. cookie rotada (distinta)" si "$([ -n "$C2" ] && [ "$C1" != "$C2" ] && echo si || echo no)"
check "8. reusar la cookie anterior" 401 "$(code -H "$(cookie "$C1")" "${csrf[@]}" -X POST "$GW/api/auth/refresh")"
check "8b. la cookie nueva también quedó revocada" 401 "$(code -H "$(cookie "$C2")" "${csrf[@]}" -X POST "$GW/api/auth/refresh")"
check "9. nuevo login" 200 "$(code "${json[@]}" -d "{\"email\":\"$E\",\"password\":\"clave-segura-1\"}" "$GW/api/auth/login")"
C3=$(set_cookie)
check "9b. logout" 204 "$(code -H "$(cookie "$C3")" "${csrf[@]}" -X POST "$GW/api/auth/logout")"
check "9c. logout borra la cookie" 1 "$(grep -i '^set-cookie: pubtube_refresh=' "$TMP/headers" | grep -ciE 'max-age=0|expires=thu, 01 jan 1970')"
check "9d. refresh con la cookie de antes del logout" 401 "$(code -H "$(cookie "$C3")" "${csrf[@]}" -X POST "$GW/api/auth/refresh")"
if [ -n "$CLIENT_ID" ]; then
  check "10. servicio: /api/auth/token" 200 "$(code -d grant_type=client_credentials -d "client_id=$CLIENT_ID" --data-urlencode "client_secret=$CLIENT_SECRET" "$GW/api/auth/token")"
  check "10b. el token de servicio trae kind service" service "$(claim kind)"
else
  echo "SKIP  10. servicio: /api/auth/token (sin client_id ni client_secret)"
fi
check "11. token alterado" 401 "$(code -H "Authorization: Bearer ${T%?}A" "$GW/api/publish/$P/status")"

echo; echo "Resultado: $pass PASS, $fail FAIL"
if [ "$limited" -eq 1 ]; then
  echo "Aviso: el gateway respondió 429 (límite de peticiones por IP)."
  echo "Los fallos no son del flujo: espere un minuto y repita."
fi
[ "$fail" -eq 0 ]
