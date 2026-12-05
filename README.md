# DanRitaWorld

FastAPI + Jinja + SQLite starter, containerized with Docker and deployed on Fly.io at **https://danritaworld.ca**.

## Local development

```powershell
Copy-Item .env.example .env   # edit SECRET_KEY
docker compose up --build
```
Open http://localhost:8080.

## First deploy to Fly.io

```powershell
# Install flyctl (once)
iwr https://fly.io/install.ps1 -useb | iex
fly auth login

fly apps create danritaworld          # pick another name if taken (update fly.toml)
fly volumes create data --region yyz --size 1
fly secrets set SECRET_KEY=$(python -c "import secrets;print(secrets.token_urlsafe(48))")
fly deploy
```
Check: https://danritaworld.fly.dev/healthz

## Custom domain (Porkbun)

```powershell
fly ips allocate-v4 --shared   # if no IPv4 yet
fly ips list
fly certs add danritaworld.ca
fly certs add www.danritaworld.ca
```

In Porkbun → Domain Management → **DNS** for `danritaworld.ca`:
1. Delete the default parking `ALIAS`/`CNAME` records.
2. Add:

| Type  | Host  | Answer                      |
|-------|-------|-----------------------------|
| A     | (blank) | Fly IPv4 from `fly ips list` |
| AAAA  | (blank) | Fly IPv6 from `fly ips list` |
| CNAME | www   | danritaworld.fly.dev        |

Then run `fly certs show danritaworld.ca` until it shows **Issued**.

## Auto-deploy with GitHub Actions

```powershell
git init; git add .; git commit -m "Initial commit"
git branch -M main
git remote add origin https://github.com/<you>/DanRitaWorld.git
git push -u origin main
```
Create a token with `fly tokens create deploy -x 999999h` and add it to GitHub → Settings → Secrets → Actions as `FLY_API_TOKEN`. Every push to `main` deploys.

## Config

| Env var        | Purpose                                  |
|----------------|------------------------------------------|
| `SECRET_KEY`   | Signs session cookies (set via fly secrets) |
| `ALLOW_SIGNUP` | `false` to close registration            |
| `DATA_DIR`     | Where `app.db` lives (`/data` on Fly)    |
| `HTTPS_ONLY`   | Secure cookies (`true` on Fly)           |
| `CAPTCHA_PROVIDER` | Optional comments CAPTCHA: `turnstile` (default), `hcaptcha`, or `recaptcha` |
| `CAPTCHA_SITE_KEY` | Public site key for the CAPTCHA widget (or `TURNSTILE_SITE_KEY` / `HCAPTCHA_SITE_KEY` / `RECAPTCHA_SITE_KEY`) |
| `CAPTCHA_SECRET_KEY` | Server secret key for CAPTCHA verification (or `TURNSTILE_SECRET_KEY` / `HCAPTCHA_SECRET_KEY` / `RECAPTCHA_SECRET_KEY`) |
