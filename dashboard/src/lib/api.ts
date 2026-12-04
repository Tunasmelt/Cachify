import "server-only";

import { type Params, query } from "./query";
import type { BustListItem, Metrics, Page, RequestDetail, RequestItem } from "./types";

// The gateway's admin API, called only from the server: the admin token never reaches the
// browser. PCG_GATEWAY_URL is where the gateway listens (default: `pcg serve` on localhost).
export const DEFAULT_GATEWAY_URL = "http://127.0.0.1:8080";

export function gatewayUrl(): string {
  return (process.env.PCG_GATEWAY_URL ?? DEFAULT_GATEWAY_URL).replace(/\/+$/, "");
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export async function adminGet<T>(path: string, token: string, params: Params = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${gatewayUrl()}${path}${query(params)}`, {
      headers: { authorization: `Bearer ${token}`, accept: "application/json" },
      cache: "no-store",
    });
  } catch {
    throw new ApiError(502, `gateway unreachable at ${gatewayUrl()}`);
  }
  if (!response.ok) {
    let message = response.statusText || `HTTP ${response.status}`;
    try {
      const body = (await response.json()) as { error?: unknown; details?: unknown };
      if (typeof body.error === "string") message = body.error;
      if (Array.isArray(body.details) && body.details.length) {
        message = `${message}: ${body.details.join("; ")}`;
      }
    } catch {
      // not JSON: keep the status text
    }
    throw new ApiError(response.status, message);
  }
  return (await response.json()) as T;
}

export const api = {
  metrics: (token: string, params: Params) => adminGet<Metrics>("/pcg/metrics", token, params),
  requests: (token: string, params: Params) =>
    adminGet<Page<RequestItem>>("/pcg/requests", token, params),
  request: (token: string, id: string) =>
    adminGet<RequestDetail>(`/pcg/requests/${encodeURIComponent(id)}`, token),
  busts: (token: string, params: Params) =>
    adminGet<Page<BustListItem>>("/pcg/busts", token, params),
};

export type TokenCheck = { ok: true } | { ok: false; message: string };

/** Ask the gateway whether a token is the admin token. 409 (records off) still proves it. */
export async function checkToken(token: string): Promise<TokenCheck> {
  if (!token) return { ok: false, message: "Enter the admin token." };
  try {
    await adminGet("/pcg/requests", token, { limit: 1 });
    return { ok: true };
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    if (error.status === 409) return { ok: true };
    if (error.status === 401) return { ok: false, message: "That is not the admin token." };
    if (error.status === 503) {
      return {
        ok: false,
        message: "The gateway's admin API is off: set PCG_ADMIN_TOKEN (16+ characters).",
      };
    }
    return { ok: false, message: error.message };
  }
}
