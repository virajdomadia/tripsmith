import Link from 'next/link';
import type { GetResponse } from '@/lib/api';

export type ConnectedApp = GetResponse<'/account/connected-apps'>['apps'][number];

const when = (iso: string) =>
  new Date(iso).toLocaleDateString('en-IN', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    timeZone: 'Asia/Kolkata',
  });

/**
 * MCP 4.2: the assistants (ChatGPT, Claude…) connected to this account, each with Disconnect.
 * Disconnecting ends every token that assistant holds at once. A plain form post, so it works
 * without JavaScript. `to` says which list to come back to.
 */
export function ConnectedApps({
  apps,
  to,
  notice,
}: {
  apps: ConnectedApp[];
  to: 'account' | 'admin';
  notice?: string;
}) {
  // The admin page already has the title as its h1.
  return (
    <section id="connected-apps" aria-labelledby="connected-apps-title" className="grid gap-3">
      <h2 id="connected-apps-title" className={to === 'admin' ? 'sr-only' : 'text-[22px]'}>
        Connected apps
      </h2>
      {notice && (
        <p
          role="status"
          className="rounded-btn bg-bg2 px-3.5 py-2.5 text-sm font-semibold text-ink2"
        >
          {notice}
        </p>
      )}
      {apps.length === 0 ? (
        <p className="text-[15px] text-ink2">
          No assistant is connected. You can connect ChatGPT or Claude to this account:{' '}
          <Link href="/developers">see how</Link>.
        </p>
      ) : (
        <ul className="grid gap-2">
          {apps.map((app) => (
            <li
              key={app.id}
              className="flex flex-wrap items-center justify-between gap-3 rounded-card border border-line bg-bg px-4 py-3"
            >
              <div className="min-w-0">
                <b className="block break-words">{app.name ?? 'Unnamed app'}</b>
                <span className="block text-[13px] text-mute">
                  Connected {when(app.connectedAt)}
                  {app.lastUsedAt ? `, last used ${when(app.lastUsedAt)}` : ', not used yet'}
                </span>
              </div>
              <form method="post" action="/api/account/connected-apps/disconnect">
                <input type="hidden" name="id" value={app.id} />
                <input type="hidden" name="to" value={to} />
                <button
                  type="submit"
                  aria-label={`Disconnect ${app.name ?? 'this app'}`}
                  className="rounded-btn border-[1.5px] border-line px-4 py-2 text-sm font-bold transition-colors hover:border-ink"
                >
                  Disconnect
                </button>
              </form>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export const APPS_NOTICE: Record<string, string> = {
  revoked: 'Disconnected. That app can no longer use your account.',
  failed: 'We couldn’t disconnect it just now. Try again in a moment.',
};
