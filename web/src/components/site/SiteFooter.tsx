import Link from 'next/link';
import { api } from '@/lib/api';
import { BUSINESS, whatsappHref } from '@/lib/business';
import { BrandMark } from './BrandMark';
import { Container } from './Container';

type Links = readonly (readonly [href: string, label: string])[];

const COMPANY: Links = [
  ['/destinations', 'Destinations'],
  ['/packages', 'Holiday packages'],
  ['/leaders', 'Trip leaders'],
  ['/about', 'About'],
  ['/contact', 'Contact'],
  ['/developers', 'For AI assistants'],
];

const POLICIES: Links = [
  ['/terms', 'Terms of service'],
  ['/privacy', 'Privacy policy'],
  ['/cancellation-policy', 'Cancellation & refunds'],
];

/** The footer never breaks a page: no api (CI builds, outages) → no destination links. */
async function destinationLinks(): Promise<Links> {
  try {
    const { items } = await api('/destinations', { tags: ['destinations'], revalidate: 86400 });
    return items.map((d) => [`/destinations/${d.slug}`, d.name] as const);
  } catch {
    return [];
  }
}

function Column({ title, links }: { title: string; links: Links }) {
  return (
    <div>
      <b className="mb-2.5 block font-bold text-white">{title}</b>
      {/* Review 2026-11-27 (M8): 44px tap targets on touch sizes (24px from `lg`). */}
      <ul className="grid lg:gap-0.5">
        {links.map(([href, label]) => (
          <li key={href}>
            <Link
              href={href}
              className="inline-flex min-h-11 items-center hover:text-white lg:min-h-0 lg:py-1"
            >
              {label}
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Full footer (S1): contact block, destinations, company, policies, fine print. No year baked in. */
export async function SiteFooter() {
  const destinations = await destinationLinks();
  return (
    <footer
      // Review 2026-11-27 (H1): nothing floats in the corner on a phone now (the chat button is in
      // the header), so only the safe area is padded.
      className="focus-ring-light mt-20 bg-ink pt-12 pb-[max(24px,env(safe-area-inset-bottom))] text-sm text-[#b7c0c8]"
    >
      <Container>
        <div className="grid gap-7 md:grid-cols-[2fr_1fr_1fr_1fr]">
          <div>
            <span className="mb-2.5 flex items-center gap-2 font-extrabold text-white">
              <BrandMark size={22} />
              {BUSINESS.legalName}
            </span>
            <address className="leading-relaxed not-italic">
              {BUSINESS.address}, {BUSINESS.city}
              <br />
              <a
                href={BUSINESS.phoneHref}
                className="inline-flex min-h-11 items-center hover:text-white lg:min-h-0 lg:py-0.5"
              >
                {BUSINESS.phoneDisplay}
              </a>
              {' · '}
              <a
                href={whatsappHref()}
                className="inline-flex min-h-11 items-center hover:text-white lg:min-h-0 lg:py-0.5"
              >
                WhatsApp
              </a>
              {' · '}
              <a
                href={`mailto:${BUSINESS.email}`}
                className="inline-flex min-h-11 items-center hover:text-white lg:min-h-0 lg:py-0.5"
              >
                {BUSINESS.email}
              </a>
              <br />
              {BUSINESS.hours}
            </address>
          </div>
          {destinations.length > 0 && <Column title="Destinations" links={destinations} />}
          <Column title="Company" links={COMPANY} />
          <Column title="Policies" links={POLICIES} />
        </div>
        <div className="mt-8 flex flex-wrap justify-between gap-2.5 border-t border-[#2a3944] pt-4 text-xs">
          {/* Review 2026-11-27 (L3): the demo login stays on /admin/login (prefilled there). */}
          <span>
            © {BUSINESS.legalName}. A portfolio demo by Viraj Domadia.{' '}
            <Link
              href="/admin/login"
              className="inline-flex min-h-11 items-center hover:text-white"
            >
              Try the owner admin
            </Link>
          </span>
          <span>Photos: Wikimedia Commons contributors (CC BY / CC BY-SA)</span>
        </div>
      </Container>
    </footer>
  );
}
