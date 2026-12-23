#!/usr/bin/env bash
set -euo pipefail

image="${1:?pass the local image reference or a GHCR digest}"
gateway_image="${GATEWAY_IMAGE:-ghcr.io/tilininsano312/pubtube-mod4:develop}"
network="m3-smoke-$BASHPID"
module="$network-api"
gateway="$network-gateway"
postgres="$network-postgres"
rabbit="$network-rabbitmq"
jwt_secret="$(openssl rand -hex 32)"

cleanup() {
  local status=$?
  if (( status != 0 )); then
    for container in "$module" "$gateway" "$postgres" "$rabbit"; do
      docker logs --tail 80 "$container" >&2 || true
    done
  fi
  docker rm -fv "$module" "$gateway" "$postgres" "$rabbit" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null 2>&1 || true
}
trap cleanup EXIT

wait_for() {
  local attempts="$1" i
  shift
  for ((i=0; i<attempts; i++)); do
    if "$@"; then
      return 0
    fi
    sleep 2
  done
  return 1
}

docker network create "$network" >/dev/null
docker run -d --name "$postgres" --network "$network" --network-alias postgres \
  -e POSTGRES_USER=smoke -e POSTGRES_PASSWORD=smoke -e POSTGRES_DB=smoke \
  postgres:16-alpine >/dev/null
docker run -d --name "$rabbit" --network "$network" --network-alias rabbitmq \
  -e RABBITMQ_DEFAULT_USER=smoke -e RABBITMQ_DEFAULT_PASS=smoke \
  rabbitmq:4-management >/dev/null
wait_for 45 docker exec "$postgres" pg_isready -q -h 127.0.0.1 -U smoke -d smoke
# La CLI de Erlang puede crear la cookie mientras el broker todavía arranca.
wait_for 45 docker exec --user rabbitmq "$rabbit" rabbitmq-diagnostics -q check_port_connectivity >/dev/null 2>&1
db=postgresql+psycopg2://smoke:smoke@postgres:5432/smoke

# Reproduce una actualización PostgreSQL con datos previos al cambio de esquema.
docker run --rm --network "$network" -e APP_ENV=test -e DATABASE_URL="$db" \
  "$image" alembic upgrade 0005
docker exec -i "$postgres" psql -X -v ON_ERROR_STOP=1 -U smoke -d smoke <<'SQL'
INSERT INTO publication
    (id, content_id, state, schedule_at, timezone, correlation_id, created_at, updated_at)
VALUES ('smoke-existing', 'smoke-existing', 'published', now(), 'UTC', 'smoke-existing', now(), now());
SQL

cred="$(docker run --rm "$image" python scripts/generar_cliente.py --client-id module-ci)"
client_secret="$(awk '/^client_secret:/ {print $2}' <<< "$cred")"
auth_clients="$(sed -n "s/^AUTH_CLIENTS='\(.*\)'$/\1/p" <<< "$cred")"
test -n "$client_secret"
test -n "$auth_clients"
if [[ "${GITHUB_ACTIONS:-}" == true ]]; then
  echo "::add-mask::$client_secret"
fi

docker run -d --name "$module" --network "$network" --network-alias module3 \
  -p 127.0.0.1::8000 -e APP_ENV=test -e DATABASE_URL="$db" \
  -e PUBLISHER_MODE=mock -e MOCK_LATENCY_SECONDS=0 -e MOCK_FAILURE_RATE=0 \
  -e SCHEDULER_ENABLED=true -e EVENT_TRANSPORT=amqp \
  -e AMQP_URL=amqp://smoke:smoke@rabbitmq:5672/ -e AMQP_EXCHANGE=pubtube.events \
  -e JWT_SECRET_KEY="$jwt_secret" -e AUTH_CLIENTS="$auth_clients" "$image" >/dev/null
docker run -d --name "$gateway" --network "$network" \
  -p 127.0.0.1::8000 -e GATEWAY_PORT=8000 -e JWT_SECRET="$jwt_secret" \
  -e JWT_ALGORITHM=HS256 -e MODULE3_URL=http://module3:8000 "$gateway_image" >/dev/null

m3="http://$(docker port "$module" 8000/tcp)"
gw="http://$(docker port "$gateway" 8000/tcp)"
http=(curl --fail --silent --show-error --max-time 5)
health() {
  "${http[@]}" "$m3/health" | jq -e '
    .status == "ok" and .data.publisherMode == "mock"
    and .data.eventTransport == "amqp" and .data.schedulerRunning == true'
}
wait_for 45 health
wait_for 45 "${http[@]}" "$gw/api/health" >/dev/null
test "$(docker exec "$postgres" psql -XAt -U smoke -d smoke \
  -c "SELECT change_seq FROM publication WHERE id='smoke-existing'")" = 1

# La sonda de despliegue usa credenciales de servicio (RBAC del Gateway,
# US-D8.2: /api/publish/health no exige permiso de usuario).
service_token="$("${http[@]}" -d grant_type=client_credentials -d client_id=module-ci \
  --data-urlencode "client_secret=$client_secret" "$m3/api/auth/token" | jq -er .access_token)"
if [[ "${GITHUB_ACTIONS:-}" == true ]]; then
  echo "::add-mask::$service_token"
fi
service_auth=(-H "Authorization: Bearer $service_token")
"${http[@]}" "${service_auth[@]}" "$gw/api/publish/health" >/dev/null

# Las rutas /api/publish/schedule y /api/publish/{id}/status a través del
# Gateway exigen un token de usuario (kind=user, role=user). Se emite con el
# registro y login de M3.
registered="$("${http[@]}" -H 'Content-Type: application/json' \
  -d '{"displayName":"smoke","email":"smoke@ci.test","password":"clave-de-smoke-1"}' \
  "$m3/api/auth/register")"
owner_id="$(jq -er '.data.id' <<< "$registered")"
token="$("${http[@]}" -H 'Content-Type: application/json' \
  -d '{"email":"smoke@ci.test","password":"clave-de-smoke-1"}' \
  "$m3/api/auth/login" | jq -er .access_token)"
if [[ "${GITHUB_ACTIONS:-}" == true ]]; then
  echo "::add-mask::$token"
fi
auth=(-H "Authorization: Bearer $token")

docker exec -i "$module" python - <<'PY'
import os

import pika

with pika.BlockingConnection(pika.URLParameters(os.environ["AMQP_URL"])) as connection:
    channel = connection.channel()
    channel.exchange_declare(exchange="pubtube.events", exchange_type="topic", durable=True)
    channel.queue_declare(queue="smoke-events", durable=True)
    channel.queue_bind(
        queue="smoke-events", exchange="pubtube.events", routing_key="m3.publish.#",
    )
PY

schedule_at="$(date -u -d '+12 seconds' +%Y-%m-%dT%H:%M:%SZ)"
publish_id="$("${http[@]}" "${auth[@]}" -H 'Content-Type: application/json' \
  -d "{\"contentId\":\"smoke-content\",\"scheduleAt\":\"$schedule_at\",\"timezone\":\"UTC\"}" \
  "$gw/api/publish/schedule" | jq -er 'select(.state == "pending") | .publishId')"
video_id="$(printf 'yt:smoke-content' | sha256sum | cut -c1-11)"
published() {
  "${http[@]}" "${auth[@]}" "$gw/api/publish/$publish_id/status" \
    | jq -e --arg video "$video_id" '.state == "published" and .youtubeVideoId == $video'
}
wait_for 30 published >/dev/null

docker exec -i "$module" python - "$video_id" "$owner_id" <<'PY'
import json
import os
import sys

import pika

with pika.BlockingConnection(pika.URLParameters(os.environ["AMQP_URL"])) as connection:
    channel = connection.channel()
    messages = channel.consume("smoke-events", auto_ack=True, inactivity_timeout=10)
    for expected in ("m3.publish.scheduled", "m3.publish.completed"):
        method, properties, body = next(messages)
        assert method is not None, f"RabbitMQ did not receive {expected}"
        event = json.loads(body)
        assert event["type"] == properties.type == method.routing_key == expected
        assert event["payload"]["contentId"] == "smoke-content"
        assert event["payload"]["ownerId"] == sys.argv[2]
    assert event["payload"]["youtubeVideoId"] == sys.argv[1]
PY

# El CMD vuelve a ejecutar Alembic sobre head y los datos deben seguir disponibles.
docker restart "$module" >/dev/null
m3="http://$(docker port "$module" 8000/tcp)"
wait_for 45 health
wait_for 30 published >/dev/null
echo 'PostgreSQL upgrade/restart, M3 health, Gateway JWT, scheduler and RabbitMQ verified.'
