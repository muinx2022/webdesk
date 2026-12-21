"""Tests for mobile viewport syncing, overscroll/zoom lock, and pan clamping."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"
INDEX_HTML = WEB_DIR / "index.html"
STYLES_CSS = WEB_DIR / "styles.css"
APP_JS = WEB_DIR / "js" / "app.js"
INPUT_CAPTURE_JS = WEB_DIR / "js" / "input-capture.js"


def _extract_css_block(css_text: str, selector: str) -> str:
    """Return the first declaration block matching an exact CSS selector."""
    pattern = re.compile(re.escape(selector) + r"\s*\{([^}]*)\}", re.MULTILINE)
    match = pattern.search(css_text)
    assert match is not None, f"CSS block not found for selector: {selector!r}"
    return match.group(1)


def _run_node_module_script(script_body: str) -> dict:
    """Execute an ESM Node.js test harness and parse its JSON stdout."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node executable not available")

    app_url = APP_JS.as_uri()
    input_url = INPUT_CAPTURE_JS.as_uri()
    full_script = script_body.replace("__APP_URL__", json.dumps(app_url)).replace(
        "__INPUT_URL__", json.dumps(input_url)
    )
    proc = subprocess.run(
        [node, "--input-type=module", "-e", full_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node harness failed (exit {proc.returncode})\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_static_html_css_and_cache_busting() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")

    # Viewport meta locks browser pinch-zoom
    meta_match = re.search(r'<meta\s+name="viewport"\s+content="([^"]+)"', html)
    assert meta_match is not None
    viewport_content = meta_match.group(1)
    assert "maximum-scale=1.0" in viewport_content
    assert "user-scalable=no" in viewport_content

    # Cache-busting ?v=11 synced across index.html and app.js
    assert 'href="./styles.css?v=11"' in html
    assert 'src="./js/app.js?v=11"' in html
    assert "from './signaling.js?v=11';" in app_js
    assert "from './webrtc.js?v=11';" in app_js
    assert "from './input-capture.js?v=11';" in app_js
    assert "?v=10" not in html
    assert "?v=10" not in app_js

    # Session root scroll lock
    in_session_block = _extract_css_block(css, "html.in-session,\nhtml.in-session body")
    assert "overflow: hidden;" in in_session_block
    assert "overscroll-behavior: none;" in in_session_block
    assert "width: 100%;" in in_session_block
    assert "height: 100%;" in in_session_block

    # Lobby horizontal overflow guard
    assert "overflow-x: hidden;" in _extract_css_block(css, ".lobby-view")
    assert "flex-wrap: wrap;" in _extract_css_block(css, ".lobby-header")

    # Session & video stage positioning
    session_block = _extract_css_block(css, ".session-view")
    assert "touch-action: none;" in session_block
    assert "overscroll-behavior: none;" in session_block

    stage_block = _extract_css_block(css, ".video-stage")
    assert "position: fixed;" in stage_block
    assert "top: 0;" in stage_block
    assert "left: 0;" in stage_block
    assert "width: 100%;" in stage_block
    assert "height: 100%;" in stage_block

    fit_video_block = _extract_css_block(css, ".video-stage.mode-fit #remote-video")
    assert "min-width: 0;" in fit_video_block
    assert "min-height: 0;" in fit_video_block
    assert "max-width: 100%;" in fit_video_block
    assert "max-height: 100%;" in fit_video_block

    native_stage_block = _extract_css_block(css, ".video-stage.mode-native")
    assert "overscroll-behavior: contain;" in native_stage_block
    assert "-webkit-overflow-scrolling: touch;" in native_stage_block

    assert "touch-action: pan-y;" in _extract_css_block(css, ".session-panel")
    assert "touch-action: manipulation;" in _extract_css_block(css, ".zoom-indicator-btn")
    assert "touch-action: manipulation;" in _extract_css_block(css, ".text-input-bar")

    # Anti-iOS auto-zoom >= 16px on both portrait and coarse-pointer landscape
    media_match = re.search(
        r"@media\s*\(max-width:\s*640px\),\s*\(pointer:\s*coarse\)\s*\{(.*?)\n\}",
        css,
        re.DOTALL,
    )
    assert media_match is not None
    coarse_block = media_match.group(1)
    assert "font-size: 16px;" in coarse_block
    for selector in (".text-input", ".recent-alias-input", ".remote-text-input", ".panel-select"):
        assert selector in coarse_block


NODE_HARNESS_PREAMBLE = r"""
import assert from 'node:assert/strict';

const parsePx = (value, fallback) => {
  if (typeof value === 'string' && value.endsWith('px')) {
    const n = parseFloat(value);
    if (Number.isFinite(n)) return n;
  }
  return fallback;
};

class MockClassList {
  constructor() {
    this._set = new Set();
  }
  add(...names) {
    for (const n of names) this._set.add(n);
  }
  remove(...names) {
    for (const n of names) this._set.delete(n);
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) {
        this._set.delete(name);
        return false;
      }
      this._set.add(name);
      return true;
    }
    if (force) {
      this._set.add(name);
      return true;
    }
    this._set.delete(name);
    return false;
  }
  contains(name) {
    return this._set.has(name);
  }
}

class MockNode {}

class MockElement extends MockNode {
  constructor(tagName = 'DIV', id = '') {
    super();
    this.tagName = tagName.toUpperCase();
    this.id = id;
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.title = '';
    this.type = '';
    this.checked = true;
    this.innerHTML = '';
    this.tabIndex = 0;
    this.scrollLeft = 0;
    this.scrollTop = 0;
    this.selectionStart = 0;
    this.options = [{ value: 'high', textContent: 'High · 2K (12M)' }];
    this.selectedIndex = 0;
    this.videoWidth = 0;
    this.videoHeight = 0;
    this.style = {};
    this.classList = new MockClassList();
    this.attributes = new Map();
    this.children = [];
    this.parentElement = null;
    this._listeners = new Map();
    this._rectOverride = null;
    this._offsetWidth = 0;
    this._offsetHeight = 0;
    this._clientWidth = null;
    this._clientHeight = null;
    this.blurred = false;
  }
  get offsetWidth() { return this._offsetWidth; }
  get offsetHeight() { return this._offsetHeight; }
  get clientWidth() {
    if (this._clientWidth !== null) return this._clientWidth;
    if (typeof this.style.width === 'string' && this.style.width.endsWith('px')) {
      return parseFloat(this.style.width);
    }
    return globalThis.window.innerWidth;
  }
  get clientHeight() {
    if (this._clientHeight !== null) return this._clientHeight;
    if (typeof this.style.height === 'string' && this.style.height.endsWith('px')) {
      return parseFloat(this.style.height);
    }
    return globalThis.window.innerHeight;
  }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  appendChild(child) {
    child.parentElement = this;
    this.children.push(child);
    return child;
  }
  append(...items) {
    for (const item of items) this.appendChild(item);
  }
  remove() {}
  querySelector() { return null; }
  closest() { return null; }
  contains(node) { return node === this; }
  focus() { globalThis.document.activeElement = this; }
  blur() {
    this.blurred = true;
    if (globalThis.document.activeElement === this) {
      globalThis.document.activeElement = null;
    }
  }
  select() {}
  setSelectionRange() {}
  click() {}
  requestFullscreen() { return Promise.resolve(); }
  addEventListener(type, fn, opts) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push({
      fn,
      capture: Boolean(typeof opts === 'object' ? opts && opts.capture : opts),
    });
  }
  removeEventListener(type, fn) {
    const arr = this._listeners.get(type);
    if (!arr) return;
    this._listeners.set(type, arr.filter((entry) => entry.fn !== fn));
  }
  dispatchEvent(event, phase = 'both') {
    event.target = event.target || this;
    const arr = this._listeners.get(event.type) || [];
    for (const entry of arr) {
      if (phase === 'capture' && !entry.capture) continue;
      if (phase === 'bubble' && entry.capture) continue;
      entry.fn(event);
    }
  }
  getBoundingClientRect() {
    if (typeof this._rectOverride === 'function') return this._rectOverride();
    return { left: 0, top: 0, width: this.clientWidth, height: this.clientHeight };
  }
}

class MockHTMLElement extends MockElement {}

function setupEnvironment(layoutW, layoutH, vvState) {
  const elements = new Map();
  const getOrCreate = (id, tag = 'DIV') => {
    if (!elements.has(id)) {
      elements.set(id, new MockHTMLElement(tag, id));
    }
    return elements.get(id);
  };

  const docListeners = new Map();
  const winListeners = new Map();
  const vvListeners = new Map();

  const addL = (map, type, fn, opts) => {
    if (!map.has(type)) map.set(type, []);
    map.get(type).push({ fn, capture: Boolean(typeof opts === 'object' ? opts && opts.capture : opts) });
  };
  const remL = (map, type, fn) => {
    if (!map.has(type)) return;
    map.set(type, map.get(type).filter((e) => e.fn !== fn));
  };

  const stage = getOrCreate('video-stage', 'DIV');
  const video = getOrCreate('remote-video', 'VIDEO');
  video.parentElement = stage;
  stage.appendChild(video);

  const loadingOverlay = getOrCreate('stream-loading-overlay', 'DIV');
  loadingOverlay.hidden = true;
  const sessionView = getOrCreate('session-view', 'DIV');
  sessionView.hidden = true;
  const lobbyView = getOrCreate('lobby-view', 'DIV');
  const waitingOverlay = getOrCreate('waiting-overlay', 'DIV');
  waitingOverlay.hidden = true;
  const sessionPanel = getOrCreate('session-panel', 'DIV');
  sessionPanel.hidden = true;
  const textInputBar = getOrCreate('text-input-bar', 'DIV');
  textInputBar.hidden = true;
  textInputBar._offsetWidth = 374;
  textInputBar._offsetHeight = 96;
  const fmModal = getOrCreate('file-manager-modal', 'DIV');
  fmModal.hidden = true;
  const zoomIndicatorBtn = getOrCreate('zoom-indicator-btn', 'BUTTON');
  zoomIndicatorBtn.hidden = true;
  const deskSticker = getOrCreate('desk-sticker', 'BUTTON');
  deskSticker._offsetWidth = 48;
  deskSticker._offsetHeight = 48;
  const sessionToast = getOrCreate('session-toast', 'DIV');
  sessionToast.hidden = true;
  const specialKeysMenu = getOrCreate('special-keys-menu', 'DIV');
  specialKeysMenu.hidden = true;
  const monitorSelect = getOrCreate('monitor-select', 'SELECT');
  monitorSelect.value = '1';
  const qualitySelect = getOrCreate('quality-select', 'SELECT');
  qualitySelect.value = 'high';
  const passwordInput = getOrCreate('password-input', 'INPUT');
  passwordInput.type = 'password';

  // Compute stage rect from inline style set by _syncVideoStageViewport (CSS position: fixed; top:0; left:0; 100%x100%)
  stage._rectOverride = () => ({
    left: parsePx(stage.style.left, 0),
    top: parsePx(stage.style.top, 0),
    width: parsePx(stage.style.width, globalThis.window.innerWidth),
    height: parsePx(stage.style.height, globalThis.window.innerHeight),
  });

  // Compute transformed video rect from stage rect + CSS transform translate3d(panX, panY, 0) scale(s)
  video._rectOverride = () => {
    const sr = stage.getBoundingClientRect();
    let tx = 0;
    let ty = 0;
    let sc = 1;
    const tr = video.style.transform || '';
    const m = tr.match(/translate3d\(\s*([-\d.e]+)px,\s*([-\d.e]+)px,\s*0\)\s*scale\(\s*([-\d.e]+)\)/);
    if (m) {
      tx = parseFloat(m[1]);
      ty = parseFloat(m[2]);
      sc = parseFloat(m[3]);
    }
    const w = sr.width * sc;
    const h = sr.height * sc;
    const cx = sr.left + sr.width / 2 + tx;
    const cy = sr.top + sr.height / 2 + ty;
    return {
      left: cx - w / 2,
      top: cy - h / 2,
      width: w,
      height: h,
    };
  };

  const docEl = new MockHTMLElement('HTML');
  const bodyEl = new MockHTMLElement('BODY');
  const scrollCalls = [];

  const visualViewport = {
    ...vvState,
    addEventListener: (t, fn, o) => addL(vvListeners, t, fn, o),
    removeEventListener: (t, fn) => remL(vvListeners, t, fn),
  };

  globalThis.Node = MockNode;
  globalThis.Element = MockElement;
  globalThis.HTMLElement = MockHTMLElement;
  globalThis.localStorage = {
    getItem: () => null,
    setItem: () => {},
  };
  globalThis.requestAnimationFrame = (cb) => {
    cb();
    return 1;
  };
  globalThis.cancelAnimationFrame = () => {};
  globalThis.WebSocket = class DummyWS {
    constructor() { this.readyState = 3; }
    close() {}
  };
  globalThis.RTCPeerConnection = class DummyPC {
    constructor() { this.connectionState = 'new'; }
    addTransceiver() {}
    createDataChannel() {
      return {
        readyState: 'connecting',
        bufferedAmount: 0,
        addEventListener() {},
        removeEventListener() {},
        close() {},
      };
    }
    createOffer() { return Promise.resolve({ type: 'offer', sdp: 'v=0' }); }
    setLocalDescription() { return Promise.resolve(); }
    close() {}
    getStats() { return Promise.resolve(new Map()); }
  };

  globalThis.document = {
    documentElement: docEl,
    body: bodyEl,
    activeElement: passwordInput,
    hidden: false,
    fullscreenElement: null,
    title: 'WebDesk',
    getElementById: (id) => getOrCreate(id),
    createElement: (tag) => new MockHTMLElement(tag),
    addEventListener: (t, fn, o) => addL(docListeners, t, fn, o),
    removeEventListener: (t, fn) => remL(docListeners, t, fn),
    exitFullscreen: () => Promise.resolve(),
    _dispatch: (t, ev) => {
      for (const e of (docListeners.get(t) || [])) e.fn(ev);
    },
  };

  globalThis.window = {
    innerWidth: layoutW,
    innerHeight: layoutH,
    devicePixelRatio: 1,
    visualViewport,
    location: { protocol: 'http:', host: 'localhost:17890' },
    scrollTo: (x, y) => scrollCalls.push([x, y]),
    getComputedStyle: (el) => ({
      objectFit: el === video && stage.classList.contains('mode-fit') ? 'contain' : 'none',
    }),
    matchMedia: () => ({
      matches: false,
      addEventListener() {},
      removeEventListener() {},
    }),
    addEventListener: (t, fn, o) => addL(winListeners, t, fn, o),
    removeEventListener: (t, fn) => remL(winListeners, t, fn),
    _winListeners: winListeners,
  };

  return {
    elements,
    stage,
    video,
    loadingOverlay,
    sessionView,
    textInputBar,
    fmModal,
    passwordInput,
    docEl,
    visualViewport,
    scrollCalls,
  };
}

function makeEvent(type, extra = {}) {
  return {
    type,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() {},
    stopImmediatePropagation() {},
    ...extra,
  };
}
"""


def test_mobile_zoom_100_shifted_visual_viewport() -> None:
    script = (
        NODE_HARNESS_PREAMBLE
        + r"""
const env = setupEnvironment(390, 844, {
  offsetLeft: 35,
  offsetTop: 50,
  width: 278,
  height: 602,
  scale: 1.4,
});

const { getRenderedVideoRect, clientToNormalized } = await import(__INPUT_URL__);
await import(__APP_URL__);
document._dispatch('DOMContentLoaded', makeEvent('DOMContentLoaded'));
const app = window.__webdeskApp;
clearInterval(app._hostsPollTimer);
app.signaling.connect = () => Promise.resolve();
app.signaling.sendEndSession = () => {};

// Set 4K remote video metadata
env.video.videoWidth = 3840;
env.video.videoHeight = 2160;

// Enter active session while lobby password input had focus
await app._startWebRTCSession();
assert.equal(env.passwordInput.blurred, true, 'Lobby input must be blurred on session start');
assert.deepEqual(env.scrollCalls, [[0, 0]], 'Window must scroll back to (0,0)');
assert.equal(env.docEl.classList.contains('in-session'), true, 'html.in-session must be set');

// Verify video-stage and loading overlay pinned exactly to visualViewport
assert.equal(env.stage.style.left, '35px');
assert.equal(env.stage.style.top, '50px');
assert.equal(env.stage.style.width, '278px');
assert.equal(env.stage.style.height, '602px');
assert.equal(env.loadingOverlay.style.left, '35px');
assert.equal(env.loadingOverlay.style.top, '50px');
assert.equal(env.loadingOverlay.style.width, '278px');
assert.equal(env.loadingOverlay.style.height, '602px');

// Verify full 4K frame fits inside [35..313] x [50..652] without right/bottom clipping
const rect = getRenderedVideoRect(env.video);
assert.ok(rect.left >= 35 - 1e-6 && rect.left + rect.width <= 313 + 1e-6);
assert.ok(rect.top >= 50 - 1e-6 && rect.top + rect.height <= 652 + 1e-6);

const tl = clientToNormalized(env.video, rect.left, rect.top);
const br = clientToNormalized(env.video, rect.left + rect.width, rect.top + rect.height);
assert.deepEqual(tl, { x: 0, y: 0 });
assert.deepEqual(br, { x: 1, y: 1 });

// Verify _resetToLobby cleans up inline styles and in-session class
app._resetToLobby();
assert.equal(env.docEl.classList.contains('in-session'), false);
assert.equal(env.stage.style.left, '');
assert.equal(env.stage.style.top, '');
assert.equal(env.stage.style.width, '');
assert.equal(env.stage.style.height, '');
assert.equal(env.loadingOverlay.style.left, '');
assert.equal(env.loadingOverlay.style.width, '');

console.log(JSON.stringify({ ok: true, rect, tl, br }));
process.exit(0);
"""
    )
    res = _run_node_module_script(script)
    assert res["ok"] is True


def test_mobile_zoom_500_edge_reachability_and_text_bar() -> None:
    script = (
        NODE_HARNESS_PREAMBLE
        + r"""
const { getRenderedVideoRect, clientToNormalized } = await import(__INPUT_URL__);
const results = {};

for (const cfg of [
  { name: 'portrait_390x844', w: 390, h: 844, barH: 96 },
  { name: 'landscape_844x390', w: 844, h: 390, barH: 96 },
  { name: 'landscape_844x390_tall_bar', w: 844, h: 390, barH: 132 },
]) {
  const env = setupEnvironment(cfg.w, cfg.h, {
    offsetLeft: 0,
    offsetTop: 0,
    width: cfg.w,
    height: cfg.h,
    scale: 1,
  });
  await import(`${__APP_URL__}?case=${cfg.name}`);
  document._dispatch('DOMContentLoaded', makeEvent('DOMContentLoaded'));
  const app = window.__webdeskApp;
  clearInterval(app._hostsPollTimer);
  app.signaling.connect = () => Promise.resolve();
  env.video.videoWidth = 3840;
  env.video.videoHeight = 2160;
  await app._startWebRTCSession();
  env.textInputBar._offsetHeight = cfg.barH;
  env.textInputBar.hidden = true;

  // Zoom to 500%
  app._setZoomAndPan(5, 0, 0, false);
  assert.equal(app.zoomScale, 5);

  // Pull bottom-left (Start Menu: 0, 1) deep into viewport
  app._setZoomAndPan(5, 10000, -10000, false);
  let r = getRenderedVideoRect(env.video);
  const startScreen = { x: r.left, y: r.top + r.height };
  assert.ok(startScreen.x >= 95, `${cfg.name} Start Menu X=${startScreen.x} must be >= 95px from left`);
  assert.ok(cfg.h - startScreen.y >= 95, `${cfg.name} Start Menu Y gap=${cfg.h - startScreen.y} must be >= 95px from bottom`);
  const startNorm = clientToNormalized(env.video, startScreen.x, startScreen.y, true);
  assert.ok(Math.abs(startNorm.x - 0) < 0.001 && Math.abs(startNorm.y - 1) < 0.001);

  // Pull bottom-right (System Tray: 1, 1) deep into viewport
  app._setZoomAndPan(5, -10000, -10000, false);
  r = getRenderedVideoRect(env.video);
  const trayScreen = { x: r.left + r.width, y: r.top + r.height };
  assert.ok(cfg.w - trayScreen.x >= 95, `${cfg.name} Tray X gap=${cfg.w - trayScreen.x} must be >= 95px from right`);
  assert.ok(cfg.h - trayScreen.y >= 95, `${cfg.name} Tray Y gap=${cfg.h - trayScreen.y} must be >= 95px from bottom`);
  const trayNorm = clientToNormalized(env.video, trayScreen.x, trayScreen.y, true);
  assert.ok(Math.abs(trayNorm.x - 1) < 0.001 && Math.abs(trayNorm.y - 1) < 0.001);

  // Pull top-right ([X] button: 1, 0) deep into viewport
  app._setZoomAndPan(5, -10000, 10000, false);
  r = getRenderedVideoRect(env.video);
  const closeScreen = { x: r.left + r.width, y: r.top };
  assert.ok(cfg.w - closeScreen.x >= 95, `${cfg.name} [X] X gap=${cfg.w - closeScreen.x} must be >= 95px from right`);
  assert.ok(closeScreen.y >= 95, `${cfg.name} [X] Y=${closeScreen.y} must be >= 95px from top`);
  const closeNorm = clientToNormalized(env.video, closeScreen.x, closeScreen.y, true);
  assert.ok(Math.abs(closeNorm.x - 1) < 0.001 && Math.abs(closeNorm.y - 0) < 0.001);

  // With #text-input-bar open, bottom edge (y=1) must rise cleanly above bar top
  env.textInputBar.hidden = false;
  app._setZoomAndPan(5, 10000, -10000, false);
  r = getRenderedVideoRect(env.video);
  const barTop = cfg.h - cfg.barH - 10;
  assert.ok(
    r.top + r.height <= barTop,
    `${cfg.name} bottom edge ${r.top + r.height} must clear text bar top ${barTop}`
  );
  results[cfg.name] = { startScreen, trayScreen, closeScreen, barTop, bottomWithBar: r.top + r.height };
}

console.log(JSON.stringify({ ok: true, results }));
process.exit(0);
"""
    )
    res = _run_node_module_script(script)
    assert res["ok"] is True


def test_pinch_zoom_anchors_start_menu_and_native_scroll_contract() -> None:
    script = (
        NODE_HARNESS_PREAMBLE
        + r"""
const env = setupEnvironment(390, 844, {
  offsetLeft: 0,
  offsetTop: 0,
  width: 390,
  height: 844,
  scale: 1,
});
const { getRenderedVideoRect, clientToNormalized } = await import(__INPUT_URL__);
await import(__APP_URL__);
document._dispatch('DOMContentLoaded', makeEvent('DOMContentLoaded'));
const app = window.__webdeskApp;
clearInterval(app._hostsPollTimer);
app.signaling.connect = () => Promise.resolve();
env.video.videoWidth = 3840;
env.video.videoHeight = 2160;
await app._startWebRTCSession();

// Anchor pinch directly on bottom-left Start Menu of 4K video in portrait 390x844
const initialRect = getRenderedVideoRect(env.video);
const anchorX = initialRect.left + 12;
const anchorY = initialRect.top + initialRect.height;
const startNormBefore = clientToNormalized(env.video, anchorX, anchorY, false);
assert.ok(Math.abs(startNormBefore.y - 1) < 0.001);

const steps = [];
for (const target of [2.0, 3.5, 5.0]) {
  const factor = target / app.zoomScale;
  app.pinchStep(factor, anchorX, anchorY, 0, 0);
  const r = getRenderedVideoRect(env.video);
  const screenX = r.left + startNormBefore.x * r.width;
  const screenY = r.top + startNormBefore.y * r.height;
  assert.ok(Math.abs(screenX - anchorX) < 0.01, `At ${target}x screenX=${screenX} drifted from ${anchorX}`);
  assert.ok(Math.abs(screenY - anchorY) < 0.01, `At ${target}x screenY=${screenY} drifted from ${anchorY}`);
  steps.push({ target, screenX, screenY, panY: app.panY });
}

// resetZoom restores exact 100% state
app.resetZoom(true);
assert.equal(app.zoomScale, 1);
assert.equal(app.panX, 0);
assert.equal(app.panY, 0);

// In Fit Screen at 100%, 1-finger drag beyond 12px must preventDefault() to stop browser scroll
const ic = app.inputCapture;
ic._handleTouchStart(makeEvent('touchstart', {
  touches: [{ identifier: 1, clientX: 100, clientY: 400 }],
}));
const fitMove = makeEvent('touchmove', {
  touches: [{ identifier: 1, clientX: 100, clientY: 430 }],
});
ic._handleTouchMove(fitMove);
assert.equal(fitMove.defaultPrevented, true, 'Fit Screen 100% drag must block browser scroll');
assert.equal(app.panX, 0);
assert.equal(app.panY, 0);

// Capture-phase gesture* and 2-finger touchmove on session-view always preventDefault()
for (const gtype of ['gesturestart', 'gesturechange', 'gestureend']) {
  const gev = makeEvent(gtype);
  env.sessionView.dispatchEvent(gev, 'capture');
  assert.equal(gev.defaultPrevented, true, `${gtype} must be prevented in session`);
}
const twoFinger = makeEvent('touchmove', {
  touches: [
    { identifier: 1, clientX: 100, clientY: 200 },
    { identifier: 2, clientX: 200, clientY: 200 },
  ],
});
env.sessionView.dispatchEvent(twoFinger, 'capture');
assert.equal(twoFinger.defaultPrevented, true, '2-finger touchmove on session-view must be prevented');

// Switch to 1:1 Native mode: 1-finger scroll drag must NOT be prevented
app.viewMode = 'native';
app._updateViewModeUI(true);
ic._handleTouchStart(makeEvent('touchstart', {
  touches: [{ identifier: 2, clientX: 100, clientY: 400 }],
}));
const nativeMove = makeEvent('touchmove', {
  touches: [{ identifier: 2, clientX: 100, clientY: 440 }],
});
ic._handleTouchMove(nativeMove);
assert.equal(nativeMove.defaultPrevented, false, '1:1 Native mode must allow natural scroll');

console.log(JSON.stringify({ ok: true, anchorX, anchorY, steps }));
process.exit(0);
"""
    )
    res = _run_node_module_script(script)
    assert res["ok"] is True
