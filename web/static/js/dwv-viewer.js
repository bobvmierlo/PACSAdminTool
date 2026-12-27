// dwv-viewer.js — script of dwv-viewer.html (its own page, not part of index.html).
// ── Read URL params ────────────────────────────────────────────
const _p      = new URLSearchParams(location.search);
const _study  = _p.get('study')  || '';
const _series = _p.get('series') || '';
const _title  = _p.get('title')  || 'DICOM Viewer';

document.getElementById('topbar-title').textContent = _title;

// ── dwv app ───────────────────────────────────────────────────
// Register decoder workers BEFORE app.init() so dwv knows how to
// decompress JPEG Lossless, JPEG 2000, JPEG Baseline and RLE files.
//
// dwv.decoderScripts is a getter function (returns the internal Xn object).
// Assigning to it would only replace the export property, leaving the
// internal variable unchanged.  We must mutate via Object.assign() so the
// internal Xn reference gets the actual script paths.
Object.assign(dwv.decoderScripts, {
  'jpeg2000':       '/static/decoders/pdfjs/decode-jpeg2000.js',
  'jpeg-lossless':  '/static/decoders/rii-mango/decode-jpegloss.js',
  'jpeg-baseline':  '/static/decoders/pdfjs/decode-jpegbaseline.js',
  'rle':            '/static/decoders/dwv/decode-rle.js',
});

const app = new dwv.App();

app.init({
  dataViewConfigs: { '*': [{ divId: 'layerGroup0' }] },
  tools: {
    WindowLevel: {},
    Scroll:      {},
    ZoomAndPan:  {},
    Draw:        { options: ['Ruler'] },  // Ruler = distance measurement
  },
});

// ── Tool switching ────────────────────────────────────────────
const _toolBtns = {
  WindowLevel: document.getElementById('btn-wl'),
  Scroll:      document.getElementById('btn-scroll'),
  ZoomAndPan:  document.getElementById('btn-zoom'),
  Draw:        document.getElementById('btn-measure'), // Measure uses Draw+Ruler internally
};

function setTool(name) {
  app.setTool(name);
  Object.entries(_toolBtns).forEach(([k, btn]) =>
    btn.classList.toggle('active', k === name));
}

// Measurement = Draw tool with the Ruler shape (RulerFactory in dwv 0.33).
// Must call setToolFeatures after setTool to select the shape.
function activateMeasure() {
  setTool('Draw');
  app.setToolFeatures({ shapeName: 'Ruler' });
}

// ── W/L preset application ────────────────────────────────────
// dwv.WindowLevel(center, width) — set via the view controller.
function applyWLPreset(sel) {
  const val = sel.value;
  sel.value = '';           // reset so the same preset can be re-applied
  if (!val) return;
  const [wc, ww] = val.split(',').map(Number);
  try {
    const lg = app.getLayerGroupByDivId('layerGroup0');
    const vc = lg.getActiveViewLayer().getViewController();
    vc.setWindowLevel(new dwv.WindowLevel(wc, ww));
  } catch (e) {
    console.warn('[dwv] W/L preset failed:', e);
  }
}

let _flipped = false;
function toggleFlip() {
  // dwv doesn't expose a flip API directly; toggle CSS transform on the canvas
  _flipped = !_flipped;
  const lg = document.getElementById('layerGroup0');
  lg.style.transform = _flipped ? 'scaleX(-1)' : '';
}

// ── Progress tracking ─────────────────────────────────────────
let _loaded = 0, _total = 0;

app.addEventListener('loadstart', () => {
  _loaded = 0;
  document.getElementById('loading-overlay').classList.remove('hidden');
  document.getElementById('loading-msg').textContent = 'Loading DICOM files…';
});

app.addEventListener('loadprogress', evt => {
  if (evt.total) {
    const pct = Math.round(evt.loaded / evt.total * 100);
    document.getElementById('loading-bar').style.width = pct + '%';
  }
});

app.addEventListener('loaditem', () => {
  _loaded++;
  document.getElementById('loading-count').textContent =
    `${_loaded} / ${_total} instance(s)`;
});

app.addEventListener('load', () => {
  document.getElementById('loading-overlay').classList.add('hidden');
  document.getElementById('topbar-status').textContent =
    `${_total} instance(s)`;
  // Extract patient / series metadata from the first loaded data
  try {
    const ids  = app.getDataIds();
    if (ids.length) {
      const meta = app.getMetaData(ids[0]);
      const pn   = meta?.['00100010']?.value?.[0]?.Alphabetic ?? '';
      const sd   = meta?.['0008103E']?.value?.[0] ?? '';
      const mod  = meta?.['00080060']?.value?.[0] ?? '';
      const parts = [pn, mod, sd].filter(Boolean);
      if (parts.length)
        document.getElementById('topbar-meta').textContent = parts.join('  ·  ');
    }
  } catch { /* non-critical */ }
  // Default to WindowLevel tool
  try { app.setTool('WindowLevel'); } catch { /* may throw if no image */ }
});

app.addEventListener('error', evt => {
  // dwv wraps errors in various event shapes — extract the best message available
  const err = evt.error ?? evt.data ?? evt;
  const msg = err?.message ?? err?.error?.message ?? (typeof err === 'string' ? err : null)
              ?? JSON.stringify(err);
  console.error('[dwv error]', evt);
  document.getElementById('loading-msg').textContent = 'Error: ' + msg;
  document.getElementById('loading-bar').style.background = '#dc2626';
});

// ── Load the series ───────────────────────────────────────────
async function loadSeries() {
  if (!_study || !_series) {
    document.getElementById('loading-msg').textContent =
      'Missing study or series parameter.';
    return;
  }
  try {
    const res  = await fetch(
      `/api/scp/series/list?study=${encodeURIComponent(_study)}&series=${encodeURIComponent(_series)}`
    );
    const data = await res.json();
    if (!data.ok) {
      document.getElementById('loading-msg').textContent =
        'Error: ' + data.error;
      return;
    }
    _total = data.count;
    document.getElementById('loading-count').textContent =
      `0 / ${_total} instance(s)`;

    // An encapsulated video series carries an MPEG-2 / MPEG-4 AVC / HEVC
    // bitstream that dwv cannot decode — it fails with "Unsupported DICOM
    // transfer syntax". Play those in the browser's own player instead.
    if (data.video) {
      showVideoSeries(data.urls);
      return;
    }

    app.loadURLs(data.urls);
  } catch (e) {
    document.getElementById('loading-msg').textContent =
      'Network error: ' + e.message;
  }
}

// ── Video series playback ─────────────────────────────────────
// Work out why a clip would not play. The server answers with JSON when it
// cannot produce a playable stream at all (a raw bitstream with no ffmpeg
// installed to convert it, say); if it did hand back a video, the browser is
// the one refusing it — most often a build without an H.264 decoder.
async function videoErrorMessage(url) {
  try {
    const r  = await fetch(url);
    const ct = r.headers.get('content-type') || '';
    if (ct.includes('json')) {
      const d = await r.json().catch(() => ({}));
      if (d.error) return 'Cannot play this video: ' + d.error;
    } else if (ct.startsWith('video/')) {
      return 'This browser cannot decode this video (the server sent it as '
           + ct + '). Chrome, Edge and Safari play MPEG-4 AVC/H.264; some '
           + 'Linux Firefox and Chromium builds ship without an H.264 decoder.';
    }
  } catch { /* fall through */ }
  return 'Cannot play this video.';
}

let _videoUrls = [];
let _videoIdx  = 0;

function showVideoSeries(urls) {
  _videoUrls = urls;
  // The image tools act on a dwv layer that is never created for video.
  document.getElementById('toolbar').style.display = 'none';
  document.getElementById('layerGroup0').style.display = 'none';
  document.getElementById('video-pane').classList.add('visible');
  if (urls.length > 1)
    document.getElementById('video-nav').classList.add('visible');
  document.getElementById('topbar-status').textContent =
    `${urls.length} video clip(s)`;
  videoGoto(0);
}

function videoGoto(idx) {
  if (!_videoUrls.length) return;
  _videoIdx = Math.max(0, Math.min(idx, _videoUrls.length - 1));
  document.getElementById('video-label').textContent =
    `${_videoIdx + 1} / ${_videoUrls.length}`;

  const player = document.getElementById('video-player');
  player.onerror = async () => {
    const msg = await videoErrorMessage(_videoUrls[_videoIdx]);
    document.getElementById('video-pane').classList.remove('visible');
    document.getElementById('layerGroup0').style.display = 'block';
    document.getElementById('loading-overlay').classList.remove('hidden');
    document.getElementById('loading-msg').textContent = msg;
    document.getElementById('loading-bar').style.background = '#dc2626';
  };
  player.src = _videoUrls[_videoIdx];
  player.load();
}

loadSeries();
