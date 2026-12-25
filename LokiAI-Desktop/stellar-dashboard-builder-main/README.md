# LokiAI Dashboard

The web control plane for LokiAI: pair devices via QR code, chat with an AI assistant to pick a model that fits your phone, and deploy it — all backed by real data from the [LokiAI backend](../../LokiAI-backend).

Built with TanStack Start, React 19, Tailwind CSS, and shadcn/ui.

## Setup

```bash
npm install        # or: bun install
npm run dev         # http://localhost:8080
```

Local development retains `https://lokiai-uznh.onrender.com` as the compatibility default when no API origin is configured. Set `VITE_LOKIAI_API_URL` before starting or building the app if local development should use a different backend.

## API configuration

`VITE_LOKIAI_API_URL` is the dashboard's public, non-secret backend API origin. Configure it in each deployment's environment before building:

| Deployment | Required value |
|---|---|
| Production | `https://lokiai-uznh.onrender.com` |
| Preview/staging | The actual staging backend API origin, not the production value |

`vite.config.ts` validates the value and injects it into the browser build; `src/lib/lokiai-api.ts` uses it as the deployment default for authentication and every other backend request. The value must be an absolute HTTP(S) origin without embedded credentials, a query string, or a fragment. Because it is compiled into the public browser bundle, never put secrets in it.

Production and local-development builds retain the production URL as a compatibility fallback, but production deployments must still set the variable explicitly. Preview builds (`VERCEL_ENV=preview`) and staging builds (`SYLVIE_ENVIRONMENT=staging`) fail when it is missing, preventing a staging dashboard from silently falling back to production.

For production builds, the dashboard server uses the same normalized build value when emitting `Content-Security-Policy`: the configured API origin is included explicitly in `connect-src` alongside the existing sources. This is necessary when a staging deployment uses an `http://` API origin, because the existing `https:` source does not cover it. The CSP comes from deployment configuration, not from a browser override.

Changing `VITE_LOKIAI_API_URL` requires a new build and deployment; updating the environment setting alone changes neither an already-built bundle nor the CSP header it serves.

An explicit browser override saved in `localStorage` under `lokiai_backend_url` still takes precedence over the deployment default in `backendUrl()`. This override is browser-specific and is not deployment configuration, and it does not change the CSP. When no nonempty override exists, the configured deployment origin is used.

### Verify a deployment

1. Build and deploy with the appropriate `VITE_LOKIAI_API_URL` for that environment.
2. Open the dashboard in a fresh or incognito browser profile that has no `lokiai_backend_url` override. Do not create an override as part of this check.
3. Inspect the `Content-Security-Policy` header on a deployed dashboard response. Its `connect-src` directive must contain the exact normalized `VITE_LOKIAI_API_URL` origin: the staging origin on staging, including its `http://` scheme when configured, and `https://lokiai-uznh.onrender.com` on production.
4. Sign in with browser developer tools open. Confirm that the boot-time `POST /auth/refresh` request and the sign-in requests (`POST /auth/login`, or the registration/OTP requests when used) target the intended backend origin.
5. Repeat the response-header and fresh-browser sign-in checks for both staging and production. Staging must target its own staging backend, and production must still target `https://lokiai-uznh.onrender.com`. A browser with a previously saved override does not verify the deployment default.

## Scripts

| Command | Purpose |
|---|---|
| `npm run dev` | Start the Vite dev server |
| `npm run build` | Production build |
| `npm run preview` | Preview the production build locally |
| `npm run lint` | ESLint |
| `npm run format` | Prettier |

## Structure

```
src/
├── routes/          File-based routes (TanStack Router) — login, devices, models, monitor, etc.
├── components/       UI components (shadcn/ui primitives + workspace panels)
└── lib/
    └── lokiai-api.ts  Typed client for the backend API, auth token handling, silent refresh
```

## Auth model

The access token is held in memory only (never `localStorage`); the refresh token lives in an httpOnly cookie set by the backend. On every page load, `ensureAuthReady()` silently exchanges the refresh cookie for a fresh access token before any route renders — so a signed-in user doesn't bounce through `/login` on reload. A mid-session `401` triggers one silent refresh-and-retry automatically.

## Pages

- `/login`, `/forgot-password`, `/reset-password` — auth flows
- `/` — workspace (chat panel, terminal, files, preview, background tasks)
- `/devices` — paired devices, Add Device (QR pairing)
- `/models` — model search + manual upload
- `/monitor` — live system status
