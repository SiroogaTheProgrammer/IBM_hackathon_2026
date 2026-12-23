import path from "node:path";
import type { NextConfig } from "next";

/**
 * The stroke encoder's feature extraction lives in `big-boy-ts/src/shared`, and
 * it has to be *that* code rather than a copy: the whole point of the package is
 * that the features the browser computes at test time and the features the
 * trainer computed at training time come from one compiled source
 * (`big-boy-ts/README.md`, and description.md §3.2). So the demo imports across
 * the repo instead of vendoring.
 *
 * Turbopack needs two things for that: a `root` that contains both packages, so
 * a path outside `demo-site/` is resolvable at all, and an explicit alias,
 * because it does not read `tsconfig.json` paths that escape the project.
 */
const repoRoot = path.join(import.meta.dirname, "..");

const isDev = process.env.NODE_ENV === "development";

/**
 * Next's inline bootstrap scripts need a per-request nonce to drop
 * 'unsafe-inline', which would make /login dynamic; the site renders no user
 * input as markup, so the policy instead limits what may be loaded, contacted
 * and framed. The theme images are the only third-party origin.
 */
const contentSecurityPolicy = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob: https://mycourses.aalto.fi",
  "font-src 'self'",
  `connect-src 'self'${isDev ? " ws:" : ""}`,
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join("; ");

const securityHeaders = [
  { key: "Content-Security-Policy", value: contentSecurityPolicy },
  { key: "X-Frame-Options", value: "DENY" },
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
  { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
  // A look-alike of a real sign-in page should not turn up in search results.
  { key: "X-Robots-Tag", value: "noindex, nofollow" },
];

const nextConfig: NextConfig = {
  reactCompiler: true,
  poweredByHeader: false,
  headers: async () => [{ source: "/:path*", headers: securityHeaders }],
  turbopack: {
    root: repoRoot,
    resolveAlias: {
      "@encoder": path.join(repoRoot, "big-boy-ts", "src", "shared"),
    },
  },
};

export default nextConfig;
