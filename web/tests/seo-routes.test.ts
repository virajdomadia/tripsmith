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
  it('closes the whole site to every crawler, link-preview bots included (2026-12-13)', async () => {
    const all = await rules();
    expect(all).toEqual([{ userAgent: '*', disallow: '/' }]);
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

  it('generates no share card that reads the api', () => {
    for (const route of ['packages', 'destinations']) {
      const card = resolve(__dirname, `../src/app/(site)/${route}/[slug]/opengraph-image.tsx`);
      expect(existsSync(card)).toBe(false);
    }
  });

  it('says noindex, nofollow on the package list and every filtered view', async () => {
    const { metadata } = await import('@/app/(site)/packages/page');
    expect(metadata.robots).toEqual({ index: false, follow: false });
  });
});

describe('no build-time api reads', () => {
  it('prerenders no package, destination or leader page at build', async () => {
    for (const mod of [
      await import('@/app/(site)/packages/[slug]/page'),
      await import('@/app/(site)/destinations/[slug]/page'),
      await import('@/app/(site)/leaders/[slug]/page'),
    ]) {
      expect(await mod.generateStaticParams()).toEqual([]);
    }
  });
});
