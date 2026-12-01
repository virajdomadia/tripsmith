import { forwardAuth, isSameOriginPost, seeOther } from '@/lib/auth/forward';

const ID = /^[a-z0-9]{1,40}$/;
const BACK: Record<string, string> = {
  account: '/account?apps=revoked#connected-apps',
  admin: '/admin/connected-apps?apps=revoked',
};

/**
 * `POST /api/account/connected-apps/disconnect` — Disconnect on a Connected apps list (MCP 4.2),
 * a native form post with the grant's `id`: the api revokes the grant (every token of that
 * assistant stops at once), then the browser goes back to the list it came from (`to`: account
 * or admin). A static path on purpose (UI review v4 H1): Next runs the `/api/:path*` rewrite
 * before dynamic routes, so a `[id]` route here was never reached.
 */
export async function POST(request: Request): Promise<Response> {
  if (!isSameOriginPost(request)) return new Response('Forbidden', { status: 403 });
  const form = await request.formData().catch(() => undefined);
  const id = String(form?.get('id') ?? '');
  const back = BACK[String(form?.get('to') ?? 'account')] ?? BACK.account!;
  if (!ID.test(id)) return seeOther(new URL(back.replace('revoked', 'failed'), request.url));
  const res = await forwardAuth(`/account/connected-apps/${id}`, request, undefined, 'DELETE');
  const done = res?.status === 204;
  return seeOther(new URL(done ? back : back.replace('revoked', 'failed'), request.url));
}
