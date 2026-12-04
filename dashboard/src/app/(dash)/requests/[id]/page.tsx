import Link from "next/link";
import { notFound } from "next/navigation";

import { Excerpt } from "@/components/Excerpt";
import { Failure } from "@/components/Widgets";
import { api, ApiError } from "@/lib/api";
import { shortHash, timestamp, tokens } from "@/lib/format";
import { load, requireToken } from "@/lib/session";
import type { RequestDetail } from "@/lib/types";

export default async function RequestPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const token = await requireToken();
  let detail: RequestDetail;
  try {
    detail = await load(() => api.request(token, id));
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) notFound();
    if (error instanceof ApiError) return <Failure message={error.message} />;
    throw error;
  }
  const fields: [string, string][] = [
    ["Time (UTC)", timestamp(detail.created_at)],
    ["Session", detail.session_id ?? "–"],
    ["Upstream", `${detail.upstream} (${detail.wire_format})`],
    ["Model", detail.model],
    ["Status", detail.upstream_status === null ? "–" : String(detail.upstream_status)],
    ["Stream", detail.stream ? (detail.truncated ? "yes, truncated" : "yes") : "no"],
    ["Class", detail.classification ?? "–"],
    ["Diagnosis", detail.diagnosis ?? "–"],
    ["Cache mode", detail.cache_mode],
    ["Uncached input", tokens(detail.input_tokens)],
    ["Cache read", tokens(detail.cache_read_tokens)],
    ["Cache write", tokens(detail.cache_write_tokens)],
    ["Output", tokens(detail.output_tokens)],
    ["Latency", `${Math.round(detail.latency_ms)} ms`],
    ["Log mode", detail.log_mode],
    ["Semantic", detail.semantic ?? "–"],
    ["Similarity", detail.similarity === null ? "–" : detail.similarity.toFixed(4)],
    ["Fingerprint", detail.fingerprint ?? "–"],
  ];
  if (detail.semantic === "hit") {
    fields.push(
      ["Entry served", detail.semantic_entry_id ?? "–"],
      ["Saved prompt tokens", tokens(detail.saved_input_tokens)],
      ["Saved output tokens", tokens(detail.saved_output_tokens)],
    );
  }
  return (
    <>
      <h1>
        Request <code>{shortHash(detail.id, 8)}</code>
      </h1>
      <dl className="fields">
        {fields.map(([label, value]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
        <div>
          <dt>Predecessor</dt>
          <dd>
            {detail.predecessor_id ? (
              <Link href={`/requests/${encodeURIComponent(detail.predecessor_id)}`}>
                {shortHash(detail.predecessor_id, 8)}
              </Link>
            ) : (
              "–"
            )}
            {detail.lineage_source ? ` (${detail.lineage_source})` : ""}
            {detail.divergence_kind
              ? `, diverges at segment ${detail.divergence_index ?? "?"} (${detail.divergence_kind})`
              : ""}
          </dd>
        </div>
      </dl>

      <h2>Bust</h2>
      {detail.busts.length === 0 ? (
        <p className="muted">No bust recorded for this request.</p>
      ) : (
        detail.busts.map((bust) => (
          <div key={bust.id} className="bust">
            <div className="bust-head">
              <span className="badge">{bust.diagnosis}</span>
              <span>{tokens(bust.est_tokens_lost)} tokens lost</span>
              <span className="muted">
                {bust.segment_idx === null ? "whole prompt" : `segment ${bust.segment_idx}`}
              </span>
            </div>
            <Excerpt excerpt={bust.diff_excerpt} logMode={detail.log_mode} />
          </div>
        ))
      )}

      <h2>Segments</h2>
      <p className="muted">Hashes and sizes only; the gateway never stores segment text.</p>
      <div className="scroll">
        <table className="grid">
          <thead>
            <tr>
              <th scope="col" className="num">#</th>
              <th scope="col">Kind</th>
              <th scope="col">Role</th>
              <th scope="col">Canonical hash</th>
              <th scope="col">Raw hash</th>
              <th scope="col" className="num">Bytes</th>
              <th scope="col">Breakpoint</th>
            </tr>
          </thead>
          <tbody>
            {detail.segments.map((segment) => (
              <tr
                key={segment.idx}
                className={segment.idx === detail.divergence_index ? "diverged" : undefined}
              >
                <td className="num">{segment.idx}</td>
                <td>{segment.kind}</td>
                <td>{segment.role ?? "–"}</td>
                <td>
                  <code>{shortHash(segment.canon_hash)}</code>
                </td>
                <td>
                  <code>{shortHash(segment.raw_hash)}</code>
                </td>
                <td className="num">{tokens(segment.byte_len)}</td>
                <td>{segment.has_breakpoint ? "yes" : ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
