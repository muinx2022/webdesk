# WebDesk

Lightweight AnyDesk-style remote desktop over WebRTC:
- **Signaling Server** (`server/`): FastAPI + WebSocket signaling, 9-digit Desk ID registry, consent timeout, IP rate limiting, and static web viewer hosting.
- **Host Agent** (`host_agent/`): Screen capture + WebRTC media/DataChannel peer (`aiortc`, `mss`, `av`) running on the controlled machine.
- **Web Viewer** (`web/`): Browser UI served directly at `/` by the signaling server.

---

## 1. Setup

### Prerequisites
- Python **3.10+** (64-bit recommended)

### Create Virtual Environment & Install Dependencies (Windows PowerShell)

```powershell
cd D:\Projects\webdesk
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -r requirements-server.txt -r requirements-host.txt
```

> If you only want to run the signaling server on a VPS without the host agent, install only `requirements-server.txt`:
> ```bash
> python3 -m venv .venv
> .venv/bin/python -m pip install -U pip
> .venv/bin/python -m pip install -r requirements-server.txt
> ```

### Configuration

Copy `.env.example` to `.env` and adjust settings if needed:

```powershell
Copy-Item .env.example .env
```

Available environment variables (`server/config.py` loads `.env` automatically if present, with OS env vars taking precedence):

| Variable | Default | Description |
|---|---|---|
| `WEBDESK_HOST` | `0.0.0.0` | Bind address for Uvicorn |
| `WEBDESK_PORT` | `17890` | HTTP/WebSocket listening port |
| `WEBDESK_CONSENT_TIMEOUT` | `30` | Seconds before an unanswered connection request times out |
| `WEBDESK_RATE_LIMIT_MAX` | `10` | Max failed/invalid/wrong-password attempts per IP within the window |
| `WEBDESK_RATE_LIMIT_WINDOW` | `60` | Sliding rate-limit window in seconds |
| `WEBDESK_ICE_SERVERS` | `[{"urls":"stun:stun.l.google.com:19302"}]` | JSON array of WebRTC `RTCIceServer` objects |

---

## 2. Running the Signaling Server

Start with Uvicorn using the virtual environment interpreter:

```powershell
.\.venv\Scripts\python.exe -m uvicorn server.main:app --host 0.0.0.0 --port 17890
```

Or run the module directly (reads `WEBDESK_HOST` and `WEBDESK_PORT`):

```powershell
.\.venv\Scripts\python.exe -m server.main
```

Endpoints:
- Web Viewer UI: `http://localhost:17890/`
- WebSocket Signaling: `ws://localhost:17890/ws`
- ICE Config: `GET /api/ice-config`
- Health Check: `GET /api/health`

---

## 3. Running the Host Agent

On the Windows machine you want to control remotely:

```powershell
.\.venv\Scripts\python.exe -m host_agent --server ws://localhost:17890/ws
```

Useful CLI options:
- `--server <url>`: Signaling server WebSocket URL (e.g. `ws://localhost:17890/ws` or `wss://your-domain/ws`).
- `--headless`: Run in console mode without launching the Tkinter GUI.
- `--auto-accept`: Automatically accept incoming viewer connection requests.
- `--password <secret>`: Set an unattended access password (pass `""` to disable).
- `--quality low|balanced|high`: Set the initial stream quality preset (default: `balanced`).

Example (headless unattended mode):

```powershell
.\.venv\Scripts\python.exe -m host_agent --server ws://localhost:17890/ws --headless --auto-accept --password "your-secret" --quality balanced
```

> **Windows UAC / Elevated Windows Note:** Because Windows UIPI blocks standard-privilege processes from sending synthetic input (`SendInput`) into elevated windows (Task Manager, Admin PowerShell, UAC prompts), launch the host agent **as Administrator** if you need to interact with elevated applications.

---

## 4. LAN vs. Internet (HTTPS/WSS & TURN)

### Same LAN / Localhost
- The default Google STUN server (`stun:stun.l.google.com:19302`) or local host ICE candidates are sufficient.
- Point the host agent to `ws://<LAN_SERVER_IP>:17890/ws` and open `http://<LAN_SERVER_IP>:17890/` in the viewer browser.

### Over the Internet (Symmetric NAT / Strict Firewalls)
1. **Use HTTPS / WSS**: Browsers require a secure context (`https://` and `wss://`) for WebRTC and clipboard/fullscreen APIs over non-localhost origins. Put the FastAPI server behind a reverse proxy (Caddy, Nginx, or Cloudflare Tunnel) with TLS termination:
   - Proxy `/` and `/api/*` -> `http://127.0.0.1:17890`
   - Proxy `/ws` with WebSocket `Upgrade` headers -> `http://127.0.0.1:17890/ws`
   - Forward `X-Forwarded-For` from localhost (`127.0.0.1`) so per-IP rate limiting tracks real client IPs.
2. **Configure a TURN Server (e.g., coturn)**: Peer-to-peer STUN hole-punching fails across symmetric NATs or corporate firewalls. Deploy `coturn` on your VPS (ports `3478` UDP/TCP and `5349` TLS) and set `WEBDESK_ICE_SERVERS` in `.env`:

```env
WEBDESK_ICE_SERVERS=[{"urls":"stun:stun.l.google.com:19302"},{"urls":["turn:turn.yourdomain.com:3478","turns:turn.yourdomain.com:5349?transport=tcp"],"username":"webdesk","credential":"your-strong-turn-secret"}]
```

Because both the Host Agent and Web Viewer fetch ICE configuration dynamically from `/api/ice-config` (or use the configured TURN relay), updating `WEBDESK_ICE_SERVERS` and restarting the server applies to all peers automatically.

---

## 5. Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -v
```

---

## 6. All-in-One Standalone Windows `.exe` & System Tray

`WebDeskHost.exe` is an **All-in-One standalone executable** that bundles the **Host Agent**, the **Signaling Server** (FastAPI + Uvicorn), and the **Web Viewer UI** (`web/`). Double-clicking `WebDeskHost.exe` starts the built-in local server on port `17890` automatically (and auto-switches to the next free port if occupied by another app), connects the host agent to it, displays the LAN Web Viewer URL (`http://<LAN_IP>:17890`), and places a status icon in the Windows system tray.

### Running with System Tray & Built-in Server
- **1-Click Web Viewer**: Click **Open Browser** (or **Open Web Viewer (Browser)** in the tray menu) to open the viewer locally, or click **Copy Link** to share your `http://<LAN_IP>:17890` link with another device on the same LAN.
- **Built-in Server Toggle**: Uncheck **Run built-in local server** in the **WEB VIEWER ACCESS** card (or pass `--no-server`) when connecting to an external/VPS signaling server instead.
- **Clicking `X` (or `Hide to Tray`)** minimizes the window to the system tray instead of exiting, and pops a one-time tray notification.
- **Tray Menu Actions**:
  - **Open WebDesk** (default action / double-click): restores the host window.
  - **Open Web Viewer (Browser)**: opens `http://localhost:<port>` in your default browser.
  - **Copy Web Link (`http://<LAN_IP>:<port>`)**: copies the LAN viewer URL to the clipboard.
  - **Copy ID (`XXX XXX XXX`)**: copies the host's 9-digit Desk ID to the clipboard.
  - **Disconnect Session**: terminates an active remote control session (enabled only while a viewer is connected).
  - **Quit WebDesk**: cleanly shuts down active sessions, the host agent, the embedded server, and the tray icon.
- **Incoming Connection Prompts**: When the main window is hidden in the tray, incoming connection consent popups appear centered on-screen and trigger a tray toast notification.
- **Extra CLI Flags**:
  - `--start-minimized`: start directly in the system tray.
  - `--no-tray`: disable the system tray icon (closing `X` exits immediately).
  - `--no-server`: disable the built-in local signaling and web viewer server.
  - `--port <int>`: override the built-in server port (default: `17890`).
  - `--allow-multiple`: bypass the single-instance mutex guard.
- **Log File Location**: Rotating logs (`host.log`, 2 MB × 3 backups) are written to `%APPDATA%\WebDesk\host.log` (or `~/.webdesk/host.log` on non-Windows).

### Building `dist\WebDeskHost.exe`
Install server, host, and build dependencies, then run the PyInstaller build script:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-server.txt -r requirements-host.txt -r requirements-build.txt
.\.venv\Scripts\python.exe scripts\build_exe.py
```

This generates `assets\webdesk.ico`, compiles `WebDeskHost.spec` (single-file, windowed mode, no console, bundling `server/` and `web/`), and outputs:
- `D:\Projects\webdesk\dist\WebDeskHost.exe`

You can launch the standalone executable directly, customize the port, or start minimized in the tray:

```powershell
.\dist\WebDeskHost.exe --start-minimized
.\dist\WebDeskHost.exe --port 9000
.\dist\WebDeskHost.exe --no-server --server wss://your-domain/ws
```

---

## 7. Triển khai chạy qua Internet (VPS Linux + Cloudflare + Docker Compose)

Thư mục `deploy/` hỗ trợ sẵn **2 mô hình triển khai** tùy hạ tầng VPS của bạn:
- **7A**: VPS đã chạy sẵn **Cloudflare Zero Trust Tunnel (`cloudflared`)** — bind `127.0.0.1:8098`, không cần mở cổng `80`/`443` hay dựng Coturn, dùng **Cloudflare Realtime TURN** (miễn phí 1,000 GB/tháng).
- **7B**: VPS có **IP Public trực tiếp** — chạy script cài 1 lệnh `install-vps.sh` dựng đủ **WebDesk + Caddy HTTPS + Coturn TURN**.

---

### 7A. VPS chạy sẵn Cloudflare Zero Trust Tunnel (`cloudflared` → `localhost:8098` + Cloudflare Realtime TURN)

Phù hợp với VPS đang quản lý nhiều dịch vụ qua `cloudflared` (mặc định dùng cổng trống `127.0.0.1:8098` để không đụng các app đang chiếm `8091..8097`):

1. **Tạo file cấu hình `deploy/.env`**:
   ```bash
   git clone https://github.com/muinx2022/webdesk.git
   cd webdesk
   cp deploy/.env.vps.example deploy/.env
   ```
   Điền các biến tùy chọn trong `deploy/.env`:
   - `WEBDESK_LOCAL_PORT=8098` (đổi nếu `8098` đã có dịch vụ khác dùng)
   - `WEBDESK_CF_TURN_KEY_ID` và `WEBDESK_CF_TURN_API_TOKEN` (lấy từ **Cloudflare Dashboard → Calls / Realtime → TURN Keys**, miễn phí 1,000 GB/tháng để vượt NAT đối xứng/4G mà không cần mở cổng UDP trên VPS)
   - *(Hoặc bỏ trống 2 biến CF nếu bạn đã có sẵn TURN riêng và điền `WEBDESK_TURN_URLS` + `WEBDESK_TURN_SECRET`.)*

2. **Khởi chạy container**:
   ```bash
   docker compose -f deploy/docker-compose.tunnel.yml --env-file deploy/.env up -d --build
   ```
   Container chỉ bind nội bộ vào `127.0.0.1:8098` (không lộ trực tiếp ra Internet).

3. **Thêm Public Hostname trong Cloudflare Zero Trust Tunnel**:
   - **Subdomain/Domain**: `desk.tenmien.com`
   - **Service**: `HTTP` → `http://127.0.0.1:8098` (hoặc `http://localhost:8098`)
   - Cloudflare tự cấp HTTPS/WSS và chuyển tiếp WebSocket `/ws` tự động.

4. **Kết nối `WebDeskHost.exe` & Viewer**:
   - Trên Windows (`WebDeskHost.exe`): điền `https://desk.tenmien.com` (hoặc `wss://desk.tenmien.com/ws`) vào **Signaling Server URL**, bỏ chọn *Run built-in local server* nếu muốn chỉ dùng VPS, rồi bấm **Reconnect**.
   - Trên điện thoại 4G/5G hoặc máy tính khác: mở `https://desk.tenmien.com` và nhập **Desk ID**.

5. **Cập nhật & xem log (chế độ Tunnel)**:
   ```bash
   cd webdesk
   git pull
   docker compose -f deploy/docker-compose.tunnel.yml --env-file deploy/.env up -d --build
   docker compose -f deploy/docker-compose.tunnel.yml --env-file deploy/.env logs -f
   ```

---

### 7B. VPS có IP Public trực tiếp (`install-vps.sh`: Caddy HTTPS + Coturn TURN)

Thư mục `deploy/` đóng gói sẵn trọn bộ **WebDesk Signaling Server + Caddy HTTPS tự cấp SSL + Coturn TURN relay** (sinh credential HMAC động, chặn SSRF mạng nội bộ). Chỉ cần 1 VPS Ubuntu/Debian và 1 tên miền trên Cloudflare.

#### Bước 1: Trỏ DNS trên Cloudflare
Tạo bản ghi DNS cho tên miền bạn muốn dùng (ví dụ `desk.tenmien.com`):
- **Type**: `A`
- **Name**: `desk` (hoặc `@` nếu dùng tên miền gốc)
- **IPv4 address**: IP public của VPS
- **Proxy status**: **DNS only (Đám mây xám)** — bắt buộc tắt đám mây cam để Coturn UDP/TCP (`3478` và `49160-49200/udp`) đi thẳng vào VPS và Caddy tự gia hạn HTTPS.

#### Bước 2: Mở firewall ở bảng điều khiển Cloud (nếu có)
Nếu nhà cung cấp VPS có Cloud Firewall / Security Group bên ngoài (Oracle Cloud, AWS, Vultr, DigitalOcean...), mở các cổng Inbound:
- **TCP**: `80`, `443`, `3478`
- **UDP**: `443`, `3478`, `49160-49200`

*(Nếu VPS bật `ufw`, script cài đặt bên dưới sẽ tự mở các cổng này.)*

#### Bước 3: Clone repo và chạy script cài 1 lệnh
SSH vào VPS Ubuntu/Debian và chạy:

```bash
git clone https://github.com/muinx2022/webdesk.git
cd webdesk
sudo bash deploy/install-vps.sh desk.tenmien.com
```

Script sẽ tự động:
1. Chuẩn hóa tên miền và cài Docker Engine + Docker Compose plugin nếu VPS chưa có.
2. Tự dò `PUBLIC_IP`, sinh khóa bí mật `WEBDESK_TURN_SECRET` ngẫu nhiên (`openssl rand -hex 32`) vào `deploy/.env` (`chmod 600`; nếu chạy lại sẽ giữ nguyên secret cũ).
3. Mở các cổng trên `ufw` (nếu đang bật).
4. Build image Docker (`python:3.12-slim`, chỉ cài `requirements-server.txt`, chạy non-root user `webdesk`) và khởi chạy 3 container: `webdesk-server`, `webdesk-caddy`, `webdesk-coturn`.

#### Bước 4: Kết nối máy Windows (`WebDeskHost.exe`)
1. Mở `WebDeskHost.exe` trên máy tính Windows cần điều khiển.
2. (Tùy chọn) Bỏ chọn **Run built-in local server** nếu muốn chỉ kết nối ra VPS (hoặc chạy CLI với `--no-server`).
3. Điền vào ô **Signaling Server URL**: `https://desk.tenmien.com` (hoặc `wss://desk.tenmien.com/ws`).
4. Bấm **Reconnect** và ghi nhớ **Desk ID** 9 chữ số.

#### Bước 5: Điều khiển từ điện thoại 4G/5G hoặc máy tính khác
Mở trình duyệt tại `https://desk.tenmien.com`, nhập **Desk ID** (và mật khẩu nếu có) để kết nối qua HTTPS/WSS và TURN relay ngay cả sau NAT đối xứng.

#### Cập nhật & xem log trên VPS
```bash
cd webdesk
git pull
sudo bash deploy/install-vps.sh desk.tenmien.com

# Xem log trực tiếp của cả 3 dịch vụ
docker compose -f deploy/docker-compose.yml --env-file deploy/.env logs -f
```
