"use server";

import { cookies } from "next/headers";
import { redirect } from "next/navigation";

import { checkToken } from "@/lib/api";
import { COOKIE, cookieOptions } from "@/lib/session";

export type LoginState = { error: string | null };

export async function login(_state: LoginState, form: FormData): Promise<LoginState> {
  const token = String(form.get("token") ?? "").trim();
  const result = await checkToken(token);
  if (!result.ok) return { error: result.message };
  (await cookies()).set(COOKIE, token, cookieOptions());
  redirect("/");
}

export async function logout(): Promise<void> {
  (await cookies()).delete(COOKIE);
  redirect("/login");
}
