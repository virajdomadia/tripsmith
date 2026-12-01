'use client';

import { Check } from 'lucide-react';
import Link from 'next/link';
import { useEffect, useRef, useState, useTransition } from 'react';
import { Button } from '@/components/ui/button';
import { ApiRequestError } from '@/lib/api-errors';
import { adminRequest } from '@/lib/admin/client';

type Result = { ref?: string; message?: string; warning?: string };

/**
 * MCP 4.3: the one button that lets an assistant's money action happen. The api re-checks
 * everything (same owner, unexpired, unused, the booking unchanged since the preview) and runs
 * it once; this only shows what came back, in the api's own sentence. A refund that did not go
 * out is shown as needing attention, never as plain done (review v4 F2/F3). Any refusal uses the
 * link up, so the button goes away with the next step (F4). The demo login sees it disabled.
 */
export function ApproveAction({ code, demo }: { code: string; demo: boolean }) {
  const [pending, start] = useTransition();
  const [done, setDone] = useState<Result | null>(null);
  const [error, setError] = useState<string | null>(null);
  const outcome = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (done || error) outcome.current?.focus(); // keyboard and screen-reader users land on it
  }, [done, error]);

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
      <div
        ref={outcome}
        tabIndex={-1}
        role="status"
        className="grid gap-2 rounded-card border border-line bg-bg2 p-4 outline-none"
      >
        <p className={`font-bold ${done.warning ? 'text-warn' : 'text-ok'}`}>
          {done.warning ? 'Approved, but something did not go through.' : 'Approved and done.'}
        </p>
        {done.message && <p className="text-sm text-ink2">{done.message}</p>}
        {done.warning && <p className="text-sm font-semibold text-bad">{done.warning}</p>}
        {done.ref && (
          <Link href={`/admin/bookings/${done.ref}`} className="text-sm font-semibold underline">
            Open booking {done.ref}
          </Link>
        )}
      </div>
    );
  }

  if (error) {
    return (
      <div
        ref={outcome}
        tabIndex={-1}
        role="alert"
        className="grid gap-2 rounded-card border border-line bg-bg2 p-4 outline-none"
      >
        <p className="font-bold text-bad">This change was not made.</p>
        <p className="text-sm text-ink2">{error}</p>
        <p className="text-sm text-ink2">
          This link is now used up. Ask the assistant for a new preview, and check it here again.
        </p>
        <Link href="/admin/connected-apps" className="text-sm font-semibold underline">
          Open Connected apps
        </Link>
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
          {pending ? 'Approving, this can take a few seconds...' : 'Approve'}
        </Button>
        <Link href="/admin/connected-apps" className="text-sm font-semibold">
          Not now
        </Link>
      </div>
    </div>
  );
}
