/**
 * builder.js — focused style builder.  Three resources, one canvas, no AI.
 *
 *   • Bodies   — pick or upload a body image (becomes canvas background)
 *   • Clothes  — wardrobe of clothing PNGs; drag a thumbnail onto canvas
 *                to add a free-transformable layer
 *   • Looks    — saved snapshots of finished compositions
 *
 * Per-layer interactions:
 *   • drag the layer body to move
 *   • mouse wheel to scale (with `Shift`-wheel to rotate)
 *   • Delete key removes the selected layer
 *   • slider controls in the right-hand panel for fine-tuning
 *
 * Save Look snapshots the canvas (body + every layer) into a single PNG
 * via an offscreen <canvas>, then POSTs to /api/builder/looks.
 */

// ── Element refs ───────────────────────────────────────────────────────
const $ = id => document.getElementById(id);

const bodiesGrid   = $('bodies-grid');
const clothesGrid  = $('clothes-grid');
const looksGrid    = $('looks-grid');
const bodiesEmpty  = $('bodies-empty');
const clothesEmpty = $('clothes-empty');
const looksEmpty   = $('looks-empty');

const canvasEl       = $('canvas');
const canvasContent  = $('canvas-content');   // pan/zoom viewport that holds every layer
const canvasEmpty    = $('canvas-empty');
const fileInput      = $('hidden-file-input');
const zoomInBtn      = $('canvas-zoom-in');
const zoomOutBtn     = $('canvas-zoom-out');
const zoomResetBtn   = $('canvas-zoom-reset');
const zoomPctEl      = $('canvas-zoom-pct');

// On-image selection overlay — lives INSIDE #canvas-content so it
// transforms together with the layers under pan + zoom.
const layerOverlay = $('layer-overlay');
if (layerOverlay && canvasContent && layerOverlay.parentElement !== canvasContent) {
  canvasContent.appendChild(layerOverlay);
}

// Snap-guide line — visible while a clothing layer is being dragged
// and snaps to the body's centre x.  Lives inside canvas-content so
// it pans/zooms with the rest of the scene.
const snapGuide = $('snap-guide');
function showSnapGuide(x) {
  if (!snapGuide) return;
  snapGuide.style.left = x + 'px';
  snapGuide.classList.remove('hidden');
}
function hideSnapGuide() {
  if (snapGuide) snapGuide.classList.add('hidden');
}

// Right-sidebar body sliders — always reflect _bodyLayer's transform.
// (Body uses these instead of on-image handles, which are reserved for
// clothing layers.)
const bodyScaleInp   = $('body-scale');
const bodyRotateInp  = $('body-rotate');
const bodyOpacityInp = $('body-opacity');
const bodyScaleNum   = $('body-scale-num');
const bodyRotateNum  = $('body-rotate-num');
const bodyOpacityNum = $('body-opacity-num');
const bodyResetBtn   = $('body-reset');

// ── Undo/redo ──────────────────────────────────────────────────────────
// State stack of canvas snapshots.  pushHistory() is called BEFORE every
// destructive operation (add, delete, slider-change end, drag end, BG
// toggle) and restoreState() rebuilds the canvas from a snapshot.
const _undoStack = [];
const _redoStack = [];
const UNDO_LIMIT = 60;

function snapshotState() {
  return {
    bodyId:  _bodyId,
    bodyUrl: _bodyLayer ? _bodyLayer.url : null,
    body:    _bodyLayer ? {
      x: _bodyLayer.x, y: _bodyLayer.y, scale: _bodyLayer.scale,
      rot: _bodyLayer.rot, opacity: _bodyLayer.opacity,
    } : null,
    layers: _layers.map(l => ({
      url: l.url, name: l.name,
      x: l.x, y: l.y, scale: l.scale, rot: l.rot, opacity: l.opacity, z: l.z,
    })),
    selectedId: _selectedId,
  };
}
function pushHistory() {
  _undoStack.push(snapshotState());
  if (_undoStack.length > UNDO_LIMIT) _undoStack.shift();
  _redoStack.length = 0;
}
function restoreState(state) {
  if (!state) return;
  // Wipe current clothing layers
  _layers.forEach(l => l.el.remove());
  _layers.length = 0;
  // Restore body
  if (_bodyLayer && state.body) {
    Object.assign(_bodyLayer, state.body);
    if (state.bodyUrl && state.bodyUrl !== _bodyLayer.url) {
      _bodyLayer.url    = state.bodyUrl;
      _bodyLayer.el.src = state.bodyUrl;
    }
    _bodyId = state.bodyId;
    applyTransform(_bodyLayer);
  }
  // Restore clothing layers
  state.layers.forEach(l => addLayer(l.url, l.name, l.x, l.y, {
    scale: l.scale, rot: l.rot, opacity: l.opacity, z: l.z,
    skipHistory: true,
  }));
  _selectedId = state.selectedId;
  selectLayer(_selectedId);
}
function undo() {
  if (_undoStack.length === 0) return;
  _redoStack.push(snapshotState());
  restoreState(_undoStack.pop());
}
function redo() {
  if (_redoStack.length === 0) return;
  _undoStack.push(snapshotState());
  restoreState(_redoStack.pop());
}

// ── State ──────────────────────────────────────────────────────────────
const SILHOUETTE_URL = '/static/img/silhouette.svg';
let _bodyLayer    = null;       // single body layer (isBody=true).  Same shape
                                // as a clothing layer so all controls work on it.
let _bodyId       = null;       // id of the currently-chosen body file (null = silhouette)
let _layers       = [];         // clothing layers, each: { id, url, name, x, y,
                                //                          scale, rot, opacity, z, el }
let _selectedId   = null;
let _nextLayerId  = 1;
const BODY_LAYER_ID = 0;        // reserved id for the body — never collides with clothing ids

// ── API client ─────────────────────────────────────────────────────────
async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `${res.status} ${res.statusText}`);
  return data;
}
const Bodies  = {
  list:   () => api('GET',    '/api/builder/bodies'),
  upload: (b64, name) => api('POST', '/api/builder/bodies', { image_b64: b64, name }),
  remove: (id) => api('DELETE', `/api/builder/bodies/${id}`),
};
const Clothes = {
  list:   () => api('GET',    '/api/builder/clothes'),
  upload: (b64, name) => api('POST', '/api/builder/clothes', { image_b64: b64, name }),
  remove: (id) => api('DELETE', `/api/builder/clothes/${id}`),
};
const Looks   = {
  list:   () => api('GET',    '/api/builder/looks'),
  get:    (id) => api('GET',    `/api/builder/looks/${id}`),
  save:   (b64, name, layers, body_id) =>
    api('POST', '/api/builder/looks', { snapshot: b64, name, layers, body_id }),
  remove: (id) => api('DELETE', `/api/builder/looks/${id}`),
};

// ── Sidebar rendering ──────────────────────────────────────────────────

function renderBodies(items) {
  bodiesEmpty.classList.toggle('hidden', items.length > 0);
  bodiesGrid.innerHTML = '';
  items.forEach(b => {
    const t = document.createElement('button');
    t.className = `thumb${b.id === _bodyId ? ' selected' : ''}`;
    t.title = b.name;
    t.style.backgroundImage = `url('${b.url}')`;
    t.innerHTML = `<span class="thumb-name">${esc(b.name)}</span>
                   <button class="thumb-x" title="Delete">&times;</button>`;
    t.addEventListener('click', e => {
      if (e.target.classList.contains('thumb-x')) return;
      setBody(b);
    });
    t.querySelector('.thumb-x').addEventListener('click', async e => {
      e.stopPropagation();
      if (!confirm(`Delete body image "${b.name}"?`)) return;
      await Bodies.remove(b.id);
      if (_bodyId === b.id) setBody(null);
      refreshBodies();
    });
    bodiesGrid.appendChild(t);
  });
}

// Wardrobe filter state — driven by the search input + chip row.
let _clothesAll    = [];
let _clothesSearch = '';
let _clothesType   = 'all';

function _classifyClothing(c) {
  // Best-effort type guess.  Prefer explicit metadata.type when present,
  // otherwise infer from the name + description with simple keywords.
  const meta = c.meta || {};
  if (meta.type) return String(meta.type).toLowerCase();
  const hay = `${c.name || ''} ${meta.description || ''}`.toLowerCase();
  if (/\b(shoe|sneaker|trainer|boot|loafer|sandal)/.test(hay))         return 'shoes';
  if (/\b(jacket|coat|hoodie|blazer|parka|gilet|cardigan)/.test(hay))   return 'jacket';
  if (/\b(jeans|trouser|short|chino|pants|joggers)/.test(hay))         return 'bottom';
  if (/\b(belt|hat|cap|sunglass|watch|scarf|tie|bag)/.test(hay))       return 'accessory';
  if (/\b(t-shirt|tshirt|shirt|polo|sweater|jumper|top|tee|vest)/.test(hay)) return 'top';
  return 'top';
}
function _filteredClothes() {
  const q = _clothesSearch.trim().toLowerCase();
  return _clothesAll.filter(c => {
    if (_clothesType !== 'all' && _classifyClothing(c) !== _clothesType) return false;
    if (!q) return true;
    const meta = c.meta || {};
    const hay = `${c.name || ''} ${meta.retailer || ''} ${meta.color || ''} ${meta.fabric || ''}`.toLowerCase();
    return hay.includes(q);
  });
}

function renderClothes(items) {
  if (Array.isArray(items)) _clothesAll = items;
  const filtered = _filteredClothes();
  clothesEmpty.classList.toggle('hidden', _clothesAll.length > 0);
  clothesGrid.innerHTML = '';
  filtered.forEach(c => {
    const meta     = c.meta || {};
    const hasNobg  = !!c.nobg_url;
    // Default to the no-BG variant whenever it exists; user can flip back
    const useNobg  = hasNobg && getNobgPref(c.id, true);
    const showUrl  = useNobg ? c.nobg_url : c.url;

    const titleBits = [c.name];
    if (meta.retailer) titleBits.push(`from ${meta.retailer}`);
    if (meta.price)    titleBits.push(`£${meta.price}`);

    const t = document.createElement('div');
    t.className = 'thumb thumb-draggable' + (useNobg ? ' nobg-on' : '');
    t.title = titleBits.join(' · ') + ' (drag onto canvas)';
    t.style.backgroundImage = `url('${showUrl}')`;
    t.draggable = true;
    t.dataset.url     = showUrl;
    t.dataset.name    = c.name;
    t.dataset.itemId  = c.id;

    // BG button label depends on whether we already have a no-BG variant:
    //   no nobg yet  → "BG"  (clicking generates one via Nano Banana 2)
    //   nobg cached  → ◑/◐   (clicking just toggles which is shown)
    const bgLabel = hasNobg ? (useNobg ? '◑' : '◐') : 'BG';
    const bgTitle = hasNobg
      ? (useNobg ? 'Showing no-BG version — click to show original' : 'Showing original — click to show no-BG version')
      : 'Remove background (Nano Banana 2)';

    t.innerHTML = `
      <span class="thumb-name">${esc(c.name)}</span>
      ${meta.price ? `<span class="thumb-chip">£${esc(meta.price)}</span>` : ''}
      ${meta.product_url
        ? `<a class="thumb-link" href="${esc(meta.product_url)}" target="_blank" rel="noopener" title="Open original product page">↗</a>`
        : ''}
      <button class="thumb-bg ${useNobg ? 'on' : ''}" title="${esc(bgTitle)}">${bgLabel}</button>
      <button class="thumb-x"  title="Delete">&times;</button>`;
    t.addEventListener('dragstart', e => {
      e.dataTransfer.setData('text/x-clothing-url',  showUrl);
      e.dataTransfer.setData('text/x-clothing-name', c.name);
      e.dataTransfer.effectAllowed = 'copy';
    });
    t.querySelector('.thumb-x').addEventListener('click', async e => {
      e.stopPropagation();
      if (!confirm(`Delete clothing "${c.name}"?`)) return;
      await Clothes.remove(c.id);
      refreshClothes();
    });
    t.querySelector('.thumb-bg').addEventListener('click', async e => {
      e.stopPropagation();
      // If we already have a no-BG variant, just flip the toggle locally
      if (hasNobg) {
        setNobgPref(c.id, !useNobg);
        refreshClothes();
        return;
      }
      // Otherwise generate it (one Nano Banana 2 call) then default to no-BG
      const btn = e.currentTarget;
      btn.disabled = true; btn.textContent = '…';
      try {
        const r = await fetch(`/api/builder/clothes/${encodeURIComponent(c.id)}/remove-bg`,
                              { method: 'POST' });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) {
          toast(`BG removal failed: ${d.note || d.error || r.status}`, 'error');
          console.warn('[remove-bg]', d);
        } else {
          setNobgPref(c.id, true);
          refreshClothes();
          toast('Background removed.', 'good');
        }
      } catch (err) {
        toast(`BG removal failed: ${err.message}`, 'error');
      } finally {
        btn.disabled = false; btn.textContent = 'BG';
      }
    });
    t.querySelector('.thumb-link')?.addEventListener('click', e => e.stopPropagation());
    clothesGrid.appendChild(t);
  });
}

// ── No-BG toggle persistence ───────────────────────────────────────────
function getNobgPref(itemId, defaultVal) {
  try {
    const m = JSON.parse(localStorage.getItem('cw_builder_nobg') || '{}');
    return Object.prototype.hasOwnProperty.call(m, itemId) ? !!m[itemId] : defaultVal;
  } catch { return defaultVal; }
}
function setNobgPref(itemId, val) {
  try {
    const m = JSON.parse(localStorage.getItem('cw_builder_nobg') || '{}');
    m[itemId] = !!val;
    localStorage.setItem('cw_builder_nobg', JSON.stringify(m));
  } catch {}
}

function renderLooks(items) {
  looksEmpty.classList.toggle('hidden', items.length > 0);
  looksGrid.innerHTML = '';
  items.forEach(l => {
    const t = document.createElement('div');
    t.className = 'thumb thumb-loadable' + (l.from_ai ? ' thumb-from-ai' : '');
    t.title = l.from_ai
      ? `${l.name} · AI try-on · click to view`
      : `${l.name} · click to view + load`;
    t.style.backgroundImage = `url('${l.url}')`;
    t.innerHTML = `<span class="thumb-name">${esc(l.name)}</span>
                   ${l.from_ai ? '<span class="thumb-ai">AI</span>' : ''}
                   <button class="thumb-x" title="Delete">&times;</button>`;
    t.querySelector('.thumb-x').addEventListener('click', async e => {
      e.stopPropagation();
      if (!confirm(`Delete saved look "${l.name}"?`)) return;
      await Looks.remove(l.id);
      refreshLooks();
    });
    // Click anywhere on the thumb → open the View Look modal.  From there
    // the user can see the full image (which is the WHOLE point for AI
    // looks) and choose to load the layers on the canvas.
    t.addEventListener('click', e => {
      if (e.target.closest('.thumb-x')) return;
      openViewLook(l);
    });
    looksGrid.appendChild(t);
  });
}

// ── View Look modal ────────────────────────────────────────────────────
const viewLookModal      = $('view-look-modal');
const viewLookImg        = $('view-look-img');
const viewLookName       = $('view-look-name');
const viewLookBadge      = $('view-look-badge');
const viewLookOpen       = $('view-look-open');
const viewLookLoadBtn    = $('view-look-load');
const viewLookCancelBtn  = $('view-look-cancel');
const viewLookStatus     = $('view-look-status');
const viewLookPromptWrap = $('view-look-prompt-wrap');
const viewLookPromptText = $('view-look-prompt-text');
let _viewLookCurrent = null;

function openViewLook(look) {
  if (!look) return;
  _viewLookCurrent = look;
  viewLookName.textContent = look.name || 'Saved Look';
  viewLookBadge.classList.toggle('hidden', !look.from_ai);
  viewLookImg.src = look.url;
  viewLookOpen.href = look.url;
  viewLookStatus.textContent = look.has_layers
    ? 'This look has editable layer data — click "Load layers on canvas" to restore.'
    : 'Snapshot only — no editable layer data was saved with this look.';
  viewLookStatus.className = 'status-msg';
  viewLookLoadBtn.disabled = !look.has_layers;
  viewLookLoadBtn.textContent = 'Load layers on canvas';
  // Clear the prompt pane until we fetch the sidecar (lazy)
  viewLookPromptWrap.classList.add('hidden');
  viewLookPromptText.textContent = '';
  if (look.has_layers || look.from_ai) {
    Looks.get(look.id).then(cfg => {
      if (cfg && typeof cfg.prompt === 'string' && cfg.prompt.trim()) {
        viewLookPromptText.textContent = cfg.prompt;
        viewLookPromptWrap.classList.remove('hidden');
      }
    }).catch(() => {});
  }
  viewLookModal.classList.remove('hidden');
}
function closeViewLook() {
  viewLookModal.classList.add('hidden');
  _viewLookCurrent = null;
}
viewLookCancelBtn?.addEventListener('click', closeViewLook);
viewLookModal?.addEventListener('click', e => {
  if (e.target === viewLookModal) closeViewLook();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !viewLookModal.classList.contains('hidden')) {
    closeViewLook();
  }
});
viewLookLoadBtn?.addEventListener('click', async () => {
  if (!_viewLookCurrent) return;
  viewLookLoadBtn.disabled = true;
  viewLookLoadBtn.textContent = 'Loading…';
  try {
    await loadLook(_viewLookCurrent.id);
    closeViewLook();
  } catch (err) {
    viewLookStatus.textContent = `Load failed: ${err.message}`;
    viewLookStatus.className = 'status-msg error';
    viewLookLoadBtn.disabled = false;
    viewLookLoadBtn.textContent = 'Load layers on canvas';
  }
});

async function loadLook(id) {
  let cfg;
  try { cfg = await Looks.get(id); }
  catch (err) {
    throw new Error('No editable layer data — only the saved image is available.');
  }
  const layers = Array.isArray(cfg?.layers) ? cfg.layers : [];
  if (layers.length === 0 && !cfg?.body_id) {
    throw new Error('Snapshot only — no editable layer data was saved.');
  }
  pushHistory();
  // Wipe current clothing layers
  _layers.forEach(l => l.el.remove());
  _layers = [];
  selectLayer(null);
  // Restore body if specified
  if (cfg.body_id) {
    try {
      const bodies = await Bodies.list();
      const match  = bodies.find(b => b.id === cfg.body_id);
      if (match) setBody(match);
    } catch {}
  }
  // Restore each clothing layer
  let missing = 0;
  layers.forEach(l => {
    if (!l.url) { missing++; return; }
    addLayer(l.url, l.name || 'item', l.x, l.y, {
      scale: l.scale, rot: l.rot, opacity: l.opacity, z: l.z,
      skipHistory: true,
    });
  });
  if (missing) {
    console.warn(`[loadLook] ${missing} layer(s) had no URL and were skipped`);
  }
}

async function refreshBodies()  { renderBodies(await Bodies.list()); }
async function refreshClothes() { renderClothes(await Clothes.list()); }
async function refreshLooks()   { renderLooks(await Looks.list()); }

// Wardrobe search + chip filter listeners
const clothesSearchInp = $('clothes-search');
const clothesChipsEl   = $('clothes-chips');
clothesSearchInp?.addEventListener('input', () => {
  _clothesSearch = clothesSearchInp.value || '';
  renderClothes();
});
clothesChipsEl?.addEventListener('click', e => {
  const chip = e.target.closest('.chip');
  if (!chip) return;
  _clothesType = chip.dataset.type || 'all';
  clothesChipsEl.querySelectorAll('.chip').forEach(c =>
    c.classList.toggle('selected', c === chip));
  renderClothes();
});

// ── Canvas: body is a real layer (so it can be dragged / scaled / rotated)
function setBody(body) {
  _bodyId = body ? body.id : null;
  const url = body ? body.url : SILHOUETTE_URL;
  canvasEl.classList.toggle('using-placeholder', !body);
  canvasEmpty.classList.add('hidden');

  if (_bodyLayer) {
    _bodyLayer.el.src = url;
    _bodyLayer.url = url;
    // Re-fit when the underlying image changes — natural size differs
    _bodyLayer.el.onload = () => fitBodyToCanvas();
  } else {
    const img = new Image();
    img.src = url;
    img.className = 'layer layer-body';
    img.draggable = false;
    img.dataset.layerId = BODY_LAYER_ID;
    _bodyLayer = {
      id: BODY_LAYER_ID, url, name: 'Body', isBody: true,
      x: 0, y: 0,                     // set by fitBodyToCanvas on load
      scale: 1, rot: 0, opacity: 1, z: 0,
      el: img,
    };
    canvasContent.appendChild(img);
    img.onload = () => fitBodyToCanvas();
    attachLayerInteractions(_bodyLayer);
  }
  applyTransform(_bodyLayer);
  refreshBodies();
}

// Centre the body and pick a scale so it fits ~85% of the canvas height
// without overflowing the width — gives the user breathing room around it.
function fitBodyToCanvas() {
  if (!_bodyLayer || !_bodyLayer.el.naturalWidth) return;
  const cw = canvasEl.clientWidth;
  const ch = canvasEl.clientHeight;
  // The silhouette mannequin uses a fixed quiet default scale (0.2) so it
  // reads as a placeholder, not a dominant subject.  Uploaded body images
  // get a fit-based size so a wide-aspect photo doesn't overflow.
  if (_bodyLayer.url === SILHOUETTE_URL) {
    _bodyLayer.scale = 0.2;
  } else {
    const iw = _bodyLayer.el.naturalWidth;
    const ih = _bodyLayer.el.naturalHeight;
    _bodyLayer.scale = Math.min(cw / iw, ch / ih) * 0.50;
  }
  _bodyLayer.x = cw / 2;
  _bodyLayer.y = ch / 2;
  applyTransform(_bodyLayer);
  if (_selectedId === BODY_LAYER_ID) syncControlsFromLayer(_bodyLayer);
}
// Re-fit when the canvas resizes (window resize, etc.)
const _resizeObs = new ResizeObserver(() => {
  if (_bodyLayer && !canvasEl.classList.contains('user-moved-body')) {
    fitBodyToCanvas();
  }
});
_resizeObs.observe(canvasEl);

// ── Canvas pan + zoom ─────────────────────────────────────────────────
//
// All layers and the selection overlay live inside #canvas-content,
// which carries a translate + scale transform.  Layer coordinates
// remain in the *content's* untransformed coordinate space — drop
// positions and drag deltas are converted via screenToContent() /
// dividing by zoom so the math stays simple.
let _canvasPan  = { x: 0, y: 0 };
let _canvasZoom = 1;
const ZOOM_MIN = 0.15;
const ZOOM_MAX = 5;

function applyCanvasTransform() {
  canvasContent.style.transformOrigin = '0 0';
  canvasContent.style.transform =
    `translate(${_canvasPan.x}px, ${_canvasPan.y}px) scale(${_canvasZoom})`;
  if (zoomPctEl) zoomPctEl.textContent = `${Math.round(_canvasZoom * 100)}%`;
  refreshStatusBar();
}

// Photoshop-style status bar at the bottom of the stage.  Shows zoom %,
// layer count, currently-selected layer name, outfit cost (set by
// refreshOutfitCost), and a "? shortcuts" affordance.
function refreshStatusBar() {
  const zEl = $('status-zoom');
  const lEl = $('status-layers');
  const sEl = $('status-selected');
  if (zEl) zEl.textContent = `${Math.round(_canvasZoom * 100)}%`;
  if (lEl) lEl.textContent = `${_layers.length} layer${_layers.length === 1 ? '' : 's'}`;
  if (sEl) {
    const sel = (typeof _selectedId !== 'undefined') ? findLayer(_selectedId) : null;
    if (sel && !sel.isBody) {
      sEl.textContent = sel.name || 'item';
      sEl.classList.add('has-selection');
    } else if (sel && sel.isBody) {
      sEl.textContent = 'body';
      sEl.classList.add('has-selection');
    } else {
      sEl.textContent = '—';
      sEl.classList.remove('has-selection');
    }
  }
}
applyCanvasTransform();

// Convert a screen-space (clientX, clientY) to content-space coordinates.
function screenToContent(clientX, clientY) {
  const rect = canvasEl.getBoundingClientRect();
  return {
    x: ((clientX - rect.left) - _canvasPan.x) / _canvasZoom,
    y: ((clientY - rect.top)  - _canvasPan.y) / _canvasZoom,
  };
}

function zoomBy(factor, focusX = null, focusY = null) {
  const next = Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, _canvasZoom * factor));
  if (next === _canvasZoom) return;
  if (focusX != null && focusY != null) {
    // Keep the screen point under (focusX, focusY) anchored to the same
    // content point after zoom changes.
    const rect = canvasEl.getBoundingClientRect();
    const sx = focusX - rect.left;
    const sy = focusY - rect.top;
    const cx = (sx - _canvasPan.x) / _canvasZoom;
    const cy = (sy - _canvasPan.y) / _canvasZoom;
    _canvasZoom = next;
    _canvasPan.x = sx - cx * _canvasZoom;
    _canvasPan.y = sy - cy * _canvasZoom;
  } else {
    _canvasZoom = next;
  }
  applyCanvasTransform();
}

function resetCanvasView() {
  _canvasPan = { x: 0, y: 0 };
  _canvasZoom = 1;
  applyCanvasTransform();
}

zoomInBtn  ?.addEventListener('click', () => zoomBy(1.2));
zoomOutBtn ?.addEventListener('click', () => zoomBy(1 / 1.2));
zoomResetBtn?.addEventListener('click', resetCanvasView);

// Pan: drag on EMPTY canvas (target is canvas itself or the empty hint /
// the canvas-content background — i.e. no layer hit).  pointerdown that
// lands on a layer takes the layer-drag path instead.
let _panning = false, _panStart = { x: 0, y: 0 }, _panOrigStart = { x: 0, y: 0 };
function _isCanvasBackground(target) {
  return target === canvasEl || target === canvasContent || target === canvasEmpty;
}
canvasEl.addEventListener('pointerdown', e => {
  if (!_isCanvasBackground(e.target)) return;
  _panning      = true;
  _panStart     = { x: e.clientX, y: e.clientY };
  _panOrigStart = { ..._canvasPan };
  canvasEl.setPointerCapture(e.pointerId);
  canvasEl.classList.add('canvas-panning');
});
canvasEl.addEventListener('pointermove', e => {
  if (!_panning) return;
  _canvasPan.x = _panOrigStart.x + (e.clientX - _panStart.x);
  _canvasPan.y = _panOrigStart.y + (e.clientY - _panStart.y);
  applyCanvasTransform();
});
canvasEl.addEventListener('pointerup', e => {
  if (!_panning) return;
  _panning = false;
  try { canvasEl.releasePointerCapture(e.pointerId); } catch {}
  canvasEl.classList.remove('canvas-panning');
});

// Zoom: wheel on EMPTY canvas zooms toward the cursor.  Wheel on a
// layer still scales that layer (existing behaviour from
// attachLayerInteractions).
canvasEl.addEventListener('wheel', e => {
  if (!_isCanvasBackground(e.target)) return;
  e.preventDefault();
  const factor = e.deltaY > 0 ? (1 / 1.12) : 1.12;
  zoomBy(factor, e.clientX, e.clientY);
}, { passive: false });

// ── Right-sidebar body sliders ─────────────────────────────────────────
// Drag the body on the canvas to move it; everything else is driven by
// the sliders here, mirroring the previous side-panel UX.
// Bidirectional binding between sliders and matching number inputs.
// Whichever input the user touches fires _onBodyCtrlInput; that handler
// reads the event target, writes the value into _bodyLayer, and lets
// applyTransform → syncBodySliders push the canonical value back to
// BOTH inputs (slider + number) so they stay in sync.
// `input` fires on every value change (live as you drag), `change` fires
// on settle (mouseup, blur).  We push history on `change` only so a slow
// drag from 0 → 90 doesn't fill the undo stack with 90 micro-snapshots.
let _bodyDragSnapshotted = false;
function _onBodyCtrlInput(e) {
  if (!_bodyLayer) return;
  const t = e.currentTarget;
  const v = parseFloat(t.value);
  if (!Number.isFinite(v)) return;
  if (e.type === 'input' && !_bodyDragSnapshotted) {
    pushHistory();
    _bodyDragSnapshotted = true;
  }
  if (t === bodyScaleInp   || t === bodyScaleNum)   _bodyLayer.scale   = v;
  if (t === bodyRotateInp  || t === bodyRotateNum)  _bodyLayer.rot     = v;
  if (t === bodyOpacityInp || t === bodyOpacityNum) _bodyLayer.opacity = v;
  applyTransform(_bodyLayer);
  markBodyMoved();
}
function _onBodyCtrlChange() { _bodyDragSnapshotted = false; }
[bodyScaleInp, bodyRotateInp, bodyOpacityInp,
 bodyScaleNum, bodyRotateNum, bodyOpacityNum].forEach(el => {
  el?.addEventListener('input',  _onBodyCtrlInput);
  el?.addEventListener('change', _onBodyCtrlChange);
});

bodyResetBtn?.addEventListener('click', () => {
  if (!_bodyLayer) return;
  _bodyLayer.rot     = 0;
  _bodyLayer.opacity = 1;
  canvasEl.classList.remove('user-moved-body');
  fitBodyToCanvas();
  syncBodySliders();
});

// Body AI features — only valid for *uploaded* bodies, not the silhouette
const bodyBgBtn = $('body-bg-btn');
const bodyAiBtn = $('body-ai-btn');

bodyBgBtn?.addEventListener('click', async () => {
  if (!_bodyId) {
    toast('Upload a body image first — the silhouette placeholder doesn\'t need BG removal.', 'warn');
    return;
  }
  bodyBgBtn.disabled = true;
  const original = bodyBgBtn.textContent;
  bodyBgBtn.textContent = 'Working…';
  try {
    const r = await fetch(`/api/builder/bodies/${encodeURIComponent(_bodyId)}/remove-bg`,
                          { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      toast(`BG removal failed: ${d.note || d.error || r.status}`, 'error');
      console.warn('[body remove-bg]', d);
    } else {
      // Swap the body layer's image to the no-BG version (cache-bust!)
      const fresh = d.nobg_url + (d.nobg_url.includes('?') ? '&' : '?') + 't=' + Date.now();
      _bodyLayer.url    = fresh;
      _bodyLayer.el.src = fresh;
      _bodyLayer.el.onload = () => {
        applyTransform(_bodyLayer);
        if (_selectedId === BODY_LAYER_ID) updateOverlay();
      };
    }
  } catch (err) {
    toast(`BG removal failed: ${err.message}`, 'error');
  } finally {
    bodyBgBtn.disabled = false;
    bodyBgBtn.textContent = original;
  }
});

bodyAiBtn?.addEventListener('click', () => {
  if (!_bodyId) {
    toast('Upload a body image first — can\'t AI-edit the silhouette placeholder.', 'warn');
    return;
  }
  // Reuse the existing AI edit modal but route to the bodies endpoint
  openAiEditModal({
    name:   'Body',
    url:    _bodyLayer.url,
    isBody: true,
    _bodyStem: _bodyId,
  });
});

// ── Canvas: drag-drop from sidebar ─────────────────────────────────────
canvasEl.addEventListener('dragover', e => {
  if ([...e.dataTransfer.types].includes('text/x-clothing-url')) {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
    canvasEl.classList.add('drag-over');
  }
});
canvasEl.addEventListener('dragleave', () => canvasEl.classList.remove('drag-over'));
canvasEl.addEventListener('drop', e => {
  e.preventDefault();
  canvasEl.classList.remove('drag-over');
  const url  = e.dataTransfer.getData('text/x-clothing-url');
  const name = e.dataTransfer.getData('text/x-clothing-name') || 'item';
  if (!url) return;
  // Convert drop point to content-space so the layer lands under the cursor
  // even when the canvas is zoomed or panned.
  const pt = screenToContent(e.clientX, e.clientY);
  addLayer(url, name, pt.x, pt.y);
});

// ── Layer model ────────────────────────────────────────────────────────
function addLayer(url, name, dropX, dropY, opts = {}) {
  if (!opts.skipHistory) pushHistory();
  const id  = _nextLayerId++;
  const img = new Image();
  // No crossOrigin for the on-screen <img>: when Flask's static endpoint
  // doesn't return CORS headers, the browser silently fails the load and
  // the layer is invisible (which made the on-image handles appear in a
  // tiny cluster because naturalWidth was still 0 when overlay sized).
  img.className     = 'layer';
  img.draggable     = false;
  img.dataset.layerId = id;

  const layer = {
    id, url, name, el: img,
    x: dropX, y: dropY,
    // Real scale gets set in onload once we know the natural dimensions —
    // unless restoreState supplied one (during undo/load), in which case
    // we use that and skip the auto-fit.
    scale:   opts.scale   ?? 0.0001,
    rot:     opts.rot     ?? 0,
    opacity: opts.opacity ?? 1,
    z:       opts.z       ?? (_layers.length + 1),
  };
  _layers.push(layer);
  canvasContent.appendChild(img);
  attachLayerInteractions(layer);

  img.onload = () => {
    // Auto-fit only when no explicit scale was supplied (i.e. fresh drop,
    // not a restore from undo/load).  Auto-fit aims for ~35% canvas height.
    if (opts.scale == null) {
      const targetH = (canvasEl.clientHeight || 600) * 0.35;
      layer.scale = (targetH / img.naturalHeight) || 1;
    }
    applyTransform(layer);
    if (_selectedId === id) updateOverlay();
  };
  img.onerror = () => {
    img.alt = `Failed to load ${url}`;
    img.classList.add('layer-broken');
    console.warn('[layer] image failed to load:', url);
  };
  // Set src AFTER onload is wired so cached responses still trigger it
  img.src = url;
  applyTransform(layer);
  selectLayer(id);
}

function applyTransform(layer) {
  const { el, x, y, scale, rot, opacity, z } = layer;
  // translate(-50%, -50%) so x/y refers to the *centre* of the layer
  el.style.transform = `translate(-50%, -50%) translate(${x}px, ${y}px) rotate(${rot}deg) scale(${scale})`;
  el.style.left    = '0';
  el.style.top     = '0';
  el.style.opacity = opacity;
  el.style.zIndex  = z;
  if (_selectedId === layer.id) updateOverlay();
  if (layer.isBody) syncBodySliders();
}

// Reflect the body layer's current transform into BOTH the sliders and
// the matching number inputs in the right sidebar.  Round to a sensible
// precision so the number boxes don't show 14 decimal places.
function syncBodySliders() {
  if (!_bodyLayer) return;
  const scale   = +(_bodyLayer.scale  ).toFixed(3);
  const rot     = Math.round(_bodyLayer.rot);
  const opacity = +(_bodyLayer.opacity).toFixed(2);
  if (bodyScaleInp)   bodyScaleInp.value   = scale;
  if (bodyScaleNum)   bodyScaleNum.value   = scale;
  if (bodyRotateInp)  bodyRotateInp.value  = rot;
  if (bodyRotateNum)  bodyRotateNum.value  = rot;
  if (bodyOpacityInp) bodyOpacityInp.value = opacity;
  if (bodyOpacityNum) bodyOpacityNum.value = opacity;
}

// Position the selection overlay so it tightly wraps the selected layer's
// scaled bounding box (matched rotation, but NOT scaled — handles stay a
// constant pixel size).  Body layer is excluded — it uses the right-sidebar
// sliders instead of on-image handles.
function updateOverlay() {
  const layer = findLayer(_selectedId);
  if (!layer || layer.isBody) {
    layerOverlay.classList.add('hidden');
    return;
  }

  // If the image is still loading, hide the overlay and re-run when it's
  // ready.  Stops the "tiny cluster of handles in the middle" symptom
  // when naturalWidth is still 0.
  if (!layer.el.naturalWidth) {
    layerOverlay.classList.add('hidden');
    layer.el.addEventListener('load', () => {
      if (_selectedId === layer.id) updateOverlay();
    }, { once: true });
    return;
  }

  const w = layer.el.naturalWidth  * layer.scale;
  const h = layer.el.naturalHeight * layer.scale;
  layerOverlay.classList.remove('hidden');
  layerOverlay.classList.toggle('body-overlay', !!layer.isBody);
  layerOverlay.style.left   = '0';
  layerOverlay.style.top    = '0';
  layerOverlay.style.width  = w + 'px';
  layerOverlay.style.height = h + 'px';
  layerOverlay.style.transform =
    `translate(-50%, -50%) translate(${layer.x}px, ${layer.y}px) rotate(${layer.rot}deg)`;
}

function findLayer(id) {
  if (id === BODY_LAYER_ID) return _bodyLayer;
  return _layers.find(l => l.id === id);
}

// ── Pointer interactions: drag, wheel-to-scale, shift-wheel-to-rotate ──
function attachLayerInteractions(layer) {
  const el = layer.el;
  let dragging = false;
  let startCanvasX = 0, startCanvasY = 0, startLayerX = 0, startLayerY = 0;

  el.addEventListener('pointerdown', e => {
    e.preventDefault();
    selectLayer(layer.id);
    pushHistory();    // snapshot the pre-drag state for undo
    dragging = true;
    el.setPointerCapture(e.pointerId);
    const rect = canvasEl.getBoundingClientRect();
    startCanvasX = e.clientX - rect.left;
    startCanvasY = e.clientY - rect.top;
    startLayerX  = layer.x;
    startLayerY  = layer.y;
  });
  el.addEventListener('pointermove', e => {
    if (!dragging) return;
    const rect = canvasEl.getBoundingClientRect();
    let nx = startLayerX + ((e.clientX - rect.left) - startCanvasX) / _canvasZoom;
    let ny = startLayerY + ((e.clientY - rect.top)  - startCanvasY) / _canvasZoom;
    // Snap to body's centre x (12 px in content-space) when dragging clothing
    if (!layer.isBody && _bodyLayer) {
      const dx = Math.abs(nx - _bodyLayer.x);
      if (dx <= 12 / _canvasZoom) {
        nx = _bodyLayer.x;
        showSnapGuide(_bodyLayer.x);
      } else {
        hideSnapGuide();
      }
    }
    layer.x = nx; layer.y = ny;
    applyTransform(layer);
    if (layer.isBody) markBodyMoved();
  });
  el.addEventListener('pointerup', () => { hideSnapGuide(); });
  el.addEventListener('pointerup', e => {
    dragging = false;
    el.releasePointerCapture(e.pointerId);
  });

  el.addEventListener('wheel', e => {
    if (_selectedId !== layer.id) return;
    e.preventDefault();
    if (e.shiftKey) {
      layer.rot = clamp(layer.rot + (e.deltaY > 0 ? 4 : -4), -180, 180);
    } else {
      const factor = e.deltaY > 0 ? 0.93 : 1.07;
      layer.scale = clamp(layer.scale * factor, 0.05, 3);
    }
    applyTransform(layer);
    syncControlsFromLayer(layer);
  }, { passive: false });
}

// ── Selection ──────────────────────────────────────────────────────────
function selectLayer(id) {
  _selectedId = id;
  _layers.forEach(l => l.el.classList.toggle('selected', l.id === id));
  if (_bodyLayer) _bodyLayer.el.classList.toggle('selected', id === BODY_LAYER_ID);
  updateOverlay();
}

function moveZ(delta) {
  const layer = findLayer(_selectedId);
  if (!layer || layer.isBody) return;        // body always at z=0
  layer.z = Math.max(1, layer.z + delta);
  applyTransform(layer);
}

// ── On-image handle interactions ───────────────────────────────────────
// Each handle gets its own pointerdown handler that tracks the mouse and
// drives one specific transform on the selected layer:
//   • corner handles → uniform scale around layer centre
//   • rotate handle  → rotation around layer centre
//   • delete / edit / back / fwd → discrete actions
layerOverlay.addEventListener('pointerdown', e => {
  const handleEl = e.target.closest('.handle');
  if (!handleEl) return;
  const layer = findLayer(_selectedId);
  if (!layer) return;
  const kind = handleEl.dataset.handle;

  // Discrete-action handles return immediately
  if (kind === 'delete') {
    if (!layer.isBody) deleteSelected();
    return;
  }
  if (kind === 'edit') {
    openAiEditModal(layer);
    return;
  }
  if (kind === 'back')  { moveZ(-1); return; }
  if (kind === 'fwd')   { moveZ(+1); return; }

  e.preventDefault();
  e.stopPropagation();
  pushHistory();   // snapshot pre-handle-drag state for undo
  handleEl.setPointerCapture(e.pointerId);

  // Convert pointer to CONTENT-SPACE so the math works at any zoom level.
  const start  = screenToContent(e.clientX, e.clientY);
  const startDist  = Math.hypot(start.x - layer.x, start.y - layer.y) || 1;
  const startAngle = Math.atan2(start.y - layer.y, start.x - layer.x);
  const startScale = layer.scale;
  const startRot   = layer.rot;

  function onMove(ev) {
    const m = screenToContent(ev.clientX, ev.clientY);
    if (kind === 'scale') {
      const dist = Math.hypot(m.x - layer.x, m.y - layer.y);
      layer.scale = clamp(startScale * (dist / startDist), 0.05, 5);
    } else if (kind === 'rotate') {
      const a = Math.atan2(m.y - layer.y, m.x - layer.x);
      layer.rot = clamp(startRot + (a - startAngle) * 180 / Math.PI, -180, 180);
    }
    applyTransform(layer);
    if (layer.isBody) markBodyMoved();
  }
  function onUp(ev) {
    handleEl.releasePointerCapture?.(ev.pointerId);
    document.removeEventListener('pointermove', onMove);
    document.removeEventListener('pointerup',   onUp);
  }
  document.addEventListener('pointermove', onMove);
  document.addEventListener('pointerup',   onUp);
});
function deleteSelected() {
  const layer = findLayer(_selectedId);
  if (!layer || layer.isBody) return;
  pushHistory();
  layer.el.remove();
  _layers = _layers.filter(l => l.id !== layer.id);
  selectLayer(null);
}

// Detect when the user manually moved the body so the resize-observer
// doesn't keep re-centring it on every window resize.
function markBodyMoved() {
  canvasEl.classList.add('user-moved-body');
}

// Keyboard shortcuts (only when not typing into an input/textarea)
document.addEventListener('keydown', e => {
  const tag = (document.activeElement?.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return;

  const mod = e.metaKey || e.ctrlKey;

  // Undo / redo
  if (mod && e.key.toLowerCase() === 'z' && !e.shiftKey) {
    e.preventDefault();
    undo();
    return;
  }
  if (mod && (e.key.toLowerCase() === 'y' ||
              (e.key.toLowerCase() === 'z' && e.shiftKey))) {
    e.preventDefault();
    redo();
    return;
  }
  // Duplicate selected clothing layer
  if (mod && e.key.toLowerCase() === 'd' && _selectedId) {
    e.preventDefault();
    duplicateSelected();
    return;
  }
  // Save Look
  if (mod && e.key.toLowerCase() === 's') {
    e.preventDefault();
    openSaveLookModal();
    return;
  }

  if ((e.key === 'Delete' || e.key === 'Backspace') && _selectedId) {
    const layer = findLayer(_selectedId);
    if (layer && !layer.isBody) deleteSelected();
    return;
  }
  if (e.key === 'Escape') {
    if (_selectedId) selectLayer(null);
    return;
  }
  if ((e.key === '[' || e.key === ']') && _selectedId) {
    e.preventDefault();
    moveZ(e.key === '[' ? -1 : +1);
    return;
  }
  if (e.key === ' ' && _selectedId) {
    e.preventDefault();
    const layer = findLayer(_selectedId);
    if (layer) openAiEditModal(layer);
  }
});

function duplicateSelected() {
  const layer = findLayer(_selectedId);
  if (!layer || layer.isBody) return;
  pushHistory();
  // Offset the duplicate by ~24px in content-space so it's visible
  addLayer(layer.url, layer.name, layer.x + 24, layer.y + 24, {
    scale: layer.scale, rot: layer.rot, opacity: layer.opacity,
    z: (_layers.length + 1),
    skipHistory: true,
  });
}

// ── AI edit modal ──────────────────────────────────────────────────────
const aiModal      = $('ai-edit-modal');
const aiSubText    = $('ai-edit-sub');
const aiPromptInp  = $('ai-edit-prompt');
const aiStatusEl   = $('ai-edit-status');
const aiGoBtn      = $('ai-edit-go');
const aiCancelBtn  = $('ai-edit-cancel');
let _aiEditTarget  = null;

function openAiEditModal(layer) {
  if (!layer) return;
  _aiEditTarget = layer;
  aiSubText.textContent = layer.isBody
    ? 'Describe how you want to alter the body image. The result is saved as a new wardrobe item.'
    : `Describe how you'd like to change "${layer.name}". The result is saved as a new wardrobe item.`;
  aiPromptInp.value = '';
  setAiStatus('');
  aiGoBtn.disabled = false;
  aiModal.classList.remove('hidden');
  setTimeout(() => aiPromptInp.focus(), 0);
}
function closeAiEditModal() {
  aiModal.classList.add('hidden');
  _aiEditTarget = null;
}
aiCancelBtn.addEventListener('click', closeAiEditModal);
aiModal.addEventListener('click', e => { if (e.target === aiModal) closeAiEditModal(); });
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !aiModal.classList.contains('hidden')) closeAiEditModal();
});

aiGoBtn.addEventListener('click', runAiEdit);
async function runAiEdit() {
  const prompt = (aiPromptInp.value || '').trim();
  if (!prompt) { setAiStatus('Type a prompt first.', 'error'); return; }
  if (!_aiEditTarget) return;
  setAiStatus('Sending to Nano Banana 2…');
  aiGoBtn.disabled = true;

  // Route to /bodies/.../edit when the target is the body, /clothes/edit otherwise
  const isBodyTarget = !!_aiEditTarget._bodyStem;
  const endpoint     = isBodyTarget
    ? `/api/builder/bodies/${encodeURIComponent(_aiEditTarget._bodyStem)}/edit`
    : '/api/builder/clothes/edit';
  const payload = isBodyTarget
    ? { prompt }
    : { image_url: _aiEditTarget.url, name: _aiEditTarget.name || 'item', prompt };

  try {
    const r = await fetch(endpoint, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify(payload),
    });
    const data = await r.json();
    if (!r.ok || data.error) {
      setAiStatus(`Failed: ${data.error || data.note || r.statusText}`, 'error');
      aiGoBtn.disabled = false;
      return;
    }
    setAiStatus(
      isBodyTarget
        ? `Saved as new body "${data.name}". Pick it from the body grid.`
        : `Saved as "${data.name}". Drag from the wardrobe to use it.`,
      'good',
    );
    if (isBodyTarget) refreshBodies();
    else              refreshClothes();
    setTimeout(closeAiEditModal, 1400);
  } catch (err) {
    setAiStatus(`Failed: ${err.message}`, 'error');
    aiGoBtn.disabled = false;
  }
}
function setAiStatus(msg, kind = '') {
  aiStatusEl.textContent = msg;
  aiStatusEl.className   = 'status-msg' + (kind ? ' ' + kind : '');
}

// Click empty canvas → deselect
canvasEl.addEventListener('pointerdown', e => {
  if (e.target === canvasEl || e.target === canvasEmpty) selectLayer(null);
});

// ── Upload buttons (shared file input) ─────────────────────────────────
let _uploadTarget = null;
document.querySelectorAll('.panel-add').forEach(btn => {
  btn.addEventListener('click', () => {
    _uploadTarget = btn.dataset.target;
    fileInput.click();
  });
});
fileInput.addEventListener('change', async () => {
  const file = fileInput.files?.[0];
  if (!file || !_uploadTarget) return;
  const dataUri = await fileToDataUri(file);
  const name = file.name.replace(/\.[^.]+$/, '');
  try {
    if (_uploadTarget === 'body') {
      const created = await Bodies.upload(dataUri, name);
      await refreshBodies();
      setBody(created);
    } else if (_uploadTarget === 'clothes') {
      await Clothes.upload(dataUri, name);
      await refreshClothes();
    }
  } catch (err) {
    toast(`Upload failed: ${err.message}`, 'error');
  } finally {
    fileInput.value = '';
    _uploadTarget = null;
  }
});

// ── Save Look (modal) ──────────────────────────────────────────────────
const saveLookModal   = $('save-look-modal');
const saveLookPreview = $('save-look-preview');
const saveLookName    = $('save-look-name');
const saveLookStatus  = $('save-look-status');
const saveLookGo      = $('save-look-go');
const saveLookCancel  = $('save-look-cancel');
let _saveLookSnap = null;

async function openSaveLookModal() {
  if (!_bodyId && _layers.length === 0) {
    toast('Add a body image and at least one layer before saving.', 'warn');
    return;
  }
  saveLookStatus.textContent = '';
  saveLookStatus.className = 'status-msg';
  saveLookName.value = 'Look ' + new Date().toLocaleString();
  saveLookGo.disabled = false;
  saveLookModal.classList.remove('hidden');
  // Show a placeholder while snapshotting
  saveLookPreview.removeAttribute('src');
  try {
    _saveLookSnap = await snapshotCanvas();
    saveLookPreview.src = _saveLookSnap;
  } catch (err) {
    saveLookStatus.textContent = `Snapshot failed: ${err.message}`;
    saveLookStatus.className = 'status-msg error';
  }
  setTimeout(() => saveLookName.select(), 0);
}
function closeSaveLookModal() {
  saveLookModal.classList.add('hidden');
  _saveLookSnap = null;
}
$('btn-save-look').addEventListener('click', openSaveLookModal);
saveLookCancel.addEventListener('click', closeSaveLookModal);
saveLookModal.addEventListener('click', e => {
  if (e.target === saveLookModal) closeSaveLookModal();
});
saveLookName.addEventListener('keydown', e => {
  if (e.key === 'Enter') { e.preventDefault(); saveLookGo.click(); }
});
saveLookGo.addEventListener('click', async () => {
  const name = (saveLookName.value || '').trim();
  if (!name) {
    saveLookStatus.textContent = 'Name required.';
    saveLookStatus.className = 'status-msg error';
    return;
  }
  saveLookGo.disabled = true;
  saveLookStatus.textContent = 'Saving…';
  saveLookStatus.className = 'status-msg';
  try {
    const dataUri = _saveLookSnap || (await snapshotCanvas());
    const layers = _layers.map(l => ({
      url: l.url, name: l.name, x: l.x, y: l.y,
      scale: l.scale, rot: l.rot, opacity: l.opacity, z: l.z,
    }));
    await Looks.save(dataUri, name, layers, _bodyId);
    await refreshLooks();
    closeSaveLookModal();
  } catch (err) {
    saveLookStatus.textContent = `Save failed: ${err.message}`;
    saveLookStatus.className = 'status-msg error';
    saveLookGo.disabled = false;
  }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !saveLookModal.classList.contains('hidden')) {
    closeSaveLookModal();
  }
});

// ── Style Me (whole-canvas AI try-on) ──────────────────────────────────
const styleMeBtn      = $('btn-style-me');
const styleMeModal    = $('styleme-modal');
const styleMeInputs   = $('styleme-inputs-grid');
const styleMeImg      = $('styleme-result-img');
const styleMeEmpty    = $('styleme-empty');
const styleMeSpinner  = $('styleme-spinner');
const styleMeStatus   = $('styleme-status');
const styleMeGo       = $('styleme-go');
const styleMeCancel   = $('styleme-cancel');
const styleMeOpen     = $('styleme-open');

// Pixel-sample the dominant non-white, non-black colour of a single
// layer image.  Returns a "#RRGGBB" string or '' if it can't read pixels
// (CORS-tainted, load error, etc.).  Same bucket-then-rank algorithm as
// the palette strip below, but constrained to one image at a time.
async function extractDominantHex(url) {
  let img;
  try { img = await loadImage(url); } catch { return ''; }
  const SIZE = 48;
  const c = document.createElement('canvas');
  c.width = SIZE; c.height = SIZE;
  const ctx = c.getContext('2d', { willReadFrequently: true });
  try { ctx.drawImage(img, 0, 0, SIZE, SIZE); }
  catch { return ''; }
  let data;
  try { data = ctx.getImageData(0, 0, SIZE, SIZE).data; }
  catch { return ''; }
  const buckets = new Map();
  for (let i = 0; i < data.length; i += 4) {
    const r = data[i], g = data[i+1], b = data[i+2], a = data[i+3];
    if (a < 200) continue;
    if (r > 240 && g > 240 && b > 240) continue;
    if (r < 12  && g < 12  && b < 12)  continue;
    const key = ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4);
    const e = buckets.get(key);
    if (e) { e.count++; e.r += r; e.g += g; e.b += b; }
    else   { buckets.set(key, { count: 1, r, g, b }); }
  }
  if (buckets.size === 0) return '';
  const top = [...buckets.values()].sort((a, b) => b.count - a.count)[0];
  const r = Math.round(top.r / top.count);
  const g = Math.round(top.g / top.count);
  const b = Math.round(top.b / top.count);
  return '#' + [r, g, b].map(v => v.toString(16).padStart(2, '0')).join('');
}

const styleMePromptWrap = $('styleme-prompt-wrap');
const styleMePromptText = $('styleme-prompt-text');
const styleMeCostEl     = $('styleme-cost');
const styleMePreviewBtn = $('styleme-preview');
const styleMeSaveLook   = $('styleme-save-look');
let _styleMeLastResult  = null;     // last successful generation { url, prompt, ... }

// Pricing constants — must mirror tryon_api.estimate_tryon_cost so the
// up-front estimate (before the user clicks Generate) matches the
// backend's reported cost after the call.
const COST_VISION_PER_ITEM  = 0.0015;
const COST_IMAGE_GENERATION = 0.040;
function clientEstimateCost(itemCount, withImage) {
  const v = itemCount * COST_VISION_PER_ITEM;
  const i = withImage ? COST_IMAGE_GENERATION : 0;
  return { vision_usd: +v.toFixed(4), image_usd: +i.toFixed(4),
           total_usd: +(v + i).toFixed(4) };
}
function renderCostLine(cost, label = 'Estimated') {
  if (!styleMeCostEl) return;
  if (!cost) { styleMeCostEl.innerHTML = ''; return; }
  styleMeCostEl.innerHTML = `
    <span class="cost-tag">${label}: $${cost.total_usd.toFixed(3)}</span>
    <span class="cost-note">vision $${(cost.vision_usd ?? 0).toFixed(3)}
                            · image $${(cost.image_usd  ?? 0).toFixed(3)}</span>`;
}

async function openStyleMe() {
  if (_layers.length === 0) {
    toast('Add at least one clothing layer to the canvas first.', 'warn');
    return;
  }
  // Render inputs strip — body + every clothing layer.  We sample each
  // layer's dominant hex up-front so the user can sanity-check the
  // colour ring on each thumb BEFORE hitting Generate.
  styleMeInputs.innerHTML = '';
  if (_bodyLayer) {
    const t = document.createElement('div');
    t.className = 'styleme-thumb body';
    t.style.backgroundImage = `url('${_bodyLayer.url}')`;
    t.title = 'Body';
    styleMeInputs.appendChild(t);
  }
  _styleMeHexCache = new Map();    // layer-id → "#rrggbb"
  for (const l of _layers) {
    const t = document.createElement('div');
    t.className = 'styleme-thumb';
    t.style.backgroundImage = `url('${l.url}')`;
    t.title = l.name || 'item';
    styleMeInputs.appendChild(t);
    // Sample colour async, attach as a swatch ring once available
    extractDominantHex(l.url).then(hex => {
      if (!hex) return;
      _styleMeHexCache.set(l.id, hex);
      t.dataset.hex = hex;
      t.style.setProperty('--swatch', hex);
      t.title = `${l.name || 'item'} · ${hex}`;
    });
  }
  styleMeImg.classList.add('hidden');
  styleMeImg.removeAttribute('src');
  styleMeGrid?.classList.add('hidden');
  if (styleMeGrid) styleMeGrid.innerHTML = '';
  styleMeOpen.classList.add('hidden');
  styleMeOpen.removeAttribute('href');
  styleMeEmpty.classList.remove('hidden');
  styleMeEmpty.innerHTML = 'Click <strong>Generate</strong> to start.';
  styleMeSpinner.classList.add('hidden');
  styleMeStatus.textContent = '';
  styleMeStatus.className = 'status-msg';
  styleMePromptWrap.classList.add('hidden');
  styleMePromptText.value = '';
  styleMeSaveLook?.classList.add('hidden');
  styleMeRefineWrap?.classList.add('hidden');
  if (styleMeRefinePrompt) styleMeRefinePrompt.value = '';
  _styleMeLastResult = null;
  styleMeGo.disabled = false;
  styleMeGo.textContent = 'Generate';
  // Sync the modal controls to the saved AI defaults
  const ai = getAiSettings();
  if (styleMeNSelect)    styleMeNSelect.value    = String(ai.n_candidates || 1);
  if (styleMePoseSelect) styleMePoseSelect.value = ai.pose || '';
  // Up-front cost estimate using current model + N selection
  refreshStyleMeCostLine();
  styleMeModal.classList.remove('hidden');
}
let _styleMeHexCache = new Map();
function closeStyleMe() { styleMeModal.classList.add('hidden'); }

styleMeBtn?.addEventListener('click', openStyleMe);
styleMeCancel?.addEventListener('click', closeStyleMe);
styleMeModal?.addEventListener('click', e => {
  if (e.target === styleMeModal) closeStyleMe();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !styleMeModal.classList.contains('hidden')) closeStyleMe();
});

// Single dispatcher used by both buttons.  `mode = 'preview'` skips the
// image generation; otherwise the full call runs (and uses the user's
// edited prompt verbatim if they've modified the textarea).
async function runStyleMe(mode) {
  styleMeGo.disabled        = true;
  styleMePreviewBtn.disabled = true;
  styleMeImg.classList.add('hidden');
  styleMeOpen.classList.add('hidden');
  styleMeSaveLook?.classList.add('hidden');
  styleMeEmpty.classList.add('hidden');
  styleMeSpinner.classList.remove('hidden');
  styleMeStatus.textContent = mode === 'preview'
    ? 'Building prompt (vision only, no image gen)…'
    : 'Sending to Nano Banana 2 (may take 20–40s)…';
  styleMeStatus.className = 'status-msg';

  // Decide whether the user has edited the prompt (and we should use
  // theirs instead of letting the backend rebuild it from scratch).
  const userPrompt = (styleMePromptText.value || '').trim();
  const useOverride = mode === 'generate' && userPrompt &&
                      userPrompt !== _styleMeLastResult?.prompt;

  // Make sure every layer has a hex sample
  for (const l of _layers) {
    if (!_styleMeHexCache.has(l.id)) {
      const h = await extractDominantHex(l.url);
      if (h) _styleMeHexCache.set(l.id, h);
    }
  }
  const layers = _layers.map(l => ({
    url:       l.url,
    name:      l.name,
    color_hex: _styleMeHexCache.get(l.id) || '',
  }));

  const payload = { body_id: _bodyId, layers, mode };
  if (useOverride) payload.prompt_override = userPrompt;
  // Pipe optional user measurements (Settings > Body) so the AI prompt
  // can mention size + body shape.  Only sent when at least one value
  // exists in localStorage.
  const m = getStoredMeasurements();
  if (Object.keys(m).length) payload.measurements = m;
  // AI settings: model + N + pose.  Style Me modal controls override the
  // settings defaults when present (e.g. user bumps to 4 candidates just
  // for this run).
  // Resolve effective ids — custom override beats dropdown selection
  const imgM = effectiveImageModel();
  const visM = effectiveVisionModel();
  if (imgM) payload.image_model  = imgM;
  if (visM) payload.vision_model = visM;
  const ai = getAiSettings();
  const nFromModal   = parseInt(styleMeNSelect?.value, 10) || ai.n_candidates || 1;
  const poseFromModal = (styleMePoseSelect?.value || '').trim() || ai.pose || '';
  if (nFromModal)    payload.n_candidates = nFromModal;
  if (poseFromModal) payload.pose         = poseFromModal;

  try {
    const r = await fetch('/api/builder/styleme', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify(payload),
    });
    const d = await r.json();
    styleMeSpinner.classList.add('hidden');

    // Always reveal + populate the prompt textarea (so the user can edit
    // and re-generate even after a failure).
    if (d.prompt) {
      styleMePromptText.value = d.prompt;
      styleMePromptWrap.classList.remove('hidden');
      styleMePromptWrap.open = true;
    }
    if (d.cost) renderCostLine(d.cost, mode === 'preview' ? 'Cost (preview)' : 'Cost');

    if (!r.ok || d.error) {
      styleMeStatus.textContent = `Failed: ${d.error || r.statusText}`;
      styleMeStatus.className = 'status-msg error';
      styleMeEmpty.classList.remove('hidden');
      return;
    }

    if (mode === 'preview') {
      // Preview only — show "ready to generate" hint
      styleMeEmpty.classList.remove('hidden');
      styleMeEmpty.innerHTML = 'Prompt built. Edit above if you want, then click <strong>Generate</strong>.';
      styleMeStatus.textContent = `Prompt ready (${d.item_count} item(s)). Editing it skips the next vision pass.`;
      styleMeStatus.className = 'status-msg good';
      _styleMeLastResult = { url: '', prompt: d.prompt, per_item: d.per_item };
      return;
    }

    // Real generation succeeded — show the image(s)
    const cands = (d.candidates || [{ url: d.url }]).filter(c => c.url);
    renderStyleMeCandidates(cands);
    styleMeOpen.href = d.url;
    styleMeOpen.classList.remove('hidden');
    styleMeSaveLook?.classList.remove('hidden');
    styleMeRefineWrap?.classList.remove('hidden');
    _styleMeLastResult = {
      url: d.url, prompt: d.prompt, per_item: d.per_item,
      candidates: cands,
    };
    const hexBits = (d.per_item || [])
      .filter(p => p.color_hex)
      .map(p => `${p.type}=${p.color_hex}`)
      .join(', ');
    const nLabel = cands.length > 1 ? ` · ${cands.length} variations` : '';
    styleMeStatus.textContent =
      `Styled ${d.item_count} item(s)${nLabel}` +
      (hexBits ? ` (${hexBits})` : '') +
      `. Click any image to view; "Save as Look" keeps the active one.`;
    styleMeStatus.className = 'status-msg good';
  } catch (err) {
    styleMeSpinner.classList.add('hidden');
    styleMeEmpty.classList.remove('hidden');
    styleMeStatus.textContent = `Failed: ${err.message}`;
    styleMeStatus.className = 'status-msg error';
  } finally {
    styleMeGo.disabled        = false;
    styleMePreviewBtn.disabled = false;
    // Re-label generate to indicate edited-prompt mode
    const edited = (styleMePromptText.value || '').trim();
    styleMeGo.textContent = (edited && edited !== _styleMeLastResult?.prompt)
      ? 'Re-generate (edited)'
      : (_styleMeLastResult?.url ? 'Re-generate' : 'Generate');
  }
}

styleMeGo?.addEventListener('click',      () => runStyleMe('generate'));
styleMePreviewBtn?.addEventListener('click', () => runStyleMe('preview'));

// Update the generate button label live as the user types in the prompt
styleMePromptText?.addEventListener('input', () => {
  const edited = (styleMePromptText.value || '').trim();
  styleMeGo.textContent = (edited && edited !== _styleMeLastResult?.prompt)
    ? 'Re-generate (edited)'
    : (_styleMeLastResult?.url ? 'Re-generate' : 'Generate');
});

// Save the last-generated AI image as a Look (carrying the editable
// layer config so the look stays loadable like any other).
// Save the AI image directly (no naming dialog — uses an auto-generated
// timestamp slug; the user can rename later by deleting + saving a fresh
// canvas snapshot if they care).  Carries the layer config so the look
// stays loadable on the canvas.
// Save the currently-active AI candidate as a Look.  The "active" one
// is whatever the user clicked on in the candidate grid (defaults to the
// first successful candidate).
styleMeSaveLook?.addEventListener('click', async () => {
  const url = _styleMeActiveUrl || _styleMeLastResult?.url;
  if (!url) return;
  const name = 'AI Look ' + new Date().toLocaleString();
  styleMeSaveLook.disabled = true;
  styleMeSaveLook.textContent = 'Saving…';
  try {
    const layers = _layers.map(l => ({
      url: l.url, name: l.name, x: l.x, y: l.y,
      scale: l.scale, rot: l.rot, opacity: l.opacity, z: l.z,
    }));
    const r = await fetch('/api/builder/looks', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({
        source_url: url,
        name, layers, body_id: _bodyId,
        from_ai: true,
        prompt: _styleMeLastResult?.prompt || '',
      }),
    });
    const d = await r.json();
    if (!r.ok || d.error) throw new Error(d.error || r.statusText);
    styleMeStatus.textContent = `Saved as look "${d.name}".`;
    styleMeStatus.className = 'status-msg good';
    toast(`Saved AI look · check the Saved Looks panel`, 'good');
    refreshLooks();
  } catch (err) {
    toast(`Save failed: ${err.message}`, 'error');
  } finally {
    styleMeSaveLook.disabled = false;
    styleMeSaveLook.textContent = 'Save as Look ✨';
  }
});

$('btn-clear-canvas').addEventListener('click', () => {
  if (!_layers.length) return;
  if (!confirm(`Remove ${_layers.length} layer(s) from the canvas?`)) return;
  _layers.forEach(l => l.el.remove());
  _layers = [];
  selectLayer(null);
});

// Render every layer (body first, then clothes by z) into an offscreen
// canvas using the same transform model as the on-screen DOM layers.
async function snapshotCanvas() {
  const rect = canvasEl.getBoundingClientRect();
  const w = Math.max(1, Math.round(rect.width));
  const h = Math.max(1, Math.round(rect.height));
  const c = document.createElement('canvas');
  c.width = w; c.height = h;
  const ctx = c.getContext('2d');

  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, w, h);

  // Body first (z=0), then clothing layers in z-order.
  const ordered = [
    ...(_bodyLayer ? [_bodyLayer] : []),
    ...[..._layers].sort((a, b) => a.z - b.z),
  ];
  for (const l of ordered) {
    const img = await loadImage(l.url);
    ctx.save();
    ctx.globalAlpha = l.opacity;
    ctx.translate(l.x, l.y);
    ctx.rotate(l.rot * Math.PI / 180);
    ctx.scale(l.scale, l.scale);
    ctx.drawImage(img, -img.width / 2, -img.height / 2);
    ctx.restore();
  }
  return c.toDataURL('image/png');
}

function loadImage(url) {
  return new Promise((res, rej) => {
    const im = new Image();
    im.crossOrigin = 'anonymous';
    im.onload = () => res(im);
    im.onerror = rej;
    im.src = url;
  });
}
// ── Toast notifications ────────────────────────────────────────────────
// Tiny non-blocking notifications stacked bottom-right.  Replace alert()
// for non-critical UX flows; auto-dismiss after `ttl` ms.
const _toastContainer = $('toast-container');
const TOAST_ICONS = { good: '✓', error: '⚠', warn: '!', info: 'ℹ' };
function toast(msg, kind = 'info', ttl = 3500) {
  if (!_toastContainer) { console.log(`[${kind}]`, msg); return; }
  const el = document.createElement('div');
  el.className = `toast toast-${kind}`;
  el.innerHTML = `
    <span class="toast-icon">${TOAST_ICONS[kind] || 'ℹ'}</span>
    <span class="toast-msg"></span>
    <button class="toast-x" aria-label="Dismiss">×</button>`;
  el.querySelector('.toast-msg').textContent = msg;
  const remove = () => {
    el.classList.add('leaving');
    el.addEventListener('animationend', () => el.remove(), { once: true });
  };
  el.querySelector('.toast-x').addEventListener('click', remove);
  _toastContainer.appendChild(el);
  if (ttl > 0) setTimeout(remove, ttl);
  return el;
}

// ── Settings (body measurements + key reference) ───────────────────────
const MEASUREMENT_KEYS = ['height', 'weight', 'chest', 'waist', 'hips', 'neck'];
const MEASUREMENT_STORE = 'cw_measurements';
function getStoredMeasurements() {
  try {
    const m = JSON.parse(localStorage.getItem(MEASUREMENT_STORE) || '{}');
    const out = {};
    for (const k of MEASUREMENT_KEYS) {
      const v = parseFloat(m[k]);
      if (Number.isFinite(v) && v > 0) out[k] = v;
    }
    return out;
  } catch { return {}; }
}
function setStoredMeasurements(m) {
  localStorage.setItem(MEASUREMENT_STORE, JSON.stringify(m));
}

const settingsModal     = $('settings-modal');
const settingsCloseBtn  = $('settings-close');
const settingsBtn       = $('btn-settings');
const measurementsSaved = $('m-saved');
const measurementInputs = MEASUREMENT_KEYS.reduce((acc, k) => {
  acc[k] = $(`m-${k}`);
  return acc;
}, {});

function openSettings() {
  const stored = getStoredMeasurements();
  for (const k of MEASUREMENT_KEYS) {
    if (measurementInputs[k]) measurementInputs[k].value = stored[k] ?? '';
  }
  measurementsSaved.textContent = '';
  measurementsSaved.className = 'status-msg';
  settingsModal.classList.remove('hidden');
}
function closeSettings() { settingsModal.classList.add('hidden'); }

function saveMeasurementsFromInputs() {
  const stored = getStoredMeasurements();
  for (const k of MEASUREMENT_KEYS) {
    const v = parseFloat(measurementInputs[k]?.value);
    if (Number.isFinite(v) && v > 0) stored[k] = v;
    else delete stored[k];
  }
  setStoredMeasurements(stored);
  const count = Object.keys(stored).length;
  measurementsSaved.textContent = count
    ? `Saved (${count} field${count === 1 ? '' : 's'}).`
    : 'Cleared.';
  measurementsSaved.className = 'status-msg good';
}

settingsBtn?.addEventListener('click', openSettings);
settingsCloseBtn?.addEventListener('click', closeSettings);
settingsModal?.addEventListener('click', e => {
  if (e.target === settingsModal) closeSettings();
});
$('m-clear')?.addEventListener('click', () => {
  for (const k of MEASUREMENT_KEYS) {
    if (measurementInputs[k]) measurementInputs[k].value = '';
  }
  setStoredMeasurements({});
  measurementsSaved.textContent = 'Cleared.';
  measurementsSaved.className = 'status-msg';
});
MEASUREMENT_KEYS.forEach(k => {
  measurementInputs[k]?.addEventListener('input', saveMeasurementsFromInputs);
});

// ── Keyboard shortcut overlay (?) ──────────────────────────────────────
const shortcutsOverlay = $('shortcuts-overlay');
function toggleShortcuts() {
  shortcutsOverlay.classList.toggle('hidden');
}
shortcutsOverlay?.addEventListener('click', e => {
  if (e.target === shortcutsOverlay) shortcutsOverlay.classList.add('hidden');
});
document.addEventListener('keydown', e => {
  // `?` (Shift + /) outside text fields → toggle shortcuts overlay
  const tag = (document.activeElement?.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
  if (e.key === '?') {
    e.preventDefault();
    toggleShortcuts();
    return;
  }
  if (e.key === 'Escape') {
    if (!shortcutsOverlay.classList.contains('hidden')) shortcutsOverlay.classList.add('hidden');
    if (!settingsModal.classList.contains('hidden'))    closeSettings();
  }
});

// ── Surprise Me — pick a harmonious top + bottom from the wardrobe ─────
//
// Algorithm:
//   1. Group wardrobe by inferred / sidecar `type`
//   2. Pick a random top
//   3. Score every bottom by hex distance + harmony bias and pick the
//      best one.  We use OkLab-ish distance: just RGB Euclidean is fine
//      for a quick MVP.
//   4. Drop both onto the canvas, replacing any existing layers.
function _hexToRgb(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex || '');
  if (!m) return null;
  const n = parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
function _rgbDist(a, b) {
  if (!a || !b) return 999;
  return Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
}
function _scoreOutfit(topHex, botHex) {
  const a = _hexToRgb(topHex), b = _hexToRgb(botHex);
  if (!a || !b) return 0;
  const d = _rgbDist(a, b);
  // Sweet spot around 80–180 RGB-distance: too close = drab, too far = clash
  if (d < 30)  return 0.2;
  if (d < 80)  return 0.6;
  if (d < 180) return 1.0;
  if (d < 240) return 0.7;
  return 0.4;
}

const surpriseBtn = $('btn-surprise');
surpriseBtn?.addEventListener('click', async () => {
  // Use the wardrobe cache built by renderClothes
  const all = _clothesAll || [];
  if (all.length < 2) {
    toast('Need at least two wardrobe items to surprise you.', 'warn');
    return;
  }
  const groups = {};
  for (const c of all) {
    const t = (c.meta?.type || _classifyClothing(c)).toLowerCase();
    (groups[t] ||= []).push(c);
  }
  const tops    = groups.top    || [];
  const bottoms = groups.bottom || [];
  if (!tops.length || !bottoms.length) {
    toast('Need at least one top and one bottom in your wardrobe.', 'warn');
    return;
  }
  const top = tops[Math.floor(Math.random() * tops.length)];
  const topHex = top.meta?.color_hex || '';
  // Score every bottom against this top, soft-randomise the top-3
  const scored = bottoms.map(b => ({
    item:  b,
    score: _scoreOutfit(topHex, b.meta?.color_hex || '') + Math.random() * 0.15,
  })).sort((a, b) => b.score - a.score);
  const bottom = scored[0].item;

  // Wipe the canvas (with undo support) and drop the picks
  pushHistory();
  _layers.forEach(l => l.el.remove());
  _layers = [];
  selectLayer(null);
  // Centre both on the body
  const cw = canvasEl.clientWidth, ch = canvasEl.clientHeight;
  const cx = cw / 2;
  // Top above midline, bottom below
  addLayer(top.url,    top.name,    cx, ch * 0.42, { skipHistory: true });
  addLayer(bottom.url, bottom.name, cx, ch * 0.62, { skipHistory: true });
  toast(`Outfit: ${top.name} + ${bottom.name}`, 'good');
});

// ╔══════════════════════════════════════════════════════════╗
// ║  Review & Save modal (pre-save clothing review)          ║
// ╚══════════════════════════════════════════════════════════╝
// User clicks an image in the URL-fetch picker → this modal opens with
// all the scraped fields filled in + a thumbnail preview + a sampled
// dominant hex.  They tweak whatever's wrong and click Save.  Avoids
// the old "save now, fix later" UX.
const reviewModal      = $('review-modal');
const reviewPreviewImg = $('review-preview-img');
const reviewSwatch     = $('review-swatch');
const reviewHexLabel   = $('review-hex');
const reviewSourceLink = $('review-source');
const reviewStatus     = $('review-status');
const reviewSaveBtn    = $('review-save');
const reviewCancelBtn  = $('review-cancel');
const reviewFields = {
  name:        $('review-name'),
  type:        $('review-type'),
  color:       $('review-color'),
  color_hex:   $('review-color-hex'),
  fabric:      $('review-fabric'),
  price:       $('review-price'),
  retailer:    $('review-retailer'),
  description: $('review-description'),
};
let _reviewPending = null;    // raw scraped product, kept until Save

function openReviewClothing(product) {
  _reviewPending = product;
  reviewPreviewImg.src = product.proxy_url || product.image_url;
  const hex = product.color_hex || '';
  reviewSwatch.style.background = hex || 'transparent';
  reviewSwatch.title = hex || 'no hex sampled';
  reviewHexLabel.textContent = hex || '—';
  // Auto-classify based on name + description so the user starts with the
  // right Type chip selected (and can override if wrong).
  const guessedType = product.type ||
    _classifyClothing({ name: product.name, meta: { description: product.description } });
  reviewFields.name.value         = product.name        || '';
  reviewFields.type.value         = guessedType;
  reviewFields.color.value        = product.color       || '';
  reviewFields.color_hex.value    = hex;
  reviewFields.fabric.value       = product.fabric      || '';
  reviewFields.price.value        = product.price       || '';
  reviewFields.retailer.value     = product.retailer    || '';
  reviewFields.description.value  = product.description || '';
  if (product.product_url) {
    reviewSourceLink.href = product.product_url;
    reviewSourceLink.classList.remove('hidden');
  } else {
    reviewSourceLink.classList.add('hidden');
  }
  reviewStatus.textContent = '';
  reviewStatus.className = 'status-msg';
  reviewSaveBtn.disabled = false;
  reviewSaveBtn.textContent = 'Save to wardrobe';
  reviewModal.classList.remove('hidden');
  setTimeout(() => reviewFields.name.focus(), 0);
}
function closeReviewClothing() {
  reviewModal.classList.add('hidden');
  _reviewPending = null;
}
reviewCancelBtn?.addEventListener('click', closeReviewClothing);
reviewModal?.addEventListener('click', e => {
  if (e.target === reviewModal) closeReviewClothing();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !reviewModal.classList.contains('hidden')) closeReviewClothing();
});
reviewSaveBtn?.addEventListener('click', async () => {
  if (!_reviewPending) return;
  reviewSaveBtn.disabled = true;
  reviewSaveBtn.textContent = 'Saving…';
  try {
    // Server downloads the image_url itself (preserves orig source); we
    // ship it the user-edited metadata in addition to the original.
    const r = await fetch('/api/builder/clothes', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({
        image_url:    _reviewPending.image_url,
        name:         reviewFields.name.value,
        type:         reviewFields.type.value,
        color:        reviewFields.color.value,
        color_hex:    reviewFields.color_hex.value,
        fabric:       reviewFields.fabric.value,
        price:        reviewFields.price.value,
        currency:     _reviewPending.currency || 'GBP',
        retailer:     reviewFields.retailer.value,
        product_url:  _reviewPending.product_url || '',
        description:  reviewFields.description.value,
      }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || `${r.status}`);
    // The backend auto-samples its own hex; if the user kept theirs we
    // need to PATCH it back so the sidecar reflects what they reviewed.
    const userHex = (reviewFields.color_hex.value || '').trim();
    if (d.id && userHex && userHex !== (d.meta?.color_hex || '')) {
      await fetch(`/api/builder/clothes/${encodeURIComponent(d.id)}`, {
        method:  'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body:    JSON.stringify({ color_hex: userHex,
                                  type: reviewFields.type.value }),
      }).catch(() => {});
    }
    toast('Saved to wardrobe', 'good');
    closeReviewClothing();
    clothesUrlInput.value = '';
    setFetchStatus('');
    refreshClothes();
  } catch (err) {
    reviewStatus.textContent = `Save failed: ${err.message}`;
    reviewStatus.className = 'status-msg error';
    reviewSaveBtn.disabled = false;
    reviewSaveBtn.textContent = 'Try again';
  }
});


// ╔══════════════════════════════════════════════════════════╗
// ║  Left icon rail (Canva-style category switcher)          ║
// ╚══════════════════════════════════════════════════════════╝
// Each [data-rail] button on the rail maps to a [data-panel] section in
// the sidebar.  Clicking a rail item shows ONLY that panel and marks the
// rail item as active.  Last selection persisted to localStorage so the
// user re-opens to the same workspace.
const RAIL_STORE = 'cw_rail_active';
function setActiveRail(name) {
  if (!name) return;
  document.querySelectorAll('[data-rail]').forEach(b =>
    b.classList.toggle('is-active', b.dataset.rail === name));
  document.querySelectorAll('[data-panel]').forEach(p =>
    p.classList.toggle('is-visible', p.dataset.panel === name));
  localStorage.setItem(RAIL_STORE, name);
}
document.querySelectorAll('[data-rail]').forEach(btn => {
  btn.addEventListener('click', () => setActiveRail(btn.dataset.rail));
});
// Initial: restore persisted, default to 'wardrobe'
setActiveRail(localStorage.getItem(RAIL_STORE) || 'wardrobe');

// Auto-switch helpers — when the user does something body-related (clicks
// the AI Edit body button, etc.) we want them to see the bodies panel.
function switchToRail(name) { setActiveRail(name); }


// ╔══════════════════════════════════════════════════════════╗
// ║  Resizable + collapsible side panels                     ║
// ╚══════════════════════════════════════════════════════════╝
// Drag the gutters to resize, click the chevrons to collapse.  All state
// persisted to localStorage so widths + collapsed flags survive reloads.
const PANEL_STORE = 'cw_panel_layout';
const DEFAULT_LAYOUT = { left: 280, right: 240, collapsedLeft: false, collapsedRight: false };
const PANEL_MIN  = 200;
const PANEL_MAX  = 480;

function getPanelLayout() {
  try {
    const saved = JSON.parse(localStorage.getItem(PANEL_STORE) || '{}');
    return { ...DEFAULT_LAYOUT, ...saved };
  } catch { return { ...DEFAULT_LAYOUT }; }
}
function setPanelLayout(patch) {
  const next = { ...getPanelLayout(), ...patch };
  localStorage.setItem(PANEL_STORE, JSON.stringify(next));
  applyPanelLayout(next);
}
function applyPanelLayout(layout) {
  const appEl = $('app');
  if (!appEl) return;
  const L = Math.max(PANEL_MIN, Math.min(PANEL_MAX, layout.left  ?? 280));
  const R = Math.max(PANEL_MIN, Math.min(PANEL_MAX, layout.right ?? 240));
  appEl.classList.toggle('collapsed-left',  !!layout.collapsedLeft);
  appEl.classList.toggle('collapsed-right', !!layout.collapsedRight);
  // Inline grid template — first column is the fixed-width icon rail (56px),
  // then sidebar / gutter / stage / gutter / rightbar.  The rail is not
  // user-collapsible by design; it's the primary nav surface.
  const RAIL = '56px';
  const lCol = layout.collapsedLeft  ? '0'   : `${L}px`;
  const rCol = layout.collapsedRight ? '0'   : `${R}px`;
  appEl.style.gridTemplateColumns = `${RAIL} ${lCol} 6px 1fr 6px ${rCol}`;
  // Keep the floating chevron tabs anchored to the panel edge.  Account
  // for the 56px rail to the left of the sidebar.
  const RAIL_W = 56;
  const collapseLeft  = $('collapse-left');
  const collapseRight = $('collapse-right');
  if (collapseLeft)  collapseLeft.style.left  = (layout.collapsedLeft  ? RAIL_W + 6 : RAIL_W + L + 6) + 'px';
  if (collapseRight) collapseRight.style.right = (layout.collapsedRight ? 6 : R + 6) + 'px';
}

function bindGutter(id, side) {
  const el = $(id);
  if (!el) return;
  let dragging = false, startX = 0, startWidth = 0;
  el.addEventListener('pointerdown', e => {
    const layout = getPanelLayout();
    if ((side === 'left'  && layout.collapsedLeft)  ||
        (side === 'right' && layout.collapsedRight)) return;
    dragging = true; startX = e.clientX;
    startWidth = side === 'left' ? layout.left : layout.right;
    el.setPointerCapture(e.pointerId);
    el.classList.add('dragging');
    document.body.style.cursor = 'ew-resize';
  });
  el.addEventListener('pointermove', e => {
    if (!dragging) return;
    const dx = e.clientX - startX;
    const next = side === 'left' ? startWidth + dx : startWidth - dx;
    setPanelLayout({ [side]: Math.max(PANEL_MIN, Math.min(PANEL_MAX, next)) });
  });
  el.addEventListener('pointerup', e => {
    if (!dragging) return;
    dragging = false;
    el.releasePointerCapture(e.pointerId);
    el.classList.remove('dragging');
    document.body.style.cursor = '';
  });
}
bindGutter('gutter-left',  'left');
bindGutter('gutter-right', 'right');

$('collapse-left') ?.addEventListener('click', () => {
  const cur = getPanelLayout();
  setPanelLayout({ collapsedLeft:  !cur.collapsedLeft });
});
$('collapse-right')?.addEventListener('click', () => {
  const cur = getPanelLayout();
  setPanelLayout({ collapsedRight: !cur.collapsedRight });
});

// Apply the persisted layout immediately on script load
applyPanelLayout(getPanelLayout());

// Help button in the topbar — same as pressing `?`.  Wraps the existing
// shortcuts overlay so the discoverability is hands-on.
$('btn-help')?.addEventListener('click', () => toggleShortcuts());


// ╔══════════════════════════════════════════════════════════╗
// ║  AI settings — model, N, pose                            ║
// ╚══════════════════════════════════════════════════════════╝
const AI_SETTINGS_STORE = 'cw_ai_settings';
let _modelsCache = null;       // populated on first openSettings / Style Me
function getAiSettings() {
  try {
    const o = JSON.parse(localStorage.getItem(AI_SETTINGS_STORE) || '{}');
    return {
      image_model:         o.image_model         || '',
      vision_model:        o.vision_model        || '',
      image_model_custom:  (o.image_model_custom  || '').trim(),
      vision_model_custom: (o.vision_model_custom || '').trim(),
      n_candidates:        parseInt(o.n_candidates, 10) || 1,
      pose:                o.pose                || '',
    };
  } catch {
    return { image_model: '', vision_model: '', image_model_custom: '',
             vision_model_custom: '', n_candidates: 1, pose: '' };
  }
}
// Resolve the effective model id to send to the backend — custom overrides
// the dropdown; if both are empty, the backend uses its registry default.
function effectiveImageModel() {
  const ai = getAiSettings();
  return ai.image_model_custom || ai.image_model || '';
}
function effectiveVisionModel() {
  const ai = getAiSettings();
  return ai.vision_model_custom || ai.vision_model || '';
}
function setAiSettings(patch) {
  const cur = getAiSettings();
  const next = { ...cur, ...patch };
  localStorage.setItem(AI_SETTINGS_STORE, JSON.stringify(next));
  refreshSettingsCostLine();
  // If the Style Me modal is open, keep its controls + cost line in sync
  refreshStyleMeCostLine();
}

async function loadModelsRegistry() {
  if (_modelsCache) return _modelsCache;
  try {
    const r = await fetch('/api/builder/models');
    const d = await r.json();
    _modelsCache = d;
  } catch (e) {
    console.warn('models endpoint failed', e);
    _modelsCache = { image_models: [], vision_models: [],
                     default_image_model: '', default_vision_model: '' };
  }
  return _modelsCache;
}
function modelPrice(list, id, fallback) {
  const m = (list || []).find(x => x.id === id);
  return m ? m.price_usd : fallback;
}

// Compute estimated cost using the current AI settings + a layer count.
// Custom (free-text) model ids fall back to the upper-bound flat price so
// we never under-promise — the user knows it's a "rough" estimate.
function estimateCostLocal(itemCount, withImage = true, n = null) {
  const ai      = getAiSettings();
  const reg     = _modelsCache || { image_models: [], vision_models: [] };
  const imgId   = ai.image_model_custom  || ai.image_model;
  const visId   = ai.vision_model_custom || ai.vision_model;
  const imgUnit = modelPrice(reg.image_models,  imgId, COST_IMAGE_GENERATION);
  const visUnit = modelPrice(reg.vision_models, visId, COST_VISION_PER_ITEM);
  const N       = Math.max(1, n ?? ai.n_candidates ?? 1);
  const vision  = itemCount * visUnit;
  const image   = withImage ? imgUnit * N : 0;
  return {
    vision_usd: +vision.toFixed(4),
    image_usd:  +image.toFixed(4),
    total_usd:  +(vision + image).toFixed(4),
    n: N, image_unit: imgUnit, vision_unit: visUnit,
    is_custom_image: !!ai.image_model_custom,
    is_custom_vision: !!ai.vision_model_custom,
  };
}

// Settings modal — populate the model selects + bind change handlers
const settingImageSel       = $('setting-image-model');
const settingVisionSel      = $('setting-vision-model');
const settingImageCustom    = $('setting-image-model-custom');
const settingVisionCustom   = $('setting-vision-model-custom');
const settingNSel           = $('setting-n-candidates');
const settingPoseSel        = $('setting-pose');
const settingCostLine       = $('setting-model-cost');

async function populateModelDropdowns() {
  const reg = await loadModelsRegistry();
  const ai  = getAiSettings();
  function fill(sel, list, defaultId, currentId) {
    if (!sel) return;
    sel.innerHTML = list.map(m => {
      const tag = m.recommended ? ' (recommended)' : '';
      return `<option value="${esc(m.id)}">${esc(m.name)}${tag} · $${m.price_usd.toFixed(3)}</option>`;
    }).join('');
    sel.value = currentId || defaultId;
  }
  fill(settingImageSel,  reg.image_models,  reg.default_image_model,  ai.image_model);
  fill(settingVisionSel, reg.vision_models, reg.default_vision_model, ai.vision_model);
  if (settingImageCustom)  settingImageCustom.value  = ai.image_model_custom  || '';
  if (settingVisionCustom) settingVisionCustom.value = ai.vision_model_custom || '';
  if (settingNSel)    settingNSel.value    = String(ai.n_candidates || 1);
  if (settingPoseSel) settingPoseSel.value = ai.pose || '';
  refreshSettingsCostLine();
}

function refreshSettingsCostLine() {
  if (!settingCostLine) return;
  const c = estimateCostLocal(2, true);
  const tag = (c.is_custom_image || c.is_custom_vision) ? ' <em>(custom — flat estimate)</em>' : '';
  settingCostLine.innerHTML =
    `Estimated for a 2-item Style Me: <strong>$${c.total_usd.toFixed(3)}</strong>${tag}` +
    ` · image ${c.n}× $${c.image_unit.toFixed(3)} = $${c.image_usd.toFixed(3)}` +
    ` · vision $${c.vision_usd.toFixed(3)}`;
}

settingImageSel    ?.addEventListener('change', () => setAiSettings({ image_model:  settingImageSel.value }));
settingVisionSel   ?.addEventListener('change', () => setAiSettings({ vision_model: settingVisionSel.value }));
settingImageCustom ?.addEventListener('input',  () => setAiSettings({ image_model_custom:  settingImageCustom.value }));
settingVisionCustom?.addEventListener('input',  () => setAiSettings({ vision_model_custom: settingVisionCustom.value }));
settingNSel        ?.addEventListener('change', () => setAiSettings({ n_candidates: parseInt(settingNSel.value, 10) || 1 }));
settingPoseSel     ?.addEventListener('change', () => setAiSettings({ pose: settingPoseSel.value }));

// Hook the existing openSettings to also populate model dropdowns
const _openSettingsOriginal = openSettings;
openSettings = function () {
  _openSettingsOriginal();
  populateModelDropdowns();   // async, fills + applies persisted picks
};
// Also populate once on app init so the first Style Me opens with prices
loadModelsRegistry().then(() => refreshStyleMeCostLine());

// Style Me modal controls (pose + N) and the candidate grid
const styleMePoseSelect    = $('styleme-pose');
const styleMeNSelect       = $('styleme-n');
const styleMeGrid          = $('styleme-grid');
const styleMeRefineWrap    = $('styleme-refine');
const styleMeRefinePrompt  = $('styleme-refine-prompt');
const styleMeRefineGoBtn   = $('styleme-refine-go');
let _styleMeActiveUrl = '';

function refreshStyleMeCostLine() {
  if (!styleMeCostEl || styleMeModal?.classList.contains('hidden')) return;
  const N = parseInt(styleMeNSelect?.value, 10) || getAiSettings().n_candidates || 1;
  renderCostLine(estimateCostLocal(_layers.length, true, N), 'Estimated');
}
styleMeNSelect?.addEventListener('change', refreshStyleMeCostLine);

function renderStyleMeCandidates(cands) {
  if (!styleMeGrid) return;
  styleMeGrid.innerHTML = '';
  styleMeImg.classList.add('hidden');
  styleMeEmpty.classList.add('hidden');
  if (cands.length <= 1) {
    // Single image — use the existing big <img> element
    styleMeImg.src = cands[0]?.url || '';
    styleMeImg.classList.remove('hidden');
    styleMeGrid.classList.add('hidden');
    _styleMeActiveUrl = cands[0]?.url || '';
    return;
  }
  styleMeGrid.classList.remove('hidden');
  styleMeGrid.className = `styleme-grid-result cols-${cands.length === 3 ? 3 : 2}`;
  cands.forEach((c, i) => {
    const cell = document.createElement('div');
    cell.className = 'styleme-cand' + (i === 0 ? ' active' : '');
    if (c.error || !c.url) {
      cell.innerHTML = `<span class="cand-num">#${i + 1}</span>
                        <span class="cand-error">${esc(c.error || 'no image')}</span>`;
    } else {
      cell.innerHTML = `<span class="cand-num">#${i + 1}</span>
                        <img src="${esc(c.url)}" alt="">`;
      cell.addEventListener('click', () => {
        styleMeGrid.querySelectorAll('.styleme-cand').forEach(el => el.classList.remove('active'));
        cell.classList.add('active');
        _styleMeActiveUrl = c.url;
        styleMeOpen.href = c.url;
        styleMeStatus.textContent = `Active: candidate #${i + 1} — Save as Look will use this one.`;
        styleMeStatus.className = 'status-msg good';
      });
    }
    styleMeGrid.appendChild(cell);
  });
  _styleMeActiveUrl = cands[0]?.url || '';
}

// Refine the active candidate with a free-text prompt — one image-edit
// call, no per-item vision pass.  Reuses the candidate grid for the
// new variations.
styleMeRefineGoBtn?.addEventListener('click', async () => {
  const url    = _styleMeActiveUrl;
  const prompt = (styleMeRefinePrompt.value || '').trim();
  if (!url)    return toast('Generate a Style Me result first.', 'warn');
  if (!prompt) return toast('Type a refinement prompt first.', 'warn');
  styleMeRefineGoBtn.disabled = true;
  styleMeRefineGoBtn.textContent = 'Refining…';
  styleMeSpinner.classList.remove('hidden');
  styleMeStatus.textContent = 'Refining…';
  styleMeStatus.className = 'status-msg';
  try {
    const ai = getAiSettings();
    const N  = parseInt(styleMeNSelect?.value, 10) || ai.n_candidates || 1;
    const r = await fetch('/api/builder/styleme/refine', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({
        source_url: url,
        prompt,
        image_model: effectiveImageModel() || undefined,
        n_candidates: N,
      }),
    });
    const d = await r.json();
    styleMeSpinner.classList.add('hidden');
    if (!r.ok || d.error) {
      toast(`Refine failed: ${d.error || r.statusText}`, 'error');
      styleMeStatus.textContent = `Refine failed: ${d.error || r.statusText}`;
      styleMeStatus.className = 'status-msg error';
      return;
    }
    if (d.cost) renderCostLine(d.cost, 'Cost (refine)');
    const cands = (d.candidates || [{ url: d.url }]).filter(c => c.url);
    renderStyleMeCandidates(cands);
    styleMeOpen.href = d.url;
    _styleMeLastResult = { ..._styleMeLastResult, url: d.url, candidates: cands };
    styleMeRefinePrompt.value = '';
    styleMeStatus.textContent = `Refined · ${cands.length} variation(s). Click any to set active.`;
    styleMeStatus.className = 'status-msg good';
  } catch (err) {
    styleMeSpinner.classList.add('hidden');
    toast(`Refine failed: ${err.message}`, 'error');
  } finally {
    styleMeRefineGoBtn.disabled = false;
    styleMeRefineGoBtn.textContent = 'Refine ✨';
  }
});

// ╔══════════════════════════════════════════════════════════╗
// ║  Item Details modal — edit wardrobe metadata             ║
// ╚══════════════════════════════════════════════════════════╝
const itemModal       = $('item-modal');
const itemPreviewImg  = $('item-preview-img');
const itemSwatch      = $('item-swatch');
const itemHexLabel    = $('item-hex');
const itemSourceLink  = $('item-source');
const itemFields = {
  name:        $('item-name'),
  type:        $('item-type'),
  color:       $('item-color'),
  color_hex:   $('item-color-hex'),
  fabric:      $('item-fabric'),
  price:       $('item-price'),
  retailer:    $('item-retailer'),
  description: $('item-description'),
};
const itemStatus = $('item-status');
const itemSaveBtn   = $('item-save');
const itemDeleteBtn = $('item-delete');
const itemCancelBtn = $('item-cancel');
let _itemEditing = null;     // the wardrobe item dict being edited

function openItemModal(item) {
  if (!item) return;
  _itemEditing = item;
  const meta = item.meta || {};
  itemPreviewImg.src = item.url;
  const hex = meta.color_hex || '';
  itemSwatch.style.background = hex || 'transparent';
  itemSwatch.title = hex || 'no hex sampled';
  itemHexLabel.textContent = hex || '—';
  itemFields.name.value         = meta.name        || item.name || '';
  itemFields.type.value         = meta.type        || 'top';
  itemFields.color.value        = meta.color       || '';
  itemFields.color_hex.value    = hex;
  itemFields.fabric.value       = meta.fabric      || '';
  itemFields.price.value        = meta.price       || '';
  itemFields.retailer.value     = meta.retailer    || '';
  itemFields.description.value  = meta.description || '';
  if (meta.product_url) {
    itemSourceLink.href = meta.product_url;
    itemSourceLink.classList.remove('hidden');
  } else {
    itemSourceLink.classList.add('hidden');
  }
  itemStatus.textContent = '';
  itemStatus.className = 'status-msg';
  itemModal.classList.remove('hidden');
}
function closeItemModal() {
  itemModal.classList.add('hidden');
  _itemEditing = null;
}
itemCancelBtn?.addEventListener('click', closeItemModal);
itemModal?.addEventListener('click', e => { if (e.target === itemModal) closeItemModal(); });

itemSaveBtn?.addEventListener('click', async () => {
  if (!_itemEditing) return;
  const patch = {};
  for (const k of Object.keys(itemFields)) patch[k] = itemFields[k].value;
  itemSaveBtn.disabled = true;
  itemSaveBtn.textContent = 'Saving…';
  try {
    const r = await fetch(`/api/builder/clothes/${encodeURIComponent(_itemEditing.id)}`, {
      method:  'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify(patch),
    });
    const d = await r.json();
    if (!r.ok || d.error) throw new Error(d.error || r.statusText);
    toast('Item updated', 'good');
    closeItemModal();
    refreshClothes();
  } catch (err) {
    itemStatus.textContent = `Save failed: ${err.message}`;
    itemStatus.className = 'status-msg error';
  } finally {
    itemSaveBtn.disabled = false;
    itemSaveBtn.textContent = 'Save changes';
  }
});
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  if (!itemModal.classList.contains('hidden'))    closeItemModal();
  if (!compareModal.classList.contains('hidden')) compareModal.classList.add('hidden');
});

itemDeleteBtn?.addEventListener('click', async () => {
  if (!_itemEditing) return;
  if (!confirm(`Delete "${_itemEditing.name}"? This is permanent.`)) return;
  try {
    await Clothes.remove(_itemEditing.id);
    toast('Item deleted', 'good');
    closeItemModal();
    refreshClothes();
  } catch (err) {
    toast(`Delete failed: ${err.message}`, 'error');
  }
});

// Bridge: clicking a wardrobe thumb opens Item Details.  Drag still
// works because dragstart fires BEFORE click — when the user actually
// drags, click never fires.
function bindWardrobeItemClicks() {
  clothesGrid.querySelectorAll('.thumb-draggable').forEach(t => {
    if (t.dataset.itemClickBound) return;
    t.dataset.itemClickBound = '1';
    t.addEventListener('click', e => {
      // Skip clicks on inline action buttons / link icons
      if (e.target.closest('.thumb-x') ||
          e.target.closest('.thumb-bg') ||
          e.target.closest('.thumb-link')) return;
      const id = t.dataset.itemId;
      const item = (_clothesAll || []).find(c => c.id === id);
      if (item) openItemModal(item);
    });
  });
}
// Re-run after every wardrobe render
const _origRenderClothes = renderClothes;
renderClothes = function (items) {
  _origRenderClothes(items);
  bindWardrobeItemClicks();
};

// ╔══════════════════════════════════════════════════════════╗
// ║  Outfit cost rollup                                      ║
// ╚══════════════════════════════════════════════════════════╝
const outfitCostEl = $('outfit-cost');
function _parsePrice(p) {
  if (p == null) return 0;
  if (typeof p === 'number') return Number.isFinite(p) ? p : 0;
  const m = String(p).replace(/[^0-9.]/g, '');
  const n = parseFloat(m);
  return Number.isFinite(n) ? n : 0;
}
function refreshOutfitCost() {
  if (!outfitCostEl) return;
  if (_layers.length === 0) {
    outfitCostEl.classList.add('hidden');
    return;
  }
  const ids = _layers.map(l => {
    const stem = (l.url || '').split('/').pop().split('.')[0];
    return stem.endsWith('_nobg') ? stem.slice(0, -5) : stem;
  });
  let total = 0, counted = 0, currency = '£';
  for (const id of ids) {
    const item = (_clothesAll || []).find(c => c.id === id);
    if (!item || !item.meta) continue;
    const p = _parsePrice(item.meta.price);
    if (p > 0) {
      total += p; counted++;
      if (item.meta.currency === 'USD') currency = '$';
      else if (item.meta.currency === 'EUR') currency = '€';
    }
  }
  if (counted === 0) {
    outfitCostEl.classList.add('hidden');
    return;
  }
  outfitCostEl.classList.remove('hidden');
  outfitCostEl.innerHTML = `Outfit cost · <b>${currency}${total.toFixed(2)}</b> (${counted}/${_layers.length} priced)`;
}
// Hook into the wrapped addLayer / deleteSelected / restoreState we
// installed near the layers panel — easier: poll on canvas mutations
// via a tiny observer.  Cheap and reliable.
const _origAddLayerForCost     = addLayer;
addLayer = function (...a) { _origAddLayerForCost(...a); refreshOutfitCost(); refreshStatusBar(); };
const _origDeleteSelectedCost  = deleteSelected;
deleteSelected = function () { _origDeleteSelectedCost(); refreshOutfitCost(); refreshStatusBar(); };
const _origRestoreStateCost    = restoreState;
restoreState = function (s) { _origRestoreStateCost(s); refreshOutfitCost(); refreshStatusBar(); };

// ╔══════════════════════════════════════════════════════════╗
// ║  Compare Looks side-by-side                              ║
// ╚══════════════════════════════════════════════════════════╝
const compareBtn        = $('btn-compare-looks');
const compareModal      = $('compare-modal');
const comparePicker     = $('compare-picker');
const compareGrid       = $('compare-grid');
const compareCloseBtn   = $('compare-close');
const _compareSelected  = new Set();

async function openCompareModal() {
  _compareSelected.clear();
  compareGrid.innerHTML = '';
  compareGrid.className = 'compare-grid';
  let looks = [];
  try { looks = await Looks.list(); } catch {}
  if (!looks.length) {
    toast('No saved looks to compare yet.', 'warn');
    return;
  }
  comparePicker.innerHTML = '';
  looks.forEach(l => {
    const t = document.createElement('div');
    t.className = 'compare-pick';
    t.style.backgroundImage = `url('${l.url}')`;
    t.title = l.name;
    t.innerHTML = `<span class="pick-num"></span>`;
    t.addEventListener('click', () => {
      if (_compareSelected.has(l.id)) {
        _compareSelected.delete(l.id);
        t.classList.remove('selected');
      } else if (_compareSelected.size < 4) {
        _compareSelected.add(l.id);
        t.classList.add('selected');
      } else {
        toast('Compare supports up to 4 looks.', 'warn');
        return;
      }
      // Re-number selections
      let n = 0;
      _compareSelected.forEach(() => n++);
      comparePicker.querySelectorAll('.compare-pick.selected').forEach((el, i) => {
        el.querySelector('.pick-num').textContent = String(i + 1);
      });
      renderCompareGrid(looks);
    });
    comparePicker.appendChild(t);
  });
  compareModal.classList.remove('hidden');
}
function renderCompareGrid(looks) {
  compareGrid.innerHTML = '';
  const sel = looks.filter(l => _compareSelected.has(l.id));
  compareGrid.className = `compare-grid cols-${Math.min(4, Math.max(1, sel.length))}`;
  sel.forEach(l => {
    const c = document.createElement('div');
    c.className = 'compare-cell';
    c.innerHTML = `
      <img src="${esc(l.url)}" alt="">
      <span class="cell-name">${esc(l.name)}</span>
      <span class="cell-cost">${l.from_ai ? 'AI · ' : ''}${l.has_layers ? 'editable' : 'snapshot'}</span>`;
    compareGrid.appendChild(c);
  });
}
compareBtn?.addEventListener('click', openCompareModal);
compareCloseBtn?.addEventListener('click', () => compareModal.classList.add('hidden'));
compareModal?.addEventListener('click', e => { if (e.target === compareModal) compareModal.classList.add('hidden'); });

// ╔══════════════════════════════════════════════════════════╗
// ║  Palette search — sort wardrobe by hex distance          ║
// ╚══════════════════════════════════════════════════════════╝
let _paletteSortHex = '';
const paletteInput = $('clothes-color-input');
const paletteClear = $('clothes-color-clear');
paletteInput?.addEventListener('input', () => {
  _paletteSortHex = paletteInput.value.toLowerCase();
  renderClothes();
});
paletteClear?.addEventListener('click', () => {
  _paletteSortHex = '';
  renderClothes();
});
// Patch the existing _filteredClothes to apply colour sort when active
const _origFilteredClothes = _filteredClothes;
_filteredClothes = function () {
  const list = _origFilteredClothes();
  if (!_paletteSortHex) return list;
  const target = _hexToRgb(_paletteSortHex);
  if (!target) return list;
  return list.slice().sort((a, b) => {
    const ah = _hexToRgb(a.meta?.color_hex || '');
    const bh = _hexToRgb(b.meta?.color_hex || '');
    return _rgbDist(ah || [128,128,128], target) -
           _rgbDist(bh || [128,128,128], target);
  });
};

// ╔══════════════════════════════════════════════════════════╗
// ║  Status-bar click handlers (zoom reset, shortcuts)       ║
// ╚══════════════════════════════════════════════════════════╝
$('status-zoom')?.addEventListener('click', resetCanvasView);
$('status-help')?.addEventListener('click', () => toggleShortcuts());
// Initial render so the bar isn't blank before any interaction
refreshStatusBar();

// Also refresh outfit cost on first render so it appears once the
// wardrobe + layers exist (refreshOutfitCost reads _clothesAll cache).
setTimeout(refreshOutfitCost, 100);

// ── Helpers ────────────────────────────────────────────────────────────
function fileToDataUri(file) {
  return new Promise((res, rej) => {
    const r = new FileReader();
    r.onload  = () => res(r.result);
    r.onerror = rej;
    r.readAsDataURL(file);
  });
}
function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c =>
    ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' })[c]);
}

// ── Init ───────────────────────────────────────────────────────────────
// Default canvas backdrop is the silhouette placeholder so the user can
// start dragging clothes immediately without uploading a body photo.
setBody(null);
refreshBodies().then(async () => {
  const bodies = await Bodies.list();
  if (bodies.length) setBody(bodies[0]);
});
refreshClothes();
refreshLooks();

// ── URL fetch flow (Wardrobe) ─────────────────────────────────────────
const clothesUrlInput  = $('clothes-url');
const clothesFetchBtn  = $('clothes-fetch-btn');
const clothesFetchSt   = $('clothes-fetch-status');
const clothesPicker    = $('clothes-picker');
const pickerTitleEl    = clothesPicker.querySelector('.picker-title');
const pickerMetaEl     = clothesPicker.querySelector('.picker-meta');
const pickerGridEl     = clothesPicker.querySelector('.picker-grid');
const pickerCancelBtn  = clothesPicker.querySelector('.picker-cancel');

clothesFetchBtn.addEventListener('click', fetchFromUrl);
clothesUrlInput.addEventListener('keydown', e => { if (e.key === 'Enter') fetchFromUrl(); });
pickerCancelBtn.addEventListener('click', () => clothesPicker.classList.add('hidden'));

async function fetchFromUrl() {
  const url = (clothesUrlInput.value || '').trim();
  if (!url) {
    setFetchStatus('Paste a product URL first.', 'error');
    return;
  }
  setFetchStatus('Fetching product…');
  clothesPicker.classList.add('hidden');
  clothesFetchBtn.disabled = true;
  try {
    const r = await fetch('/api/builder/clothes/scrape', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ url }),
    });
    const data = await r.json();
    if (!r.ok || data.error) throw new Error(data.error || `${r.status}`);
    showPicker(data, url);
    setFetchStatus('');
  } catch (err) {
    setFetchStatus(`Fetch failed: ${err.message}`, 'error');
  } finally {
    clothesFetchBtn.disabled = false;
  }
}

function setFetchStatus(msg, kind = '') {
  clothesFetchSt.textContent = msg;
  clothesFetchSt.className = 'status-msg' + (kind ? ' ' + kind : '');
}

function showPicker(product, sourceUrl) {
  const images = (product.images && product.images.length)
    ? product.images
    : (product.image_url ? [product.image_url] : []);
  if (!images.length) {
    setFetchStatus('No images found on that page.', 'error');
    return;
  }

  pickerTitleEl.textContent = product.name || 'Product';
  pickerMetaEl.innerHTML = [
    product.price    ? `<span class="picker-chip">£${esc(product.price)}</span>` : '',
    product.source_site ? `<span class="picker-chip">${esc(product.source_site)}</span>` : '',
    product.color    ? `<span class="picker-chip">${esc(product.color)}</span>` : '',
    product.fabric   ? `<span class="picker-chip">${esc(product.fabric)}</span>` : '',
  ].filter(Boolean).join('');
  pickerGridEl.innerHTML = '';

  images.slice(0, 8).forEach(imgUrl => {
    const t = document.createElement('button');
    t.className = 'picker-thumb';
    // Route via the proxy so retailer CORS doesn't blank the previews
    const proxy = `/api/proxy-image?url=${encodeURIComponent(imgUrl)}`;
    t.style.backgroundImage = `url('${proxy}')`;
    t.title = 'Save this image to wardrobe';
    t.addEventListener('click', () => savePickedImage(product, imgUrl, sourceUrl));
    pickerGridEl.appendChild(t);
  });
  clothesPicker.classList.remove('hidden');
}

// ── Layers panel ───────────────────────────────────────────────────────
// Floating list of clothing layers (top-z first).  Click selects, drag
// reorders.  Hidden whenever the canvas has no clothing layers.
const layersPanel = $('layers-panel');
const layersList  = $('layers-list');

function renderLayersPanel() {
  if (!layersList) return;
  layersPanel.classList.toggle('empty', _layers.length === 0);
  layersList.innerHTML = '';
  // Top of stack first
  const ordered = [..._layers].sort((a, b) => b.z - a.z);
  ordered.forEach(l => {
    const li = document.createElement('li');
    li.className = 'layers-item' + (l.id === _selectedId ? ' selected' : '');
    li.draggable = true;
    li.dataset.layerId = l.id;
    li.innerHTML = `
      <span class="layers-thumb" style="background-image:url('${esc(l.url)}')"></span>
      <span class="layers-name">${esc(l.name || 'item')}</span>`;
    li.addEventListener('click', () => selectLayer(l.id));
    li.addEventListener('dragstart', e => {
      li.classList.add('dragging');
      e.dataTransfer.setData('text/x-layer-id', String(l.id));
      e.dataTransfer.effectAllowed = 'move';
    });
    li.addEventListener('dragend', () => li.classList.remove('dragging'));
    li.addEventListener('dragover', e => {
      if (![...e.dataTransfer.types].includes('text/x-layer-id')) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
    });
    li.addEventListener('drop', e => {
      e.preventDefault();
      const fromId = +e.dataTransfer.getData('text/x-layer-id');
      const toId   = l.id;
      if (!fromId || fromId === toId) return;
      reorderLayer(fromId, toId);
    });
    layersList.appendChild(li);
  });
}

// Move `fromId`'s z to swap with `toId`'s z, then re-pack so z values
// stay 1..N contiguous (avoids drift after many reorders).
function reorderLayer(fromId, toId) {
  const from = _layers.find(l => l.id === fromId);
  const to   = _layers.find(l => l.id === toId);
  if (!from || !to) return;
  pushHistory();
  // Sort by z asc, drop `from` from sequence, re-insert next to `to`
  const seq = [..._layers].sort((a, b) => a.z - b.z).filter(l => l.id !== fromId);
  const insertAt = seq.findIndex(l => l.id === toId) + 1;
  seq.splice(insertAt, 0, from);
  seq.forEach((l, i) => { l.z = i + 1; applyTransform(l); });
  renderLayersPanel();
}

// ── Palette extraction ─────────────────────────────────────────────────
// Down-samples each clothing layer's image into a small offscreen canvas,
// buckets every reasonably-saturated pixel into a 4-bit-per-channel cube,
// and renders the top 6 buckets as clickable swatches.  Skips fully-
// transparent / near-white pixels so wardrobe BG-removed PNGs don't blow
// the palette out with whitespace.
const paletteStrip = $('palette-strip');
let _paletteJobToken = 0;

async function refreshPalette() {
  if (!paletteStrip) return;
  const token = ++_paletteJobToken;
  if (_layers.length === 0) { paletteStrip.innerHTML = ''; return; }
  const buckets = new Map();   // key=hex → { count, r, g, b }
  const SIZE = 48;
  const c = document.createElement('canvas');
  c.width = SIZE; c.height = SIZE;
  const ctx = c.getContext('2d', { willReadFrequently: true });
  for (const layer of _layers) {
    let img;
    try { img = await loadImage(layer.url); }
    catch { continue; }
    if (token !== _paletteJobToken) return;     // newer call superseded us
    ctx.clearRect(0, 0, SIZE, SIZE);
    try { ctx.drawImage(img, 0, 0, SIZE, SIZE); }
    catch { continue; }                          // tainted / cors
    let data;
    try { data = ctx.getImageData(0, 0, SIZE, SIZE).data; }
    catch { continue; }
    for (let i = 0; i < data.length; i += 4) {
      const r = data[i], g = data[i + 1], b = data[i + 2], a = data[i + 3];
      if (a < 200) continue;
      // skip near-white background
      if (r > 240 && g > 240 && b > 240) continue;
      // skip near-black noise from anti-aliased outlines
      if (r < 12 && g < 12 && b < 12) continue;
      // 4 bits per channel → 4096 buckets max, plenty fine for cluster count
      const key = ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4);
      const e = buckets.get(key);
      if (e) { e.count++; e.r += r; e.g += g; e.b += b; }
      else   { buckets.set(key, { count: 1, r, g, b }); }
    }
  }
  if (token !== _paletteJobToken) return;
  const top = [...buckets.values()]
    .sort((a, b) => b.count - a.count)
    .slice(0, 6)
    .map(e => {
      const r = Math.round(e.r / e.count);
      const g = Math.round(e.g / e.count);
      const b = Math.round(e.b / e.count);
      return '#' + [r, g, b].map(v => v.toString(16).padStart(2, '0')).join('');
    });
  paletteStrip.innerHTML = top.map(hex =>
    `<div class="palette-swatch" data-hex="${hex}" style="background:${hex}" title="${hex} — click to copy"></div>`
  ).join('');
  paletteStrip.querySelectorAll('.palette-swatch').forEach(sw => {
    sw.addEventListener('click', () => {
      navigator.clipboard?.writeText(sw.dataset.hex).catch(() => {});
    });
  });
}

// Debounced trigger so adding many layers doesn't re-extract every frame
let _paletteDeb;
function schedulePalette() {
  clearTimeout(_paletteDeb);
  _paletteDeb = setTimeout(refreshPalette, 250);
}

// Hook palette + layers refresh into selectLayer / addLayer / restoreState /
// deleteSelected by wrapping the existing functions (keeps the original
// definitions untouched).
const _originalSelectLayer = selectLayer;
selectLayer = function (id) {
  _originalSelectLayer(id);
  renderLayersPanel();
  refreshStatusBar();
};
const _originalAddLayer = addLayer;
addLayer = function (url, name, dropX, dropY, opts = {}) {
  _originalAddLayer(url, name, dropX, dropY, opts);
  renderLayersPanel();
  schedulePalette();
};
const _originalDeleteSelected = deleteSelected;
deleteSelected = function () {
  _originalDeleteSelected();
  renderLayersPanel();
  schedulePalette();
};
const _originalRestoreState = restoreState;
restoreState = function (state) {
  _originalRestoreState(state);
  renderLayersPanel();
  schedulePalette();
};

// Re-render initial empty panel so it picks up the empty class.
renderLayersPanel();

// New flow: clicking an image in the picker opens the Review modal
// pre-populated with everything the scraper found.  The user tweaks
// fields, then a single "Save to wardrobe" commits.  Replaces the old
// "save instantly, edit later" UX which left junky entries behind.
async function savePickedImage(product, imageUrl, sourceUrl) {
  // Sample dominant hex from the proxied preview (best-effort — failures
  // are silent; the user can fill in / fix the hex manually if needed).
  let hex = '';
  try {
    const proxy = `/api/proxy-image?url=${encodeURIComponent(imageUrl)}`;
    hex = await extractDominantHex(proxy);
  } catch {}
  openReviewClothing({
    image_url:   imageUrl,
    proxy_url:   `/api/proxy-image?url=${encodeURIComponent(imageUrl)}`,
    name:        product.name || '',
    product_url: sourceUrl,
    retailer:    product.source_site || '',
    price:       product.price || '',
    currency:    product.currency || 'GBP',
    color:       product.color || '',
    color_hex:   hex,
    fabric:      product.fabric || '',
    description: (product.description || '').slice(0, 400),
    type:        '',
  });
  clothesPicker.classList.add('hidden');
  setFetchStatus('Review the details, then click Save.', 'good');
}
