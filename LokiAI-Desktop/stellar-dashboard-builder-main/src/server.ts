import "./lib/error-capture";

import process from "node:process";

import { getConfiguredApiOrigin } from "./lib/config.server";
import { consumeLastCapturedError } from "./lib/error-capture";
import { renderErrorPage } from "./lib/error-page";

type ServerEntry = {
  fetch: (request: Request, env: unknown, ctx: unknown) => Promise<Response> | Response;
};

let serverEntryPromise: Promise<ServerEntry> | undefined;

async function getServerEntry(): Promise<ServerEntry> {
  if (!serverEntryPromise) {
    serverEntryPromise = import("@tanstack/react-start/server-entry").then(
      (m) => (m.default ?? m) as ServerEntry,
    );
  }
  return serverEntryPromise;
}

// h3 swallows in-handler throws into a normal 500 Response with body
// {"unhandled":true,"message":"HTTPError"} — try/catch alone never fires for those.
async function normalizeCatastrophicSsrResponse(response: Response): Promise<Response> {
  if (response.status < 500) return response;
  const contentType = response.headers.get("content-type") ?? "";
  if (!contentType.includes("application/json")) return response;

  const body = await response.clone().text();
  if (!body.includes('"unhandled":true') || !body.includes('"message":"HTTPError"')) {
    return response;
  }

  console.error(consumeLastCapturedError() ?? new Error(`h3 swallowed SSR error: ${body}`));
  return new Response(renderErrorPage(), {
    status: 500,
    headers: { "content-type": "text/html; charset=utf-8" },
  });
}

// Applied to every response this server sends — the dashboard is the page
// a browser actually renders, so it needs the same header set the backend
// API applies to its own responses (see LokiAI-backend/main.py). The CSP
// is production-only: Vite's dev server injects its own HMR client script
// and eval-based transforms that a strict script-src would break, and dev
// is never the surface this hardening is protecting.
function withSecurityHeaders(response: Response): Response {
  response.headers.set("X-Content-Type-Options", "nosniff");
  // SAMEORIGIN (not DENY): the workspace's own Preview panel iframes pages
  // from this same app (e.g. /android-app) as a legitimate in-product
  // feature. DENY blocked that too, not just third-party embedding — the
  // real threat this header defends against is an attacker's site framing
  // ours for clickjacking, which SAMEORIGIN still fully blocks.
  response.headers.set("X-Frame-Options", "SAMEORIGIN");
  response.headers.set("X-XSS-Protection", "1; mode=block");
  response.headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
  if (import.meta.env.PROD) {
    response.headers.set("Content-Security-Policy", getCspHeaderValue());
  }
  return response;
}

// script-src needs 'unsafe-inline': TanStack Start's own SSR hydration
// bootstrap ("$tsr-stream-barrier") is an inline <script> that embeds a
// live per-request timestamp, so it's a different script body on every
// single load — a static sha256 hash allowlist can't cover it, and this
// Vinxi/TanStack Start version has no wired-up per-request CSP nonce. This
// script is framework-trusted (not attacker-controlled), and the app never
// uses dangerouslySetInnerHTML, so React's own escaping still covers any
// real user content. Job 3 originally shipped this without 'unsafe-inline'
// but never tested an actual production build (npm run dev never applies
// CSP), so the break went unnoticed until the first real Vercel deploy.
// connect-src allows the backend API — without it every fetch() to
// LokiAI-backend would be silently blocked by CSP, not CORS. Include the
// same normalized build origin used by the browser client so an HTTP staging
// API is permitted without hard-coding any deployment's hostname.
function getCspHeaderValue(): string {
  const configuredApiOrigin = getConfiguredApiOrigin();
  return (
    "default-src 'self'; " +
    "script-src 'self' 'unsafe-inline'; " +
    "style-src 'self' 'unsafe-inline'; " +
    "img-src 'self' data: https:; " +
    "font-src 'self' data:; " +
    `connect-src 'self' http://localhost:8000 https: ${configuredApiOrigin}; ` +
    "frame-src 'self' https:; " +
    "frame-ancestors 'self'"
  );
}

const BUILD_SHA_PATTERN = /^[0-9a-fA-F]{40}$/;
const ISO_8601_PATTERN =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;
const CONTROL_CHARACTERS_PATTERN = /[\u0000-\u001f\u007f]/;
const MAX_ENVIRONMENT_LENGTH = 256;
const MAX_BUILD_TIMESTAMP_LENGTH = 128;

// Deploy environment values are deliberately read at request time. On
// Cloudflare Workers, module-scope process.env reads can resolve before the
// request's bindings exist. Build-time Vite stamps are only fallbacks.
function firstDeployValue(names: string[]): string | undefined {
  for (const name of names) {
    const value = process.env[name]?.trim();
    if (value) return value;
  }
  return undefined;
}

function validBuildTimestamp(value: string | undefined): string | undefined {
  const timestamp = value?.trim();
  if (
    !timestamp ||
    timestamp.length > MAX_BUILD_TIMESTAMP_LENGTH ||
    !ISO_8601_PATTERN.test(timestamp) ||
    !Number.isFinite(Date.parse(timestamp))
  ) {
    return undefined;
  }
  return timestamp;
}

function versionJson(body: Record<string, string>, status: number): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json",
      "cache-control": "no-store",
    },
  });
}

function runningBuildResponse(): Response {
  const shaValue =
    firstDeployValue([
      "LOKIAI_BUILD_SHA",
      "VERCEL_GIT_COMMIT_SHA",
      "RENDER_GIT_COMMIT",
      "GITHUB_SHA",
    ]) ?? (import.meta.env.VITE_BUILD_COMMIT as string | undefined)?.trim();
  const environment =
    firstDeployValue(["SYLVIE_ENVIRONMENT"]) ??
    (import.meta.env.VITE_BUILD_ENVIRONMENT as string | undefined)?.trim();
  const timestampValue =
    firstDeployValue(["LOKIAI_BUILD_TIMESTAMP"]) ??
    (import.meta.env.VITE_BUILD_TIMESTAMP as string | undefined);

  if (
    !shaValue ||
    !BUILD_SHA_PATTERN.test(shaValue) ||
    !environment ||
    environment.length > MAX_ENVIRONMENT_LENGTH ||
    CONTROL_CHARACTERS_PATTERN.test(environment)
  ) {
    // Never replace missing deploy identity with "unknown", a guessed
    // environment, or other values that could be mistaken for the live build.
    return versionJson({ error: "Running build identity is not configured." }, 503);
  }

  const body: Record<string, string> = {
    sha: shaValue.toLowerCase(),
    environment,
  };
  const builtAt = validBuildTimestamp(timestampValue);
  if (builtAt) body.built_at = builtAt;
  return versionJson(body, 200);
}

const SYLVIE_OWNERSHIP_PATH = "/.well-known/sylvie-verification";

function sylvieOwnershipResponse(pathname: string): Response | undefined {
  if (
    pathname !== SYLVIE_OWNERSHIP_PATH &&
    !pathname.startsWith(`${SYLVIE_OWNERSHIP_PATH}/`)
  ) {
    return undefined;
  }

  const notFound = () =>
    new Response("Not Found", {
      status: 404,
      headers: {
        "content-type": "text/plain; charset=utf-8",
        "cache-control": "no-store",
      },
    });

  // URL.pathname retains percent escapes, so decode exactly one segment here.
  // Missing values, extra segments, and malformed escapes all receive the same
  // fixed response rather than reflecting untrusted path input.
  const encodedChallenge = pathname.slice(SYLVIE_OWNERSHIP_PATH.length + 1);
  if (!encodedChallenge || encodedChallenge.includes("/")) return notFound();

  let challenge: string;
  try {
    challenge = decodeURIComponent(encodedChallenge);
  } catch {
    return notFound();
  }

  // An encoded slash would make the decoded value span multiple path segments.
  if (!challenge || challenge.includes("/")) return notFound();

  // Read deploy configuration at request time, matching the backend's
  // comma-splitting, trimming, and empty-entry behavior.
  const challenges = new Set(
    (process.env.SYLVIE_OWNERSHIP_CHALLENGES ?? "")
      .split(",")
      .map((item) => item.trim())
      .filter((item) => item.length > 0),
  );
  if (!challenges.has(challenge)) return notFound();

  return new Response(challenge, {
    status: 200,
    headers: {
      "content-type": "text/plain; charset=utf-8",
      "cache-control": "no-store",
    },
  });
}

export default {
  async fetch(request: Request, env: unknown, ctx: unknown) {
    try {
      const pathname = new URL(request.url).pathname;
      if (request.method === "GET") {
        // Public metadata and ownership endpoints must not pass through SPA/auth
        // handling, which can otherwise turn them into redirects or a 406.
        if (pathname === "/version") {
          return withSecurityHeaders(runningBuildResponse());
        }

        const ownershipResponse = sylvieOwnershipResponse(pathname);
        if (ownershipResponse) {
          return withSecurityHeaders(ownershipResponse);
        }
      }

      const handler = await getServerEntry();
      const response = await handler.fetch(request, env, ctx);
      return withSecurityHeaders(await normalizeCatastrophicSsrResponse(response));
    } catch (error) {
      console.error(error);
      return withSecurityHeaders(new Response(renderErrorPage(), {
        status: 500,
        headers: { "content-type": "text/html; charset=utf-8" },
      }));
    }
  },
};
