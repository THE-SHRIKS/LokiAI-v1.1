# LokiAI Backend

FastAPI service that pairs devices, searches Hugging Face for models that fit a phone's hardware, gets AI-generated recommendations from NVIDIA NIM, and orchestrates wireless model delivery over WebSocket. Stores zero model files — only URLs.

## Setup

```bash
python -m venv venv
./venv/Scripts/activate        # venv/bin/activate on macOS/Linux
pip install -r requirements.txt
cp .env.example .env           # fill in real values, see below
uvicorn main:app --host 0.0.0.0 --port 8000
```

`GET /health` should return `{"status": "ok", "timestamp": ...}` once running. Tables (`users`, `devices`, `models`, `deployments`, `pairing_tokens`, `password_reset_tokens`, `token_blacklist`) are created automatically on startup if they don't exist.

> **Windows note:** run without `--reload` during development. `uvicorn --reload` spawns a worker via Python's `multiprocessing` whose PID doesn't reliably show up in `netstat` or `Get-Process` — a stale worker can end up serving old code after an edit. Restart the process manually instead.

## Environment variables

See [`.env.example`](.env.example) for the full list. In short:

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string |
| `JWT_SECRET_KEY` | Signs access/refresh JWTs |
| `NVIDIA_API_KEY` | NVIDIA NIM API access (AI assistant) |
| `SMTP_*` | Sends OTP + password-reset emails |
| `CORS_ALLOWED_ORIGINS` | Allowlisted origins (comma-separated) |
| `DASHBOARD_URL` | Used to build links in outgoing emails |

Hugging Face Hub search/CDN calls are unauthenticated and need no API key.

### Optional SylvieAI dashboard page-session attestation

When configured, opening the signed-in dashboard triggers the fixed, authenticated `POST /sylvie/page-session/dashboard` endpoint. It returns immediately; the backend then signs the server-derived page context for `/` and verifies it with SylvieAI in a background task. Verification is limited to at most one attempt every five minutes per authenticated user.

The integration uses these server-only environment settings:

| Variable | Purpose |
|---|---|
| `SYLVIE_CONTROL_ORIGIN` | SylvieAI origin used for page-session verification |
| `SYLVIE_WORKSPACE_ID` | SylvieAI workspace containing the product |
| `SYLVIE_APP_ORIGIN` | Exact registered origin that serves the dashboard pages |
| `SYLVIE_PRODUCT_ID` | SylvieAI product identifier |
| `SYLVIE_ENVIRONMENT_ID` | SylvieAI environment identifier |
| `SYLVIE_ATTESTATION_KEY_ID` | Key id (`kid`) for the separate page-session attestation key |
| `SYLVIE_ATTESTATION_PRIVATE_KEY_PEM` | Server-only Ed25519 PKCS#8 PEM attestation private key |

For this integration, the backend derives a separate identity-hash key from `JWT_SECRET_KEY` using `HMAC-SHA-256(key=JWT_SECRET_KEY, message="sylvie-page-session-v1")`. That derived digest, never the raw JWT signing secret, keys the HMAC-SHA-256 hashes of the authenticated user id and session id. This domain separation requires no additional environment variable. The derived key is not the attestation signing key: only `SYLVIE_ATTESTATION_PRIVATE_KEY_PEM` signs the page-session context.

All required settings must be present and valid before anything is signed or sent. Incomplete or invalid configuration makes the endpoint a quiet no-op, and unsetting the attestation configuration is the operational kill switch. Keep the private key out of browser code, browser-exposed build variables, and the repository; neither a key nor a raw session token is sent to browser code. Upstream rejection, timeouts, malformed responses, and network failures are fail-open and never block or break the dashboard.

## API overview

| Area | Endpoints |
|---|---|
| Auth | `POST /auth/register`, `/auth/verify-otp`, `/auth/resend-otp`, `/auth/login`, `/auth/refresh`, `/auth/logout`, `/auth/me`, `/auth/forgot-password`, `/auth/reset-password` |
| Pairing | `POST /pairing/generate`, `POST /devices/pair` |
| Devices | `GET /devices`, `GET /devices/{id}`, `DELETE /devices/{id}` |
| Models | `POST /models/search`, `GET /models`, `POST /models/upload`, `GET /models/files/{filename}` |
| AI assistant | `POST /assistant/chat` — device-aware recommendations via Hugging Face search + NVIDIA NIM |
| Deployment | `POST /deployments`, `GET /deployments`, `GET /deployments/{id}`, `WS /ws/device/{device_id}` |
| APK delivery | `GET /install`, `GET /apk` |
| Ops | `GET /health`, `GET /monitor/status`, `GET /monitor/log` |

## Security

- Access tokens are short-lived (30 min); refresh tokens live in an httpOnly cookie and rotate on every use. Logout and rotation are backed by a real DB blacklist, not just client-side deletion.
- Rate limiting (`slowapi`) on auth and assistant endpoints.
- Explicit CORS allowlist (no wildcard origins), standard security headers on every response.
- Request bodies capped at 10MB (model uploads exempted).

## Model delivery

The backend never downloads or stores model files. It resolves a Hugging Face CDN URL and a `config.json`, pushes both to the paired phone over its WebSocket connection, and the phone downloads directly from Hugging Face. `.gguf` (chat) and `.tflite` (camera/voice) are the only formats served — matches the on-device runtimes the mobile app ships with.
