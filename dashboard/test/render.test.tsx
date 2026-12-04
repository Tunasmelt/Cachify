import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { BustTimeline } from "@/components/BustTimeline";
import { Excerpt } from "@/components/Excerpt";
import type { BustListItem } from "@/lib/types";

afterEach(cleanup);

const HOSTILE = '- <img src=x onerror="alert(1)">\n+ <script>alert(2)</script>';

function bust(overrides: Partial<BustListItem> = {}): BustListItem {
  return {
    id: "b1",
    request_id: "r1",
    created_at: "2026-12-04T10:00:00+00:00",
    segment_idx: 0,
    diagnosis: "VOLATILE_VALUE",
    est_tokens_lost: 4000,
    diff_excerpt: "- Today is 2026-12-03.\n+ Today is 2026-12-04.",
    tenant_hash: "t",
    session_id: "agent-a",
    model: "claude-test",
    upstream: "anth",
    log_mode: "full",
    ...overrides,
  };
}

describe("Excerpt", () => {
  it("renders prompt text as text, never as HTML", () => {
    const { container } = render(<Excerpt excerpt={HOSTILE} logMode="full" />);
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("pre")?.textContent).toBe(HOSTILE);
  });

  it.each(["hash", "off"])("renders no excerpt for a request logged in %s mode", (mode) => {
    const { container } = render(<Excerpt excerpt="SECRET PROMPT TEXT" logMode={mode} />);
    expect(container.textContent).not.toContain("SECRET PROMPT TEXT");
    expect(container.querySelector("pre")).toBeNull();
  });

  it("says when no excerpt was stored", () => {
    render(<Excerpt excerpt={null} logMode="full" />);
    expect(screen.getByText(/none was stored/)).toBeTruthy();
  });
});

describe("BustTimeline", () => {
  it("groups busts by day and links each to its request", () => {
    const { container } = render(
      <BustTimeline
        busts={[
          bust(),
          bust({ id: "b2", request_id: "r 2", created_at: "2026-12-03T22:00:00+00:00" }),
        ]}
      />,
    );
    const days = [...container.querySelectorAll("h3")].map((heading) => heading.textContent);
    expect(days).toEqual(["2026-12-04", "2026-12-03"]);
    const links = [...container.querySelectorAll("a")].map((link) => link.getAttribute("href"));
    expect(links).toEqual(["/requests/r1", "/requests/r%202"]);
    expect(container.textContent).toContain("4,000 tokens lost");
    expect(container.textContent).toContain("Today is 2026-12-04.");
  });

  it("hides excerpts of busts from hash-mode requests", () => {
    const { container } = render(<BustTimeline busts={[bust({ log_mode: "hash" })]} />);
    expect(container.textContent).not.toContain("Today is");
  });

  it("says so when there are none", () => {
    render(<BustTimeline busts={[]} />);
    expect(screen.getByText("No busts in this window.")).toBeTruthy();
  });
});

describe("session cookie", () => {
  afterEach(() => vi.unstubAllEnvs());

  it("is httpOnly, strict same-site, and secure in production", async () => {
    const { cookieOptions } = await import("@/lib/session");
    vi.stubEnv("NODE_ENV", "production");
    expect(cookieOptions()).toMatchObject({ httpOnly: true, sameSite: "strict", secure: true });
    vi.stubEnv("PCG_DASHBOARD_INSECURE_COOKIE", "1");
    expect(cookieOptions().secure).toBe(false);
  });
});
