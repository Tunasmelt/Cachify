import Link from "next/link";

import { groupByDay, timestamp, tokens } from "@/lib/format";
import type { BustListItem } from "@/lib/types";

import { Excerpt } from "./Excerpt";

export function BustTimeline({ busts }: { busts: BustListItem[] }) {
  if (busts.length === 0) {
    return <p className="muted">No busts in this window.</p>;
  }
  return (
    <div className="timeline">
      {groupByDay(busts).map(([dayKey, items]) => (
        <section key={dayKey} aria-label={dayKey}>
          <h3 className="day">{dayKey}</h3>
          <ol className="busts">
            {items.map((bust) => (
              <li key={bust.id} className="bust">
                <div className="bust-head">
                  <time dateTime={bust.created_at}>{timestamp(bust.created_at).slice(11)}</time>
                  <span className="badge">{bust.diagnosis}</span>
                  <span>{tokens(bust.est_tokens_lost)} tokens lost</span>
                  <span className="muted">
                    {bust.segment_idx === null ? "whole prompt" : `segment ${bust.segment_idx}`}
                  </span>
                  <span className="muted">{bust.session_id ?? "(no session)"}</span>
                  <span className="muted">{bust.model}</span>
                  <Link href={`/requests/${encodeURIComponent(bust.request_id)}`}>request</Link>
                </div>
                <Excerpt excerpt={bust.diff_excerpt} logMode={bust.log_mode} />
              </li>
            ))}
          </ol>
        </section>
      ))}
    </div>
  );
}
