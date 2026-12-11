#!/bin/sh
# Runs ONCE, on the first start with an empty data directory (Postgres docker-entrypoint-initdb.d).
# CI deploys never change this; later database changes go in migrations/.
# Passwords come from secret files, never from env or this script.
set -eu

scribe_pw=$(cat /run/secrets/scribe_password)
grafana_pw=$(cat /run/secrets/grafana_ro_password)

psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v scribe_pw="$scribe_pw" -v grafana_pw="$grafana_pw" <<'SQL'
CREATE EXTENSION IF NOT EXISTS timescaledb;

-- Nobody but the owners gets anything by default.
REVOKE ALL ON DATABASE homedata FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
-- TimescaleDB's functions (create_hypertable, time_bucket, add_compression_policy, ...) live in
-- "public". Roles below get USAGE (call them) but never CREATE there.

-- Readers group: Grafana now, the Mastra agent later. SELECT only.
CREATE ROLE homedata_read NOLOGIN;
GRANT CONNECT ON DATABASE homedata TO homedata_read;
GRANT USAGE ON SCHEMA public TO homedata_read;

-- Scribe (Home Assistant) owns the "ha" schema and creates its own tables, hypertables and policies there.
CREATE ROLE scribe LOGIN PASSWORD :'scribe_pw' CONNECTION LIMIT 10;
GRANT CONNECT ON DATABASE homedata TO scribe;
GRANT USAGE ON SCHEMA public TO scribe;
CREATE SCHEMA ha AUTHORIZATION scribe;
ALTER ROLE scribe SET search_path = ha, public;
GRANT USAGE ON SCHEMA ha TO homedata_read;
ALTER DEFAULT PRIVILEGES FOR ROLE scribe IN SCHEMA ha GRANT SELECT ON TABLES TO homedata_read;

-- Migrator: applies migrations/ during CI deploys. NOT a superuser, so a migration cannot run
-- shell commands (COPY ... PROGRAM) or touch roles. It owns the "features" and "meta" schemas
-- and can only read "ha".
CREATE ROLE migrator LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB;
GRANT CONNECT ON DATABASE homedata TO migrator;
GRANT homedata_read TO migrator;
CREATE SCHEMA meta AUTHORIZATION migrator;
CREATE SCHEMA features AUTHORIZATION migrator;
GRANT USAGE ON SCHEMA features TO homedata_read;
ALTER DEFAULT PRIVILEGES FOR ROLE migrator IN SCHEMA features GRANT SELECT ON TABLES TO homedata_read;
CREATE TABLE meta.schema_migrations (
  version    text PRIMARY KEY,
  sha256     text NOT NULL,
  applied_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE meta.schema_migrations OWNER TO migrator;

CREATE ROLE grafana_ro LOGIN PASSWORD :'grafana_pw' CONNECTION LIMIT 10 IN ROLE homedata_read;
ALTER ROLE grafana_ro SET default_transaction_read_only = on;
ALTER ROLE grafana_ro SET statement_timeout = '60s';
ALTER ROLE grafana_ro SET search_path = features, ha, public;
SQL
