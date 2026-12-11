# Scribe in Home Assistant (writer for the HomeData archive)

Scribe: https://github.com/jonathan-gtd/scribe (MIT, v4.6.2 released 2026-12-08, active).
The `jonathan-gatard/scribe` link in the forum post points to the same repo. Install from `jonathan-gtd`.

## Install
1. HA → Marketplace (HACS) → custom repository `jonathan-gtd/scribe`, category Integration → install **v4.6.2**
   (not the `4.6.3rc1` pre-release) → restart HA.
2. Settings → Devices & services → Add integration → **Scribe**. Connection URL:
   `postgresql://scribe:<scribe_password>@192.168.1.195:5435/homedata`
   (paste the password from `/mnt/user/appdata/HomeData/secrets/scribe_password`; HA stores it in its own config entry).
3. Configure → **Advanced (TimescaleDB & SSL)** and the filter options:

| Option | Value | Why |
|---|---|---|
| `db_schema` | `ha` | The schema that init created, owned by the `scribe` role |
| `record_states` | on | |
| `record_events` | off | Not needed yet. Hot Button presses are already states (the button's state is its last-press time) |
| `include_entity_globs` | `sensor.navien_*`, `binary_sensor.navien_*`, `button.navien_*`, `water_heater.navien`, `person.*` | Allowlist. Add motion sensors when they arrive |
| `exclude_attributes` | `entity_picture` | Avoids storing image URLs/tokens from `person.*` |
| `chunk_time_interval` | `7 days` | default |
| `compress_after` | `7 days` | default. Old data gets compressed |
| `retention_states` | *(empty)* | Keep forever. That's the whole point |
| `enable_rollups` | on | Hourly/daily views (`states_hourly`, `states_daily`) for Grafana |
| `buffer_on_failure` | on | default. Keeps writes queued in memory if Tower restarts |

## Check it works
```sql
-- docker exec -it homedata-timescaledb psql -U postgres homedata
SELECT client_addr, usename FROM pg_stat_activity WHERE usename = 'scribe';  -- expect 192.168.1.156
SELECT entity_id, count(*), max(time) FROM ha.states GROUP BY 1 ORDER BY 1;
```
