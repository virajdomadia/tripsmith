import { PageHead } from '@/components/admin/PageHead';
import { McpActions } from '@/components/admin/mcp/McpActions';
import { APPS_NOTICE, ConnectedApps } from '@/components/site/account/ConnectedApps';
import { api } from '@/lib/api';

export const metadata = { title: 'Connected apps' };

type SearchParams = Record<string, string | string[] | undefined>;

/** MCP 4.2: the assistants connected to this owner login, each with Disconnect; 4.3: what
 * assistants asked to change, and what became of it. */
export default async function ConnectedAppsPage({
  searchParams,
}: {
  searchParams: Promise<SearchParams>;
}) {
  const sp = await searchParams;
  const [{ apps }, { actions }] = await Promise.all([
    api('/account/connected-apps', { auth: true }),
    api('/admin/mcp-actions', { auth: true }),
  ]);
  return (
    <>
      <PageHead
        title="Connected apps"
        subtitle="Assistants (ChatGPT, Claude) signed in to this owner login through /mcp/account."
      />
      <div className="grid max-w-[720px] gap-10">
        <ConnectedApps
          apps={apps}
          to="admin"
          notice={typeof sp.apps === 'string' ? APPS_NOTICE[sp.apps] : undefined}
        />
        <McpActions actions={actions} />
      </div>
    </>
  );
}
