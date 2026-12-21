/**
 * WebDesk Web Viewer main application controller.
 * Wires Lobby UI, Recent Desks (localStorage), WebSocket Signaling,
 * WebRTC PeerConnection, Pixel-Accurate InputCapture, and Floating Session Toolbar.
 */

import { SignalingClient } from './signaling.js?v=11';
import { WebRTCClient } from './webrtc.js?v=11';
import { InputCapture } from './input-capture.js?v=11';

const STORAGE_VIEWER_NAME = 'webdesk_viewer_name';
const STORAGE_RECENT_DESKS = 'webdesk_recent_desks';
const MAX_RECENT_DESKS = 10;
const MIN_ZOOM = 1;
const MAX_ZOOM = 5;
const ZOOM_STEP = 1.35;
const FILE_CHUNK_SIZE = 49152; // 48 KB (16B header + 48KB = 49168 <= 65536 SCTP max)
const FILE_BUFFER_HIGH_WATER = 524288; // 512 KB
const DEFAULT_MAX_FILE_BYTES = 536870912; // 512 MB
const MAX_BROWSER_DOWNLOAD_BYTES_MOBILE = 128 * 1024 * 1024; // 128 MB
const MAX_BROWSER_DOWNLOAD_BYTES_DESKTOP = 256 * 1024 * 1024; // 256 MB
const TRANSFER_TIMEOUT_MS = 30000;
const PROGRESS_UPDATE_INTERVAL_MS = 70;

const ERROR_MESSAGES = {
  host_not_found: 'Host không trực tuyến — Kiểm tra lại Desk ID hoặc đảm bảo Host Agent đang chạy.',
  host_busy: 'Host đang bận — Máy này đang trong một phiên điều khiển khác.',
  timeout: 'Hết thời gian chờ — Host không phản hồi yêu cầu kết nối.',
  invalid_id: 'ID Desk không hợp lệ — Vui lòng nhập đúng 9 chữ số.',
  rate_limited: 'Thử kết nối thất bại quá nhiều lần — Vui lòng chờ giây lát rồi thử lại.',
  viewer_busy: 'Phiên kết nối trước chưa đóng hoàn toàn, vui lòng thử lại.',
  session_not_found: 'Phiên kết nối không tồn tại hoặc đã hết hạn.',
  session_not_active: 'Phiên kết nối chưa được Host chấp nhận.',
  unauthorized: 'Không có quyền thực hiện thao tác trên phiên này.',
};

const ACTION_LABELS = {
  win: 'Windows Key',
  alt_tab: 'Alt + Tab',
  task_manager: 'Task Manager',
  show_desktop: 'Show Desktop',
};

// ---- Pure formatting & storage helpers ----

function stripNonDigits(raw) {
  return String(raw || '').replace(/\D/g, '').slice(0, 9);
}

function formatDeskId(digits) {
  const clean = stripNonDigits(digits);
  return clean.replace(/(\d{3})(?=\d)/g, '$1 ');
}

function formatRelativeTime(timestamp) {
  if (!timestamp || typeof timestamp !== 'number') return 'Saved desk';
  const diffSec = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (diffSec < 60) return 'Just now';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
  return new Date(timestamp).toLocaleDateString();
}

function loadViewerName() {
  try {
    const saved = localStorage.getItem(STORAGE_VIEWER_NAME);
    return saved && saved.trim() ? saved.trim() : 'Web Viewer';
  } catch {
    return 'Web Viewer';
  }
}

function saveViewerName(name) {
  try {
    localStorage.setItem(STORAGE_VIEWER_NAME, name);
  } catch {
    // Ignore storage quota / privacy mode errors
  }
}

const DEFAULT_DESK_ID_HINT = '9 digits, automatically formatted as XXX XXX XXX';
const DEFAULT_DOCUMENT_TITLE = 'WebDesk — Browser Remote Desktop';
const HOSTS_POLL_INTERVAL_MS = 15000;

function sanitizeAlias(raw) {
  return String(raw || '').replace(/[\x00-\x1f\x7f]+/g, ' ').trim().slice(0, 64);
}

function normalizeAuthToken(raw) {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  return /^[0-9a-f]{64}$/i.test(trimmed) ? trimmed.toLowerCase() : null;
}

function loadRecentDesks() {
  try {
    const raw = localStorage.getItem(STORAGE_RECENT_DESKS);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter((item) => item && typeof item.id === 'string' && /^\d{9}$/.test(item.id))
      .map((item) => {
        const entry = {
          id: item.id,
          lastUsed: typeof item.lastUsed === 'number' ? item.lastUsed : 0,
        };
        const token = normalizeAuthToken(item.authToken);
        if (token) {
          entry.authToken = token;
        }
        const alias = sanitizeAlias(item.alias);
        if (alias) {
          entry.alias = alias;
        }
        const hostName = sanitizeAlias(item.hostName);
        if (hostName) {
          entry.hostName = hostName;
        }
        return entry;
      })
      .sort((a, b) => (b.lastUsed || 0) - (a.lastUsed || 0))
      .slice(0, MAX_RECENT_DESKS);
  } catch {
    return [];
  }
}

function saveRecentDesks(list) {
  try {
    localStorage.setItem(STORAGE_RECENT_DESKS, JSON.stringify(list));
  } catch {
    // Ignore storage errors
  }
}

function generateTransferId() {
  const bytes = new Uint8Array(8);
  crypto.getRandomValues(bytes);
  let hex = '';
  for (let i = 0; i < bytes.length; i += 1) {
    hex += bytes[i].toString(16).padStart(2, '0');
  }
  return hex;
}

function formatBytes(bytes) {
  const value = Math.max(0, Number(bytes) || 0);
  if (value < 1024) return `${Math.round(value)} B`;
  if (value < 1024 * 1024) {
    const kb = value / 1024;
    return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`;
  }
  if (value < 1024 * 1024 * 1024) {
    const mb = value / (1024 * 1024);
    return `${mb < 10 ? mb.toFixed(2) : mb.toFixed(1)} MB`;
  }
  return `${(value / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function formatShortDate(mtimeSec) {
  if (typeof mtimeSec !== 'number' || !Number.isFinite(mtimeSec) || mtimeSec <= 0) {
    return '';
  }
  const d = new Date(mtimeSec * 1000);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${d.getFullYear()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function normalizePathForCompare(pathStr) {
  return String(pathStr || '').replace(/[\\/]+$/, '').toLowerCase();
}

// ---- Main Controller ----

class WebDeskApp {
  constructor() {
    this._cacheElements();

    this.signaling = new SignalingClient({ autoReconnect: true });
    /** @type {WebRTCClient | null} */
    this.webrtc = null;
    /** @type {InputCapture | null} */
    this.inputCapture = null;

    this.phase = 'lobby'; // 'lobby' | 'requesting' | 'waiting_consent' | 'connecting_webrtc' | 'connected'
    this.sessionId = null;
    this.targetDeskId = null;

    this.controlEnabled = true;
    this.viewMode = 'fit'; // 'fit' | 'native'
    this.zoomScale = 1;
    this.panX = 0;
    this.panY = 0;
    this.panelPinned = false;
    this.recentDesks = loadRecentDesks();
    this._usedSavedTokenForAttempt = false;
    this._typedPasswordForAttempt = false;
    this._shouldRememberAuth = true;
    this._hostOnlineMap = new Map();
    this._editingAliasDeskId = null;
    this._pendingHostName = '';
    this._activeHostDisplayName = '';
    this._hostsPollTimer = null;

    this._stickerRatio = { x: 0.96, y: 0.04 };
    this._stickerDrag = null;
    this._viewportRafId = null;
    this._lastStageViewport = { left: null, top: null, width: null, height: null };
    this._orientationTimer = null;
    this._dprMediaQuery = null;
    this._onDprChange = null;

    this._telemetry = {
      width: null,
      height: null,
      fps: null,
      rtt: null,
      bitrateMbps: null,
      codec: null,
    };
    this._toastTimer = null;
    this._pendingQualityPreset = null;
    this._pendingMonitor = null;
    this._monitors = [];
    this._monitorsKey = '';
    this._currentMonitor = 1;

    // Two-way File Manager state
    this._fileTransferEnabled = true;
    this._fmDefaultDir = '';
    this._fmCurrentPath = '';
    this._fmRequestedPath = '';
    this._fmParentPath = null;
    this._fmRoots = [];
    this._fmEntries = [];
    this._fmTruncated = false;
    this._fmLoading = false;
    this._fmError = null;
    this._maxFileBytes = DEFAULT_MAX_FILE_BYTES;
    /** @type {Array<{ file: File, targetDir: string }>} */
    this._uploadQueue = [];
    this._activeUpload = null;
    this._activeDownload = null;
    this._fmDragDepth = 0;
    this._lastProgressRenderAt = 0;

    this._bindUIEvents();
    this._bindSignalingEvents();
    this._initInitialState();
  }

  _cacheElements() {
    // Lobby
    this.lobbyView = document.getElementById('lobby-view');
    this.serverStatusPill = document.getElementById('server-status-pill');
    this.serverStatusText = document.getElementById('server-status-text');
    this.connectForm = document.getElementById('connect-form');
    this.deskIdInput = document.getElementById('desk-id-input');
    this.deskIdHint = document.getElementById('desk-id-hint');
    this.clearDeskIdBtn = document.getElementById('clear-desk-id-btn');
    this.viewerNameInput = document.getElementById('viewer-name-input');
    this.passwordToggleBtn = document.getElementById('password-toggle-btn');
    this.savedTokenBadge = document.getElementById('saved-token-badge');
    this.forgetTokenBtn = document.getElementById('forget-token-btn');
    this.passwordCollapse = document.getElementById('password-collapse');
    this.passwordInput = document.getElementById('password-input');
    this.rememberPasswordCheckbox = document.getElementById('remember-password-checkbox');
    this.passwordSetDot = document.getElementById('password-set-dot');
    this.passwordVisibilityBtn = document.getElementById('password-visibility-btn');
    this.connectBtn = document.getElementById('connect-btn');
    this.lobbyAlert = document.getElementById('lobby-alert');
    this.lobbyAlertText = document.getElementById('lobby-alert-text');
    this.lobbyAlertClose = document.getElementById('lobby-alert-close');

    // Recent Desks
    this.recentDesksList = document.getElementById('recent-desks-list');
    this.recentEmpty = document.getElementById('recent-empty');
    this.recentCountBadge = document.getElementById('recent-count-badge');
    this.clearRecentBtn = document.getElementById('clear-recent-btn');

    // Waiting modal
    this.waitingOverlay = document.getElementById('waiting-overlay');
    this.waitingTitle = document.getElementById('waiting-title');
    this.waitingSubtitle = document.getElementById('waiting-subtitle');
    this.cancelConnectBtn = document.getElementById('cancel-connect-btn');

    // Session view, draggable sticker & popover panel
    this.sessionView = document.getElementById('session-view');
    this.deskSticker = document.getElementById('desk-sticker');
    this.stickerDot = document.getElementById('sticker-dot');
    this.sessionPanel = document.getElementById('session-panel');
    this.toolbarPinBtn = document.getElementById('toolbar-pin-btn');
    this.panelCloseBtn = document.getElementById('panel-close-btn');
    this.panelIdentityEl = document.getElementById('panel-identity');
    this.sessionHostAliasEl = document.getElementById('session-host-alias');
    this.sessionDeskIdEl = document.getElementById('session-desk-id');
    this.telemetryPill = document.getElementById('telemetry-pill');
    this.telemetryTextEl = document.getElementById('telemetry-text');
    this.controlToggleBtn = document.getElementById('control-toggle-btn');
    this.controlToggleLabel = document.getElementById('control-toggle-label');
    this.qualitySelect = document.getElementById('quality-select');
    this.monitorSelectWrap = document.getElementById('monitor-select-wrap');
    this.monitorSelect = document.getElementById('monitor-select');
    this.textInputToggleBtn = document.getElementById('text-input-toggle-btn');
    this.filesToggleBtn = document.getElementById('files-toggle-btn');
    this.specialKeysWrapper = document.getElementById('special-keys-wrapper');
    this.specialKeysBtn = document.getElementById('special-keys-btn');
    this.specialKeysMenu = document.getElementById('special-keys-menu');
    this.viewModeBtn = document.getElementById('view-mode-btn');
    this.viewModeLabel = document.getElementById('view-mode-label');
    this.fullscreenBtn = document.getElementById('fullscreen-btn');
    this.fsEnterIcon = document.getElementById('fs-enter-icon');
    this.fsExitIcon = document.getElementById('fs-exit-icon');
    this.zoomOutBtn = document.getElementById('zoom-out-btn');
    this.zoomResetBtn = document.getElementById('zoom-reset-btn');
    this.zoomInBtn = document.getElementById('zoom-in-btn');
    this.zoomIndicatorBtn = document.getElementById('zoom-indicator-btn');
    this.disconnectBtn = document.getElementById('disconnect-btn');

    // Video stage & overlays
    this.videoStage = document.getElementById('video-stage');
    this.remoteVideo = document.getElementById('remote-video');
    this.streamLoadingOverlay = document.getElementById('stream-loading-overlay');
    this.streamLoadingText = document.getElementById('stream-loading-text');
    this.textInputBar = document.getElementById('text-input-bar');
    this.remoteTextInput = document.getElementById('remote-text-input');
    this.remoteTextPasteBtn = document.getElementById('remote-text-paste-btn');
    this.remoteTextSendBtn = document.getElementById('remote-text-send-btn');
    this.remoteTextSendEnterBtn = document.getElementById('remote-text-send-enter-btn');
    this.remoteTextCloseBtn = document.getElementById('remote-text-close-btn');
    this.fileManagerModal = document.getElementById('file-manager-modal');
    this.fmRefreshBtn = document.getElementById('fm-refresh-btn');
    this.fmUploadBtn = document.getElementById('fm-upload-btn');
    this.fileUploadInput = document.getElementById('file-upload-input');
    this.fmCloseBtn = document.getElementById('fm-close-btn');
    this.fmRootsBar = document.getElementById('fm-roots-bar');
    this.fmPathBar = document.getElementById('fm-path-bar');
    this.fmUpBtn = document.getElementById('fm-up-btn');
    this.fmCurrentPathEl = document.getElementById('fm-current-path');
    this.fmTransferBar = document.getElementById('fm-transfer-bar');
    this.fmTransferName = document.getElementById('fm-transfer-name');
    this.fmTransferQueue = document.getElementById('fm-transfer-queue');
    this.fmTransferCancelBtn = document.getElementById('fm-transfer-cancel-btn');
    this.fmProgressTrack = document.getElementById('fm-progress-track');
    this.fmProgressFill = document.getElementById('fm-progress-fill');
    this.fmTransferDetail = document.getElementById('fm-transfer-detail');
    this.fmTransferPct = document.getElementById('fm-transfer-pct');
    this.fmList = document.getElementById('fm-list');
    this.fmDropOverlay = document.getElementById('fm-drop-overlay');
    this.sessionToast = document.getElementById('session-toast');
  }

  _initInitialState() {
    this.viewerNameInput.value = loadViewerName();
    if (!this.deskIdInput.value && this.recentDesks.length > 0) {
      this.deskIdInput.value = formatDeskId(this.recentDesks[0].id);
    }
    this._renderRecentDesks();
    this._updateClearDeskIdBtn();
    this._updateSavedTokenUI();
    this._updateControlButtonUI();
    this._updateViewModeUI();
    this._updateTelemetryUI();

    this.signaling.connect().catch(() => {
      // Status pill reflects disconnected/reconnecting state automatically
    });

    if (this._hostsPollTimer !== null) {
      clearInterval(this._hostsPollTimer);
    }
    this._hostsPollTimer = setInterval(() => {
      if (this.phase === 'lobby' && this.signaling.isConnected && this.recentDesks.length > 0) {
        this._refreshRecentHostsInfo();
      }
    }, HOSTS_POLL_INTERVAL_MS);
  }

  _bindUIEvents() {
    // Desk ID live auto-formatting (XXX XXX XXX) with caret preservation
    this.deskIdInput.addEventListener('input', () => {
      this.deskIdInput.classList.remove('is-invalid');
      const raw = this.deskIdInput.value;
      const selStart = this.deskIdInput.selectionStart ?? raw.length;
      const digitsBeforeCaret = raw.slice(0, selStart).replace(/\D/g, '').length;

      const formatted = formatDeskId(raw);
      if (this.deskIdInput.value !== formatted) {
        this.deskIdInput.value = formatted;
        let nextCaret = 0;
        let seenDigits = 0;
        while (nextCaret < formatted.length && seenDigits < digitsBeforeCaret) {
          if (/\d/.test(formatted[nextCaret])) {
            seenDigits += 1;
          }
          nextCaret += 1;
        }
        this.deskIdInput.setSelectionRange(nextCaret, nextCaret);
      }
      this._updateClearDeskIdBtn();
      this._updateSavedTokenUI();
    });

    this.clearDeskIdBtn.addEventListener('click', () => {
      this.deskIdInput.value = '';
      this.deskIdInput.classList.remove('is-invalid');
      this._updateClearDeskIdBtn();
      this._updateSavedTokenUI();
      this.deskIdInput.focus();
    });

    // Save viewer name on change
    this.viewerNameInput.addEventListener('change', () => {
      const name = this.viewerNameInput.value.trim() || 'Web Viewer';
      this.viewerNameInput.value = name;
      saveViewerName(name);
    });

    // Collapsible password section
    this.passwordToggleBtn.addEventListener('click', () => {
      const expanded = this.passwordToggleBtn.getAttribute('aria-expanded') === 'true';
      this._setPasswordExpanded(!expanded);
    });

    this.passwordInput.addEventListener('input', () => {
      this._updateSavedTokenUI();
    });

    if (this.forgetTokenBtn) {
      this.forgetTokenBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        const cleanId = stripNonDigits(this.deskIdInput.value);
        if (cleanId.length === 9) {
          this._clearSavedAuthToken(cleanId);
          this._showLobbyAlert('Đã xóa mật khẩu đã lưu của ID này trên thiết bị này.', 'info');
        }
      });
    }

    this.passwordVisibilityBtn.addEventListener('click', () => {
      const isPassword = this.passwordInput.type === 'password';
      this.passwordInput.type = isPassword ? 'text' : 'password';
      this.passwordVisibilityBtn.setAttribute('aria-pressed', String(isPassword));
      this.passwordVisibilityBtn.setAttribute(
        'title',
        isPassword ? 'Hide password' : 'Show password',
      );
      const eyeOpen = this.passwordVisibilityBtn.querySelector('.eye-open');
      const eyeClosed = this.passwordVisibilityBtn.querySelector('.eye-closed');
      if (eyeOpen && eyeClosed) {
        eyeOpen.hidden = isPassword;
        eyeClosed.hidden = !isPassword;
      }
    });

    // Lobby alert dismiss
    this.lobbyAlertClose.addEventListener('click', () => {
      this._hideLobbyAlert();
    });

    // Manual retry on server status pill
    this.serverStatusPill.addEventListener('click', () => {
      if (!this.signaling.isConnected) {
        this.signaling.connect().catch(() => {});
      }
    });

    // Connect form submit
    this.connectForm.addEventListener('submit', (event) => {
      event.preventDefault();
      this.startConnection();
    });

    // Clear recent desks
    this.clearRecentBtn.addEventListener('click', () => {
      this.recentDesks = [];
      this._editingAliasDeskId = null;
      this._hostOnlineMap.clear();
      saveRecentDesks(this.recentDesks);
      this._renderRecentDesks();
      this._updateSavedTokenUI();
    });

    // Cancel waiting modal
    this.cancelConnectBtn.addEventListener('click', () => {
      this.cancelPendingRequest();
    });

    window.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      if (this.fileManagerModal && !this.fileManagerModal.hidden) {
        event.preventDefault();
        event.stopImmediatePropagation();
        this._setFileManagerOpen(false);
        return;
      }
      if (this.phase === 'requesting' || this.phase === 'waiting_consent') {
        event.preventDefault();
        this.cancelPendingRequest();
      }
    });

    // Prevent browser from navigating away if a file is dropped outside #file-manager-modal
    if (this.sessionView) {
      this.sessionView.addEventListener('dragover', (event) => {
        if (event.dataTransfer && Array.from(event.dataTransfer.types || []).includes('Files')) {
          event.preventDefault();
          event.dataTransfer.dropEffect = 'none';
        }
      });
      this.sessionView.addEventListener('drop', (event) => {
        if (event.dataTransfer && Array.from(event.dataTransfer.types || []).includes('Files')) {
          event.preventDefault();
        }
      });
    }

    // ---- Session View, Draggable Sticker & Popover Events ----

    this._bindStickerEvents();
    this._bindViewportEvents();

    this.toolbarPinBtn.addEventListener('click', () => {
      this._setPanelPinned(!this.panelPinned);
      this._showSessionToast(
        this.panelPinned ? 'Đã ghim bảng điều khiển' : 'Bỏ ghim — tự ẩn khi chạm màn hình',
      );
    });

    this.panelCloseBtn.addEventListener('click', () => {
      this._setSessionPanelOpen(false);
    });

    // Auto-hide unpinned popover when interacting with remote video stage (handled in InputCapture so dismiss click doesn't leak)

    this.controlToggleBtn.addEventListener('click', () => {
      this.controlEnabled = !this.controlEnabled;
      this._updateControlButtonUI();

      if (this.inputCapture) {
        this.inputCapture.setEnabled(this.controlEnabled);
      } else if (!this.controlEnabled && this.webrtc) {
        this.webrtc.sendControl({ type: 'release_all' });
      }

      this._showSessionToast(
        this.controlEnabled ? 'Control: ON' : 'View Only — remote input paused',
      );
      this._focusRemoteVideo();
    });

    this.qualitySelect.addEventListener('change', () => {
      const preset = this.qualitySelect.value;
      this._pendingQualityPreset = preset;
      if (this.webrtc && this.webrtc.sendControl({ type: 'set_quality', preset })) {
        this._pendingQualityPreset = null;
      }
      const selectedOption = this.qualitySelect.options[this.qualitySelect.selectedIndex];
      const label = selectedOption ? selectedOption.textContent : preset;
      this._showSessionToast(`Quality: ${label}`);
      this.qualitySelect.blur();
      this._focusRemoteVideo();
    });

    this.monitorSelect.addEventListener('change', () => {
      const monitorIndex = Number(this.monitorSelect.value);
      if (!Number.isFinite(monitorIndex)) return;
      this._currentMonitor = monitorIndex;
      this._pendingMonitor = monitorIndex;
      if (this.webrtc && this.webrtc.sendControl({ type: 'set_monitor', monitor: monitorIndex })) {
        this._pendingMonitor = null;
      }
      this.resetZoom(true);
      const selectedOption = this.monitorSelect.options[this.monitorSelect.selectedIndex];
      const rawLabel = selectedOption ? selectedOption.textContent || '' : `Display ${monitorIndex}`;
      const cleanLabel = rawLabel.replace(/^🖥\s*/, '').trim();
      this._showSessionToast(`Màn hình: ${cleanLabel}`);
      this.monitorSelect.blur();
      this._focusRemoteVideo();
    });

    this.specialKeysBtn.addEventListener('click', (event) => {
      event.stopPropagation();
      const isOpen = !this.specialKeysMenu.hidden;
      if (isOpen) {
        this._closeSpecialKeysMenu();
      } else {
        this.specialKeysMenu.hidden = false;
        this.specialKeysBtn.setAttribute('aria-expanded', 'true');
      }
      this._scheduleViewportLayout();
    });

    this.specialKeysMenu.addEventListener('click', (event) => {
      const btn = event.target instanceof Element ? event.target.closest('[data-action]') : null;
      if (!btn) return;
      const action = btn.getAttribute('data-action');
      if (!action) return;

      this._closeSpecialKeysMenu();
      if (this.webrtc) {
        this.webrtc.sendControl({ type: 'special_key', action });
      }
      if (!this.panelPinned) {
        this._setSessionPanelOpen(false, false);
      }
      this._showSessionToast(`Sent ${ACTION_LABELS[action] || action}`);
      this._focusRemoteVideo();
    });

    document.addEventListener('click', (event) => {
      if (
        !this.specialKeysMenu.hidden &&
        event.target instanceof Node &&
        !this.specialKeysWrapper.contains(event.target)
      ) {
        this._closeSpecialKeysMenu();
      }
    });

    this.viewModeBtn.addEventListener('click', () => {
      this.viewMode = this.viewMode === 'fit' ? 'native' : 'fit';
      this._updateViewModeUI();
      this._showSessionToast(
        this.viewMode === 'fit' ? 'View: Fit Screen' : 'View: 1:1 Native',
      );
      this._focusRemoteVideo();
    });

    this.fullscreenBtn.addEventListener('click', () => {
      this._toggleFullscreen();
      this._focusRemoteVideo();
    });

    this.zoomInBtn.addEventListener('click', () => {
      this.zoomAtStageCenter(this.zoomScale * ZOOM_STEP);
      this._focusRemoteVideo();
    });

    this.zoomOutBtn.addEventListener('click', () => {
      this.zoomAtStageCenter(this.zoomScale / ZOOM_STEP);
      this._focusRemoteVideo();
    });

    this.zoomResetBtn.addEventListener('click', () => {
      this.resetZoom(false);
      this._focusRemoteVideo();
    });

    this.zoomIndicatorBtn.addEventListener('click', () => {
      this.resetZoom(false);
      this._focusRemoteVideo();
    });

    document.addEventListener('fullscreenchange', () => {
      const inFs = Boolean(document.fullscreenElement);
      this.fsEnterIcon.hidden = inFs;
      this.fsExitIcon.hidden = !inFs;
      this.fullscreenBtn.setAttribute(
        'title',
        inFs ? 'Exit Fullscreen' : 'Enter Fullscreen',
      );
      this._applyVideoLayout();
      this._scheduleViewportLayout();
    });

    this.disconnectBtn.addEventListener('click', () => {
      this.disconnectSession('user_disconnect');
    });

    // Floating Text / Paste / Mobile Keyboard Bar
    this.textInputToggleBtn.addEventListener('click', () => {
      const nextOpen = this.textInputBar.hidden;
      if (nextOpen) {
        if (!this.panelPinned) {
          this._setSessionPanelOpen(false, false);
        }
        this._setFileManagerOpen(false, false);
      }
      this._setTextInputBarOpen(nextOpen);
    });

    // Two-Way File Manager Modal
    this.filesToggleBtn.addEventListener('click', () => {
      const nextOpen = this.fileManagerModal.hidden;
      if (nextOpen) {
        if (!this.panelPinned) {
          this._setSessionPanelOpen(false, false);
        }
        this._setTextInputBarOpen(false, false);
      }
      this._setFileManagerOpen(nextOpen);
    });

    this._bindFileManagerEvents();

    this.remoteTextCloseBtn.addEventListener('click', () => {
      this._setTextInputBarOpen(false);
    });

    this.remoteTextPasteBtn.addEventListener('click', () => {
      this._sendRemoteText('paste');
    });

    this.remoteTextSendBtn.addEventListener('click', () => {
      this._sendRemoteText('type');
    });

    this.remoteTextSendEnterBtn.addEventListener('click', () => {
      this._sendRemoteText('paste_enter');
    });

    this.remoteTextInput.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        if (event.ctrlKey || event.metaKey) {
          this._sendRemoteText('paste_enter');
        } else {
          this._sendRemoteText('smart_enter');
        }
      } else if (event.key === 'Escape') {
        event.preventDefault();
        this._setTextInputBarOpen(false);
      }
    });

    this.textInputBar.addEventListener('click', (event) => {
      const target = event.target instanceof Element ? event.target.closest('button') : null;
      if (!target) return;

      const quickKey = target.getAttribute('data-quick-key');
      if (quickKey) {
        this._sendQuickKey(quickKey);
        return;
      }

      const combo = target.getAttribute('data-quick-combo');
      if (combo === 'ctrl_v') {
        this._sendCtrlVCombo();
      }
    });

    // Video frame readiness hides loading spinner & updates layout for HiDPI/zoom clamping
    const onVideoPlaying = () => {
      if (this.remoteVideo.videoWidth > 0) {
        this.streamLoadingOverlay.hidden = true;
        if (this._telemetry.width === null) {
          this._telemetry.width = this.remoteVideo.videoWidth;
          this._telemetry.height = this.remoteVideo.videoHeight;
          this._updateTelemetryUI();
        }
      }
      this._applyVideoLayout();
    };
    this.remoteVideo.addEventListener('loadedmetadata', onVideoPlaying);
    this.remoteVideo.addEventListener('playing', onVideoPlaying);
    this.remoteVideo.addEventListener('loadeddata', onVideoPlaying);
    this.remoteVideo.addEventListener('resize', onVideoPlaying);

    window.addEventListener('beforeunload', () => {
      if (this.sessionId && this.signaling.isConnected) {
        if (this.webrtc && this.controlEnabled) {
          this.webrtc.sendControl({ type: 'release_all' });
        }
        this.signaling.sendEndSession(this.sessionId, 'user_disconnect');
      }
    });
  }

  _bindSignalingEvents() {
    this.signaling.onStateChange = (state) => {
      this._updateServerStatusUI(state);
    };

    this.signaling.onOpen = () => {
      if (this.phase === 'lobby' && this.recentDesks.length > 0) {
        this._refreshRecentHostsInfo();
      }
    };

    this.signaling.onClose = () => {
      if (this.phase === 'requesting' || this.phase === 'waiting_consent') {
        this._resetToLobby('Mất kết nối tới máy chủ signaling. Vui lòng thử lại.');
      }
    };

    this.signaling.onMessage = (msg) => {
      this._handleSignalingMessage(msg);
    };
  }

  async _handleSignalingMessage(msg) {
    switch (msg.type) {
      case 'hosts_info': {
        const hosts = msg.hosts;
        if (!hosts || typeof hosts !== 'object') break;
        let storageChanged = false;
        for (const [rawId, info] of Object.entries(hosts)) {
          const cleanId = stripNonDigits(rawId);
          if (cleanId.length !== 9 || !info || typeof info !== 'object') continue;
          this._hostOnlineMap.set(cleanId, Boolean(info.online));
          const hostName = sanitizeAlias(info.host_name);
          if (hostName) {
            const entry = this.recentDesks.find((item) => item.id === cleanId);
            if (entry && entry.hostName !== hostName) {
              entry.hostName = hostName;
              storageChanged = true;
            }
          }
        }
        if (storageChanged) {
          saveRecentDesks(this.recentDesks);
        }
        if (!this._editingAliasDeskId) {
          this._renderRecentDesks();
          this._updateSavedTokenUI();
        }
        break;
      }

      case 'request_pending': {
        if (this.phase === 'lobby') {
          // User already cancelled before request_pending arrived
          if (msg.session_id) {
            this.signaling.sendEndSession(msg.session_id, 'user_cancelled');
          }
          return;
        }
        this.sessionId = msg.session_id || null;
        this.phase = 'waiting_consent';
        if (typeof msg.host_name === 'string' && msg.host_name.trim()) {
          this._pendingHostName = sanitizeAlias(msg.host_name);
          if (this.targetDeskId && this._pendingHostName) {
            this._updateRecentDeskHostName(this.targetDeskId, this._pendingHostName);
          }
        }
        if (this.targetDeskId && !this.waitingOverlay.hidden) {
          const displayName =
            this._getDeskDisplayName(this.targetDeskId) || this._pendingHostName;
          const hostLabel = displayName
            ? `${displayName} (${formatDeskId(this.targetDeskId)})`
            : formatDeskId(this.targetDeskId);
          if (this._typedPasswordForAttempt || this._usedSavedTokenForAttempt) {
            this.waitingTitle.textContent = `Đang kết nối tự động tới ${hostLabel}...`;
          } else {
            this.waitingTitle.textContent = `Waiting for ${hostLabel} to accept...`;
          }
        }
        break;
      }

      case 'connect_response': {
        if (msg.session_id && this.sessionId && msg.session_id !== this.sessionId) {
          return;
        }
        if (this.phase !== 'requesting' && this.phase !== 'waiting_consent') {
          return;
        }

        if (!msg.accepted) {
          const reason = String(msg.reason || '');
          const usedSavedToken = this._usedSavedTokenForAttempt;
          this._usedSavedTokenForAttempt = false;
          this._typedPasswordForAttempt = false;
          if (
            reason === 'invalid_auth_token' ||
            (usedSavedToken && /password|auth/i.test(reason))
          ) {
            if (this.targetDeskId) {
              this._clearSavedAuthToken(this.targetDeskId);
            }
            this._resetToLobby(
              'Mật khẩu trên Host đã thay đổi hoặc bị tắt — Vui lòng nhập lại mật khẩu mới.',
            );
            this._setPasswordExpanded(true);
            this.passwordInput.focus();
            return;
          }
          const isPasswordError = /password|auth|sai m[aậ]t kh[aẩ]u/i.test(reason);
          if (isPasswordError) {
            this._resetToLobby('Sai mật khẩu — Vui lòng kiểm tra lại mật khẩu Unattended Access.');
            this._setPasswordExpanded(true);
            this.passwordInput.focus();
            this.passwordInput.select();
          } else {
            const detail = reason ? ` (${reason})` : '';
            this._resetToLobby(`Host đã từ chối kết nối${detail}.`);
          }
          return;
        }

        // Accepted by Host -> persist/refresh auth token (never plaintext password) & launch WebRTC
        const typedPasswordAttempt = this._typedPasswordForAttempt;
        const shouldRemember = this._shouldRememberAuth;
        this._usedSavedTokenForAttempt = false;
        this._typedPasswordForAttempt = false;
        if (this.targetDeskId) {
          const incomingToken = normalizeAuthToken(msg.auth_token);
          const existingToken = this._getSavedAuthToken(this.targetDeskId);
          let nextToken = existingToken;
          if (typedPasswordAttempt) {
            nextToken = shouldRemember && incomingToken ? incomingToken : null;
            this.passwordInput.value = '';
            this._setPasswordExpanded(false);
          } else {
            nextToken = incomingToken || existingToken;
          }
          this._recordRecentDesk(this.targetDeskId, nextToken, this._pendingHostName);
          this._updateSavedTokenUI();
          const label = this._getDeskDisplayName(this.targetDeskId);
          this._activeHostDisplayName = label;
          this._updateSessionIdentityUI(this.targetDeskId, label);
          document.title = label
            ? `${label} — WebDesk`
            : `${formatDeskId(this.targetDeskId)} — WebDesk`;
        }
        await this._startWebRTCSession();
        break;
      }

      case 'sdp_answer': {
        if (!this.webrtc) return;
        if (msg.session_id && this.sessionId && msg.session_id !== this.sessionId) {
          return;
        }
        try {
          await this.webrtc.handleSdpAnswer(msg);
        } catch (err) {
          console.error('[App] Failed to apply sdp_answer:', err);
          this.disconnectSession('webrtc_error', 'Lỗi thiết lập WebRTC (SDP Answer).');
        }
        break;
      }

      case 'ice_candidate': {
        if (!this.webrtc) return;
        if (msg.session_id && this.sessionId && msg.session_id !== this.sessionId) {
          return;
        }
        await this.webrtc.handleIceCandidate(msg.candidate);
        break;
      }

      case 'session_ended': {
        if (msg.session_id && this.sessionId && msg.session_id !== this.sessionId) {
          return;
        }
        const reason = String(msg.reason || 'ended');
        let message;
        if (reason === 'timeout') {
          message = ERROR_MESSAGES.timeout;
        } else if (
          reason === 'peer_disconnected' ||
          reason === 'host_disconnected' ||
          reason === 'host_replaced'
        ) {
          message = 'Host đã ngắt kết nối — Phiên làm việc đã kết thúc.';
        } else if (reason === 'ended_by_peer' || reason === 'host_disconnect') {
          message = 'Host đã đóng phiên điều khiển từ xa.';
        } else {
          message = `Phiên kết nối đã kết thúc (${reason}).`;
        }
        this._resetToLobby(message, 'info');
        break;
      }

      case 'error': {
        const code = String(msg.code || '');
        const friendly = ERROR_MESSAGES[code] || msg.message || 'Đã xảy ra lỗi signaling.';

        if (this.phase === 'lobby') {
          this._showLobbyAlert(friendly);
          return;
        }

        if (this.phase === 'requesting' || this.phase === 'waiting_consent') {
          this._resetToLobby(friendly);
          return;
        }

        // Active WebRTC session errors
        if (
          code === 'session_not_found' ||
          code === 'session_not_active' ||
          code === 'unauthorized' ||
          code === 'host_not_found'
        ) {
          this._resetToLobby(friendly);
        } else {
          this._showSessionToast(friendly);
        }
        break;
      }

      default:
        break;
    }
  }

  async startConnection() {
    if (this.phase !== 'lobby') return;
    this._hideLobbyAlert();

    const deskId = stripNonDigits(this.deskIdInput.value);
    if (deskId.length !== 9) {
      this.deskIdInput.classList.add('is-invalid');
      this._showLobbyAlert(ERROR_MESSAGES.invalid_id);
      this.deskIdInput.focus();
      return;
    }

    const viewerName = this.viewerNameInput.value.trim() || 'Web Viewer';
    this.viewerNameInput.value = viewerName;
    saveViewerName(viewerName);

    const typedPassword = this.passwordInput.value || null;
    const savedAuthToken = !typedPassword ? this._getSavedAuthToken(deskId) : null;
    this._typedPasswordForAttempt = Boolean(typedPassword);
    this._usedSavedTokenForAttempt = Boolean(savedAuthToken);
    this._shouldRememberAuth = this.rememberPasswordCheckbox
      ? this.rememberPasswordCheckbox.checked
      : true;

    this.phase = 'requesting';
    this.sessionId = null;
    this.targetDeskId = deskId;
    this._pendingHostName = '';
    this._activeHostDisplayName = '';
    this.connectBtn.disabled = true;

    const knownName = this._getDeskDisplayName(deskId);
    const waitingHostLabel = knownName
      ? `${knownName} (${formatDeskId(deskId)})`
      : formatDeskId(deskId);
    if (typedPassword || savedAuthToken) {
      this.waitingTitle.textContent = `Đang kết nối tự động tới ${waitingHostLabel}...`;
      this.waitingSubtitle.textContent = 'Đang xác thực mật khẩu Unattended Access...';
    } else {
      this.waitingTitle.textContent = `Waiting for Host ${waitingHostLabel} to accept...`;
      this.waitingSubtitle.textContent =
        'Please accept the connection prompt on the remote computer.';
    }
    this.waitingOverlay.hidden = false;

    try {
      await this.signaling.connect();
    } catch {
      if (this.phase === 'requesting') {
        this._resetToLobby('Không thể kết nối tới máy chủ signaling. Vui lòng kiểm tra server.');
      }
      return;
    }

    // Abort if user cancelled while WebSocket was opening
    if (this.phase !== 'requesting') {
      return;
    }

    const sent = this.signaling.sendConnectRequest(
      deskId,
      viewerName,
      typedPassword,
      savedAuthToken,
    );
    if (!sent) {
      this._resetToLobby('Không thể gửi yêu cầu kết nối qua WebSocket.');
    }
  }

  cancelPendingRequest() {
    if (this.phase !== 'requesting' && this.phase !== 'waiting_consent') {
      return;
    }
    if (this.sessionId) {
      this.signaling.sendEndSession(this.sessionId, 'user_cancelled');
    }
    this._resetToLobby();
  }

  async _startWebRTCSession() {
    this.phase = 'connecting_webrtc';
    this.waitingOverlay.hidden = true;
    this.lobbyView.hidden = true;
    this.sessionView.hidden = false;

    if (document.activeElement instanceof HTMLElement) {
      document.activeElement.blur();
    }
    if (typeof window.scrollTo === 'function') {
      window.scrollTo(0, 0);
    }
    document.documentElement.classList.add('in-session');
    this._lastStageViewport = { left: null, top: null, width: null, height: null };

    this._updateSessionIdentityUI(this.targetDeskId || '', this._activeHostDisplayName);
    this._telemetry = {
      width: null,
      height: null,
      fps: null,
      rtt: null,
      bitrateMbps: null,
      codec: null,
    };
    this._updateTelemetryUI();
    this.resetZoom(true);
    this._applyVideoLayout();
    this.streamLoadingText.textContent = 'Establishing peer video stream...';
    this.streamLoadingOverlay.hidden = false;
    this.controlEnabled = true;
    this._updateControlButtonUI();

    // Start with popover panel collapsed so 99% of remote screen is unobstructed
    this._setPanelPinned(false);
    this._setSessionPanelOpen(false, false);
    this._setTextInputBarOpen(false, false);
    this._resetMonitorState();
    this._resetFileManagerState();
    this._layoutVisualViewport();

    // Attach InputCapture immediately so local pinch/pan works before DataChannel opens
    this._attachInputCapture();

    const webrtc = new WebRTCClient({
      videoEl: this.remoteVideo,
      signaling: this.signaling,
      sessionId: this.sessionId,
      onStats: (stats) => {
        this._telemetry = {
          width: stats.width ?? this._telemetry.width,
          height: stats.height ?? this._telemetry.height,
          fps: stats.fps,
          rtt: stats.rtt,
          bitrateMbps:
            typeof stats.bitrateMbps === 'number'
              ? stats.bitrateMbps
              : this._telemetry.bitrateMbps,
          codec: stats.codec ?? this._telemetry.codec,
        };
        this._updateTelemetryUI();
      },
      onControlMessage: (msg) => {
        this._handleDataChannelMessage(msg);
      },
      onDataChannelOpen: () => {
        if (this._pendingQualityPreset) {
          webrtc.sendControl({
            type: 'set_quality',
            preset: this._pendingQualityPreset,
          });
          this._pendingQualityPreset = null;
        }
        if (this._pendingMonitor !== null) {
          webrtc.sendControl({
            type: 'set_monitor',
            monitor: this._pendingMonitor,
          });
          this._pendingMonitor = null;
        }
        this._focusRemoteVideo();
      },
      onDataChannelClose: () => {
        // Keep InputCapture attached for local pinch/pan; sendControl guards dc.readyState === 'open'
      },
      onFileChannelOpen: () => {
        if (this.webrtc !== webrtc) return;
        this._handleFileChannelOpen();
      },
      onFileChannelClose: () => {
        if (this.webrtc !== webrtc) return;
        this._handleFileChannelClose();
      },
      onFileJsonMessage: (msg) => {
        if (this.webrtc !== webrtc) return;
        this._handleFileJsonMessage(msg);
      },
      onFileBinaryMessage: (arrayBuffer) => {
        if (this.webrtc !== webrtc) return;
        this._handleFileBinaryMessage(arrayBuffer);
      },
      onConnectionStateChange: (state) => {
        if (state === 'connected') {
          this.phase = 'connected';
        } else if (state === 'failed') {
          this.disconnectSession(
            'webrtc_failed',
            'Kết nối WebRTC P2P thất bại. Vui lòng thử lại hoặc kiểm tra mạng.',
          );
        }
      },
    });

    this.webrtc = webrtc;
    try {
      await webrtc.start();
    } catch (err) {
      console.error('[App] Failed to start WebRTC:', err);
      this.disconnectSession('webrtc_error', 'Không thể khởi tạo kết nối WebRTC.');
    }
  }

  _handleDataChannelMessage(msg) {
    if (msg.type === 'screen_info') {
      if (typeof msg.width === 'number' && msg.width > 0) {
        this._telemetry.width = msg.width;
      }
      if (typeof msg.height === 'number' && msg.height > 0) {
        this._telemetry.height = msg.height;
      }
      this._updateTelemetryUI();

      const preset = msg.preset || msg.quality;
      if (
        preset === 'low' ||
        preset === 'balanced' ||
        preset === 'high' ||
        preset === 'ultra'
      ) {
        this.qualitySelect.value = preset;
      }

      if (typeof msg.file_transfer_enabled === 'boolean') {
        this._fileTransferEnabled = msg.file_transfer_enabled;
        if (!this._fileTransferEnabled) {
          this._abortAllTransfers(false);
          this._fmLoading = false;
        }
        this._updateFileManagerControls();
        if (!this.fileManagerModal.hidden) {
          this._renderFileManager();
        }
      }

      if (Array.isArray(msg.monitors) && msg.monitors.length > 0) {
        this._renderMonitorOptions(msg.monitors, msg.monitor);
      }
    } else if (msg.type === 'input_warning') {
      this._showSessionToast(msg.message || 'Input blocked by remote OS');
    }
  }

  _attachInputCapture() {
    if (this.inputCapture) {
      this.inputCapture.detach();
    }
    this.inputCapture = new InputCapture({
      videoEl: this.remoteVideo,
      sendControl: (payload) => {
        if (this.webrtc) {
          this.webrtc.sendControl(payload);
        }
      },
      enabled: this.controlEnabled,
      viewportController: {
        canPinchZoom: () => true,
        isZoomed: () => this.viewMode === 'fit' && this.zoomScale > 1.001,
        isFitMode: () => this.viewMode === 'fit',
        getZoomScale: () => this.zoomScale,
        pinchStep: (sf, mx, my, dx, dy) => this.pinchStep(sf, mx, my, dx, dy),
        endPinch: () => this.endPinch(),
        panBy: (dx, dy) => this.panBy(dx, dy),
      },
      shouldConsumePointerDown: () => this._consumeUnpinnedPanel(),
      shouldBlockRemoteKeyboard: () =>
        Boolean(this.fileManagerModal && !this.fileManagerModal.hidden),
    });
    this.inputCapture.attach();
  }

  disconnectSession(reason = 'user_disconnect', lobbyMessage = null) {
    if (this.webrtc && this.controlEnabled) {
      this.webrtc.sendControl({ type: 'release_all' });
    }
    if (this.sessionId) {
      this.signaling.sendEndSession(this.sessionId, reason);
    }
    this._resetToLobby(lobbyMessage, lobbyMessage ? 'error' : undefined);
  }

  _resetToLobby(alertMessage = null, alertKind = 'error') {
    if (this.inputCapture) {
      this.inputCapture.detach();
      this.inputCapture = null;
    }

    this._resetFileManagerState();
    this._resetMonitorState();

    if (this.webrtc) {
      this.webrtc.close();
      this.webrtc = null;
    }

    if (document.fullscreenElement) {
      document.exitFullscreen().catch(() => {});
    }

    this.phase = 'lobby';
    this.sessionId = null;
    this.targetDeskId = null;
    this._usedSavedTokenForAttempt = false;
    this._typedPasswordForAttempt = false;
    this._pendingHostName = '';
    this._activeHostDisplayName = '';
    this._pendingQualityPreset = null;
    document.title = DEFAULT_DOCUMENT_TITLE;
    this._updateSessionIdentityUI('', '');
    this._telemetry = {
      width: null,
      height: null,
      fps: null,
      rtt: null,
      bitrateMbps: null,
      codec: null,
    };
    this._updateTelemetryUI();
    this.resetZoom(true);
    this.videoStage.scrollLeft = 0;
    this.videoStage.scrollTop = 0;
    this.videoStage.style.left = '';
    this.videoStage.style.top = '';
    this.videoStage.style.width = '';
    this.videoStage.style.height = '';
    if (this.streamLoadingOverlay) {
      this.streamLoadingOverlay.style.left = '';
      this.streamLoadingOverlay.style.top = '';
      this.streamLoadingOverlay.style.width = '';
      this.streamLoadingOverlay.style.height = '';
    }
    this._lastStageViewport = { left: null, top: null, width: null, height: null };
    this.remoteVideo.style.width = '';
    this.remoteVideo.style.height = '';
    this.remoteVideo.style.transform = '';

    this._closeSpecialKeysMenu();
    this._setTextInputBarOpen(false, false);
    this.remoteTextInput.value = '';
    this._setSessionPanelOpen(false, false);
    this._setPanelPinned(false);
    this.sessionToast.hidden = true;
    if (this._toastTimer !== null) {
      clearTimeout(this._toastTimer);
      this._toastTimer = null;
    }
    if (this._orientationTimer !== null) {
      clearTimeout(this._orientationTimer);
      this._orientationTimer = null;
    }
    if (this._viewportRafId !== null) {
      cancelAnimationFrame(this._viewportRafId);
      this._viewportRafId = null;
    }

    document.documentElement.classList.remove('in-session');
    this.waitingOverlay.hidden = true;
    this.streamLoadingOverlay.hidden = true;
    this.sessionView.hidden = true;
    this.lobbyView.hidden = false;
    this.connectBtn.disabled = false;

    if (alertMessage) {
      this._showLobbyAlert(alertMessage, alertKind);
    }

    if (this.signaling.isConnected && this.recentDesks.length > 0) {
      this._refreshRecentHostsInfo();
    }
  }

  // ---- UI Rendering Helpers ----

  _updateServerStatusUI(state) {
    this.serverStatusPill.classList.remove(
      'status-connected',
      'status-connecting',
      'status-disconnected',
    );

    if (state === 'connected') {
      this.serverStatusPill.classList.add('status-connected');
      this.serverStatusText.textContent = 'Server Connected';
    } else if (state === 'connecting') {
      this.serverStatusPill.classList.add('status-connecting');
      this.serverStatusText.textContent = 'Connecting...';
    } else {
      this.serverStatusPill.classList.add('status-disconnected');
      this.serverStatusText.textContent = 'Disconnected · Retry';
    }
  }

  _updateClearDeskIdBtn() {
    this.clearDeskIdBtn.hidden = this.deskIdInput.value.length === 0;
  }

  _getSavedAuthToken(deskId) {
    const cleanId = stripNonDigits(deskId);
    if (cleanId.length !== 9) return null;
    const entry = this.recentDesks.find((item) => item.id === cleanId);
    return (entry && normalizeAuthToken(entry.authToken)) || null;
  }

  _getDeskDisplayName(deskId) {
    const cleanId = stripNonDigits(deskId);
    if (cleanId.length !== 9) return '';
    const entry = this.recentDesks.find((item) => item.id === cleanId);
    if (!entry) return '';
    return sanitizeAlias(entry.alias) || sanitizeAlias(entry.hostName) || '';
  }

  _updateSessionIdentityUI(deskId, label) {
    if (this.sessionDeskIdEl) {
      this.sessionDeskIdEl.textContent = formatDeskId(deskId || '');
    }
    const cleanLabel = sanitizeAlias(label);
    if (this.sessionHostAliasEl) {
      this.sessionHostAliasEl.textContent = cleanLabel;
      this.sessionHostAliasEl.hidden = !cleanLabel;
    }
    if (this.panelIdentityEl) {
      this.panelIdentityEl.classList.toggle('has-alias', Boolean(cleanLabel));
    }
  }

  _refreshRecentHostsInfo() {
    if (!this.signaling || !this.signaling.isConnected || this.recentDesks.length === 0) return;
    this.signaling.sendQueryHosts(this.recentDesks.map((d) => d.id));
  }

  _setRecentDeskAlias(deskId, rawAlias) {
    const cleanId = stripNonDigits(deskId);
    if (cleanId.length !== 9) return;
    const sanitized = sanitizeAlias(rawAlias);
    let found = false;
    this.recentDesks = this.recentDesks.map((item) => {
      if (item.id !== cleanId) return item;
      found = true;
      const next = { id: item.id, lastUsed: item.lastUsed };
      if (item.authToken) next.authToken = item.authToken;
      if (sanitized) next.alias = sanitized;
      if (item.hostName) next.hostName = item.hostName;
      return next;
    });
    this._editingAliasDeskId = null;
    if (found) {
      saveRecentDesks(this.recentDesks);
    }
    this._renderRecentDesks();
    this._updateSavedTokenUI();
  }

  _updateRecentDeskHostName(deskId, rawHostName) {
    const cleanId = stripNonDigits(deskId);
    const sanitized = sanitizeAlias(rawHostName);
    if (cleanId.length !== 9 || !sanitized) return;
    let changed = false;
    this.recentDesks = this.recentDesks.map((item) => {
      if (item.id !== cleanId) return item;
      if (item.hostName === sanitized) return item;
      changed = true;
      const next = { id: item.id, lastUsed: item.lastUsed, hostName: sanitized };
      if (item.authToken) next.authToken = item.authToken;
      if (item.alias) next.alias = item.alias;
      return next;
    });
    if (changed) {
      saveRecentDesks(this.recentDesks);
      if (!this._editingAliasDeskId) {
        this._renderRecentDesks();
      }
      this._updateSavedTokenUI();
    }
  }

  _clearSavedAuthToken(deskId) {
    const cleanId = stripNonDigits(deskId);
    if (cleanId.length !== 9) return;
    let changed = false;
    this.recentDesks = this.recentDesks.map((item) => {
      if (item.id === cleanId && item.authToken) {
        changed = true;
        const next = { id: item.id, lastUsed: item.lastUsed };
        if (item.alias) next.alias = item.alias;
        if (item.hostName) next.hostName = item.hostName;
        return next;
      }
      return item;
    });
    if (changed) {
      saveRecentDesks(this.recentDesks);
      this._renderRecentDesks();
    }
    this._updateSavedTokenUI();
  }

  _updateSavedTokenUI() {
    const cleanId = stripNonDigits(this.deskIdInput.value);
    const hasSavedToken = cleanId.length === 9 && Boolean(this._getSavedAuthToken(cleanId));
    if (this.savedTokenBadge) {
      this.savedTokenBadge.hidden = !hasSavedToken;
    }
    if (this.passwordSetDot) {
      this.passwordSetDot.hidden = !(this.passwordInput.value.length > 0 || hasSavedToken);
    }
    if (this.passwordInput) {
      this.passwordInput.placeholder = hasSavedToken
        ? 'Đã lưu mật khẩu tự động (nhập mới nếu muốn đổi)'
        : 'Enter unattended access password';
    }
    if (this.deskIdHint) {
      const displayName = cleanId.length === 9 ? this._getDeskDisplayName(cleanId) : '';
      if (displayName) {
        this.deskIdHint.textContent = `🖥 Máy đích: ${displayName}`;
        this.deskIdHint.classList.add('has-alias');
      } else {
        this.deskIdHint.textContent = DEFAULT_DESK_ID_HINT;
        this.deskIdHint.classList.remove('has-alias');
      }
    }
  }

  _setPasswordExpanded(expanded) {
    this.passwordToggleBtn.setAttribute('aria-expanded', String(expanded));
    this.passwordCollapse.hidden = !expanded;
  }

  _showLobbyAlert(message, kind = 'error') {
    this.lobbyAlertText.textContent = message;
    this.lobbyAlert.classList.toggle('is-info', kind === 'info');
    this.lobbyAlert.hidden = false;
  }

  _hideLobbyAlert() {
    this.lobbyAlert.hidden = true;
    this.lobbyAlertText.textContent = '';
  }

  _updateControlButtonUI() {
    this.controlToggleBtn.classList.toggle('is-active', this.controlEnabled);
    this.controlToggleBtn.classList.toggle('is-view-only', !this.controlEnabled);
    this.controlToggleBtn.setAttribute('aria-pressed', String(this.controlEnabled));
    this.controlToggleLabel.textContent = this.controlEnabled ? 'Control: ON' : 'View Only';
  }

  _consumeUnpinnedPanel() {
    if (!this.panelPinned && !this.sessionPanel.hidden) {
      this._setSessionPanelOpen(false, false);
      return true;
    }
    return false;
  }

  _updateViewModeUI(applyLayout = true) {
    const isFit = this.viewMode === 'fit';
    this.videoStage.classList.toggle('mode-fit', isFit);
    this.videoStage.classList.toggle('mode-native', !isFit);
    this.viewModeLabel.textContent = isFit ? 'Fit Screen' : '1:1 Native';
    if (isFit) {
      this.videoStage.scrollLeft = 0;
      this.videoStage.scrollTop = 0;
    }
    if (applyLayout) {
      this._applyVideoLayout();
    } else {
      this._updateZoomUI();
    }
  }

  _getStageDimensions() {
    const cw = this.videoStage.clientWidth;
    const ch = this.videoStage.clientHeight;
    if (cw > 0 && ch > 0) {
      return { width: cw, height: ch };
    }
    const vv = this._getVisualViewportMetrics();
    return { width: vv.width, height: vv.height };
  }

  _getBaseFitDimensions() {
    const { width: stageW, height: stageH } = this._getStageDimensions();
    const vw = this.remoteVideo.videoWidth;
    const vh = this.remoteVideo.videoHeight;
    if (!vw || !vh || stageW <= 0 || stageH <= 0) {
      return { width: stageW, height: stageH };
    }
    const videoAspect = vw / vh;
    const stageAspect = stageW / stageH;
    if (stageAspect > videoAspect) {
      return { width: stageH * videoAspect, height: stageH };
    }
    return { width: stageW, height: stageW / videoAspect };
  }

  _clampPan(scale, panX, panY, snapNearOne = false) {
    const snapThreshold = snapNearOne ? 1.01 : 1.0001;
    if (scale <= snapThreshold) {
      return { scale: 1, panX: 0, panY: 0 };
    }
    const { width: baseW, height: baseH } = this._getBaseFitDimensions();
    const { width: stageW, height: stageH } = this._getStageDimensions();
    const scaledW = baseW * scale;
    const scaledH = baseH * scale;
    const ramp = Math.min(1, Math.max(0, (scale - 1) / 0.5));
    const padX = Math.min(140, stageW * 0.3) * ramp;
    let padY = Math.min(160, stageH * 0.28) * ramp;
    if (this.textInputBar && !this.textInputBar.hidden) {
      const vv = this._getVisualViewportMetrics();
      const barH = (this.textInputBar.offsetHeight || 96) / (vv.scale || 1);
      padY = Math.max(padY, Math.min(stageH * 0.48, barH + 28) * ramp);
    }
    const rawMaxPanX = Math.max(
      (scaledW - stageW) / 2 + padX,
      (scaledW - baseW) / 2 + padX * 0.5,
    );
    const rawMaxPanY = Math.max(
      (scaledH - stageH) / 2 + padY,
      (scaledH - baseH) / 2 + padY * 0.5,
    );
    const capPanX = Math.max(0, scaledW / 2);
    const capPanY = Math.max(0, scaledH / 2);
    const maxPanX = Math.max(0, Math.min(capPanX, rawMaxPanX));
    const maxPanY = Math.max(0, Math.min(capPanY, rawMaxPanY));
    return {
      scale,
      panX: Math.min(maxPanX, Math.max(-maxPanX, panX)),
      panY: Math.min(maxPanY, Math.max(-maxPanY, panY)),
    };
  }

  _updateZoomUI(fromViewportLayout = false) {
    const pct = Math.round(this.zoomScale * 100);
    const isZoomed = this.viewMode === 'fit' && this.zoomScale > 1.001;
    if (this.zoomOutBtn) {
      this.zoomOutBtn.disabled = this.zoomScale <= MIN_ZOOM + 0.005;
    }
    if (this.zoomInBtn) {
      this.zoomInBtn.disabled = this.zoomScale >= MAX_ZOOM - 0.005;
    }
    if (this.zoomResetBtn) {
      this.zoomResetBtn.textContent = `Zoom: ${pct}%`;
      this.zoomResetBtn.disabled = !isZoomed;
    }
    if (this.zoomIndicatorBtn) {
      const wasHidden = this.zoomIndicatorBtn.hidden;
      this.zoomIndicatorBtn.textContent = `${pct}% · Reset`;
      this.zoomIndicatorBtn.hidden = !isZoomed;
      if (!fromViewportLayout && wasHidden && isZoomed && !this.sessionView.hidden) {
        this._layoutVisualViewport();
      }
    }
  }

  _applyVideoLayout(fromViewportLayout = false) {
    if (this.viewMode === 'native') {
      this.zoomScale = 1;
      this.panX = 0;
      this.panY = 0;
      this.remoteVideo.style.transform = '';
      if (this.remoteVideo.videoWidth > 0 && this.remoteVideo.videoHeight > 0) {
        const dpr = Math.max(1, window.devicePixelRatio || 1);
        const cssW = Number((this.remoteVideo.videoWidth / dpr).toFixed(3));
        const cssH = Number((this.remoteVideo.videoHeight / dpr).toFixed(3));
        this.remoteVideo.style.width = `${cssW}px`;
        this.remoteVideo.style.height = `${cssH}px`;
      } else {
        this.remoteVideo.style.width = '';
        this.remoteVideo.style.height = '';
      }
    } else {
      this.videoStage.scrollLeft = 0;
      this.videoStage.scrollTop = 0;
      this.remoteVideo.style.width = '';
      this.remoteVideo.style.height = '';
      const clamped = this._clampPan(this.zoomScale, this.panX, this.panY, true);
      this.zoomScale = clamped.scale;
      this.panX = clamped.panX;
      this.panY = clamped.panY;
      this.remoteVideo.style.transform =
        this.zoomScale > 1
          ? `translate3d(${this.panX}px, ${this.panY}px, 0) scale(${this.zoomScale})`
          : '';
    }
    this._updateZoomUI(fromViewportLayout);
  }

  _setZoomAndPan(nextScale, nextPanX, nextPanY, snapNearOne = false) {
    const boundedScale = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, nextScale));
    const clamped = this._clampPan(boundedScale, nextPanX, nextPanY, snapNearOne);
    this.zoomScale = clamped.scale;
    this.panX = clamped.panX;
    this.panY = clamped.panY;
    if (this.viewMode === 'fit') {
      this.remoteVideo.style.width = '';
      this.remoteVideo.style.height = '';
      this.remoteVideo.style.transform =
        this.zoomScale > 1
          ? `translate3d(${this.panX}px, ${this.panY}px, 0) scale(${this.zoomScale})`
          : '';
    }
    this._updateZoomUI();
  }

  pinchStep(scaleFactor, midClientX, midClientY, dMidX, dMidY) {
    if (this.viewMode !== 'fit') {
      this.viewMode = 'fit';
      this.videoStage.scrollLeft = 0;
      this.videoStage.scrollTop = 0;
      this.remoteVideo.style.width = '';
      this.remoteVideo.style.height = '';
      this._updateViewModeUI(false);
    }
    const rect = this.videoStage.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const oldScale = this.zoomScale;
    const nextScale = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, oldScale * scaleFactor));
    const ratio = nextScale / oldScale;
    const oldMidDx = (midClientX - dMidX) - cx;
    const oldMidDy = (midClientY - dMidY) - cy;
    const newMidDx = midClientX - cx;
    const newMidDy = midClientY - cy;
    const nextPanX = newMidDx - (oldMidDx - this.panX) * ratio;
    const nextPanY = newMidDy - (oldMidDy - this.panY) * ratio;
    this._setZoomAndPan(nextScale, nextPanX, nextPanY, false);
  }

  endPinch() {
    this._setZoomAndPan(this.zoomScale, this.panX, this.panY, true);
  }

  zoomAtStageCenter(targetScale) {
    if (this.viewMode !== 'fit') {
      this.viewMode = 'fit';
      this.videoStage.scrollLeft = 0;
      this.videoStage.scrollTop = 0;
      this.remoteVideo.style.width = '';
      this.remoteVideo.style.height = '';
      this._updateViewModeUI(false);
    }
    const nextScale = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, targetScale));
    const ratio = nextScale / this.zoomScale;
    this._setZoomAndPan(nextScale, this.panX * ratio, this.panY * ratio, true);
  }

  panBy(dx, dy) {
    if (this.zoomScale <= 1.001) return;
    this._setZoomAndPan(this.zoomScale, this.panX + dx, this.panY + dy, false);
  }

  resetZoom(silent = true) {
    this._setZoomAndPan(1, 0, 0, true);
    if (!silent) {
      this._showSessionToast('Zoom: 100%');
    }
  }

  _updateTelemetryUI() {
    const { width, height, fps, rtt, bitrateMbps, codec } = this._telemetry;
    const resStr = width && height ? `${width}×${height}` : '--×--';
    const fpsStr = typeof fps === 'number' ? `${fps}` : '--';
    const rttStr = typeof rtt === 'number' ? `${rtt}` : '--';
    const codecPart = codec ? `${codec} • ` : '';
    const bitratePart =
      typeof bitrateMbps === 'number' ? ` • ${bitrateMbps.toFixed(1)}M` : '';
    this.telemetryTextEl.textContent = `${codecPart}${resStr} • ${fpsStr} FPS${bitratePart} • ${rttStr} ms`;
    if (this.telemetryPill) {
      const codecLabel = codec ? `Codec: ${codec}` : 'Codec: --';
      const bitrateLabel =
        typeof bitrateMbps === 'number' ? `${bitrateMbps.toFixed(1)} Mbps` : '-- Mbps';
      this.telemetryPill.title = `${codecLabel} • ${resStr} • ${fpsStr} FPS • ${bitrateLabel} • ${rttStr} ms`;
    }
  }

  _closeSpecialKeysMenu() {
    this.specialKeysMenu.hidden = true;
    this.specialKeysBtn.setAttribute('aria-expanded', 'false');
  }

  _setPanelPinned(pinned) {
    this.panelPinned = Boolean(pinned);
    this.toolbarPinBtn.classList.toggle('is-pinned', this.panelPinned);
    this.toolbarPinBtn.setAttribute('aria-pressed', String(this.panelPinned));
    this.toolbarPinBtn.setAttribute(
      'title',
      this.panelPinned ? 'Unpin panel (auto-hide on tap)' : 'Pin panel open',
    );
  }

  _setSessionPanelOpen(open, restoreVideoFocus = true) {
    this.sessionPanel.hidden = !open;
    this.deskSticker.classList.toggle('is-open', open);
    this.deskSticker.setAttribute('aria-expanded', String(open));
    if (!open) {
      this._closeSpecialKeysMenu();
      if (restoreVideoFocus) {
        this._focusRemoteVideo();
      }
    } else {
      this._layoutVisualViewport();
      this._scheduleViewportLayout();
    }
  }

  _setTextInputBarOpen(open, restoreVideoFocus = true) {
    this.textInputBar.hidden = !open;
    this.textInputToggleBtn.classList.toggle('is-active', open);
    this.textInputToggleBtn.setAttribute('aria-pressed', String(open));
    this.sessionView.classList.toggle('has-text-bar', open);

    if (open) {
      this._closeSpecialKeysMenu();
      this._layoutVisualViewport();
      this.remoteTextInput.focus();
      this._scheduleViewportLayout();
    } else {
      this._scheduleViewportLayout();
      if (restoreVideoFocus) {
        this._focusRemoteVideo();
      }
    }
  }

  _sendRemoteText(mode = 'paste') {
    if (!this.webrtc) return;
    if (!this.controlEnabled) {
      this._showSessionToast('View Only — hãy bật Control: ON để nhập chữ');
      this.remoteTextInput.focus();
      return;
    }

    const value = this.remoteTextInput.value;

    if (mode === 'paste_enter') {
      if (value.length > 0) {
        this.webrtc.sendControl({ type: 'paste_text', text: value });
        this.remoteTextInput.value = '';
      }
      this.webrtc.sendControl({ type: 'key_down', code: 'Enter' });
      this.webrtc.sendControl({ type: 'key_up', code: 'Enter' });
      this._showSessionToast(value.length > 0 ? 'Đã dán + Enter' : 'Đã gửi Enter');
      this.remoteTextInput.focus();
      return;
    }

    if (value.length === 0) {
      this.remoteTextInput.focus();
      return;
    }

    const sendType =
      mode === 'type' || (mode === 'smart_enter' && value.length === 1)
        ? 'type_text'
        : 'paste_text';

    this.webrtc.sendControl({ type: sendType, text: value });
    this.remoteTextInput.value = '';
    this._showSessionToast(
      sendType === 'paste_text' ? 'Đã dán lên máy từ xa' : 'Đã gửi ký tự lên máy từ xa',
    );
    this.remoteTextInput.focus();
  }

  // ---- Visual Viewport & Draggable Sticker Engine ----

  _getVisualViewportMetrics() {
    const vv = window.visualViewport;
    if (vv) {
      return {
        offsetLeft: vv.offsetLeft || 0,
        offsetTop: vv.offsetTop || 0,
        width: vv.width || window.innerWidth,
        height: vv.height || window.innerHeight,
        scale: vv.scale || 1,
      };
    }
    return {
      offsetLeft: 0,
      offsetTop: 0,
      width: window.innerWidth,
      height: window.innerHeight,
      scale: 1,
    };
  }

  _bindViewportEvents() {
    const onViewportChange = () => this._scheduleViewportLayout();
    const onWindowResize = () => {
      if (!this.sessionView.hidden) {
        this._applyVideoLayout();
      }
      this._scheduleViewportLayout();
    };
    const onOrientationChange = () => {
      this._scheduleViewportLayout();
      if (this._orientationTimer !== null) {
        clearTimeout(this._orientationTimer);
      }
      this._orientationTimer = setTimeout(() => {
        this._orientationTimer = null;
        if (!this.sessionView.hidden) {
          this._layoutVisualViewport();
        }
      }, 140);
    };
    if (window.visualViewport) {
      window.visualViewport.addEventListener('resize', onViewportChange);
      window.visualViewport.addEventListener('scroll', onViewportChange);
    }
    window.addEventListener('resize', onWindowResize);
    window.addEventListener('orientationchange', onOrientationChange);
    this.videoStage.addEventListener('scroll', onViewportChange, { passive: true });
    if (this.sessionView) {
      const preventBrowserGesture = (event) => {
        event.preventDefault();
      };
      this.sessionView.addEventListener('gesturestart', preventBrowserGesture, {
        passive: false,
        capture: true,
      });
      this.sessionView.addEventListener('gesturechange', preventBrowserGesture, {
        passive: false,
        capture: true,
      });
      this.sessionView.addEventListener('gestureend', preventBrowserGesture, {
        passive: false,
        capture: true,
      });
      this.sessionView.addEventListener(
        'touchmove',
        (event) => {
          if (!this.sessionView.hidden && event.touches && event.touches.length >= 2) {
            event.preventDefault();
          }
        },
        { passive: false, capture: true },
      );
    }

    const watchDpr = () => {
      if (this._dprMediaQuery && this._onDprChange) {
        if (typeof this._dprMediaQuery.removeEventListener === 'function') {
          this._dprMediaQuery.removeEventListener('change', this._onDprChange);
        } else if (typeof this._dprMediaQuery.removeListener === 'function') {
          this._dprMediaQuery.removeListener(this._onDprChange);
        }
      }
      if (typeof window.matchMedia !== 'function') return;
      const dpr = window.devicePixelRatio || 1;
      const mq = window.matchMedia(`(resolution: ${dpr}dppx)`);
      this._dprMediaQuery = mq;
      this._onDprChange = () => {
        if (!this.sessionView.hidden) {
          this._applyVideoLayout();
        }
        this._scheduleViewportLayout();
        watchDpr();
      };
      if (typeof mq.addEventListener === 'function') {
        mq.addEventListener('change', this._onDprChange);
      } else if (typeof mq.addListener === 'function') {
        mq.addListener(this._onDprChange);
      }
    };
    watchDpr();
  }

  _scheduleViewportLayout() {
    if (this.sessionView.hidden) return;
    if (this._viewportRafId !== null) return;
    this._viewportRafId = requestAnimationFrame(() => {
      this._viewportRafId = null;
      this._layoutVisualViewport();
    });
  }

  _getStickerBounds(vv) {
    const inv = 1 / vv.scale;
    const margin = 12 * inv;
    const sw = (this.deskSticker.offsetWidth || 48) * inv;
    const sh = (this.deskSticker.offsetHeight || 48) * inv;
    const minX = vv.offsetLeft + margin;
    const maxX = Math.max(minX, vv.offsetLeft + vv.width - sw - margin);
    const minY = vv.offsetTop + margin;
    const maxY = Math.max(minY, vv.offsetTop + vv.height - sh - margin);
    return { inv, sw, sh, minX, maxX, minY, maxY };
  }

  _syncVideoStageViewport(vv) {
    const prev = this._lastStageViewport;
    const posChanged =
      prev.left === null ||
      prev.top === null ||
      Math.abs(vv.offsetLeft - prev.left) > 0.25 ||
      Math.abs(vv.offsetTop - prev.top) > 0.25;
    const sizeChanged =
      prev.width === null ||
      prev.height === null ||
      Math.abs(vv.width - prev.width) > 0.25 ||
      Math.abs(vv.height - prev.height) > 0.25;

    if (posChanged || sizeChanged) {
      this.videoStage.style.left = `${vv.offsetLeft}px`;
      this.videoStage.style.top = `${vv.offsetTop}px`;
      this.videoStage.style.width = `${vv.width}px`;
      this.videoStage.style.height = `${vv.height}px`;
      this._lastStageViewport = {
        left: vv.offsetLeft,
        top: vv.offsetTop,
        width: vv.width,
        height: vv.height,
      };
    }

    if (this.streamLoadingOverlay && !this.streamLoadingOverlay.hidden) {
      this.streamLoadingOverlay.style.left = `${vv.offsetLeft}px`;
      this.streamLoadingOverlay.style.top = `${vv.offsetTop}px`;
      this.streamLoadingOverlay.style.width = `${vv.width}px`;
      this.streamLoadingOverlay.style.height = `${vv.height}px`;
    }

    if (sizeChanged) {
      this._applyVideoLayout(true);
    }
  }

  _layoutVisualViewport() {
    if (this.sessionView.hidden) return;
    const vv = this._getVisualViewportMetrics();
    this._syncVideoStageViewport(vv);
    const { inv, sw, sh, minX, maxX, minY, maxY } = this._getStickerBounds(vv);

    const stickerX = minX + (maxX - minX) * this._stickerRatio.x;
    const stickerY = minY + (maxY - minY) * this._stickerRatio.y;
    this.deskSticker.style.transform = `translate3d(${stickerX}px, ${stickerY}px, 0) scale(${inv})`;

    // Position floating #zoom-indicator-btn cleanly at top-left, avoiding #desk-sticker
    if (this.zoomIndicatorBtn && !this.zoomIndicatorBtn.hidden) {
      const zX = vv.offsetLeft + 12 * inv;
      const stickerNearTopLeft = this._stickerRatio.x < 0.48 && this._stickerRatio.y < 0.25;
      const zY = stickerNearTopLeft ? stickerY + sh + 8 * inv : vv.offsetTop + 12 * inv;
      this.zoomIndicatorBtn.style.transform = `translate3d(${zX}px, ${zY}px, 0) scale(${inv})`;
    }

    // Position #session-panel cleanly near sticker inside visual viewport
    if (!this.sessionPanel.hidden) {
      const panelCssW = Math.min(360, Math.max(240, vv.width * vv.scale - 16));
      const panelCssMaxH = Math.max(180, vv.height * vv.scale - 24);
      this.sessionPanel.style.width = `${panelCssW}px`;
      this.sessionPanel.style.maxHeight = `${panelCssMaxH}px`;

      const pw = (this.sessionPanel.offsetWidth || panelCssW) * inv;
      const ph = (this.sessionPanel.offsetHeight || 260) * inv;
      const pad = 8 * inv;

      let panelX;
      if (pw >= vv.width - 20 * inv) {
        panelX = vv.offsetLeft + (vv.width - pw) / 2;
      } else if (this._stickerRatio.x > 0.5) {
        panelX = stickerX + sw - pw;
      } else {
        panelX = stickerX;
      }

      let panelY = stickerY + sh + pad;
      if (panelY + ph > vv.offsetTop + vv.height - pad) {
        const aboveY = stickerY - ph - pad;
        panelY =
          aboveY >= vv.offsetTop + pad
            ? aboveY
            : vv.offsetTop + vv.height - ph - pad;
      }

      const minPX = vv.offsetLeft + pad;
      const maxPX = Math.max(minPX, vv.offsetLeft + vv.width - pw - pad);
      const minPY = vv.offsetTop + pad;
      const maxPY = Math.max(minPY, vv.offsetTop + vv.height - ph - pad);
      panelX = Math.min(maxPX, Math.max(minPX, panelX));
      panelY = Math.min(maxPY, Math.max(minPY, panelY));

      this.sessionPanel.style.transform = `translate3d(${panelX}px, ${panelY}px, 0) scale(${inv})`;
    }

    // Position #text-input-bar right above the bottom edge of visual viewport (above mobile keyboard)
    let barY = null;
    if (!this.textInputBar.hidden) {
      const barCssW = Math.min(620, Math.max(260, vv.width * vv.scale - 16));
      this.textInputBar.style.width = `${barCssW}px`;

      const bw = (this.textInputBar.offsetWidth || barCssW) * inv;
      const bh = (this.textInputBar.offsetHeight || 96) * inv;
      const padX = 8 * inv;
      const padBottom = 10 * inv;

      const barX = vv.offsetLeft + Math.max(padX, (vv.width - bw) / 2);
      barY = Math.max(
        vv.offsetTop + 8 * inv,
        vv.offsetTop + vv.height - bh - padBottom,
      );
      this.textInputBar.style.transform = `translate3d(${barX}px, ${barY}px, 0) scale(${inv})`;
    }

    // Position #file-manager-modal centered inside visual viewport
    if (this.fileManagerModal && !this.fileManagerModal.hidden) {
      const modalCssW = Math.min(640, Math.max(280, vv.width * vv.scale - 20));
      const modalCssMaxH = Math.min(560, Math.max(220, vv.height * vv.scale - 32));
      this.fileManagerModal.style.width = `${modalCssW}px`;
      this.fileManagerModal.style.maxHeight = `${modalCssMaxH}px`;

      const mw = (this.fileManagerModal.offsetWidth || modalCssW) * inv;
      const mh = (this.fileManagerModal.offsetHeight || Math.min(420, modalCssMaxH)) * inv;
      const mx = vv.offsetLeft + Math.max(10 * inv, (vv.width - mw) / 2);
      const my = vv.offsetTop + Math.max(12 * inv, (vv.height - mh) / 2);
      this.fileManagerModal.style.transform = `translate3d(${mx}px, ${my}px, 0) scale(${inv})`;
    }

    // Position #session-toast inside visual viewport without overlapping #text-input-bar
    if (!this.sessionToast.hidden) {
      const tw = (this.sessionToast.offsetWidth || 180) * inv;
      const th = (this.sessionToast.offsetHeight || 34) * inv;
      const toastX = vv.offsetLeft + Math.max(8 * inv, (vv.width - tw) / 2);
      const toastY =
        barY !== null
          ? Math.max(vv.offsetTop + 8 * inv, barY - th - 8 * inv)
          : Math.max(vv.offsetTop + 8 * inv, vv.offsetTop + vv.height - th - 16 * inv);
      this.sessionToast.style.transform = `translate3d(${toastX}px, ${toastY}px, 0) scale(${inv})`;
    }
  }

  _bindStickerEvents() {
    const startDrag = (mode, clientX, clientY, identifier = null) => {
      const vv = this._getVisualViewportMetrics();
      const bounds = this._getStickerBounds(vv);
      const startX = bounds.minX + (bounds.maxX - bounds.minX) * this._stickerRatio.x;
      const startY = bounds.minY + (bounds.maxY - bounds.minY) * this._stickerRatio.y;

      this._stickerDrag = {
        mode,
        identifier,
        startClientX: clientX,
        startClientY: clientY,
        startX,
        startY,
        moved: false,
      };
    };

    const moveDrag = (clientX, clientY) => {
      const drag = this._stickerDrag;
      if (!drag) return;

      const dx = clientX - drag.startClientX;
      const dy = clientY - drag.startClientY;
      if (!drag.moved && Math.hypot(dx, dy) >= 8) {
        drag.moved = true;
        this.deskSticker.classList.add('is-dragging');
      }
      if (!drag.moved) return;

      const vv = this._getVisualViewportMetrics();
      const { minX, maxX, minY, maxY } = this._getStickerBounds(vv);
      const nextX = Math.min(maxX, Math.max(minX, drag.startX + dx));
      const nextY = Math.min(maxY, Math.max(minY, drag.startY + dy));

      this._stickerRatio.x = maxX > minX ? (nextX - minX) / (maxX - minX) : 0;
      this._stickerRatio.y = maxY > minY ? (nextY - minY) / (maxY - minY) : 0;
      this._layoutVisualViewport();
    };

    const finishDrag = (isTapEligible) => {
      const drag = this._stickerDrag;
      if (!drag) return;
      const wasMoved = drag.moved;
      this._stickerDrag = null;
      this.deskSticker.classList.remove('is-dragging');

      if (isTapEligible && !wasMoved) {
        this._setSessionPanelOpen(this.sessionPanel.hidden);
      }
    };

    // Mouse dragging
    this.deskSticker.addEventListener('mousedown', (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      startDrag('mouse', event.clientX, event.clientY);
    });

    window.addEventListener('mousemove', (event) => {
      if (this._stickerDrag && this._stickerDrag.mode === 'mouse') {
        moveDrag(event.clientX, event.clientY);
      }
    });

    window.addEventListener('mouseup', () => {
      if (this._stickerDrag && this._stickerDrag.mode === 'mouse') {
        finishDrag(true);
      }
    });

    // Touch dragging (attach window touchmove/touchend only while dragging so root scroll stays fast)
    const onTouchMove = (event) => {
      if (!this._stickerDrag || this._stickerDrag.mode !== 'touch') return;
      for (const touch of event.touches) {
        if (touch.identifier === this._stickerDrag.identifier) {
          moveDrag(touch.clientX, touch.clientY);
          if (this._stickerDrag.moved) {
            event.preventDefault();
          }
          break;
        }
      }
    };

    const cleanupTouch = () => {
      window.removeEventListener('touchmove', onTouchMove);
      window.removeEventListener('touchend', onTouchEnd);
      window.removeEventListener('touchcancel', onTouchCancel);
    };

    const onTouchEnd = (event) => {
      if (!this._stickerDrag || this._stickerDrag.mode !== 'touch') {
        cleanupTouch();
        return;
      }
      for (const touch of event.changedTouches) {
        if (touch.identifier === this._stickerDrag.identifier) {
          event.preventDefault();
          cleanupTouch();
          finishDrag(true);
          return;
        }
      }
    };

    const onTouchCancel = () => {
      cleanupTouch();
      if (this._stickerDrag && this._stickerDrag.mode === 'touch') {
        finishDrag(false);
      }
    };

    this.deskSticker.addEventListener(
      'touchstart',
      (event) => {
        if (event.touches.length !== 1) return;
        event.preventDefault();
        const touch = event.touches[0];
        startDrag('touch', touch.clientX, touch.clientY, touch.identifier);
        window.addEventListener('touchmove', onTouchMove, { passive: false });
        window.addEventListener('touchend', onTouchEnd, { passive: false });
        window.addEventListener('touchcancel', onTouchCancel);
      },
      { passive: false },
    );

    // Keyboard activation on sticker
    this.deskSticker.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        this._setSessionPanelOpen(this.sessionPanel.hidden);
      }
    });
  }

  _sendQuickKey(code) {
    if (!this.webrtc) return;
    if (!this.controlEnabled) {
      this._showSessionToast('View Only — hãy bật Control: ON để gửi phím');
      this.remoteTextInput.focus();
      return;
    }
    this.webrtc.sendControl({ type: 'key_down', code });
    this.webrtc.sendControl({ type: 'key_up', code });
    this.remoteTextInput.focus();
  }

  _sendCtrlVCombo() {
    if (!this.webrtc) return;
    if (!this.controlEnabled) {
      this._showSessionToast('View Only — hãy bật Control: ON để dán');
      this.remoteTextInput.focus();
      return;
    }
    this.webrtc.sendControl({ type: 'key_down', code: 'ControlLeft' });
    this.webrtc.sendControl({ type: 'key_down', code: 'KeyV' });
    this.webrtc.sendControl({ type: 'key_up', code: 'KeyV' });
    this.webrtc.sendControl({ type: 'key_up', code: 'ControlLeft' });
    this.remoteTextInput.focus();
  }

  _toggleFullscreen() {
    if (!document.fullscreenElement) {
      this.sessionView.requestFullscreen().catch((err) => {
        console.warn('[App] requestFullscreen failed:', err);
      });
    } else {
      document.exitFullscreen().catch(() => {});
    }
  }

  _focusRemoteVideo() {
    if (this.phase === 'connecting_webrtc' || this.phase === 'connected') {
      this.remoteVideo.focus({ preventScroll: true });
    }
  }

  // ---- Multi-Monitor & Two-Way File Manager ----

  _resetMonitorState() {
    this._pendingMonitor = null;
    this._monitors = [];
    this._monitorsKey = '';
    this._currentMonitor = 1;
    if (this.monitorSelect) {
      this.monitorSelect.textContent = '';
      const opt = document.createElement('option');
      opt.value = '1';
      opt.textContent = '🖥 Display 1';
      this.monitorSelect.appendChild(opt);
      this.monitorSelect.value = '1';
    }
  }

  _renderMonitorOptions(monitors, activeMonitor) {
    const valid = monitors.filter(
      (m) => m && typeof m.index === 'number' && Number.isFinite(m.index),
    );
    if (valid.length === 0 || !this.monitorSelect) return;

    this._monitors = valid;
    const key = JSON.stringify(valid.map((m) => [m.index, String(m.label || '')]));
    if (key !== this._monitorsKey) {
      this._monitorsKey = key;
      this.monitorSelect.textContent = '';
      for (const m of valid) {
        const opt = document.createElement('option');
        opt.value = String(m.index);
        const label = m.label ? String(m.label) : `Display ${m.index}`;
        opt.textContent = `🖥 ${label}`;
        this.monitorSelect.appendChild(opt);
      }
    }

    if (
      activeMonitor !== undefined &&
      activeMonitor !== null &&
      this._pendingMonitor === null
    ) {
      const targetVal = String(activeMonitor);
      const hasOption = valid.some((m) => String(m.index) === targetVal);
      if (hasOption) {
        this._currentMonitor = Number(activeMonitor);
        this.monitorSelect.value = targetVal;
      }
    }
  }

  _bindFileManagerEvents() {
    if (!this.fileManagerModal) return;

    // Isolate all interactions inside the modal from InputCapture's window/video listeners
    const stopOnly = (event) => {
      event.stopPropagation();
    };
    for (const evtName of [
      'mousedown',
      'mouseup',
      'click',
      'dblclick',
      'touchstart',
      'touchmove',
      'touchend',
      'touchcancel',
      'wheel',
      'keyup',
      'paste',
      'contextmenu',
    ]) {
      this.fileManagerModal.addEventListener(evtName, stopOnly);
    }

    this.fileManagerModal.addEventListener('keydown', (event) => {
      event.stopPropagation();
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopImmediatePropagation();
        this._setFileManagerOpen(false);
      }
    });

    this.fmCloseBtn.addEventListener('click', () => {
      this._setFileManagerOpen(false);
    });

    this.fmRefreshBtn.addEventListener('click', () => {
      if (!this.webrtc || !this.webrtc.isFileChannelOpen()) {
        this._showSessionToast('Kênh truyền file chưa sẵn sàng');
        return;
      }
      if (!this._fileTransferEnabled) {
        this._showSessionToast('Host đã tắt tính năng truyền file');
        return;
      }
      this._requestFsList(this._fmCurrentPath || this._fmDefaultDir || '');
    });

    this.fmUpBtn.addEventListener('click', () => {
      if (!this._fmParentPath) return;
      this._requestFsList(this._fmParentPath);
    });

    this.fmUploadBtn.addEventListener('click', () => {
      if (!this.webrtc || !this.webrtc.isFileChannelOpen()) {
        this._showSessionToast('Kênh truyền file chưa sẵn sàng');
        return;
      }
      if (!this._fileTransferEnabled) {
        this._showSessionToast('Host đã tắt tính năng truyền file');
        return;
      }
      this.fileUploadInput.click();
    });

    this.fileUploadInput.addEventListener('change', () => {
      const files = Array.from(this.fileUploadInput.files || []);
      this.fileUploadInput.value = '';
      if (files.length > 0) {
        this._enqueueUploads(files);
      }
    });

    this.fmTransferCancelBtn.addEventListener('click', () => {
      this._cancelActiveTransfer();
    });

    // Drag & Drop upload support
    const hasFiles = (event) => {
      const dt = event.dataTransfer;
      return Boolean(dt && Array.from(dt.types || []).includes('Files'));
    };

    const setDragActive = (active) => {
      this.fileManagerModal.classList.toggle('is-drag-over', active);
      this.fmDropOverlay.hidden = !active;
    };

    this.fileManagerModal.addEventListener('dragenter', (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      event.stopPropagation();
      this._fmDragDepth += 1;
      setDragActive(true);
    });

    this.fileManagerModal.addEventListener('dragover', (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      event.stopPropagation();
      if (event.dataTransfer) {
        event.dataTransfer.dropEffect = 'copy';
      }
      setDragActive(true);
    });

    this.fileManagerModal.addEventListener('dragleave', (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      event.stopPropagation();
      this._fmDragDepth = Math.max(0, this._fmDragDepth - 1);
      if (this._fmDragDepth === 0) {
        setDragActive(false);
      }
    });

    this.fileManagerModal.addEventListener('drop', (event) => {
      event.preventDefault();
      event.stopPropagation();
      this._fmDragDepth = 0;
      setDragActive(false);
      const files = event.dataTransfer ? Array.from(event.dataTransfer.files || []) : [];
      if (files.length > 0) {
        this._enqueueUploads(files);
      }
    });
  }

  _setFileManagerOpen(open, restoreVideoFocus = true) {
    if (!this.fileManagerModal) return;
    this.fileManagerModal.hidden = !open;
    if (this.filesToggleBtn) {
      this.filesToggleBtn.classList.toggle('is-active', open);
      this.filesToggleBtn.setAttribute('aria-pressed', String(open));
    }

    if (open) {
      this._closeSpecialKeysMenu();
      this._updateFileManagerControls();
      this._renderFileManager();
      this._layoutVisualViewport();
      this.fileManagerModal.focus({ preventScroll: true });
      if (
        this.webrtc &&
        this.webrtc.isFileChannelOpen() &&
        this._fileTransferEnabled &&
        !this._fmLoading
      ) {
        this._requestFsList(this._fmCurrentPath || this._fmDefaultDir || '');
      }
      this._scheduleViewportLayout();
    } else {
      this._fmDragDepth = 0;
      this.fileManagerModal.classList.remove('is-drag-over');
      this.fmDropOverlay.hidden = true;
      this._scheduleViewportLayout();
      if (restoreVideoFocus) {
        this._focusRemoteVideo();
      }
    }
  }

  _updateFileManagerControls() {
    const channelReady = Boolean(this.webrtc && this.webrtc.isFileChannelOpen());
    const usable = channelReady && this._fileTransferEnabled;
    if (this.fmRefreshBtn) this.fmRefreshBtn.disabled = !usable;
    if (this.fmUploadBtn) this.fmUploadBtn.disabled = !usable;
    if (this.fmUpBtn) this.fmUpBtn.disabled = !usable || !this._fmParentPath;
  }

  _requestFsList(path) {
    if (!this.webrtc || !this.webrtc.isFileChannelOpen()) {
      this._fmLoading = false;
      this._renderFileManager();
      return;
    }
    const targetPath = typeof path === 'string' ? path : '';
    this._fmRequestedPath = targetPath;
    this._fmLoading = true;
    this._fmError = null;
    this._renderFileManager();
    const sent = this.webrtc.sendFileJson({
      type: 'fs_list',
      path: targetPath,
    });
    if (!sent) {
      this._fmLoading = false;
      this._fmError = 'Không thể gửi yêu cầu duyệt thư mục.';
      this._renderFileManager();
    }
  }

  _handleFileChannelOpen() {
    this._updateFileManagerControls();
    if (!this.fileManagerModal.hidden && this._fileTransferEnabled) {
      this._requestFsList(this._fmCurrentPath || this._fmDefaultDir || '');
    } else if (!this.fileManagerModal.hidden) {
      this._renderFileManager();
    }
  }

  _handleFileChannelClose() {
    this._abortAllTransfers(false);
    this._fmLoading = false;
    this._updateFileManagerControls();
    if (!this.fileManagerModal.hidden) {
      this._renderFileManager();
    }
  }

  _handleFileJsonMessage(msg) {
    switch (msg.type) {
      case 'fs_status': {
        this._fileTransferEnabled = Boolean(msg.enabled);
        if (typeof msg.default_dir === 'string') {
          this._fmDefaultDir = msg.default_dir;
        }
        if (typeof msg.max_file_bytes === 'number' && msg.max_file_bytes > 0) {
          this._maxFileBytes = msg.max_file_bytes;
        }
        if (Array.isArray(msg.roots) && msg.roots.length > 0) {
          this._fmRoots = msg.roots;
        }
        if (!this._fileTransferEnabled) {
          this._abortAllTransfers(false);
          this._fmLoading = false;
        }
        this._updateFileManagerControls();
        if (!this.fileManagerModal.hidden) {
          if (this._fileTransferEnabled && !this._fmLoading && this._fmEntries.length === 0 && !this._fmCurrentPath) {
            this._requestFsList(this._fmDefaultDir || '');
          } else {
            this._renderFileManager();
          }
        }
        break;
      }

      case 'fs_list_result': {
        this._fmLoading = false;
        this._fmError = null;
        this._fmCurrentPath = typeof msg.path === 'string' ? msg.path : '';
        this._fmRequestedPath = '';
        this._fmParentPath =
          typeof msg.parent === 'string' && msg.parent.length > 0 ? msg.parent : null;
        this._fmRoots = Array.isArray(msg.roots) ? msg.roots : [];
        this._fmEntries = Array.isArray(msg.entries) ? msg.entries : [];
        this._fmTruncated = Boolean(msg.truncated);
        this._updateFileManagerControls();
        this._renderFileManager();
        break;
      }

      case 'fs_error': {
        this._fmLoading = false;
        if (msg.code === 'disabled') {
          this._fileTransferEnabled = false;
          this._abortAllTransfers(false);
        }
        if (Array.isArray(msg.roots) && msg.roots.length > 0) {
          this._fmRoots = msg.roots;
        }
        this._fmError = String(msg.message || msg.code || 'Không thể đọc thư mục.');
        this._updateFileManagerControls();
        this._renderFileManager();
        break;
      }

      case 'upload_ready': {
        const up = this._activeUpload;
        if (!up || up.transferId !== msg.transfer_id || up.cancelled) return;
        this._clearTransferTimeout(up);
        if (typeof up.readyResolve === 'function') {
          const resolve = up.readyResolve;
          up.readyResolve = null;
          up.readyReject = null;
          resolve(msg);
        }
        break;
      }

      case 'upload_complete': {
        const up = this._activeUpload;
        if (!up || up.transferId !== msg.transfer_id || up.cancelled) return;
        this._clearTransferTimeout(up);
        if (typeof up.completeResolve === 'function') {
          const resolve = up.completeResolve;
          up.completeResolve = null;
          up.completeReject = null;
          resolve(msg);
        }
        break;
      }

      case 'download_start': {
        const dl = this._activeDownload;
        if (!dl || dl.transferId !== msg.transfer_id || dl.cancelled) return;
        dl.started = true;
        if (typeof msg.name === 'string' && msg.name) dl.name = msg.name;
        if (typeof msg.size === 'number' && msg.size >= 0) dl.size = msg.size;
        if (dl.size > dl.maxBytes) {
          this._clearTransferTimeout(dl);
          dl.cancelled = true;
          dl.chunks.length = 0;
          this._activeDownload = null;
          if (this.webrtc && this.webrtc.isFileChannelOpen()) {
            this.webrtc.sendFileJson({ type: 'transfer_cancel', transfer_id: dl.transferId });
          }
          this._showSessionToast(
            `Không thể tải "${dl.name}" (${formatBytes(dl.size)}) — vượt giới hạn RAM trình duyệt (${formatBytes(dl.maxBytes)})`,
          );
          this._updateTransferProgressUI(true);
          this._processNextTransfer();
          return;
        }
        this._armDownloadTimeout(dl);
        this._updateTransferProgressUI(true);
        break;
      }

      case 'download_end': {
        const dl = this._activeDownload;
        if (!dl || dl.transferId !== msg.transfer_id || dl.cancelled) return;
        this._clearTransferTimeout(dl);
        const chunks = dl.chunks;
        const name = dl.name || 'download.bin';
        const expectedSize = dl.size;
        const receivedSize = dl.received;
        const finalSize =
          typeof msg.size === 'number' && msg.size >= 0 ? msg.size : receivedSize;
        this._activeDownload = null;

        if (expectedSize > 0 && receivedSize !== expectedSize) {
          chunks.length = 0;
          this._showSessionToast(
            `Tải về "${name}" thiếu dữ liệu (${formatBytes(receivedSize)} / ${formatBytes(expectedSize)}) — đã hủy lưu file hỏng.`,
          );
          this._updateTransferProgressUI(true);
          this._processNextTransfer();
          break;
        }

        const blob = new Blob(chunks, { type: 'application/octet-stream' });
        chunks.length = 0;

        const blobUrl = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = blobUrl;
        link.download = name;
        link.style.display = 'none';
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => {
          URL.revokeObjectURL(blobUrl);
        }, 10000);

        this._showSessionToast(`Đã tải về: ${name} (${formatBytes(finalSize)})`);
        this._updateTransferProgressUI(true);
        this._processNextTransfer();
        break;
      }

      case 'transfer_error': {
        const tid = msg.transfer_id;
        const errText = String(msg.message || msg.code || 'Lỗi truyền file.');
        if (this._activeUpload && this._activeUpload.transferId === tid) {
          const up = this._activeUpload;
          this._clearTransferTimeout(up);
          up.cancelled = true;
          if (this.webrtc) {
            this.webrtc.wakeFileBufferWaiters();
          }
          const err = new Error(errText);
          if (typeof up.readyReject === 'function') {
            const rej = up.readyReject;
            up.readyResolve = null;
            up.readyReject = null;
            rej(err);
          } else if (typeof up.completeReject === 'function') {
            const rej = up.completeReject;
            up.completeResolve = null;
            up.completeReject = null;
            rej(err);
          } else {
            this._showSessionToast(`Upload lỗi: ${errText}`);
          }
        } else if (this._activeDownload && this._activeDownload.transferId === tid) {
          const dl = this._activeDownload;
          this._clearTransferTimeout(dl);
          dl.cancelled = true;
          dl.chunks.length = 0;
          this._activeDownload = null;
          this._showSessionToast(`Tải về lỗi: ${errText}`);
          this._updateTransferProgressUI(true);
          this._processNextTransfer();
        }
        break;
      }

      case 'transfer_cancel':
      case 'transfer_cancelled': {
        const tid = msg.transfer_id;
        if (this._activeUpload && this._activeUpload.transferId === tid) {
          const up = this._activeUpload;
          this._clearTransferTimeout(up);
          up.cancelled = true;
          if (this.webrtc) {
            this.webrtc.wakeFileBufferWaiters();
          }
          const err = Object.assign(new Error('Host cancelled transfer'), {
            isCancel: true,
            fromHost: true,
          });
          if (typeof up.readyReject === 'function') {
            const rej = up.readyReject;
            up.readyResolve = null;
            up.readyReject = null;
            rej(err);
          } else if (typeof up.completeReject === 'function') {
            const rej = up.completeReject;
            up.completeResolve = null;
            up.completeReject = null;
            rej(err);
          } else {
            this._showSessionToast(`Host đã hủy tải lên: ${up.name}`);
          }
        } else if (this._activeDownload && this._activeDownload.transferId === tid) {
          const dl = this._activeDownload;
          this._clearTransferTimeout(dl);
          dl.cancelled = true;
          dl.chunks.length = 0;
          this._activeDownload = null;
          this._showSessionToast('Tác vụ tải về đã bị hủy bởi Host');
          this._updateTransferProgressUI(true);
          this._processNextTransfer();
        }
        break;
      }

      default:
        break;
    }
  }

  _handleFileBinaryMessage(arrayBuffer) {
    if (!(arrayBuffer instanceof ArrayBuffer) || arrayBuffer.byteLength < 16) return;
    const dl = this._activeDownload;
    if (!dl || dl.cancelled) return;

    const view = new Uint8Array(arrayBuffer);
    let tid = '';
    for (let i = 0; i < 16; i += 1) {
      tid += String.fromCharCode(view[i]);
    }
    if (tid !== dl.transferId) return;

    const payload = view.slice(16);
    if (payload.byteLength > 0) {
      const nextReceived = dl.received + payload.byteLength;
      if ((dl.size > 0 && nextReceived > dl.size) || nextReceived > dl.maxBytes) {
        this._clearTransferTimeout(dl);
        dl.cancelled = true;
        dl.chunks.length = 0;
        this._activeDownload = null;
        if (this.webrtc && this.webrtc.isFileChannelOpen()) {
          this.webrtc.sendFileJson({ type: 'transfer_cancel', transfer_id: dl.transferId });
        }
        const reason =
          nextReceived > dl.maxBytes
            ? `vượt giới hạn RAM trình duyệt (${formatBytes(dl.maxBytes)})`
            : 'dữ liệu vượt kích thước khai báo';
        this._showSessionToast(`Đã hủy tải về "${dl.name}" — ${reason}`);
        this._updateTransferProgressUI(true);
        this._processNextTransfer();
        return;
      }
      dl.chunks.push(payload);
      dl.received = nextReceived;
    }
    this._armDownloadTimeout(dl);
    this._updateTransferProgressUI(false);
  }

  _renderFileManager() {
    if (!this.fileManagerModal) return;

    this._renderFmRoots();

    if (this._fmLoading) {
      const loadingPath = this._fmRequestedPath || this._fmCurrentPath || this._fmDefaultDir || '';
      this.fmCurrentPathEl.textContent = loadingPath || 'Đang tải...';
      this.fmCurrentPathEl.title = loadingPath;
    } else if (this._fmCurrentPath) {
      this.fmCurrentPathEl.textContent = this._fmCurrentPath;
      this.fmCurrentPathEl.title = this._fmCurrentPath;
    } else if (this._fmError) {
      const failedPath = this._fmRequestedPath || this._fmDefaultDir || '';
      this.fmCurrentPathEl.textContent = failedPath || 'Không thể mở thư mục';
      this.fmCurrentPathEl.title = failedPath;
    } else if (this.webrtc && this.webrtc.isFileChannelOpen()) {
      this.fmCurrentPathEl.textContent = this._fileTransferEnabled ? 'Đang tải...' : 'Đã tắt bởi Host';
      this.fmCurrentPathEl.title = '';
    } else {
      this.fmCurrentPathEl.textContent = 'Đang chờ kênh truyền file...';
      this.fmCurrentPathEl.title = '';
    }

    this._updateFileManagerControls();
    this._renderFmList();
    this._updateTransferProgressUI(true);
    this._scheduleViewportLayout();
  }

  _renderFmRoots() {
    this.fmRootsBar.textContent = '';
    if (!Array.isArray(this._fmRoots) || this._fmRoots.length === 0) return;

    const activeNorm = normalizePathForCompare(this._fmCurrentPath);
    for (const root of this._fmRoots) {
      if (!root || typeof root.path !== 'string') continue;
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'fm-root-chip';
      if (activeNorm && normalizePathForCompare(root.path) === activeNorm) {
        chip.classList.add('is-active');
      }
      chip.textContent = String(root.label || root.path);
      chip.title = root.path;
      chip.addEventListener('click', () => {
        this._requestFsList(root.path);
      });
      this.fmRootsBar.appendChild(chip);
    }
  }

  _renderFmList() {
    this.fmList.textContent = '';

    const makeStateBox = (text, isError = false, withRetry = false) => {
      const box = document.createElement('div');
      box.className = isError ? 'fm-state-box is-error' : 'fm-state-box';
      const p = document.createElement('div');
      p.textContent = text;
      box.appendChild(p);
      if (withRetry) {
        const retryBtn = document.createElement('button');
        retryBtn.type = 'button';
        retryBtn.className = 'fm-btn';
        retryBtn.textContent = 'Thử lại';
        retryBtn.addEventListener('click', () => {
          this._requestFsList(
            this._fmRequestedPath || this._fmCurrentPath || this._fmDefaultDir || '',
          );
        });
        box.appendChild(retryBtn);
      }
      this.fmList.appendChild(box);
    };

    if (!this.webrtc || !this.webrtc.isFileChannelOpen()) {
      makeStateBox('Đang mở kênh truyền file P2P...');
      return;
    }

    if (!this._fileTransferEnabled) {
      makeStateBox('Host đã tắt tính năng truyền file.');
      return;
    }

    if (this._fmLoading) {
      makeStateBox('Đang tải danh sách thư mục...');
      return;
    }

    if (this._fmError) {
      makeStateBox(this._fmError, true, true);
      return;
    }

    if (!Array.isArray(this._fmEntries) || this._fmEntries.length === 0) {
      makeStateBox('Thư mục trống. Kéo thả file vào đây hoặc bấm "⬆ Tải lên Host".');
      return;
    }

    for (const entry of this._fmEntries) {
      if (!entry || typeof entry.name !== 'string' || typeof entry.path !== 'string') continue;

      if (entry.is_dir) {
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'fm-row fm-row-dir';
        row.setAttribute('role', 'listitem');
        row.title = entry.path;

        const icon = document.createElement('span');
        icon.className = 'fm-row-icon';
        icon.setAttribute('aria-hidden', 'true');
        icon.textContent = '📁';

        const main = document.createElement('div');
        main.className = 'fm-row-main';
        const nameEl = document.createElement('div');
        nameEl.className = 'fm-row-name';
        nameEl.textContent = entry.name;
        main.appendChild(nameEl);

        const dateStr = formatShortDate(entry.mtime);
        if (dateStr) {
          const metaEl = document.createElement('div');
          metaEl.className = 'fm-row-meta';
          metaEl.textContent = dateStr;
          main.appendChild(metaEl);
        }

        const chev = document.createElement('span');
        chev.className = 'fm-row-chevron';
        chev.setAttribute('aria-hidden', 'true');
        chev.textContent = '›';

        row.append(icon, main, chev);
        row.addEventListener('click', () => {
          this._requestFsList(entry.path);
        });
        this.fmList.appendChild(row);
      } else {
        const row = document.createElement('div');
        row.className = 'fm-row fm-row-file';
        row.setAttribute('role', 'listitem');
        row.title = entry.path;

        const icon = document.createElement('span');
        icon.className = 'fm-row-icon';
        icon.setAttribute('aria-hidden', 'true');
        icon.textContent = '📄';

        const main = document.createElement('div');
        main.className = 'fm-row-main';
        const nameEl = document.createElement('div');
        nameEl.className = 'fm-row-name';
        nameEl.textContent = entry.name;

        const metaParts = [formatBytes(entry.size)];
        const dateStr = formatShortDate(entry.mtime);
        if (dateStr) metaParts.push(dateStr);
        const metaEl = document.createElement('div');
        metaEl.className = 'fm-row-meta';
        metaEl.textContent = metaParts.join(' • ');
        main.append(nameEl, metaEl);

        const dlBtn = document.createElement('button');
        dlBtn.type = 'button';
        dlBtn.className = 'fm-download-btn';
        dlBtn.textContent = '⬇ Tải về';
        dlBtn.title = `Tải ${entry.name} về thiết bị này`;
        dlBtn.addEventListener('click', (event) => {
          event.stopPropagation();
          this._startDownload(entry);
        });

        row.append(icon, main, dlBtn);
        this.fmList.appendChild(row);
      }
    }

    if (this._fmTruncated) {
      const note = document.createElement('div');
      note.className = 'fm-list-note';
      note.textContent = 'Danh sách quá dài — chỉ hiển thị một phần các mục.';
      this.fmList.appendChild(note);
    }
  }

  _enqueueUploads(files) {
    if (!this.webrtc || !this.webrtc.isFileChannelOpen()) {
      this._showSessionToast('Kênh truyền file chưa sẵn sàng');
      return;
    }
    if (!this._fileTransferEnabled) {
      this._showSessionToast('Host đã tắt tính năng truyền file');
      return;
    }

    const targetDir = this._fmCurrentPath || this._fmDefaultDir || '';
    let added = 0;
    for (const file of files) {
      if (!file) continue;
      if (this._maxFileBytes > 0 && file.size > this._maxFileBytes) {
        this._showSessionToast(
          `Bỏ qua "${file.name}" — vượt giới hạn ${formatBytes(this._maxFileBytes)}`,
        );
        continue;
      }
      this._uploadQueue.push({ file, targetDir });
      added += 1;
    }

    if (added > 0) {
      this._updateTransferProgressUI(true);
      this._processNextTransfer();
    }
  }

  _processNextTransfer() {
    if (this._activeUpload || this._activeDownload) return;
    if (this._uploadQueue.length === 0) {
      this._updateTransferProgressUI(true);
      return;
    }
    if (!this.webrtc || !this.webrtc.isFileChannelOpen() || !this._fileTransferEnabled) {
      this._uploadQueue.length = 0;
      this._updateTransferProgressUI(true);
      return;
    }

    const next = this._uploadQueue.shift();
    if (next) {
      this._runUploadTask(next.file, next.targetDir);
    }
  }

  _clearTransferTimeout(task) {
    if (task && task.timeoutId !== null && task.timeoutId !== undefined) {
      clearTimeout(task.timeoutId);
      task.timeoutId = null;
    }
  }

  _armDownloadTimeout(dl) {
    this._clearTransferTimeout(dl);
    dl.timeoutId = setTimeout(() => {
      if (this._activeDownload !== dl || dl.cancelled) return;
      dl.cancelled = true;
      dl.chunks.length = 0;
      this._activeDownload = null;
      if (this.webrtc && this.webrtc.isFileChannelOpen()) {
        this.webrtc.sendFileJson({ type: 'transfer_cancel', transfer_id: dl.transferId });
      }
      this._showSessionToast(`Quá thời gian chờ tải về: ${dl.name}`);
      this._updateTransferProgressUI(true);
      this._processNextTransfer();
    }, TRANSFER_TIMEOUT_MS);
  }

  async _runUploadTask(file, targetDir) {
    const webrtc = this.webrtc;
    if (!webrtc || !webrtc.isFileChannelOpen()) return;

    const tid = generateTransferId();
    const task = {
      transferId: tid,
      name: file.name,
      size: file.size,
      targetDir,
      sent: 0,
      startTime: performance.now(),
      cancelled: false,
      timeoutId: null,
      readyResolve: null,
      readyReject: null,
      completeResolve: null,
      completeReject: null,
    };
    this._activeUpload = task;
    this._updateTransferProgressUI(true);

    try {
      const readyPromise = new Promise((resolve, reject) => {
        task.readyResolve = resolve;
        task.readyReject = reject;
        task.timeoutId = setTimeout(() => {
          if (task.readyReject) {
            const rej = task.readyReject;
            task.readyResolve = null;
            task.readyReject = null;
            rej(new Error('Host không phản hồi upload_ready'));
          }
        }, TRANSFER_TIMEOUT_MS);
      });

      const started = webrtc.sendFileJson({
        type: 'upload_start',
        transfer_id: tid,
        name: file.name,
        size: file.size,
        target_dir: targetDir,
      });
      if (!started) {
        this._clearTransferTimeout(task);
        task.readyResolve = null;
        task.readyReject = null;
        throw new Error('Kênh truyền file đã đóng');
      }

      await readyPromise;
      if (task.cancelled || this.webrtc !== webrtc || !webrtc.isFileChannelOpen()) {
        throw Object.assign(new Error('Cancelled'), { isCancel: true });
      }

      for (let offset = 0; offset < file.size; offset += FILE_CHUNK_SIZE) {
        if (task.cancelled || this.webrtc !== webrtc || !webrtc.isFileChannelOpen()) {
          throw Object.assign(new Error('Cancelled'), { isCancel: true });
        }

        const end = Math.min(file.size, offset + FILE_CHUNK_SIZE);
        const buf = await file.slice(offset, end).arrayBuffer();
        if (task.cancelled || this.webrtc !== webrtc || !webrtc.isFileChannelOpen()) {
          throw Object.assign(new Error('Cancelled'), { isCancel: true });
        }

        const bufferReady = await webrtc.waitForFileBufferLow(
          FILE_BUFFER_HIGH_WATER,
          TRANSFER_TIMEOUT_MS,
          () => task.cancelled || this.webrtc !== webrtc,
        );
        if (!bufferReady || task.cancelled || this.webrtc !== webrtc || !webrtc.isFileChannelOpen()) {
          throw Object.assign(new Error('Cancelled'), { isCancel: true });
        }

        const ok = webrtc.sendFileChunk(tid, new Uint8Array(buf));
        if (!ok) {
          throw new Error('Không thể gửi mảnh dữ liệu file');
        }
        task.sent += buf.byteLength;
        this._updateTransferProgressUI(false);
      }

      if (task.cancelled || this.webrtc !== webrtc || !webrtc.isFileChannelOpen()) {
        throw Object.assign(new Error('Cancelled'), { isCancel: true });
      }

      this._updateTransferProgressUI(true);

      const completePromise = new Promise((resolve, reject) => {
        task.completeResolve = resolve;
        task.completeReject = reject;
        task.timeoutId = setTimeout(() => {
          if (task.completeReject) {
            const rej = task.completeReject;
            task.completeResolve = null;
            task.completeReject = null;
            rej(new Error('Host không xác nhận upload_complete'));
          }
        }, TRANSFER_TIMEOUT_MS);
      });

      const ended = webrtc.sendFileJson({
        type: 'upload_end',
        transfer_id: tid,
      });
      if (!ended) {
        this._clearTransferTimeout(task);
        task.completeResolve = null;
        task.completeReject = null;
        throw new Error('Không thể gửi tín hiệu kết thúc upload');
      }

      const result = await completePromise;
      const savedName = (result && result.saved_name) || file.name;
      this._showSessionToast(`Đã tải lên: ${savedName}`);

      if (
        this.fileManagerModal &&
        !this.fileManagerModal.hidden &&
        webrtc === this.webrtc &&
        webrtc.isFileChannelOpen() &&
        !this._fmLoading
      ) {
        const curNorm = normalizePathForCompare(this._fmCurrentPath);
        const targetNorm = normalizePathForCompare(targetDir);
        const resultDirNorm = normalizePathForCompare(result && result.dir);
        if (!targetNorm || curNorm === targetNorm || (resultDirNorm && curNorm === resultDirNorm)) {
          this._requestFsList(this._fmCurrentPath || targetDir || '');
        }
      }
    } catch (err) {
      if (err && err.isCancel) {
        if (err.fromHost) {
          this._showSessionToast(`Host đã hủy tải lên: ${file.name}`);
        }
      } else if (this.webrtc === webrtc) {
        if (webrtc.isFileChannelOpen()) {
          webrtc.sendFileJson({ type: 'transfer_cancel', transfer_id: tid });
        }
        this._showSessionToast(`Tải lên lỗi: ${(err && err.message) || 'Thất bại'}`);
      }
    } finally {
      this._clearTransferTimeout(task);
      task.readyResolve = null;
      task.readyReject = null;
      task.completeResolve = null;
      task.completeReject = null;
      if (this._activeUpload === task) {
        this._activeUpload = null;
      }
      this._updateTransferProgressUI(true);
      this._processNextTransfer();
    }
  }

  _getMaxBrowserDownloadBytes() {
    const isMobileOrCoarse =
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(max-width: 768px), (pointer: coarse)').matches;
    return isMobileOrCoarse
      ? MAX_BROWSER_DOWNLOAD_BYTES_MOBILE
      : MAX_BROWSER_DOWNLOAD_BYTES_DESKTOP;
  }

  _startDownload(entry) {
    if (!this.webrtc || !this.webrtc.isFileChannelOpen()) {
      this._showSessionToast('Kênh truyền file chưa sẵn sàng');
      return;
    }
    if (!this._fileTransferEnabled) {
      this._showSessionToast('Host đã tắt tính năng truyền file');
      return;
    }
    if (this._activeUpload || this._activeDownload) {
      this._showSessionToast('Đang có tác vụ truyền file khác, vui lòng chờ hoặc hủy.');
      return;
    }

    const fileSize = Math.max(0, Number(entry.size) || 0);
    const maxBytes = this._getMaxBrowserDownloadBytes();
    if (fileSize > maxBytes) {
      this._showSessionToast(
        `Không thể tải "${entry.name}" (${formatBytes(fileSize)}) — vượt giới hạn RAM trình duyệt (${formatBytes(maxBytes)})`,
      );
      return;
    }

    const tid = generateTransferId();
    const dl = {
      transferId: tid,
      path: entry.path,
      name: entry.name || 'download.bin',
      size: fileSize,
      maxBytes,
      received: 0,
      chunks: [],
      startTime: performance.now(),
      cancelled: false,
      started: false,
      timeoutId: null,
    };
    this._activeDownload = dl;
    this._armDownloadTimeout(dl);
    this._updateTransferProgressUI(true);

    const sent = this.webrtc.sendFileJson({
      type: 'download_request',
      transfer_id: tid,
      path: entry.path,
    });
    if (!sent) {
      this._clearTransferTimeout(dl);
      this._activeDownload = null;
      this._showSessionToast('Không thể gửi yêu cầu tải về.');
      this._updateTransferProgressUI(true);
    }
  }

  _cancelActiveTransfer() {
    if (this._activeUpload) {
      const up = this._activeUpload;
      up.cancelled = true;
      this._clearTransferTimeout(up);
      if (this.webrtc) {
        this.webrtc.wakeFileBufferWaiters();
        if (this.webrtc.isFileChannelOpen()) {
          this.webrtc.sendFileJson({ type: 'transfer_cancel', transfer_id: up.transferId });
        }
      }
      const err = Object.assign(new Error('Cancelled by user'), { isCancel: true });
      if (typeof up.readyReject === 'function') {
        const rej = up.readyReject;
        up.readyResolve = null;
        up.readyReject = null;
        rej(err);
      } else if (typeof up.completeReject === 'function') {
        const rej = up.completeReject;
        up.completeResolve = null;
        up.completeReject = null;
        rej(err);
      }
      this._showSessionToast(`Đã hủy tải lên: ${up.name}`);
      return;
    }

    if (this._activeDownload) {
      const dl = this._activeDownload;
      dl.cancelled = true;
      this._clearTransferTimeout(dl);
      dl.chunks.length = 0;
      this._activeDownload = null;
      if (this.webrtc && this.webrtc.isFileChannelOpen()) {
        this.webrtc.sendFileJson({ type: 'transfer_cancel', transfer_id: dl.transferId });
      }
      this._showSessionToast(`Đã hủy tải về: ${dl.name}`);
      this._updateTransferProgressUI(true);
      this._processNextTransfer();
    }
  }

  _abortAllTransfers(sendCancel = false) {
    this._uploadQueue.length = 0;

    if (this._activeUpload) {
      const up = this._activeUpload;
      up.cancelled = true;
      this._clearTransferTimeout(up);
      if (this.webrtc) {
        this.webrtc.wakeFileBufferWaiters();
        if (sendCancel && this.webrtc.isFileChannelOpen()) {
          this.webrtc.sendFileJson({ type: 'transfer_cancel', transfer_id: up.transferId });
        }
      }
      const err = Object.assign(new Error('Transfer aborted'), { isCancel: true });
      if (typeof up.readyReject === 'function') {
        const rej = up.readyReject;
        up.readyResolve = null;
        up.readyReject = null;
        rej(err);
      } else if (typeof up.completeReject === 'function') {
        const rej = up.completeReject;
        up.completeResolve = null;
        up.completeReject = null;
        rej(err);
      }
      this._activeUpload = null;
    }

    if (this._activeDownload) {
      const dl = this._activeDownload;
      dl.cancelled = true;
      this._clearTransferTimeout(dl);
      if (sendCancel && this.webrtc && this.webrtc.isFileChannelOpen()) {
        this.webrtc.sendFileJson({ type: 'transfer_cancel', transfer_id: dl.transferId });
      }
      dl.chunks.length = 0;
      this._activeDownload = null;
    }
  }

  _updateTransferProgressUI(force = false) {
    if (!this.fmTransferBar) return;
    const active = this._activeUpload || this._activeDownload;
    if (!active) {
      const wasVisible = !this.fmTransferBar.hidden;
      this.fmTransferBar.hidden = true;
      this.fmProgressFill.style.width = '0%';
      this.fmTransferQueue.hidden = true;
      if (wasVisible) {
        this._scheduleViewportLayout();
      }
      return;
    }

    const now = performance.now();
    if (!force && now - this._lastProgressRenderAt < PROGRESS_UPDATE_INTERVAL_MS) {
      return;
    }
    this._lastProgressRenderAt = now;

    const isUpload = active === this._activeUpload;
    const done = isUpload ? active.sent : active.received;
    const total = Math.max(0, active.size || 0);
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : done > 0 ? 100 : 0;
    const elapsedSec = Math.max(0.05, (now - active.startTime) / 1000);
    const speedMbps = done / (1024 * 1024) / elapsedSec;

    const wasHidden = this.fmTransferBar.hidden;
    this.fmTransferBar.hidden = false;
    this.fmTransferName.textContent = `${isUpload ? '⬆ Đang gửi' : '⬇ Đang tải'}: ${active.name}`;
    this.fmTransferName.title = active.name;

    if (this._uploadQueue.length > 0) {
      this.fmTransferQueue.textContent = `+${this._uploadQueue.length} chờ`;
      this.fmTransferQueue.hidden = false;
    } else {
      this.fmTransferQueue.hidden = true;
    }

    this.fmProgressFill.style.width = `${pct}%`;
    this.fmProgressTrack.setAttribute('aria-valuenow', String(pct));
    this.fmTransferDetail.textContent = `${formatBytes(done)} / ${formatBytes(total)} (${speedMbps.toFixed(2)} MB/s)`;
    this.fmTransferPct.textContent = `${pct}%`;

    if (wasHidden) {
      this._scheduleViewportLayout();
    }
  }

  _resetFileManagerState() {
    this._abortAllTransfers(false);
    this._fileTransferEnabled = true;
    this._fmDefaultDir = '';
    this._fmCurrentPath = '';
    this._fmRequestedPath = '';
    this._fmParentPath = null;
    this._fmRoots = [];
    this._fmEntries = [];
    this._fmTruncated = false;
    this._fmLoading = false;
    this._fmError = null;
    this._maxFileBytes = DEFAULT_MAX_FILE_BYTES;
    this._fmDragDepth = 0;

    if (this.fileUploadInput) this.fileUploadInput.value = '';
    if (this.fmRootsBar) this.fmRootsBar.textContent = '';
    if (this.fmList) this.fmList.textContent = '';
    if (this.fmCurrentPathEl) {
      this.fmCurrentPathEl.textContent = 'Đang chờ kết nối...';
      this.fmCurrentPathEl.title = '';
    }
    if (this.fmTransferBar) this.fmTransferBar.hidden = true;
    if (this.fmProgressFill) this.fmProgressFill.style.width = '0%';
    if (this.fmTransferQueue) this.fmTransferQueue.hidden = true;
    if (this.fileManagerModal) {
      this.fileManagerModal.classList.remove('is-drag-over');
      this.fileManagerModal.hidden = true;
    }
    if (this.fmDropOverlay) this.fmDropOverlay.hidden = true;
    if (this.filesToggleBtn) {
      this.filesToggleBtn.classList.remove('is-active');
      this.filesToggleBtn.setAttribute('aria-pressed', 'false');
    }
    this._updateFileManagerControls();
  }

  _showSessionToast(message) {
    if (this._toastTimer !== null) {
      clearTimeout(this._toastTimer);
    }
    this.sessionToast.textContent = message;
    this.sessionToast.hidden = false;
    this._layoutVisualViewport();
    this._toastTimer = setTimeout(() => {
      this.sessionToast.hidden = true;
      this._toastTimer = null;
    }, 2000);
  }

  _recordRecentDesk(deskId, authToken = undefined, hostName = undefined) {
    const existing = this.recentDesks.find((item) => item.id === deskId);
    const resolvedToken =
      authToken === undefined
        ? normalizeAuthToken(existing && existing.authToken)
        : normalizeAuthToken(authToken);
    const resolvedAlias = sanitizeAlias(existing && existing.alias);
    const incomingHostName = sanitizeAlias(hostName);
    const resolvedHostName = incomingHostName || sanitizeAlias(existing && existing.hostName);
    const filtered = this.recentDesks.filter((item) => item.id !== deskId);
    const nextEntry = { id: deskId, lastUsed: Date.now() };
    if (resolvedToken) {
      nextEntry.authToken = resolvedToken;
    }
    if (resolvedAlias) {
      nextEntry.alias = resolvedAlias;
    }
    if (resolvedHostName) {
      nextEntry.hostName = resolvedHostName;
    }
    filtered.unshift(nextEntry);
    this.recentDesks = filtered.slice(0, MAX_RECENT_DESKS);
    saveRecentDesks(this.recentDesks);
    this._renderRecentDesks();
  }

  _removeRecentDesk(deskId) {
    if (this._editingAliasDeskId === deskId) {
      this._editingAliasDeskId = null;
    }
    this._hostOnlineMap.delete(deskId);
    this.recentDesks = this.recentDesks.filter((item) => item.id !== deskId);
    saveRecentDesks(this.recentDesks);
    this._renderRecentDesks();
    this._updateSavedTokenUI();
  }

  _renderRecentDesks() {
    const count = this.recentDesks.length;
    this.recentCountBadge.textContent = String(count);
    this.clearRecentBtn.hidden = count === 0;
    this.recentEmpty.hidden = count > 0;
    this.recentDesksList.hidden = count === 0;

    this.recentDesksList.textContent = '';

    for (const entry of this.recentDesks) {
      const isEditing = this._editingAliasDeskId === entry.id;
      const displayName = sanitizeAlias(entry.alias) || sanitizeAlias(entry.hostName) || '';
      const hasName = Boolean(displayName);
      const isOnline = this._hostOnlineMap.get(entry.id) === true;

      const card = document.createElement('div');
      card.className = isEditing ? 'recent-item is-editing' : 'recent-item';
      card.setAttribute('role', 'listitem');
      card.tabIndex = isEditing ? -1 : 0;
      card.title = hasName
        ? `Connect to ${displayName} (${formatDeskId(entry.id)})`
        : `Connect to ${formatDeskId(entry.id)}`;

      if (isEditing) {
        const form = document.createElement('div');
        form.className = 'recent-alias-form';
        const stop = (event) => event.stopPropagation();
        form.addEventListener('click', stop);
        form.addEventListener('mousedown', stop);

        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'recent-alias-input';
        input.maxLength = 64;
        input.placeholder = 'Ví dụ: nuc onyx, lap...';
        input.value = entry.alias || entry.hostName || '';
        input.setAttribute('aria-label', `Tên gợi nhớ cho ${formatDeskId(entry.id)}`);

        input.addEventListener('keydown', (event) => {
          event.stopPropagation();
          if (event.key === 'Enter') {
            event.preventDefault();
            this._setRecentDeskAlias(entry.id, input.value);
          } else if (event.key === 'Escape') {
            event.preventDefault();
            this._editingAliasDeskId = null;
            this._renderRecentDesks();
          }
        });

        const btns = document.createElement('div');
        btns.className = 'recent-alias-btns';

        const saveBtn = document.createElement('button');
        saveBtn.type = 'button';
        saveBtn.className = 'recent-alias-save-btn';
        saveBtn.textContent = 'Lưu';
        saveBtn.addEventListener('click', (event) => {
          event.stopPropagation();
          this._setRecentDeskAlias(entry.id, input.value);
        });

        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'recent-alias-cancel-btn';
        cancelBtn.textContent = 'Hủy';
        cancelBtn.addEventListener('click', (event) => {
          event.stopPropagation();
          this._editingAliasDeskId = null;
          this._renderRecentDesks();
        });

        btns.append(saveBtn, cancelBtn);
        form.append(input, btns);

        const subId = document.createElement('div');
        subId.className = 'recent-item-subid';
        subId.textContent = formatDeskId(entry.id);

        card.append(form, subId);
        this.recentDesksList.appendChild(card);
        input.focus();
        input.select();
        continue;
      }

      const titleRow = document.createElement('div');
      titleRow.className = 'recent-item-title';

      const statusDot = document.createElement('span');
      statusDot.className = isOnline
        ? 'recent-status-dot is-online'
        : 'recent-status-dot is-offline';
      statusDot.title = isOnline ? 'Trực tuyến (Online)' : 'Ngoại tuyến (Offline)';
      statusDot.setAttribute('aria-label', isOnline ? 'Online' : 'Offline');

      const titleText = document.createElement('span');
      titleText.className = hasName
        ? 'recent-item-title-text'
        : 'recent-item-title-text is-mono';
      titleText.textContent = hasName ? displayName : formatDeskId(entry.id);

      titleRow.append(statusDot, titleText);

      const metaSpan = document.createElement('div');
      metaSpan.className = 'recent-item-meta';
      const timeSpan = document.createElement('span');
      timeSpan.textContent = formatRelativeTime(entry.lastUsed);
      metaSpan.appendChild(timeSpan);
      if (entry.authToken) {
        const authBadge = document.createElement('span');
        authBadge.className = 'recent-auth-badge';
        authBadge.title = 'Tự động đăng nhập không cần chờ Accept';
        authBadge.textContent = '🔑 Tự động vào';
        metaSpan.appendChild(authBadge);
      }

      const actions = document.createElement('div');
      actions.className = 'recent-actions';

      const editBtn = document.createElement('button');
      editBtn.type = 'button';
      editBtn.className = 'recent-edit-btn';
      editBtn.title = 'Đổi tên gợi nhớ (Alias)';
      editBtn.setAttribute('aria-label', `Đổi tên gợi nhớ cho ${formatDeskId(entry.id)}`);
      editBtn.textContent = '✎';
      editBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        this._editingAliasDeskId = entry.id;
        this._renderRecentDesks();
      });

      const removeBtn = document.createElement('button');
      removeBtn.type = 'button';
      removeBtn.className = 'recent-remove-btn';
      removeBtn.setAttribute('aria-label', `Remove ${formatDeskId(entry.id)} from recent desks`);
      removeBtn.title = 'Remove';
      removeBtn.innerHTML =
        '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>';
      removeBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        this._removeRecentDesk(entry.id);
      });

      actions.append(editBtn, removeBtn);

      const activate = () => {
        const prevDeskId = stripNonDigits(this.deskIdInput.value);
        this.deskIdInput.value = formatDeskId(entry.id);
        this.deskIdInput.classList.remove('is-invalid');
        if (prevDeskId !== entry.id) {
          this.passwordInput.value = '';
        }
        this._updateClearDeskIdBtn();
        this._updateSavedTokenUI();
        this.startConnection();
      };

      card.addEventListener('click', activate);
      card.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          activate();
        }
      });

      if (hasName) {
        const subId = document.createElement('div');
        subId.className = 'recent-item-subid';
        subId.textContent = formatDeskId(entry.id);
        card.append(titleRow, subId, metaSpan, actions);
      } else {
        card.append(titleRow, metaSpan, actions);
      }
      this.recentDesksList.appendChild(card);
    }
  }
}

document.addEventListener('DOMContentLoaded', () => {
  window.__webdeskApp = new WebDeskApp();
});
