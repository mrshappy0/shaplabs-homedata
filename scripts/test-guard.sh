#!/bin/bash
# CI only: proves tower-deploy.sh --check rejects unsafe changes. Each case edits a copy of the repo
# and must FAIL validation.
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
fail=0

case_must_fail() {
  local name="$1" edit="$2" tmp
  tmp="$(mktemp -d)"
  cp -R "$repo/." "$tmp/"
  (cd "$tmp" && eval "$edit")
  if bash "$repo/scripts/tower-deploy.sh" --check "$tmp" >/dev/null 2>&1; then
    echo "FAIL (accepted) $name"; fail=1
  else
    echo "ok   (rejected) $name"
  fi
  rm -rf "$tmp"
}

case_must_pass() {
  local name="$1" edit="$2" tmp
  tmp="$(mktemp -d)"
  cp -R "$repo/." "$tmp/"
  (cd "$tmp" && eval "$edit")
  if bash "$repo/scripts/tower-deploy.sh" --check "$tmp" >/dev/null 2>&1; then
    echo "ok   (accepted) $name"
  else
    echo "FAIL (rejected) $name"; fail=1
  fi
  rm -rf "$tmp"
}

# Adds a service to the override file (its last top-level key is "services").
digest="sha256:$(printf '%064d' 0)"
# shellcheck disable=SC2317,SC2329 # called from the eval-ed case strings
add_service() { printf '  extra:\n    image: %s\n    security_opt: ["no-new-privileges:true"]\n' "$1" >> compose/docker-compose.override.yml; }

case_must_fail "unknown image"            "sed -i 's#grafana/grafana:#evil/grafana:#' compose/docker-compose.yml"
case_must_fail "privileged container"     "sed -i 's#    restart: unless-stopped#    restart: unless-stopped\n    privileged: true#' compose/docker-compose.yml"
case_must_fail "docker socket mount"      "sed -i 's#      - /etc/localtime#      - /var/run/docker.sock:/var/run/docker.sock\n      - /etc/localtime#; s#      - /mnt/user/appdata/HomeData/grafana/data#      - /var/run/docker.sock:/var/run/docker.sock\n      - /mnt/user/appdata/HomeData/grafana/data#' compose/docker-compose.yml"
case_must_fail "path escape with .."      "sed -i 's#      - /mnt/user/appdata/HomeData/grafana/data#      - /mnt/user/appdata/HomeData/../../../boot:/x\n      - /mnt/user/appdata/HomeData/grafana/data#' compose/docker-compose.yml"
case_must_fail "named volume"             "sed -i 's#      - /mnt/user/appdata/HomeData/grafana/data#      - somevol:/x\n      - /mnt/user/appdata/HomeData/grafana/data#' compose/docker-compose.yml && printf 'volumes:\n  somevol: {}\n' >> compose/docker-compose.yml"
case_must_fail "extra published port"     "sed -i 's#      - \"3300:3000\"#      - \"3300:3000\"\n      - \"8080:3000\"#' compose/docker-compose.yml"
case_must_fail "db on all interfaces"     "sed -i 's#192.168.1.195:5435:5432#5435:5432#' compose/docker-compose.yml"
case_must_fail "SYS_ADMIN capability"     "sed -i 's#cap_add: \[CHOWN#cap_add: [SYS_ADMIN, CHOWN#' compose/docker-compose.yml"
case_must_fail "trust over the network"   "sed -i 's#192.168.1.156/32   scram-sha-256#192.168.1.156/32   trust#' config/pg_hba.conf"
case_must_fail "network login as postgres" "printf 'host homedata postgres samenet scram-sha-256\n' | cat - config/pg_hba.conf > x && mv x config/pg_hba.conf"
case_must_fail "DROP TABLE migration"     "printf 'DROP TABLE ha.states_raw;\n' > migrations/9999_bad.sql"
case_must_fail "DELETE migration"         "printf 'delete from ha.states_raw;\n' > migrations/9999_bad.sql"
case_must_fail "COPY PROGRAM migration"   "printf \"COPY x TO PROGRAM 'id';\n\" > migrations/9999_bad.sql"
case_must_fail "badly named migration"    "printf 'SELECT 1;\n' > migrations/bad.sql"
case_must_fail "script in grafana config" "printf 'echo hi\n' > config/grafana/provisioning/run.sh"
case_must_fail "learner image by tag only"  "add_service ghcr.io/mrshappy0/homedata-learner:0.1.0"
case_must_fail "learner image, other owner" "add_service ghcr.io/someone/homedata-learner@$digest"
case_must_fail "learner image, short digest" "add_service ghcr.io/mrshappy0/homedata-learner@sha256:abc"
case_must_pass "learner image by digest"   "add_service ghcr.io/mrshappy0/homedata-learner:0.1.0@$digest"

exit "$fail"
