import process from "node:process";

// Server-only config. The .server.ts suffix prevents Vite from bundling
// this file into the client — values here never reach the browser.
//
// On Cloudflare Workers, env binds at REQUEST time. Module-scope reads
// (e.g. `const x = process.env.X`) resolve to undefined — always read
// process.env INSIDE a function or handler.
//
// When to use which env-access pattern:
//   - .server.ts module (this file): server-only helpers reused across
//     handlers. Wrap reads in a function so they run per-request.
//   - inline process.env inside a createServerFn handler: one-off reads
//     not reused elsewhere.
//   - import.meta.env.VITE_FOO: PUBLIC config readable from both client
//     and server (analytics IDs, public URLs). Define in .env with the
//     VITE_ prefix. Never put secrets here — they ship to the browser.

const PRODUCTION_API_ORIGIN = "https://lokiai-uznh.onrender.com";
const API_ORIGIN_REQUIREMENT =
  "VITE_LOKIAI_API_URL must be an absolute HTTP(S) origin without credentials, a path, query, or fragment.";

/**
 * The deployment's public API origin, from the same build-time value used by
 * src/lib/lokiai-api.ts. Reading it inside the function keeps env access
 * request-safe; browser-specific localStorage overrides deliberately do not
 * affect this server-side deployment configuration.
 */
export function getConfiguredApiOrigin(): string {
  const configuredOrigin = (
    import.meta.env.VITE_LOKIAI_API_URL as string | undefined
  )?.trim();
  const normalizedValue = (
    configuredOrigin || PRODUCTION_API_ORIGIN
  ).replace(/\/+$/, "");

  let url: URL;
  try {
    url = new URL(normalizedValue);
  } catch {
    throw new Error(API_ORIGIN_REQUIREMENT);
  }

  if (
    (url.protocol !== "http:" && url.protocol !== "https:") ||
    url.username ||
    url.password ||
    url.pathname !== "/" ||
    url.search ||
    url.hash ||
    /[?#]/.test(normalizedValue)
  ) {
    throw new Error(API_ORIGIN_REQUIREMENT);
  }

  // URL.origin has no trailing slash and canonicalizes the hostname and port.
  return url.origin;
}

export function getServerConfig() {
  return {
    nodeEnv: process.env.NODE_ENV,
    // Add server-only values here, e.g.:
    //   databaseUrl: process.env.DATABASE_URL,
    //   stripeSecretKey: process.env.STRIPE_SECRET_KEY,
  };
}
