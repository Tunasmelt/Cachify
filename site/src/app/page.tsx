import { CopyButton } from "./copy-button";

const REPO = "https://github.com/Tunasmelt/Cachify";
const DOCS = `${REPO}/blob/main/docs`;

const QUICKSTART = `git clone https://github.com/Tunasmelt/Cachify.git && cd Cachify
cp .env.example .env    # set PCG_UPSTREAMS, PCG_TENANT_HASH_SALT, PCG_POSTGRES_PASSWORD
docker compose up -d    # gateway on http://127.0.0.1:8080`;

const AGENTS = [
  {
    name: "Gemini CLI",
    setting: "GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:8080/u/gemini",
    result: "Tested live",
    detail: "4 coding tasks, 39 requests",
  },
  {
    name: "Claude Code",
    setting: "ANTHROPIC_BASE_URL=http://127.0.0.1:8080/u/anthropic",
    result: "Protocol tested",
    detail: "Streaming, 14 tools, thinking",
  },
  {
    name: "Codex CLI",
    setting: 'wire_api = "responses"',
    where: "in a custom provider",
    result: "Protocol tested",
    detail: "Streaming, 10 tools",
  },
  {
    name: "Your own app",
    setting: "base_url",
    where: "of the Anthropic, OpenAI or Gemini SDK",
    result: "In the test suite",
    detail: "Anthropic and OpenAI SDKs against the gateway",
  },
];

const BUST = `$ pcg busts --since 1h
2026-12-05 15:36  -  gemini-3.5-flash-lite  PREFIX_EDIT  segment 4  9,690 tokens lost
    - {"name":"replace","description":"ONLY FOR PLANS: Replaces text within a file…
    + {"name":"replace","description":"Replaces text within a file. By default, the…`;

export default function Home() {
  return (
    <>
      <header className="bar">
        <div className="wrap bar-inner">
          <a href="/" className="wordmark">
            Cachify
          </a>
          <nav aria-label="Main">
            <a href="#agents">Agents</a>
            <a href="#start">Quick start</a>
            <a href={REPO}>GitHub</a>
          </nav>
        </div>
      </header>

      <main>
        <section className="hero wrap">
          <h1>Find the byte that broke your prompt cache.</h1>
          <p className="lede">
            Cachify is an open-source gateway for coding agents and LLM apps. Change one base URL,
            and it records every request, tells you when the provider re-read the whole prompt,
            and shows the change that caused it.
          </p>
          <div className="actions">
            <a className="button primary" href="#start">
              Run it with Docker
            </a>
            <a className="button quiet" href={`${DOCS}/LIVE-RUN.md`}>
              Read the live run
            </a>
          </div>
        </section>

        <section className="proof wrap" aria-labelledby="proof-title">
          <figure className="terminal">
            <figcaption id="proof-title">
              What it found when Gemini CLI fixed a bug through it
            </figcaption>
            <pre>
              <code>{BUST}</code>
            </pre>
          </figure>
          <p className="proof-note">
            Gemini CLI describes its edit tool differently in plan mode and edit mode. Switching
            modes rewrites the tool list at the top of the prompt, so the next request pays for
            about 10,000 tokens again. Cachify named the segment and the text that changed.
          </p>
        </section>

        <section className="numbers wrap" aria-label="Live run results">
          <dl>
            <div>
              <dt>Requests recorded</dt>
              <dd>39</dd>
            </div>
            <div>
              <dt>Prompt tokens read from cache</dt>
              <dd>60.5%</dd>
            </div>
            <div>
              <dt>Cache busts explained</dt>
              <dd>3 of 3</dd>
            </div>
            <div>
              <dt>Gateway overhead, p95</dt>
              <dd>&lt;15 ms</dd>
            </div>
          </dl>
          <img
            src="/live-run-cache.svg"
            width={920}
            height={380}
            alt="Bar chart of prompt tokens for 39 Gemini CLI requests. Most requests read 8,000 to 10,000 tokens from cache; the three marked busts read none."
          />
        </section>

        <section className="features wrap" aria-labelledby="features-title">
          <h2 id="features-title">What you get from one base URL</h2>
          <div className="feature main">
            <h3>Every request classified</h3>
            <p>
              Healthy, cold start, expired, too short, bust or unexplained, with the tokens each
              bust cost and a diff of the segment that changed: a timestamp in the system prompt,
              a reordered tool list, re-serialized JSON.
            </p>
          </div>
          <img
            className="shot"
            src="/dashboard-overview.png"
            width={2560}
            height={1260}
            loading="lazy"
            alt="The Cachify dashboard after the live run: 60.5% provider cache hit ratio, 3 cache busts with 29,895 tokens lost, and requests grouped by class and diagnosis."
          />
          <ul className="feature-list">
            <li>
              <h3>Your keys stay yours</h3>
              <p>Each client sends its own key; Cachify forwards it and never stores it.</p>
            </li>
            <li>
              <h3>Optional semantic cache</h3>
              <p>
                Answers repeated questions from earlier responses, for chat and support
                workloads.
              </p>
            </li>
            <li>
              <h3>Dashboard and CLI</h3>
              <p>
                Hit ratios, savings and a bust timeline, or <code>pcg report</code> in a terminal.
              </p>
            </li>
            <li>
              <h3>Fails open</h3>
              <p>If recording breaks, the request still reaches the provider unchanged.</p>
            </li>
          </ul>
        </section>

        <section id="agents" className="agents wrap" aria-labelledby="agents-title">
          <h2 id="agents-title">Works with the agents you already run</h2>
          <table>
            <thead>
              <tr>
                <th scope="col">Client</th>
                <th scope="col">Point it at Cachify</th>
                <th scope="col">Checked</th>
              </tr>
            </thead>
            <tbody>
              {AGENTS.map((agent) => (
                <tr key={agent.name}>
                  <th scope="row">{agent.name}</th>
                  <td>
                    <code>{agent.setting}</code>
                    {"where" in agent ? ` ${agent.where}` : null}
                  </td>
                  <td>
                    {agent.result}
                    <span className="detail">{agent.detail}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="note">
            Anthropic, OpenAI Chat, OpenAI Responses and Gemini are passed through as they are;
            Cachify does not translate between providers.
          </p>
        </section>

        <section id="start" className="start wrap" aria-labelledby="start-title">
          <h2 id="start-title">Quick start</h2>
          <div className="code-block">
            <pre>
              <code>{QUICKSTART}</code>
            </pre>
            <CopyButton text={QUICKSTART} />
          </div>
          <p className="note">
            Without Docker: <code>uv sync</code> and <code>uv run pcg serve</code>. Setup and
            every setting are in the <a href={`${REPO}#quick-start`}>README</a>.
          </p>
        </section>
      </main>

      <footer className="foot wrap">
        <p>Cachify is MIT licensed.</p>
        <nav aria-label="Documentation">
          <a href={REPO}>Source</a>
          <a href={`${DOCS}/SAVINGS.md`}>Measured savings</a>
          <a href={`${DOCS}/SECURITY.md`}>Security</a>
          <a href={`${REPO}/releases`}>Releases</a>
        </nav>
      </footer>
    </>
  );
}
