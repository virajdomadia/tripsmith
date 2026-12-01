import Link from 'next/link';
import { PageHead } from '@/components/admin/PageHead';
import { ApproveAction } from '@/components/admin/mcp/ApproveAction';
import { api, ApiRequestError, type GetResponse } from '@/lib/api';

export const metadata = { title: 'Approve a change' };

type Approval = GetResponse<'/admin/mcp-actions/approval/{code}'>;

const time = (iso: string) =>
  new Date(iso).toLocaleString('en-IN', {
    day: 'numeric',
    month: 'short',
    hour: 'numeric',
    minute: '2-digit',
    timeZone: 'Asia/Kolkata',
  });

const CLOSED: Record<Exclude<Approval['state'], 'pending'>, string> = {
  done: 'Already approved and done.',
  'needs attention': 'Approved, but something did not go through.',
  refused: 'This was not made: Tripsmith refused it.',
  unknown: 'Approved, but no outcome was recorded. Check the booking before trying again.',
  expired: 'This approval link has expired. Ask your assistant for a new preview.',
};

/**
 * MCP 4.3: an assistant previewed a change that moves money (a refund, marking a booking paid,
 * a move, a counter booking…). Those are never approved inside ChatGPT or Claude: the owner
 * opens this link, signed in, reads exactly what will happen, and approves it here once.
 */
export default async function ApprovePage({ params }: { params: Promise<{ code: string }> }) {
  const { code } = await params;
  let a: Approval | null = null;
  try {
    a = await api('/admin/mcp-actions/approval/{code}', { auth: true, params: { code } });
  } catch (e) {
    if (!(e instanceof ApiRequestError && e.status === 404)) throw e;
  }
  return (
    <>
      <PageHead
        title="Approve a change"
        subtitle="An assistant connected to this login asked for a change that moves money."
      />
      <div className="grid max-w-[640px] gap-5">
        {a === null ? (
          <div className="grid gap-2">
            <p className="text-[15px] text-ink2">
              Nothing is waiting at this link for this owner login. Approval links work only for the
              owner who connected the assistant.
            </p>
            <Link href="/admin/connected-apps" className="text-sm font-semibold underline">
              Open Connected apps
            </Link>
          </div>
        ) : (
          <>
            <section className="grid gap-3 rounded-card border border-line bg-bg p-5">
              <p className="text-[13px] font-semibold text-mute">
                From {a.app ? `"${a.app}" (the name the app gave itself)` : 'an unnamed app'},{' '}
                {time(a.createdAt)}
              </p>
              <p id="approval-summary" className="text-[17px] leading-relaxed">
                {a.summary}
              </p>
              {a.state === 'pending' && (
                <p className="text-[13px] text-mute">Valid until {time(a.expiresAt)}, once.</p>
              )}
            </section>
            {a.state === 'pending' ? (
              <ApproveAction code={code} demo={a.demo} />
            ) : (
              <div role="status" className="grid gap-2 text-[15px] text-ink2">
                <p className="font-semibold">{CLOSED[a.state]}</p>
                {a.message && <p>{a.message}</p>}
                {(a.warning ?? a.error) && (
                  <p className="font-semibold text-bad">{a.warning ?? a.error}</p>
                )}
                <Link href="/admin/connected-apps" className="text-sm font-semibold underline">
                  Open Connected apps
                </Link>
              </div>
            )}
          </>
        )}
      </div>
    </>
  );
}
