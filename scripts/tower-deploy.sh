#!/bin/bash
# HomeData deploy for Tower.
#
# Installed by hand (NOT by CI) at /mnt/user/appdata/HomeData/deploy.sh (root:root 0700) and bound to the
# GitHub Actions SSH key as a forced command in /boot/config/ssh/root/authorized_keys:
#   command="/mnt/user/appdata/HomeData/deploy.sh",restrict ssh-ed25519 AAAA... github-actions-homedata
#
# Whatever the SSH client asks for, that key can only:
#   1. fetch `main` of the repo from GitHub (never from the caller),
#   2. validate it: image allowlist, no privileged/host settings, volume and port allowlists,
#      a safe pg_hba.conf, and migrations that only add or replace things,
#   3. install config + compose, bring the stack up, bring the TimescaleDB extension in the existing databases up
#      to the version in the (allowlisted) image, apply new migrations as the non-superuser "migrator" role.
# It never runs scripts from the repo. All logic lives in this file.
#
# Other modes (used by CI and for local checks, never via SSH):
#   tower-deploy.sh --check <repo-dir>             validate a checkout only
#   tower-deploy.sh --migrate <repo-dir> <container>  apply migrations from a checkout to a running container
#   tower-deploy.sh --upgrade-extension <container>   only the TimescaleDB extension step

set -euo pipefail

REPO="mrshappy0/shaplabs-homedata"
REF="main"
PROJECT="homedata"
BASE="/mnt/user/appdata/HomeData"
DATA_BASE="/mnt/user/homedata" # array-only share for the database files
CONFIG_DIR="$BASE/config"
SECRETS_DIR="$BASE/secrets"
PROJECT_DIR="/boot/config/plugins/compose.manager/projects/HomeData"
DB_CONTAINER="homedata-timescaledb"
LOG="$BASE/deploy.log"
TOKEN_FILE="$SECRETS_DIR/github_read_token" # only needed while the repo is private

# Our own learner image (built by .github/workflows/learner-image.yml) only by digest, so a pushed tag can't change it.
ALLOWED_IMAGES='^(timescale/timescaledb:[0-9]+\.[0-9]+\.[0-9]+-pg17|grafana/grafana:[0-9]+\.[0-9]+\.[0-9]+|ghcr\.io/mrshappy0/homedata-learner(:[0-9]+\.[0-9]+\.[0-9]+)?@sha256:[0-9a-f]{64})$'
ALLOWED_CAPS='^(CHOWN|DAC_OVERRIDE|FOWNER|SETGID|SETUID)$'
# host_ip:published->target ("" host_ip = all interfaces)
ALLOWED_PORTS='^(192\.168\.1\.195:5435->5432|:3300->3000)$'
FORBIDDEN_SQL='(drop[[:space:]]+(table|schema|database|role|user|extension|owned)|truncate|delete[[:space:]]+from|alter[[:space:]]+(role|user|system|default[[:space:]]+privileges)|create[[:space:]]+(role|user|extension)|grant[[:space:]].*to[[:space:]]+public|copy[[:space:]]|lo_import|lo_export|pg_read_file|pg_write_file|dblink|set[[:space:]]+role|set[[:space:]]+session)'

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" | { if [ -w "$(dirname "$LOG")" ] 2>/dev/null; then tee -a "$LOG"; else cat; fi; }; }
die() { log "refusing: $*"; exit 1; }

# ---------------------------------------------------------------------------------------------- validation
validate() {
  local dir="$1"
  local compose="$dir/compose/docker-compose.yml" override="$dir/compose/docker-compose.override.yml"
  [ -f "$compose" ] && [ -f "$override" ] || die "compose files missing"

  local json
  COMPOSE_JSON=""
  json="$(docker compose -p "$PROJECT" --project-directory "$dir/compose" -f "$compose" -f "$override" config --format json)" \
    || die "docker compose config failed"

  local bad
  bad="$(jq -r '.services[].image' <<<"$json" | grep -vE "$ALLOWED_IMAGES" || true)"
  [ -z "$bad" ] || die "unexpected image(s): $bad"

  bad="$(jq -r '.services | to_entries[] | select(.value.privileged == true
            or (.value.network_mode // "" | test("^(host|container:)"))
            or (.value.pid // "") == "host" or (.value.ipc // "") == "host"
            or (.value.devices // [] | length) > 0
            or ((.value.security_opt // []) | index("no-new-privileges:true") | not)) | .key' <<<"$json")"
  [ -z "$bad" ] || die "privileged/host settings or missing no-new-privileges in: $bad"

  bad="$(jq -r '.services[] | (.cap_add // [])[]' <<<"$json" | grep -vE "$ALLOWED_CAPS" || true)"
  [ -z "$bad" ] || die "unexpected capabilities: $bad"

  bad="$(jq -r --arg base "$BASE/" --arg data "$DATA_BASE/" '.services[] | (.volumes // [])[]
            | select(.type != "tmpfs")
            | select((.type != "bind")
                     or (.source | contains(".."))
                     or (((.source | startswith($base)) or (.source | startswith($data)) or .source == "/etc/localtime") | not))
            | "\(.type):\(.source)"' <<<"$json")"
  [ -z "$bad" ] || die "volume outside $BASE or $DATA_BASE: $bad"

  bad="$(jq -r '.services[] | (.ports // [])[] | "\(.host_ip // ""):\(.published)->\(.target)"' <<<"$json" \
          | grep -vE "$ALLOWED_PORTS" || true)"
  [ -z "$bad" ] || die "unexpected port(s): $bad"

  # pg_hba.conf: no "trust" over the network, no network logins for postgres or migrator.
  local hba="$dir/config/pg_hba.conf"
  [ -f "$hba" ] || die "config/pg_hba.conf missing"
  bad="$(grep -vE '^[[:space:]]*(#|$)' "$hba" | awk '$1 ~ /^host/ && ($NF == "trust" || (($3 == "postgres" || $3 == "migrator" || $3 == "all") && $NF != "reject"))' || true)"
  [ -z "$bad" ] || die "unsafe pg_hba.conf line(s): $bad"

  # Grafana provisioning: data files only.
  bad="$(find "$dir/config/grafana" -type f ! -name '*.yaml' ! -name '*.yml' ! -name '*.json' 2>/dev/null || true)"
  [ -z "$bad" ] || die "unexpected file type in config/grafana: $bad"
  bad="$(find "$dir/config" -type l 2>/dev/null || true)"
  [ -z "$bad" ] || die "symlinks are not allowed in config/: $bad"

  # Migrations: NNNN_name.sql, additive only.
  local f
  for f in "$dir"/migrations/*; do
    [ -e "$f" ] || continue
    [[ "$(basename "$f")" =~ ^[0-9]{4}_[a-z0-9_]+\.sql$ ]] || die "bad migration name: $(basename "$f")"
    if sed -e 's/--.*$//' "$f" | tr '[:upper:]' '[:lower:]' | grep -qE "$FORBIDDEN_SQL"; then
      die "migration $(basename "$f") uses a forbidden statement (see FORBIDDEN_SQL)"
    fi
  done
  COMPOSE_JSON="$json"
  log "validation ok: images $(jq -r '[.services[].image] | join(" ")' <<<"$json")"
}

# Every secret file a service mounts must already exist and be non-empty. Otherwise Docker would create an
# empty directory in its place and the service would start without its password.
check_secrets() {
  local f missing=""
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    [ -f "$f" ] && [ -s "$f" ] || missing="$missing $(basename "$f")"
  done < <(jq -r --arg s "$SECRETS_DIR/" '.services[] | (.volumes // [])[] | select(.type == "bind") | .source
                                          | select(startswith($s))' <<<"$COMPOSE_JSON")
  [ -z "$missing" ] || die "secret(s) missing:$missing (see docs/bootstrap.md and docs/one-time/)"
}

# ---------------------------------------------------------------------------------------------- migrations
psql_in() { docker exec -i "$1" psql -X -q -v ON_ERROR_STOP=1 -U migrator -d homedata "${@:2}"; }

apply_migrations() {
  local dir="$1" container="$2" f version sum applied
  for f in "$dir"/migrations/*.sql; do
    [ -e "$f" ] || continue
    version="$(basename "$f" .sql)"
    sum="$(sha256sum "$f" | cut -d' ' -f1)"
    applied="$(psql_in "$container" -tA -c "SELECT sha256 FROM meta.schema_migrations WHERE version = '$version'")"
    if [ -n "$applied" ]; then
      [ "$applied" = "$sum" ] || die "migration $version was changed after it was applied (add a new migration instead)"
      continue
    fi
    log "applying migration $version"
    { cat "$f"; printf "\nINSERT INTO meta.schema_migrations (version, sha256) VALUES ('%s', '%s');\n" "$version" "$sum"; } \
      | psql_in "$container" --single-transaction -f - || die "migration $version failed (rolled back)"
  done
}

wait_db() {
  for _ in $(seq 1 60); do
    # TCP, not the socket: during first-start init the entrypoint runs a temporary server that only
    # listens on the socket, before the database and roles exist. Only the real server answers on TCP.
    docker exec "$1" pg_isready -q -h 127.0.0.1 -U postgres -d homedata && return 0
    sleep 2
  done
  die "database did not become ready"
}

# A new image only brings new program files. Each existing database keeps the TimescaleDB version it was created with
# until ALTER EXTENSION, which needs the superuser, so a migration can't do it. Does nothing when versions match.
# Covers every database: the image also installs the extension in "postgres" and "template1".
upgrade_extension() {
  local container="$1" dbs db versions from to
  dbs="$(docker exec "$container" psql -X -tA -v ON_ERROR_STOP=1 -U postgres -d postgres \
    -c 'SELECT datname FROM pg_database WHERE datallowconn ORDER BY datname')" || die "could not list databases"
  for db in $dbs; do
    versions="$(docker exec "$container" psql -X -tA -v ON_ERROR_STOP=1 -U postgres -d "$db" \
      -c "SELECT extversion || ' ' || default_version FROM pg_extension JOIN pg_available_extensions ON name = extname
          WHERE extname = 'timescaledb'")" || die "could not read the timescaledb version in $db"
    [ -n "$versions" ] || continue
    read -r from to <<<"$versions"
    [ "$from" != "$to" ] || continue
    log "upgrading timescaledb in $db: $from -> $to"
    # Must be the first statement of a new session (and no .psqlrc), or the old library is already loaded.
    docker exec -e PGOPTIONS='-c lock_timeout=60s' "$container" psql -X -q -v ON_ERROR_STOP=1 -U postgres -d "$db" \
      -c 'ALTER EXTENSION timescaledb UPDATE' || die "timescaledb upgrade in $db failed (rolled back, still $from)"
  done
}

# ---------------------------------------------------------------------------------------------- modes
case "${1:-}" in
  --check)   validate "${2:?repo dir}"; exit 0 ;;
  --migrate) wait_db "${3:?container}"; apply_migrations "${2:?repo dir}" "$3"; exit 0 ;;
  --upgrade-extension) wait_db "${2:?container}"; upgrade_extension "$2"; exit 0 ;;
esac

# Default (SSH forced command): full deploy from GitHub main. Reads no input, takes no arguments.
exec 2>&1
exec 9>/var/lock/homedata-deploy.lock
flock -w 300 9 || { log "another deploy is running; giving up"; exit 1; }
log "deploy requested (ssh client: ${SSH_CLIENT%% *})"

for s in postgres_superuser scribe_password grafana_ro_password grafana_admin_password; do
  [ -s "$SECRETS_DIR/$s" ] || die "secret $s missing: run the one-time bootstrap first (docs/bootstrap.md)"
done
docker network inspect homedata >/dev/null 2>&1 || die "docker network 'homedata' missing: run the bootstrap first"
# Without this, Docker would create the folder itself, outside the array-only share settings.
[ -d "$DATA_BASE/timescaledb/data" ] || die "$DATA_BASE/timescaledb/data missing: create the array-only share \"homedata\" first (docs/bootstrap.md)"

tmp="$(mktemp -d)"
on_exit() { local rc=$?; rm -rf "$tmp"; [ "$rc" = 0 ] || log "deploy FAILED (exit $rc)"; }
trap on_exit EXIT
auth=()
[ -s "$TOKEN_FILE" ] && auth=(-H "Authorization: Bearer $(cat "$TOKEN_FILE")")
curl -fsSL --max-time 60 --max-filesize 5242880 "${auth[@]}" \
  "https://api.github.com/repos/${REPO}/tarball/${REF}" -o "$tmp/src.tar.gz"
mkdir "$tmp/src"
tar -xzf "$tmp/src.tar.gz" -C "$tmp/src" --strip-components=1 --no-same-owner --no-same-permissions
src="$tmp/src"

validate "$src"
check_secrets

if ! cmp -s "$src/scripts/tower-deploy.sh" "$0"; then
  log "WARNING: scripts/tower-deploy.sh on main differs from the installed $0. Reinstall it by hand after review."
fi

if [ "${DEPLOY_DRY_RUN:-}" = 1 ]; then log "dry run: main is valid"; exit 0; fi

# Config (data files only; validated above)
prov_before="$( { find "$CONFIG_DIR/grafana" -type f -exec sha256sum {} + 2>/dev/null || true; } | sort | sha256sum)" # empty on the first deploy
install -d -m 755 "$CONFIG_DIR" "$CONFIG_DIR/initdb"
# Written in place: the database has this one file mounted, and replacing it (what "install" does) would leave the
# running container with a stale handle, so it could never load new rules.
[ -f "$CONFIG_DIR/pg_hba.conf" ] || install -m 644 -o root -g root /dev/null "$CONFIG_DIR/pg_hba.conf"
cat "$src/config/pg_hba.conf" > "$CONFIG_DIR/pg_hba.conf"
install -m 755 -o root -g root "$src/initdb/10-roles.sh" "$CONFIG_DIR/initdb/10-roles.sh" # used only on an empty data dir
rm -rf "$CONFIG_DIR/grafana.new"
cp -R "$src/config/grafana" "$CONFIG_DIR/grafana.new"
chown -R root:root "$CONFIG_DIR/grafana.new"; find "$CONFIG_DIR/grafana.new" -type d -exec chmod 755 {} +; find "$CONFIG_DIR/grafana.new" -type f -exec chmod 644 {} +
rm -rf "$CONFIG_DIR/grafana.old"; [ -d "$CONFIG_DIR/grafana" ] && mv "$CONFIG_DIR/grafana" "$CONFIG_DIR/grafana.old"
mv "$CONFIG_DIR/grafana.new" "$CONFIG_DIR/grafana"; rm -rf "$CONFIG_DIR/grafana.old"
prov_after="$(find "$CONFIG_DIR/grafana" -type f -exec sha256sum {} + | sort | sha256sum)"

# Compose
install -d -m 700 "$PROJECT_DIR"
install -m 600 -o root -g root "$src/compose/docker-compose.yml" "$PROJECT_DIR/docker-compose.yml"
install -m 600 -o root -g root "$src/compose/docker-compose.override.yml" "$PROJECT_DIR/docker-compose.override.yml"
[ -f "$PROJECT_DIR/name" ] || echo HomeData > "$PROJECT_DIR/name"

cd "$PROJECT_DIR"
docker compose -p "$PROJECT" pull
docker compose -p "$PROJECT" up -d --remove-orphans
wait_db "$DB_CONTAINER"
docker exec "$DB_CONTAINER" cat /etc/homedata/pg_hba.conf 2>/dev/null | cmp -s - "$src/config/pg_hba.conf" \
  || die "$DB_CONTAINER does not see the new pg_hba.conf: restart that container by hand, then deploy again"
docker exec "$DB_CONTAINER" psql -X -q -U postgres -d homedata -c 'SELECT pg_reload_conf()' >/dev/null
[ "$prov_before" = "$prov_after" ] || { log "grafana provisioning changed: restarting grafana"; docker compose -p "$PROJECT" restart grafana; }

upgrade_extension "$DB_CONTAINER"
apply_migrations "$src" "$DB_CONTAINER"
docker compose -p "$PROJECT" ps
log "deploy done"
