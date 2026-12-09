import { existsSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

/**
 * `/robots.txt` (2026-12-09): Tripsmith stays out of search. Crawlers were almost all of its
 * traffic, and each visit to an expired page woke the api from cold; that used up the Vercel
 * Hobby account's Fluid Active CPU. See app/robots.ts.
 */
type Rule = { userAgent?: string | string[]; allow?: string | string[]; disallow?: string | string[] };

async function rules(): Promise<Rule[]> {
  const { default: robots } = await import('@/app/robots');
  const out = robots();
  return Array.isArray(out.rules) ? out.rules : [out.rules];
}

describe('robots', () => {
  it('closes the whole site to every crawler', async () => {
    const all = (await rules()).find((r) => r.userAgent === '*');
    expect(all?.disallow).toBe('/');
    expect(all?.allow).toBeUndefined();
  });

  it('lets the link-preview bots fetch a shared page', async () => {
    const preview = (await rules()).find((r) => Array.isArray(r.userAgent));
    expect(preview?.allow).toBe('/');
    for (const bot of ['facebookexternalhit', 'LinkedInBot', 'Twitterbot', 'WhatsApp']) {
      expect(preview?.userAgent).toContain(bot);
    }
  });

  it('points at no sitemap', async () => {
    const { default: robots } = await import('@/app/robots');
    expect(robots().sitemap).toBeUndefined();
  });
});

describe('no crawler invitations', () => {
  it('serves no sitemap and no llms.txt', () => {
    expect(existsSync(resolve(__dirname, '../src/app/sitemap.ts'))).toBe(false);
    expect(existsSync(resolve(__dirname, '../public/llms.txt'))).toBe(false);
  });
});
