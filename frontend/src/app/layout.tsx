import type { Metadata } from "next";
// Fonts are bundled with the app (no CDN): serif for the wordmark and reading text, sans for the
// interface, mono for identifiers and code.
import "@fontsource-variable/newsreader/wght.css";
import "@fontsource-variable/newsreader/wght-italic.css";
import "@fontsource-variable/instrument-sans";
import "@fontsource-variable/jetbrains-mono";
import "./globals.css";
import { AppShell } from "./AppShell";
import { Providers } from "./providers";
import { runtimeConfigScript, serverRuntimeConfig } from "@/lib/runtime-config";

// Rendered per request so the injected runtime config comes from the environment at start-up,
// never from the build.
export const dynamic = "force-dynamic";

export const metadata: Metadata = {
  title: "Enterprise Local RAG",
  description: "Ask questions of your company's documents, on your own infrastructure",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <head>
        <script dangerouslySetInnerHTML={{ __html: runtimeConfigScript(serverRuntimeConfig()) }} />
      </head>
      <body>
        <a href="#main" className="skip-link">
          Skip to content
        </a>
        <Providers>
          <AppShell>{children}</AppShell>
        </Providers>
      </body>
    </html>
  );
}
