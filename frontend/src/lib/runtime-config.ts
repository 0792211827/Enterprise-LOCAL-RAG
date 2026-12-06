// Public settings read from the server's environment when the container starts, not when the image
// is built, so one image serves any host. The root layout serialises them into the page as
// `window.__RAG_CONFIG__`; browser code reads that, server rendering reads the environment directly.
//
//   RAG_PUBLIC_API_URL         API base URL; empty means same origin (a proxy serves /api and /v1)
//   RAG_PUBLIC_AUTH_MODE       none | proxy | oidc
//   RAG_PUBLIC_OIDC_ISSUER     oidc only: the IdP issuer
//   RAG_PUBLIC_OIDC_CLIENT_ID  oidc only: this UI's public client ID
//   RAG_PUBLIC_OIDC_SCOPE      oidc only (default "openid profile email")
//
// The older NEXT_PUBLIC_* names are still honoured as fallbacks. Everything here is public.

export type RuntimeConfig = {
  apiUrl: string;
  authMode: string;
  oidcIssuer: string;
  oidcClientId: string;
  oidcScope: string;
};

declare global {
  interface Window {
    __RAG_CONFIG__?: RuntimeConfig;
  }
}

// `npm run dev` talks to the API on :8000; a production server defaults to same origin.
const DEFAULT_API_URL = process.env.NODE_ENV === "production" ? "" : "http://localhost:8000";

function fromEnv(name: string): string | undefined {
  // Dynamic keys so Next.js never inlines a build-time value.
  const env = process.env as Record<string, string | undefined>;
  return env[`RAG_PUBLIC_${name}`] || env[`NEXT_PUBLIC_${name}`] || undefined;
}

/** Server only: the config as the environment has it right now. */
export function serverRuntimeConfig(): RuntimeConfig {
  return {
    apiUrl: (fromEnv("API_URL") ?? DEFAULT_API_URL).replace(/\/+$/, ""),
    authMode: fromEnv("AUTH_MODE") ?? "none",
    oidcIssuer: fromEnv("OIDC_ISSUER") ?? "",
    oidcClientId: fromEnv("OIDC_CLIENT_ID") ?? "",
    oidcScope: fromEnv("OIDC_SCOPE") ?? "openid profile email",
  };
}

export function runtimeConfig(): RuntimeConfig {
  if (typeof window !== "undefined") {
    if (window.__RAG_CONFIG__) return window.__RAG_CONFIG__;
    // Not injected (should not happen): fall back to whatever the build inlined.
    return {
      apiUrl: (process.env.NEXT_PUBLIC_API_URL ?? DEFAULT_API_URL).replace(/\/+$/, ""),
      authMode: process.env.NEXT_PUBLIC_AUTH_MODE || "none",
      oidcIssuer: process.env.NEXT_PUBLIC_OIDC_ISSUER || "",
      oidcClientId: process.env.NEXT_PUBLIC_OIDC_CLIENT_ID || "",
      oidcScope: process.env.NEXT_PUBLIC_OIDC_SCOPE || "openid profile email",
    };
  }
  return serverRuntimeConfig();
}

/** A `<script>` body that defines `window.__RAG_CONFIG__`, safe to inline in HTML. */
export function runtimeConfigScript(config: RuntimeConfig): string {
  const json = JSON.stringify(config)
    .replace(/</g, "\\u003c")
    .replace(/>/g, "\\u003e")
    .replace(/&/g, "\\u0026")
    .replace(/\u2028/g, "\\u2028")
    .replace(/\u2029/g, "\\u2029");
  return `window.__RAG_CONFIG__=${json};`;
}
