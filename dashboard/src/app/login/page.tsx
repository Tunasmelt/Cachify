import { param } from "@/lib/format";

import { LoginForm } from "./LoginForm";

export default async function LoginPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const reason = param((await searchParams).reason);
  const notice = reason === "expired" ? "The gateway rejected the saved token. Sign in again." : null;
  return (
    <main className="narrow">
      <h1>Cachify</h1>
      <p className="muted">
        Sign in with the gateway&apos;s <code>PCG_ADMIN_TOKEN</code>. The dashboard sends it to
        the gateway on each request and keeps it in an httpOnly cookie.
      </p>
      <LoginForm notice={notice} />
    </main>
  );
}
