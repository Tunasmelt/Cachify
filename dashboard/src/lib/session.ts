import "server-only";

import { cookies } from "next/headers";
import { redirect } from "next/navigation";

import { ApiError } from "./api";

// The admin token itself is the session: kept in an httpOnly, SameSite=strict cookie that page
// scripts cannot read, and checked by the gateway on every call (REQ-SEC-01). The dashboard
// holds no secret of its own.
export const COOKIE = "pcg_admin";
export const MAX_AGE_S = 8 * 60 * 60;

export function cookieOptions() {
  return {
    httpOnly: true,
    sameSite: "strict" as const,
    // Set PCG_DASHBOARD_INSECURE_COOKIE=1 only to run a production build over plain http on
    // localhost; anywhere else serve the dashboard over https.
    secure: process.env.NODE_ENV === "production" && process.env.PCG_DASHBOARD_INSECURE_COOKIE !== "1",
    path: "/",
    maxAge: MAX_AGE_S,
  };
}

export async function requireToken(): Promise<string> {
  const token = (await cookies()).get(COOKIE)?.value;
  if (!token) redirect("/login");
  return token;
}

/** Load admin data; a rejected token sends the operator back to log in. */
export async function load<T>(call: () => Promise<T>): Promise<T> {
  try {
    return await call();
  } catch (error) {
    if (error instanceof ApiError && (error.status === 401 || error.status === 503)) {
      redirect("/logout?reason=expired");
    }
    throw error;
  }
}
