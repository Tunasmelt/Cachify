"use client";

import { useActionState } from "react";

import { login, type LoginState } from "./actions";

export function LoginForm({ notice }: { notice: string | null }) {
  const [state, action, pending] = useActionState<LoginState, FormData>(login, { error: null });
  return (
    <form action={action} className="login">
      <label htmlFor="token">Admin token</label>
      <input
        id="token"
        name="token"
        type="password"
        autoComplete="current-password"
        required
        autoFocus
      />
      <button type="submit" disabled={pending}>
        {pending ? "Checking…" : "Sign in"}
      </button>
      {state.error ? (
        <p className="failure" role="alert">
          {state.error}
        </p>
      ) : notice ? (
        <p className="muted">{notice}</p>
      ) : null}
    </form>
  );
}
