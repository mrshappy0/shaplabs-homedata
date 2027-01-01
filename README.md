# shaplabs-homedata

Long-term archive of Home Assistant data on Tower (TimescaleDB), with Grafana to look back over it.
It's the data layer for learning household patterns. The first use is smart hot-water recirculation for the Navien
([docs/plan.md](docs/plan.md)). The Mastra side (nightly workflow, agent tools) lives in `shaplabs-agents`.

```
Home Assistant (VM) --Scribe--> TimescaleDB  <-- Grafana (LAN / Tailscale, :3300)
                                    ^
                                    +-- learner API (Python) <-- Mastra (nightly), over the "homedata" Docker network
```

Private by design: nothing is on Traefik, Cloudflare or DNS.

Storage: the database files live on the array, in share `homedata` (array only, no cache, so parity protects them and a
full cache can't stop writes). Config, secrets and Grafana's own small settings stay in `appdata`.

## Layout
| Path | What | On Tower |
|---|---|---|
| `compose/` | Compose Manager project `HomeData` | `/boot/config/plugins/compose.manager/projects/HomeData/` |
| `config/` | `pg_hba.conf`, Grafana provisioning | `/mnt/user/appdata/HomeData/config/` |
| `initdb/` | Roles and schemas, runs only on an empty database | `/mnt/user/appdata/HomeData/config/initdb/` |
| `migrations/` | `NNNN_name.sql`, applied once each, in order, as the non-superuser `migrator` role | `meta.schema_migrations` |
| `learner/` | Python learner: preheat windows + backtest scorecard, HTTP API ([contract](docs/learner-api.md)) | image `ghcr.io/mrshappy0/homedata-learner`, pinned by digest |
| `scripts/tower-deploy.sh` | The only thing CI can run on Tower (forced command) | `/mnt/user/appdata/HomeData/deploy.sh`, installed by hand |
| `docs/` | [bootstrap](docs/bootstrap.md), [Scribe setup in HA](docs/scribe-ha-setup.md), [plan](docs/plan.md) | |

## Database
| Schema | Owner | Contents |
|---|---|---|
| `ha` | `scribe` | Raw HA states written by Scribe (`states_raw`, `entities`, the `states` view, rollups) |
| `features` | `migrator` | Views built from `ha` (draws, slot usage, ...) by migrations |
| `meta` | `migrator` | `schema_migrations` |
| `learner` | `migrator` | Plans Mastra wrote and their scores (`plans`, `scores`, `daily_scores`); the `learner` role writes them |

Roles: `scribe` (HA writer, only from 192.168.1.156), `migrator` (deploys only, local socket only),
`homedata_read` group (SELECT on `ha` + `features` + `learner`) with `grafana_ro`, `learner` (also writes `learner.*`)
and `mastra_ro` (Mastra's read-only SQL tool) in it. Login roles are created by hand ([docs/one-time](docs/one-time/)),
never by migrations.

## Changing things
- Open a PR. CI runs **Shellcheck**, **Deploy guard** (the same validation Tower runs, plus cases it must reject)
  and **Database bootstrap & migrations** (real TimescaleDB + Grafana on the runner, then the learner's unit tests,
  its image, and its API + backtest against a synthetic household in the real views).
- Learner code merged to `main` publishes a new image (**Learner image** workflow). Tower runs it only after a PR pins
  its digest in `compose/docker-compose.yml`.
- Merging to `main` triggers **Deploy**: the runner joins the tailnet and asks Tower to deploy. Tower fetches `main` itself.
- A TimescaleDB version bump in compose covers both halves: the new image, and the extension inside the existing
  databases (the deploy runs `ALTER EXTENSION timescaledb UPDATE` when they differ). This is one-way: to go back to an
  older image afterwards, the database has to be restored from a backup.
- Migrations are add-only: never edit one that has been applied; add a new one.
  `DROP TABLE`, `TRUNCATE`, `DELETE`, role changes and `COPY` are refused.
- Changing `scripts/tower-deploy.sh` needs a manual reinstall on Tower after review. The deploy logs a warning when they differ.
