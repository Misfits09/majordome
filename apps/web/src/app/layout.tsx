import type { Metadata } from "next";
import { Hanken_Grotesk, JetBrains_Mono } from "next/font/google";
import "./globals.css";

export const metadata: Metadata = {
  title: "Majordome | AI Agent Cockpit",
  description: "Next-Generation Autonomous AI Agent Platform",
  icons: {
    icon: [
      { url: "/favicon.ico", sizes: "any" },
      { url: "/icon.svg", type: "image/svg+xml" },
      { url: "/favicon-32x32.png", type: "image/png", sizes: "32x32" },
      { url: "/favicon-16x16.png", type: "image/png", sizes: "16x16" },
    ],
    shortcut: "/favicon.ico",
    apple: "/apple-touch-icon.png",
  },
};

import { AuthProvider } from "../components/AuthProvider";
import { LaunchAnimationHost } from "../components/LaunchAnimation";
import { ViewportSync } from "../components/ViewportSync";

// next/font downloads the font files at build time and serves them from this app, so the
// cockpit makes no request to Google at runtime (it must work with no internet access).
const sans = Hanken_Grotesk({ subsets: ["latin"], variable: "--font-hanken", display: "swap" });
const mono = JetBrains_Mono({ subsets: ["latin"], variable: "--font-jetbrains", display: "swap" });

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html
      lang="en"
      suppressHydrationWarning
      className={`${sans.variable} ${mono.variable}`}
    >
      <head>
        <link rel="icon" href="/favicon.ico" sizes="any" />
        <link rel="icon" href="/icon.svg" type="image/svg+xml" />
        <link rel="apple-touch-icon" href="/apple-touch-icon.png" />
        <script
          dangerouslySetInnerHTML={{
            __html: `
              (function() {
                try {
                  var mode = localStorage.getItem('theme_mode');
                  var isDark = mode === 'dark' || (!mode || mode === 'system') && window.matchMedia('(prefers-color-scheme: dark)').matches;
                  if (isDark) {
                    document.documentElement.classList.add('dark');
                  } else {
                    document.documentElement.classList.remove('dark');
                  }
                } catch(e) {}
              })();
            `,
          }}
        />
      </head>
      {/* Browser extensions write their own attributes on <body> before React hydrates. This
          ignores mismatches of the body's own attributes only, never of its children. */}
      <body suppressHydrationWarning className="bg-void text-foreground antialiased selection:bg-primary/25 selection:text-foreground">
        <ViewportSync />
        <AuthProvider>{children}</AuthProvider>
        <LaunchAnimationHost />
      </body>
    </html>
  );
}

