import type { NextConfig } from 'next';

const dev = process.env.NODE_ENV !== 'production';
const securityHeaders = [
  { key: 'X-Frame-Options', value: 'DENY' },
  { key: 'X-Content-Type-Options', value: 'nosniff' },
  { key: 'Referrer-Policy', value: 'strict-origin-when-cross-origin' },
  { key: 'Permissions-Policy', value: 'camera=(), geolocation=(), microphone=(self)' },
  // ponytail: 'unsafe-inline' scripts because Next injects inline bootstrap scripts; move to nonces if this ever holds secrets in the page.
  // `next dev` also needs 'unsafe-eval'; ws://localhost is the local LiveKit in docker-compose.
  { key: 'Content-Security-Policy', value: `default-src 'self'; script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ''}; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self' wss: ws://localhost:* ws://127.0.0.1:*; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'` },
];

const config: NextConfig = {
  agentRules: false,
  devIndicators: false,
  poweredByHeader: false,
  async headers() {
    return [{ source: '/:path*', headers: securityHeaders }];
  },
};

export default config;
