"""
scraper.py — product page parser

Strategy (cheapest first):
  1. Site-specific handler (Uniqlo __NEXT_DATA__, ASOS Playwright fallback)
  2. Generic JSON-LD + Open Graph
  3. DOM-based fallbacks for price/colour/fabric (CSS selectors + regex)
  4. AI fallback (vision/text model parses cleaned HTML) — only triggered
     when the standard pipeline fails to find a name or price
"""
import re
import json
import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse

HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/120.0.0.0 Safari/537.36'
    ),
    'Accept-Language': 'en-GB,en;q=0.9',
}

# Hostname fragment → source-tag.  Sites in this list use the standard
# JSON-LD + Open-Graph pipeline.  Specialist sites (Uniqlo, ASOS) have
# their own handlers below.
_SIMPLE_SOURCES = (
    ('badrhino',        'badrhino'),
    ('jacamo',          'jacamo'),
    ('atlasformen',     'atlasformen'),
    ('marksandspencer', 'marksandspencer'),
    ('next.co.uk',      'next'),
    ('johnlewis',       'johnlewis'),
    ('hm.com',          'hm'),
    ('h-and-m.com',     'hm'),
    ('asda',            'asda'),
    ('tesco',           'tesco'),
    ('sportsdirect',    'sportsdirect'),
)


def scrape_url(url: str, debug: bool = False) -> dict:
    """Top-level entry.  Picks the right handler, then runs DOM fallbacks
    and AI fallback if any of the user-visible fields are still missing.

    If debug=True, the returned dict includes a `_debug` key with a
    per-step trace describing what the scraper saw and where each final
    value came from.  Errors during fetch don't propagate when debug=True
    — they're recorded in the trace as `fetch_error`."""
    hostname = urlparse(url).hostname or ''
    soup = _safe_get(url)
    handler_name = ''
    handler_error = None

    try:
        if 'uniqlo' in hostname:
            handler_name = 'uniqlo'
            result = _scrape_uniqlo(url) if soup is not None else _empty_result('uniqlo')
        elif 'asos' in hostname:
            handler_name = 'asos'
            result = _scrape_asos(url) if soup is not None else _empty_result('asos')
        else:
            for fragment, source in _SIMPLE_SOURCES:
                if fragment in hostname:
                    handler_name = f'simple_jsonld:{source}'
                    result = _scrape_simple_jsonld(url, source, soup) if soup is not None else _empty_result(source)
                    break
            else:
                handler_name = 'generic'
                result = _scrape_generic(url, soup) if soup is not None else _empty_result('generic')
    except Exception as e:
        handler_error = f'{type(e).__name__}: {e}'
        result = _empty_result(handler_name or 'generic')
        if not debug:
            raise   # production path keeps the old behaviour

    # Snapshot what the handler returned, before any fallbacks touch it
    handler_snapshot = {k: result.get(k) for k in
                       ('name','price','image_url','color','fabric','description','sizes','size_guide')}
    handler_snapshot['sizes_count']      = len(result.get('sizes') or [])
    handler_snapshot['size_guide_count'] = len(result.get('size_guide') or {})

    # Step 3: DOM fallbacks for missing fields
    dom_fallbacks_run = []
    if soup is not None:
        # Price: handler-extracted prices (Uniqlo's __NEXT_DATA__, JSON-LD with
        # multiple offers, etc.) sometimes pick up sample-SKU or related-item
        # prices.  Always run the scored DOM extractor and prefer it when its
        # top candidate is in a clearly-prominent element.
        dom_price, dom_price_trace = _price_from_dom(soup, return_trace=True)
        handler_price = result.get('price', '')
        if not handler_price and dom_price:
            result['price'] = dom_price
            dom_fallbacks_run.append(('price', dom_price))
        elif handler_price and dom_price and handler_price != dom_price:
            try:
                top_score = (dom_price_trace or {}).get('score', 0)
                hp = float(handler_price); dp = float(dom_price)
                # Override when the values disagree AND the DOM hit is in a
                # prominently-styled element (score ≥ 200 = base 100 + at
                # least one strong "main display" cue).
                if abs(hp - dp) > 0.01 and top_score >= 200:
                    result['price'] = dom_price
                    dom_fallbacks_run.append(
                        ('price_overridden',
                         f'{handler_price}->{dom_price} (DOM score={top_score})'))
            except (ValueError, TypeError):
                pass
        if not result.get('color'):
            result['color'] = _color_from_dom(soup)
            dom_fallbacks_run.append(('color', result['color']))
        if not result.get('fabric'):
            result['fabric'] = _fabric_from_dom(soup)
            dom_fallbacks_run.append(('fabric', result['fabric']))
        if not result.get('description'):
            result['description'] = _description_from_dom(soup)
            dom_fallbacks_run.append(('description', bool(result['description'])))
        if not result.get('images'):
            ld_product = _json_ld(soup)
            result['images'] = _all_images(ld_product, soup)
            if result['images'] and not result.get('image_url'):
                result['image_url'] = result['images'][0]
        # Sizes from button-chip stacks (Uniqlo / ASOS / M&S / Next)
        if not result.get('sizes'):
            btn_sizes = _sizes_from_buttons(soup)
            if btn_sizes:
                result['sizes'] = btn_sizes
                dom_fallbacks_run.append(('sizes_from_buttons', btn_sizes))
        # Fabric inferred from the name (cheapest possible "AI" — runs
        # before any LLM call)
        if not result.get('fabric'):
            inferred = _fabric_from_name(result.get('name', ''))
            if inferred:
                result['fabric'] = inferred
                dom_fallbacks_run.append(('fabric_from_name', inferred))

    # Step 4: AI fallback when any user-visible field is still empty
    missing_reasons = []
    if not result.get('name') or result.get('name') == 'Unknown product':
        missing_reasons.append('name')
    if not result.get('price'):  missing_reasons.append('price')
    if not result.get('sizes'):  missing_reasons.append('sizes')
    if not result.get('fabric'): missing_reasons.append('fabric')
    needs_ai = bool(missing_reasons)

    ai_info = {'triggered': False}
    if needs_ai and soup is not None:
        ai_info = {
            'triggered': True,
            'reason':    f'missing fields: {", ".join(missing_reasons)}',
            'model':     None,  # filled in below
        }
        try:
            from tryon_api import DEFAULT_PARSE_MODEL
            ai_info['model'] = DEFAULT_PARSE_MODEL
        except Exception:
            pass
        try:
            ai_result = _ai_extract(url, soup)
            ai_info['response'] = ai_result
            merged = []
            for k in ('name', 'price', 'image_url', 'color', 'fabric', 'description'):
                if not result.get(k) and ai_result.get(k):
                    result[k] = ai_result[k]
                    merged.append(k)
            if not result.get('sizes') and ai_result.get('sizes'):
                result['sizes'] = ai_result['sizes']
                merged.append('sizes')
            ai_info['merged_fields'] = merged
        except Exception as e:
            ai_info['error'] = f'{type(e).__name__}: {e}'

    # Step 5: deep AI fallback — only if the cheap pass STILL left key
    # fields empty.  Sends a much larger HTML window to a more capable model
    # (Gemini 3 Flash by default).  Rare and bounded in cost.
    deep_missing = []
    if not result.get('name') or result.get('name') == 'Unknown product':
        deep_missing.append('name')
    if not result.get('price'):  deep_missing.append('price')
    if not result.get('sizes'):  deep_missing.append('sizes')
    if not result.get('fabric'): deep_missing.append('fabric')

    deep_info = {'triggered': False}
    if deep_missing and soup is not None:
        deep_info = {
            'triggered': True,
            'reason':    f'still missing after cheap pass: {", ".join(deep_missing)}',
            'model':     None,
        }
        try:
            from tryon_api import DEFAULT_DEEP_PARSE_MODEL
            deep_info['model'] = DEFAULT_DEEP_PARSE_MODEL
        except Exception:
            pass
        try:
            deep_result = _ai_extract_deep(url, soup)
            deep_info['response'] = deep_result
            merged = []
            for k in ('name', 'price', 'image_url', 'color', 'fabric', 'description'):
                if not result.get(k) and deep_result.get(k):
                    result[k] = deep_result[k]
                    merged.append(k)
            if not result.get('sizes') and deep_result.get('sizes'):
                result['sizes'] = deep_result['sizes']
                merged.append('sizes')
            deep_info['merged_fields'] = merged
        except Exception as e:
            deep_info['error'] = f'{type(e).__name__}: {e}'

    if debug:
        trace = _build_debug_trace(
            url, soup, result, handler_name, handler_snapshot,
            dom_fallbacks_run, ai_info, deep_info,
        )
        if handler_error:
            trace['fetch_error'] = handler_error
        result['_debug'] = trace

    return result


def _empty_result(source: str) -> dict:
    """Skeleton result returned when the page fails to load.  Keeps the
    debug-trace pipeline from crashing on missing fields."""
    return _build('Unknown product', '', [], {}, '', source)


# ── Debug introspection ──────────────────────────────────────────────────────

def _build_debug_trace(url, soup, result, handler_name, handler_snapshot,
                      dom_fallbacks_run, ai_info, deep_info=None) -> dict:
    """Inspect the soup directly to explain why each field did or didn't
    populate.  Runs alongside the real pipeline; never affects results."""
    trace = {
        'hostname':          urlparse(url).hostname or '',
        'handler':           handler_name,
        'soup_loaded':       soup is not None,
        'handler_snapshot':  handler_snapshot,
        'dom_fallbacks_run': [{'field': f, 'result': v} for f, v in dom_fallbacks_run],
        'ai_fallback':       ai_info,
        'ai_deep_fallback':  deep_info or {'triggered': False},
    }
    if soup is None:
        trace['note'] = 'page did not load — no DOM inspection possible'
        return trace

    # JSON-LD presence + shape
    ld = _json_ld(soup)
    trace['jsonld'] = {
        'present':     bool(ld),
        'is_product':  ld.get('@type') == 'Product',
        'top_keys':    sorted(ld.keys()) if ld else [],
        'has_name':    bool(ld.get('name')),
        'has_image':   bool(ld.get('image')),
        'has_offers':  bool(ld.get('offers')),
        'has_sizes':   any(k in ld for k in ('size', 'sizes', 'hasVariant')),
        'has_material':any(k in ld for k in ('material', 'fabric', 'composition')),
    }

    # Open Graph tags
    trace['og_tags'] = {p: _og(soup, p) for p in ('title', 'image', 'description', 'price:amount')}

    # <select> scan — drives sizes
    skip = {'', 'please select', 'select a size', 'select size', '--', 'choose size'}
    sel_summary = []
    for sel in soup.find_all('select'):
        opts  = [o.get_text(strip=True) for o in sel.find_all('option')]
        clean = [o for o in opts if o.lower() not in skip]
        sel_summary.append({
            'name':       sel.get('name', '') or sel.get('id', '') or '(unnamed)',
            'option_n':   len(opts),
            'qualified_n':len(clean),
            'sample':     clean[:8],
        })
    trace['select_scan'] = {
        'total_selects':    len(sel_summary),
        'qualified_selects': sum(1 for s in sel_summary if s['qualified_n'] >= 2),
        'details':          sel_summary[:8],
    }

    # <table> scan — drives size_guide
    table_summary = []
    for t in soup.find_all('table'):
        rows = t.find_all('tr')
        if not rows:
            continue
        headers = [c.get_text(strip=True).lower() for c in rows[0].find_all(['th', 'td'])]
        table_summary.append({
            'rows':     len(rows),
            'headers':  headers[:10],
            'looks_like_size_guide': any(h in headers for h in ('size', 'chest', 'waist', 'bust')),
        })
    trace['table_scan'] = {
        'total_tables':     len(table_summary),
        'qualified_tables': sum(1 for t in table_summary if t['looks_like_size_guide']),
        'details':          table_summary[:8],
    }

    # Which DOM selector matched for price/colour/fabric
    trace['price_dom']  = _trace_price_dom(soup)
    trace['color_dom']  = _trace_color_dom(soup)
    trace['fabric_dom'] = _trace_fabric_dom(soup)

    # Final field status — quick at-a-glance summary
    trace['final_field_status'] = {
        'name':       bool(result.get('name')) and result.get('name') != 'Unknown product',
        'price':      bool(result.get('price')),
        'image_url':  bool(result.get('image_url')),
        'images':     len(result.get('images') or []),
        'sizes':      len(result.get('sizes') or []),
        'size_guide': len(result.get('size_guide') or {}),
        'color':      bool(result.get('color')),
        'fabric':     bool(result.get('fabric')),
        'description':bool(result.get('description')),
    }
    return trace


def _trace_price_dom(soup) -> dict:
    """Return the same scored-candidates trace that _price_from_dom builds,
    so the debug panel can show why a particular price was chosen."""
    _, trace = _price_from_dom(soup, return_trace=True)
    return trace


def _trace_color_dom(soup) -> dict:
    for sel in _COLOR_SELECTORS:
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            return {'matched': True, 'selector': sel, 'value': el.get_text(strip=True)[:60]}
    for label in _COLOR_LABELS:
        m = re.search(rf'{label}\s*[:\-]\s*([A-Za-z][A-Za-z\s/-]{{1,30}})',
                      soup.get_text(' ', strip=True), re.I)
        if m:
            return {'matched': True, 'selector': f'<inline regex: {label}>', 'value': m.group(1).strip()}
    return {'matched': False, 'selectors_tried': len(_COLOR_SELECTORS),
            'labels_tried': list(_COLOR_LABELS)}


def _trace_fabric_dom(soup) -> dict:
    text = soup.get_text(' ', strip=True)
    for label in _FABRIC_LABELS:
        for dt in soup.find_all(['dt', 'th']):
            if dt.get_text(strip=True).lower().startswith(label):
                sib = dt.find_next_sibling(['dd', 'td'])
                if sib and sib.get_text(strip=True):
                    return {'matched': True, 'method': 'definition-list',
                            'label': label, 'value': sib.get_text(strip=True)[:120]}
        m = re.search(rf'{label}\s*[:\-]\s*([0-9A-Za-z][^\n.]{{2,120}})', text, re.I)
        if m:
            return {'matched': True, 'method': 'inline regex', 'label': label,
                    'value': m.group(1).strip()[:120]}
    return {'matched': False, 'labels_tried': list(_FABRIC_LABELS)}


# ── HTTP / parse helpers ─────────────────────────────────────────────────────

def _get(url: str) -> BeautifulSoup:
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return BeautifulSoup(r.text, 'html.parser')


def _safe_get(url: str) -> BeautifulSoup | None:
    try:
        return _get(url)
    except Exception:
        return None


def _json_ld(soup: BeautifulSoup) -> dict:
    for tag in soup.find_all('script', type='application/ld+json'):
        try:
            data = json.loads(tag.string or '')
            if isinstance(data, list):
                data = next((d for d in data if d.get('@type') == 'Product'), data[0] if data else {})
            if data.get('@type') == 'Product':
                return data
        except Exception:
            pass
    return {}


def _og(soup: BeautifulSoup, prop: str) -> str:
    tag = soup.find('meta', property=f'og:{prop}')
    return (tag.get('content') or '') if tag else ''


def _meta_content(soup: BeautifulSoup, *attrs: tuple) -> str:
    """Try several meta-tag attribute pairs in order, return first match."""
    for attr_name, attr_val in attrs:
        tag = soup.find('meta', {attr_name: attr_val})
        if tag and tag.get('content'):
            return tag['content']
    return ''


def _first_img(product: dict, soup: BeautifulSoup) -> str:
    """Single best-guess image — kept for backwards compatibility.
    Prefer _all_images(...) and treat its first entry as the default."""
    imgs = _all_images(product, soup)
    return imgs[0] if imgs else ''


def _all_images(product: dict, soup: BeautifulSoup) -> list:
    """Return a deduplicated, ordered list of every plausible product image
    on the page.  Order: JSON-LD (most authoritative) → Open Graph → page
    gallery (largest first).  We use this to build the image-picker thumb
    strip in the UI."""
    out, seen = [], set()

    def _push(u):
        if not u or not isinstance(u, str):
            return
        u = u.strip()
        if not u or u.startswith('data:'):
            return
        # Strip URL fragments / query-string size variants for de-dup; keep
        # the original URL though, since some sites need the full thing.
        key = u.split('?', 1)[0].split('#', 1)[0]
        if key in seen:
            return
        seen.add(key)
        out.append(u)

    # 1. JSON-LD product image(s) — can be string, list, or dict
    img = product.get('image', '')
    if isinstance(img, list):
        for it in img:
            if isinstance(it, dict):
                _push(it.get('url', ''))
            else:
                _push(it)
    elif isinstance(img, dict):
        _push(img.get('url', ''))
    elif isinstance(img, str):
        _push(img)

    # 2. Open Graph (and twitter:image as a sibling)
    _push(_og(soup, 'image'))
    tw = soup.find('meta', attrs={'name': 'twitter:image'})
    if tw and tw.get('content'):
        _push(tw['content'])

    # 3. Gallery <img> tags — score, filter, dedup.
    SKIP_CLASS_HINTS = (
        'swatch', 'color-chip', 'colour-chip', 'color-thumb', 'colour-thumb',
        'pin-color', 'pin-colour', 'icon', 'logo', 'social',
        'payment', 'badge-icon', 'chip-color', 'chip-colour',
        'colorpicker', 'colourpicker', 'color-tile', 'colour-tile',
    )
    # Words appearing in image *URLs* that almost always indicate non-product
    # imagery (Uniqlo and others put them right in the path).
    SKIP_URL_HINTS = (
        '/swatch', '_swatch', '-swatch', 'colorchip', 'color-chip',
        'colour-chip', 'colour_chip', '_color_', '/color/', '/colours/',
        '_thumb_', '/thumbs/', 'icon', 'logo', '/payment/', '/social/',
    )
    GALLERY_HINTS = (
        'product', 'gallery', 'main', 'hero', 'zoom', 'pdp',
        'carousel', 'slider', 'product-image', 'pdp-image',
        'flat', 'lay', 'ghost',
    )

    candidates = []
    for tag in soup.find_all('img'):
        src = tag.get('src') or tag.get('data-src') or tag.get('data-original') or ''
        if not src or src.startswith('data:') or src.lower().endswith('.svg'):
            continue
        src_lower = src.lower()
        if any(s in src_lower for s in SKIP_URL_HINTS):
            continue

        cls         = ' '.join(tag.get('class') or []).lower()
        parent_cls  = ' '.join((tag.parent.get('class') or []) if tag.parent else []).lower()
        # Walk up two parent levels — Uniqlo's swatches are deeply nested
        gp_cls = ''
        try:
            gp = tag.parent.parent if tag.parent else None
            gp_cls = ' '.join(gp.get('class') or []) if gp else ''
        except Exception:
            pass
        alt         = (tag.get('alt') or '').lower()
        blob        = ' '.join((cls, parent_cls, gp_cls.lower(), alt))

        if any(s in blob for s in SKIP_CLASS_HINTS):
            continue
        # Alt that's just a colour name = swatch (Uniqlo: "58 DARK GREEN")
        if re.match(r'^\s*[0-9]{0,3}\s*(dark|light|navy|black|white|grey|gray|green|red|blue|yellow|pink|brown|beige|tan|cream|olive|burgundy|charcoal|khaki|denim)\b',
                    alt):
            continue

        try:
            w = int(tag.get('width',  0) or 0)
            h = int(tag.get('height', 0) or 0)
        except ValueError:
            w = h = 0
        # Drop sub-200px declared dims (swatches/icons) and near-square small
        # images (also swatches — even when declared at 80×80+).
        if (w and w < 200) or (h and h < 200):
            continue
        if w and h and abs(w - h) < max(w, h) * 0.1 and max(w, h) < 350:
            continue   # roughly-square + small ⇒ swatch

        score = w * h
        if score == 0:
            score = 200_000 if any(k in blob for k in GALLERY_HINTS) else 1_000

        if src.startswith('//'):
            src = 'https:' + src
        candidates.append((score, src))

    candidates.sort(key=lambda x: -x[0])
    for _, src in candidates[:40]:    # raised cap from 24 so flat-lay shots survive
        _push(src)

    return out


def _largest_img(soup: BeautifulSoup) -> str:
    """Legacy single-image fallback used by the AI parser as a last resort."""
    best, best_area = '', 0
    for tag in soup.find_all('img'):
        try:
            area = int(tag.get('width', 0) or 0) * int(tag.get('height', 0) or 0)
        except ValueError:
            area = 0
        if area > best_area:
            best_area = area
            best = tag.get('src', '')
    return best


def _sizes_from_select(soup: BeautifulSoup) -> list:
    skip = {'', 'please select', 'select a size', 'select size', '--', 'choose size'}
    for sel in soup.find_all('select'):
        opts = [o.get_text(strip=True) for o in sel.find_all('option')]
        clean = [o for o in opts if o.lower() not in skip]
        if len(clean) >= 2:
            return clean
    return []


# Matches plain alphabetic sizes (XS..XXXXL), waist/length codes (32W, 34L,
# 30R), and pure numeric sizes (UK 8..24, EU 36..50).  Anchors on the whole
# string so labels like "Add to bag" don't qualify.
_SIZE_PATTERN = re.compile(
    r'^\s*(?:'
    r'XX{0,4}S|XS|S|M|L|XL|XXL|XXXL|[2-9]X?L|XXX?L|'   # alphabetic
    r'[0-9]{1,3}[WLR]?|'                                # 32W / 34L / 30R / 12
    r'(?:UK|EU|US)\s*[0-9]{1,3}'                         # UK 12 / EU 38
    r')\s*$',
    re.I,
)
# Buttons/links matching these aria/text labels are NOT sizes
_NON_SIZE_LABELS = {'add to bag', 'add to basket', 'add to cart', 'select',
                    'select a size', 'next', 'previous', 'close', 'menu'}


def _sizes_from_buttons(soup: BeautifulSoup) -> list:
    """Collect sizes from button-style chip stacks (Uniqlo, ASOS, M&S, Next).
    These sites encode sizes as <button>/<a>/<li> with either a `data-size`
    attribute or a short text label matching a size pattern."""
    found, seen = [], set()

    candidates = []
    for tag in soup.find_all(['button', 'a', 'li', 'span', 'label']):
        # Explicit attributes win
        for attr in ('data-size', 'data-test-size', 'data-value', 'data-attribute-value'):
            v = tag.get(attr)
            if v and isinstance(v, str):
                candidates.append(v.strip())
                break
        else:
            # Fall back to short visible text
            text = (tag.get('aria-label') or tag.get_text(strip=True) or '').strip()
            if 1 <= len(text) <= 6 and text.lower() not in _NON_SIZE_LABELS:
                if _SIZE_PATTERN.match(text):
                    candidates.append(text)

    for c in candidates:
        key = c.upper().strip()
        if not key or key in seen:
            continue
        seen.add(key)
        found.append(c)
    # Need at least 2 distinct sizes to call it a real size set
    return found if len(found) >= 2 else []


# Fabric keywords commonly appearing in product names (Uniqlo's "AIRism
# Cotton" / Next's "Wool Blend Jumper" / etc.)
_FABRIC_KEYWORDS = (
    'cotton', 'wool', 'polyester', 'linen', 'silk', 'cashmere', 'denim',
    'leather', 'nylon', 'rayon', 'viscose', 'jersey', 'fleece', 'velvet',
    'corduroy', 'tweed', 'flannel', 'modal', 'lyocell', 'tencel', 'spandex',
    'elastane', 'acrylic', 'chiffon', 'satin', 'merino',
)
_FABRIC_NAME_RE = re.compile(
    r'\b(' + '|'.join(_FABRIC_KEYWORDS) + r')(?:\s+blend)?\b', re.I)


def _fabric_from_name(name: str) -> str:
    """Pull a fabric hint out of the product name when no Material/Composition
    section was found in the DOM."""
    if not name:
        return ''
    m = _FABRIC_NAME_RE.search(name)
    if not m:
        return ''
    matched = m.group(0)            # may include " blend"
    return matched[0].upper() + matched[1:].lower()


def _price_from_product(product: dict) -> str:
    offers = product.get('offers', {})
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    return str(offers.get('price', ''))


# ── DOM-based fallbacks (CSS selectors + regex) ──────────────────────────────

# Common price-element selectors across major retailers.
# Order matters — earlier hits win.
_PRICE_SELECTORS = (
    '[itemprop="price"]',
    'meta[property="product:price:amount"]',
    'meta[property="og:price:amount"]',
    '[data-test-id*="price" i]',
    '[data-testid*="price" i]',
    '[data-test*="price" i]',
    '.fr-ec-price-text',          # Uniqlo
    '.fr-ec-price__children',      # Uniqlo
    '.product-price__price',
    '.price-current',
    '.product-price',
    '.price__current',
    '.product__price',
    'span.price',
    'p.price',
    '.price',
)
_PRICE_RE = re.compile(r'[£$€]\s*([0-9]+(?:[.,][0-9]{2})?)')


def _price_from_dom(soup: BeautifulSoup, return_trace: bool = False):
    """Find the most-likely *main product* price in the DOM.

    Earlier behaviour returned the first match for any price selector — but
    PDPs commonly include "From £3.95" badges, accessories, recommended
    items, free-delivery threshold messages and crossed-out was-prices that
    sit higher in the document than the actual current price.  We now
    collect every candidate and score it by prominence:

      + class hints like 'large', 'primary', 'current', 'main', 'lg'
      + selector specificity (meta / itemprop / class with --modifier)
      + parent container looks like a product-detail block
      − class/text hints suggesting it's a peripheral price
        ('crossed', 'was', 'small', 'mini', 'from', 'delivery', 'shipping')
      − parent looks like a recommendations / aside / footer block

    The highest-scoring candidate wins.  When `return_trace=True` we also
    return a debug dict listing the top candidates and their scores."""
    candidates = []
    for sel in _PRICE_SELECTORS:
        for el in soup.select(sel):
            content = el.get('content') if el.name == 'meta' else el.get_text(strip=True)
            if not content:
                continue
            m = re.search(r'([0-9]+(?:[.,][0-9]{2})?)', content)
            if not m:
                continue
            try:
                value = float(m.group(1).replace(',', '.'))
            except ValueError:
                continue
            score = _price_score(el, content, sel)
            candidates.append({
                'value':    value,
                'raw':      m.group(1).replace(',', '.'),
                'selector': sel,
                'sample':   content[:80],
                'score':    score,
            })

    if candidates:
        # Highest score wins; first-occurrence breaks ties (Python sort is stable)
        candidates.sort(key=lambda c: -c['score'])
        best = candidates[0]
        if return_trace:
            return best['raw'], {
                'matched':   True,
                'selector':  best['selector'],
                'value':     best['raw'],
                'score':     best['score'],
                'candidates': candidates[:5],
            }
        return best['raw']

    # Last resort: regex scan over body text
    text = soup.get_text(' ', strip=True)
    m = _PRICE_RE.search(text)
    if m:
        if return_trace:
            return m.group(1), {'matched': True, 'selector': '<currency-symbol regex>',
                                'value': m.group(1)}
        return m.group(1)

    if return_trace:
        return '', {'matched': False, 'selectors_tried': len(_PRICE_SELECTORS) + 1}
    return ''


def _price_score(el, content: str, selector: str) -> int:
    """Heuristic prominence score for a price candidate."""
    score = 100
    cls = ' '.join(el.get('class') or []).lower()
    text = content.lower()

    # ── Class-based prominence cues ──
    POS_CLASS = (('large', 60), ('primary', 50), ('current', 50),
                 ('main', 30),  ('lg', 30),     ('sale', 20),
                 ('promotional', 20))
    NEG_CLASS = (('small', 40), ('mini', 40), ('tiny', 40),
                 ('was', 50),   ('old', 30),  ('original', 20),
                 ('crossed', 80), ('strikethrough', 80), ('line-through', 80))
    for keyword, w in POS_CLASS:
        if keyword in cls: score += w
    for keyword, w in NEG_CLASS:
        if keyword in cls: score -= w

    # ── Content-based cues — peripheral/threshold/strike-through prices ──
    if 'from'     in text: score -= 50
    if 'delivery' in text: score -= 80
    if 'shipping' in text: score -= 80
    if 'save'     in text: score -= 30
    if 'was'      in text: score -= 25
    if 'rrp'      in text: score -= 25

    # ── Selector type bonuses (specific selectors are usually intentional) ──
    if selector.startswith('meta['):     score += 50
    if selector.startswith('[itemprop'): score += 60
    if '--' in selector:                 score += 30   # CSS modifier — author meant it

    # ── Parent container hints (walk up a few levels) ──
    parent = el.parent
    for _ in range(4):
        if parent is None or parent.name in (None,):
            break
        pcls = ' '.join(parent.get('class') or []).lower()
        pid  = (parent.get('id') or '').lower()
        ptext = pcls + ' ' + pid
        if any(k in ptext for k in ('recommend', 'related', 'cross-sell',
                                    'you-may', 'frequently-bought', 'similar')):
            score -= 80; break
        if parent.name in ('aside', 'nav', 'footer'):
            score -= 50; break
        if any(k in ptext for k in ('product-detail', 'product-info',
                                    'product-main', 'pdp-main', 'product-price')):
            score += 40; break
        parent = parent.parent

    return score


_COLOR_LABELS = ('colour', 'color')
_COLOR_SELECTORS = (
    # Selected swatch / chip patterns
    '[data-attribute="color"] [aria-checked="true"]',
    '[data-attribute="colour"] [aria-checked="true"]',
    '[role="radio"][aria-checked="true"][data-color]',
    '[data-test="selected-colour"]',
    '[data-testid*="color" i][aria-checked="true"]',
    '[data-testid*="colour" i][aria-checked="true"]',
    '.product-color__name',
    '.product-colour__name',
    '.colour-name',
    '.color-name',
    '.swatch--selected',
    '.swatch-selected .swatch-label',
    '.is-selected[data-color]',
    '[data-test*="color" i]',
    '[data-test*="colour" i]',
    # Schema.org @type=Product hint elements (Uniqlo uses these)
    '[itemprop="color"]',
    '[itemprop="colour"]',
)
# Common colour adjectives to match against title / description as a
# last resort.  Order matters — longer/more-specific names first so
# "navy blue" beats "blue", "burnt orange" beats "orange".
_COLOR_WORDS = (
    'off white', 'off-white', 'jet black', 'navy blue', 'royal blue', 'sky blue',
    'baby blue', 'powder blue', 'dusty pink', 'hot pink', 'forest green',
    'olive green', 'sage green', 'lime green', 'mint green', 'emerald green',
    'kelly green', 'army green', 'khaki green', 'burnt orange', 'rust orange',
    'mustard yellow', 'lemon yellow', 'pale yellow', 'wine red', 'blood red',
    'cherry red', 'brick red', 'rose gold', 'champagne', 'cream', 'ivory',
    'beige', 'taupe', 'tan', 'camel', 'caramel', 'chocolate', 'mocha',
    'charcoal', 'slate', 'stone', 'sand', 'mustard', 'ochre', 'amber',
    'turquoise', 'teal', 'aqua', 'mint', 'sage', 'olive', 'khaki',
    'maroon', 'burgundy', 'crimson', 'scarlet', 'magenta', 'fuchsia',
    'lavender', 'lilac', 'violet', 'indigo', 'plum', 'mauve',
    'coral', 'salmon', 'peach', 'apricot',
    'navy', 'royal', 'cobalt',
    'black', 'white', 'grey', 'gray', 'silver', 'gold', 'bronze',
    'red', 'blue', 'green', 'yellow', 'orange', 'pink', 'purple', 'brown',
)


def _color_from_jsonld(soup: BeautifulSoup) -> str:
    """Pull colour straight out of the schema.org/Product JSON-LD when
    the site provides it.  Three places to check, in priority order:
       1. top-level `color`
       2. `additionalProperty` array entry whose name == "color"/"colour"
       3. `hasVariant[].color` if a variant matches selection (best-effort
          first variant)
    """
    p = _json_ld(soup)
    if not p:
        return ''
    c = p.get('color') or p.get('colour')
    if isinstance(c, str) and c.strip():
        return c.strip()
    for ap in (p.get('additionalProperty') or []):
        if not isinstance(ap, dict):
            continue
        nm = (ap.get('name') or '').lower()
        if nm in ('color', 'colour'):
            v = ap.get('value')
            if isinstance(v, str) and v.strip():
                return v.strip()
    for v in (p.get('hasVariant') or [])[:1]:
        if isinstance(v, dict):
            c = v.get('color') or v.get('colour')
            if isinstance(c, str) and c.strip():
                return c.strip()
    return ''


def _color_from_words(text: str) -> str:
    """Last-resort: scan a string for colour adjectives.  Returns the
    longest / most specific match so "navy blue" beats "blue"."""
    if not text:
        return ''
    low = text.lower()
    for w in _COLOR_WORDS:
        if re.search(rf'\b{re.escape(w)}\b', low):
            return w
    return ''


def _color_from_dom(soup: BeautifulSoup) -> str:
    # 1. JSON-LD (most authoritative)
    c = _color_from_jsonld(soup)
    if c:
        return c
    # 2. CSS selector hints (selected swatches, named-colour spans)
    for sel in _COLOR_SELECTORS:
        try:
            el = soup.select_one(sel)
        except Exception:
            continue
        if el:
            txt = (el.get('content') or el.get('data-color') or
                   el.get('data-colour') or el.get_text(strip=True))
            if txt and 1 <= len(txt) <= 40:
                return txt
    # 3. "Colour: X" line in body text
    body_text = soup.get_text(' ', strip=True)
    for label in _COLOR_LABELS:
        m = re.search(rf'{label}\s*[:\-]\s*([A-Za-z][A-Za-z\s/-]{{1,30}})',
                      body_text, re.I)
        if m:
            return m.group(1).strip()
    # 4. Colour adjective in title (e.g. "Mens Navy Cargo Trousers")
    title = ''
    if soup.title and soup.title.string:
        title = soup.title.string
    elif (h1 := soup.find('h1')):
        title = h1.get_text(' ', strip=True)
    return _color_from_words(title) or _color_from_words(_og(soup, 'title')) or ''


_FABRIC_LABELS = ('material', 'materials', 'composition', 'fabric', 'fabric content')


def _fabric_from_dom(soup: BeautifulSoup) -> str:
    """Look for `<dt>Material</dt><dd>100% cotton</dd>`, label/value tables,
    or the product description for "Material:" patterns."""
    for label in _FABRIC_LABELS:
        # Definition-list pattern
        for dt in soup.find_all(['dt', 'th']):
            if dt.get_text(strip=True).lower().startswith(label):
                sib = dt.find_next_sibling(['dd', 'td'])
                if sib:
                    txt = sib.get_text(strip=True)
                    if txt:
                        return txt[:120]
        # Inline "Material: 100% cotton"
        m = re.search(rf'{label}\s*[:\-]\s*([0-9A-Za-z][^\n.]{{2,120}})', soup.get_text(' ', strip=True), re.I)
        if m:
            return m.group(1).strip()
    return ''


def _description_from_dom(soup: BeautifulSoup) -> str:
    # Open Graph description usually has the marketing copy
    desc = _og(soup, 'description') or _meta_content(soup, ('name', 'description'))
    if desc:
        return desc[:500]
    return ''


def _parse_size_guide(soup: BeautifulSoup) -> dict:
    size_guide = {}
    for table in soup.find_all('table'):
        rows = table.find_all('tr')
        if len(rows) < 2:
            continue
        headers = [c.get_text(strip=True).lower() for c in rows[0].find_all(['th', 'td'])]
        if not any(h in headers for h in ('size', 'chest', 'waist', 'bust')):
            continue
        idx = {
            'size':  _col(headers, ('size',)),
            'chest': _col(headers, ('chest', 'bust')),
            'waist': _col(headers, ('waist',)),
            'hips':  _col(headers, ('hips', 'hip', 'seat')),
        }
        for row in rows[1:]:
            cells = [c.get_text(strip=True) for c in row.find_all(['td', 'th'])]
            if not cells:
                continue
            size = cells[idx['size']] if idx['size'] is not None and idx['size'] < len(cells) else None
            if not size:
                continue
            entry = {}
            for dim in ('chest', 'waist', 'hips'):
                i = idx[dim]
                if i is not None and i < len(cells) and cells[i]:
                    entry[dim] = cells[i]
            if entry:
                size_guide[size] = entry
    return size_guide


def _col(headers: list, names: tuple):
    for name in names:
        try:
            return headers.index(name)
        except ValueError:
            pass
    return None


def _build(name, img, sizes, size_guide, price, source,
           color='', fabric='', description='', images=None) -> dict:
    images = images or ([img] if img else [])
    return {
        'name':        name or 'Unknown product',
        'image_url':   img or (images[0] if images else ''),
        'images':      images,                  # full gallery for UI picker
        'sizes':       sizes,
        'size_guide':  size_guide,
        'price':       price,
        'currency':    'GBP',
        'source_site': source,
        'color':       color,
        'fabric':      fabric,
        'description': description,
    }


# ── site scrapers ────────────────────────────────────────────────────────────

def _scrape_uniqlo(url: str) -> dict:
    soup = _get(url)
    # Uniqlo's primary data store is __NEXT_DATA__
    tag = soup.find('script', id='__NEXT_DATA__')
    if tag:
        try:
            data = json.loads(tag.string or '')
            props = data.get('props', {}).get('pageProps', {})
            prod = props.get('product') or props.get('productDetail') or {}
            name = prod.get('name') or prod.get('title') or _og(soup, 'title')
            # Pull EVERY image from the JSON gallery; merge with DOM gallery
            json_imgs = []
            for it in prod.get('images', []):
                u = it.get('url', '') if isinstance(it, dict) else (it if isinstance(it, str) else '')
                if u: json_imgs.append(u)
            dom_imgs = _all_images({}, soup)
            seen = set()
            images = []
            for u in json_imgs + dom_imgs:
                k = u.split('?', 1)[0]
                if k and k not in seen:
                    seen.add(k); images.append(u)
            img = images[0] if images else _og(soup, 'image')
            sizes_raw = prod.get('sizes', [])
            sizes = [s.get('name', '') for s in sizes_raw if s.get('name')]
            # Price from JSON if present, otherwise let DOM fallback handle it
            price = ''
            for k in ('price', 'salePrice', 'currentPrice'):
                v = prod.get(k)
                if isinstance(v, (int, float)):
                    price = str(v); break
                if isinstance(v, dict) and v.get('value'):
                    price = str(v['value']); break
            return _build(name, img, sizes, {}, price, 'uniqlo', images=images)
        except Exception:
            pass
    return _scrape_generic(url, soup)


def _scrape_asos(url: str) -> dict:
    # Try simple requests first (works on some ASOS pages)
    try:
        soup = _get(url)
        p = _json_ld(soup)
        if p.get('name'):
            return _build(p['name'], _first_img(p, soup), _sizes_from_select(soup),
                          _parse_size_guide(soup), _price_from_product(p), 'asos')
    except Exception:
        pass
    # Playwright fallback for JS-rendered pages
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, timeout=30_000)
            page.wait_for_load_state('networkidle', timeout=20_000)
            html = page.content()
            browser.close()
        soup = BeautifulSoup(html, 'html.parser')
        p = _json_ld(soup)
        return _build(
            p.get('name') or _og(soup, 'title'),
            _first_img(p, soup),
            _sizes_from_select(soup),
            _parse_size_guide(soup),
            _price_from_product(p),
            'asos',
        )
    except Exception as e:
        raise RuntimeError(f'ASOS scrape failed: {e}')


def _scrape_simple_jsonld(url: str, source: str, soup: BeautifulSoup = None) -> dict:
    """Generic JSON-LD scraper for sites that follow schema.org/Product cleanly."""
    soup = soup or _get(url)
    p = _json_ld(soup)
    name = p.get('name') or _og(soup, 'title')
    if not name:
        h1 = soup.find('h1')
        name = h1.get_text(strip=True) if h1 else 'Product'
    images = _all_images(p, soup)
    return _build(
        name,
        images[0] if images else '',
        _sizes_from_select(soup),
        _parse_size_guide(soup),
        _price_from_product(p),
        source,
        images=images,
    )


def _scrape_generic(url: str, soup: BeautifulSoup = None) -> dict:
    soup = soup or _get(url)
    p = _json_ld(soup)
    name = p.get('name') or _og(soup, 'title')
    if not name:
        h1 = soup.find('h1')
        name = h1.get_text(strip=True) if h1 else 'Product'
    images = _all_images(p, soup)
    return _build(name, images[0] if images else '', _sizes_from_select(soup),
                  _parse_size_guide(soup), _price_from_product(p), 'generic',
                  images=images)


# ── AI fallback ──────────────────────────────────────────────────────────────

def _ai_extract(url: str, soup: BeautifulSoup) -> dict:
    """Layer-4 (cheap) AI fallback: heavy text-strip → cheap LLM.
    Operates on a clone so the original soup is preserved for any later
    layers (deep fallback, debug trace)."""
    from tryon_api import ai_parse_product
    text = _strip_for_ai(BeautifulSoup(str(soup), 'html.parser'))
    return ai_parse_product(url, text)


def _ai_extract_deep(url: str, soup: BeautifulSoup) -> dict:
    """Layer-5 (deep) AI fallback: light HTML filter → capable LLM with a
    bigger context window.  Last resort for awkward layouts the cheap
    pass missed (sizes hidden in <button> stacks, fabric in tabs that
    only get rendered after JS, etc.)."""
    from tryon_api import ai_parse_product_deep
    html = _strip_for_ai_deep(BeautifulSoup(str(soup), 'html.parser'))
    return ai_parse_product_deep(url, html)


def _strip_for_ai(soup: BeautifulSoup) -> str:
    """Reduce a noisy HTML page to a token-efficient summary the LLM can
    parse: <title>, meta description, <h1>, all visible text in <main>/
    body (deduplicated lines, limited length).  ~8KB / ~2k tokens."""
    # Drop scripts, styles, navs, footers — they're rarely useful
    for tag in soup(['script', 'style', 'nav', 'footer', 'svg', 'noscript']):
        tag.decompose()

    chunks = []
    if soup.title and soup.title.string:
        chunks.append(f'TITLE: {soup.title.string.strip()}')
    desc = _og(soup, 'description') or _meta_content(soup, ('name', 'description'))
    if desc:
        chunks.append(f'DESC: {desc.strip()}')
    h1 = soup.find('h1')
    if h1:
        chunks.append(f'H1: {h1.get_text(strip=True)}')

    # Visible body text, deduplicated, capped
    body = soup.body or soup
    seen = set()
    lines = []
    for line in body.get_text('\n').splitlines():
        line = line.strip()
        if 3 <= len(line) <= 200 and line not in seen:
            seen.add(line)
            lines.append(line)
        if len(lines) >= 200:
            break
    chunks.append('\n'.join(lines))
    return '\n'.join(chunks)[:8000]


# Cap the deep-fallback HTML payload to keep cost/latency bounded.  Gemini
# Flash models accept 1M+ tokens but we only need enough to find product
# fields; 200KB is roughly 50K tokens.
_DEEP_HTML_BYTE_CAP = 200_000


def _strip_for_ai_deep(soup: BeautifulSoup) -> str:
    """Light HTML filter for the deep-fallback parser.  Strips obvious
    noise (scripts/styles/svg/comments) but PRESERVES the document
    structure (tags, classes, data-* attributes) so the model can use
    layout cues to locate sizes / fabric / etc."""
    from bs4 import Comment

    # Drop only obviously-useless tags (keep nav/footer — small retailers
    # sometimes put fabric/material in footer info blocks)
    for tag in soup(['script', 'style', 'noscript', 'svg', 'iframe', 'link']):
        tag.decompose()
    for c in soup.find_all(string=lambda t: isinstance(t, Comment)):
        c.extract()

    # Drop attributes that explode token counts without adding signal
    NOISE_ATTRS = ('onclick', 'onload', 'onerror', 'onmouseover',
                   'srcset', 'data-srcset', 'sizes', 'style')
    for el in soup.find_all(True):
        for a in NOISE_ATTRS:
            if a in el.attrs:
                del el.attrs[a]

    html = str(soup)
    # Collapse runs of whitespace (saves ~30%)
    html = re.sub(r'[ \t]+', ' ', html)
    html = re.sub(r'\n{3,}', '\n\n', html)
    if len(html) > _DEEP_HTML_BYTE_CAP:
        html = html[:_DEEP_HTML_BYTE_CAP] + '\n<!-- truncated -->'
    return html
