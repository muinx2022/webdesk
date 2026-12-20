/**
 * WebSocket signaling client for WebDesk.
 * Handles connection lifecycle, heartbeat pings, reconnection backoff,
 * and typed signaling message helpers.
 */

const HEARTBEAT_INTERVAL_MS = 25_000;
const INITIAL_RECONNECT_DELAY_MS = 1_000;
const MAX_RECONNECT_DELAY_MS = 10_000;

export class SignalingClient {
  /**
   * @param {Object} [options]
   * @param {string} [options.url] Optional WebSocket URL override.
   * @param {boolean} [options.autoReconnect=true] Reconnect automatically on unexpected drops.
   */
  constructor(options = {}) {
    const defaultProtocol =
      typeof location !== 'undefined' && location.protocol === 'https:' ? 'wss:' : 'ws:';
    const defaultHost = typeof location !== 'undefined' ? location.host : 'localhost:8000';

    this.url = options.url || `${defaultProtocol}//${defaultHost}/ws`;
    this.autoReconnect = options.autoReconnect !== false;

    /** @type {WebSocket | null} */
    this.ws = null;

    // Direct callback hooks
    /** @type {(() => void) | null} */
    this.onOpen = null;
    /** @type {((event: CloseEvent) => void) | null} */
    this.onClose = null;
    /** @type {((msg: Record<string, any>) => void) | null} */
    this.onMessage = null;
    /** @type {((err: Event) => void) | null} */
    this.onError = null;
    /** @type {((state: 'connecting' | 'connected' | 'disconnected') => void) | null} */
    this.onStateChange = null;

    /** @type {Map<string, Set<Function>>} */
    this._listeners = new Map();
    /** @type {Promise<void> | null} */
    this._connectPromise = null;
    this._manualClose = false;
    this._reconnectAttempt = 0;
    this._reconnectTimer = null;
    this._heartbeatTimer = null;
    this._state = 'disconnected';
  }

  /** Current connection state: 'connecting' | 'connected' | 'disconnected' */
  get state() {
    return this._state;
  }

  get isConnected() {
    return this.ws !== null && this.ws.readyState === WebSocket.OPEN;
  }

  /**
   * Subscribe to an event ('open', 'close', 'message', 'error', 'state', or a message type).
   * @param {string} event
   * @param {Function} handler
   * @returns {() => void} Unsubscribe callback
   */
  on(event, handler) {
    if (!this._listeners.has(event)) {
      this._listeners.set(event, new Set());
    }
    this._listeners.get(event).add(handler);
    return () => this.off(event, handler);
  }

  /**
   * Remove an event listener.
   * @param {string} event
   * @param {Function} handler
   */
  off(event, handler) {
    const set = this._listeners.get(event);
    if (set) {
      set.delete(handler);
    }
  }

  _emit(event, payload) {
    const set = this._listeners.get(event);
    if (!set) return;
    for (const fn of set) {
      try {
        fn(payload);
      } catch (err) {
        console.error(`[SignalingClient] listener error on "${event}":`, err);
      }
    }
  }

  _setState(nextState) {
    if (this._state === nextState) return;
    this._state = nextState;
    if (typeof this.onStateChange === 'function') {
      this.onStateChange(nextState);
    }
    this._emit('state', nextState);
  }

  /**
   * Open WebSocket signaling connection. Safe to call repeatedly.
   * @returns {Promise<void>}
   */
  connect() {
    this._manualClose = false;
    this._clearReconnectTimer();

    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      return Promise.resolve();
    }

    if (this._connectPromise) {
      return this._connectPromise;
    }

    this._setState('connecting');

    this._connectPromise = new Promise((resolve, reject) => {
      let settled = false;
      let socket;

      try {
        socket = new WebSocket(this.url);
      } catch (err) {
        this._connectPromise = null;
        this._setState('disconnected');
        reject(err);
        return;
      }

      this.ws = socket;

      socket.onopen = () => {
        if (this.ws !== socket) return;
        this._connectPromise = null;
        this._reconnectAttempt = 0;
        this._setState('connected');
        this._startHeartbeat();

        if (typeof this.onOpen === 'function') {
          this.onOpen();
        }
        this._emit('open');

        if (!settled) {
          settled = true;
          resolve();
        }
      };

      socket.onmessage = (event) => {
        if (this.ws !== socket) return;
        let msg;
        try {
          msg = JSON.parse(event.data);
        } catch (err) {
          console.warn('[SignalingClient] Failed to parse message:', err);
          return;
        }

        if (!msg || typeof msg !== 'object') return;
        if (msg.type === 'pong') {
          this._emit('pong', msg);
          return;
        }

        if (typeof this.onMessage === 'function') {
          this.onMessage(msg);
        }
        this._emit('message', msg);
        if (typeof msg.type === 'string') {
          this._emit(msg.type, msg);
        }
      };

      socket.onerror = (event) => {
        if (this.ws !== socket) return;
        if (typeof this.onError === 'function') {
          this.onError(event);
        }
        this._emit('error', event);
      };

      socket.onclose = (event) => {
        if (this.ws !== socket) return;
        this.ws = null;
        this._connectPromise = null;
        this._stopHeartbeat();
        this._setState('disconnected');

        if (typeof this.onClose === 'function') {
          this.onClose(event);
        }
        this._emit('close', event);

        if (!settled) {
          settled = true;
          reject(new Error(`WebSocket closed before opening (code=${event.code})`));
        }

        if (!this._manualClose && this.autoReconnect) {
          this._scheduleReconnect();
        }
      };
    });

    return this._connectPromise;
  }

  /**
   * Send a JSON signaling payload.
   * @param {Record<string, any>} msg
   * @returns {boolean} True if sent over an open socket.
   */
  send(msg) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    try {
      this.ws.send(JSON.stringify(msg));
      return true;
    } catch (err) {
      console.error('[SignalingClient] Failed to send message:', err);
      return false;
    }
  }

  /**
   * Close the signaling socket and disable auto-reconnect.
   * @param {number} [code=1000]
   * @param {string} [reason='client_close']
   */
  close(code = 1000, reason = 'client_close') {
    this._manualClose = true;
    this._clearReconnectTimer();
    this._stopHeartbeat();
    this._connectPromise = null;

    const socket = this.ws;
    this.ws = null;
    if (socket) {
      socket.onopen = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      if (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING) {
        try {
          socket.close(code, reason);
        } catch {
          // Ignore close errors during teardown
        }
      }
    }
    this._setState('disconnected');
  }

  // ---- Typed Signaling Helpers ----

  /**
   * Request a remote desktop session to a 9-digit Desk ID.
   * @param {string} deskId
   * @param {string} viewerName
   * @param {string | null} [password=null]
   * @param {string | null} [authToken=null]
   */
  sendConnectRequest(deskId, viewerName, password = null, authToken = null) {
    const payload = {
      type: 'connect_request',
      desk_id: deskId,
      viewer_name: viewerName || 'Web Viewer',
      password: password && password.length > 0 ? password : null,
    };
    if (typeof authToken === 'string' && authToken.trim().length > 0) {
      payload.auth_token = authToken.trim();
    }
    return this.send(payload);
  }

  /**
   * Relay viewer WebRTC SDP offer to the host.
   * @param {string} sessionId
   * @param {string} sdp
   * @param {string} [sdpType='offer']
   */
  sendSdpOffer(sessionId, sdp, sdpType = 'offer') {
    return this.send({
      type: 'sdp_offer',
      session_id: sessionId,
      sdp,
      sdp_type: sdpType,
    });
  }

  /**
   * Relay local ICE candidate (or null when gathering completes).
   * @param {string} sessionId
   * @param {{ candidate: string, sdpMid: string | null, sdpMLineIndex: number | null } | null} candidate
   */
  sendIceCandidate(sessionId, candidate) {
    return this.send({
      type: 'ice_candidate',
      session_id: sessionId,
      candidate,
    });
  }

  /**
   * Query online status and host_name metadata for up to 20 Desk IDs.
   * @param {string[]} deskIds
   */
  sendQueryHosts(deskIds) {
    if (!Array.isArray(deskIds) || deskIds.length === 0) return false;
    return this.send({
      type: 'query_hosts',
      desk_ids: deskIds.slice(0, 20),
    });
  }

  /**
   * Terminate an active or pending session.
   * @param {string} sessionId
   * @param {string} [reason='user_disconnect']
   */
  sendEndSession(sessionId, reason = 'user_disconnect') {
    return this.send({
      type: 'end_session',
      session_id: sessionId,
      reason,
    });
  }

  _startHeartbeat() {
    this._stopHeartbeat();
    this._heartbeatTimer = setInterval(() => {
      if (this.isConnected) {
        this.send({ type: 'ping' });
      }
    }, HEARTBEAT_INTERVAL_MS);
  }

  _stopHeartbeat() {
    if (this._heartbeatTimer !== null) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
  }

  _clearReconnectTimer() {
    if (this._reconnectTimer !== null) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
  }

  _scheduleReconnect() {
    this._clearReconnectTimer();
    const delay = Math.min(
      INITIAL_RECONNECT_DELAY_MS * Math.pow(2, this._reconnectAttempt),
      MAX_RECONNECT_DELAY_MS,
    );
    this._reconnectAttempt += 1;
    this._setState('connecting');

    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      if (!this._manualClose) {
        this.connect().catch(() => {
          // Next close event will reschedule backoff cleanly
        });
      }
    }, delay);
  }
}

export default SignalingClient;
