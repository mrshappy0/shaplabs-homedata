-- 0004: the same hot-water views, without re-reading the whole archive for every water use.
--
-- flow_events (0002) looked up overlapping recirculation runs with a subquery per flow event, and each lookup
-- recomputed navien_states over all Navien history. Time grew with the square of the archive: the learner's nightly
-- calls went from 8 s to 37 s in 11 days, and Mastra gives up at 60 s.
--
-- Columns, types and results are unchanged, so everything built on these views keeps working.

-- PARTITION BY entity_id (unique in ha.entities, so the same groups as metadata_id) lets Postgres push a
-- "WHERE entity_id = ..." below the window function and read only that entity's rows.
CREATE OR REPLACE VIEW features.navien_states AS
SELECT
  e.entity_id,
  s.time,
  s.state,
  s.value,
  lead(s.time) OVER (PARTITION BY e.entity_id ORDER BY s.time) AS next_time
FROM ha.states_raw s
JOIN ha.entities e ON e.id = s.metadata_id
WHERE e.entity_id IN (
  'sensor.navien_water_flow',
  'binary_sensor.navien_recirculation_running',
  'binary_sensor.navien_boiler_active',
  'sensor.navien_gas_total',
  'sensor.navien_inlet_temp',
  'sensor.navien_outlet_temp',
  'button.navien_hot_button'
);

-- A flow event is recirculation if a run overlaps it (with 10 s of slack): some run started before the event ended
-- and ended after the event started. That is true exactly when the latest end among the runs that started before the
-- event ended is late enough, so one sorted pass over events and runs together answers it for every event.
CREATE OR REPLACE VIEW features.flow_events AS
WITH f AS (
  SELECT time, next_time, value AS gpm,
         sum(CASE WHEN value >= 0.5 THEN 0 ELSE 1 END) OVER (ORDER BY time) AS grp
  FROM features.navien_states
  WHERE entity_id = 'sensor.navien_water_flow' AND value IS NOT NULL
), seg AS (
  SELECT min(time) AS start_time,
         max(next_time) AS end_time,
         sum(gpm * extract(epoch FROM next_time - time) / 60.0) AS gallons,
         max(gpm) AS peak_gpm
  FROM f
  WHERE gpm >= 0.5 AND next_time IS NOT NULL
  GROUP BY grp
), timeline AS (
  SELECT end_time AS at, 0 AS is_run, start_time, end_time, gallons, peak_gpm, NULL::timestamptz AS run_end
  FROM seg
  UNION ALL
  SELECT start_time, 1, NULL, NULL, NULL, NULL, coalesce(end_time, now())
  FROM features.recirc_runs
), marked AS (
  SELECT is_run, start_time, end_time, gallons, peak_gpm,
         -- At the same instant events sort before runs, so only runs that started strictly earlier count.
         max(run_end) OVER (ORDER BY at, is_run ROWS UNBOUNDED PRECEDING) AS last_run_end
  FROM timeline
)
SELECT
  start_time,
  end_time,
  extract(epoch FROM end_time - start_time) AS seconds,
  round(gallons::numeric, 2)                AS gallons,
  round(peak_gpm::numeric, 2)               AS peak_gpm,
  CASE WHEN last_run_end > start_time - interval '10 seconds'
       THEN 'recirculation' ELSE 'draw' END AS kind
FROM marked
WHERE is_run = 0;
