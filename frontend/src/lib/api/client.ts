// Central API layer. Components never call fetch() directly; they use the
// typed resource modules built on this client.

import { authHeaders, fetchCredentials, notifyAuthRequired } from "@/lib/auth";
import { runtimeConfig } from "@/lib/runtime-config";

/** The API base URL from the runtime config; "" means the API shares the UI's origin. */
export function apiBase(): string {
  return runtimeConfig().apiUrl;
}

/** The API's absolute origin, for showing to people and pasting into code samples. */
export function apiDisplayBase(): string {
  return apiBase() || (typeof window !== "undefined" ? window.location.origin : "");
}

export class ApiError extends Error {
  status: number;
  detail: string;
  constructor(status: number, detail: string) {
    super(detail);
    this.status = status;
    this.detail = detail;
  }
}

async function parseError(res: Response): Promise<never> {
  if (res.status === 401) notifyAuthRequired();
  let detail = `Request failed (${res.status})`;
  try {
    const body = await res.json();
    if (body?.detail) {
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    }
  } catch {
    /* non-JSON error body */
  }
  // Other 403s (a URL host that is not allowed, say) already say why, and are not about the caller's role.
  if (res.status === 403 && /role/i.test(detail)) {
    detail = `Your account's role doesn't permit this action (${detail}).`;
  }
  throw new ApiError(res.status, detail);
}

export async function apiGet<T>(path: string): Promise<T> {
  const res = await fetch(`${apiBase()}${path}`, {
    cache: "no-store",
    credentials: fetchCredentials(),
    headers: await authHeaders(),
  });
  if (!res.ok) return parseError(res);
  return res.json() as Promise<T>;
}

export async function apiSend<T>(
  path: string,
  method: "POST" | "PUT" | "PATCH" | "DELETE",
  body?: unknown,
): Promise<T> {
  const res = await fetch(`${apiBase()}${path}`, {
    method,
    credentials: fetchCredentials(),
    headers: {
      ...(await authHeaders()),
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) return parseError(res);
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

/** Fetch a file with the caller's credentials (a plain link would carry none). */
export async function apiDownload(path: string): Promise<{ blob: Blob; filename: string | null }> {
  const res = await fetch(`${apiBase()}${path}`, {
    cache: "no-store",
    credentials: fetchCredentials(),
    headers: await authHeaders(),
  });
  if (!res.ok) return parseError(res);
  const disposition = res.headers.get("content-disposition") ?? "";
  const filename = /filename="?([^";]+)"?/.exec(disposition)?.[1] ?? null;
  return { blob: await res.blob(), filename };
}

/**
 * POST and read a server-sent-events response, calling ``onEvent`` with each JSON ``data:`` frame as it
 * arrives. Resolves when the stream ends; rejects with ``ApiError`` if the request itself is refused.
 */
export async function apiStreamEvents<T>(
  path: string,
  body: unknown,
  onEvent: (event: T) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(`${apiBase()}${path}`, {
    method: "POST",
    credentials: fetchCredentials(),
    headers: { ...(await authHeaders()), "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok) return parseError(res);
  if (!res.body) throw new ApiError(res.status, "The server sent no response stream.");

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let end: number;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const frame = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      const data = frame.split("\n").find((line) => line.startsWith("data: "));
      if (data) onEvent(JSON.parse(data.slice(6)) as T);
    }
  }
}

export async function apiUpload<T>(path: string, form: FormData): Promise<T> {
  const res = await fetch(`${apiBase()}${path}`, {
    method: "POST",
    credentials: fetchCredentials(),
    headers: await authHeaders(),
    body: form,
  });
  if (!res.ok) return parseError(res);
  return res.json() as Promise<T>;
}
