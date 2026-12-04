import Link from "next/link";

import { Failure, NextPage, WindowPicker } from "@/components/Widgets";
import { api, ApiError } from "@/lib/api";
import { param, timestamp, tokens } from "@/lib/format";
import { load, requireToken } from "@/lib/session";
import type { Page, RequestItem } from "@/lib/types";

type Search = Promise<Record<string, string | string[] | undefined>>;

export default async function Requests({ searchParams }: { searchParams: Search }) {
  const search = await searchParams;
  const filters = {
    since: param(search.since) ?? "24h",
    session: param(search.session),
    classification: param(search.classification),
    semantic: param(search.semantic),
  };
  const token = await requireToken();
  let page: Page<RequestItem>;
  try {
    page = await load(() =>
      api.requests(token, { ...filters, cursor: param(search.cursor), limit: 50 }),
    );
  } catch (error) {
    if (error instanceof ApiError) return <Failure message={error.message} />;
    throw error;
  }
  const { since, ...rest } = filters;
  return (
    <>
      <div className="title-row">
        <h1>Requests</h1>
        <WindowPicker path="/requests" current={since} keep={rest} />
      </div>
      <form method="get" className="filters">
        <input type="hidden" name="since" value={since} />
        <label>
          Session
          <input name="session" defaultValue={filters.session ?? ""} placeholder="any" />
        </label>
        <label>
          Class
          <input name="classification" defaultValue={filters.classification ?? ""} placeholder="any" />
        </label>
        <label>
          Semantic
          <select name="semantic" defaultValue={filters.semantic ?? ""}>
            <option value="">any</option>
            <option value="hit">hit</option>
            <option value="miss">miss</option>
            <option value="bypass">bypass</option>
            <option value="ineligible">ineligible</option>
          </select>
        </label>
        <button type="submit">Filter</button>
      </form>
      {page.items.length === 0 ? (
        <p className="muted">No requests match.</p>
      ) : (
        <div className="scroll">
          <table className="grid">
            <thead>
              <tr>
                <th scope="col">Time (UTC)</th>
                <th scope="col">Session</th>
                <th scope="col">Model</th>
                <th scope="col">Status</th>
                <th scope="col">Class</th>
                <th scope="col">Semantic</th>
                <th scope="col" className="num">Cache read</th>
                <th scope="col" className="num">Uncached</th>
                <th scope="col" className="num">Latency</th>
              </tr>
            </thead>
            <tbody>
              {page.items.map((item) => (
                <tr key={item.id}>
                  <td>
                    <Link href={`/requests/${encodeURIComponent(item.id)}`}>
                      {timestamp(item.created_at)}
                    </Link>
                  </td>
                  <td>{item.session_id ?? "–"}</td>
                  <td>{item.model}</td>
                  <td>{item.upstream_status ?? "–"}</td>
                  <td>{item.classification ?? "–"}</td>
                  <td>{item.semantic ?? "–"}</td>
                  <td className="num">{tokens(item.cache_read_tokens)}</td>
                  <td className="num">{tokens(item.input_tokens)}</td>
                  <td className="num">{Math.round(item.latency_ms)} ms</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <NextPage path="/requests" params={filters} cursor={page.next_cursor} />
    </>
  );
}
