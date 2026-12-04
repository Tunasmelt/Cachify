export function ratio(value: number | null | undefined): string {
  if (value === null || value === undefined) return "–";
  // 20 of 72,140 tokens must not read as zero.
  if (value > 0 && value < 0.001) return "<0.1%";
  return `${(value * 100).toFixed(1)}%`;
}

export function tokens(value: number | null | undefined): string {
  return value === null || value === undefined ? "–" : value.toLocaleString("en-US");
}

export function usd(value: number | null | undefined): string {
  if (value === null || value === undefined) return "–";
  return value < 0.01 && value > 0
    ? `$${value.toFixed(4)}`
    : `$${value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

/** `2026-12-04T10:15:30.123+00:00` → `2026-12-04 10:15:30` (UTC). */
export function timestamp(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toISOString().slice(0, 19).replace("T", " ");
}

export function day(iso: string): string {
  return timestamp(iso).slice(0, 10);
}

/** Items grouped by UTC day, keeping their order (the API returns newest first). */
export function groupByDay<T extends { created_at: string }>(items: T[]): [string, T[]][] {
  const groups = new Map<string, T[]>();
  for (const item of items) {
    const key = day(item.created_at);
    const group = groups.get(key);
    if (group) group.push(item);
    else groups.set(key, [item]);
  }
  return [...groups.entries()];
}

export function shortHash(hash: string | null | undefined, length = 12): string {
  return hash ? hash.slice(0, length) : "–";
}

/** The first value of a search param, trimmed; empty strings become undefined. */
export function param(value: string | string[] | undefined): string | undefined {
  const first = Array.isArray(value) ? value[0] : value;
  const trimmed = first?.trim();
  return trimmed ? trimmed : undefined;
}
