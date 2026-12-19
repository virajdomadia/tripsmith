import { readdirSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { cleanAnalyticsUrl } from '@/lib/analytics-url';

const ORIGIN = 'https://tripsmith.example';

/** Every page under src/app, as a path pattern: route groups dropped, `[param]` kept. */
const PAGES = readdirSync(path.resolve(__dirname, '../src/app'), { recursive: true })
  .map((file) => `/${String(file).replaceAll('\\', '/')}`)
  .filter((file) => file.endsWith('/page.tsx'))
  .map((file) => file.replace(/\/page\.tsx$/, '').replace(/\/\([^/]+\)/g, '') || '/');

describe('cleanAnalyticsUrl', () => {
  it.each([
    ['/pay/TB-ABC234', '/pay/[ref]'],
    ['/account/bookings/TB-ABC234', '/account/bookings/[ref]'],
    ['/admin/bookings/TB-ABC234', '/admin/bookings/[ref]'],
    ['/admin/enquiries/42', '/admin/enquiries/[id]'],
    ['/admin/departures/42/manifest', '/admin/departures/[id]/manifest'],
  ])('hides the reference or id in %s', (from, to) => {
    expect(cleanAnalyticsUrl(ORIGIN + from)).toBe(ORIGIN + to);
    expect(cleanAnalyticsUrl(from)).toBe(to);
  });

  it('drops the query and the hash', () => {
    expect(cleanAnalyticsUrl(`${ORIGIN}/enquiry/thanks?ref=TS-ABC234&name=Asha#top`)).toBe(
      `${ORIGIN}/enquiry/thanks`,
    );
    expect(cleanAnalyticsUrl(`${ORIGIN}/pay/TB-ABC234#x?y`)).toBe(`${ORIGIN}/pay/[ref]`);
    expect(cleanAnalyticsUrl(`${ORIGIN}/?a=1`)).toBe(`${ORIGIN}/`);
  });

  // Walks the real routes, so a new page with a private segment fails here until it is covered.
  it.each(PAGES)('keeps only public slugs readable: %s', (page) => {
    const visited = page.replace(/\[\w+\]/g, 'sample-value');
    const expected = page.replace('[slug]', 'sample-value');
    expect(cleanAnalyticsUrl(ORIGIN + visited)).toBe(ORIGIN + expected);
  });
});
