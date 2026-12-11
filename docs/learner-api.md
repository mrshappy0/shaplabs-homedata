# Learner API (contract v1)

The learner (`learner/`, container `homedata-learner`) learns when hot water is used and proposes preheat windows.
Mastra (`shaplabs-agents`) calls it nightly, writes the windows to a Home Assistant calendar, and later asks it to
score how a day went. This file is the contract; Mastra's client is `src/integrations/homedata/learner.ts`.

Hard rule: windows come only from learned usage. Presence (`person.*`) is never a trigger. It is only an input, and the
"skip if nobody is home" rule is only measured in scores (`presence_guard`), never applied.

## Basics
- Base URL `http://homedata-learner:8080`, on the `homedata` Docker network only (no published port).
  The Mastra container has to join that network (external network `homedata` in its compose file).
- Auth: none by default, because nothing outside the internal network can reach it. If the token file
  `/run/secrets/learner_api_token` is mounted (env `LEARNER_API_TOKEN_FILE`), every route except `/health` needs
  `Authorization: Bearer <token>`. Mastra sends that header whenever `LEARNER_TOKEN` is set, so turning it on later
  needs no code change.
- JSON in and out. Times are ISO 8601 **with offset**, in local time (`America/Denver`). `date` is a local date `YYYY-MM-DD`.
- `use_case` is a short id. The only one now is `recirc`. Anything else returns `404 {"error":"unknown_use_case"}`.
- Errors are always `{"error": "<code>", ...}`, with codes: `bad_request` (400, has `detail`), `unauthorized` (401),
  `not_found` (404), `not_ready` (404), `no_plan` (404), `unknown_use_case` (404), `method_not_allowed` (405),
  `day_not_finished` (409), `body_too_large` (413, over 64 KB), `internal` (500), `db_unavailable` (503, health only).
- Stateless apart from the database: the model is recomputed from the archive on every call (it takes milliseconds).

## Endpoints

### `GET /health`
```json
{ "ok": true, "version": "0.1.0", "data_through": "2026-12-26T21:14:03-07:00",
  "models": ["last-week", "tsb"], "default_model": "tsb", "params": { "threshold": 0.35, "...": "..." } }
```
`503 {"ok": false, "error": "db_unavailable"}` when the database can't be reached. `data_through` is the newest
state in the archive (if it is hours old, Scribe has stopped writing).

### `GET /v1/use-cases/{use_case}/windows?date=YYYY-MM-DD[&model=tsb]`
Windows for one local day. `date` defaults to tomorrow. It only learns from **complete** days before `date`,
so calling it the evening before is fine.
```json
{ "use_case": "recirc", "date": "2026-12-27", "timezone": "America/Denver",
  "model": { "id": "tsb", "version": "0.1.0", "trained_through": "2026-12-27T00:00:00-07:00", "history_days": 15 },
  "params": { "threshold": 0.35, "lead_minutes": 5, "merge_gap_slots": 1, "max_window_minutes": 90,
              "warm_minutes": 20, "tail_minutes": 5, "min_draw_seconds": 10.0, "min_history_days": 7 },
  "windows": [ { "start": "2026-12-27T06:25:00-07:00", "end": "2026-12-27T07:15:00-07:00", "probability": 0.81 } ],
  "slot_minutes": 15,
  "slot_probabilities": [0.0, 0.0, "... 96 values, local slots from midnight ..."] }
```
- A window means: keep the pipes hot from `start` to `end` (press the Hot Button at `start`, and again every
  ~15 min until `end` if the window is longer than that). `start` already includes a 5-minute lead.
- `probability` is the chance of at least one use that would find cold pipes inside the window.
- Windows don't overlap and are at most 90 min (+ lead) long. Mastra may still merge, clamp or cap them.
- `404 {"error":"not_ready","history_days":5,"needed":7}`: not enough history yet. Post nothing and try again tomorrow.
- Read-only: this does not store anything.

### `PUT /v1/use-cases/{use_case}/plans/{date}`
The windows Mastra actually wrote to the calendar, after its own rules. Idempotent: replaces that day's plan.
```json
{ "mode": "shadow", "model": { "id": "tsb", "version": "0.1.0" },
  "windows": [ { "start": "2026-12-27T06:25:00-07:00", "end": "2026-12-27T07:15:00-07:00", "probability": 0.81 } ] }
```
Rules: `mode` is `shadow` or `live`. `model` is an object (at most 2 KB, stored as given). Up to 96 windows, each
`start < end`, at most 6 h long, with an offset, touching that local day. `probability` is optional, from 0 to 1.
An empty `windows` list is fine (a day with nothing planned still gets scored).
Returns the stored plan (normalized to local offsets) plus `received_at`. `GET` on the same path reads it back.

### `POST /v1/use-cases/{use_case}/scores/{date}` (empty body)
Scores a finished day against its stored plan, stores the score (replacing an earlier one) and returns it:
```json
{ "date": "2026-12-27", "use_case": "recirc", "mode": "shadow", "model": { "id": "tsb", "version": "0.1.0" },
  "windows": 4, "window_minutes": 185.0,
  "draws": 6, "all_draws": 11, "hits": 4, "misses": 2, "wasted_windows": 1,
  "hit_rate": 0.667, "waste_rate": 0.25,
  "recirc_minutes": 2.5, "burner_minutes": 96.5, "gas_ccf": 0.84,
  "presence_guard": { "windows_skipped": 1, "wasted_avoided": 1, "hits_lost": 0 },
  "scored_at": "2026-12-28T03:00:04-07:00" }
```
`404 no_plan` if no plan was PUT for that day (treat it as "nothing to score"). `409 day_not_finished` before local midnight.

### `GET /v1/use-cases/{use_case}/scores?from=YYYY-MM-DD&to=YYYY-MM-DD`
`{ "use_case": "recirc", "scores": [ ...stored score objects, oldest first... ] }`, at most 366 days. For the weekly report.

### `GET /v1/use-cases/{use_case}/backtest?from=&to=[&model=tsb][&days=1]`
Replays each recorded day in the range as if it had been predicted the night before (only earlier data), and scores
it with the same scorecard. It stores nothing. It's how models are compared (`model=last-week` is the "same as last
week" baseline that a real model has to beat). Returns `totals` (same fields as a score, summed, plus `days`),
`skipped_days` (`not_ready`, `no_data`, `not_finished`) and, with `days=1`, one score per day.

## Scorecard definitions
Same code for live days, shadow days and backtests (`learner/src/homedata_learner/scoring.py`):
- **draw**: a real use from `features.draws` (recirculation masked), at least 10 s long.
- **cold-start draw** (`draws`): a draw that began at least 20 min after the previous one ended, when the pipes had
  cooled. Only these need a preheat, so they are what is counted and learned. `all_draws` counts every draw.
- **hit**: a cold-start draw that began inside a window or up to 5 min after it ended. **miss**: any other cold-start draw.
- **wasted window**: a window in which no draw at all began (heated for nobody).
- `recirc_minutes`, `burner_minutes`, `gas_ccf`: what actually happened that day (`features.daily_hot_water`).
- `presence_guard`: what an "only if someone is home at the window's start" rule *would* have changed. It is not
  applied. `null` when there is no presence data.

## The model (v1)
`tsb`: the TSB intermittent-demand estimator's occurrence probability, per 15-minute local slot. It blends a
same-weekday series with a weekday/weekend series (so it works after a week and gets weekday-specific as history
grows), plus a little neighbour-slot smoothing. Slots at or above the 0.35 threshold become windows: adjacent ones
are merged, each window opens 5 min early, and long ones are split. More models (LightGBM, River, Chronos-Bolt) plug
into `learner/src/homedata_learner/models/` and are compared with `/backtest?model=`.

## Database
- Role `learner` (login, in `homedata_read`): reads `ha`/`features`, writes only `learner.plans` and `learner.scores`.
- Role `mastra_ro` (login, in `homedata_read`, read-only, 10 s statement timeout): for Mastra's SQL tool.
  It connects as `postgres://mastra_ro:<password>@homedata-timescaledb:5432/homedata` from the `homedata` network.
- `learner.daily_scores`: a flat view of the scores, readable by Grafana and `mastra_ro`.

## Deploying it (two PRs)
1. **One-time, on Tower, before PR 1 merges**: secrets and roles from
   [`docs/one-time/2026-12-12-learner-and-mastra-roles.sql`](one-time/2026-12-12-learner-and-mastra-roles.sql)
   (the commands are at the top of that file), and reinstall `scripts/tower-deploy.sh` as
   `/mnt/user/appdata/HomeData/deploy.sh` (it has a new image rule and a missing-secret check).
2. **PR 1** (code, CI, migration 0003, `pg_hba.conf` lines): merging it deploys the migration and publishes
   the image (`.github/workflows/learner-image.yml`; the run summary shows the digest).
   The GHCR package must be public, so Tower can pull it without credentials.
3. **PR 2**: the `learner` service in `compose/docker-compose.yml`, pinned by digest:
```yaml
  learner:
    image: ghcr.io/mrshappy0/homedata-learner@sha256:<digest from the workflow summary>
    container_name: homedata-learner
    restart: unless-stopped
    user: "10001:10001"
    depends_on:
      - timescaledb
    networks:
      - homedata
    environment:
      - TZ=America/Denver
      - PGHOST=homedata-timescaledb
      - PGDATABASE=homedata
      - PGUSER=learner
      - LEARNER_PASSWORD_FILE=/run/secrets/learner_password
    volumes:
      - /mnt/user/appdata/HomeData/secrets/learner_password:/run/secrets/learner_password:ro
    read_only: true
    tmpfs:
      - /tmp
    mem_limit: 512m
    pids_limit: 64
    security_opt:
      - no-new-privileges:true
    cap_drop: [ALL]
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=5)"]
      interval: 1m
      timeout: 10s
      retries: 3
```
Later image updates follow the same pattern: merge the code, then a small PR that bumps the digest.
