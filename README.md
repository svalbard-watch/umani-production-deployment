# umani-production-deployment

Production deployment of [Umami](https://umami.is) web analytics (Umami + PostgreSQL) as a single Docker Swarm stack on Dokploy. Same layout and conventions as `swi-production-deployment`, minus the staging and pre-prod branches: **`main` is production**.

## The stack

| Service | Image | Notes |
|---|---|---|
| `umami` | `ghcr.io/umami-software/umami` | Routed by Traefik at `UMAMI_HOST`, port 3000, healthcheck on `/api/heartbeat`; `swi-umami` on `dokploy-network` for the frontend |
| `db` | `postgres:17-alpine` | Internal network only, data in the `umami_db_data` volume |

| `retention` | `postgres:17-alpine` | Internal network only; forges [statistics older than 13 months](#retention-of-statistics) once a day |

Image tags are pinned exactly in [compose.yml](compose.yml). All containers drop all capabilities and run with a read-only root filesystem.

## Configuration (environment variables)

Set these in Dokploy (Environment tab). [.env.example](.env.example) is the template for local runs.

| Variable | Required | Meaning |
|---|---|---|
| `UMAMI_HOST` | yes | Public hostname for the Traefik router |
| `UMAMI_APP_SECRET` | yes | Random secret for signing sessions (`openssl rand -base64 32`) |
| `UMAMI_TWO_FACTOR_KEY` | yes | Encrypts stored 2FA secrets, exactly 64 hex characters (`openssl rand -hex 32`). Keep it stable |
| `UMAMI_DB_PWD` | yes | Postgres password, URL-safe characters only (`openssl rand -hex 24`) |
| `UMAMI_SALT_ROTATION` | no | How often the salt behind the visitor codes changes: `day`, `week` or `month` (default) |
| `UMAMI_RETENTION_MODE` | no | `dry-run` (default) or `apply`, see [Retention of statistics](#retention-of-statistics) |
| `TRAEFIK_CERT_RESOLVER` | no | Defaults to `letsencrypt`; empty locally. Another resolver: see swi-production-deployment's README, *TLS certificates* |

Real values live only in Dokploy, never in the repo. A missing required variable fails the deploy.

## Deploying on Dokploy

1. Create a **Compose** project from this repository, branch `main`, compose path `./compose.yml`, type **Docker Compose** with Swarm stack mode as for the SWI stack.
2. Add the variables above and point the DNS record of `UMAMI_HOST` at the server.
3. Enable auto-deploy on push, so merging to `main` redeploys.
4. First login: Umami creates `admin` / `umami`. **Change the password immediately.**

## Accounts and access

- Every account has a long, unique password from a password manager.
- Every account turns on two-factor authentication (in Umami, under the account's security settings).
- Traefik allows 5 login attempts a minute from one address.

## Visitor address

The Svalbard Watch frontend proxies the tracker's events and sends the visitor's address in `x-swi-client-ip` (`CLIENT_IP_HEADER`). Umami uses it for the location and to group a visit, and does not store it.

**Only the frontend sets it.** The frontend posts to Umami over `dokploy-network`, at the alias `swi-umami` (`NUXT_UMAMI_HOST=http://swi-umami:3000` in swi-production-deployment), not through Traefik. Both Umami routers remove any `X-Swi-Client-Ip` that arrives through Traefik (middleware `umami-no-client-ip`), so a request from outside cannot choose the location of a visit. The smoke test checks both paths (`check_client_address` in [scripts/check_retention.py](scripts/check_retention.py)). Deploy the frontend's internal `NUXT_UMAMI_HOST` first: until then, its events come through Traefik and new visits get no country.

**Country only.** Umami looks up the country, region and city, but the privacy policy promises the country only. A trigger (`swi_country_only` on `session`, installed by the `retention` service on every run, in either mode) empties the region and city of every new session, and of any update that sets them. Sessions stored before the trigger keep theirs until their month is forged. The frontend's proxy removes the rest (exact screen size, query strings, referring pages): see svalbard-watch/swi-frontend.

## Retention of statistics

The `retention` service ([retention/](retention/)) treats every calendar month (UTC) whose first day is 13 months old. It does not delete the statistics: it forges them, so Umami can still compare years.

- Each visit keeps its date, its number of events and the time between them. Times move to around 12:00 UTC.
- Visit and visitor codes get new random values.
- Country, browser with operating system and device, referring domain and page are each shuffled between the rows of the same month, so no row describes a real visit. Shuffles use Postgres' cryptographically strong random generator; there is no seed, and the old-to-new mapping is not kept.
- Everything else about the visitor or the page is removed (screen, language, city, query strings, titles, campaign and click IDs, performance values, event and session data, replays).
- A month with under 10 sessions loses country, browser, system, device and referrer altogether.

**What Umami still shows correctly for old months:** page views, visitors, visits, bounce rate, visit duration, events, page views per page, and visitors per country, browser, system and device. **What it does not:** visitors per page (too low) and per referrer (approximate), entry and exit pages, combined filters (such as country and device), journeys, funnels and time of day.

`UMAMI_RETENTION_MODE` is `dry-run` by default: the log says which months would be forged and nothing changes. `apply` changes the data **and cannot be undone**. Switch to `apply` only when the privacy policy allows it, and before the oldest month is 13 months old. Database backups must also expire within 13 months.

If an Umami update adds a table or column, the service changes nothing and turns unhealthy, and the smoke test fails the update PR. Decide whether the new column holds visitor data, handle it in `retention/month.sql`, add it to `retention/schema.txt`, and raise the `_vN` suffix of the changed files' configs in `compose.yml`.

## Automatic updates

[update-versions.yml](.github/workflows/update-versions.yml) runs daily at 06:00 UTC (and on demand, with a dry-run option). It reads the real tag list from each registry and, for every image with a newer tag, opens or refreshes one PR into `main` from a `deps/<image>` branch, with the upstream release notes. Each PR is labelled `semver:major`, `semver:minor` or `semver:patch` (the first numeric part of the tag that changed). The PR is never merged automatically.

- The [deployment smoke test](.github/workflows/deploy-smoke-test.yml) gates the PR: it boots the stack behind Traefik and requests Umami, then runs [scripts/check_retention.py](scripts/check_retention.py): data written with `main`'s images, an update to the PR's images, and the retention service on the result.
- Postgres only moves within its pinned major (see [.github/version-updater.yml](.github/version-updater.yml)); a major upgrade is a manual dump/restore.
- Actions are updated by Dependabot ([.github/dependabot.yml](.github/dependabot.yml)).

Repository settings this relies on: *Actions → Allow GitHub Actions to create and approve pull requests*, and a `main` branch rule requiring the smoke test.

## Security scanning

Same as the other SWI repos:

- [security.yml](.github/workflows/security.yml): shared workflow from `swi-shared-workflows` (secret scan, dependency audit, workflow lint), push, PR and weekly. Report-only for now.
- [scan-deployed-images.yml](.github/workflows/scan-deployed-images.yml): daily Trivy scan of every image in `compose.yml`, report-only (`ENFORCE: "false"`). Time-limited exceptions go in [.github/image-scan-exceptions.json](.github/image-scan-exceptions.json).

## Run it locally

```bash
docker network create dokploy-network
mkdir -p traefik-testing/certs
openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
  -keyout traefik-testing/certs/local.key -out traefik-testing/certs/local.crt -subj "/CN=*.localhost"
docker compose -f traefik-testing/compose.yml up -d
cp .env.example .env     # then set real-looking secrets
docker compose -f compose.yml up -d
```

Umami is then at https://umami.localhost (self-signed certificate).

## Tests

```bash
pip install pyyaml pytest pytest-cov
python -m pytest tests
python scripts/check_retention.py   # needs the local stack above; add --base-ref origin/main to test an update
```
