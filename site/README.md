# Cachify site

The public landing page for Cachify: one static Next.js page, no data fetching, no third-party
requests. It is separate from `dashboard/`, which reads a running gateway's admin API.

```sh
pnpm -C site install
pnpm -C site dev      # http://127.0.0.1:3002
pnpm -C site build
```

## Deploying to Vercel

Import the repository in Vercel and set **Root Directory** to `site`. The framework (Next.js),
install command (`pnpm install`) and build command (`next build`) are detected; no environment
variables are needed. Pushes to `main` that touch `site/` then deploy to production, and pull
requests get preview URLs.

The numbers and the chart on the page come from the live run in
[docs/LIVE-RUN.md](../docs/LIVE-RUN.md); `public/live-run-cache.svg` is a copy of
`docs/images/live-run-cache.svg`. Update both when that run is redone.
