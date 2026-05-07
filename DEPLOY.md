# Deploy to Fly.io

Single-VM, persistent-volume deploy. Free tier covers the whole stack.

## Prerequisites

```bash
brew install flyctl                    # macOS
# Windows: powershell -c "iwr https://fly.io/install.ps1 -useb | iex"
fly auth signup                        # or `fly auth login`
```

## One-time setup

From the repo root:

```bash
# 1. Create the Fly app (uses fly.toml).  Pick a unique name when prompted.
fly launch --copy-config --no-deploy

# 2. Create the persistent volume for user uploads (3 GB = free tier).
fly volumes create builder_data --region lhr --size 3

# 3. Set required secrets.
fly secrets set OPENROUTER_API_KEY=sk-or-v1-...your-key...
fly secrets set FLASK_SECRET_KEY=$(openssl rand -hex 32)

# 4. Deploy.
fly deploy
```

That's it. Visit `https://<your-app-name>.fly.dev`.

## How multi-user separation works

Every visitor gets a long random `user_id` stored in a signed Flask session
cookie on first request. All their uploads live under
`/data/builder/<user_id>/{bodies,clothes,looks,tryon}/`. URLs returned by
the API embed the user_id, e.g. `/static/uploads/builder/<user_id>/...`,
served by a custom Flask handler that reads from the volume.

Two visitors on the same hosted instance cannot see each other's items —
the user_id is a 24-character random token (≈140 bits of entropy) so
URL guessing is infeasible.

To fully wipe a user's data: `fly ssh console -C 'rm -rf /data/builder/<uid>'`.

## Environment variables

| name | required | what |
|---|---|---|
| `OPENROUTER_API_KEY` | yes | Image-gen + vision model calls. |
| `FLASK_SECRET_KEY` | yes | Signs session cookies (carry the user_id). Anything ≥32 random bytes. |
| `BUILDER_DIR` | no | Storage root. Defaults to `/data/builder` in the container. |
| `FLASK_SECURE_COOKIES` | no | Set to `1` when behind HTTPS (Dockerfile sets this). |

## Updates

### Option A — manual

```bash
git push                               # to your fork
fly deploy                             # rebuilds + rolls the VM
```

### Option B — auto-deploy on every `git push`

This repo ships with `.github/workflows/deploy.yml`. One-time setup:

```bash
fly tokens create deploy -x 999999h    # prints a "FlyV1 ..." token
```

Then on GitHub: Settings → Secrets and variables → Actions → **New repository
secret** → name `FLY_API_TOKEN`, value = the token. Push to `main` and the
Actions tab will show the deploy log.

You can also trigger a deploy manually from the Actions tab via the
"Run workflow" button (no push required).

Volume data persists across deploys and restarts. Only `fly volumes destroy
builder_data` permanently wipes it.

## Custom domain

```bash
fly certs create style.example.com
# Then add the A / AAAA records Fly prints to your DNS provider.
```

For Cloudflare DNS in front: turn the proxy off (grey cloud) for the apex
record while issuing the cert, then turn it back on. Fly handles renewal.

## Sizing & costs

- **Hosting**: free tier covers 3× shared-CPU-1x VMs at 256 MB. We use 1.
- **Volume**: free up to 3 GB. Plenty for thousands of clothing PNGs.
- **Bandwidth**: Fly charges $0.02/GB outbound after 100 GB/month free —
  unlikely to hit at MVP traffic.
- **OpenRouter**: separate billing, ~$0.04 per Style Me click at default
  settings. Capped via the model dropdown in Settings.

Realistic monthly cost at low/medium traffic: **$0** for hosting +
whatever you generate on OpenRouter.

## Troubleshooting

- **Sessions reset on every visit**: `FLASK_SECRET_KEY` isn't set as a
  secret. Run `fly secrets set FLASK_SECRET_KEY=...` and redeploy.
- **OpenRouter "User not found"**: rotate your key at
  https://openrouter.ai/settings/keys then `fly secrets set OPENROUTER_API_KEY=...`
- **Out of disk**: `fly volumes extend builder_data --size 5` (paid above 3 GB).
- **Logs**: `fly logs` for live tail; `fly logs --app <name>` for a specific app.
- **Shell into the VM**: `fly ssh console`.
- **Restart**: `fly machine restart`.

## Local Docker test

```bash
docker build -t clothes-weight .
docker run --rm -p 8080:8080 \
  -e OPENROUTER_API_KEY=sk-or-v1-... \
  -e FLASK_SECRET_KEY=$(openssl rand -hex 32) \
  -v $(pwd)/.local-volume:/data \
  clothes-weight
# Open http://localhost:8080
```

Uploads go into `./.local-volume/builder/<your-uid>/...` so you can poke
around the on-disk layout that Fly uses.
