import { forwardAuth, isSameOriginPost, seeOther } from '@/lib/auth/forward';
import { CONSENT_PATH } from '@/lib/auth/gate';

/**
 * `POST /api/oauth/consent` — the consent page's Allow / Cancel (MCP 4.2), a native form post.
 * The api checks the signed request and the session cookie (forwarded untouched) and answers
 * with the assistant's redirect URI carrying a one-time code or `access_denied`; the browser is
 * sent there. Any failure goes back to the consent page with `error=1`. Cross-site posts are
 * refused here (and the page can't be framed: `frame-ancestors 'none'` site-wide).
 */
export async function POST(request: Request): Promise<Response> {
  if (!isSameOriginPost(request)) return new Response('Forbidden', { status: 403 });
  let form: FormData;
  try {
    form = await request.formData();
  } catch {
    return new Response('Bad request', { status: 400 });
  }
  const blob = String(form.get('request') ?? '');
  const allow = form.get('allow') === '1';
  const back = () => {
    const url = new URL(CONSENT_PATH, request.url);
    url.searchParams.set('request', blob);
    url.searchParams.set('error', '1');
    return seeOther(url);
  };
  const res = await forwardAuth('/oauth/consent', request, { request: blob, allow });
  if (!res?.ok) return back();
  const { redirectTo } = (await res.json()) as { redirectTo?: unknown };
  if (typeof redirectTo !== 'string') return back();
  // The api built it from a redirect URI the assistant registered and the signed request named.
  // Not a 303: the site's CSP (`form-action 'self'`) also covers a form post's redirects, so a
  // redirect to the assistant's origin would be blocked. A tiny page that moves on is not.
  return new Response(handoffPage(redirectTo), {
    status: 200,
    headers: {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store',
      'Content-Security-Policy':
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
      'Referrer-Policy': 'no-referrer',
    },
  });
}

const escapeHtml = (s: string) =>
  s.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

/** Moves the browser on to the assistant, with a link in case it doesn't. */
function handoffPage(to: string): string {
  const href = escapeHtml(to);
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="0;url=${href}"><title>Back to your assistant</title></head><body style="font-family:system-ui,sans-serif;padding:2rem;color:#14202b"><p><b>Tripsmith</b></p><p>Taking you back to your assistant.</p><p><a href="${href}">Continue</a></p><p style="color:#5b6670">If nothing happens, you can close this tab and go back to your assistant.</p></body></html>`;
}
