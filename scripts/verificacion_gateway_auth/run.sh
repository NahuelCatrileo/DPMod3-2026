#!/usr/bin/env bash
# Compatibilidad de autenticación entre el M3 y el M4 con las imágenes reales.
# Resultados e interpretación: docs/compatibilidad-auth-gateway.md.
#
# Levanta en una red propia PostgreSQL, el M3 de este working tree (o de
# M3_REF) y el gateway, dashboard-api y notifications-service del M4
# (ghcr.io/tilininsano312/pubtube-mod4, etiqueta M4_TAG). El secreto JWT va en
# un archivo montado en /run/secrets/jwt_secret, igual que el Docker Secret de
# docker-compose.prod.yml del M4, y la clave es efímera: no es real. Variantes:
#   1. prod     el M3 arranca con el comando actual del compose del M4
#               (export JWT_SECRET_KEY="$(cat /run/secrets/jwt_secret)").
#   2. archivo  el M3 lee JWT_SECRET_FILE.
#   3. crlf     el archivo del secreto termina en \r\n, con los dos arranques.
#   4. iss/aud  iguales en el M3 y el M4; y solo en el M4, que es lo que pasa
#               hoy si su .env define JWT_AUDIENCE (el compose fija "" al M3).
#   5. arranques que deben fallar: secreto 0600 de root y cookie sin Secure
#      con APP_ENV=prod.
#
# Requisitos: Docker. Uso, desde la raíz del repo:
#   bash scripts/verificacion_gateway_auth/run.sh
# Para medir la rama dev sin este cambio: M3_REF=origin/dev bash ...
set -uo pipefail
# Git Bash en Windows reescribe las rutas que empiezan con /.
docker() { MSYS_NO_PATHCONV=1 command docker "$@"; }

DIR="$(cd "$(dirname "$0")" && pwd)"
RAIZ="$(cd "$DIR/../.." && pwd)"
M4_TAG="${M4_TAG:-develop}"
M4_IMG="ghcr.io/tilininsano312/pubtube-mod4"
M3_REF="${M3_REF:-}"
P=authcompat
NET=$P-net
M3_IMG=$P-m3:local
TOOLS=$P-tools:local
UI=http://ui.pubtube.test
DBM3=postgresql+psycopg2://pubtube:pubtube@$P-pg:5432/pubtube_m3
DBM4=postgresql://pubtube:pubtube@$P-pg:5432/m4
TMP="$(mktemp -d)"
fallas=0

# El comando de module3-api en docker-compose.prod.yml del M4 (0db04fd).
COMANDO_M4='set -eu
export JWT_SECRET_KEY="$(cat /run/secrets/jwt_secret)"
test -n "${JWT_SECRET_KEY}"
alembic upgrade head
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT}"'

servicios() { docker rm -f $P-m3 $P-gw $P-dash $P-noti >/dev/null 2>&1 || true; }
limpiar() {
  servicios
  docker rm -f $P-pg >/dev/null 2>&1 || true
  docker volume rm $P-secrets $P-work >/dev/null 2>&1 || true
  docker network rm $NET >/dev/null 2>&1 || true
  rm -rf "$TMP"
}
limpiar
TMP="$(mktemp -d)"
trap limpiar EXIT

resultado() {  # nombre ok(0/1) detalle
  if [ "$2" = 0 ]; then echo "PASS  $1"; else fallas=$((fallas+1)); echo "FAIL  $1  [$3]"; fi
}
esperar() {  # descripción segundos comando...
  local que=$1 max=$2; shift 2
  for _ in $(seq "$max"); do "$@" >/dev/null 2>&1 && return 0; sleep 1; done
  echo "No respondió a tiempo: $que" >&2; return 1
}
corriendo() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = true ]; }
http_ok() {  # contenedor url
  docker exec "$1" python -c "import urllib.request,sys; urllib.request.urlopen(sys.argv[1], timeout=2)" "$2"
}
m3_listo() { corriendo $P-m3 && http_ok $P-m3 http://127.0.0.1:8000/health; }
m3_termino() { ! corriendo $P-m3; }

echo "--- 0. Imágenes e infraestructura"
if [ -n "$M3_REF" ]; then
  git -C "$RAIZ" archive "$M3_REF" | docker build -q -t $M3_IMG - >/dev/null
else
  (cd "$RAIZ" && docker build -q -t $M3_IMG . >/dev/null)
fi
(cd "$DIR" && docker build -q -t $TOOLS -f - . >/dev/null <<EOF
FROM $M3_IMG
COPY verificar.py /verif/verificar.py
EOF
)
for tag in "$M4_TAG" "dashboard-$M4_TAG" "notifications-$M4_TAG"; do
  docker pull -q "$M4_IMG:$tag" >/dev/null
  echo "M4 $tag: $(docker image inspect "$M4_IMG:$tag" \
    --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')"
done
echo "M3: ${M3_REF:-working tree} ($(git -C "$RAIZ" rev-parse --short HEAD))"

docker network create $NET >/dev/null
docker volume create $P-work >/dev/null
docker run -d --name $P-pg --network $NET -e POSTGRES_USER=pubtube \
  -e POSTGRES_PASSWORD=pubtube -e POSTGRES_DB=pubtube_m3 postgres:16-alpine >/dev/null
esperar PostgreSQL 60 docker exec $P-pg pg_isready -U pubtube -d pubtube_m3
sleep 2
docker exec $P-pg psql -q -U pubtube -d pubtube_m3 -c 'CREATE DATABASE m4' >/dev/null

# Clave y cliente de servicio efímeros: no son credenciales reales.
KEY="$(docker run --rm $M3_IMG python -c 'import secrets; print(secrets.token_hex(32))' | tr -d '\r')"
cred="$(docker run --rm $M3_IMG python scripts/generar_cliente.py --client-id module4-verif | tr -d '\r')"
CLIENT_ID=module4-verif
CLIENT_SECRET="$(echo "$cred" | awk '/^client_secret:/ {print $2}')"
AUTH_CLIENTS="$(echo "$cred" | sed -n "s/^AUTH_CLIENTS='\(.*\)'$/\1/p")"

secreto() {  # lf | crlf | 0600
  servicios
  docker volume rm $P-secrets >/dev/null 2>&1 || true
  docker volume create $P-secrets >/dev/null
  docker run --rm -u 0 -v $P-secrets:/s -e FORMATO="$1" -e CLAVE="$KEY" $M3_IMG sh -c '
    case "$FORMATO" in
      crlf) printf "%s\r\n" "$CLAVE" > /s/jwt_secret; chmod 444 /s/jwt_secret ;;
      0600) printf "%s\n" "$CLAVE" > /s/jwt_secret; chmod 600 /s/jwt_secret ;;
      *)    printf "%s\n" "$CLAVE" > /s/jwt_secret; chmod 444 /s/jwt_secret ;;
    esac'
}

levantar_m4() {  # issuer audience
  docker rm -f $P-gw $P-dash $P-noti >/dev/null 2>&1 || true
  local jwt=(-v $P-secrets:/run/secrets:ro -e JWT_SECRET_FILE=/run/secrets/jwt_secret
             -e JWT_ALGORITHM=HS256 -e "JWT_ISSUER=$1" -e "JWT_AUDIENCE=$2")
  docker run -d --name $P-noti --network $NET --network-alias notifications-service \
    "${jwt[@]}" -e NOTIFICATIONS_DATABASE_URL=$DBM4 "$M4_IMG:notifications-$M4_TAG" >/dev/null
  docker run -d --name $P-dash --network $NET --network-alias dashboard-api \
    "${jwt[@]}" -e DASHBOARD_PORT=8004 -e DASHBOARD_DATABASE_URL=$DBM4 \
    -e OTEL_TRACES_EXPORTER=none "$M4_IMG:dashboard-$M4_TAG" >/dev/null
  docker run -d --name $P-gw --network $NET --network-alias gateway "${jwt[@]}" \
    -e GATEWAY_PORT=8000 -e GATEWAY_CORS_ORIGINS=$UI \
    -e MODULE1_URL=http://module1-api:8000 -e MODULE2_URL=http://module2-api:8002 \
    -e MODULE3_URL=http://module3-api:8000 -e DASHBOARD_URL=http://dashboard-api:8004 \
    -e NOTIFICATIONS_URL=http://notifications-service:8005 -e EVENTS_SOURCE=mock \
    -e OTEL_TRACES_EXPORTER=none -e RATE_LIMIT_REQUESTS=1000 -e AUTH_RATE_LIMIT_REQUESTS=200 \
    "$M4_IMG:$M4_TAG" >/dev/null
  esperar notifications 60 http_ok $P-noti http://127.0.0.1:8005/health
  esperar dashboard 60 http_ok $P-dash http://127.0.0.1:8004/api/health
  esperar gateway 60 http_ok $P-gw http://127.0.0.1:8000/api/health
}

levantar_m3() {  # shell|archivo audience issuer [opciones de docker run...]
  local modo=$1 aud=$2 iss=$3; shift 3
  docker rm -f $P-m3 >/dev/null 2>&1 || true
  # Lo que el M4 pone en environment más lo que va en envmodulo3.
  local env=(-v $P-secrets:/run/secrets:ro -e APP_ENV=prod -e PORT=8000
             -e JWT_ALGORITHM=HS256 -e "JWT_AUDIENCE=$aud" -e "JWT_ISSUER=$iss"
             -e DATABASE_URL=$DBM3 -e "AUTH_CLIENTS=$AUTH_CLIENTS" -e AUTH_ALLOWED_ORIGINS=$UI
             -e PUBLISHER_MODE=mock -e EVENT_TRANSPORT=log -e MOCK_LATENCY_SECONDS=0)
  if [ "$modo" = shell ]; then
    docker run -d --name $P-m3 --network $NET --network-alias module3-api "${env[@]}" "$@" \
      $M3_IMG sh -c "$COMANDO_M4" >/dev/null
  else
    docker run -d --name $P-m3 --network $NET --network-alias module3-api "${env[@]}" \
      -e JWT_SECRET_FILE=/run/secrets/jwt_secret "$@" $M3_IMG >/dev/null
  fi
}

verificar() {  # escenario [VAR=valor...]
  local escenario=$1; shift
  local extra=()
  for kv in "$@"; do extra+=(-e "$kv"); done
  docker run --rm -u 0 --network $NET -v $P-secrets:/run/secrets:ro -v $P-work:/work \
    -e GW=http://gateway:8000 -e ESCENARIO="$escenario" -e UI_ORIGIN=$UI \
    -e CLIENT_ID=$CLIENT_ID -e CLIENT_SECRET="$CLIENT_SECRET" "${extra[@]}" \
    $TOOLS python /verif/verificar.py
  local rc=$?
  [ $rc = 0 ] || fallas=$((fallas+1))
}

debe_fallar_al_arrancar() {  # nombre texto-esperado-en-el-log
  if esperar "salida del M3" 60 m3_termino; then
    docker logs $P-m3 >"$TMP/arranque.log" 2>&1
    grep -qF -- "$2" "$TMP/arranque.log"
    resultado "$1 (log: \"$2\")" $? "$(tail -n 2 "$TMP/arranque.log" | tr '\n' ' ' | cut -c1-200)"
    if grep -qF -- "$KEY" "$TMP/arranque.log"; then
      resultado "$1: el log no muestra la clave" 1 "la clave aparece en el log"
    fi
  else
    resultado "$1" 1 "el M3 siguió corriendo"
  fi
}

echo
echo "=== 1. prod: secreto con LF y el arranque actual del compose del M4"
secreto lf
levantar_m4 "" ""
levantar_m3 shell "" ""
if esperar M3 90 m3_listo; then
  verificar completo
  # Ningún token ni cookie vista en el flujo aparece en los logs.
  docker run --rm -v $P-work:/work $M3_IMG cat /work/observados.txt | tr -d '\r' \
    | grep -v '^$' >"$TMP/observados.txt"
  for c in $P-m3 $P-gw $P-dash $P-noti; do docker logs $c >>"$TMP/logs.txt" 2>&1; done
  ! grep -qF -f "$TMP/observados.txt" "$TMP/logs.txt"
  resultado "logs del M3 y del M4 sin access tokens ni cookies ($(wc -l <"$TMP/observados.txt") valores)" \
    $? "$(grep -oF -f "$TMP/observados.txt" "$TMP/logs.txt" | head -1 | cut -c1-12)..."
  ! grep -qF -- "$KEY" "$TMP/logs.txt"
  resultado "logs sin la clave JWT" $? "la clave aparece"
else
  resultado "el M3 arranca con el comando del M4" 1 "$(docker logs $P-m3 2>&1 | tail -n 3)"
fi

echo
echo "=== 2. archivo: el M3 lee JWT_SECRET_FILE"
levantar_m3 archivo "" ""
if esperar M3 90 m3_listo; then verificar sesion ESPERADO_ME=200
else resultado "el M3 arranca con JWT_SECRET_FILE" 1 "$(docker logs $P-m3 2>&1 | tail -n 2)"; fi

echo
echo "=== 3. secreto con CRLF"
secreto crlf
levantar_m4 "" ""
echo "--- 3a. arranque actual del M4: \$(cat) deja el \\r y la clave no coincide"
levantar_m3 shell "" ""
if esperar M3 90 m3_listo; then verificar sesion ESPERADO_ME=401
else resultado "el M3 arranca" 1 "$(docker logs $P-m3 2>&1 | tail -n 2)"; fi
echo "--- 3b. JWT_SECRET_FILE: misma regla que el M4"
levantar_m3 archivo "" ""
if esperar M3 90 m3_listo; then verificar sesion ESPERADO_ME=200
else resultado "el M3 arranca" 1 "$(docker logs $P-m3 2>&1 | tail -n 2)"; fi

echo
echo "=== 4. issuer y audience"
secreto lf
levantar_m4 pubtube-m3 pubtube
echo "--- 4a. mismos JWT_ISSUER y JWT_AUDIENCE en el M3 y el M4"
levantar_m3 archivo pubtube pubtube-m3
if esperar M3 90 m3_listo; then
  verificar sesion ESPERADO_ME=200 JWT_ISSUER=pubtube-m3 JWT_AUDIENCE=pubtube
else resultado "el M3 arranca" 1 "$(docker logs $P-m3 2>&1 | tail -n 2)"; fi
echo "--- 4b. el M4 los define y el M3 no (compose actual: JWT_AUDIENCE=\"\")"
levantar_m3 shell "" ""
if esperar M3 90 m3_listo; then verificar sesion ESPERADO_ME=401
else resultado "el M3 arranca" 1 "$(docker logs $P-m3 2>&1 | tail -n 2)"; fi

echo
echo "=== 5. arranques que deben fallar"
secreto 0600
echo "--- 5a. secreto 0600 de root con el arranque actual del M4 (el M3 corre como uid 999)"
levantar_m3 shell "" ""
debe_fallar_al_arrancar "secreto ilegible: el M3 no arranca" "Permission denied"
echo "--- 5b. el mismo secreto con JWT_SECRET_FILE: error explícito"
levantar_m3 archivo "" ""
debe_fallar_al_arrancar "secreto ilegible: el M3 explica la causa" "PermissionError"
secreto lf
echo "--- 5c. APP_ENV=prod con AUTH_COOKIE_SECURE=false"
levantar_m3 archivo "" "" -e AUTH_COOKIE_SECURE=false
debe_fallar_al_arrancar "cookie sin Secure en producción: el M3 no arranca" "HTTPS"

echo
if [ "$fallas" = 0 ]; then echo "=== Todo OK"; else echo "=== $fallas grupo(s) con fallas"; fi
[ "$fallas" = 0 ]
