// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

const at = { path: '', params: {} as Record<string, string> };
vi.mock('next/navigation', () => ({
  usePathname: () => at.path,
  useParams: () => at.params,
}));
const analytics = vi.hoisted(() => vi.fn<(props: object) => null>(() => null));
vi.mock('@vercel/analytics/next', () => ({ Analytics: analytics }));

import { PageAnalytics } from '../src/components/PageAnalytics';

type Props = { beforeSend: (event: object) => object; route?: string };

function propsAt(path: string, params: Record<string, string> = {}): Props {
  Object.assign(at, { path, params });
  render(<PageAnalytics />);
  return analytics.mock.lastCall?.[0] as Props;
}

afterEach(cleanup);

it('cleans the URL of every event', () => {
  const { beforeSend } = propsAt('/pay/TB-ABC234', { ref: 'TB-ABC234' });
  expect(
    beforeSend({ type: 'pageview', url: 'https://tripsmith.example/pay/TB-ABC234?x=1' }),
  ).toEqual({ type: 'pageview', url: 'https://tripsmith.example/pay/[ref]' });
});

it('leaves the route to the package when the page has params', () => {
  expect(propsAt('/packages/goa', { slug: 'goa' })).not.toHaveProperty('route');
});

it('cleans the route of an unmatched address, which beforeSend never sees', () => {
  expect(propsAt('/pay/TB-ABC234/typo').route).toBe('/pay/[ref]/typo');
});
