# One-time bootstrap on Tower

CI deploys only update an existing install. These steps are done once, by hand, as root on Tower.
They create the secrets, folders and network, install the deploy script, and allow the CI key to run only that script.

```sh
# 0. Check the uids the images run as (expected: postgres = 70 on the Alpine image, grafana = 472)
docker run --rm --entrypoint id timescale/timescaledb:2.32.2-pg17 postgres
docker run --rm --entrypoint id grafana/grafana:13.3.3

# 1. Network + folders
docker network create homedata
# The database lives on the array: first create share "homedata" in the Unraid UI
# (Primary storage: Array, Secondary: none, SMB export: No), then:
mkdir -p /mnt/user/homedata/timescaledb/data
mkdir -p /mnt/user/appdata/HomeData/{config,secrets,grafana/data}
chmod 0700 /mnt/user/appdata/HomeData/secrets
chown -R 472:0 /mnt/user/appdata/HomeData/grafana/data

# 2. Secrets: random, generated on Tower, never printed
cd /mnt/user/appdata/HomeData/secrets
for f in postgres_superuser scribe_password grafana_ro_password grafana_admin_password; do
  head -c 32 /dev/urandom | base64 | tr -d '/+=' | head -c 40 > "$f"
done
chown 70:0 postgres_superuser scribe_password grafana_ro_password && chmod 0440 postgres_superuser scribe_password grafana_ro_password
chown 472:0 grafana_admin_password && chmod 0400 grafana_admin_password
#    grafana_ro_password is group-readable (gid 0) because Grafana runs as 472:0 and also needs it.

# 3. Deploy script (copy of scripts/tower-deploy.sh from main, after reviewing it)
install -m 0700 -o root -g root tower-deploy.sh /mnt/user/appdata/HomeData/deploy.sh

# 4. (Only if the repo is ever made private) a fine-grained GitHub token, this repo only, Contents: read-only, in
#    /mnt/user/appdata/HomeData/secrets/github_read_token (0400). The repo is public, so this is not needed now.

# 5. First deploy, by hand (same script CI calls)
DEPLOY_DRY_RUN=1 /mnt/user/appdata/HomeData/deploy.sh
/mnt/user/appdata/HomeData/deploy.sh
docker logs homedata-timescaledb 2>&1 | tail -30   # the init must finish with no errors
```

## CI key (GitHub Actions → Tower)
1. Make a new key pair just for this repo: `ssh-keygen -t ed25519 -N '' -C github-actions-homedata -f homedata_deploy`.
2. Add the public key to `/boot/config/ssh/root/authorized_keys`, locked to the script:
   `command="/mnt/user/appdata/HomeData/deploy.sh",restrict ssh-ed25519 AAAA... github-actions-homedata`
3. Repo secrets: `UNRAID_SSH_KEY` (the private key), `UNRAID_SSH_USER` (root), `UNRAID_HOST` (Tower's tailnet name).
   Repo variables: `TS_OIDC_CLIENT_ID`, `TS_OIDC_AUDIENCE`.
4. Tailscale: the trust credential used by shaplabs-agents may be scoped to that repo. Add one (or widen the subject)
   for `repo:mrshappy0/shaplabs-homedata:ref:refs/heads/main`, still tagged `tag:ci`.

## Checks after the first deploy
- `docker exec homedata-timescaledb psql -U postgres homedata -c '\du'` → `scribe`, `migrator`, `grafana_ro`, `homedata_read`.
- `docker exec homedata-timescaledb psql -U postgres homedata -c 'TABLE meta.schema_migrations'` → `0001_init_features`.
- From the LAN, logging in as `postgres`, `migrator` or `grafana_ro` on port 5435 must fail.
- **Docker userland-proxy check:** after Scribe connects, `pg_stat_activity.client_addr` must show `192.168.1.156`.
  If it shows a `172.x.0.1` gateway address, the source IP is masked: the `scribe` rule then rejects HA (fails safe)
  and pg_hba needs a change. Decide then.
- `http://192.168.1.195:3300` → Grafana login (`admin` + `grafana_admin_password`), and the HomeData data source tests OK.
- Not public: no `grafana` hostname in the Cloudflare tunnel `shaplabs_server` and no DNS record for it.

## Backups
`/mnt/user/appdata/HomeData` is the whole state. For a consistent copy, run
`docker exec homedata-timescaledb pg_dump -U postgres -Fc homedata > homedata.dump` on a schedule
(e.g. an Unraid User Script) rather than copying the data directory while it's running.
