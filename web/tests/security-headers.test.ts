/**
 * H4: the response headers every page and route handler carries (docs/12).
 *
 * These live in `next.config.ts`, where nothing about them is self-explaining — a later edit
 * could widen `script-src` or drop `frame-ancestors` and no other test would notice. Each
 * assertion below is a decision recorded in docs/12, not a restatement of the config.
 */
import { describe, expect, it } from 'vitest';
import nextConfig from '../next.config';
import { nth } from './nth';

async function headers(): Promise<Record<string, string>> {
  const groups = await nextConfig.headers!();
  expect(groups).toHaveLength(1);
  // Every page and route handler except `/api/*`, which is rewritten to the api and carries the
  // api's own headers — two CSP headers on one response would be enforced as their intersection.
  expect(nth(groups, 0).source).toBe('/((?!api/).*)');
  return Object.fromEntries(nth(groups, 0).headers.map((h) => [h.key.toLowerCase(), h.value]));
}

function csp(all: Record<string, string>): Record<string, string> {
  const header = all['content-security-policy'];
  if (header === undefined) throw new Error('no Content-Security-Policy header');
  return Object.fromEntries(
    header
      .split(';')
      .map((part) => part.trim())
      .filter(Boolean)
      .map((part) => {
        const [name, ...values] = part.split(/\s+/);
        return [name, values.join(' ')];
      }),
  );
}

describe('security headers', () => {
  it('locks down framing, plugins, base and form targets', async () => {
    const all = await headers();
    const directives = csp(all);
    expect(directives['frame-ancestors']).toBe("'none'"); // clickjacking
    expect(all['x-frame-options']).toBe('DENY'); // same, for browsers without frame-ancestors
    expect(directives['object-src']).toBe("'none'");
    expect(directives['base-uri']).toBe("'self'"); // no injected <base> redirecting relative URLs
    expect(directives['form-action']).toBe("'self'"); // the enquiry form cannot be retargeted
  });

  it('allows only the origins the site actually loads from', async () => {
    const directives = csp(await headers());
    expect(directives['default-src']).toBe("'self'");
    // Photos are served same-origin by the optimizer; the Blob host is the upstream an image
    // would be fetched from if one ever bypassed it. Nothing creates object URLs, so no `blob:`.
    expect(directives['img-src']).toContain('https://*.public.blob.vercel-storage.com');
    expect(directives['img-src']).toContain('data:');
    expect(directives['img-src']).not.toContain('blob:');
    expect(directives['font-src']).toBe("'self'"); // next/font self-hosts DM Sans
    // Two cross-origin callers: the concierge streams `POST /chat` from the api's own origin
    // (v3 C2 — the `/api` rewrite would hide the visitor's IP and buffer the stream), and
    // Razorpay Checkout (B5) calls its api and logs to lumberjack from this page. Vercel
    // Analytics posts to /_vercel/insights on this origin. The api origin comes from API_URL
    // (unset under test, so the local default).
    expect(directives['connect-src']).toBe(
      "'self' http://localhost:8000 https://api.razorpay.com https://lumberjack.razorpay.com",
    );
    // /contact embeds a keyless Google Maps iframe (components/site/contact/MapEmbed.tsx), so
    // frame-src cannot be 'none'. Both hosts: the embed URL redirects maps.google.com →
    // www.google.com and the redirect target is checked again. Dropping the map tightens this.
    // Razorpay Checkout draws its payment window as a frame from api.razorpay.com (B5).
    expect(directives['frame-src']).toBe(
      'https://maps.google.com https://www.google.com https://api.razorpay.com',
    );
  });

  it("keeps 'unsafe-eval' out of the shipped policy", async () => {
    // `next dev` needs it for React Refresh; nothing in a production build does, and the switch
    // is on NODE_ENV === 'development' so a test run reads the policy the site actually serves.
    const directives = csp(await headers());
    expect(directives['script-src']).not.toContain("'unsafe-eval'");
    // Remote scripts: only Razorpay Checkout and the risk bundle it loads (B5, on Pay).
    expect(directives['script-src']).toBe(
      "'self' 'unsafe-inline' https://checkout.razorpay.com https://cdn.razorpay.com",
    );
    expect(directives['style-src']).toBe("'self' 'unsafe-inline'");
  });

  it('sets the non-CSP headers', async () => {
    const all = await headers();
    expect(all['x-content-type-options']).toBe('nosniff');
    expect(all['referrer-policy']).toBe('strict-origin-when-cross-origin');
    // Not plain `same-origin`: Razorpay Checkout's bank / 3-D Secure popup must keep its opener.
    expect(all['cross-origin-opener-policy']).toBe('same-origin-allow-popups');
    expect(all['permissions-policy']).toContain('geolocation=()');
    // Removed with FLoC; Chrome logs "Unrecognized feature" for it on every response.
    expect(all['permissions-policy']).not.toContain('interest-cohort');
  });

  it('keeps every page and file out of search (2026-12-09, see app/robots.ts)', async () => {
    const all = await headers();
    expect(all['x-robots-tag']).toBe('noindex, nofollow');
  });

  it('leaves HSTS to the platform and hides the framework banner', async () => {
    // Vercel already sends `Strict-Transport-Security: max-age=63072000; includeSubDomains;
    // preload` on every response (verified on production in H4). Setting it here too would
    // append a second, identical header rather than a stronger one.
    const all = await headers();
    expect(all['strict-transport-security']).toBeUndefined();
    expect(nextConfig.poweredByHeader).toBe(false);
  });
});
