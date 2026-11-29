import { fileURLToPath } from "node:url";

/**
 * Note on the API proxy: it is a Route Handler (`app/api/v1/[...path]/route.ts`), not a
 * `rewrites()` entry. A rewrite bakes its destination into the build output, so a host that builds
 * without `API_INTERNAL_URL` ships a proxy pointing at the build machine's loopback and every API
 * call fails at runtime. The handler resolves the target per request instead. Do not reintroduce a
 * rewrite for `/api/v1`; there would then be two mechanisms whose precedence is not obvious.
 */
/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  outputFileTracingRoot: fileURLToPath(new URL(".", import.meta.url)),
  // Required by frontend/Dockerfile: the runner stage copies .next/standalone, which Next only
  // emits when standalone output is enabled. Without this the image builds an empty server.
  output: "standalone",
  // Large uploads go through the proxy too; the default body limit is too small for a video.
  experimental: { proxyTimeout: 600_000 },
};

export default nextConfig;
