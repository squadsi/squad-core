import type { Metadata, Viewport } from "next";
import { cookies } from "next/headers";
import { Inter, JetBrains_Mono } from "next/font/google";
import { AuthHygiene } from "@/v2/AuthHygiene";
import { dirFor, langFrom } from "@/v2/i18n";

const inter = Inter({ subsets: ["latin"], variable: "--font-inter", display: "swap" });
const mono = JetBrains_Mono({ subsets: ["latin"], variable: "--font-jetbrains", display: "swap" });

// Per-request render: the CSP nonce (src/middleware.ts) must be stamped on every script.
export const dynamic = "force-dynamic";

export const metadata: Metadata = {
  title: "squad-core · Ops",
  description: "squad-core operations console",
};

// viewport-fit=cover so env(safe-area-inset-*) is non-zero on notched phones.
export const viewport: Viewport = {
  width: "device-width", initialScale: 1, viewportFit: "cover",
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#FAF7F2" },
    { media: "(prefers-color-scheme: dark)", color: "#12100E" },
  ],
};

/**
 * The ONE root layout of Ops (html/body, locale + dir from the ops_lang cookie).
 * The Ops shell (sidebar, top bar, ⌘K) is added by app/(ops)/layout.tsx for every
 * page except /login. There is no other shell — Ops v1 was removed 2026-10-26.
 */
export default async function RootLayout({ children }: { children: React.ReactNode }) {
  const lang = langFrom((await cookies()).get("ops_lang")?.value);
  return (
    <html lang={lang} dir={dirFor(lang)}>
      <body className={`${inter.variable} ${mono.variable}`} style={{ margin: 0 }}>
        <AuthHygiene />
        {children}
      </body>
    </html>
  );
}
