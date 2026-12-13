#!/usr/bin/env bash
# Verificación de extremo a extremo del contrato con el M4 (ADR-0011).
# Resultados e interpretación: docs/pruebas-contrato-m4.md.
#
# Levanta PostgreSQL, RabbitMQ y el M3 de este working tree en una red
# propia, y corre verificar.py dentro de la imagen del M3:
#   1. El M3 arranca y migra una base PostgreSQL vacía hasta 0005.
#   2. verificar.py: dos usuarios, eventos en RabbitMQ, historial y reenvío.
#   3. La migración 0005 se revierte a 0004 y vuelve a head sobre la base
#      con datos.
#
# Requisitos: Docker. Uso, desde la raíz del repo:
#   bash scripts/verificacion_m4/run.sh
set -euo pipefail
# Git Bash en Windows reescribe las rutas que empiezan con /.
docker() { MSYS_NO_PATHCONV=1 command docker "$@"; }

DIR="$(cd "$(dirname "$0")" && pwd)"
RAIZ="$(cd "$DIR/../.." && pwd)"
IMG=m4verif-m3:local
NET=m4verif-net
DBURL=postgresql+psycopg2://pubtube:pubtube@m4verif-pg:5432/pubtube_m3
AMQP=amqp://guest:guest@m4verif-rabbit:5672/

limpiar() {
  docker rm -f m4verif-pg m4verif-rabbit m4verif-m3 >/dev/null 2>&1 || true
  docker network rm $NET >/dev/null 2>&1 || true
}
limpiar
trap limpiar EXIT

echo "--- 0. Imagen e infraestructura"
(cd "$RAIZ" && docker build -q -t $IMG . >/dev/null)
docker network create $NET >/dev/null
docker run -d --name m4verif-pg --network $NET \
  -e POSTGRES_USER=pubtube -e POSTGRES_PASSWORD=pubtube -e POSTGRES_DB=pubtube_m3 \
  postgres:16-alpine >/dev/null
# La misma imagen que docker-compose.yml.
docker run -d --name m4verif-rabbit --network $NET rabbitmq:3-management-alpine >/dev/null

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
esperar PostgreSQL 60 docker exec m4verif-pg pg_isready -U pubtube
# Se lee el log en vez de usar `docker exec rabbitmq-diagnostics`: ese comando
# corre como root y, si llega antes que el servidor, crea .erlang.cookie con
# dueño root y RabbitMQ no arranca (eacces).
# Sin `| grep -q`: con pipefail, el SIGPIPE de docker logs haría fallar el pipe.
rabbit_listo() { [[ "$(docker logs m4verif-rabbit 2>&1)" == *"Server startup complete"* ]]; }
esperar RabbitMQ 120 rabbit_listo

# Clave y clientes efímeros: no son credenciales reales.
KEY="$(docker run --rm $IMG python -c 'import secrets; print(secrets.token_hex(32))')"
m4="$(docker run --rm $IMG python scripts/generar_cliente.py --client-id module-4 --role publish-reader)"
otro="$(docker run --rm $IMG python scripts/generar_cliente.py --client-id module-x --role service)"
M4_SECRET="$(echo "$m4" | awk '/^client_secret:/ {print $2}')"
OTRO_SECRET="$(echo "$otro" | awk '/^client_secret:/ {print $2}')"
AUTH_CLIENTS="$(docker run --rm -e A="$(echo "$m4" | sed -n "s/^AUTH_CLIENTS='\(.*\)'$/\1/p")" \
  -e B="$(echo "$otro" | sed -n "s/^AUTH_CLIENTS='\(.*\)'$/\1/p")" $IMG \
  python -c 'import json, os; print(json.dumps({**json.loads(os.environ["A"]), **json.loads(os.environ["B"])}))')"

echo "--- 1. M3 sobre PostgreSQL vacío (migra a head al arrancar)"
docker run -d --name m4verif-m3 --network $NET \
  -e APP_ENV=dev -e DATABASE_URL="$DBURL" -e EVENT_TRANSPORT=amqp -e AMQP_URL="$AMQP" \
  -e PUBLISHER_MODE=mock -e MOCK_LATENCY_SECONDS=0.2 -e MOCK_FAILURE_RATE=0 \
  -e SCHEDULER_ENABLED=true -e JWT_SECRET_KEY="$KEY" -e AUTH_CLIENTS="$AUTH_CLIENTS" \
  -e AUTH_COOKIE_SECURE=false $IMG >/dev/null
esperar "M3 (/api/health)" 90 docker exec m4verif-m3 python -c \
  "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health')" \
  || { docker logs --tail 40 m4verif-m3; exit 1; }
docker exec m4verif-m3 alembic current 2>/dev/null | tail -1

echo "--- 2. Verificación con dos usuarios"
estado=0
docker run --rm --network $NET -v "$DIR:/verif:ro" \
  -e M3_URL=http://m4verif-m3:8000 -e AMQP_URL="$AMQP" \
  -e M4_CLIENT_SECRET="$M4_SECRET" -e OTRO_CLIENT_SECRET="$OTRO_SECRET" \
  $IMG python /verif/verificar.py || estado=$?

echo "--- 3. Migración 0005 en PostgreSQL: bajar a 0004 y volver a head"
docker exec m4verif-m3 sh -c 'alembic downgrade 0004 && alembic upgrade head && alembic current' \
  2>&1 | tail -1
docker exec m4verif-pg psql -U pubtube -d pubtube_m3 -tAc \
  "SELECT count(*) || ' publicaciones, versiones: ' || string_agg(DISTINCT version::text, ',') FROM publication"

if [ $estado -ne 0 ]; then
  echo "--- Log del M3"
  docker logs --tail 40 m4verif-m3
fi
exit $estado
