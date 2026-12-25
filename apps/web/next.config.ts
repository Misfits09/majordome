import path from "path";
import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  output: "standalone",
  outputFileTracingRoot: path.join(__dirname, "../../"),
  reactStrictMode: true,
  transpilePackages: ["@monaco-editor/react"],
  devIndicators: false,
  // `next dev` otherwise writes an AGENTS.md of its own into the app; the repository has one.
  agentRules: false,
  experimental: { agentUpgrade: false },
  // Pages retired when the settings were reorganized by owner; old links and bookmarks still land.
  async redirects() {
    return [
      { source: "/settings/user/agents", destination: "/settings/agents?owner=me", permanent: false },
      { source: "/settings/org/users", destination: "/settings/members", permanent: false },
    ];
  },
};

export default nextConfig;

