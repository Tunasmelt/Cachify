import { type NextRequest, NextResponse } from "next/server";

import { COOKIE } from "@/lib/session";

// Reached when the gateway rejects the saved token: drop it and go back to the login page.
export function GET(request: NextRequest) {
  const target = new URL("/login", request.url);
  if (request.nextUrl.searchParams.get("reason") === "expired") {
    target.searchParams.set("reason", "expired");
  }
  const response = NextResponse.redirect(target);
  response.cookies.delete(COOKIE);
  return response;
}
