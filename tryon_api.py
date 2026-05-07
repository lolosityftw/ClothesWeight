"""
tryon_api.py — AI virtual try-on + product-page parsing via OpenRouter

Try-on flows:
  - Mannequin:   describe clothing → text-prompt image generation
  - Photo:       describe BOTH person and clothing → image generation
  - Outfit:      describe each garment → composite generation
  - 360°:        N angled mannequin shots → N parallel try-ons

Background removal (remove_background):
  Uses Nano Banana 2 to extract just the subject and discard the
  background.  Used to clean person photos before storing them.

Product parsing fallback (ai_parse_product):
  When the standard HTML scraper fails to find a name or price, we send a
  cleaned text dump of the page to the chat model and ask for JSON.
"""
import os
import json
import base64
import logging
import re
from concurrent.futures import ThreadPoolExecutor
import requests as http_requests
from openai import OpenAI

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
log = logging.getLogger('tryon')

OPENROUTER_BASE = 'https://openrouter.ai/api/v1'

# ── Model defaults (all overridable from the client via settings) ───────────
# Vision  — describes garments and people from photos (chat completions API)
DEFAULT_VISION_MODEL = 'google/gemini-2.5-flash-preview'
# Image generation — pure text → image.  Google's Nano Banana 2.
DEFAULT_IMAGE_MODEL  = 'google/nano-banana-2'
# Image editing — image(s) + text → image.  Drives every try-on flow we have
# (mannequin, photo, 360°, outfit) since they all start from a base image.
DEFAULT_EDIT_MODEL   = 'google/gemini-3.1-flash-image-preview'
# Cheap text-only model used by ai_parse_product to extract product fields.
DEFAULT_PARSE_MODEL  = os.environ.get('OPENROUTER_PARSE_MODEL', 'google/gemini-2.5-flash-preview')
# Deep / last-resort parser — receives a much larger HTML window when the
# cheap parse can't find sizes/fabric/etc.  Higher capability + bigger
# context = catches awkward layouts the cheap pass misses.
DEFAULT_DEEP_PARSE_MODEL = os.environ.get('OPENROUTER_DEEP_PARSE_MODEL',
                                          'google/gemini-3-flash-preview')


def _client() -> OpenAI:
    return OpenAI(
        api_key=os.environ['OPENROUTER_API_KEY'],
        base_url=OPENROUTER_BASE,
    )


# ── Body context builder ─────────────────────────────────────────────────────

def _build_body_context(m: dict) -> str:
    """Convert measurements dict → concise natural-language string for AI prompts."""
    if not m:
        return ''
    parts = []
    for key, label in [('height', 'height'), ('weight', 'weight'),
                       ('chest', 'chest'), ('waist', 'waist'), ('hips', 'hips'),
                       ('thigh', 'thigh'), ('neck', 'neck')]:
        val = m.get(key)
        if val:
            unit = 'kg' if key == 'weight' else 'cm'
            parts.append(f'{label} {val}{unit}')

    # Body shape
    body_type = ''
    try:
        w = float(m.get('waist') or 0)
        c = float(m.get('chest') or 0)
        h = float(m.get('hips') or 0)
        if w and c and h:
            if w >= c and w >= h:
                body_type = 'apple-shaped (waist is the widest point)'
            elif h > c * 1.05 and h > w * 1.05:
                body_type = 'pear-shaped (hips wider than chest)'
            elif c > h * 1.05 and c > w * 1.05:
                body_type = 'inverted triangle (broad chest/shoulders)'
            else:
                body_type = 'rectangular build'
    except (TypeError, ValueError):
        pass

    # Estimated UK size from the larger of chest/waist
    size_label = ''
    try:
        chest_cm = float(m.get('chest') or 0)
        waist_cm = float(m.get('waist') or 0)
        ref = max(chest_cm, waist_cm)
        thresholds = [
            (160, '8XL+'), (152, '7XL'), (144, '6XL'), (136, '5XL'),
            (128, '4XL'), (120, 'XXXL'), (112, 'XXL'), (104, 'XL'),
            (96, 'L'), (88, 'M'),
        ]
        for threshold, label in thresholds:
            if ref >= threshold:
                size_label = f'UK approx. {label}'
                break
        if not size_label:
            size_label = 'UK approx. S'
    except (TypeError, ValueError):
        pass

    context = 'Wearer measurements: ' + ', '.join(parts) + '.'
    if body_type:
        context += f' Body type: {body_type}.'
    if size_label:
        context += f' {size_label}.'
    return context


# ── Clothing vision analysis ──────────────────────────────────────────────────

def analyze_clothing(clothing_image_url: str, measurements: dict = None,
                     vision_model: str = None) -> str:
    """Describe a clothing item, optionally noting fit for this body type."""
    client = _client()
    model  = vision_model or DEFAULT_VISION_MODEL
    body_ctx = _build_body_context(measurements)

    fit_note = (
        f' The garment will be worn by: {body_ctx} '
        'Note how it is likely to fit this body type (where snug, where loose).'
    ) if body_ctx else ''

    resp = client.chat.completions.create(
        model=model,
        messages=[{
            'role': 'user',
            'content': [
                {'type': 'image_url', 'image_url': {'url': clothing_image_url}},
                {'type': 'text', 'text': (
                    'Describe this clothing item for a virtual try-on system. '
                    'START with the precise colour: name the dominant hue plus '
                    'a hex-style estimate (e.g. "lemon yellow ~#F4E04C"). Then '
                    'cover: garment type, fabric texture, collar/sleeve/hem '
                    'style, any patterns or logos, overall fit profile '
                    f'(slim/regular/relaxed).{fit_note} '
                    'Do NOT say "neutral" or "earth-toned" — be specific. '
                    '4–6 sentences.'
                )},
            ],
        }],
        max_tokens=500,
    )
    return resp.choices[0].message.content.strip()


# ── Shared image-generation helper ────────────────────────────────────────────

def _as_data_uri(img: str) -> str:
    """Normalise a bare base64 string or http(s)/data URI to a usable URL."""
    if not img:
        return ''
    if img.startswith(('http://', 'https://', 'data:')):
        return img
    # Bare base64 — assume PNG
    return f'data:image/png;base64,{img}'


def _extract_image_from_chat(msg) -> tuple:
    """Pull (b64, url) out of a chat-completions response.  Gemini-style
    image-output models return image data either in `message.images` or
    embedded inside `message.content` as image_url parts."""
    result_b64 = ''
    result_url = ''

    images = getattr(msg, 'images', None) or []
    for it in images:
        url = ''
        if isinstance(it, dict):
            url = (it.get('image_url') or {}).get('url') or it.get('url') or ''
        else:
            iu = getattr(it, 'image_url', None)
            url = getattr(iu, 'url', '') if iu else getattr(it, 'url', '') or ''
        if url:
            if url.startswith('data:'):
                result_b64 = url.split(',', 1)[1]
            else:
                result_url = url
            break

    if not result_b64 and not result_url:
        content = msg.content if isinstance(msg.content, list) else []
        for it in content:
            if isinstance(it, dict) and it.get('type') in ('image_url', 'output_image'):
                url = (it.get('image_url') or {}).get('url', '') or it.get('url', '')
                if url:
                    if url.startswith('data:'):
                        result_b64 = url.split(',', 1)[1]
                    else:
                        result_url = url
                    break
    return result_b64, result_url


def _generate_image(prompt: str, image_model: str = None,
                    input_images: list = None) -> dict:
    """Generate an image.  When `input_images` (list of data URIs / URLs /
    bare base64) is non-empty, uses the chat-completions modality with
    image inputs (true image-to-image / editing) and the edit-capable
    DEFAULT_EDIT_MODEL.  Without input images, falls back to text→image
    via the images.generate API and DEFAULT_IMAGE_MODEL.

    Returns { result_image_b64, result_url, method, model }.  When the
    response contains no image (model returned text-only, etc.) the dict
    also carries `note` and `_raw_response_summary` so the caller / UI
    can show a clear error rather than failing silently."""
    client = _client()
    inputs = [_as_data_uri(i) for i in (input_images or []) if i]

    if inputs:
        model = image_model or DEFAULT_EDIT_MODEL
        content = [{'type': 'image_url', 'image_url': {'url': u}} for u in inputs]
        content.append({'type': 'text', 'text': prompt})
        log.info('img2img call: model=%s n_inputs=%d prompt=%r',
                 model, len(inputs), prompt[:120])
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{'role': 'user', 'content': content}],
                modalities=['image', 'text'],
            )
        except Exception as e:
            log.exception('img2img call FAILED: %s', e)
            return {'result_image_b64': '', 'result_url': '',
                    'method': 'image_to_image', 'model': model,
                    'note': f'API error: {type(e).__name__}: {e}'}

        msg = resp.choices[0].message
        result_b64, result_url = _extract_image_from_chat(msg)
        if result_url and not result_b64:
            try:
                raw = http_requests.get(result_url, timeout=30).content
                result_b64 = base64.b64encode(raw).decode()
            except Exception as e:
                log.warning('failed to fetch result_url %s: %s', result_url, e)

        out = {'result_image_b64': result_b64, 'result_url': result_url,
               'method': 'image_to_image', 'model': model}
        if not result_b64 and not result_url:
            text_content = (getattr(msg, 'content', None) or '') if isinstance(getattr(msg, 'content', None), str) else ''
            summary = _summarise_response(resp)
            log.warning('img2img returned NO IMAGE.  model=%s  text=%r  summary=%r',
                        model, text_content[:200], summary)
            out['note'] = (
                f'{model} returned no image data.  '
                + (f'Model said: {text_content[:300]}' if text_content
                   else 'Empty response.  This usually means the model is text-only or '
                        'the chosen model does not support image-output via OpenRouter.  '
                        'Switch image_model in Settings to a Nano Banana / Gemini Flash Image variant.'))
            out['_raw_response_summary'] = summary
        else:
            log.info('img2img OK: model=%s b64_len=%d url=%s',
                     model, len(result_b64), result_url[:80])
        return out

    # Pure text-to-image
    model = image_model or DEFAULT_IMAGE_MODEL
    log.info('text2img call: model=%s prompt=%r', model, prompt[:120])
    try:
        resp = client.images.generate(model=model, prompt=prompt, n=1, size='1024x1024')
    except Exception as e:
        log.exception('text2img call FAILED: %s', e)
        return {'result_image_b64': '', 'result_url': '',
                'method': 'image_generation', 'model': model,
                'note': f'API error: {type(e).__name__}: {e}'}

    item       = resp.data[0]
    result_url = getattr(item, 'url',       None) or ''
    result_b64 = getattr(item, 'b64_json',  None) or ''
    if result_url and not result_b64:
        try:
            raw = http_requests.get(result_url, timeout=30).content
            result_b64 = base64.b64encode(raw).decode()
        except Exception as e:
            log.warning('failed to fetch result_url %s: %s', result_url, e)
    out = {'result_image_b64': result_b64, 'result_url': result_url,
           'method': 'image_generation', 'model': model}
    if not result_b64 and not result_url:
        log.warning('text2img returned NO IMAGE.  model=%s', model)
        out['note'] = f'{model} returned no image data — see server logs.'
    return out


def _summarise_response(resp) -> dict:
    """Pull a small JSON-friendly summary out of an OpenAI/OpenRouter
    chat-completion response so we can surface it in error notes."""
    summary = {'choices': [], 'usage': None, 'model': getattr(resp, 'model', None)}
    try:
        for ch in (resp.choices or []):
            msg = ch.message
            content = msg.content
            if isinstance(content, list):
                content_kinds = [it.get('type') for it in content if isinstance(it, dict)]
            elif isinstance(content, str):
                content_kinds = ['text(' + str(len(content)) + 'ch)']
            else:
                content_kinds = [type(content).__name__]
            summary['choices'].append({
                'finish_reason': getattr(ch, 'finish_reason', None),
                'content_kinds': content_kinds,
                'has_images_field': bool(getattr(msg, 'images', None)),
            })
        if getattr(resp, 'usage', None):
            u = resp.usage
            summary['usage'] = {
                'prompt_tokens':     getattr(u, 'prompt_tokens', None),
                'completion_tokens': getattr(u, 'completion_tokens', None),
                'total_tokens':      getattr(u, 'total_tokens', None),
            }
    except Exception as e:
        summary['_summary_error'] = str(e)
    return summary


# ── Background removal ─────────────────────────────────────────────────────

def remove_background(image_uri_or_b64: str, image_model: str = None) -> dict:
    """Send an image to the edit-capable model with an instruction to
    isolate the subject and remove the background.  Returns the same shape
    as `_generate_image` so callers can treat it uniformly."""
    if not image_uri_or_b64:
        return {'result_image_b64': '', 'result_url': '', 'note': 'no image supplied'}
    prompt = (
        'Remove the entire background from this image.  Keep the person '
        '(or main subject) intact with sharp edges and natural detail.  '
        'Replace the background with solid white (#FFFFFF).  Output a '
        'high-quality PNG of just the subject on a clean white background.'
    )
    return _generate_image(prompt, image_model=image_model,
                           input_images=[image_uri_or_b64])


# ── Mannequin try-on ──────────────────────────────────────────────────────────

def generate_tryon(person_image_b64: str, clothing_image_url: str,
                   clothing_description: str = '', measurements: dict = None,
                   vision_model: str = None, image_model: str = None) -> dict:
    """
    AI try-on for the 3-D mannequin render (or any person image).

    1. Describe the clothing via vision model (with body context if supplied).
    2. Generate try-on image incorporating body measurements.
    """
    body_ctx = _build_body_context(measurements)

    if not clothing_description and clothing_image_url:
        try:
            clothing_description = analyze_clothing(
                clothing_image_url, measurements, vision_model)
        except Exception:
            clothing_description = 'the clothing item shown'

    body_section = (
        f'The wearer has: {body_ctx} '
        'Accurately represent this body shape and proportions — '
        'show how the clothing fits someone of these exact dimensions. '
    ) if body_ctx else ''

    prompt = (
        'Photorealistic virtual fashion try-on. '
        f'{body_section}'
        f'Dress the person in: {clothing_description}. '
        'Use the first input image as the body / pose reference and the '
        'second (if present) as the garment reference.  Preserve the body '
        'proportions exactly.  Show realistic fabric drape and fit. '
        'Plain light-grey studio background. Full-body front-facing shot.'
    )

    # Image-to-image when we have a mannequin render — much better fidelity
    # than text-only generation
    inputs = []
    if person_image_b64: inputs.append(person_image_b64)
    if clothing_image_url: inputs.append(clothing_image_url)

    try:
        result = _generate_image(prompt, image_model, input_images=inputs)
        # _generate_image may already have set a note (empty image, API error)
        return {**result, 'description': clothing_description, 'body_context': body_ctx}
    except Exception as e:
        log.exception('generate_tryon failed: %s', e)
        return {
            'result_image_b64': '', 'result_url': '',
            'description': clothing_description,
            'method': 'description_only',
            'body_context': body_ctx,
            'note': (
                f'Image generation unavailable ({type(e).__name__}: {e}). '
                'Clothing description is shown below.  Ensure your OpenRouter '
                'account has access to the chosen image model.'
            ),
        }


# ── Multi-item outfit try-on ─────────────────────────────────────────────────

def _hex_to_name(hex_str: str) -> str:
    """Convert "#RRGGBB" to a human-readable colour name via HSL — the
    image model gets BOTH a precise hex and a verbal fallback so it can
    cross-check ("yellow #F4E04C" is much harder to drift than "yellow"
    alone).
    """
    try:
        h = hex_str.lstrip('#')
        r = int(h[0:2], 16); g = int(h[2:4], 16); b = int(h[4:6], 16)
    except Exception:
        return ''
    rf, gf, bf = r / 255, g / 255, b / 255
    mx, mn = max(rf, gf, bf), min(rf, gf, bf)
    L = (mx + mn) / 2
    d = mx - mn
    if d < 1e-6:
        S = 0.0; H = 0.0
    else:
        S = d / (1 - abs(2 * L - 1)) if L not in (0, 1) else 0.0
        if   mx == rf: H = ((gf - bf) / d) % 6
        elif mx == gf: H = ((bf - rf) / d) + 2
        else:          H = ((rf - gf) / d) + 4
        H *= 60   # degrees, 0..360

    # Achromatic / very low saturation → grey scale
    if S < 0.12:
        if L < 0.10: return 'near-black'
        if L > 0.92: return 'near-white'
        if L > 0.78: return 'light grey'
        if L < 0.30: return 'dark grey'
        return 'mid grey'

    # Desaturated warm tones in the orange/yellow hue range read as
    # neutrals (beige / tan / taupe), not as their saturated cousins.
    # This is what trips up "is the trouser khaki or olive?" queries.
    if S < 0.55 and 15 <= H <= 65:
        if L > 0.78: return 'cream'
        if L > 0.65: return 'beige'
        if L > 0.45: return 'tan'
        return 'brown'

    # Saturated colours — name by hue band, then qualify by lightness
    qual_dark  = L < 0.30
    qual_light = L > 0.78
    if   H < 15 or H >= 345: base = 'red'
    elif H < 40:             base = 'orange'
    elif H < 60:             base = 'yellow'
    elif H < 85:             base = 'lime green'
    elif H < 170:            base = 'green'
    elif H < 200:            base = 'teal'
    elif H < 245:            base = 'blue'
    elif H < 285:            base = 'purple'
    elif H < 325:            base = 'magenta'
    else:                    base = 'pink'

    # Useful named variants
    if base == 'red'    and qual_dark:  return 'maroon'
    if base == 'orange' and qual_dark:  return 'rust brown'
    if base == 'orange' and L > 0.7 and S < 0.6: return 'peach'
    if base == 'yellow' and qual_dark:  return 'mustard'
    if base == 'yellow' and qual_light: return 'lemon yellow'
    if base == 'green'  and qual_dark:  return 'forest green'
    if base == 'green'  and S < 0.4:    return 'sage green'
    if base == 'blue'   and qual_dark:  return 'navy'
    if base == 'blue'   and qual_light: return 'sky blue'
    if base == 'purple' and qual_dark:  return 'indigo'
    if base == 'pink'   and qual_dark:  return 'plum'
    return base


def build_tryon_outfit_prompt(person_b64: str, items: list, measurements: dict = None,
                              vision_model: str = None) -> dict:
    """Run the per-item vision describes and assemble the final image-gen
    prompt — but DO NOT call the image model.  Lets the UI show the user
    what we're about to send (and let them edit it) before paying for
    the image-generation call.

    Returns { prompt, description, per_item, body_context }.
    """
    if not items:
        return {'error': 'No items selected', 'prompt': '', 'per_item': []}
    body_ctx = _build_body_context(measurements)

    per_item = []
    desc_lines = []
    colour_lines = []
    for idx, it in enumerate(items, start=1):
        type_label = (it.get('type') or 'item').upper()
        bits = []
        if it.get('name'):     bits.append(it['name'])
        if it.get('color'):    bits.append(f"named colour: {it['color']}")
        if it.get('fabric'):   bits.append(f"fabric: {it['fabric']}")
        if it.get('size'):     bits.append(f"size: {it['size']}")
        if it.get('description'): bits.append(it['description'])

        hex_str = (it.get('color_hex') or '').strip()
        hex_name = _hex_to_name(hex_str) if hex_str else ''
        if hex_str:
            colour_lines.append(f'  • {type_label}: keep colour {hex_str}'
                                + (f' ({hex_name})' if hex_name else ''))

        vis = ''
        if it.get('image_url'):
            try:
                vis = analyze_clothing(it['image_url'], measurements, vision_model)
                if vis: bits.append(vis)
            except Exception:
                pass

        line = f'{type_label} (input image #{idx + 1}): ' + ' — '.join([b for b in bits if b])
        desc_lines.append(line)
        per_item.append({
            'index':       idx,
            'type':        type_label.lower(),
            'name':        it.get('name', ''),
            'color':       it.get('color', ''),
            'color_hex':   hex_str,
            'color_name':  hex_name,
            'fabric':      it.get('fabric', ''),
            'description': it.get('description', ''),
            'vision':      vis,
        })

    combined = '\n'.join(desc_lines)
    person_section = ''
    if person_b64:
        person_section = (
            'INPUT IMAGE #1 is the person and pose to dress. Preserve the '
            "person's body proportions, face, hair, skin tone, and stance "
            'EXACTLY — do not restyle the person, only add the clothing.\n'
        )
    elif body_ctx:
        person_section = f'The wearer has: {body_ctx}\n'

    colour_block = ''
    if colour_lines:
        colour_block = (
            '\nHARD COLOUR CONSTRAINTS — match these hex codes exactly. '
            'Do NOT re-tint, re-saturate, or substitute similar colours:\n'
            + '\n'.join(colour_lines) + '\n'
        )

    prompt = (
        'Photorealistic virtual fashion try-on photograph.\n'
        f'{person_section}'
        'Subsequent input images are the individual garments to put on the person, in '
        'numbered order. Each garment image is the AUTHORITATIVE colour '
        'reference for that garment — copy its exact hue, saturation, and '
        'value onto the rendered version.\n\n'
        'Garments:\n'
        f'{combined}\n'
        f'{colour_block}'
        '\nLayer the garments in natural order (jacket over shirt over '
        'trousers, shoes outermost). Realistic fabric drape, natural fit, '
        'no logo invention. Plain studio background, full-body front-facing '
        'shot, soft even lighting. Output ONLY the styled photo of the '
        'person — no collage, no annotations, no swatches.'
    )
    return {
        'prompt':       prompt,
        'description':  combined,
        'per_item':     per_item,
        'body_context': body_ctx,
    }


# Coarse per-call cost estimates (USD per call).  Curated list of OpenRouter
# image-edit models that work for try-on (multi-image input + image output).
# Prices are upper-bound from OpenRouter's public pricing so the UI never
# under-promises; the user can pick whichever fits their budget.
IMAGE_MODELS = [
    {
        'id':         'google/gemini-3.1-flash-image-preview',
        'name':       'Gemini 3.1 Flash Image (preview)',
        'price_usd':  0.040,
        'notes':      'Default. Best quality on multi-image edits.',
        'recommended': True,
    },
    {
        'id':         'google/gemini-2.5-flash-image-preview',
        'name':       'Gemini 2.5 Flash Image (Nano Banana 2)',
        'price_usd':  0.040,
        'notes':      'Older but stable.',
    },
    {
        'id':         'google/gemini-2.5-flash-image',
        'name':       'Gemini 2.5 Flash Image (GA)',
        'price_usd':  0.030,
        'notes':      'Cheaper general-availability variant.',
    },
    {
        'id':         'black-forest-labs/flux-kontext-pro',
        'name':       'FLUX Kontext Pro',
        'price_usd':  0.050,
        'notes':      'Strong colour preservation; sometimes slow.',
    },
]
VISION_MODELS = [
    {
        'id':         'google/gemini-2.5-flash-preview',
        'name':       'Gemini 2.5 Flash (preview)',
        'price_usd':  0.0015,
        'notes':      'Default. Fast garment descriptions.',
        'recommended': True,
    },
    {
        'id':         'google/gemini-2.5-flash',
        'name':       'Gemini 2.5 Flash (GA)',
        'price_usd':  0.0010,
        'notes':      'Cheaper GA variant.',
    },
    {
        'id':         'openai/gpt-4o-mini',
        'name':       'GPT-4o mini',
        'price_usd':  0.0020,
        'notes':      'Slightly more verbose descriptions.',
    },
]
# Fallback price when an unknown model id is used (so we never crash on cost
# computation, just over-estimate slightly).
FALLBACK_IMAGE_USD  = 0.050
FALLBACK_VISION_USD = 0.0020


def _model_price(models: list, model_id: str, fallback: float) -> float:
    if not model_id:
        return fallback
    for m in models:
        if m['id'] == model_id:
            return m['price_usd']
    return fallback


def estimate_tryon_cost(item_count: int, with_image: bool = True,
                        n_candidates: int = 1,
                        image_model: str = None,
                        vision_model: str = None) -> dict:
    """Return a tiny dict the UI can show before kicking off a paid call.
    `n_candidates` multiplies the image-gen portion (vision describes are
    cached + only done once per call regardless of how many candidates)."""
    n = max(1, int(n_candidates or 1))
    v_unit = _model_price(VISION_MODELS, vision_model, FALLBACK_VISION_USD)
    i_unit = _model_price(IMAGE_MODELS,  image_model,  FALLBACK_IMAGE_USD)
    vision = item_count * v_unit
    image  = (i_unit * n) if with_image else 0.0
    total  = vision + image
    return {
        'vision_usd':  round(vision, 4),
        'image_usd':   round(image,  4),
        'total_usd':   round(total,  4),
        'n':           n,
        'image_unit':  i_unit,
        'vision_unit': v_unit,
        'breakdown': (
            f'Vision × {item_count} ≈ ${vision:.3f} + '
            f'image × {n} ≈ ${image:.3f}' if with_image else
            f'Vision × {item_count} ≈ ${vision:.3f} (preview, no image)'
        ),
    }


# Kept for backwards compat in case anything imports them directly
COST_VISION_PER_ITEM  = FALLBACK_VISION_USD
COST_IMAGE_GENERATION = FALLBACK_IMAGE_USD


def _run_image_n(prompt: str, image_model: str, inputs: list, n: int = 1) -> list:
    """Call _generate_image N times and return a list of result dicts.
    Each call is independent so the model sees the same prompt + inputs
    but generates a fresh sample.  Failed calls are kept in the list with
    `error` populated so the UI can show partial results."""
    n = max(1, int(n or 1))
    out = []
    for _ in range(n):
        try:
            r = _generate_image(prompt, image_model, input_images=inputs)
        except Exception as e:
            r = {'result_image_b64': '', 'result_url': '',
                 'error': f'{type(e).__name__}: {e}'}
        out.append(r)
    return out


def generate_tryon_outfit(person_b64: str, items: list, measurements: dict = None,
                          vision_model: str = None, image_model: str = None,
                          prompt_override: str = None,
                          n_candidates: int = 1) -> dict:
    """
    Generate a try-on showing the person wearing multiple garments at once
    (e.g. shirt + jeans + jacket).

    `items` is a list of dicts: { name, type, color, color_hex, fabric, size,
    image_url, description }.  When `color_hex` is supplied (a "#RRGGBB"
    sampled from the actual pixels of the garment) it is used as a HARD
    colour constraint in the prompt — this is the most reliable way to
    stop the image model from drifting yellow → green, beige → blue, etc.

    `prompt_override`: when supplied, skip the vision-describe pass and
    send the override verbatim to the image model. Used by the UI when
    the user has previewed and tweaked the auto-built prompt.

    Returns the usual image-result dict PLUS `prompt` and `per_item` so
    callers can show the user exactly what was sent.
    """
    if not items:
        return {'error': 'No items selected'}

    body_ctx = _build_body_context(measurements)

    # Caller supplied an edited prompt — skip vision + assembly entirely
    # and use it verbatim.  Saves the per-item vision cost too.
    if prompt_override and prompt_override.strip():
        inputs = []
        if person_b64: inputs.append(person_b64)
        for it in items:
            if it.get('image_url'): inputs.append(it['image_url'])
        cands = _run_image_n(prompt_override, image_model, inputs, n_candidates)
        primary = cands[0] if cands else {'result_image_b64': '', 'result_url': ''}
        out = {
            **primary,
            'description':  '(prompt override — vision describes skipped)',
            'prompt':       prompt_override,
            'per_item':     [],
            'body_context': body_ctx,
            'method':       'outfit_override',
        }
        if n_candidates and n_candidates > 1:
            out['candidates'] = cands
        return out

    # Per-item description blocks.  Colour is FRONT-LOADED so the model
    # treats it as a primary constraint, not a footnote.
    per_item = []
    desc_lines = []
    colour_lines = []
    for idx, it in enumerate(items, start=1):
        type_label = (it.get('type') or 'item').upper()
        bits = []
        if it.get('name'):     bits.append(it['name'])
        if it.get('color'):    bits.append(f"named colour: {it['color']}")
        if it.get('fabric'):   bits.append(f"fabric: {it['fabric']}")
        if it.get('size'):     bits.append(f"size: {it['size']}")
        if it.get('description'): bits.append(it['description'])

        # Pixel-sampled colour gets its own line — the image model treats
        # explicit hex codes more reliably than colour adjectives.
        hex_str = (it.get('color_hex') or '').strip()
        hex_name = _hex_to_name(hex_str) if hex_str else ''
        if hex_str:
            colour_lines.append(f'  • {type_label}: keep colour {hex_str}'
                                + (f' ({hex_name})' if hex_name else ''))

        # Vision describe (gives shape/style/fabric — colour is locked by hex above)
        vis = ''
        if it.get('image_url'):
            try:
                vis = analyze_clothing(it['image_url'], measurements, vision_model)
                if vis: bits.append(vis)
            except Exception:
                pass

        line = f'{type_label} (input image #{idx + 1}): ' + ' — '.join([b for b in bits if b])
        desc_lines.append(line)
        per_item.append({
            'index':       idx,
            'type':        type_label.lower(),
            'name':        it.get('name', ''),
            'color':       it.get('color', ''),
            'color_hex':   hex_str,
            'color_name':  hex_name,
            'fabric':      it.get('fabric', ''),
            'description': it.get('description', ''),
            'vision':      vis,
        })

    combined = '\n'.join(desc_lines)

    person_section = ''
    if person_b64:
        person_section = (
            'INPUT IMAGE #1 is the person and pose to dress. Preserve the '
            "person's body proportions, face, hair, skin tone, and stance "
            'EXACTLY — do not restyle the person, only add the clothing.\n'
        )
    elif body_ctx:
        person_section = f'The wearer has: {body_ctx}\n'

    colour_block = ''
    if colour_lines:
        colour_block = (
            '\nHARD COLOUR CONSTRAINTS — match these hex codes exactly. '
            'Do NOT re-tint, re-saturate, or substitute similar colours:\n'
            + '\n'.join(colour_lines) + '\n'
        )

    prompt = (
        'Photorealistic virtual fashion try-on photograph.\n'
        f'{person_section}'
        'Subsequent input images are the individual garments to put on the person, in '
        'numbered order. Each garment image is the AUTHORITATIVE colour '
        'reference for that garment — copy its exact hue, saturation, and '
        'value onto the rendered version.\n\n'
        'Garments:\n'
        f'{combined}\n'
        f'{colour_block}'
        '\nLayer the garments in natural order (jacket over shirt over '
        'trousers, shoes outermost). Realistic fabric drape, natural fit, '
        'no logo invention. Plain studio background, full-body front-facing '
        'shot, soft even lighting. Output ONLY the styled photo of the '
        'person — no collage, no annotations, no swatches.'
    )

    inputs = []
    if person_b64: inputs.append(person_b64)
    for it in items:
        if it.get('image_url'): inputs.append(it['image_url'])

    cands = _run_image_n(prompt, image_model, inputs, n_candidates)
    primary = cands[0] if cands else {'result_image_b64': '', 'result_url': ''}
    out = {
        **primary,
        'description':  combined,
        'prompt':       prompt,
        'per_item':     per_item,
        'body_context': body_ctx,
        'method':       'outfit',
    }
    if n_candidates and n_candidates > 1:
        out['candidates'] = cands
    return out


# ── Photo try-on ──────────────────────────────────────────────────────────────

def generate_tryon_photo(person_b64: str, clothing_image_url: str,
                         measurements: dict = None,
                         vision_model: str = None, image_model: str = None) -> dict:
    """
    Enhanced photo try-on:
    Sends BOTH the person photo and clothing image to the vision model so
    the AI understands the actual person's proportions before generating.
    """
    client   = _client()
    body_ctx = _build_body_context(measurements)

    # Step 1: Vision analysis of both person + clothing together
    vision_description = ''
    try:
        resp = client.chat.completions.create(
            model=vision_model or DEFAULT_VISION_MODEL,
            messages=[{
                'role': 'user',
                'content': [
                    {
                        'type': 'image_url',
                        # Accept either a bare base64 string or a full data URI
                        # (the frontend now sends the full data URI to preserve MIME type)
                        'image_url': {
                            'url': (person_b64 if person_b64.startswith('data:')
                                    else f'data:image/jpeg;base64,{person_b64}'),
                        },
                    },
                    {
                        'type': 'image_url',
                        'image_url': {'url': clothing_image_url},
                    },
                    {
                        'type': 'text',
                        'text': (
                            'You are a virtual fashion try-on assistant. '
                            'Image 1 is a person. Image 2 is a clothing item. '
                            'Describe: '
                            '1) The clothing in precise detail (type, colour, fabric, style), '
                            '2) How it would realistically fit and drape on this specific person '
                            f'({body_ctx if body_ctx else "based on their visible proportions"}), '
                            '3) Any notable fit or styling observations. '
                            'Be specific and visual. 4–6 sentences.'
                        ),
                    },
                ],
            }],
            max_tokens=600,
        )
        vision_description = resp.choices[0].message.content.strip()
    except Exception:
        pass

    # Fall back to clothing-only description
    if not vision_description and clothing_image_url:
        try:
            vision_description = analyze_clothing(
                clothing_image_url, measurements, vision_model)
        except Exception:
            vision_description = 'the clothing item shown'

    body_section = f'The wearer has: {body_ctx} ' if body_ctx else ''

    prompt = (
        'Photorealistic virtual fashion try-on photograph. '
        f'{body_section}'
        f'Use the first input image as the person (preserve face, body '
        'proportions, and pose) and the second as the garment reference. '
        f'Show the person wearing: {vision_description}. '
        'Realistic fabric drape and fit on the body. '
        'Natural studio lighting, full-body shot.'
    )
    inputs = []
    if person_b64:           inputs.append(person_b64)
    if clothing_image_url:   inputs.append(clothing_image_url)

    try:
        result = _generate_image(prompt, image_model, input_images=inputs)
        return {**result,
                'description': vision_description,
                'body_context': body_ctx,
                'method': 'photo_tryon'}
    except Exception as e:
        return {
            'result_image_b64': '', 'result_url': '',
            'description': vision_description,
            'method': 'description_only',
            'body_context': body_ctx,
            'note': (
                f'Image generation unavailable ({e}).  Try-on analysis shown below. '
                'Ensure your OpenRouter account has access to the chosen image model.'
            ),
        }


# ── 360° mannequin try-on ────────────────────────────────────────────────────

def generate_tryon_360(angle_images: list, clothing_image_url: str,
                       clothing_description: str = '', measurements: dict = None,
                       vision_model: str = None, image_model: str = None) -> dict:
    """
    Generate a try-on for each of the 6 angled mannequin screenshots.
    Vision-describes the clothing once, then runs N image-generation calls
    in parallel (one per angle).  Returns the same shape as a single try-on
    but with `results: [...]` and angle metadata.
    """
    if not angle_images:
        return {'error': 'No angle images supplied'}

    body_ctx = _build_body_context(measurements)

    # Describe the clothing once — reused for every angle
    if not clothing_description and clothing_image_url:
        try:
            clothing_description = analyze_clothing(
                clothing_image_url, measurements, vision_model)
        except Exception:
            clothing_description = 'the clothing item shown'

    body_section = (
        f'The wearer has: {body_ctx} '
        'Preserve this exact body shape and proportions. '
    ) if body_ctx else ''

    angle_labels = ['front', 'front-right (60° clockwise)', 'back-right (120° clockwise)',
                    'back', 'back-left (240° clockwise)', 'front-left (300° clockwise)']
    angle_labels = angle_labels[:len(angle_images)]

    def _gen(i, label):
        prompt = (
            'Photorealistic virtual fashion try-on photograph. '
            f'{body_section}'
            f'Dress the figure shown in the first input image in: {clothing_description}. '
            f'View: {label}.  Preserve the body shape and pose from the input. '
            'Realistic fabric drape, texture, and fit. '
            'Plain light-grey studio background. Full-body shot.'
        )
        inputs = [angle_images[i]]
        if clothing_image_url:
            inputs.append(clothing_image_url)
        try:
            return {**_generate_image(prompt, image_model, input_images=inputs),
                    'angle': label}
        except Exception as e:
            return {'result_image_b64': '', 'result_url': '',
                    'angle': label, 'error': str(e)}

    with ThreadPoolExecutor(max_workers=len(angle_images)) as pool:
        results = list(pool.map(_gen, range(len(angle_images)), angle_labels))

    return {
        'results':     results,
        'description': clothing_description,
        'body_context': body_ctx,
        'method':      'tryon_360',
    }


# ── AI product-page parser ───────────────────────────────────────────────────

_PRODUCT_PARSE_SYSTEM = (
    'You extract product details from a clothing-website page. '
    'Reply with ONLY a JSON object — no prose, no markdown fences, no '
    'leading/trailing text.\n\n'
    'Schema: {"name": string, "price": string (numeric, no currency), '
    '"image_url": string, "color": string, "fabric": string, '
    '"sizes": [string], "description": string}.\n\n'
    'Rules:\n'
    '- "fabric": INFER from the product name when possible.  Examples: '
    '"AIRism Cotton Crew Neck T-Shirt" → "Cotton"; "Wool Blend Jumper" → '
    '"Wool blend"; "Linen Trousers" → "Linen".  Otherwise look for '
    '"Material:" / "Composition:" / "Made of" sections in the body text.\n'
    '- "sizes": collect EVERY size label visible on the page.  They may '
    'appear as <option> values, <button> labels (chip-style stacks), '
    'aria-labels, list items, or data-size attributes.  Common patterns: '
    'XS / S / M / L / XL / XXL / 3XL / 4XL, or numeric like 30 / 32 / 34.  '
    'Deduplicate and preserve display order.\n'
    '- "price": just the numeric portion ("9.90", not "£9.90").  If both '
    'sale and regular prices exist, return the current selling price.\n'
    '- "color": colour name from selected swatch / "Colour:" line / '
    'product name.\n'
    '- Use empty strings or empty arrays when a field is genuinely not '
    'present.  Never invent values.'
)


def ai_parse_product(url: str, page_text: str) -> dict:
    """Cheap text-only scraper.  Hands a heavily-filtered text dump of the
    product page (~2k tokens) to the cheap parse model.  First-line AI
    fallback for fields the standard pipeline missed."""
    return _ai_parse_call(url, page_text, DEFAULT_PARSE_MODEL,
                          source_label='PAGE TEXT (cleaned)', max_out=600)


def ai_parse_product_deep(url: str, page_html: str) -> dict:
    """Deep-fallback scraper.  Hands the lightly-filtered FULL DOM (HTML
    structure preserved, ~30-50k tokens) to a more capable model
    (Gemini 3 Flash by default).  Last-resort layer when even the cheap
    AI parse left fields empty — uses the page's HTML structure (classes,
    data-attributes, layout) to find values the heavy text strip threw
    away."""
    return _ai_parse_call(url, page_html, DEFAULT_DEEP_PARSE_MODEL,
                          source_label='FULL DOM (lightly filtered HTML)',
                          max_out=900)


def _ai_parse_call(url: str, body: str, model: str,
                   source_label: str, max_out: int = 600) -> dict:
    """Shared transport for both parse layers.

    Returns the parsed JSON dict on success.  On failure returns a dict
    with an `_error` key (never silently empty), and includes the raw
    response under `_raw_response` whenever we received one.  Callers
    skip keys starting with `_` when merging into the scrape result, so
    these diagnostic fields surface in the debug trace without polluting
    the user-visible payload."""
    if not body.strip():
        return {'_error': 'empty input body'}

    client = _client()
    user_msg = (
        f'PRODUCT URL: {url}\n\n'
        f'{source_label}:\n{body}\n\n'
        'Extract the product details now.'
    )
    raw = ''
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {'role': 'system', 'content': _PRODUCT_PARSE_SYSTEM},
                {'role': 'user',   'content': user_msg},
            ],
            max_tokens=max_out,
            temperature=0,
        )
        raw = (resp.choices[0].message.content or '').strip()
    except Exception as e:
        return {'_error': f'{type(e).__name__}: {e}', '_model': model}

    if not raw:
        return {'_error': 'model returned empty content', '_model': model}

    raw_clean = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw, flags=re.I).strip()
    try:
        parsed = json.loads(raw_clean)
    except json.JSONDecodeError as e:
        # Try to salvage the first {...} block from a chatty response
        m = re.search(r'\{[\s\S]*\}', raw_clean)
        if m:
            try:
                parsed = json.loads(m.group(0))
            except json.JSONDecodeError:
                return {'_error': f'JSON parse failed: {e}',
                        '_raw_response': raw[:1500], '_model': model}
        else:
            return {'_error': f'JSON parse failed: {e}',
                    '_raw_response': raw[:1500], '_model': model}

    if not isinstance(parsed, dict):
        return {'_error': f'expected JSON object, got {type(parsed).__name__}',
                '_raw_response': raw[:1500], '_model': model}

    parsed['_raw_response'] = raw[:500]
    parsed['_model'] = model
    return parsed
