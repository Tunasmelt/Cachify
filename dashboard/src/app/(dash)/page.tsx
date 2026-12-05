import { Counts, Failure, Stat, WindowPicker } from "@/components/Widgets";
import { api, ApiError } from "@/lib/api";
import { param, ratio, tokens, usd } from "@/lib/format";
import { load, requireToken } from "@/lib/session";
import type { Metrics } from "@/lib/types";

type Search = Promise<Record<string, string | string[] | undefined>>;

const PRICE_KEYS = ["input_usd_per_mtok", "cache_read_usd_per_mtok", "output_usd_per_mtok"] as const;

export default async function Overview({ searchParams }: { searchParams: Search }) {
  const search = await searchParams;
  const since = param(search.since) ?? "24h";
  const prices = Object.fromEntries(PRICE_KEYS.map((key) => [key, param(search[key])]));
  const token = await requireToken();
  let metrics: Metrics;
  try {
    metrics = await load(() => api.metrics(token, { since, ...prices }));
  } catch (error) {
    if (error instanceof ApiError) return <Failure message={error.message} />;
    throw error;
  }
  const provider = metrics.provider_cache;
  const semantic = metrics.semantic_cache;
  return (
    <>
      <div className="title-row">
        <h1>Overview</h1>
        <WindowPicker path="/" current={since} keep={prices} />
      </div>
      <section className="stats" aria-label="Cache performance">
        <Stat
          label="Provider cache hit ratio"
          value={ratio(provider.hit_ratio)}
          note={`${tokens(provider.cache_read_tokens)} of ${tokens(provider.prompt_tokens)} prompt tokens read from cache`}
        />
        <Stat
          label="Semantic cache hit ratio"
          value={ratio(semantic.hit_ratio)}
          note={`${tokens(semantic.hits)} hits in ${tokens(semantic.lookups)} lookups`}
        />
        <Stat
          label="Tokens saved by semantic hits"
          value={tokens(semantic.saved_input_tokens + semantic.saved_output_tokens)}
          note={`${tokens(semantic.saved_input_tokens)} prompt, ${tokens(semantic.saved_output_tokens)} output`}
        />
        <Stat
          label="Cache busts"
          value={tokens(metrics.busts.count)}
          note={`${tokens(metrics.busts.est_tokens_lost)} tokens lost (estimate)`}
        />
        <Stat label="Requests" value={tokens(metrics.requests)} />
        <Stat
          label="Estimated savings"
          value={metrics.savings ? usd(metrics.savings.total_usd) : "–"}
          note={
            metrics.savings
              ? `${usd(metrics.savings.provider_cache_usd)} provider cache, ${usd(metrics.savings.semantic_cache_usd)} semantic cache`
              : "Enter prices below to estimate"
          }
        />
      </section>

      <div className="columns">
        <section>
          <h2>Busts by diagnosis</h2>
          <Counts counts={metrics.busts.by_diagnosis} empty="No busts in this window." />
        </section>
        <section>
          <h2>Requests by class</h2>
          <Counts counts={metrics.classes} empty="No classified requests in this window." />
        </section>
        <section>
          <h2>Semantic cache</h2>
          <Counts
            counts={{
              hit: semantic.hits,
              miss: semantic.misses,
              bypass: semantic.bypassed,
              ineligible: semantic.ineligible,
              "upstream failed": semantic.upstream_failed,
            }}
            empty=""
          />
        </section>
      </div>

      <section>
        <h2>Prices</h2>
        <p className="muted">
          USD per million tokens, for the savings estimate. The gateway keeps no price table.
        </p>
        <form method="get" className="prices">
          <input type="hidden" name="since" value={since} />
          {PRICE_KEYS.map((key) => (
            <label key={key}>
              {key.replace("_usd_per_mtok", "").replace("_", " ")}
              <input
                name={key}
                type="number"
                min="0"
                step="any"
                defaultValue={prices[key] ?? ""}
                required
              />
            </label>
          ))}
          <button type="submit">Estimate</button>
        </form>
      </section>
    </>
  );
}
