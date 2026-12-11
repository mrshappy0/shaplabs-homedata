-- One-time, by hand, as the superuser on Tower, BEFORE merging the PR that adds migrations/0003_learner_tables.sql.
-- Roles can't come from migrations on purpose (the deploy guard refuses CREATE/ALTER ROLE).
--
-- Creates:
--   learner    the learner API (homedata-learner): reads ha/features, writes only learner.plans/learner.scores
--   mastra_ro  Mastra's read-only SQL tool (shaplabs-agents): reads ha/features/learner, nothing else
--   schema learner, owned by migrator (migration 0003 creates the tables in it)
--
-- Passwords are generated on Tower and never printed (alphanumeric, so safe inside the psql variable):
--   cd /mnt/user/appdata/HomeData/secrets
--   for f in learner_password mastra_ro_password; do
--     [ -s "$f" ] || head -c 32 /dev/urandom | base64 | tr -d '/+=' | head -c 40 > "$f"
--   done
--   chown 10001:0 learner_password && chmod 0400 learner_password     # read by the learner container (uid 10001)
--   chown root:root mastra_ro_password && chmod 0400 mastra_ro_password
-- Then, with this file at /tmp/roles.sql:
--   { printf '\\set learner_pw %s\n\\set mastra_pw %s\n' "$(cat learner_password)" "$(cat mastra_ro_password)"; \
--     cat /tmp/roles.sql; } | docker exec -i homedata-timescaledb psql -X -v ON_ERROR_STOP=1 -U postgres -d homedata
-- The passwords travel through the pipe only (not in a command line or the log).
-- Mastra's connection string (HOMEDATA_PG_URL in shaplabs-agents' secrets) uses mastra_ro_password.

BEGIN;

CREATE ROLE learner LOGIN PASSWORD :'learner_pw' CONNECTION LIMIT 5 IN ROLE homedata_read;
ALTER ROLE learner SET statement_timeout = '120s';
ALTER ROLE learner SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE learner SET search_path = learner, features, ha, public;

CREATE ROLE mastra_ro LOGIN PASSWORD :'mastra_pw' CONNECTION LIMIT 4 IN ROLE homedata_read;
ALTER ROLE mastra_ro SET default_transaction_read_only = on;
ALTER ROLE mastra_ro SET statement_timeout = '10s';
ALTER ROLE mastra_ro SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE mastra_ro SET search_path = features, learner, ha, public;

CREATE SCHEMA learner AUTHORIZATION migrator;
GRANT USAGE ON SCHEMA learner TO learner, homedata_read;

COMMIT;

SELECT rolname, rolcanlogin, rolconnlimit FROM pg_roles WHERE rolname IN ('learner', 'mastra_ro');
