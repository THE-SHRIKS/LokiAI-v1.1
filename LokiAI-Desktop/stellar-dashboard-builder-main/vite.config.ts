// @lovable.dev/vite-tanstack-config already includes the following — do NOT add them manually
// or the app will break with duplicate plugins:
//   - tanstackStart, viteReact, tailwindcss, tsConfigPaths, nitro (build-only using cloudflare as a default target),
//     componentTagger (dev-only), VITE_* env injection, @ path alias, React/TanStack dedupe,
//     error logger plugins, and sandbox detection (port/host/strictPort).
// You can pass additional config via defineConfig({ vite: { ... }, etc... }) if needed.
import { defineConfig } from "@lovable.dev/vite-tanstack-config";

const isVercelDeployment = process.env.VERCEL === "1";

// Build identity compiled into the bundle. The incident review could not
// prove which commit the live dashboard was built from, because nothing in
// the served JavaScript carried a stamp — chunk content hashes only say
// "different", never "which". Vercel exposes VERCEL_GIT_COMMIT_SHA.
const buildCommit =
  process.env.VERCEL_GIT_COMMIT_SHA ??
  process.env.RENDER_GIT_COMMIT ??
  process.env.GITHUB_SHA ??
  process.env.VITE_BUILD_COMMIT ??
  "unknown";
const buildTimestamp = new Date().toISOString();
// The registered Sylvie environment is deploy configuration, not something
// the build may guess. An empty stamp is rejected by the /version handler.
const buildEnvironment = process.env.SYLVIE_ENVIRONMENT ?? "";

// This is public, non-secret configuration: it is compiled into the browser
// bundle. Production and local development retain the historical backend as
// a compatibility default, but a preview or staging deployment must state
// its API origin explicitly so it cannot silently sign in against production.
const PRODUCTION_API_ORIGIN = "https://lokiai-uznh.onrender.com";
const API_ORIGIN_REQUIREMENT =
  "VITE_LOKIAI_API_URL must be an absolute HTTP(S) origin without credentials, a path, query, or fragment.";

function normalizeApiOrigin(value: string): string {
  const normalizedValue = value.replace(/\/+$/, "");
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

  // URL.origin has no trailing slash, so backendUrl() can append API paths
  // directly without producing a double slash.
  return url.origin;
}

const configuredApiOrigin = process.env.VITE_LOKIAI_API_URL?.trim();
const isPreviewOrStagingBuild =
  process.env.VERCEL_ENV === "preview" || buildEnvironment === "staging";

if (isPreviewOrStagingBuild && !configuredApiOrigin) {
  throw new Error(
    "VITE_LOKIAI_API_URL must be set to the staging API origin for preview and staging builds.",
  );
}

const apiOrigin = configuredApiOrigin
  ? normalizeApiOrigin(configuredApiOrigin)
  : PRODUCTION_API_ORIGIN;

export default defineConfig({
  tanstackStart: {
    // Redirect TanStack Start's bundled server entry to src/server.ts (our SSR error wrapper).
    // nitro/vite builds from this
    server: { entry: "server" },
    // The production service receives the public URL unchanged, so server and
    // browser must use the same mount for hydration to remain deterministic.
    router: { basepath: isVercelDeployment ? "/workspace" : "/" },
  },
  vite: {
    // Vercel forwards /workspace/* to this service without stripping the
    // prefix. Emit the browser URLs from the root while placing the compiled
    // files under workspace/assets, so the requested URL and physical static
    // file path remain identical.
    base: "/",
    define: {
      "import.meta.env.VITE_WORKSPACE_MOUNTED": JSON.stringify(
        isVercelDeployment ? "true" : "false",
      ),
      "import.meta.env.VITE_LOKIAI_API_URL": JSON.stringify(apiOrigin),
      "import.meta.env.VITE_BUILD_COMMIT": JSON.stringify(buildCommit),
      "import.meta.env.VITE_BUILD_TIMESTAMP": JSON.stringify(buildTimestamp),
      "import.meta.env.VITE_BUILD_ENVIRONMENT": JSON.stringify(buildEnvironment),
    },
    // No source maps in the shipped production bundle — don't hand out an
    // unminified map of the app's real source to anyone who opens DevTools.
    build: {
      sourcemap: false,
      assetsDir: isVercelDeployment ? "workspace/assets" : "assets",
    },
  },
});
