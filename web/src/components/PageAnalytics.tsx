'use client';

import { Analytics } from '@vercel/analytics/next';
import { SpeedInsights } from '@vercel/speed-insights/next';
import { useParams, usePathname } from 'next/navigation';
import { cleanAnalyticsUrl } from '@/lib/analytics-url';

const beforeSend = <E extends { url: string }>(event: E): E => ({
  ...event,
  url: cleanAnalyticsUrl(event.url),
});

/**
 * Vercel Web Analytics (page views) and Speed Insights (page speed). A client component because
 * the root layout, a server one, cannot pass a function down.
 *
 * Both packages also send a `route`, which `beforeSend` does not clean. With params it is the
 * pattern (`/pay/[ref]`); without any (a 404 such as `/pay/<ref>/typo`) it is the raw path, so it
 * is cleaned here. `route` works in 2.0.1 / 2.1.1 but is missing from their types, hence the spread.
 *
 * `softNavs` off: only full page loads are measured, to stay inside the free event allowance.
 */
export function PageAnalytics() {
  const path = usePathname();
  const matched = Object.keys(useParams() ?? {}).length > 0;
  const props = { beforeSend, ...(matched ? {} : { route: cleanAnalyticsUrl(path) }) };
  return (
    <>
      <Analytics {...props} />
      <SpeedInsights {...props} softNavs={false} />
    </>
  );
}
