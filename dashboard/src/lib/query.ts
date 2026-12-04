export type Params = Record<string, string | number | undefined | null>;

/** `?a=1&b=2` from the params that have a value; "" when none do. */
export function query(params: Params): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}
