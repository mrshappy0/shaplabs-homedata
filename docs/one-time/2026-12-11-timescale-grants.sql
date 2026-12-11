-- One-time fix for the database created on 2026-12-10 (initdb now does this for new installs).
-- Run as the superuser on Tower:
--   docker exec -i homedata-timescaledb psql -X -v ON_ERROR_STOP=1 -U postgres -d homedata < this-file
--
-- Why: the TimescaleDB functions live in schema "public", and initdb had revoked USAGE on it, so Scribe
-- could not call create_hypertable/time_bucket. states_raw was created as a plain table and rollups failed.
BEGIN;
GRANT USAGE ON SCHEMA public TO scribe, homedata_read;
ALTER ROLE scribe SET search_path = ha, public;
ALTER ROLE grafana_ro SET search_path = features, ha, public;
-- Turn the existing table into a hypertable, keeping the rows already recorded.
SELECT create_hypertable('ha.states_raw', 'time', chunk_time_interval => INTERVAL '7 days', migrate_data => true);
COMMIT;
SELECT hypertable_name, num_chunks FROM timescaledb_information.hypertables;
