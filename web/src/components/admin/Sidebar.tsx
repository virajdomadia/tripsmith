import {
  CalendarDays,
  ChartColumn,
  Eye,
  Inbox,
  LayoutGrid,
  LogOut,
  MapPin,
  MessageSquareQuote,
  MessagesSquare,
  PlugZap,
  Package,
  Ticket,
  TicketPercent,
  UserRound,
} from 'lucide-react';
import Link from 'next/link';
import { BrandMark } from '@/components/site/BrandMark';
import type { SessionInfo } from '@/lib/auth/session';
import { NavLink } from './NavLink';

export const NAV = [
  { href: '/admin', label: 'Dashboard', icon: LayoutGrid, exact: true },
  { href: '/admin/packages', label: 'Packages', icon: Package },
  { href: '/admin/destinations', label: 'Destinations', icon: MapPin },
  { href: '/admin/leaders', label: 'Trip leaders', icon: UserRound },
  { href: '/admin/bookings', label: 'Bookings', icon: Ticket },
  { href: '/admin/calendar', label: 'Calendar', icon: CalendarDays },
  { href: '/admin/reports', label: 'Reports', icon: ChartColumn },
  { href: '/admin/enquiries', label: 'Enquiries', icon: Inbox },
  { href: '/admin/conversations', label: 'Trip planner chats', icon: MessagesSquare },
  { href: '/admin/reviews', label: 'Reviews', icon: MessageSquareQuote },
  { href: '/admin/coupons', label: 'Coupons', icon: TicketPercent },
] as const;

const initials = (name: string) =>
  name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0]!.toUpperCase())
    .join('');

/** Mockup `.adm .sb`: ink background, cobalt active item, marigold count, owner card, sign out.
 *  QA 2026-11-19: below `lg` the eleven items used to wrap into a block that filled the whole
 *  first screen of a phone. There it is now two short rows — brand, View site and Sign out, then
 *  the nav as one horizontal scroller (the active item scrolls itself into view, NavLink). */
export function Sidebar({ session }: { session: SessionInfo }) {
  const { user, newEnquiries, bookingsAttention, reviewsPending } = session;
  // Owner-only counts from `GET /auth/session`: new enquiries, and bookings with a refund to
  // record or a cancellation to answer (B10), and reviews waiting for a decision (B13).
  const counts: Record<string, number | undefined> = {
    '/admin/enquiries': newEnquiries ?? undefined,
    '/admin/bookings': bookingsAttention ?? undefined,
    '/admin/reviews': reviewsPending ?? undefined,
  };
  return (
    <aside className="focus-ring-light flex flex-row flex-wrap items-center gap-1 bg-ink px-3 pt-2 pb-1.5 text-ink-soft lg:sticky lg:top-0 lg:h-dvh lg:flex-col lg:items-stretch lg:px-3.5 lg:py-[18px]">
      <Link
        href="/admin"
        className="mb-0 flex items-center gap-2 px-2 text-lg font-extrabold text-white lg:mb-4"
      >
        <BrandMark size={24} />
        Tripsmith
      </Link>
      <nav
        className="order-last -mx-3 flex w-[calc(100%+1.5rem)] flex-row flex-nowrap gap-1 overflow-x-auto px-3 pb-1 [scrollbar-width:none] lg:order-none lg:mx-0 lg:w-auto lg:flex-col lg:overflow-visible lg:px-0 lg:pb-0"
        aria-label="Admin"
      >
        {NAV.map(({ href, label, icon: Icon, ...rest }) => (
          <NavLink
            key={href}
            href={href}
            exact={'exact' in rest ? rest.exact : false}
            count={counts[href]}
          >
            <Icon className="size-4" aria-hidden />
            {label}
          </NavLink>
        ))}
      </nav>
      <span className="hidden flex-1 lg:block" />
      <Link
        href="/admin/connected-apps"
        title="Connected apps"
        className="ml-auto flex items-center gap-2.5 rounded-[10px] px-3 py-2.5 lg:ml-0 text-sm font-semibold transition-colors hover:bg-white/[.06] hover:text-white"
      >
        <PlugZap className="size-4" aria-hidden />
        {/* Icon only on a phone: the top row has no room for a fourth label. */}
        <span className="sr-only lg:not-sr-only">Connected apps</span>
      </Link>
      <Link
        href="/"
        className=" flex items-center gap-2.5 rounded-[10px] px-3 py-2.5 lg:ml-0 text-sm font-semibold transition-colors hover:bg-white/[.06] hover:text-white"
      >
        <Eye className="size-4" aria-hidden />
        View site
      </Link>
      <div className="hidden items-center gap-2.5 border-t border-ink-line px-3 py-2.5 text-[13px] lg:flex">
        <span className="grid size-8 place-items-center rounded-full bg-action text-xs font-extrabold text-ink">
          {initials(user.name)}
        </span>
        <span className="min-w-0">
          <b className="block truncate text-white">{user.name}</b>
          <span className="block truncate">{user.email}</span>
        </span>
      </div>
      <form method="post" action="/api/auth/logout">
        <button
          type="submit"
          className="flex w-full items-center gap-2.5 rounded-[10px] px-3 py-2.5 text-sm font-semibold transition-colors hover:bg-white/[.06] hover:text-white"
        >
          <LogOut className="size-4" aria-hidden />
          Sign out
        </button>
      </form>
    </aside>
  );
}
