// A bust's diff excerpt: client-controlled prompt text, so always rendered as text (React
// escapes it), and only for a request recorded in `full` log mode. The gateway stores excerpts
// only in `full` mode and drops expired ones; this check keeps the G5 rule ("no bodies rendered
// in hash/off mode") even if it someday returned one.
export function Excerpt({ excerpt, logMode }: { excerpt: string | null; logMode: string }) {
  if (logMode !== "full") {
    return <p className="muted">No excerpt: this request was logged in “{logMode}” mode.</p>;
  }
  if (excerpt === null) {
    return <p className="muted">No excerpt: none was stored, or it has expired.</p>;
  }
  return <pre className="excerpt">{excerpt}</pre>;
}
