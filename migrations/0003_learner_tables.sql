-- 0003: where the learner keeps what Mastra planned for each day and how that day scored.
--
-- Needs schema "learner" and the "learner" login role first. Neither can be made by a migration (migrator may not
-- create schemas or roles), so they come from docs/one-time/2026-12-12-learner-and-mastra-roles.sql, run by hand on
-- Tower BEFORE this migration is merged. Without it this migration fails and the deploy stops (rolled back).

CREATE TABLE IF NOT EXISTS learner.plans (
  use_case    text        NOT NULL,
  day         date        NOT NULL,             -- local day (America/Denver)
  mode        text        NOT NULL CHECK (mode IN ('shadow', 'live')),
  plan        jsonb       NOT NULL,             -- the windows Mastra actually wrote to the HA calendar
  received_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (use_case, day)
);

CREATE TABLE IF NOT EXISTS learner.scores (
  use_case  text        NOT NULL,
  day       date        NOT NULL,
  mode      text,
  score     jsonb       NOT NULL,               -- the scorecard (docs/learner-api.md)
  scored_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (use_case, day)
);

-- Flat view for Grafana and the weekly report.
CREATE OR REPLACE VIEW learner.daily_scores AS
SELECT
  use_case,
  day,
  mode,
  score->'model'->>'id'                 AS model,
  (score->>'windows')::int              AS windows,
  (score->>'window_minutes')::numeric   AS window_minutes,
  (score->>'draws')::int                AS draws,
  (score->>'hits')::int                 AS hits,
  (score->>'misses')::int               AS misses,
  (score->>'wasted_windows')::int       AS wasted_windows,
  (score->>'hit_rate')::numeric         AS hit_rate,
  (score->>'waste_rate')::numeric       AS waste_rate,
  (score->>'recirc_minutes')::numeric   AS recirc_minutes,
  (score->>'burner_minutes')::numeric   AS burner_minutes
FROM learner.scores;

GRANT SELECT, INSERT, UPDATE ON learner.plans, learner.scores TO learner;
GRANT SELECT ON learner.plans, learner.scores, learner.daily_scores TO homedata_read;
