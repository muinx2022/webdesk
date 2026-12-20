/**
 * WebRTC peer connection manager for WebDesk Web Viewer.
 * Negotiates receive-only video + ordered 'control' and 'files' DataChannels,
 * buffers remote ICE candidates until remoteDescription is set,
 * and polls WebRTC telemetry every 1000ms.
 */

const DEFAULT_ICE_SERVERS = [{ urls: 'stun:stun.l.google.com:19302' }];
const STATS_POLL_INTERVAL_MS = 1000;
const FILE_BUFFER_LOW_THRESHOLD = 131072; // 128 KB
const FILE_BUFFER_HIGH_WATER = 524288; // 512 KB
const FILE_BUFFER_POLL_MS = 25;
const FILE_BUFFER_WAIT_TIMEOUT_MS = 30000;
const TRANSFER_ID_LEN = 16;
const MAX_SCTP_MESSAGE_BYTES = 65536;
const MAX_FILE_CHUNK_BYTES = MAX_SCTP_MESSAGE_BYTES - TRANSFER_ID_LEN; // 65520 bytes

export class WebRTCClient {
  /**
   * @param {Object} options
   * @param {HTMLVideoElement} options.videoEl
   * @param {import('./signaling.js').SignalingClient} options.signaling
   * @param {string} options.sessionId
   * @param {(stats: { width: number | null, height: number | null, fps: number | null, rtt: number | null, bitrateMbps: number | null, codec: string | null }) => void} [options.onStats]
   * @param {(msg: Record<string, any>) => void} [options.onControlMessage]
   * @param {() => void} [options.onDataChannelOpen]
   * @param {() => void} [options.onDataChannelClose]
   * @param {(msg: Record<string, any>) => void} [options.onFileJsonMessage]
   * @param {(data: ArrayBuffer) => void} [options.onFileBinaryMessage]
   * @param {() => void} [options.onFileChannelOpen]
   * @param {() => void} [options.onFileChannelClose]
   * @param {(state: string) => void} [options.onConnectionStateChange]
   * @param {() => void} [options.onVideoTrack]
   */
  constructor(options) {
    this.videoEl = options.videoEl;
    this.signaling = options.signaling;
    this.sessionId = options.sessionId;

    this.onStats = options.onStats || null;
    this.onControlMessage = options.onControlMessage || null;
    this.onDataChannelOpen = options.onDataChannelOpen || null;
    this.onDataChannelClose = options.onDataChannelClose || null;
    this.onFileJsonMessage = options.onFileJsonMessage || null;
    this.onFileBinaryMessage = options.onFileBinaryMessage || null;
    this.onFileChannelOpen = options.onFileChannelOpen || null;
    this.onFileChannelClose = options.onFileChannelClose || null;
    this.onConnectionStateChange = options.onConnectionStateChange || null;
    this.onVideoTrack = options.onVideoTrack || null;

    /** @type {RTCPeerConnection | null} */
    this.pc = null;
    /** @type {RTCDataChannel | null} */
    this.dc = null;
    /** @type {RTCDataChannel | null} */
    this.fileDc = null;
    /** @type {Set<(ready: boolean) => void>} */
    this._fileBufferWaiters = new Set();
    this._fileMsgChain = Promise.resolve();
    this._pendingBlobCount = 0;
    /** @type {Array<any>} */
    this._pendingRemoteCandidates = [];
    this._remoteDescriptionSet = false;
    this._statsTimer = null;
    this._closed = false;

    // Fallback FPS calculation if browser omits inbound-rtp.framesPerSecond
    this._prevFramesDecoded = null;
    this._prevStatsTimestamp = null;
    this._prevBytesReceived = null;
    this._prevBytesTimestamp = null;
  }

  /**
   * Fetch ICE servers from backend `/api/ice-config`.
   * Falls back to public STUN if endpoint fails.
   * @returns {Promise<RTCIceServer[]>}
   */
  async fetchIceConfig() {
    try {
      const response = await fetch('/api/ice-config', {
        method: 'GET',
        cache: 'no-store',
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      const data = await response.json();
      if (data && Array.isArray(data.iceServers) && data.iceServers.length > 0) {
        return data.iceServers;
      }
    } catch (err) {
      console.warn('[WebRTCClient] Failed to fetch /api/ice-config, using fallback STUN:', err);
    }
    return DEFAULT_ICE_SERVERS;
  }

  /**
   * Initialize PeerConnection, create offer, and send `sdp_offer` via signaling.
   */
  async start() {
    if (this._closed) return;

    const iceServers = await this.fetchIceConfig();
    if (this._closed) return;

    const pc = new RTCPeerConnection({ iceServers });
    this.pc = pc;

    // Receive-only video transceiver (prefer H.264 for crisp desktop text & HW decode)
    const transceiver = pc.addTransceiver('video', { direction: 'recvonly' });
    if (
      typeof RTCRtpReceiver !== 'undefined' &&
      typeof RTCRtpReceiver.getCapabilities === 'function' &&
      typeof transceiver.setCodecPreferences === 'function'
    ) {
      const caps = RTCRtpReceiver.getCapabilities('video');
      if (caps && Array.isArray(caps.codecs) && caps.codecs.length > 0) {
        const preferredH264 = [];
        const otherH264 = [];
        const otherCodecs = [];
        for (const codec of caps.codecs) {
          const mime = typeof codec.mimeType === 'string' ? codec.mimeType.toLowerCase() : '';
          if (mime === 'video/h264') {
            const fmtp =
              typeof codec.sdpFmtpLine === 'string' ? codec.sdpFmtpLine.toLowerCase() : '';
            if (
              fmtp.includes('packetization-mode=1') &&
              (fmtp.includes('42e0') || fmtp.includes('4200'))
            ) {
              preferredH264.push(codec);
            } else {
              otherH264.push(codec);
            }
          } else {
            otherCodecs.push(codec);
          }
        }
        if (preferredH264.length + otherH264.length > 0) {
          try {
            transceiver.setCodecPreferences([...preferredH264, ...otherH264, ...otherCodecs]);
          } catch (err) {
            console.warn('[WebRTCClient] Failed to set H.264 codec preference:', err);
          }
        }
      }
    }

    // Ordered DataChannel for remote input & session control
    const dc = pc.createDataChannel('control', { ordered: true });
    this.dc = dc;
    this._setupDataChannel(dc);

    // Ordered DataChannel for two-way file browsing & chunked transfer
    const fileDc = pc.createDataChannel('files', { ordered: true });
    fileDc.binaryType = 'arraybuffer';
    fileDc.bufferedAmountLowThreshold = FILE_BUFFER_LOW_THRESHOLD;
    this.fileDc = fileDc;
    this._setupFileDataChannel(fileDc);

    pc.ontrack = (event) => {
      if (this._closed || this.pc !== pc) return;
      const stream =
        event.streams && event.streams[0]
          ? event.streams[0]
          : new MediaStream([event.track]);

      if (this.videoEl) {
        if (this.videoEl.srcObject !== stream) {
          this.videoEl.srcObject = stream;
        }
        this.videoEl.play().catch((err) => {
          console.warn('[WebRTCClient] video.play() warning:', err);
        });
      }

      if (typeof this.onVideoTrack === 'function') {
        this.onVideoTrack();
      }
    };

    pc.onicecandidate = (event) => {
      if (this._closed || this.pc !== pc) return;
      if (event.candidate) {
        this.signaling.sendIceCandidate(this.sessionId, {
          candidate: event.candidate.candidate,
          sdpMid: event.candidate.sdpMid,
          sdpMLineIndex: event.candidate.sdpMLineIndex,
        });
      } else {
        this.signaling.sendIceCandidate(this.sessionId, null);
      }
    };

    pc.onconnectionstatechange = () => {
      if (this._closed || this.pc !== pc) return;
      if (typeof this.onConnectionStateChange === 'function') {
        this.onConnectionStateChange(pc.connectionState);
      }
    };

    pc.oniceconnectionstatechange = () => {
      if (this._closed || this.pc !== pc) return;
      if (pc.iceConnectionState === 'failed' && typeof this.onConnectionStateChange === 'function') {
        // Surface failed ICE state even on browsers slow to flip connectionState
        this.onConnectionStateChange('failed');
      }
    };

    const offer = await pc.createOffer();
    if (this._closed || this.pc !== pc) return;

    await pc.setLocalDescription(offer);
    if (this._closed || this.pc !== pc) return;

    const localSdp = pc.localDescription ? pc.localDescription.sdp : offer.sdp;
    const localType = pc.localDescription ? pc.localDescription.type : offer.type;
    this.signaling.sendSdpOffer(this.sessionId, localSdp, localType);

    this._startStatsPoller();
  }

  _setupDataChannel(dc) {
    dc.onopen = () => {
      if (this._closed || this.dc !== dc) return;
      if (typeof this.onDataChannelOpen === 'function') {
        this.onDataChannelOpen();
      }
    };

    dc.onclose = () => {
      if (this._closed || this.dc !== dc) return;
      if (typeof this.onDataChannelClose === 'function') {
        this.onDataChannelClose();
      }
    };

    dc.onerror = (event) => {
      if (this._closed || this.dc !== dc) return;
      console.warn('[WebRTCClient] DataChannel error:', event);
    };

    dc.onmessage = (event) => {
      if (this._closed || this.dc !== dc) return;
      if (typeof event.data !== 'string') return;
      let parsed;
      try {
        parsed = JSON.parse(event.data);
      } catch {
        return;
      }
      if (parsed && typeof parsed === 'object' && typeof this.onControlMessage === 'function') {
        this.onControlMessage(parsed);
      }
    };
  }

  _setupFileDataChannel(fileDc) {
    fileDc.onopen = () => {
      if (this._closed || this.fileDc !== fileDc) return;
      if (typeof this.onFileChannelOpen === 'function') {
        this.onFileChannelOpen();
      }
    };

    fileDc.onclose = () => {
      if (this.fileDc !== fileDc) return;
      this._resolveFileBufferWaiters(false);
      if (!this._closed && typeof this.onFileChannelClose === 'function') {
        this.onFileChannelClose();
      }
    };

    fileDc.onerror = (event) => {
      if (this.fileDc !== fileDc) return;
      if (fileDc.readyState !== 'open') {
        this._resolveFileBufferWaiters(false);
      }
      if (!this._closed) {
        console.warn('[WebRTCClient] File DataChannel error:', event);
      }
    };

    const dispatchJson = (rawText) => {
      if (this._closed || this.fileDc !== fileDc) return;
      let parsed;
      try {
        parsed = JSON.parse(rawText);
      } catch {
        return;
      }
      if (parsed && typeof parsed === 'object' && typeof this.onFileJsonMessage === 'function') {
        this.onFileJsonMessage(parsed);
      }
    };

    const dispatchBinary = (arrayBuffer) => {
      if (this._closed || this.fileDc !== fileDc) return;
      if (typeof this.onFileBinaryMessage === 'function') {
        this.onFileBinaryMessage(arrayBuffer);
      }
    };

    fileDc.onmessage = (event) => {
      if (this._closed || this.fileDc !== fileDc) return;
      const data = event.data;

      if (typeof data === 'string') {
        if (this._pendingBlobCount > 0) {
          this._fileMsgChain = this._fileMsgChain.then(() => dispatchJson(data));
        } else {
          dispatchJson(data);
        }
        return;
      }

      if (data instanceof ArrayBuffer) {
        if (this._pendingBlobCount > 0) {
          this._fileMsgChain = this._fileMsgChain.then(() => dispatchBinary(data));
        } else {
          dispatchBinary(data);
        }
        return;
      }

      if (ArrayBuffer.isView(data)) {
        const sliced = data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength);
        if (this._pendingBlobCount > 0) {
          this._fileMsgChain = this._fileMsgChain.then(() => dispatchBinary(sliced));
        } else {
          dispatchBinary(sliced);
        }
        return;
      }

      if (typeof Blob !== 'undefined' && data instanceof Blob) {
        this._pendingBlobCount += 1;
        this._fileMsgChain = this._fileMsgChain
          .then(() => data.arrayBuffer())
          .then((buf) => {
            dispatchBinary(buf);
          })
          .catch(() => {})
          .finally(() => {
            this._pendingBlobCount = Math.max(0, this._pendingBlobCount - 1);
          });
      }
    };
  }

  _resolveFileBufferWaiters(ready) {
    if (this._fileBufferWaiters.size === 0) return;
    const waiters = Array.from(this._fileBufferWaiters);
    this._fileBufferWaiters.clear();
    for (const settle of waiters) {
      settle(ready);
    }
  }

  /**
   * Apply incoming `sdp_answer` from host and flush any buffered ICE candidates.
   * @param {{ sdp: string, sdp_type?: string }} msg
   */
  async handleSdpAnswer(msg) {
    if (this._closed || !this.pc || !msg || !msg.sdp) return;

    const desc = new RTCSessionDescription({
      type: msg.sdp_type || 'answer',
      sdp: msg.sdp,
    });

    await this.pc.setRemoteDescription(desc);
    if (this._closed || !this.pc) return;

    this._remoteDescriptionSet = true;
    await this._flushRemoteCandidates();
  }

  /**
   * Handle incoming `ice_candidate` from host, buffering if remoteDescription is not yet set.
   * @param {any} candidatePayload
   */
  async handleIceCandidate(candidatePayload) {
    if (this._closed || !this.pc) return;

    if (!this._remoteDescriptionSet || !this.pc.remoteDescription) {
      this._pendingRemoteCandidates.push(candidatePayload);
      return;
    }

    await this._addCandidateSafe(candidatePayload);
  }

  async _flushRemoteCandidates() {
    while (this._pendingRemoteCandidates.length > 0 && !this._closed && this.pc) {
      const next = this._pendingRemoteCandidates.shift();
      await this._addCandidateSafe(next);
    }
  }

  async _addCandidateSafe(candidatePayload) {
    if (this._closed || !this.pc) return;
    try {
      if (candidatePayload === null || candidatePayload === undefined) {
        await this.pc.addIceCandidate(null);
        return;
      }

      if (typeof candidatePayload === 'string') {
        if (!candidatePayload) {
          await this.pc.addIceCandidate(null);
          return;
        }
        await this.pc.addIceCandidate(
          new RTCIceCandidate({
            candidate: candidatePayload,
            sdpMid: '0',
            sdpMLineIndex: 0,
          }),
        );
        return;
      }

      if (typeof candidatePayload === 'object') {
        if (candidatePayload.candidate === '') {
          await this.pc.addIceCandidate(null);
          return;
        }
        await this.pc.addIceCandidate(new RTCIceCandidate(candidatePayload));
      }
    } catch (err) {
      console.warn('[WebRTCClient] Failed to add ICE candidate:', err);
    }
  }

  /**
   * Send a control payload over the DataChannel if open.
   * @param {Record<string, any>} obj
   * @returns {boolean}
   */
  sendControl(obj) {
    if (this._closed || !this.dc || this.dc.readyState !== 'open') {
      return false;
    }
    try {
      this.dc.send(JSON.stringify(obj));
      return true;
    } catch (err) {
      console.warn('[WebRTCClient] Failed to send DataChannel message:', err);
      return false;
    }
  }

  /**
   * Check whether the 'files' DataChannel is currently open and usable.
   * @returns {boolean}
   */
  isFileChannelOpen() {
    return Boolean(!this._closed && this.fileDc && this.fileDc.readyState === 'open');
  }

  /**
   * Send a JSON message over the 'files' DataChannel.
   * @param {Record<string, any>} obj
   * @returns {boolean}
   */
  sendFileJson(obj) {
    if (!this.isFileChannelOpen()) {
      return false;
    }
    try {
      this.fileDc.send(JSON.stringify(obj));
      return true;
    } catch (err) {
      console.warn('[WebRTCClient] Failed to send file JSON message:', err);
      return false;
    }
  }

  /**
   * Send a binary file chunk frame `[16-byte ASCII transferId][chunkUint8]` over 'files'.
   * @param {string} transferId
   * @param {Uint8Array | ArrayBuffer} chunkUint8
   * @returns {boolean}
   */
  sendFileChunk(transferId, chunkUint8) {
    if (!this.isFileChannelOpen()) {
      return false;
    }
    if (typeof transferId !== 'string' || !/^[0-9a-f]{16}$/.test(transferId)) {
      console.warn('[WebRTCClient] Invalid transfer_id for sendFileChunk:', transferId);
      return false;
    }
    const payload =
      chunkUint8 instanceof Uint8Array
        ? chunkUint8
        : chunkUint8 instanceof ArrayBuffer
          ? new Uint8Array(chunkUint8)
          : ArrayBuffer.isView(chunkUint8)
            ? new Uint8Array(chunkUint8.buffer, chunkUint8.byteOffset, chunkUint8.byteLength)
            : null;
    if (!payload) {
      return false;
    }
    if (payload.byteLength > MAX_FILE_CHUNK_BYTES) {
      console.warn(
        `[WebRTCClient] Chunk size ${payload.byteLength} exceeds max SCTP payload ${MAX_FILE_CHUNK_BYTES} bytes`,
      );
      return false;
    }

    const packet = new Uint8Array(TRANSFER_ID_LEN + payload.byteLength);
    for (let i = 0; i < TRANSFER_ID_LEN; i += 1) {
      packet[i] = transferId.charCodeAt(i);
    }
    packet.set(payload, TRANSFER_ID_LEN);

    try {
      this.fileDc.send(packet);
      return true;
    } catch (err) {
      console.warn('[WebRTCClient] Failed to send file chunk:', err);
      return false;
    }
  }

  /**
   * Immediately wake and resolve all pending `waitForFileBufferLow()` waiters with `false`.
   */
  wakeFileBufferWaiters() {
    this._resolveFileBufferWaiters(false);
  }

  /**
   * Wait until the 'files' DataChannel bufferedAmount drops to or below `highWater`.
   * Never hangs: resolves `false` immediately if the channel closes, `close()` /
   * `wakeFileBufferWaiters()` is called, `shouldAbort()` returns `true`, or `timeoutMs` elapses.
   * @param {number} [highWater=524288]
   * @param {number} [timeoutMs=30000]
   * @param {(() => boolean) | null} [shouldAbort=null]
   * @returns {Promise<boolean>}
   */
  waitForFileBufferLow(
    highWater = FILE_BUFFER_HIGH_WATER,
    timeoutMs = FILE_BUFFER_WAIT_TIMEOUT_MS,
    shouldAbort = null,
  ) {
    if (!this.isFileChannelOpen()) {
      return Promise.resolve(false);
    }
    if (typeof shouldAbort === 'function' && shouldAbort()) {
      return Promise.resolve(false);
    }
    const fileDc = this.fileDc;
    if (fileDc.bufferedAmount <= highWater) {
      return Promise.resolve(true);
    }

    return new Promise((resolve) => {
      const startedAt = Date.now();
      let settled = false;
      let timerId = null;

      const cleanup = () => {
        if (timerId !== null) {
          clearTimeout(timerId);
          timerId = null;
        }
        try {
          fileDc.removeEventListener('bufferedamountlow', check);
        } catch {
          // Ignore teardown errors
        }
        this._fileBufferWaiters.delete(settle);
      };

      const settle = (ready) => {
        if (settled) return;
        settled = true;
        cleanup();
        resolve(ready);
      };

      const check = () => {
        if (settled) return;
        if (!this.isFileChannelOpen() || this.fileDc !== fileDc) {
          settle(false);
          return;
        }
        if (typeof shouldAbort === 'function' && shouldAbort()) {
          settle(false);
          return;
        }
        if (fileDc.bufferedAmount <= highWater) {
          settle(true);
          return;
        }
        const elapsed = Date.now() - startedAt;
        if (timeoutMs > 0 && elapsed >= timeoutMs) {
          settle(false);
          return;
        }
        if (timerId !== null) {
          clearTimeout(timerId);
        }
        const nextDelay =
          timeoutMs > 0
            ? Math.min(FILE_BUFFER_POLL_MS, Math.max(1, timeoutMs - elapsed))
            : FILE_BUFFER_POLL_MS;
        timerId = setTimeout(check, nextDelay);
      };

      this._fileBufferWaiters.add(settle);
      try {
        fileDc.addEventListener('bufferedamountlow', check);
      } catch {
        // Fallback polling timer still protects progress
      }
      const initialDelay =
        timeoutMs > 0 ? Math.min(FILE_BUFFER_POLL_MS, Math.max(1, timeoutMs)) : FILE_BUFFER_POLL_MS;
      timerId = setTimeout(check, initialDelay);
    });
  }

  _startStatsPoller() {
    this._stopStatsPoller();
    this._statsTimer = setInterval(() => {
      this._pollStats();
    }, STATS_POLL_INTERVAL_MS);
  }

  _stopStatsPoller() {
    if (this._statsTimer !== null) {
      clearInterval(this._statsTimer);
      this._statsTimer = null;
    }
  }

  async _pollStats() {
    if (this._closed || !this.pc) return;
    try {
      const stats = await this.pc.getStats();
      if (this._closed || !this.pc) return;

      let width = null;
      let height = null;
      let fps = null;
      let rtt = null;
      let bitrateMbps = null;
      let codec = null;

      let selectedPairId = null;
      let inboundRtp = null;
      /** @type {any[]} */
      const candidatePairs = [];

      for (const report of stats.values()) {
        if (report.type === 'transport' && report.selectedCandidatePairId) {
          selectedPairId = report.selectedCandidatePairId;
        } else if (
          report.type === 'inbound-rtp' &&
          (report.kind === 'video' || report.mediaType === 'video')
        ) {
          inboundRtp = report;
        } else if (report.type === 'candidate-pair') {
          candidatePairs.push(report);
        }
      }

      if (inboundRtp) {
        if (typeof inboundRtp.frameWidth === 'number' && inboundRtp.frameWidth > 0) {
          width = inboundRtp.frameWidth;
        }
        if (typeof inboundRtp.frameHeight === 'number' && inboundRtp.frameHeight > 0) {
          height = inboundRtp.frameHeight;
        }
        if (typeof inboundRtp.framesPerSecond === 'number') {
          fps = Math.round(inboundRtp.framesPerSecond);
        } else if (typeof inboundRtp.framesDecoded === 'number') {
          const now = inboundRtp.timestamp || performance.now();
          if (this._prevFramesDecoded !== null && this._prevStatsTimestamp !== null) {
            const dt = (now - this._prevStatsTimestamp) / 1000;
            const df = inboundRtp.framesDecoded - this._prevFramesDecoded;
            if (dt > 0.1 && df >= 0) {
              fps = Math.round(df / dt);
            }
          }
          this._prevFramesDecoded = inboundRtp.framesDecoded;
          this._prevStatsTimestamp = now;
        }
        if (typeof inboundRtp.bytesReceived === 'number') {
          const now = inboundRtp.timestamp || performance.now();
          if (this._prevBytesReceived !== null && this._prevBytesTimestamp !== null) {
            const dt = (now - this._prevBytesTimestamp) / 1000;
            const db = inboundRtp.bytesReceived - this._prevBytesReceived;
            if (dt > 0.1 && db >= 0) {
              bitrateMbps = Number(((db * 8) / (dt * 1_000_000)).toFixed(1));
            }
          }
          this._prevBytesReceived = inboundRtp.bytesReceived;
          this._prevBytesTimestamp = now;
        }
        if (inboundRtp.codecId && typeof stats.get === 'function') {
          const codecReport = stats.get(inboundRtp.codecId);
          if (codecReport && typeof codecReport.mimeType === 'string') {
            const parts = codecReport.mimeType.split('/');
            codec = (parts[1] || parts[0]).toUpperCase();
          }
        }
      }

      // Fallback to rendered HTMLVideoElement intrinsic resolution if needed
      if ((width === null || height === null) && this.videoEl) {
        if (this.videoEl.videoWidth > 0 && this.videoEl.videoHeight > 0) {
          width = width ?? this.videoEl.videoWidth;
          height = height ?? this.videoEl.videoHeight;
        }
      }

      // Pick best active candidate pair for RTT
      let activePair = null;
      if (selectedPairId) {
        activePair = candidatePairs.find((p) => p.id === selectedPairId) || null;
      }
      if (!activePair) {
        activePair =
          candidatePairs.find(
            (p) => p.state === 'succeeded' && (p.nominated || p.selected),
          ) ||
          candidatePairs.find((p) => p.state === 'succeeded') ||
          candidatePairs.find((p) => p.nominated) ||
          null;
      }

      if (activePair && typeof activePair.currentRoundTripTime === 'number') {
        rtt = Math.round(activePair.currentRoundTripTime * 1000);
      }

      if (typeof this.onStats === 'function') {
        this.onStats({ width, height, fps, rtt, bitrateMbps, codec });
      }
    } catch {
      // Ignore transient getStats errors during teardown
    }
  }

  /**
   * Cleanly close DataChannel, PeerConnection, stats poller, and video stream.
   */
  close() {
    if (this._closed) return;
    this._closed = true;

    this._stopStatsPoller();
    this._pendingRemoteCandidates = [];
    this._remoteDescriptionSet = false;
    this._prevFramesDecoded = null;
    this._prevStatsTimestamp = null;
    this._prevBytesReceived = null;
    this._prevBytesTimestamp = null;

    this._resolveFileBufferWaiters(false);
    this._pendingBlobCount = 0;
    this._fileMsgChain = Promise.resolve();

    if (this.fileDc) {
      this.fileDc.onopen = null;
      this.fileDc.onclose = null;
      this.fileDc.onerror = null;
      this.fileDc.onmessage = null;
      try {
        if (this.fileDc.readyState === 'open' || this.fileDc.readyState === 'connecting') {
          this.fileDc.close();
        }
      } catch {
        // Ignore close errors
      }
      this.fileDc = null;
    }

    if (this.dc) {
      this.dc.onopen = null;
      this.dc.onclose = null;
      this.dc.onerror = null;
      this.dc.onmessage = null;
      try {
        if (this.dc.readyState === 'open' || this.dc.readyState === 'connecting') {
          this.dc.close();
        }
      } catch {
        // Ignore close errors
      }
      this.dc = null;
    }

    if (this.pc) {
      this.pc.ontrack = null;
      this.pc.onicecandidate = null;
      this.pc.onconnectionstatechange = null;
      this.pc.oniceconnectionstatechange = null;
      try {
        this.pc.close();
      } catch {
        // Ignore close errors
      }
      this.pc = null;
    }

    if (this.videoEl) {
      try {
        this.videoEl.pause();
      } catch {
        // Ignore pause errors
      }
      this.videoEl.srcObject = null;
    }
  }
}

export default WebRTCClient;
