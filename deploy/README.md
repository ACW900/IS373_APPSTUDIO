# Deploying Save Point to the IS373 droplet

Save Point runs as its own compose project in `~/apps/savepoint`, on the shared
`web` Docker network. The Caddy container from the IS-373-TEST-CICD repo serves it at
**https://savepoint.acw33firstliveproj.online** (route added in that repo's
`deploy/Caddyfile`). The wildcard DNS record already points the name at the droplet.

## First deploy (run on the server, over your normal SSH login)

```bash
cd ~/apps
git clone https://github.com/ACW900/IS373_APPSTUDIO.git savepoint
cd savepoint/deploy
cp savepoint.env.example .env
chmod 600 .env
nano .env        # APP_SECRET = output of: openssl rand -base64 48 ; GROQ_API_KEY = your key
docker compose up -d --build
docker compose ps                     # wait for "healthy"
docker compose exec savepoint python -m app.rag import
```

The import prints one line per source (`added`, `updated` or `unchanged`). Running
it again should print `unchanged` five times: that is the repeat-import check.

## Update after a new commit

```bash
cd ~/apps/savepoint && git pull --ff-only
cd deploy && docker compose up -d --build
```

## Checks

- `https://savepoint.acw33firstliveproj.online/health` returns `{"status":"ok","mode":"production"}`
- `/sources` lists S01–S05 and the import record
- `/ask` answers a supported question with chunk IDs and links, and says
  "The imported patch notes don't cover that." for an unsupported one
- Restart check: `docker compose restart savepoint`, then `/sources` still lists S01–S05
  (the database is in the `savepoint_data` volume)

## Make yourself an admin (for the question log at /admin/rag)

Sign up on the site first, then:

```bash
docker compose exec savepoint python -c "from app.settings import Settings; from app import database; print(database.set_role(Settings.load(), 'YOUR_USERNAME', 'admin'))"
```
