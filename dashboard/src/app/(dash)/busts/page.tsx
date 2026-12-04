import { BustTimeline } from "@/components/BustTimeline";
import { Failure, NextPage, WindowPicker } from "@/components/Widgets";
import { api, ApiError } from "@/lib/api";
import { param } from "@/lib/format";
import { load, requireToken } from "@/lib/session";
import type { BustListItem, Page } from "@/lib/types";

type Search = Promise<Record<string, string | string[] | undefined>>;

export default async function Busts({ searchParams }: { searchParams: Search }) {
  const search = await searchParams;
  const filters = {
    since: param(search.since) ?? "24h",
    diagnosis: param(search.diagnosis),
    session: param(search.session),
  };
  const token = await requireToken();
  let page: Page<BustListItem>;
  try {
    page = await load(() =>
      api.busts(token, { ...filters, cursor: param(search.cursor), limit: 50 }),
    );
  } catch (error) {
    if (error instanceof ApiError) return <Failure message={error.message} />;
    throw error;
  }
  return (
    <>
      <div className="title-row">
        <h1>Bust timeline</h1>
        <WindowPicker
          path="/busts"
          current={filters.since}
          keep={{ diagnosis: filters.diagnosis, session: filters.session }}
        />
      </div>
      <form method="get" className="filters">
        <input type="hidden" name="since" value={filters.since} />
        <label>
          Diagnosis
          <input name="diagnosis" defaultValue={filters.diagnosis ?? ""} placeholder="any" />
        </label>
        <label>
          Session
          <input name="session" defaultValue={filters.session ?? ""} placeholder="any" />
        </label>
        <button type="submit">Filter</button>
      </form>
      <BustTimeline busts={page.items} />
      <NextPage path="/busts" params={filters} cursor={page.next_cursor} />
    </>
  );
}
