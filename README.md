# ClothesWeight — Style Builder

A focused 2D dressup tool with AI try-on. Drag clothing PNGs onto a body image to see how the colours coordinate; click **Style Me ✨** to send the whole composition to Nano Banana 2 (via OpenRouter) for a photorealistic try-on. Each visitor gets their own private wardrobe — no signup needed, just visit and start adding clothes.

![Style Builder canvas](https://placehold.co/800x420/14161e/7c8cff?text=Style+Builder)

## Features

- **Wardrobe**: paste any product URL (Uniqlo, ASOS, BadRhino, etc.) → scraper pulls images, name, price, fabric, colour
- **Pre-save Review modal**: tweak everything the scraper got wrong before it lands in your wardrobe
- **Per-item BG removal**: one click swaps the white retailer backdrop for a clean cut-out (Nano Banana 2)
- **Free-form canvas**: drag, scale, rotate clothing layers; floating layers panel; pan/zoom; snap-to-centre
- **Body controls**: upload a body image (or use the silhouette), then resize / rotate / opacity sliders + numeric inputs
- **Save Looks**: PNG snapshot of the canvas + editable layer config so you can re-load the composition
- **Surprise Me 🎲**: harmonious top + bottom auto-picked from your wardrobe by colour distance
- **Compare Looks**: pick 2-4 saved looks, view side-by-side
- **Live colour palette + palette-based search**
- **Outfit cost rollup**: sums per-item prices across the canvas

### AI try-on (`Style Me ✨`)

- Sends the body + every clothing layer + per-layer dominant hex (sampled from pixels) as hard colour constraints
- Editable prompt — preview-only mode runs the vision describes without paying for image gen
- N candidates (1–4) per click
- Refine an existing AI result with a free-text prompt without restarting from scratch
- Pose presets (front / 3-4 / side / back)
- Cost-control: pick which OpenRouter image + vision models to use; cost preview updates live

### UX

- Resizable + collapsible side panels
- Keyboard shortcuts (`?` for the full list)
- Toast notifications, undo/redo, item details modal

## Tech stack

- **Flask** + vanilla ES-module JavaScript (no build step)
- **Pillow** for image post-processing
- **OpenRouter** for the vision + image-edit calls (Gemini 3.1 Flash Image / Nano Banana 2)
- **gunicorn** in production
- **SQLite** — none, actually. All metadata lives in JSON sidecars on disk for simplicity.

## Local development

```bash
pip install -r requirements.txt
cp .env.example .env
# fill in OPENROUTER_API_KEY at minimum
flask --app app run --debug
# or just: python app.py
```

Then open http://127.0.0.1:5000.

## Deploy

See [DEPLOY.md](./DEPLOY.md) for the Fly.io walkthrough. Free tier covers the whole stack:

```bash
fly launch --copy-config --no-deploy
fly volumes create builder_data --region lhr --size 3
fly secrets set OPENROUTER_API_KEY=sk-or-v1-...
fly secrets set FLASK_SECRET_KEY=$(openssl rand -hex 32)
fly deploy
```

Total monthly hosting cost: **$0** + OpenRouter usage (~$0.04 per Style Me click at default settings).

## How multi-user separation works

Every visitor gets a long random `user_id` stored in a signed Flask session cookie on first request. All their files live under `BUILDER_DIR/<user_id>/{bodies,clothes,looks,tryon}/`. URLs include the user_id as a 24-character random token, so URL guessing is infeasible.

No login screen, no signup flow — share the URL with a friend and they get their own clean wardrobe automatically.

## Project structure

```
app.py             # Flask app + all builder API routes
scraper.py         # Multi-strategy product scraper (JSON-LD, OG, AI fallback)
tryon_api.py       # OpenRouter wrapper: vision describe + image-edit + cost
templates/
  builder.html     # SPA shell — single page
static/
  js/builder.js    # ~2k lines, vanilla module
  css/builder.css  # Dark theme, Inter font
  img/silhouette.svg
Dockerfile         # python:3.12-slim + gunicorn
fly.toml           # Fly.io app config
DEPLOY.md          # Full deploy walkthrough
```

## License

MIT
