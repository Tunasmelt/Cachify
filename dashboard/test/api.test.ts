import { afterEach, describe, expect, it, vi } from "vitest";

import { adminGet, ApiError, api, checkToken, gatewayUrl } from "@/lib/api";

function reply(status: number, body: unknown) {
  return vi.fn(async () => new Response(JSON.stringify(body), { status }));
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("admin API client", () => {
  it("sends the token as a bearer header, never caches, and builds the URL", async () => {
    vi.stubEnv("PCG_GATEWAY_URL", "http://gateway.test:9000/");
    const fetch = reply(200, { items: [], next_cursor: null });
    vi.stubGlobal("fetch", fetch);
    await api.requests("secret-token-0123456789", { since: "1h", session: undefined, limit: 5 });
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("http://gateway.test:9000/pcg/requests?since=1h&limit=5");
    expect(init.cache).toBe("no-store");
    expect((init.headers as Record<string, string>).authorization).toBe(
      "Bearer secret-token-0123456789",
    );
  });

  it("escapes request ids into the path", async () => {
    const fetch = reply(200, {});
    vi.stubGlobal("fetch", fetch);
    await api.request("t", "../pcg/metrics");
    expect((fetch.mock.calls[0] as unknown as [string])[0]).toBe(`${gatewayUrl()}/pcg/requests/..%2Fpcg%2Fmetrics`);
  });

  it("turns gateway errors into ApiError with the gateway's message", async () => {
    vi.stubGlobal("fetch", reply(422, { error: "invalid request", details: ["invalid cursor"] }));
    await expect(adminGet("/pcg/busts", "t")).rejects.toMatchObject({
      status: 422,
      message: "invalid request: invalid cursor",
    });
  });

  it("reports an unreachable gateway as 502", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("fetch failed");
      }),
    );
    const error = await adminGet("/pcg/metrics", "t").catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(502);
  });

  it("checks a token by asking the gateway", async () => {
    vi.stubGlobal("fetch", reply(200, { items: [], next_cursor: null }));
    expect(await checkToken("good-token-0123456789")).toEqual({ ok: true });
    vi.stubGlobal("fetch", reply(409, { error: "request records are off" }));
    expect(await checkToken("good-token-0123456789")).toEqual({ ok: true });
    vi.stubGlobal("fetch", reply(401, { error: "unauthorized" }));
    expect(await checkToken("bad")).toEqual({ ok: false, message: "That is not the admin token." });
    vi.stubGlobal("fetch", reply(503, { error: "admin API disabled" }));
    expect((await checkToken("any")).ok).toBe(false);
    const fetch = reply(200, {});
    vi.stubGlobal("fetch", fetch);
    expect((await checkToken("")).ok).toBe(false);
    expect(fetch).not.toHaveBeenCalled();
  });
});
