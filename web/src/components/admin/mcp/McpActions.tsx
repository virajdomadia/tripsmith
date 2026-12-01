'use client';

import { useState } from 'react';
import type { GetResponse } from '@/lib/api';

export type McpAction = GetResponse<'/admin/mcp-actions'>['actions'][number];

const when = (iso: string) =>
  new Date(iso).toLocaleString('en-IN', {
    day: 'numeric',
    month: 'short',
    hour: 'numeric',
    minute: '2-digit',
    timeZone: 'Asia/Kolkata',
  });

const TONE: Record<string, string> = {
  done: 'text-ok',
  refused: 'text-bad',
  unknown: 'text-bad',
  expired: 'text-mute',
};

const LABEL: Record<string, string> = {
  done: 'Done',
  'needs attention': 'Done, needs attention',
  refused: 'Refused',
  unknown: 'Outcome unknown, check it',
  expired: 'Expired',
  'awaiting confirm': 'Waiting for a yes in the assistant',
  // the code is stored only as a hash, so this list cannot link to the approval page
  'awaiting approval on the site': 'Waiting: open the approval link from your assistant',
};

const FILTERS = {
  outcomes: { label: 'Outcomes and waiting', keep: (s: string) => s !== 'expired' },
  waiting: { label: 'Waiting', keep: (s: string) => s.startsWith('awaiting') },
  problems: {
    label: 'Refused or needs attention',
    keep: (s: string) => ['refused', 'unknown', 'needs attention'].includes(s),
  },
  all: { label: 'All, with expired', keep: () => true },
} as const;
type Filter = keyof typeof FILTERS;
const PAGE = 10;

/**
 * MCP 4.3: the audit trail. Every change an assistant previewed on any Tripsmith account (the
 * demo login: only the demo logins' own), newest first, with what became of it. Expired
 * previews are hidden by default and the list shows ten at a time (review v4 F6). Read-only:
 * approving happens from the approval link.
 */
export function McpActions({ actions }: { actions: McpAction[] }) {
  const [filter, setFilter] = useState<Filter>('outcomes');
  const [shown, setShown] = useState(PAGE);
  const rows = actions.filter((a) => FILTERS[filter].keep(a.state));
  return (
    <section aria-labelledby="mcp-actions-title" className="grid gap-3">
      <h2 id="mcp-actions-title" className="text-[22px]">
        Recent assistant actions
      </h2>
      {actions.length === 0 ? (
        <p className="text-[15px] text-ink2">
          No assistant has asked to change anything yet. When one does, each request shows here with
          what happened to it.
        </p>
      ) : (
        <>
          <label className="flex flex-wrap items-center gap-2 text-sm font-semibold text-ink2">
            Show
            <select
              value={filter}
              onChange={(e) => {
                setFilter(e.target.value as Filter);
                setShown(PAGE);
              }}
              className="rounded-btn border border-line bg-bg px-2.5 py-1.5 text-sm text-ink"
            >
              {Object.entries(FILTERS).map(([key, f]) => (
                <option key={key} value={key}>
                  {f.label}
                </option>
              ))}
            </select>
            <span className="font-normal text-mute">
              {rows.length} of {actions.length}
            </span>
          </label>
          {rows.length === 0 ? (
            <p className="text-[15px] text-ink2">Nothing here with this filter.</p>
          ) : (
            <ol className="grid gap-2">
              {rows.slice(0, shown).map((a) => (
                <li
                  key={a.id}
                  className="grid gap-1.5 rounded-card border border-line bg-bg px-4 py-3"
                >
                  <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                    <span className="text-[13px] text-mute">
                      {when(a.at)}, {a.by} ({a.role}) via {a.app ?? 'an unnamed app'}
                    </span>
                    <span className={`text-[13px] font-bold ${TONE[a.state] ?? 'text-warn'}`}>
                      {LABEL[a.state] ?? a.state}
                    </span>
                  </div>
                  <p className="text-[15px] leading-relaxed break-words">{a.summary}</p>
                  {a.error && <p className="text-[13px] text-bad">{a.error}</p>}
                </li>
              ))}
            </ol>
          )}
          {rows.length > shown && (
            <button
              type="button"
              onClick={() => setShown((n) => n + PAGE)}
              className="justify-self-start text-sm font-semibold underline"
            >
              Show {Math.min(PAGE, rows.length - shown)} more
            </button>
          )}
        </>
      )}
    </section>
  );
}
