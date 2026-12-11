-- 0002: hot-water views for the Navien (dashboard now, learner later).
--
-- Built on ha.states_raw + ha.entities (Scribe's tables), not on Scribe's "states" view, so a Scribe
-- upgrade that rebuilds its own views can't drop these.
--
-- Facts from the Hot Button test on 2026-12-11 (all taps off): a recirculation run shows ~3.6 gpm on
-- sensor.navien_water_flow for ~30 s with the burner on, exactly like a tap. So any flow that overlaps
-- binary_sensor.navien_recirculation_running (with 10 s of slack) counts as recirculation, not use.

-- One row per state change of a numeric/binary Navien entity, with how long it lasted.
CREATE OR REPLACE VIEW features.navien_states AS
SELECT
  e.entity_id,
  s.time,
  s.state,
  s.value,
  lead(s.time) OVER (PARTITION BY s.metadata_id ORDER BY s.time) AS next_time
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

-- Recirculation runs: each "on" period of recirculation_running.
CREATE OR REPLACE VIEW features.recirc_runs AS
SELECT
  time                                   AS start_time,
  next_time                              AS end_time,
  extract(epoch FROM next_time - time)   AS seconds
FROM features.navien_states
WHERE entity_id = 'binary_sensor.navien_recirculation_running'
  AND state = 'on';

-- Flow events: continuous periods with flow >= 0.5 gpm, labelled draw (real use) or recirculation.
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
)
SELECT
  seg.start_time,
  seg.end_time,
  extract(epoch FROM seg.end_time - seg.start_time) AS seconds,
  round(seg.gallons::numeric, 2)                    AS gallons,
  round(seg.peak_gpm::numeric, 2)                   AS peak_gpm,
  CASE WHEN EXISTS (
         SELECT 1 FROM features.recirc_runs r
         WHERE r.start_time < seg.end_time
           AND coalesce(r.end_time, now()) > seg.start_time - interval '10 seconds')
       THEN 'recirculation' ELSE 'draw' END         AS kind
FROM seg;

-- Real hot-water uses only.
CREATE OR REPLACE VIEW features.draws AS
SELECT start_time, end_time, seconds, gallons, peak_gpm
FROM features.flow_events
WHERE kind = 'draw';

-- Uses per local 15-minute slot (America/Denver), the shape the learner and the heatmap use.
CREATE OR REPLACE VIEW features.slot_usage AS
SELECT
  time_bucket('15 minutes', start_time, 'America/Denver')          AS slot,
  extract(isodow FROM start_time AT TIME ZONE 'America/Denver')::int AS weekday,
  ((start_time AT TIME ZONE 'America/Denver')::time)                AS local_time,
  count(*)                                                          AS draws,
  round(sum(gallons), 2)                                            AS gallons
FROM features.draws
GROUP BY 1, 2, 3;

-- Daily summary (local days): use, recirculation and gas.
CREATE OR REPLACE VIEW features.daily_hot_water AS
WITH d AS (
  SELECT (start_time AT TIME ZONE 'America/Denver')::date AS day, count(*) AS draws,
         sum(gallons) AS gallons, sum(seconds) AS draw_seconds
  FROM features.draws GROUP BY 1
), r AS (
  SELECT (start_time AT TIME ZONE 'America/Denver')::date AS day, count(*) AS recirc_runs,
         sum(seconds) AS recirc_seconds
  FROM features.recirc_runs GROUP BY 1
), b AS (
  SELECT (time AT TIME ZONE 'America/Denver')::date AS day,
         sum(extract(epoch FROM next_time - time)) AS burner_seconds
  FROM features.navien_states
  WHERE entity_id = 'binary_sensor.navien_boiler_active' AND state = 'on' AND next_time IS NOT NULL
  GROUP BY 1
), g AS (
  SELECT (time AT TIME ZONE 'America/Denver')::date AS day, max(value) - min(value) AS gas_ccf
  FROM features.navien_states
  WHERE entity_id = 'sensor.navien_gas_total' AND value IS NOT NULL
  GROUP BY 1
)
SELECT
  coalesce(d.day, r.day, b.day, g.day)          AS day,
  coalesce(d.draws, 0)                           AS draws,
  round(coalesce(d.gallons, 0)::numeric, 2)      AS gallons,
  coalesce(r.recirc_runs, 0)                     AS recirc_runs,
  coalesce(r.recirc_seconds, 0)                  AS recirc_seconds,
  coalesce(b.burner_seconds, 0)                  AS burner_seconds,
  round(coalesce(g.gas_ccf, 0)::numeric, 4)      AS gas_ccf
FROM d
FULL JOIN r USING (day)
FULL JOIN b USING (day)
FULL JOIN g USING (day);
