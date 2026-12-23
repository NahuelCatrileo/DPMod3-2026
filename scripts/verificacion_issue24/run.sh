#!/usr/bin/env bash
# Issue #24 · `payload.ownerId` en los eventos, de extremo a extremo.
# Resultados e interpretación: docs/pruebas-issue-24.md.
#
# Levanta PostgreSQL, RabbitMQ y el M3 de este working tree en una red propia,
# con el scheduler real y el publicador simulado, y corre verificar.py dentro
# de la imagen del M3. Deja los ejemplos anonimizados en
# docs/contratos/evidencia-owner-id.json.
#
# Requisitos: Docker. Uso, desde la raíz del repo:
#   bash scripts/verificacion_issue24/run.sh
set -euo pipefail
# Git Bash en Windows reescribe las rutas que empiezan con /.
docker() { MSYS_NO_PATHCONV=1 command docker "$@"; }

DIR="$(cd "$(dirname "$0")" && pwd)"
RAIZ="$(cd "$DIR/../.." && pwd)"
# Docker Desktop en Windows necesita la ruta nativa para montar volúmenes.
montable() { (cd "$1" && pwd -W 2>/dev/null) || echo "$1"; }
IMG=issue24-m3:local
NET=issue24-net
DBURL=postgresql+psycopg2://pubtube:pubtube@issue24-pg:5432/pubtube_m3
AMQP=amqp://guest:guest@issue24-rabbit:5672/
# Mitad de los contentId fallan con un error definitivo (publish.failed al
# primer intento); verificar.py elige cuáles con la misma regla que el mock.
FAILURE_RATE=0.5

limpiar() {
  docker rm -f issue24-pg issue24-rabbit issue24-m3 >/dev/null 2>&1 || true
  docker network rm $NET >/dev/null 2>&1 || true
}
limpiar
trap limpiar EXIT

echo "--- 0. Imagen e infraestructura"
(cd "$RAIZ" && docker build -q -t $IMG . >/dev/null)
docker network create $NET >/dev/null
docker run -d --name issue24-pg --network $NET \
  -e POSTGRES_USER=pubtube -e POSTGRES_PASSWORD=pubtube -e POSTGRES_DB=pubtube_m3 \
  postgres:16-alpine >/dev/null
docker run -d --name issue24-rabbit --network $NET rabbitmq:3-management-alpine >/dev/null

esperar() {  # descripción, segundos, comando...
  local que=$1 max=$2
  shift 2
  for _ in $(seq "$max"); do
    "$@" >/dev/null 2>&1 && return 0
    sleep 1
  done
  echo "No respondió a tiempo: $que" >&2
  return 1
}
esperar PostgreSQL 60 docker exec issue24-pg pg_isready -U pubtube
# Ver scripts/verificacion_m4/run.sh: se lee el log para no crear la cookie de
# Erlang como root antes de que arranque RabbitMQ.
rabbit_listo() { [[ "$(docker logs issue24-rabbit 2>&1)" == *"Server startup complete"* ]]; }
esperar RabbitMQ 120 rabbit_listo

# Clave y cliente efímeros: no son credenciales reales.
KEY="$(docker run --rm $IMG python -c 'import secrets; print(secrets.token_hex(32))')"
m4="$(docker run --rm $IMG python scripts/generar_cliente.py --client-id module-4 --role publish-reader)"
M4_SECRET="$(echo "$m4" | awk '/^client_secret:/ {print $2}')"
AUTH_CLIENTS="$(echo "$m4" | sed -n "s/^AUTH_CLIENTS='\(.*\)'$/\1/p")"

echo "--- 1. M3 con scheduler real, publicador simulado y AMQP"
docker run -d --name issue24-m3 --network $NET \
  -e APP_ENV=dev -e DATABASE_URL="$DBURL" -e EVENT_TRANSPORT=amqp -e AMQP_URL="$AMQP" \
  -e PUBLISHER_MODE=mock -e MOCK_LATENCY_SECONDS=0.2 -e MOCK_FAILURE_RATE=$FAILURE_RATE \
  -e MOCK_FAILURE_CODE=OAUTH_ERROR -e SCHEDULER_ENABLED=true -e SCHEDULER_RECONCILE_SECONDS=2 \
  -e JWT_SECRET_KEY="$KEY" -e AUTH_CLIENTS="$AUTH_CLIENTS" -e AUTH_COOKIE_SECURE=false \
  $IMG >/dev/null
esperar "M3 (/api/health)" 90 docker exec issue24-m3 python -c \
  "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health')" \
  || { docker logs --tail 40 issue24-m3; exit 1; }
docker exec issue24-m3 alembic current 2>/dev/null | tail -1

echo "--- 2. Verificación con dos cuentas y publicaciones sin dueño"
estado=0
docker run --rm --network $NET --user "$(id -u 2>/dev/null || echo 0)" \
  -v "$(montable "$DIR"):/verif:ro" -v "$(montable "$RAIZ/docs/contratos"):/salida" \
  -e PYTHONPATH=/app -e M3_URL=http://issue24-m3:8000 -e AMQP_URL="$AMQP" \
  -e DATABASE_URL="$DBURL" -e MOCK_FAILURE_RATE=$FAILURE_RATE \
  -e M4_CLIENT_SECRET="$M4_SECRET" \
  $IMG python /verif/verificar.py || estado=$?

if [ $estado -ne 0 ]; then
  echo "--- Log del M3"
  docker logs --tail 60 issue24-m3
fi
exit $estado
