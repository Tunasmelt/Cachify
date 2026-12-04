import { describe, expect, it } from "vitest";

import { groupByDay, param, ratio, shortHash, timestamp, tokens, usd } from "@/lib/format";
import { query } from "@/lib/query";

describe("format", () => {
  it("formats ratios, tokens and money, with a dash for unknown", () => {
    expect(ratio(0.14285)).toBe("14.3%");
    expect(ratio(null)).toBe("–");
    expect(ratio(20 / 72140)).toBe("<0.1%");
    expect(ratio(0)).toBe("0.0%");
    expect(tokens(1234567)).toBe("1,234,567");
    expect(tokens(null)).toBe("–");
    expect(usd(0.004)).toBe("$0.0040");
    expect(usd(1234.5)).toBe("$1,234.50");
    expect(usd(0)).toBe("$0.00");
    expect(usd(null)).toBe("–");
  });

  it("prints UTC timestamps and groups newest-first items by day", () => {
    expect(timestamp("2026-12-04T10:15:30.123+00:00")).toBe("2026-12-04 10:15:30");
    expect(timestamp("2026-12-04T01:00:00+02:00")).toBe("2026-12-03 23:00:00");
    expect(timestamp("not a time")).toBe("not a time");
    const groups = groupByDay([
      { created_at: "2026-12-04T09:00:00+00:00", id: "c" },
      { created_at: "2026-12-04T08:00:00+00:00", id: "b" },
      { created_at: "2026-12-03T23:59:00+00:00", id: "a" },
    ]);
    expect(groups.map(([day, items]) => [day, items.map((item) => item.id)])).toEqual([
      ["2026-12-04", ["c", "b"]],
      ["2026-12-03", ["a"]],
    ]);
  });

  it("reads search params and builds query strings", () => {
    expect(param([" a ", "b"])).toBe("a");
    expect(param("  ")).toBeUndefined();
    expect(param(undefined)).toBeUndefined();
    expect(query({ a: 1, b: "", c: undefined, d: null, e: "x y" })).toBe("?a=1&e=x+y");
    expect(query({})).toBe("");
    expect(shortHash("0123456789abcdef", 4)).toBe("0123");
    expect(shortHash(null)).toBe("–");
  });
});
