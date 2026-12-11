#!/bin/bash
# CI only: runs the stack's images with this repo's config on the GitHub runner, using dummy secrets.
#   ci-stack.sh up       start TimescaleDB (runs initdb/10-roles.sh) and Grafana
#   ci-stack.sh verify   check roles, permissions and the Grafana data source
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
work="${RUNNER_TEMP:-/tmp}/homedata-ci"
images_json="$(docker compose -f "$repo/compose/docker-compose.yml" config --format json)"
db_image="$(jq -r '.services.timescaledb.image' <<<"$images_json")"
grafana_image="$(jq -r '.services.grafana.image' <<<"$images_json")"

q() { docker exec -i homedata-ci-db psql -X -q -tA -v ON_ERROR_STOP=1 "$@"; }

up() {
  mkdir -p "$work/secrets"
  for s in postgres_superuser scribe_password grafana_ro_password grafana_admin_password; do
    head -c 24 /dev/urandom | base64 | tr -d '/+=' > "$work/secrets/$s"
  done
  chmod 0444 "$work/secrets/"*
  docker network create homedata-ci >/dev/null

  docker run -d --name homedata-ci-db --network homedata-ci \
    -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD_FILE=/run/secrets/postgres_superuser -e POSTGRES_DB=homedata \
    -e POSTGRES_INITDB_ARGS="--encoding=UTF8 --locale=C.UTF-8 --auth-host=scram-sha-256" -e TIMESCALEDB_TELEMETRY=off \
    -v "$repo/config/pg_hba.conf:/etc/homedata/pg_hba.conf:ro" \
    -v "$repo/initdb/10-roles.sh:/docker-entrypoint-initdb.d/10-roles.sh:ro" \
    -v "$work/secrets/postgres_superuser:/run/secrets/postgres_superuser:ro" \
    -v "$work/secrets/scribe_password:/run/secrets/scribe_password:ro" \
    -v "$work/secrets/grafana_ro_password:/run/secrets/grafana_ro_password:ro" \
    "$db_image" postgres -c hba_file=/etc/homedata/pg_hba.conf -c password_encryption=scram-sha-256 >/dev/null

  for _ in $(seq 1 60); do
    if docker exec homedata-ci-db pg_isready -q -U postgres -d homedata && \
       q -U postgres -d homedata -c "SELECT 1 FROM pg_roles WHERE rolname = 'grafana_ro'" | grep -q 1; then break; fi
    sleep 2
  done

  # Stand-in for the tables Scribe creates on Tower (same names and columns as Scribe 4.6), so
  # migrations that read ha.* can be applied and tested here.
  q -U postgres -d homedata <<'SQL'
SET ROLE scribe;
CREATE TABLE ha.entities (id serial PRIMARY KEY, entity_id text UNIQUE NOT NULL, name text, domain text,
  platform text, device_id text, area_id text, capabilities jsonb, unique_id text);
CREATE TABLE ha.states_raw (time timestamptz NOT NULL, metadata_id int NOT NULL REFERENCES ha.entities(id),
  state text, value double precision, attributes jsonb, UNIQUE (metadata_id, time));
SELECT create_hypertable('ha.states_raw', 'time');
INSERT INTO ha.entities (entity_id) VALUES ('sensor.navien_water_flow'), ('binary_sensor.navien_recirculation_running');
-- A 30 s recirculation run (3.6 gpm) and a 60 s real draw (2.0 gpm) an hour later.
INSERT INTO ha.states_raw (time, metadata_id, state, value) VALUES
  ('2026-12-11 16:25:27+00', 2, 'on', NULL), ('2026-12-11 16:25:57+00', 2, 'off', NULL),
  ('2026-12-11 16:25:27+00', 1, '3.6', 3.6), ('2026-12-11 16:25:57+00', 1, '0.0', 0),
  ('2026-12-11 17:25:00+00', 1, '2.0', 2.0), ('2026-12-11 17:26:00+00', 1, '0.0', 0);
SQL

  docker run -d --name homedata-ci-grafana --network homedata-ci --user 472:0 \
    -e GF_SECURITY_ADMIN_USER=admin -e GF_SECURITY_ADMIN_PASSWORD__FILE=/run/secrets/grafana_admin_password \
    -e GF_ANALYTICS_REPORTING_ENABLED=false -e GF_PLUGINS_PREINSTALL_DISABLED=true \
    -v "$repo/config/grafana/provisioning:/etc/grafana/provisioning:ro" \
    -v "$work/secrets/grafana_admin_password:/run/secrets/grafana_admin_password:ro" \
    -v "$work/secrets/grafana_ro_password:/run/secrets/grafana_ro_password:ro" \
    --add-host homedata-timescaledb:"$(docker inspect -f '{{(index .NetworkSettings.Networks "homedata-ci").IPAddress}}' homedata-ci-db)" \
    -p 127.0.0.1:3300:3000 "$grafana_image" >/dev/null
}

# The expect() checks are eval-ed strings on purpose, so single quotes are intended.
# shellcheck disable=SC2016
verify() {
  local fail=0
  expect() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi; }

  expect "migrator is not a superuser" \
    '[ "$(q -U postgres -d homedata -c "SELECT rolsuper FROM pg_roles WHERE rolname = '"'migrator'"'")" = f ]'
  expect "migration 0001 recorded once" \
    '[ "$(q -U migrator -d homedata -c "SELECT count(*) FROM meta.schema_migrations WHERE version = '"'0001_init_features'"'")" = 1 ]'
  expect "grafana_ro can read features views" \
    '[ "$(q -U postgres -d homedata -c "SELECT has_table_privilege('"'grafana_ro'"', '"'features.about'"', '"'SELECT'"')")" = t ]'
  expect "scribe can make a hypertable (TimescaleDB functions visible)" \
    'q -U postgres -d homedata -c "SET ROLE scribe; CREATE TABLE ha.ci_ht (time timestamptz NOT NULL, v int); SELECT create_hypertable('"'ha.ci_ht'"', '"'time'"'); DROP TABLE ha.ci_ht;" >/dev/null'
  expect "grafana_ro can use time_bucket" \
    '[ "$(q -U postgres -d homedata -c "SET ROLE grafana_ro; SELECT count(*) FROM (SELECT time_bucket('"'1 hour'"', now())) x")" = 1 ]'
  expect "flow_events splits recirculation from a real draw" \
    '[ "$(q -U postgres -d homedata -c "SELECT string_agg(kind || '"':'"' || gallons, '"','"' ORDER BY start_time) FROM features.flow_events")" = "recirculation:1.80,draw:2.00" ]'
  expect "daily_hot_water counts 1 draw and 1 recirculation run" \
    '[ "$(q -U postgres -d homedata -c "SELECT draws || '"'/'"' || recirc_runs FROM features.daily_hot_water")" = "1/1" ]'
  expect "grafana_ro can read the hot-water views" \
    '[ "$(q -U postgres -d homedata -c "SET ROLE grafana_ro; SELECT count(*) FROM features.draws")" = 1 ]'
  expect "grafana_ro cannot create tables" \
    '[ "$(q -U postgres -d homedata -c "SELECT has_schema_privilege('"'grafana_ro'"', '"'features'"', '"'CREATE'"')")" = f ]'
  expect "network login as postgres is rejected" \
    '! PGPASSWORD="$(cat "$work/secrets/postgres_superuser")" docker exec -e PGPASSWORD homedata-ci-db psql -X -h 127.0.0.1 -U postgres -d homedata -c "SELECT 1" >/dev/null 2>&1'

  local pass health=""
  pass="$(cat "$work/secrets/grafana_admin_password")"
  for _ in $(seq 1 45); do
    health="$(curl -fsS -u "admin:$pass" http://127.0.0.1:3300/api/datasources/uid/homedata/health 2>/dev/null || true)"
    [ -n "$health" ] && break
    sleep 2
  done
  expect "grafana HomeData data source is healthy" 'jq -e ".status == \"OK\"" <<<"$health" >/dev/null'
  expect "grafana Hot water dashboard is provisioned" \
    'curl -fsS -u "admin:$pass" "http://127.0.0.1:3300/api/dashboards/uid/hot-water" | jq -e ".dashboard.title == \"Hot water\"" >/dev/null'
  [ "$fail" = 0 ] || { echo "$health"; exit 1; }
}

case "${1:-}" in
  up) up ;;
  verify) verify ;;
  *) echo "usage: $0 up|verify" >&2; exit 2 ;;
esac
