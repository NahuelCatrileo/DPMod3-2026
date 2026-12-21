#!/usr/bin/env bash
# Issue #27 · Cuenta viewer de prueba en DEV, de extremo a extremo.
# Procedimiento: docs/cuenta-viewer-dev.md. Resultados: docs/pruebas-issue-27.md.
#
# Levanta PostgreSQL y el M3 de este working tree en una red propia y sigue
# la guía paso a paso: registra la cuenta por la API, le asigna el rol con el
# mismo UPDATE por psql, verifica login, refresh y /api/auth/me
# (verificar.py, dentro del contenedor del M3) y al final la desactiva.
#
# Requisitos: Docker. Uso, desde la raíz del repo:
#   bash scripts/verificacion_issue27/run.sh
set -euo pipefail
# Git Bash en Windows reescribe las rutas que empiezan con /.
docker() { MSYS_NO_PATHCONV=1 command docker "$@"; }

DIR="$(cd "$(dirname "$0")" && pwd)"
RAIZ="$(cd "$DIR/../.." && pwd)"
IMG=issue27-m3:local
NET=issue27-net
PG=issue27-pg
M3=issue27-m3
DBURL=postgresql+psycopg2://pubtube:pubtube@$PG:5432/pubtube_m3
EMAIL=viewer-d82@example.com
CONTROL=control-d82@example.com

limpiar() {
  docker rm -f $PG $M3 >/dev/null 2>&1 || true
  docker network rm $NET >/dev/null 2>&1 || true
}
limpiar
trap limpiar EXIT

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

echo "--- 0. Imagen, PostgreSQL y M3"
(cd "$RAIZ" && docker build -q -t $IMG . >/dev/null)
docker network create $NET >/dev/null
docker run -d --name $PG --network $NET \
  -e POSTGRES_USER=pubtube -e POSTGRES_PASSWORD=pubtube -e POSTGRES_DB=pubtube_m3 \
  postgres:16-alpine >/dev/null
esperar PostgreSQL 60 docker exec $PG pg_isready -U pubtube
# Clave efímera: no es una credencial real.
KEY="$(docker run --rm $IMG python -c 'import secrets; print(secrets.token_hex(32))')"
docker run -d --name $M3 --network $NET \
  -e APP_ENV=dev -e DATABASE_URL="$DBURL" -e EVENT_TRANSPORT=log -e PUBLISHER_MODE=mock \
  -e SCHEDULER_ENABLED=false -e JWT_SECRET_KEY="$KEY" -e AUTH_COOKIE_SECURE=false \
  $IMG >/dev/null
esperar "M3 (/api/health)" 90 docker exec $M3 python -c \
  "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health')" \
  || { docker logs --tail 40 $M3; exit 1; }

estado=0
verificar() {
  docker exec -e VIEWER_EMAIL=$EMAIL -e CONTROL_EMAIL=$CONTROL $M3 \
    python scripts/verificacion_issue27/verificar.py "$1" || estado=$?
  if [ $estado -ne 0 ]; then
    echo "--- Log del M3"
    docker logs --tail 40 $M3
    exit $estado
  fi
}

# El mismo SQL de docs/cuenta-viewer-dev.md. Exige exactamente una fila.
psql_guia() {  # descripción; el SQL llega por stdin
  local salida
  salida="$(docker exec -i $PG sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"')"
  echo "$salida"
  if [[ "$salida" != *"UPDATE 1"* ]]; then
    echo "FALLA $1: el UPDATE no tocó exactamente una fila" >&2
    exit 1
  fi
  echo "OK   $1"
}

asignar_viewer() {
  psql_guia "$1" <<SQL
UPDATE app_user SET role = 'viewer'
 WHERE email_normalized = '$EMAIL'
   AND role IN ('user', 'viewer')
RETURNING id, email_normalized, role, is_active;
SQL
}

echo "--- 1. Registro por la API (guía, paso 1)"
verificar antes

echo "--- 2. Rol asignado con psql (guía, paso 2). Se repite: es idempotente"
asignar_viewer "asignación"
asignar_viewer "asignación repetida"

echo "--- 3. Login, refresh y /api/auth/me (guía, paso 3)"
verificar despues

echo "--- 4. Desactivar la cuenta al terminar (guía, paso 4)"
psql_guia "desactivación" <<SQL
UPDATE app_user SET is_active = false
 WHERE email_normalized = '$EMAIL'
   AND role = 'viewer'
RETURNING id, email_normalized, role, is_active;
SQL
verificar limpieza

echo "--- Todo verificado"
