/**
 * Pixel-accurate mouse, wheel, and keyboard input capture for WebDesk.
 * Accounts for `object-fit: contain` letterboxing/pillarboxing and normalizes
 * pointer coordinates to [0.0, 1.0] relative to the rendered video frame.
 */

/**
 * Compute the exact on-screen rectangle of the rendered video pixels
 * inside a <video> element, accounting for CSS object-fit modes.
 *
 * @param {HTMLVideoElement} videoEl
 * @returns {{ left: number, top: number, width: number, height: number } | null}
 */
export function getRenderedVideoRect(videoEl) {
  if (!videoEl) return null;

  const rect = videoEl.getBoundingClientRect();
  const vw = videoEl.videoWidth;
  const vh = videoEl.videoHeight;

  if (rect.width <= 0 || rect.height <= 0 || !vw || !vh) {
    return null;
  }

  const style = window.getComputedStyle(videoEl);
  const objectFit = style ? style.objectFit : 'contain';

  if (objectFit === 'none') {
    const scaleX = videoEl.offsetWidth > 0 ? rect.width / videoEl.offsetWidth : 1;
    const scaleY = videoEl.offsetHeight > 0 ? rect.height / videoEl.offsetHeight : 1;
    const renderedWidth = vw * scaleX;
    const renderedHeight = vh * scaleY;
    const left = rect.left + (rect.width - renderedWidth) / 2;
    const top = rect.top + (rect.height - renderedHeight) / 2;
    return { left, top, width: renderedWidth, height: renderedHeight };
  }

  if (objectFit === 'fill') {
    return {
      left: rect.left,
      top: rect.top,
      width: rect.width,
      height: rect.height,
    };
  }

  // Handle 'contain' (and 'scale-down' when video exceeds container)
  const videoAspect = vw / vh;
  const boxAspect = rect.width / rect.height;

  let renderedWidth;
  let renderedHeight;
  let left;
  let top;

  if (boxAspect > videoAspect) {
    // Pillarboxed: height fills box, black bars on left/right
    renderedHeight = rect.height;
    renderedWidth = rect.height * videoAspect;
    left = rect.left + (rect.width - renderedWidth) / 2;
    top = rect.top;
  } else {
    // Letterboxed: width fills box, black bars on top/bottom
    renderedWidth = rect.width;
    renderedHeight = rect.width / videoAspect;
    left = rect.left;
    top = rect.top + (rect.height - renderedHeight) / 2;
  }

  if (objectFit === 'scale-down' && vw <= rect.width && vh <= rect.height) {
    renderedWidth = vw;
    renderedHeight = vh;
    left = rect.left + (rect.width - renderedWidth) / 2;
    top = rect.top + (rect.height - renderedHeight) / 2;
  }

  return { left, top, width: renderedWidth, height: renderedHeight };
}

/**
 * Convert viewport (clientX, clientY) coordinates into normalized [0.0, 1.0]
 * coordinates within the rendered video pixels. Returns null if outside.
 *
 * @param {HTMLVideoElement} videoEl
 * @param {number} clientX
 * @param {number} clientY
 * @param {boolean} [clampOutside=false]
 * @returns {{ x: number, y: number } | null}
 */
export function clientToNormalized(videoEl, clientX, clientY, clampOutside = false) {
  const box = getRenderedVideoRect(videoEl);
  if (!box || box.width <= 0 || box.height <= 0) {
    return null;
  }

  const rx = clientX - box.left;
  const ry = clientY - box.top;

  if (!clampOutside && (rx < 0 || ry < 0 || rx > box.width || ry > box.height)) {
    return null;
  }

  const x = Math.min(1, Math.max(0, rx / box.width));
  const y = Math.min(1, Math.max(0, ry / box.height));

  return {
    x: Number(x.toFixed(5)),
    y: Number(y.toFixed(5)),
  };
}

/**
 * Determine if a keyboard event originated inside a local UI control
 * (e.g. toolbar dropdown, select, or text input) that should not forward keys.
 *
 * @param {EventTarget | null} target
 * @returns {boolean}
 */
function isLocalControlTarget(target) {
  if (!(target instanceof Element)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
    return true;
  }
  if (target instanceof HTMLElement && target.isContentEditable) {
    return true;
  }
  if (
    target.closest('#desk-sticker') ||
    target.closest('#session-panel') ||
    target.closest('#zoom-indicator-btn') ||
    target.closest('#text-input-bar') ||
    target.closest('#file-manager-modal') ||
    target.closest('#session-toolbar')
  ) {
    return true;
  }
  return false;
}

export class InputCapture {
  /**
   * @param {Object} options
   * @param {HTMLVideoElement} options.videoEl
   * @param {(payload: Record<string, any>) => void} options.sendControl
   * @param {boolean} [options.enabled=true]
   * @param {{ canPinchZoom: () => boolean, isZoomed: () => boolean, isFitMode?: () => boolean, getZoomScale?: () => number, pinchStep: (scaleFactor: number, midClientX: number, midClientY: number, dMidX: number, dMidY: number) => void, endPinch?: () => void, panBy: (dx: number, dy: number) => void } | null} [options.viewportController=null]
   * @param {(() => boolean) | null} [options.shouldConsumePointerDown=null]
   * @param {(() => boolean) | null} [options.shouldBlockRemoteKeyboard=null]
   */
  constructor(options) {
    this.videoEl = options.videoEl;
    this.sendControl = options.sendControl;
    this.enabled = options.enabled !== false;
    this.viewportController = options.viewportController || null;
    this.shouldConsumePointerDown =
      typeof options.shouldConsumePointerDown === 'function'
        ? options.shouldConsumePointerDown
        : null;
    this.shouldBlockRemoteKeyboard =
      typeof options.shouldBlockRemoteKeyboard === 'function'
        ? options.shouldBlockRemoteKeyboard
        : null;
    this._touchSurface = this.videoEl ? (this.videoEl.parentElement || this.videoEl) : null;

    this._attached = false;
    this._rafId = null;
    /** @type {{ x: number, y: number } | null} */
    this._pendingMovePos = null;
    /** @type {Set<number>} */
    this._pressedButtons = new Set();
    /** @type {Set<number>} */
    this._suppressedMouseButtons = new Set();
    /** @type {Set<string>} */
    this._forwardedKeys = new Set();
    /** @type {{ lastX: number, lastY: number } | null} */
    this._mousePan = null;
    /** @type {{ prevDist: number, prevMidX: number, prevMidY: number } | null} */
    this._pinch = null;
    /** @type {{ identifier: number, startX: number, startY: number, lastX: number, lastY: number, moved: boolean, suppressClick?: boolean } | null} */
    this._touchTap = null;
    /** @type {{ time: number, clientX: number, clientY: number, x: number, y: number } | null} */
    this._lastTouchTap = null;
    this._hadMultiTouch = false;
    this._pasteFallbackTimer = null;
    this._suppressedKeyUpV = false;

    // Bind handlers once for clean attach/detach symmetry
    this._onMouseMove = this._handleMouseMove.bind(this);
    this._onMousePanMove = this._handleMousePanMove.bind(this);
    this._onMouseDown = this._handleMouseDown.bind(this);
    this._onMouseUp = this._handleMouseUp.bind(this);
    this._onContextMenu = this._handleContextMenu.bind(this);
    this._onWheel = this._handleWheel.bind(this);
    this._onTouchStart = this._handleTouchStart.bind(this);
    this._onTouchMove = this._handleTouchMove.bind(this);
    this._onTouchEnd = this._handleTouchEnd.bind(this);
    this._onTouchCancel = this._handleTouchCancel.bind(this);
    this._onKeyDown = this._handleKeyDown.bind(this);
    this._onKeyUp = this._handleKeyUp.bind(this);
    this._onPaste = this._handlePaste.bind(this);
    this._onWindowBlur = this._handleWindowBlur.bind(this);
    this._onVisibilityChange = this._handleVisibilityChange.bind(this);
  }

  /**
   * Enable or disable remote input forwarding.
   * When disabled, clears pending mouse move frames and releases active inputs.
   * @param {boolean} enabled
   */
  setEnabled(enabled) {
    const next = Boolean(enabled);
    if (this.enabled === next) return;
    this.enabled = next;
    if (next) {
      this._stopMousePan();
    } else {
      this._cancelPendingMove();
      this._cancelPasteFallback();
      this._pressedButtons.clear();
      this._forwardedKeys.clear();
      this.sendControl({ type: 'release_all' });
    }
  }

  /**
   * Attach all DOM input listeners cleanly.
   */
  attach() {
    if (this._attached || !this.videoEl) return;
    this._attached = true;

    this.videoEl.addEventListener('mousemove', this._onMouseMove);
    window.addEventListener('mouseup', this._onMouseUp);
    this.videoEl.addEventListener('contextmenu', this._onContextMenu);
    this.videoEl.addEventListener('wheel', this._onWheel, { passive: false });
    if (this._touchSurface) {
      this._touchSurface.addEventListener('mousedown', this._onMouseDown);
      this._touchSurface.addEventListener('touchstart', this._onTouchStart, { passive: false });
      this._touchSurface.addEventListener('touchmove', this._onTouchMove, { passive: false });
      this._touchSurface.addEventListener('touchend', this._onTouchEnd, { passive: false });
      this._touchSurface.addEventListener('touchcancel', this._onTouchCancel);
    }

    window.addEventListener('keydown', this._onKeyDown);
    window.addEventListener('keyup', this._onKeyUp);
    window.addEventListener('paste', this._onPaste);
    window.addEventListener('blur', this._onWindowBlur);
    document.addEventListener('visibilitychange', this._onVisibilityChange);
  }

  /**
   * Detach all DOM input listeners and cancel pending animation frames.
   */
  detach() {
    if (!this._attached) return;
    this._attached = false;

    this._cancelPendingMove();
    this._cancelPasteFallback();
    this._stopMousePan();
    this._pressedButtons.clear();
    this._suppressedMouseButtons.clear();
    this._forwardedKeys.clear();
    this._pinch = null;
    this._touchTap = null;
    this._lastTouchTap = null;
    this._hadMultiTouch = false;

    if (this.videoEl) {
      this.videoEl.removeEventListener('mousemove', this._onMouseMove);
      this.videoEl.removeEventListener('contextmenu', this._onContextMenu);
      this.videoEl.removeEventListener('wheel', this._onWheel);
    }

    if (this._touchSurface) {
      this._touchSurface.removeEventListener('mousedown', this._onMouseDown);
      this._touchSurface.removeEventListener('touchstart', this._onTouchStart);
      this._touchSurface.removeEventListener('touchmove', this._onTouchMove);
      this._touchSurface.removeEventListener('touchend', this._onTouchEnd);
      this._touchSurface.removeEventListener('touchcancel', this._onTouchCancel);
    }

    window.removeEventListener('mouseup', this._onMouseUp);
    window.removeEventListener('keydown', this._onKeyDown);
    window.removeEventListener('keyup', this._onKeyUp);
    window.removeEventListener('paste', this._onPaste);
    window.removeEventListener('blur', this._onWindowBlur);
    document.removeEventListener('visibilitychange', this._onVisibilityChange);
  }

  _cancelPasteFallback() {
    if (this._pasteFallbackTimer !== null) {
      clearTimeout(this._pasteFallbackTimer);
      this._pasteFallbackTimer = null;
    }
    this._suppressedKeyUpV = false;
  }

  _cancelPendingMove() {
    if (this._rafId !== null) {
      cancelAnimationFrame(this._rafId);
      this._rafId = null;
    }
    this._pendingMovePos = null;
  }

  _handleMouseMove(event) {
    if (!this.enabled) return;

    const pos = clientToNormalized(this.videoEl, event.clientX, event.clientY);
    if (!pos) return;

    this._pendingMovePos = pos;
    if (this._rafId !== null) return;

    this._rafId = requestAnimationFrame(() => {
      this._rafId = null;
      const movePos = this._pendingMovePos;
      this._pendingMovePos = null;
      if (!this.enabled || !movePos) return;

      this.sendControl({
        type: 'mouse_move',
        x: movePos.x,
        y: movePos.y,
      });
    });
  }

  _startMousePan(clientX, clientY) {
    this._mousePan = { lastX: clientX, lastY: clientY };
    window.addEventListener('mousemove', this._onMousePanMove);
  }

  _stopMousePan() {
    if (!this._mousePan) return;
    this._mousePan = null;
    window.removeEventListener('mousemove', this._onMousePanMove);
  }

  _handleMousePanMove(event) {
    if (!this._mousePan) return;
    const dx = event.clientX - this._mousePan.lastX;
    const dy = event.clientY - this._mousePan.lastY;
    this._mousePan.lastX = event.clientX;
    this._mousePan.lastY = event.clientY;
    if (this.viewportController && typeof this.viewportController.panBy === 'function') {
      this.viewportController.panBy(dx, dy);
    }
  }

  _handleMouseDown(event) {
    if (this.shouldConsumePointerDown && this.shouldConsumePointerDown()) {
      event.preventDefault();
      this._suppressedMouseButtons.add(event.button);
      return;
    }

    if (!this.enabled) {
      if (
        event.button === 0 &&
        this.viewportController &&
        this.viewportController.isZoomed()
      ) {
        event.preventDefault();
        this._startMousePan(event.clientX, event.clientY);
      }
      return;
    }

    if (event.target !== this.videoEl) return;

    const pos = clientToNormalized(this.videoEl, event.clientX, event.clientY);
    if (!pos) return;

    event.preventDefault();
    this.videoEl.focus({ preventScroll: true });
    this._cancelPendingMove();
    this._pressedButtons.add(event.button);

    this.sendControl({
      type: 'mouse_down',
      button: event.button,
      x: pos.x,
      y: pos.y,
    });
  }

  _handleMouseUp(event) {
    if (this._mousePan && event.button === 0) {
      this._stopMousePan();
      return;
    }

    if (this._suppressedMouseButtons.delete(event.button)) {
      return;
    }

    if (!this.enabled) return;

    const wasPressed = this._pressedButtons.delete(event.button);
    const pos = clientToNormalized(
      this.videoEl,
      event.clientX,
      event.clientY,
      wasPressed,
    );
    if (!pos) return;

    // Only suppress/forward mouseup if target is the video or this button started on the video
    if (!wasPressed && event.target !== this.videoEl) {
      return;
    }

    if (event.target === this.videoEl) {
      event.preventDefault();
    }
    this._cancelPendingMove();

    this.sendControl({
      type: 'mouse_up',
      button: event.button,
      x: pos.x,
      y: pos.y,
    });
  }

  _handleContextMenu(event) {
    event.preventDefault();
  }

  _handleWheel(event) {
    if (!this.enabled) return;

    const pos = clientToNormalized(this.videoEl, event.clientX, event.clientY);
    if (!pos) return;

    event.preventDefault();

    // Win32 WHEEL_DELTA convention: +120 = scroll up, -120 = scroll down
    const dy = event.deltaY !== 0 ? -Math.sign(event.deltaY) * 120 : 0;
    const dx = event.deltaX !== 0 ? Math.sign(event.deltaX) * 120 : 0;

    if (dx === 0 && dy === 0) return;

    this.sendControl({
      type: 'wheel',
      dx,
      dy,
    });
  }

  _handleTouchStart(event) {
    if (
      event.touches.length >= 2 &&
      this.viewportController &&
      this.viewportController.canPinchZoom()
    ) {
      if (this.shouldConsumePointerDown) {
        this.shouldConsumePointerDown();
      }
      this._touchTap = null;
      this._hadMultiTouch = true;
      const t0 = event.touches[0];
      const t1 = event.touches[1];
      const dist = Math.max(1, Math.hypot(t1.clientX - t0.clientX, t1.clientY - t0.clientY));
      const midX = (t0.clientX + t1.clientX) / 2;
      const midY = (t0.clientY + t1.clientY) / 2;
      this._pinch = { prevDist: dist, prevMidX: midX, prevMidY: midY };
      event.preventDefault();
      return;
    }

    if (event.touches.length === 1) {
      const consumed = Boolean(this.shouldConsumePointerDown && this.shouldConsumePointerDown());
      this._pinch = null;
      this._hadMultiTouch = false;
      const touch = event.touches[0];
      this._touchTap = {
        identifier: touch.identifier,
        startX: touch.clientX,
        startY: touch.clientY,
        lastX: touch.clientX,
        lastY: touch.clientY,
        moved: false,
        suppressClick: consumed,
      };
      return;
    }

    this._touchTap = null;
    this._hadMultiTouch = true;
  }

  _handleTouchMove(event) {
    if (
      event.touches.length >= 2 &&
      this.viewportController &&
      this.viewportController.canPinchZoom()
    ) {
      event.preventDefault();
      const t0 = event.touches[0];
      const t1 = event.touches[1];
      const dist = Math.max(1, Math.hypot(t1.clientX - t0.clientX, t1.clientY - t0.clientY));
      const midX = (t0.clientX + t1.clientX) / 2;
      const midY = (t0.clientY + t1.clientY) / 2;
      if (!this._pinch) {
        this._pinch = { prevDist: dist, prevMidX: midX, prevMidY: midY };
        this._hadMultiTouch = true;
        this._touchTap = null;
        return;
      }
      const scaleFactor = dist / this._pinch.prevDist;
      const dMidX = midX - this._pinch.prevMidX;
      const dMidY = midY - this._pinch.prevMidY;
      this.viewportController.pinchStep(scaleFactor, midX, midY, dMidX, dMidY);
      this._pinch.prevDist = dist;
      this._pinch.prevMidX = midX;
      this._pinch.prevMidY = midY;
      return;
    }

    if (event.touches.length === 1 && this._touchTap) {
      let touch = null;
      for (const item of event.touches) {
        if (item.identifier === this._touchTap.identifier) {
          touch = item;
          break;
        }
      }
      if (!touch) return;

      const totalDist = Math.hypot(
        touch.clientX - this._touchTap.startX,
        touch.clientY - this._touchTap.startY,
      );
      const isZoomed = Boolean(this.viewportController && this.viewportController.isZoomed());
      const isFitMode = Boolean(
        this.viewportController && typeof this.viewportController.isFitMode === 'function'
          ? this.viewportController.isFitMode()
          : isZoomed,
      );
      const threshold = isZoomed ? 8 : 12;
      if (totalDist >= threshold) {
        this._touchTap.moved = true;
      }
      if (this._touchTap.moved && (isZoomed || isFitMode)) {
        event.preventDefault();
        if (isZoomed) {
          this.viewportController.panBy(
            touch.clientX - this._touchTap.lastX,
            touch.clientY - this._touchTap.lastY,
          );
        }
      }
      this._touchTap.lastX = touch.clientX;
      this._touchTap.lastY = touch.clientY;
    }
  }

  _handleTouchEnd(event) {
    if (event.touches.length >= 2) {
      const t0 = event.touches[0];
      const t1 = event.touches[1];
      const dist = Math.max(1, Math.hypot(t1.clientX - t0.clientX, t1.clientY - t0.clientY));
      const midX = (t0.clientX + t1.clientX) / 2;
      const midY = (t0.clientY + t1.clientY) / 2;
      this._pinch = { prevDist: dist, prevMidX: midX, prevMidY: midY };
      return;
    }

    if (event.touches.length === 1) {
      const wasPinching = this._pinch !== null;
      this._pinch = null;
      if (wasPinching && this.viewportController && typeof this.viewportController.endPinch === 'function') {
        this.viewportController.endPinch();
      }
      const rem = event.touches[0];
      this._touchTap = {
        identifier: rem.identifier,
        startX: rem.clientX,
        startY: rem.clientY,
        lastX: rem.clientX,
        lastY: rem.clientY,
        moved: true,
      };
      return;
    }

    const wasPinching = this._pinch !== null;
    this._pinch = null;
    if (wasPinching && this.viewportController && typeof this.viewportController.endPinch === 'function') {
      this.viewportController.endPinch();
    }
    const tap = this._touchTap;
    const hadMulti = this._hadMultiTouch;
    this._touchTap = null;
    this._hadMultiTouch = false;

    if (hadMulti || (tap && (tap.moved || tap.suppressClick))) {
      event.preventDefault();
      return;
    }

    if (!this.enabled || !tap) return;

    let matchedTouch = null;
    for (const touch of event.changedTouches) {
      if (touch.identifier === tap.identifier) {
        matchedTouch = touch;
        break;
      }
    }
    if (!matchedTouch) return;

    const dist = Math.hypot(
      matchedTouch.clientX - tap.startX,
      matchedTouch.clientY - tap.startY,
    );
    if (dist >= 12) return;

    let pos = clientToNormalized(
      this.videoEl,
      matchedTouch.clientX,
      matchedTouch.clientY,
    );
    if (!pos) return;

    const now = typeof performance !== 'undefined' && typeof performance.now === 'function'
      ? performance.now()
      : Date.now();
    const prevTap = this._lastTouchTap;
    if (
      prevTap &&
      now - prevTap.time <= 350 &&
      Math.hypot(
        matchedTouch.clientX - prevTap.clientX,
        matchedTouch.clientY - prevTap.clientY,
      ) <= 24
    ) {
      pos = { x: prevTap.x, y: prevTap.y };
    }
    this._lastTouchTap = {
      time: now,
      clientX: matchedTouch.clientX,
      clientY: matchedTouch.clientY,
      x: pos.x,
      y: pos.y,
    };

    event.preventDefault();
    this.videoEl.focus({ preventScroll: true });
    this._cancelPendingMove();

    this.sendControl({ type: 'mouse_move', x: pos.x, y: pos.y });
    this.sendControl({ type: 'mouse_down', button: 0, x: pos.x, y: pos.y });
    this.sendControl({ type: 'mouse_up', button: 0, x: pos.x, y: pos.y });
  }

  _handleTouchCancel() {
    const wasPinching = this._pinch !== null;
    this._pinch = null;
    this._touchTap = null;
    this._hadMultiTouch = false;
    if (wasPinching && this.viewportController && typeof this.viewportController.endPinch === 'function') {
      this.viewportController.endPinch();
    }
  }

  _handleKeyDown(event) {
    if (!this.enabled) return;
    if (event.defaultPrevented) return;
    if (this.shouldBlockRemoteKeyboard && this.shouldBlockRemoteKeyboard()) return;
    if (isLocalControlTarget(event.target)) return;

    // Mobile / IME soft-keyboard fallback when browser emits empty or 'Unidentified' code
    if (!event.code || event.code === 'Unidentified') {
      if (
        event.key &&
        event.key.length === 1 &&
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey
      ) {
        event.preventDefault();
        this.sendControl({
          type: 'type_text',
          text: event.key,
        });
      }
      return;
    }

    // Allow external Ctrl+V / Cmd+V to trigger native `paste` event first
    if (
      (event.ctrlKey || event.metaKey) &&
      !event.altKey &&
      !event.shiftKey &&
      event.code === 'KeyV'
    ) {
      this._cancelPasteFallback();
      this._pasteFallbackTimer = setTimeout(() => {
        this._pasteFallbackTimer = null;
        if (!this.enabled) return;
        if (this.shouldBlockRemoteKeyboard && this.shouldBlockRemoteKeyboard()) return;
        this._forwardedKeys.add('KeyV');
        this.sendControl({ type: 'key_down', code: 'KeyV' });
      }, 0);
      return;
    }

    event.preventDefault();
    this._forwardedKeys.add(event.code);
    this.sendControl({
      type: 'key_down',
      code: event.code,
    });
  }

  _handleKeyUp(event) {
    if (!this.enabled) return;
    if (this.shouldBlockRemoteKeyboard && this.shouldBlockRemoteKeyboard()) return;
    if (isLocalControlTarget(event.target)) return;
    if (!event.code || event.code === 'Unidentified') return;

    if (event.code === 'KeyV' && this._suppressedKeyUpV) {
      this._suppressedKeyUpV = false;
      this._forwardedKeys.delete('KeyV');
      event.preventDefault();
      return;
    }

    if (!this._forwardedKeys.delete(event.code)) {
      return;
    }

    event.preventDefault();
    this.sendControl({
      type: 'key_up',
      code: event.code,
    });
  }

  _handlePaste(event) {
    if (!this.enabled) return;
    if (this.shouldBlockRemoteKeyboard && this.shouldBlockRemoteKeyboard()) return;
    if (isLocalControlTarget(event.target)) return;

    const text = event.clipboardData ? event.clipboardData.getData('text/plain') : '';
    if (!text) return;

    const fromKeyV = this._pasteFallbackTimer !== null;
    this._cancelPasteFallback();
    this._suppressedKeyUpV = fromKeyV;
    event.preventDefault();

    this.sendControl({ type: 'release_all' });
    this.sendControl({
      type: 'paste_text',
      text,
    });
  }

  _handleWindowBlur() {
    this._cancelPendingMove();
    this._cancelPasteFallback();
    this._stopMousePan();
    this._pressedButtons.clear();
    this._suppressedMouseButtons.clear();
    this._forwardedKeys.clear();
    this._pinch = null;
    this._touchTap = null;
    this._lastTouchTap = null;
    this._hadMultiTouch = false;
    if (this.enabled) {
      this.sendControl({ type: 'release_all' });
    }
  }

  _handleVisibilityChange() {
    if (document.hidden) {
      this._cancelPendingMove();
      this._cancelPasteFallback();
      this._stopMousePan();
      this._pressedButtons.clear();
      this._suppressedMouseButtons.clear();
      this._forwardedKeys.clear();
      this._pinch = null;
      this._touchTap = null;
      this._lastTouchTap = null;
      this._hadMultiTouch = false;
      if (this.enabled) {
        this.sendControl({ type: 'release_all' });
      }
    }
  }
}

export default InputCapture;
