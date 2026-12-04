import Link from "next/link";

import { query, type Params } from "@/lib/query";

export function Stat({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div className="stat">
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      {note ? <div className="stat-note">{note}</div> : null}
    </div>
  );
}

export function Counts({ counts, empty }: { counts: Record<string, number>; empty: string }) {
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  if (entries.length === 0) return <p className="muted">{empty}</p>;
  return (
    <table className="counts">
      <tbody>
        {entries.map(([name, count]) => (
          <tr key={name}>
            <th scope="row">{name}</th>
            <td>{count.toLocaleString("en-US")}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export const WINDOWS = ["1h", "24h", "7d", "30d"] as const;

export function WindowPicker({ path, current, keep }: { path: string; current: string; keep: Params }) {
  return (
    <nav className="windows" aria-label="Time window">
      {WINDOWS.map((window) => (
        <Link
          key={window}
          href={`${path}${query({ ...keep, since: window })}`}
          aria-current={window === current ? "page" : undefined}
        >
          {window}
        </Link>
      ))}
    </nav>
  );
}

export function NextPage({ path, params, cursor }: { path: string; params: Params; cursor: string | null }) {
  if (!cursor) return null;
  return (
    <p>
      <Link href={`${path}${query({ ...params, cursor })}`}>Older →</Link>
    </p>
  );
}

export function Failure({ message }: { message: string }) {
  return (
    <div className="failure" role="alert">
      {message}
    </div>
  );
}
