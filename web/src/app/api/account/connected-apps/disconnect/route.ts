import { forwardAuth, isSameOriginPost, seeOther } from '@/lib/auth/forward';

const ID = /^[a-z0-9]{1,40}$/;
const BACK: Record<string, string> = {
  account: '/account?apps=revoked#connected-apps',
  admin: '/admin/connected-apps?apps=revoked',
};

/**
 * `POST /api/account/connected-apps/{id}` — Disconnect on a Connected apps list (MCP 4.2), a
 * native form post: the api revokes the grant (every token of that assistant stops at once),
 * then the browser goes back to the list it came from (`to`: account or admin).
 */
export async function POST(
  request: Request,
  { params }: { params: Promise<{ id: string }> },
): Promise<Response> {
  if (!isSameOriginPost(request)) return new Response('Forbidden', { status: 403 });
  const { id } = await params;
  let to = 'account';
  try {
    to = String((await request.formData()).get('to') ?? 'account');
  } catch {
    // no form body: back to My trips
  }
  const back = BACK[to] ?? BACK.account!;
  if (!ID.test(id)) return seeOther(new URL(back.replace('revoked', 'failed'), request.url));
  const res = await forwardAuth(`/account/connected-apps/${id}`, request, undefined, 'DELETE');
  const done = res?.status === 204;
  return seeOther(new URL(done ? back : back.replace('revoked', 'failed'), request.url));
}
