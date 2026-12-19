/**
 * The page address as Vercel Web Analytics and Speed Insights may see it: no query or hash
 * (names, enquiry references and filters travel there), and no booking reference or record id
 * in the path. Public slugs (packages, destinations, leaders) stay readable; under `/admin` the
 * same segments are record ids.
 */
export function cleanAnalyticsUrl(url: string): string {
  return url
    .replace(/[?#].*$/s, '')
    .replace(/\/(pay|bookings)\/(?!new(?:\/|$))[^/]+/, '/$1/[ref]')
    .replace(/\/admin\/(?!bookings\/)([^/]+)\/(?!new(?:\/|$))[^/]+/, '/admin/$1/[id]');
}
