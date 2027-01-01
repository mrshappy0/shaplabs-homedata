#!/bin/bash
# CI only: runs the stack's images with this repo's config on the GitHub runner, using dummy secrets.
#   ci-stack.sh up       start TimescaleDB (runs initdb/10-roles.sh) and Grafana
#   ci-stack.sh verify   check roles, permissions and the Grafana data source
#   ci-stack.sh upgrade  create a database with an older TimescaleDB, then upgrade it the way a deploy does
#   ci-stack.sh learner  seed a synthetic household, run the learner image against it, check its API and backtest
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
work="${RUNNER_TEMP:-/tmp}/homedata-ci"
images_json="$(docker compose -f "$repo/compose/docker-compose.yml" config --format json)"
db_image="$(jq -r '.services.timescaledb.image' <<<"$images_json")"
grafana_image="$(jq -r '.services.grafana.image' <<<"$images_json")"

q() { docker exec -i homedata-ci-db psql -X -q -tA -v ON_ERROR_STOP=1 "$@"; }

up() {
  mkdir -p "$work/secrets"
  for s in postgres_superuser scribe_password grafana_ro_password grafana_admin_password learner_password mastra_ro_password; do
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

  # The one-time roles step from docs/one-time, exactly as Tower runs it (before migration 0003).
  { printf '\\set learner_pw %s\n\\set mastra_pw %s\n' "$(cat "$work/secrets/learner_password")" \
      "$(cat "$work/secrets/mastra_ro_password")"
    cat "$repo/docs/one-time/2026-12-12-learner-and-mastra-roles.sql"; } | q -U postgres -d homedata >/dev/null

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
  expect "learner can write its own tables only" \
    '[ "$(q -U postgres -d homedata -c "SELECT has_table_privilege('"'learner'"', '"'learner.plans'"', '"'INSERT'"')::text || has_table_privilege('"'learner'"', '"'ha.states_raw'"', '"'INSERT'"')::text || has_schema_privilege('"'learner'"', '"'learner'"', '"'CREATE'"')::text")" = truefalsefalse ]'
  expect "learner can read the hot-water views" \
    '[ "$(q -U postgres -d homedata -c "SET ROLE learner; SELECT count(*) FROM features.draws")" = 1 ]'
  expect "mastra_ro reads features and scores but writes nothing" \
    '[ "$(q -U postgres -d homedata -c "SELECT has_table_privilege('"'mastra_ro'"', '"'learner.daily_scores'"', '"'SELECT'"')::text || has_table_privilege('"'mastra_ro'"', '"'learner.plans'"', '"'INSERT'"')::text")" = truefalse ]'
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

# shellcheck disable=SC2016
learner() {
  local fail=0 image="homedata-learner:ci" base="http://127.0.0.1:8080" body
  expect() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi; }

  # 8 weeks of a made-up household (Oct 1 - Nov 25, 2026), written the way Scribe writes: as raw HA states.
  { echo "SET ROLE scribe;"; docker run --rm "$image" synth-sql --start 2026-10-01 --days 56; } \
    | q -U postgres -d homedata >/dev/null

  # The views must not re-read the archive once per water use (they did before 0004: 37 s after three weeks of real
  # data). 100k temperature readings on days that already have data make that show up as a timeout, and change no result.
  q -U postgres -d homedata -c "SET ROLE scribe; INSERT INTO ha.states_raw (time, metadata_id, state, value)
    SELECT '2026-10-02 00:00:00+00'::timestamptz + g * interval '45 seconds', e.id, '70', 70
    FROM generate_series(1, 100000) g, ha.entities e WHERE e.entity_id = 'sensor.navien_inlet_temp'
    ON CONFLICT DO NOTHING; RESET ROLE; ANALYZE ha.states_raw;" >/dev/null
  expect "hot-water views stay fast on a big archive" \
    'q -U postgres -d homedata -c "SET statement_timeout = '"'5s'"'; SELECT count(*) FROM features.draws; SELECT count(*) FROM features.daily_hot_water;" >/dev/null'

  # The learner the way compose runs it: read-only, no capabilities, non-root, password from a file.
  docker run -d --name homedata-ci-learner --network homedata-ci --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges:true --memory 512m --pids-limit 64 \
    -e PGHOST=homedata-ci-db -e TZ=America/Denver \
    -v "$work/secrets/learner_password:/run/secrets/learner_password:ro" \
    -p 127.0.0.1:8080:8080 "$image" >/dev/null
  for _ in $(seq 1 30); do curl -fsS "$base/health" >/dev/null 2>&1 && break; sleep 1; done

  expect "health is ok and sees the data" 'curl -fsS "$base/health" | jq -e ".ok and (.data_through | startswith(\"2026-12-11\"))" >/dev/null'
  expect "runs as uid 10001" '[ "$(docker exec homedata-ci-learner id -u)" = 10001 ]'
  body="$(curl -fsS "$base/v1/use-cases/recirc/windows?date=2026-11-26")"
  expect "windows for a day after the synthetic data" \
    'jq -e ".model.id == \"tsb\" and (.windows | length) > 0 and (.slot_probabilities | length) == 96" <<<"$body" >/dev/null'
  expect "not ready before 7 days of history" \
    '[ "$(curl -s -o /dev/null -w "%{http_code}" "$base/v1/use-cases/recirc/windows?date=2026-10-05")" = 404 ]'
  body="$(curl -fsS "$base/v1/use-cases/recirc/backtest?from=2026-10-01&to=2026-11-25")"
  echo "backtest (tsb, real views): $(jq -c .totals <<<"$body")"
  expect "TSB backtest on the real views: hit rate >= 0.5, waste <= 0.45" \
    'jq -e ".totals.hit_rate >= 0.5 and .totals.waste_rate <= 0.45 and .totals.days == 48" <<<"$body" >/dev/null'
  naive="$(curl -fsS "$base/v1/use-cases/recirc/backtest?from=2026-10-01&to=2026-11-25&model=last-week" | jq .totals.hit_rate)"
  expect "TSB beats last-week ($naive)" 'jq -e --argjson n "$naive" ".totals.hit_rate > \$n" <<<"$body" >/dev/null'
  curl -fsS -X PUT -H 'Content-Type: application/json' "$base/v1/use-cases/recirc/plans/2026-11-24" \
    -d '{"mode":"shadow","model":{"id":"tsb"},"windows":[{"start":"2026-11-24T06:25:00-07:00","end":"2026-11-24T07:20:00-07:00","probability":0.8}]}' >/dev/null
  body="$(curl -fsS -X POST "$base/v1/use-cases/recirc/scores/2026-11-24")"
  expect "a stored plan is scored" 'jq -e ".mode == \"shadow\" and .windows == 1 and .hits >= 1" <<<"$body" >/dev/null'
  expect "scores are stored and readable by Grafana" \
    '[ "$(q -U postgres -d homedata -c "SET ROLE grafana_ro; SELECT hits FROM learner.daily_scores WHERE day = '"'2026-11-24'"'")" = "$(jq .hits <<<"$body")" ]'
  expect "bad plan is refused" \
    '[ "$(curl -s -o /dev/null -w "%{http_code}" -X PUT "$base/v1/use-cases/recirc/plans/2026-11-24" -d "{\"mode\":\"live\",\"windows\":[{\"start\":\"x\"}]}")" = 400 ]'
  [ "$fail" = 0 ] || { docker logs homedata-ci-learner; exit 1; }
}

# Everything else here starts from an empty database, which always gets the newest extension. Tower's doesn't.
upgrade() {
  local old_image="timescale/timescaledb:2.32.2-pg17" name=homedata-ci-upgrade want db got out fail=0
  uq() { docker exec "$name" psql -X -q -tA -v ON_ERROR_STOP=1 -U postgres "$@"; }
  start() {
    docker run -d --name "$name" --network none -e POSTGRES_PASSWORD=ci-only -e POSTGRES_DB=homedata \
      -e TIMESCALEDB_TELEMETRY=off -v "$name:/var/lib/postgresql/data" "$1" >/dev/null
    for _ in $(seq 1 60); do docker exec "$name" pg_isready -q -h 127.0.0.1 -U postgres -d homedata && return 0; sleep 1; done
    echo "FAIL $1 did not start"; docker logs "$name"; exit 1
  }

  start "$old_image"
  uq -d homedata -c "CREATE TABLE t (time timestamptz NOT NULL, v int); SELECT create_hypertable('t', 'time');
    INSERT INTO t SELECT '2026-12-01'::timestamptz + g * interval '1 hour', g FROM generate_series(1, 500) g" >/dev/null
  docker stop "$name" >/dev/null; docker rm "$name" >/dev/null

  start "$db_image"
  want="$(uq -d homedata -c "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'")"
  got="$(uq -d homedata -c "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")"
  [ "$got" = 2.32.2 ] && [ "$got" != "$want" ] || { echo "FAIL expected to start from 2.32.2, older than $want; got $got"; fail=1; }
  bash "$repo/scripts/tower-deploy.sh" --upgrade-extension "$name"
  for db in homedata postgres template1; do
    got="$(uq -d "$db" -c "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")"
    if [ "$got" = "$want" ]; then echo "ok   $db upgraded to $want"; else echo "FAIL $db is at $got, not $want"; fail=1; fi
  done
  got="$(uq -d homedata -c "SELECT count(*) || '/' || sum(v) FROM t WHERE time > '2026-12-01'")"
  if [ "$got" = 500/125250 ]; then echo "ok   data intact after the upgrade"; else echo "FAIL data after upgrade: $got"; fail=1; fi
  out="$(bash "$repo/scripts/tower-deploy.sh" --upgrade-extension "$name")"
  if [ -z "$out" ]; then echo "ok   a second run does nothing"; else echo "FAIL second run: $out"; fail=1; fi
  docker rm -f "$name" >/dev/null; docker volume rm "$name" >/dev/null
  [ "$fail" = 0 ] || exit 1
}

case "${1:-}" in
  up) up ;;
  upgrade) upgrade ;;
  verify) verify ;;
  learner) learner ;;
  *) echo "usage: $0 up|verify|upgrade|learner" >&2; exit 2 ;;
esac
