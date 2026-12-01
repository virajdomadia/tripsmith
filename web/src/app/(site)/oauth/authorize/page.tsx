import type { Metadata } from 'next';
import Link from 'next/link';
import { Container } from '@/components/site/Container';
import { api, ApiRequestError } from '@/lib/api';
import { ACCOUNT_SIGN_IN, CONSENT_PATH, LOGIN_PATH } from '@/lib/auth/gate';
import { getSession } from '@/lib/auth/session';

type Search = Record<string, string | string[] | undefined>;

export const dynamic = 'force-dynamic';

export const metadata: Metadata = {
  title: 'Connect an assistant',
  robots: { index: false, follow: false },
};

/** What a connected assistant may do, by role (MCP 4.2: owners get the public tools only). */
const CAN: Record<'customer' | 'owner', string[]> = {
  customer: [
    'Plan trips with you: search packages, compare them and price a date.',
    'See your bookings, what is paid and what is still due.',
    'Ask to cancel, change a date or review a trip, only after you approve each change in the chat.',
    'Save and unsave trips.',
  ],
  owner: [
    'Plan trips with the same tools any visitor gets.',
    'Admin actions are not available through assistants yet.',
  ],
};
const NEVER =
  'It never pays, never sees traveller ID, date of birth or medical details, and can only see your own account.';

/**
 * MCP 4.2: the consent step of Tripsmith's OAuth server. The api's `/authorize` sends the
 * browser here with a signed request; the visitor signs in with the site's own sign-in (email
 * code for customers, password for the owner), then allows or cancels. The answer posts to
 * `/api/oauth/consent`, which sends the browser back to the assistant.
 */
export default async function ConsentPage({ searchParams }: { searchParams: Promise<Search> }) {
  const sp = await searchParams;
  const request = typeof sp.request === 'string' ? sp.request : '';
  let app: { clientName?: string | null; redirectHost: string } | null = null;
  if (request.length >= 10) {
    try {
      app = await api('/oauth/request', { searchParams: { r: request }, auth: true });
    } catch (e) {
      if (!(e instanceof ApiRequestError) || e.status >= 500) throw e;
    }
  }
  if (!app)
    return (
      <Container className="grid max-w-[520px] gap-4 pt-10 pb-16 sm:pt-16">
        <h1 className="text-[clamp(28px,4vw,36px)]">This link isn&apos;t valid or has expired</h1>
        <p className="text-ink2">
          Connection links last 10 minutes. Go back to your assistant and connect Tripsmith again.
        </p>
      </Container>
    );

  const session = await getSession();
  const here = `${CONSENT_PATH}?request=${encodeURIComponent(request)}`;
  const name = app.clientName?.trim() || 'An assistant';
  const failed = sp.error === '1';

  return (
    <Container className="grid max-w-[520px] gap-6 pt-10 pb-16 sm:pt-16">
      <header>
        <p className="label-caps text-mute">Connect an assistant</p>
        <h1 className="mt-1 text-[clamp(28px,4vw,38px)] break-words">
          {name} wants to use your Tripsmith account
        </h1>
        <p className="mt-2 text-ink2">
          The name is what the app calls itself. After you answer, you go back to{' '}
          <b className="font-semibold break-words text-ink">{app.redirectHost}</b>.
        </p>
      </header>

      {failed && (
        <p
          role="alert"
          className="rounded-btn bg-warn-soft px-3.5 py-2.5 text-sm font-semibold text-warn"
        >
          That didn&apos;t go through. The link may have expired: start over from your assistant.
        </p>
      )}

      {session === null ? (
        <section className="grid gap-3 rounded-card border border-line bg-bg p-5 shadow-lift sm:p-6">
          <h2 className="text-[20px]">Sign in first</h2>
          <p className="text-[15px] text-ink2">
            Use the same email you booked with. You come straight back here.
          </p>
          <Link
            href={`${ACCOUNT_SIGN_IN}?next=${encodeURIComponent(here)}`}
            className="rounded-btn bg-action px-5 py-3 text-center font-bold text-ink no-underline transition-colors hover:bg-action-ink"
          >
            Sign in with an email code
          </Link>
          <p className="text-center text-[13px] text-mute">
            Running Tripsmith?{' '}
            <Link href={`${LOGIN_PATH}?next=${encodeURIComponent(here)}`} className="font-semibold">
              Owner sign-in
            </Link>
          </p>
        </section>
      ) : (
        <section className="grid gap-4 rounded-card border border-line bg-bg p-5 shadow-lift sm:p-6">
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
            <p className="text-[15px] text-mute">
              Signed in as <b className="font-semibold break-all text-ink2">{session.user.email}</b>
            </p>
            <form method="post" action="/api/auth/logout">
              <input type="hidden" name="to" value="account" />
              <input type="hidden" name="next" value={here} />
              <button type="submit" className="text-[14px] font-semibold underline">
                Not you? Use another account
              </button>
            </form>
          </div>
          <div>
            <h2 className="text-[18px]">It will be able to</h2>
            <ul className="mt-2 grid list-disc gap-1.5 pl-5 text-[15px] text-ink2">
              {CAN[session.user.role === 'owner' ? 'owner' : 'customer'].map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
            <p className="mt-3 text-[14px] text-ink2">{NEVER}</p>
          </div>
          <form method="post" action="/api/oauth/consent" className="flex flex-wrap gap-3">
            <input type="hidden" name="request" value={request} />
            <button
              type="submit"
              name="allow"
              value="1"
              className="rounded-btn bg-action px-5 py-3 font-bold text-ink transition-colors hover:bg-action-ink active:translate-y-px"
            >
              Allow
            </button>
            <button
              type="submit"
              name="allow"
              value="0"
              className="rounded-btn border-[1.5px] border-line px-5 py-3 font-bold transition-colors hover:border-ink active:translate-y-px"
            >
              Cancel
            </button>
          </form>
          <p className="text-[13px] text-mute">
            {session.user.role === 'owner' ? (
              <>
                You can disconnect it any time from{' '}
                <Link href="/admin/connected-apps">Connected apps</Link> in the admin.
              </>
            ) : (
              <>
                You can disconnect it any time from{' '}
                <Link href="/account#connected-apps">My trips</Link>.
              </>
            )}
          </p>
        </section>
      )}
    </Container>
  );
}
