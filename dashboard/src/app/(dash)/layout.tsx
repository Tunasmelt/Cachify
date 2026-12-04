import Link from "next/link";
import type { ReactNode } from "react";

import { logout } from "@/app/login/actions";
import { requireToken } from "@/lib/session";

// Every page under here needs the admin token (G5: dashboard behind the admin token).
export default async function DashboardLayout({ children }: { children: ReactNode }) {
  await requireToken();
  return (
    <>
      <header className="top">
        <strong>Cachify</strong>
        <nav aria-label="Sections">
          <Link href="/">Overview</Link>
          <Link href="/busts">Busts</Link>
          <Link href="/requests">Requests</Link>
        </nav>
        <form action={logout}>
          <button type="submit" className="link">
            Sign out
          </button>
        </form>
      </header>
      <main>{children}</main>
    </>
  );
}
