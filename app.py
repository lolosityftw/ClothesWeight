from flask import Flask, render_template, request, jsonify, Response, send_from_directory, session
from werkzeug.local import LocalProxy
from dotenv import load_dotenv
from datetime import timedelta
import os
import re
import json
import time
import base64
import secrets
from pathlib import Path
import requests as http_req

# override=True makes .env the source of truth, even when an OS-level env var
# of the same name is set (Windows `setx` from an earlier session, etc.)
load_dotenv(override=True)

app = Flask(__name__)

# Signed-cookie sessions carry the per-user id.  In production set
# FLASK_SECRET_KEY via `fly secrets set` so sessions survive restarts;
# in dev we fall back to a random per-process key (logs everyone out on
# code reload, which is fine for development).
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or secrets.token_hex(32)
app.permanent_session_lifetime = timedelta(days=365)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    # Mark cookies secure when behind HTTPS (Fly + Cloudflare both terminate
    # TLS so the request scheme will be https when forwarded properly).
    SESSION_COOKIE_SECURE=os.environ.get('FLASK_SECURE_COOKIES') == '1',
)


@app.route('/')
def index():
    """Style Builder: drag clothes onto a body image, AI try-ons via
    Nano Banana 2."""
    return render_template('builder.html')


# ── BG-removal post-processing ─────────────────────────────────────────────
# Used by the builder's `/api/builder/{clothes,bodies}/<stem>/remove-bg`
# routes after Nano Banana returns a white-background cut-out.  Edge-flood
# turns the actual background transparent while preserving any white
# clothing the subject is wearing (it's not connected to the image edges).
def _whiten_to_transparent(png_bytes: bytes, threshold: int = 240,
                           edge_only: bool = True) -> bytes:
    """Convert near-white pixels in a PNG to fully transparent so the
    Nano Banana cut-out blends with whatever background it sits on.
    Falls back to threshold-only if Pillow / numpy are missing."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return png_bytes
    import io
    img = Image.open(io.BytesIO(png_bytes)).convert('RGBA')

    if edge_only:
        mask = Image.new('L', img.size, 0)
        edge_canvas = Image.new('L', img.size, 0)
        try:
            import numpy as np
            arr = np.array(img)
            white = ((arr[:, :, 0] >= threshold) &
                     (arr[:, :, 1] >= threshold) &
                     (arr[:, :, 2] >= threshold))
            mask = Image.fromarray((white * 255).astype('uint8'), mode='L')
        except ImportError:
            px_in  = img.load()
            px_out = mask.load()
            for y in range(img.height):
                for x in range(img.width):
                    r, g, b, _ = px_in[x, y]
                    if r >= threshold and g >= threshold and b >= threshold:
                        px_out[x, y] = 255
        edge_canvas.paste(mask)
        seed_pts = []
        w, h = img.size
        seed_pts += [(x, 0)     for x in range(0, w, 8)]
        seed_pts += [(x, h - 1) for x in range(0, w, 8)]
        seed_pts += [(0,     y) for y in range(0, h, 8)]
        seed_pts += [(w - 1, y) for y in range(0, h, 8)]
        flood = Image.new('L', img.size, 0)
        flood.paste(edge_canvas)
        for sx, sy in seed_pts:
            if flood.getpixel((sx, sy)) == 255:
                ImageDraw.floodfill(flood, (sx, sy), 128, thresh=0)
        try:
            import numpy as np
            farr = np.array(flood)
            arr2 = np.array(img)
            arr2[farr == 128, 3] = 0
            img = Image.fromarray(arr2)
        except ImportError:
            px_img   = img.load()
            px_flood = flood.load()
            for y in range(img.height):
                for x in range(img.width):
                    if px_flood[x, y] == 128:
                        r, g, b, _ = px_img[x, y]
                        px_img[x, y] = (r, g, b, 0)
    else:
        try:
            import numpy as np
            arr = np.array(img)
            mask = ((arr[:, :, 0] >= threshold) &
                    (arr[:, :, 1] >= threshold) &
                    (arr[:, :, 2] >= threshold))
            arr[mask, 3] = 0
            img = Image.fromarray(arr)
        except ImportError:
            px = img.load()
            for y in range(img.height):
                for x in range(img.width):
                    r, g, b, _ = px[x, y]
                    if r >= threshold and g >= threshold and b >= threshold:
                        px[x, y] = (r, g, b, 0)

    out = io.BytesIO()
    img.save(out, format='PNG', optimize=True)
    return out.getvalue()


# ── Image colour analysis ──────────────────────────────────────────────────
# Sample the dominant non-white / non-black pixel colour from a clothing
# image so we can persist it in the sidecar at upload time and reuse it
# (no per-Style-Me re-extraction, accurate type-chip filtering by colour).
def _dominant_hex(png_bytes: bytes) -> str:
    """Return "#RRGGBB" of the most common non-background pixel, or ''."""
    try:
        from PIL import Image
    except ImportError:
        return ''
    import io
    try:
        img = Image.open(io.BytesIO(png_bytes)).convert('RGBA').resize(
            (48, 48), Image.LANCZOS)
    except Exception:
        return ''
    buckets = {}
    px = img.load()
    for y in range(img.height):
        for x in range(img.width):
            r, g, b, a = px[x, y]
            if a < 200: continue
            if r > 240 and g > 240 and b > 240: continue
            if r < 12  and g < 12  and b < 12:  continue
            key = ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4)
            e = buckets.get(key)
            if e: e[0] += 1; e[1] += r; e[2] += g; e[3] += b
            else: buckets[key] = [1, r, g, b]
    if not buckets:
        return ''
    top = max(buckets.values(), key=lambda v: v[0])
    n, sr, sg, sb = top
    return '#{:02x}{:02x}{:02x}'.format(round(sr/n), round(sg/n), round(sb/n))


# ── Style-builder backend ──────────────────────────────────────────────────
# Three flat resources, each backed by simple files on disk.  No DB needed.
#
# Multi-user separation: every browser gets a long random `user_id` stored
# in a signed Flask session cookie on first visit.  All files live under
# BUILDER_DIR / <user_id> / {bodies,clothes,looks,tryon}/, so two users on
# the same hosted instance can't see each other's wardrobes.  No login
# screen — visit the site and you have a private workspace immediately.
#
# In production set `BUILDER_DIR` to point at a persistent Fly volume
# (e.g. `/data/builder`); in dev it defaults to the repo's static/uploads
# directory so existing data + URLs keep working.

BUILDER_DIR = Path(os.environ.get('BUILDER_DIR') or
                   Path(__file__).parent / 'static' / 'uploads' / 'builder')
BUILDER_DIR.mkdir(parents=True, exist_ok=True)

USER_COOKIE_KEY = 'cw_uid'
USER_ID_BYTES   = 18           # ~24-char URL-safe token

def _get_or_set_user_id() -> str:
    """Return the current request's user id.  Issues a fresh one and stores
    it in the signed session cookie when the visitor doesn't have one."""
    uid = session.get(USER_COOKIE_KEY)
    if not uid:
        uid = secrets.token_urlsafe(USER_ID_BYTES)
        session[USER_COOKIE_KEY] = uid
        session.permanent = True
    return uid

def _user_root() -> Path:
    """Per-user disk root.  Creates the four standard subdirs lazily."""
    uid = _get_or_set_user_id()
    root = BUILDER_DIR / uid
    for sub in ('bodies', 'clothes', 'looks', 'tryon'):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root

def _user_url_root() -> str:
    return f'/static/uploads/builder/{_get_or_set_user_id()}'

# Per-request LocalProxies — handler code keeps writing
# `BUILDER_BODIES / 'foo.png'` etc. and the proxy forwards every operation
# to the wrapped Path returned for the CURRENT user's request context.
BUILDER_BODIES  = LocalProxy(lambda: _user_root() / 'bodies')
BUILDER_CLOTHES = LocalProxy(lambda: _user_root() / 'clothes')
BUILDER_LOOKS   = LocalProxy(lambda: _user_root() / 'looks')
BUILDER_TRYON   = LocalProxy(lambda: _user_root() / 'tryon')


@app.route('/static/uploads/builder/<path:relpath>')
def serve_builder_upload(relpath):
    """Serve files from BUILDER_DIR.  Overrides Flask's default static
    handler for this path so the storage location can be moved off the
    repo (e.g. /data on a Fly volume) without breaking image URLs.

    Files paths embed the per-user id, which is a long random token —
    effectively unguessable, so users can't enumerate each other's items
    even though Flask doesn't auth-check static requests."""
    return send_from_directory(str(BUILDER_DIR), relpath)


def _decode_b64(data: str) -> bytes:
    """Accept either bare base64 or a full data URI."""
    if not data:
        raise ValueError('empty')
    if data.startswith('data:') and ',' in data:
        data = data.split(',', 1)[1]
    return base64.b64decode(data)


def _safe_slug(name: str, fallback: str) -> str:
    s = re.sub(r'[^A-Za-z0-9_-]', '_', (name or '').strip())[:40]
    return s or fallback


def _list_dir(d: Path, kind: str) -> list:
    """Return one entry per primary image in `d`.  When a sibling file
    named `<stem>_nobg.png` exists (created by /remove-bg), it's *not*
    listed as its own item — instead its URL is attached to the parent
    item as `nobg_url`, so the UI can toggle between the two without
    duplicating the entry."""
    if not d.exists():
        return []
    url_root = _user_url_root()      # f'/static/uploads/builder/<uid>'

    items, nobg_map = [], {}
    for f in sorted(d.iterdir()):
        if f.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
            continue
        stem = f.stem
        if stem.endswith('_nobg'):
            nobg_map[stem[:-5]] = f'{url_root}/{kind}/{f.name}'
            continue

        base = re.sub(r'_[A-Za-z0-9_-]{6,}$', '', stem)
        entry = {
            'id':    stem,
            'name':  base.replace('_', ' '),
            'url':   f'{url_root}/{kind}/{f.name}',
            'mtime': f.stat().st_mtime,
        }
        sidecar = d / f'{stem}.json'
        if sidecar.exists():
            try:
                meta = json.loads(sidecar.read_text(encoding='utf-8'))
                if isinstance(meta, dict):
                    entry['meta'] = meta
                    if meta.get('name'):
                        entry['name'] = meta['name']
                    # Surface a couple of sidecar flags at the top level so
                    # the UI doesn't have to dig into `meta` for badges
                    if meta.get('from_ai'):
                        entry['from_ai'] = True
                    if isinstance(meta.get('layers'), list) and meta['layers']:
                        entry['has_layers'] = True
            except Exception:
                pass
        items.append(entry)

    # Attach any matching `_nobg.png` to its parent
    for entry in items:
        if entry['id'] in nobg_map:
            entry['nobg_url'] = nobg_map[entry['id']]

    items.sort(key=lambda r: -r['mtime'])
    return items


def _delete_by_stem(d: Path, stem: str) -> bool:
    deleted = False
    for f in d.iterdir():
        if f.stem == stem:
            f.unlink()
            deleted = True
    return deleted


# Bodies ----------------------------------------------------------------
@app.route('/api/builder/bodies', methods=['GET'])
def builder_bodies_list():
    return jsonify(_list_dir(BUILDER_BODIES, 'bodies'))


@app.route('/api/builder/bodies', methods=['POST'])
def builder_bodies_create():
    data = request.json or {}
    try:
        raw = _decode_b64(data.get('image_b64', ''))
    except Exception as e:
        return jsonify({'error': f'invalid image: {e}'}), 400
    name  = _safe_slug(data.get('name'), 'body')
    fname = f'{name}_{secrets.token_urlsafe(6)}.png'
    out   = BUILDER_BODIES / fname
    out.write_bytes(raw)
    return jsonify({'id': out.stem, 'name': data.get('name') or name,
                    'url': f'{_user_url_root()}/bodies/{fname}'})


@app.route('/api/builder/bodies/<stem>', methods=['DELETE'])
def builder_bodies_delete(stem):
    return jsonify({'ok': _delete_by_stem(BUILDER_BODIES, stem)})


# Clothes ---------------------------------------------------------------
@app.route('/api/builder/clothes', methods=['GET'])
def builder_clothes_list():
    return jsonify(_list_dir(BUILDER_CLOTHES, 'clothes'))


@app.route('/api/builder/clothes', methods=['POST'])
def builder_clothes_create():
    """Create a clothing item from EITHER a base64 image OR a remote
    image URL.  Optional metadata (name, price, retailer, product_url, …)
    is persisted as a JSON sidecar next to the PNG, so the wardrobe
    thumbs can show the price chip and link back to the original page."""
    data = request.json or {}
    name      = _safe_slug(data.get('name'), 'item')
    fname_base = f'{name}_{secrets.token_urlsafe(6)}'
    out_img   = BUILDER_CLOTHES / f'{fname_base}.png'

    if data.get('image_b64'):
        try:
            raw = _decode_b64(data['image_b64'])
        except Exception as e:
            return jsonify({'error': f'invalid image_b64: {e}'}), 400
        out_img.write_bytes(raw)
    elif data.get('image_url'):
        try:
            r = http_req.get(data['image_url'], timeout=20,
                             headers={'User-Agent': 'Mozilla/5.0'})
            r.raise_for_status()
            out_img.write_bytes(r.content)
        except Exception as e:
            return jsonify({'error': f'failed to download {data["image_url"]}: {e}'}), 502
    else:
        return jsonify({'error': 'image_b64 or image_url required'}), 400

    # Sidecar JSON for metadata — only written when something useful is set.
    meta_keys = ('name', 'product_url', 'retailer', 'price', 'currency',
                 'color', 'fabric', 'description')
    meta = {k: data.get(k, '') for k in meta_keys}
    meta['name'] = data.get('name') or name
    # Auto-detect dominant pixel colour + garment type once at upload, so
    # the wardrobe filter chips can sort accurately and Style Me doesn't
    # have to re-extract on every modal open.
    try:
        meta['color_hex'] = _dominant_hex(out_img.read_bytes())
    except Exception:
        meta['color_hex'] = ''
    meta['type'] = _classify_clothing(meta['name'],
                                      meta.get('description', ''))
    if any(v for k, v in meta.items() if k != 'name'):
        (BUILDER_CLOTHES / f'{fname_base}.json').write_text(
            json.dumps(meta, indent=2), encoding='utf-8')

    return jsonify({
        'id':   fname_base,
        'name': meta['name'],
        'url':  f'{_user_url_root()}/clothes/{fname_base}.png',
        'meta': meta,
    })


@app.route('/api/builder/clothes/edit', methods=['POST'])
def builder_clothes_edit():
    """Send the selected layer's image plus a free-text prompt to the
    image-edit model (Gemini 3.1 Flash Image / Nano Banana 2 via OpenRouter)
    and save the result as a new wardrobe item.  Powers the Spacebar
    "AI edit" feature on the canvas."""
    data       = request.json or {}
    image_url  = (data.get('image_url') or '').strip()
    image_b64  = data.get('image_b64', '')
    prompt     = (data.get('prompt')    or '').strip()
    src_name   = (data.get('name')      or 'edit').strip()

    if not prompt:
        return jsonify({'error': 'prompt required'}), 400

    # Resolve the source image to a data URI we can hand to the model.
    if image_b64:
        source = image_b64 if image_b64.startswith('data:') \
                 else 'data:image/png;base64,' + image_b64
    elif image_url:
        if image_url.startswith('/static/'):
            local = Path(__file__).parent / image_url.lstrip('/').replace('/', os.sep)
            if not local.exists():
                return jsonify({'error': f'local image not found: {image_url}'}), 404
            source = 'data:image/png;base64,' + base64.b64encode(local.read_bytes()).decode()
        else:
            try:
                r = http_req.get(image_url, timeout=20,
                                 headers={'User-Agent': 'Mozilla/5.0'})
                r.raise_for_status()
                source = 'data:image/png;base64,' + base64.b64encode(r.content).decode()
            except Exception as e:
                return jsonify({'error': f'failed to fetch image: {e}'}), 502
    else:
        return jsonify({'error': 'image_url or image_b64 required'}), 400

    try:
        from tryon_api import _generate_image
    except Exception as e:
        return jsonify({'error': f'tryon_api unavailable: {e}'}), 500

    result = _generate_image(prompt, input_images=[source])
    out_b64 = result.get('result_image_b64', '')
    if not out_b64:
        return jsonify({
            'error':                 'no image returned',
            'note':                  result.get('note', ''),
            'model':                 result.get('model', ''),
            'raw_response_summary':  result.get('_raw_response_summary'),
        }), 502

    # Save as a new wardrobe item (sidecar with prompt + source so the
    # user can trace which item it was edited from).
    name       = _safe_slug(src_name + '_edit', 'edit')
    fname_base = f'{name}_{secrets.token_urlsafe(6)}'
    out_path   = BUILDER_CLOTHES / f'{fname_base}.png'
    out_path.write_bytes(base64.b64decode(out_b64))

    meta = {
        'name':         (data.get('name') or 'AI edit') + ' • ' + prompt[:40],
        'prompt':       prompt,
        'edited_with':  result.get('model', ''),
        'source_url':   image_url or '',
    }
    (BUILDER_CLOTHES / f'{fname_base}.json').write_text(
        json.dumps(meta, indent=2), encoding='utf-8')

    return jsonify({
        'id':   fname_base,
        'name': meta['name'],
        'url':  f'{_user_url_root()}/clothes/{fname_base}.png',
        'meta': meta,
    })


@app.route('/api/builder/clothes/scrape', methods=['POST'])
def builder_clothes_scrape():
    """Read-only: fetch a product URL and return everything the scraper
    found (name, price, image gallery, fabric, etc).  ALWAYS runs the
    deep AI parser too (full DOM → Gemini 3 Flash) and merges its
    answers — fixes cases where heuristic price scoring picks up the
    wrong number on noisy retailer pages."""
    data = request.json or {}
    url  = (data.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url required'}), 400
    try:
        from scraper import scrape_url, _ai_extract_deep, _safe_get
        result = scrape_url(url)
        result['url'] = url

        # Force-run the deep AI pass on every builder fetch.  The user
        # asked for "pass full DOM to AI model to parse" — this always
        # does, regardless of which heuristic fields succeeded.
        soup = _safe_get(url)
        if soup is not None:
            try:
                ai = _ai_extract_deep(url, soup)
            except Exception as e:
                ai = {'_error': f'{type(e).__name__}: {e}'}
            result['_ai_deep'] = {k: v for k, v in (ai or {}).items()
                                  if not k.startswith('_')}
            # AI's answer wins for the structured fields when present —
            # most importantly, price.  Heuristic results are kept for
            # fields the AI doesn't return.
            for k in ('name', 'price', 'color', 'fabric', 'description'):
                v = (ai or {}).get(k)
                if v: result[k] = v
            # AI may also surface additional product images we'd missed;
            # prepend any new ones to the gallery so the picker shows them.
            if isinstance((ai or {}).get('image_url'), str) and ai['image_url']:
                imgs = list(result.get('images') or [])
                if ai['image_url'] not in imgs:
                    imgs.insert(0, ai['image_url'])
                    result['images'] = imgs
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': f'scrape failed: {type(e).__name__}: {e}'}), 500


@app.route('/api/builder/clothes/<stem>/remove-bg', methods=['POST'])
def builder_clothes_remove_bg(stem):
    """Generate a no-BG variant of an existing wardrobe item and store
    it ALONGSIDE as `<stem>_nobg.png`.  No new wardrobe entry is created
    — the frontend toggles between the original and the cut-out via the
    `nobg_url` surfaced by /api/builder/clothes.

    Idempotent: if `_nobg.png` already exists for this stem, just returns
    the URL without re-calling Nano Banana 2."""
    return _do_remove_bg(BUILDER_CLOTHES, stem, kind='clothes')


@app.route('/api/builder/bodies/<stem>/remove-bg', methods=['POST'])
def builder_bodies_remove_bg(stem):
    """Same toggle behaviour as clothes — saves `<stem>_nobg.png`
    alongside the body image."""
    return _do_remove_bg(BUILDER_BODIES, stem, kind='bodies')


def _do_remove_bg(d: Path, stem: str, kind: str):
    nobg_path = d / f'{stem}_nobg.png'
    if nobg_path.exists():
        return jsonify({
            'ok':        True,
            'cached':    True,
            'nobg_url':  f'{_user_url_root()}/{kind}/{stem}_nobg.png',
        })

    src = d / f'{stem}.png'
    if not src.exists():
        for ext in ('jpg', 'jpeg', 'webp'):
            alt = d / f'{stem}.{ext}'
            if alt.exists():
                src = alt; break
        else:
            return jsonify({'error': 'item not found'}), 404

    try:
        from tryon_api import remove_background
    except Exception as e:
        return jsonify({'error': f'tryon_api unavailable: {e}'}), 500

    src_data_uri = ('data:image/' + (src.suffix.lstrip('.') or 'png')
                    + ';base64,' + base64.b64encode(src.read_bytes()).decode())
    result  = remove_background(src_data_uri)
    out_b64 = result.get('result_image_b64', '')
    if not out_b64:
        return jsonify({
            'error':                'no image returned',
            'note':                 result.get('note', ''),
            'model':                result.get('model', ''),
            'raw_response_summary': result.get('_raw_response_summary'),
        }), 502

    transparent = _whiten_to_transparent(
        base64.b64decode(out_b64), threshold=240, edge_only=True)
    nobg_path.write_bytes(transparent)
    return jsonify({
        'ok':        True,
        'cached':    False,
        'nobg_url':  f'{_user_url_root()}/{kind}/{stem}_nobg.png',
        'model':     result.get('model', ''),
    })


@app.route('/api/builder/bodies/<stem>/edit', methods=['POST'])
def builder_bodies_edit(stem):
    """AI-edit an existing body image with a free-text prompt.  Saves
    the result as a NEW body item (since edits diverge significantly —
    'longer hair', 'change the shirt', etc. produce a fundamentally
    different person)."""
    src = BUILDER_BODIES / f'{stem}.png'
    if not src.exists():
        for ext in ('jpg', 'jpeg', 'webp'):
            alt = BUILDER_BODIES / f'{stem}.{ext}'
            if alt.exists():
                src = alt; break
        else:
            return jsonify({'error': 'item not found'}), 404

    data   = request.json or {}
    prompt = (data.get('prompt') or '').strip()
    if not prompt:
        return jsonify({'error': 'prompt required'}), 400

    try:
        from tryon_api import _generate_image
    except Exception as e:
        return jsonify({'error': f'tryon_api unavailable: {e}'}), 500

    src_data_uri = ('data:image/' + (src.suffix.lstrip('.') or 'png')
                    + ';base64,' + base64.b64encode(src.read_bytes()).decode())
    result = _generate_image(prompt, input_images=[src_data_uri])
    out_b64 = result.get('result_image_b64', '')
    if not out_b64:
        return jsonify({
            'error':                'no image returned',
            'note':                 result.get('note', ''),
            'model':                result.get('model', ''),
            'raw_response_summary': result.get('_raw_response_summary'),
        }), 502

    base_name  = stem.split('_')[0] if '_' in stem else stem
    new_slug   = _safe_slug(base_name + '_edit', 'edit')
    fname_base = f'{new_slug}_{secrets.token_urlsafe(6)}'
    out_path   = BUILDER_BODIES / f'{fname_base}.png'
    out_path.write_bytes(base64.b64decode(out_b64))
    return jsonify({
        'id':   fname_base,
        'name': f'{base_name} • {prompt[:40]}',
        'url':  f'{_user_url_root()}/bodies/{fname_base}.png',
    })


@app.route('/api/builder/clothes/<stem>', methods=['DELETE'])
def builder_clothes_delete(stem):
    deleted = _delete_by_stem(BUILDER_CLOTHES, stem)
    cfg = BUILDER_CLOTHES / f'{stem}.json'
    if cfg.exists():
        cfg.unlink()
    return jsonify({'ok': deleted})


@app.route('/api/builder/clothes/<stem>', methods=['PATCH'])
def builder_clothes_update(stem):
    """Update editable sidecar fields on a wardrobe item.  Powers the
    Item Details modal — name, type, colour, fabric, price, etc.  Only
    keys present in `EDITABLE_FIELDS` are accepted; everything else is
    ignored to keep server-side schema clean."""
    EDITABLE = ('name', 'type', 'color', 'color_hex', 'fabric', 'price',
                'currency', 'product_url', 'retailer', 'description')
    data = request.json or {}
    cfg  = BUILDER_CLOTHES / f'{stem}.json'
    meta = {}
    if cfg.exists():
        try:
            meta = json.loads(cfg.read_text(encoding='utf-8')) or {}
        except Exception:
            meta = {}
    # Verify the underlying image exists (we accept editing even when no
    # sidecar yet exists, but require the actual PNG to be there)
    has_img = any((BUILDER_CLOTHES / f'{stem}.{ext}').exists()
                  for ext in ('png', 'jpg', 'jpeg', 'webp'))
    if not has_img:
        return jsonify({'error': 'item not found'}), 404
    for k in EDITABLE:
        if k in data:
            meta[k] = (data[k] or '').strip() if isinstance(data[k], str) else data[k]
    cfg.write_text(json.dumps(meta, indent=2), encoding='utf-8')
    return jsonify({'ok': True, 'id': stem, 'meta': meta})


# Looks (saved compositions) -------------------------------------------
@app.route('/api/builder/looks', methods=['GET'])
def builder_looks_list():
    return jsonify(_list_dir(BUILDER_LOOKS, 'looks'))


@app.route('/api/builder/looks', methods=['POST'])
def builder_looks_save():
    """Save a Look.  Accepts either:
      - `snapshot` (base64) — used for canvas-snapshot saves, OR
      - `source_url` (/static/uploads/builder/tryon/<file>.png) — copies an
        AI-generated try-on image into looks/ so the user can keep it.
    Optional `layers` + `body_id` carry the editable composition so the
    look stays loadable.  Optional `from_ai` flag is recorded in the
    sidecar so the UI can badge AI-generated looks."""
    data = request.json or {}
    name = _safe_slug(data.get('name'), 'look')

    raw = None
    src_url = (data.get('source_url') or '').strip()
    if data.get('snapshot'):
        try:
            raw = _decode_b64(data['snapshot'])
        except Exception as e:
            return jsonify({'error': f'invalid snapshot: {e}'}), 400
    elif src_url:
        # Map the served URL back to disk and read raw bytes
        prefix = '/static/uploads/builder/'
        if not src_url.startswith(prefix):
            return jsonify({'error': 'source_url must be a builder-served file'}), 400
        rel = src_url[len(prefix):]
        src_path = Path(__file__).parent / 'static' / 'uploads' / 'builder' / rel
        if not src_path.exists():
            return jsonify({'error': f'source file not found: {src_path.name}'}), 404
        raw = src_path.read_bytes()
    else:
        return jsonify({'error': 'either `snapshot` or `source_url` required'}), 400

    fname = f'{name}_{secrets.token_urlsafe(6)}.png'
    out   = BUILDER_LOOKS / fname
    out.write_bytes(raw)
    # Sidecar with the editable composition + AI metadata
    sidecar = {
        'layers':  data.get('layers') if isinstance(data.get('layers'), list) else [],
        'body_id': data.get('body_id'),
        'from_ai': bool(data.get('from_ai')),
        'prompt':  data.get('prompt') or '',
    }
    if sidecar['layers'] or sidecar['from_ai']:
        (BUILDER_LOOKS / f'{out.stem}.json').write_text(
            json.dumps(sidecar, indent=2), encoding='utf-8')
    return jsonify({'id': out.stem, 'name': data.get('name') or name,
                    'url': f'{_user_url_root()}/looks/{fname}',
                    'from_ai': sidecar['from_ai']})


# ── Style Me (whole-canvas AI try-on) ────────────────────────────────────
def _read_builder_image_b64(d: Path, stem: str) -> str:
    """Find <stem>.{png,jpg,jpeg,webp} in `d` and return a data URI."""
    for ext in ('.png', '.jpg', '.jpeg', '.webp'):
        p = d / f'{stem}{ext}'
        if p.exists():
            mime = 'image/jpeg' if ext in ('.jpg', '.jpeg') else f'image/{ext[1:]}'
            return f'data:{mime};base64,' + base64.b64encode(p.read_bytes()).decode()
    return ''


def _read_url_to_b64(url: str) -> str:
    """Map /static/uploads/builder/<uid>/<kind>/<file> to disk and return
    a data URI.  We trust whatever URL the request supplies — Flask serves
    these files via a path-only check and the user_id segment is a long
    random token, so cross-user reads are effectively unguessable.  In a
    later auth-aware version, enforce uid match against the session here."""
    if not url:
        return ''
    prefix = '/static/uploads/builder/'
    if url.startswith(prefix):
        rel = url[len(prefix):]
        p = BUILDER_DIR / rel
        if p.exists():
            ext  = p.suffix.lower().lstrip('.')
            mime = 'image/jpeg' if ext in ('jpg', 'jpeg') else f'image/{ext}'
            return f'data:{mime};base64,' + base64.b64encode(p.read_bytes()).decode()
    return ''


def _classify_clothing(name: str, desc: str) -> str:
    hay = f'{name or ""} {desc or ""}'.lower()
    import re as _re
    if _re.search(r'\b(shoe|sneaker|trainer|boot|loafer|sandal)', hay):       return 'shoes'
    if _re.search(r'\b(jacket|coat|hoodie|blazer|parka|gilet|cardigan)', hay): return 'jacket'
    if _re.search(r'\b(jeans|trouser|short|chino|pants|joggers)', hay):       return 'bottom'
    if _re.search(r'\b(belt|hat|cap|sunglass|watch|scarf|tie|bag)', hay):     return 'accessory'
    if _re.search(r'\b(t-shirt|tshirt|shirt|polo|sweater|jumper|top|tee|vest)', hay): return 'top'
    return 'top'


@app.route('/api/builder/styleme', methods=['POST'])
def builder_styleme():
    """Send the active body image + every clothing layer to the image model
    and ask it to produce a single styled try-on picture.  Result is saved
    as a tryon image so the user can keep / re-use it.
    """
    data    = request.json or {}
    body_id = (data.get('body_id') or '').strip()
    layers  = data.get('layers') or []
    if not layers:
        return jsonify({'error': 'No clothing layers on the canvas.'}), 400

    # 1) Body image
    if body_id:
        person_b64 = _read_builder_image_b64(BUILDER_BODIES, body_id)
        if not person_b64:
            return jsonify({'error': f'Body image "{body_id}" not found.'}), 404
    else:
        # Silhouette is an SVG — read directly as data URI
        sil = Path(__file__).parent / 'static' / 'img' / 'silhouette.svg'
        person_b64 = ''
        if sil.exists():
            person_b64 = 'data:image/svg+xml;base64,' + \
                base64.b64encode(sil.read_bytes()).decode()

    # 2) Layers → items[] for generate_tryon_outfit
    items = []
    for l in layers:
        url = (l.get('url') or '').strip()
        if not url: continue
        # Read pixels to data URI so the model gets the actual image bytes
        b64 = _read_url_to_b64(url) or url    # external URL fallback
        # Pull metadata from sidecar if available
        stem = url.rsplit('/', 1)[-1].rsplit('.', 1)[0]
        # Strip _nobg suffix when looking up sidecar
        meta_stem = stem[:-5] if stem.endswith('_nobg') else stem
        sidecar = BUILDER_CLOTHES / f'{meta_stem}.json'
        meta = {}
        if sidecar.exists():
            try:    meta = json.loads(sidecar.read_text(encoding='utf-8')) or {}
            except: meta = {}
        name = l.get('name') or meta.get('name') or 'item'
        item_type = (l.get('type') or meta.get('type') or
                     _classify_clothing(name, meta.get('description', '')))
        items.append({
            'name':        name,
            'type':        item_type,
            'color':       meta.get('color')  or '',
            # Hex colour sampled by the frontend from the layer's actual
            # pixels — bypasses the named-colour ambiguity ("yellow" vs
            # "mustard" vs "lemon") that confuses the image model.
            'color_hex':   (l.get('color_hex') or '').strip(),
            'fabric':      meta.get('fabric') or '',
            'description': (meta.get('description') or '').strip()[:300],
            'image_url':   b64,
        })

    # 3) Mode dispatch
    mode            = (data.get('mode') or 'generate').lower()
    prompt_override = (data.get('prompt_override') or '').strip()
    measurements    = data.get('measurements') if isinstance(data.get('measurements'), dict) else None
    # Optional model overrides + N candidates — let the user pick a
    # cheaper/faster image model from Settings, or generate multiple
    # variations to choose from.
    image_model     = (data.get('image_model')  or '').strip() or None
    vision_model    = (data.get('vision_model') or '').strip() or None
    n_candidates    = max(1, min(int(data.get('n_candidates') or 1), 4))
    pose            = (data.get('pose')         or '').strip().lower() or None

    # Cost estimate is always computed up-front so the UI can show it
    from tryon_api import estimate_tryon_cost
    cost = estimate_tryon_cost(
        len(items), with_image=(mode != 'preview'),
        n_candidates=n_candidates,
        image_model=image_model, vision_model=vision_model)

    if mode == 'preview':
        # Build the prompt + per-item descriptors but skip the image call
        try:
            from tryon_api import build_tryon_outfit_prompt
            built = build_tryon_outfit_prompt(
                person_b64=person_b64, items=items,
                measurements=measurements, vision_model=vision_model)
        except Exception as e:
            return jsonify({'error': f'prompt build failed: {e}'}), 500
        prompt_text = built.get('prompt') or ''
        if pose: prompt_text = _inject_pose(prompt_text, pose)
        return jsonify({
            'url':         '',
            'prompt':      prompt_text,
            'description': built.get('description') or '',
            'per_item':    built.get('per_item') or [],
            'cost':        cost,
            'item_count':  len(items),
            'method':      'preview',
        })

    # If a pose is requested, fold it into the prompt (when overriding)
    if pose and prompt_override:
        prompt_override = _inject_pose(prompt_override, pose)

    try:
        from tryon_api import generate_tryon_outfit
        result = generate_tryon_outfit(
            person_b64=person_b64,
            items=items,
            measurements=measurements,
            prompt_override=prompt_override or None,
            image_model=image_model,
            vision_model=vision_model,
            n_candidates=n_candidates,
        )
        # If user requested a pose without a prompt-override, splice it
        # into the auto-built prompt and regenerate (one extra call worth
        # of ground-truth context, simpler than threading it deeper).
        if pose and not prompt_override and result.get('prompt'):
            new_prompt = _inject_pose(result['prompt'], pose)
            if new_prompt != result['prompt']:
                # Re-run image-gen with the pose-augmented prompt
                from tryon_api import generate_tryon_outfit as _g
                result = _g(
                    person_b64=person_b64, items=items,
                    measurements=measurements, prompt_override=new_prompt,
                    image_model=image_model, vision_model=vision_model,
                    n_candidates=n_candidates)
                result['prompt'] = new_prompt
    except Exception as e:
        return jsonify({'error': f'image-gen failed: {e}'}), 500

    # Persist every candidate to disk (each gets its own URL the UI can
    # render in a grid, then save individually as a Look).
    cands_in = result.get('candidates') or [{
        'result_image_b64': result.get('result_image_b64') or '',
        'result_url':       result.get('result_url')      or '',
    }]
    cand_urls = []
    for c in cands_in:
        b64 = c.get('result_image_b64') or ''
        url = c.get('result_url')      or ''
        if not b64 and url and url.startswith('data:'):
            b64 = url.split(',', 1)[1]; url = ''
        if not (b64 or url):
            cand_urls.append({'url': '', 'error': c.get('error') or 'no image'})
            continue
        if b64:
            fname = f'styleme_{secrets.token_urlsafe(6)}.png'
            out   = BUILDER_TRYON / fname
            try:
                out.write_bytes(base64.b64decode(b64))
            except Exception as e:
                cand_urls.append({'url': '', 'error': f'decode failed: {e}'})
                continue
            cand_urls.append({'url': f'{_user_url_root()}/tryon/{fname}'})
        else:
            cand_urls.append({'url': url})

    success = [c for c in cand_urls if c.get('url')]
    if not success:
        return jsonify({
            'error':       result.get('note') or 'No image returned.',
            'description': result.get('description') or '',
            'prompt':      result.get('prompt') or '',
            'cost':        cost,
            'candidates':  cand_urls,
        }), 502

    return jsonify({
        # `url` = the primary (first successful) candidate, for back-compat
        'url':         success[0]['url'],
        'candidates':  cand_urls,
        'description': result.get('description') or '',
        'prompt':      result.get('prompt') or '',
        'per_item':    result.get('per_item') or [],
        'cost':        cost,
        'method':      result.get('method') or 'outfit',
        'item_count':  len(items),
    })


# ── Pose injection (front / 3-4 / side / back) ────────────────────────────
_POSE_PROMPTS = {
    'front':  'Render the subject from a FRONT-facing pose (standing, full-body, camera at eye level).',
    '3/4':    'Render the subject from a THREE-QUARTER pose (body angled ~45 degrees away from camera, head still facing forward).',
    'side':   'Render the subject from a SIDE / PROFILE pose (90 degrees, full-body silhouette visible).',
    'back':   'Render the subject from BEHIND (rear view, full-body, head tilted slightly to show some profile).',
}
def _inject_pose(prompt: str, pose: str) -> str:
    pose = (pose or '').lower().replace('-', '/')
    direction = _POSE_PROMPTS.get(pose)
    if not direction:
        return prompt
    return prompt.rstrip() + '\n\nPOSE OVERRIDE: ' + direction


# ── Models registry endpoint ──────────────────────────────────────────────
@app.route('/api/builder/models', methods=['GET'])
def builder_models_list():
    """Return the curated lists of image + vision models the UI can
    pick from in Settings.  Each entry has a price so the cost line
    can update as the user changes selection."""
    from tryon_api import IMAGE_MODELS, VISION_MODELS, DEFAULT_EDIT_MODEL, DEFAULT_VISION_MODEL
    return jsonify({
        'image_models':         IMAGE_MODELS,
        'vision_models':        VISION_MODELS,
        'default_image_model':  DEFAULT_EDIT_MODEL,
        'default_vision_model': DEFAULT_VISION_MODEL,
    })


# ── Refine an AI try-on result ────────────────────────────────────────────
@app.route('/api/builder/styleme/refine', methods=['POST'])
def builder_styleme_refine():
    """Take an existing AI try-on image + a free-text refinement prompt
    and produce a new variation.  Skips the per-item vision pass entirely
    (the source image already carries colour/style), so it's cheap and
    fast — typically just one image-gen call."""
    data = request.json or {}
    src_url   = (data.get('source_url') or '').strip()
    refine_p  = (data.get('prompt')     or '').strip()
    image_model  = (data.get('image_model')  or '').strip() or None
    n_candidates = max(1, min(int(data.get('n_candidates') or 1), 4))
    if not src_url:
        return jsonify({'error': 'source_url required'}), 400
    if not refine_p:
        return jsonify({'error': 'prompt required'}), 400

    src_b64 = _read_url_to_b64(src_url)
    if not src_b64:
        return jsonify({'error': f'source_url not a builder file: {src_url}'}), 400

    full_prompt = (
        'Refine the supplied photorealistic try-on image with this change: '
        f'"{refine_p}". '
        'Preserve the person, the pose, and every other detail of the image '
        'unless the change above explicitly asks for it. Output ONLY the new '
        'photo — no annotations, no text, no swatches.'
    )
    try:
        from tryon_api import _generate_image, _run_image_n, estimate_tryon_cost
        cands = _run_image_n(full_prompt, image_model, [src_b64], n_candidates)
    except Exception as e:
        return jsonify({'error': f'image-gen failed: {e}'}), 500

    cost = estimate_tryon_cost(0, with_image=True,
                               n_candidates=n_candidates, image_model=image_model)
    cand_urls = []
    for c in cands:
        b64 = c.get('result_image_b64') or ''
        url = c.get('result_url')      or ''
        if not b64 and url and url.startswith('data:'):
            b64 = url.split(',', 1)[1]; url = ''
        if not (b64 or url):
            cand_urls.append({'url': '', 'error': c.get('error') or 'no image'}); continue
        if b64:
            fname = f'refine_{secrets.token_urlsafe(6)}.png'
            try:
                (BUILDER_TRYON / fname).write_bytes(base64.b64decode(b64))
            except Exception as e:
                cand_urls.append({'url': '', 'error': f'decode failed: {e}'}); continue
            cand_urls.append({'url': f'{_user_url_root()}/tryon/{fname}'})
        else:
            cand_urls.append({'url': url})
    success = [c for c in cand_urls if c.get('url')]
    if not success:
        return jsonify({'error': 'no image returned', 'candidates': cand_urls,
                        'cost': cost, 'prompt': full_prompt}), 502
    return jsonify({
        'url':         success[0]['url'],
        'candidates':  cand_urls,
        'prompt':      full_prompt,
        'cost':        cost,
    })


@app.route('/api/builder/looks/<stem>', methods=['GET'])
def builder_looks_get(stem):
    """Return the editable layer config for a saved look so the frontend
    can restore the composition (body + clothing layers) onto the canvas."""
    cfg = BUILDER_LOOKS / f'{stem}.json'
    if not cfg.exists():
        return jsonify({'error': 'no editable layer data for this look'}), 404
    try:
        data = json.loads(cfg.read_text(encoding='utf-8'))
    except Exception as e:
        return jsonify({'error': f'corrupt look config: {e}'}), 500
    return jsonify(data)


@app.route('/api/builder/looks/<stem>', methods=['DELETE'])
def builder_looks_delete(stem):
    deleted = _delete_by_stem(BUILDER_LOOKS, stem)
    cfg = BUILDER_LOOKS / f'{stem}.json'
    if cfg.exists():
        cfg.unlink()
    return jsonify({'ok': deleted})


@app.route('/api/health/openrouter', methods=['GET'])
def api_health_openrouter():
    """Quick liveness check for the OpenRouter API key + the configured
    image-edit model.  Frontend calls this on page load so we can show a
    big red banner the moment the key is bad — no more diagnosing via
    "BG removal failed 6/6"."""
    key = os.environ.get('OPENROUTER_API_KEY', '')
    if not key:
        return jsonify({
            'ok':       False,
            'reason':   'OPENROUTER_API_KEY is not set in .env',
            'fix':      'Add a key from https://openrouter.ai/settings/keys',
        }), 200
    try:
        r = http_req.get(
            'https://openrouter.ai/api/v1/auth/key',
            headers={'Authorization': f'Bearer {key}'},
            timeout=10,
        )
    except Exception as e:
        return jsonify({
            'ok':     False,
            'reason': f'network error contacting OpenRouter: {e}',
        }), 200
    if r.status_code == 200:
        try:
            info = r.json().get('data', {}) or {}
        except Exception:
            info = {}
        return jsonify({
            'ok':              True,
            'key_prefix':      key[:10] + '…' + key[-4:] if len(key) > 14 else '(short)',
            'rate_limit':      info.get('rate_limit'),
            'usage':           info.get('usage'),
            'limit_remaining': info.get('limit_remaining'),
        })
    return jsonify({
        'ok':         False,
        'status':     r.status_code,
        'key_prefix': key[:10] + '…' + key[-4:] if len(key) > 14 else '(short)',
        'reason':     r.text[:300],
        'fix':        ('Get a new key at https://openrouter.ai/settings/keys, '
                       'replace OPENROUTER_API_KEY in .env, restart Flask.'),
    }), 200


@app.route('/api/proxy-image')
def proxy_image():
    """Proxy a remote image through the server so Three.js can load it without CORS issues."""
    url = request.args.get('url', '').strip()
    if not url or not url.startswith('http'):
        return '', 400
    try:
        r = http_req.get(url, timeout=10, headers={'User-Agent': 'Mozilla/5.0'}, stream=True)
        content_type = r.headers.get('Content-Type', 'image/jpeg')
        return Response(
            r.content,
            status=200,
            headers={
                'Content-Type': content_type,
                'Access-Control-Allow-Origin': '*',
                'Cache-Control': 'max-age=3600',
            },
        )
    except Exception:
        return '', 502


if __name__ == '__main__':
    # Use the watchdog reloader when available — it shuts the dev server down
    # cleanly on file changes (the default 'stat' reloader on Windows leaks a
    # background thread that throws WinError 10038 on every reload).
    try:
        import watchdog  # noqa: F401
        app.run(debug=True, reloader_type='watchdog')
    except ImportError:
        app.run(debug=True)
