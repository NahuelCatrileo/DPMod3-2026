#!/usr/bin/env bash
# Issue #23 · Historial de publicaciones para el M4, de extremo a extremo.
# Resultados e interpretación: docs/pruebas-issue-23.md.
#
# Levanta PostgreSQL, RabbitMQ y el M3 en una red propia, con el scheduler
# real y el publicador simulado, y corre verificar.py dentro de la imagen del
# M3. Deja el ejemplo anonimizado en docs/contratos/evidencia-historial.json.
#
# Requisitos: Docker. Uso, desde la raíz del repo:
#   bash scripts/verificacion_issue23/run.sh
#
# Para reproducir la pérdida con el cursor anterior al issue (solo la carrera,
# sin escribir evidencia), con el código de otra referencia de git:
#   M3_REF=origin/dev SOLO_CARRERA=1 bash scripts/verificacion_issue23/run.sh
set -euo pipefail
# Git Bash en Windows reescribe las rutas que empiezan con /.
docker() { MSYS_NO_PATHCONV=1 command docker "$@"; }

DIR="$(cd "$(dirname "$0")" && pwd)"
RAIZ="$(cd "$DIR/../.." && pwd)"
# Docker Desktop en Windows necesita la ruta nativa para montar volúmenes.
montable() { (cd "$1" && pwd -W 2>/dev/null) || echo "$1"; }
M3_REF="${M3_REF:-}"
SOLO_CARRERA="${SOLO_CARRERA:-0}"
IMG=issue23-m3:local
NET=issue23-net
DBURL=postgresql+psycopg2://pubtube:pubtube@issue23-pg:5432/pubtube_m3
AMQP=amqp://guest:guest@issue23-rabbit:5672/

limpiar() {
  docker rm -f issue23-pg issue23-rabbit issue23-m3 >/dev/null 2>&1 || true
  docker network rm $NET >/dev/null 2>&1 || true
}
limpiar
trap limpiar EXIT

echo "--- 0. Imagen e infraestructura"
if [ -n "$M3_REF" ]; then
  VERSION="$(git -C "$RAIZ" rev-parse --short "$M3_REF") ($M3_REF)"
  git -C "$RAIZ" archive "$M3_REF" | docker build -q -t $IMG - >/dev/null
else
  VERSION="$(git -C "$RAIZ" rev-parse --short HEAD)"
  [ -z "$(git -C "$RAIZ" status --porcelain)" ] || VERSION="$VERSION + cambios sin commitear"
  (cd "$RAIZ" && docker build -q -t $IMG . >/dev/null)
fi
echo "M3: $VERSION"
docker network create $NET >/dev/null
docker run -d --name issue23-pg --network $NET \
  -e POSTGRES_USER=pubtube -e POSTGRES_PASSWORD=pubtube -e POSTGRES_DB=pubtube_m3 \
  postgres:16-alpine >/dev/null
docker run -d --name issue23-rabbit --network $NET rabbitmq:3-management-alpine >/dev/null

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
esperar PostgreSQL 60 docker exec issue23-pg pg_isready -U pubtube
# Ver scripts/verificacion_m4/run.sh: se lee el log para no crear la cookie de
# Erlang como root antes de que arranque RabbitMQ.
rabbit_listo() { [[ "$(docker logs issue23-rabbit 2>&1)" == *"Server startup complete"* ]]; }
esperar RabbitMQ 120 rabbit_listo

# Clave y clientes efímeros: no son credenciales reales.
KEY="$(docker run --rm $IMG python -c 'import secrets; print(secrets.token_hex(32))')"
m4="$(docker run --rm $IMG python scripts/generar_cliente.py --client-id module-4 --role publish-reader)"
m1="$(docker run --rm $IMG python scripts/generar_cliente.py --client-id module-1 --role service)"
secreto() { echo "$1" | awk '/^client_secret:/ {print $2}'; }
entrada() { echo "$1" | sed -n "s/^AUTH_CLIENTS='\(.*\)'$/\1/p"; }
AUTH_CLIENTS="$(docker run --rm -e A="$(entrada "$m4")" -e B="$(entrada "$m1")" $IMG python -c \
  'import json, os; d = json.loads(os.environ["A"]); d.update(json.loads(os.environ["B"])); print(json.dumps(d))')"

echo "--- 1. M3 con scheduler real, publicador simulado y AMQP"
docker run -d --name issue23-m3 --network $NET \
  -e APP_ENV=dev -e DATABASE_URL="$DBURL" -e EVENT_TRANSPORT=amqp -e AMQP_URL="$AMQP" \
  -e PUBLISHER_MODE=mock -e MOCK_LATENCY_SECONDS=0.2 -e MOCK_FAILURE_RATE=0 \
  -e SCHEDULER_ENABLED=true -e JWT_SECRET_KEY="$KEY" -e AUTH_CLIENTS="$AUTH_CLIENTS" \
  -e AUTH_COOKIE_SECURE=false \
  $IMG >/dev/null
esperar "M3 (/api/health)" 90 docker exec issue23-m3 python -c \
  "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health')" \
  || { docker logs --tail 40 issue23-m3; exit 1; }
docker exec issue23-m3 alembic current 2>/dev/null | tail -1

echo "--- 2. Verificación"
estado=0
docker run --rm --network $NET --user "$(id -u 2>/dev/null || echo 0)" \
  -v "$(montable "$DIR"):/verif:ro" -v "$(montable "$RAIZ/docs/contratos"):/salida" \
  -e PYTHONPATH=/app -e APP_ENV=dev -e JWT_SECRET_KEY="$KEY" \
  -e M3_URL=http://issue23-m3:8000 -e AMQP_URL="$AMQP" -e DATABASE_URL="$DBURL" \
  -e M4_CLIENT_SECRET="$(secreto "$m4")" -e M1_CLIENT_SECRET="$(secreto "$m1")" \
  -e SOLO_CARRERA="$SOLO_CARRERA" -e M3_VERSION="$VERSION" \
  $IMG python /verif/verificar.py || estado=$?

if [ $estado -ne 0 ]; then
  echo "--- Log del M3"
  docker logs --tail 60 issue23-m3
fi
exit $estado
