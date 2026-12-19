'use client';

import { Analytics, type BeforeSend } from '@vercel/analytics/next';
import { useParams, usePathname } from 'next/navigation';
import { cleanAnalyticsUrl } from '@/lib/analytics-url';

const beforeSend: BeforeSend = (event) => ({ ...event, url: cleanAnalyticsUrl(event.url) });

/**
 * A client component because the root layout, a server one, cannot pass a function down.
 *
 * The package also sends a `route`, which skips `beforeSend`. With params it is the pattern
 * (`/pay/[ref]`); without any (a 404 such as `/pay/<ref>/typo`) it is the raw path, so it is
 * cleaned here. `route` works in 2.0.1 but is missing from its types, hence the spread.
 */
export function PageAnalytics() {
  const path = usePathname();
  const matched = Object.keys(useParams() ?? {}).length > 0;
  return (
    <Analytics beforeSend={beforeSend} {...(matched ? {} : { route: cleanAnalyticsUrl(path) })} />
  );
}
