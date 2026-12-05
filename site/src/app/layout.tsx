import type { Metadata, Viewport } from "next";
import type { ReactNode } from "react";

import "./globals.css";

export const metadata: Metadata = {
  title: "Cachify: find the byte that broke your prompt cache",
  description:
    "An open-source gateway for Claude Code, Codex CLI, Gemini CLI and your own LLM apps. Change one base URL; Cachify records every request and names the change that made your provider re-read the whole prompt.",
};

export const viewport: Viewport = {
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#fbfbfa" },
    { media: "(prefers-color-scheme: dark)", color: "#111110" },
  ],
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
