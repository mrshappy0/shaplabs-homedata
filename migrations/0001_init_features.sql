-- 0001: placeholder that proves the migration pipeline works end to end.
-- The real feature views (draws, slot_usage, daily_context) come in later migrations,
-- once Scribe has created its tables in the "ha" schema.
-- Migrations run as the "migrator" role, in one transaction, in filename order, once each.
-- Allowed: CREATE/ALTER/CREATE OR REPLACE in "features"/"meta", DROP VIEW / DROP MATERIALIZED VIEW / DROP FUNCTION.
-- Refused by the deploy script: DROP TABLE/SCHEMA/DATABASE, TRUNCATE, DELETE, ALTER ROLE, GRANT ... TO PUBLIC.

CREATE OR REPLACE VIEW features.about AS
SELECT
  'homedata'::text           AS database,
  current_setting('TimeZone') AS timezone,
  (SELECT extversion FROM pg_extension WHERE extname = 'timescaledb') AS timescaledb_version;
