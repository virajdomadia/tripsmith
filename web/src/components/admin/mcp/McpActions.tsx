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
  expired: 'text-mute',
};

const LABEL: Record<string, string> = {
  done: 'Done',
  refused: 'Refused',
  expired: 'Expired',
  'awaiting confirm': 'Waiting for a yes in the assistant',
  'awaiting approval on the site': 'Waiting for your approval here',
};

/**
 * MCP 4.3: the audit trail. Every change an assistant previewed on any Tripsmith account, newest
 * first, with what became of it. Read-only: approving happens from the approval link.
 */
export function McpActions({ actions }: { actions: McpAction[] }) {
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
        <ol className="grid gap-2">
          {actions.map((a) => (
            <li key={a.id} className="grid gap-1.5 rounded-card border border-line bg-bg px-4 py-3">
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
    </section>
  );
}
