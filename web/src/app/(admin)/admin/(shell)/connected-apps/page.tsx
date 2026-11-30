import { PageHead } from '@/components/admin/PageHead';
import { APPS_NOTICE, ConnectedApps } from '@/components/site/account/ConnectedApps';
import { api } from '@/lib/api';

export const metadata = { title: 'Connected apps' };

type SearchParams = Record<string, string | string[] | undefined>;

/** MCP 4.2: the assistants connected to this owner login, each with Disconnect. */
export default async function ConnectedAppsPage({
  searchParams,
}: {
  searchParams: Promise<SearchParams>;
}) {
  const sp = await searchParams;
  const { apps } = await api('/account/connected-apps', { auth: true });
  return (
    <>
      <PageHead
        title="Connected apps"
        subtitle="Assistants (ChatGPT, Claude) signed in to this owner login through /mcp/account."
      />
      <div className="max-w-[720px]">
        <ConnectedApps
          apps={apps}
          to="admin"
          notice={typeof sp.apps === 'string' ? APPS_NOTICE[sp.apps] : undefined}
        />
      </div>
    </>
  );
}
