'use client';

import { Check } from 'lucide-react';
import Link from 'next/link';
import { useState, useTransition } from 'react';
import { Button } from '@/components/ui/button';
import { ApiRequestError } from '@/lib/api-errors';
import { adminRequest } from '@/lib/admin/client';
import { inr } from '@/lib/format';

type Result = { ref?: string; status?: string; paidPaise?: number; totalPaise?: number };

/**
 * MCP 4.3: the one button that lets an assistant's money action happen. The api re-checks
 * everything (same owner, unexpired, unused, the booking unchanged since the preview) and runs
 * it once; this only shows what came back. The demo login sees the button disabled.
 */
export function ApproveAction({ code, demo }: { code: string; demo: boolean }) {
  const [pending, start] = useTransition();
  const [done, setDone] = useState<Result | null>(null);
  const [error, setError] = useState<string | null>(null);

  function approve() {
    setError(null);
    start(async () => {
      try {
        const out = await adminRequest<{ result: Result }>(
          `/admin/mcp-actions/approval/${encodeURIComponent(code)}`,
          { method: 'POST' },
        );
        setDone(out.result);
      } catch (e) {
        setError(e instanceof ApiRequestError ? e.body.message : 'Could not approve. Try again.');
      }
    });
  }

  if (done) {
    return (
      <div role="status" className="grid gap-2 rounded-card border border-line bg-bg2 p-4">
        <p className="font-bold text-ok">Approved and done.</p>
        {done.ref && (
          <p className="text-sm text-ink2">
            Booking {done.ref} is now {done.status?.replace('_', ' ')}
            {done.paidPaise !== undefined && done.totalPaise !== undefined
              ? `, ${inr(done.paidPaise)} paid of ${inr(done.totalPaise)}`
              : ''}
            . <Link href={`/admin/bookings/${done.ref}`}>Open the booking</Link>
          </p>
        )}
      </div>
    );
  }

  return (
    <div className="grid gap-3">
      {demo && (
        <p className="rounded-btn bg-bg2 px-3.5 py-2.5 text-sm font-semibold text-ink2">
          This is the demo login, so approving is turned off. Nothing above will happen.
        </p>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <Button onClick={approve} disabled={pending || demo} aria-describedby="approval-summary">
          <Check className="size-4" aria-hidden />
          {pending ? 'Approving…' : 'Approve'}
        </Button>
        <Link href="/admin/connected-apps" className="text-sm font-semibold">
          Not now
        </Link>
      </div>
      {error && (
        <p role="alert" className="text-sm font-semibold text-bad">
          {error}
        </p>
      )}
    </div>
  );
}
