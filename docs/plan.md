# Spike v2: long-term home data + learning components (Navien recirculation is the first use)

Date: 2026-12-10. Status: research only, nothing built or changed.
v1 (short-memory slot learner) was rejected. The new goal is to keep data for years, learn seasonal patterns, be able to look back,
and build from general-purpose parts instead of a Navien-only solution.

## Where things stand today
- HA runs as a VM on Tower (HA OS, `core-2026.12.1`), with SQLite as the recorder database (182 MB).
  Full history goes back only to 2026-11-28 (≈10–12 days), and older history is purged.
- HA already keeps **hourly long-term statistics forever** for sensors with a `state_class`.
  That covers `sensor.navien_water_flow` (mean/min/max per hour) and `sensor.navien_gas_total`.
  The binary sensors (`recirculation_running`, `boiler_active`) and `person.*` get no statistics, so their history is lost after ~10 days.
- Tower has no time-series database yet. The containers include `mariadb`, `ollama` (a local LLM), Postgres containers for Immich and Terraform,
  and `mastra` (its schedules run on Mastra's built-in scheduler; Inngest was removed 2026-12-10).
- **The most urgent step doesn't depend on the learning design:** start keeping the raw data now. Every week without it is
  data you can't get back.

## Design in layers (each layer is a separate, replaceable part)
```
 HA (events)  ──►  1. Long-term store  ──►  2. Feature views  ──►  3. Models  ──►  4. Orchestration  ──►  HA (acts)
                   TimescaleDB on Tower     SQL continuous        Python          Mastra scheduler       calendar/schedule
                   (years, compressed)      aggregates            learner         + Discord + agent      + automations
                          │
                          └──►  Grafana: look back over months and years
```

### 1. Long-term store (keep everything, for years)
| Option | How HA writes to it | Notes |
|---|---|---|
| **TimescaleDB** (Postgres 17 + Timescale) container on Tower ✅ | [Scribe](https://community.home-assistant.io/t/scribe-long-term-history-for-home-assistant-timescaledb/956002) custom integration (runs alongside the recorder; states + events) | Plain SQL, so it's easy for both the Python learner and an agent tool. Compression plus continuous aggregates. Grafana-ready. Risk: Scribe is new and [LTSS](https://github.com/freol35241/ltss), the older one, went stale. Fallback below. |
| VictoriaMetrics | HA's **core** InfluxDB integration (best long-term support) | Very compact, but a metrics model with no SQL. Fine for Grafana, awkward for extracting events for ML |
| Mastra writes it itself | Mastra subscribes to HA's websocket and inserts into Timescale | No custom HA component, but more code of our own and a second always-on listener |
| Raise the recorder `purge_keep_days` | built in | A stopgap only: SQLite isn't meant for years of data, and the VM disk is 31 GB |

Recommendation: TimescaleDB + Scribe, writing only an allowlist (Navien, `person.*`, and motion later), in a dedicated database and role.
If Scribe gets abandoned, swap in the "Mastra writes it itself" option. The tables stay the same.

### 2. Feature views (SQL, no ML yet)
Timescale continuous aggregates turn raw states into reusable tables:
- `draws`: real hot-water uses (flow ≥ 0.5 gpm, burner on, ≥ 20 s, recirculation and button runs masked; see the gotcha below).
- `slot_usage`: per 15 minutes, the draw count, liters and first-draw time.
- `daily_context`: weekday, holiday, who was home, **inlet water temperature** (a free seasonal signal: colder water in winter
  changes behavior and burner time), and recirculation gas per day.

You can query these yourself or chart them in Grafana, and every model reads the same tables.

### 3. Learning components (general-purpose, not recirculation-specific)
| Part | What it does here | Why this one |
|---|---|---|
| [statsforecast](https://nixtlaverse.nixtla.io/statsforecast/) `TSB` | Baseline: chance of a draw per 15-min slot. Hot-water use is "intermittent demand" (mostly zeros), which TSB is built for | Classic, fast, interpretable; the probability estimate is the output itself |
| [skforecast](https://skforecast.org) or [mlforecast](https://nixtlaverse.nixtla.io/mlforecast/) + LightGBM | Seasonal model: slot, weekday, month, holiday, presence, inlet temperature → P(draw) | LightGBM is the usual winner for single-home forecasting. [EMHASS](https://emhass.readthedocs.io/en/latest/mlforecaster.html) uses skforecast on HA history the same way |
| [River](https://github.com/online-ml/river) | Online model that updates on every event, with drift detection (ADWIN) to notice "the routine changed" (school year, a new job, summer) | Built for data that keeps arriving and keeps changing |
| [Chronos-Bolt Tiny/Mini](https://huggingface.co/autogluon/chronos-bolt-tiny) | Experiment: zero-shot forecast from a pretrained time-series model, CPU only (9–21M params, Apache-2.0) | A cheap comparison point against the trained models |
| [hass-occupancy](https://github.com/MartvanMale/hass-occupancy) | Predicts who is home for the next 48 h, by hour | Reusable presence forecast. Becomes an input feature |
| [Area Occupancy Detection](https://github.com/Hankanman/Area-Occupancy-Detection) | Bayesian per-room occupancy probability, learned from history | When motion sensors arrive. Better than raw motion as a signal |
| Backtesting (built into skforecast/statsforecast) | Replays history as if live: hits, misses, wasted runs | The same scorecard for every model, so "shadow mode" becomes a backtest you can rerun on years of data |

Where it runs (updated): a small **Python learner container** on Tower, with CPU-only models: statsforecast TSB, LightGBM,
River, and Chronos-Bolt Tiny/Mini (9–21M params). It's capped with `mem_limit`, runs nightly for minutes, and sits idle otherwise. Tower has 62 GB RAM.
**The LLM work goes to OpenAI or Anthropic through Mastra:** the weekly review, the agent's read-only SQL questions, and suggested
schedule tweaks you approve in Discord. Nothing here needs a self-hosted LLM.

## Deployment on Tower
See the [README](../README.md) and [bootstrap](bootstrap.md). Decided 2026-12-10: its own public repo with CI/CD like shaplabs-agents,
Grafana private (LAN/Tailscale :3300, not on Traefik/Cloudflare), compose project `HomeData`.

## Gotcha found in the data
A recirculation run reads about 3.5 gpm on `sensor.navien_water_flow` and fires the burner, so it looks just like a draw.
The `draws` view must mask flow while `binary_sensor.navien_recirculation_running` is on and for ~60 s after a Hot Button press.
To confirm, press the Hot Button once with every tap off.

## Suggested order
1. **Now:** a TimescaleDB container on Tower + Scribe (allowlist) + Grafana. Starts the archive. (Small, and independent of everything else.)
2. Feature views + a Grafana board. Watch for 2–4 weeks; no control yet.
3. Python learner with a TSB baseline + backtest scorecard; Mastra nightly workflow + Discord report (shadow).
4. Add LightGBM / River / Chronos as competing models on the same scorecard; go live with whichever wins.
5. Motion sensors → Area Occupancy → new features.

## Decisions for you
1. ~~Storage~~: TimescaleDB + Scribe (chosen).
2. ~~Python learner container?~~ Yes, a small CPU model is fine (answered 2026-12-10).
3. Which entities to archive beyond the Navien and `person.*`? (Archiving more now is cheap and allows more later.)

## Security notes
- New Postgres: LAN/Docker network only, not on Tailscale Funnel or Cloudflare. Separate roles: Scribe write-only, the agent read-only.
- HA token for Mastra: a dedicated non-admin HA user. Keep secrets in Tower's root-only `secrets.env`, like the existing ones.
- Pin image versions (Timescale, Grafana) and check the Scribe repo's real owner before installing. Forum and wiki links disagree (`jonathan-gtd` vs `jonathan-gatard`).
