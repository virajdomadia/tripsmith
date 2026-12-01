// @vitest-environment jsdom
// MCP 4.2: the consent step (sign-in returns to it, Allow/Cancel post) and Connected apps.
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { existsSync } from 'node:fs';
import { join } from 'node:path';
import nextConfig from '../next.config';
import { POST as disconnect } from '../src/app/api/account/connected-apps/disconnect/route';
import { POST as logout } from '../src/app/api/auth/logout/route';
import { POST as consent } from '../src/app/api/oauth/consent/route';
import { ConnectedApps } from '../src/components/site/account/ConnectedApps';
import { safeAccountNext, safeNext } from '../src/lib/auth/gate';

function formPost(path: string, fields: Record<string, string>, site = 'same-origin') {
  return new Request(`http://web.test${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded', 'sec-fetch-site': site },
    body: new URLSearchParams(fields),
  });
}

const fetchMock = vi.fn();
beforeEach(() => {
  process.env.API_URL = 'http://api.test';
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete process.env.API_URL;
  cleanup();
});

describe('sign-in returns to the consent page, and nowhere else new', () => {
  it('lets both sign-ins come back to /oauth/authorize with its request', () => {
    expect(safeNext('/oauth/authorize?request=abc.def')).toBe('/oauth/authorize?request=abc.def');
    expect(safeAccountNext('/oauth/authorize?request=abc.def')).toBe(
      '/oauth/authorize?request=abc.def',
    );
  });
  it('refuses anything else', () => {
    for (const bad of [
      '//evil.example/oauth/authorize',
      'https://evil.example/x',
      '/admin',
      '/oauth/../admin',
      '/oauth/authorizex',
    ])
      expect(safeAccountNext(bad)).toBe('/account');
    expect(safeNext('/oauth/../x')).toBe('/admin');
  });
});

describe('POST /api/oauth/consent', () => {
  it('sends the browser back to the assistant with what the api answered', async () => {
    fetchMock.mockResolvedValue(
      Response.json({ redirectTo: 'https://claude.ai/api/mcp/auth_callback?code=c&state=s' }),
    );
    const res = await consent(formPost('/api/oauth/consent', { request: 'blob.sig', allow: '1' }));
    // A page that moves on, not a 303: `form-action 'self'` would block the redirect.
    expect(res.status).toBe(200);
    const html = await res.text();
    expect(html).toContain(
      'content="0;url=https://claude.ai/api/mcp/auth_callback?code=c&amp;state=s"',
    );
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://api.test/oauth/consent');
    expect(JSON.parse(String(init.body))).toEqual({ request: 'blob.sig', allow: true });
  });

  it('goes back to the consent page when the api refuses', async () => {
    fetchMock.mockResolvedValue(new Response('{}', { status: 401 }));
    const res = await consent(formPost('/api/oauth/consent', { request: 'blob.sig', allow: '1' }));
    expect(res.headers.get('location')).toBe(
      'http://web.test/oauth/authorize?request=blob.sig&error=1',
    );
  });

  it('refuses a cross-site post without asking the api', async () => {
    const res = await consent(
      formPost('/api/oauth/consent', { request: 'blob.sig', allow: '1' }, 'cross-site'),
    );
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe('Connected apps', () => {
  it('posts Disconnect to a route Next serves itself, not to the /api rewrite', async () => {
    // UI review v4 H1: Next runs `afterFiles` rewrites before dynamic routes, so the form's old
    // target `/api/account/connected-apps/[id]` went to the api (404). A static route file wins
    // over the rewrite; this follows the form's real action to the file Next would serve.
    render(
      <ConnectedApps
        to="account"
        apps={[{ id: 'g1', name: 'Claude', connectedAt: '2026-11-30T05:00:00Z', lastUsedAt: null }]}
      />,
    );
    const form = screen.getByRole('button', { name: 'Disconnect Claude' }).closest('form')!;
    const action = form.getAttribute('action')!;
    expect(action).not.toMatch(/\[|g1/);
    expect(existsSync(join(__dirname, '..', 'src', 'app', action, 'route.ts'))).toBe(true);
    const rewrites = (await nextConfig.rewrites!()) as { source: string }[];
    expect(rewrites.map((r) => r.source)).toContain('/api/:path*'); // what it must beat
    expect(new FormData(form).get('id')).toBe('g1');
  });

  it('disconnects through the api and returns to the list it came from', async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    const res = await disconnect(
      formPost('/api/account/connected-apps/disconnect', { id: 'abc123', to: 'admin' }),
    );
    expect(res.headers.get('location')).toBe('http://web.test/admin/connected-apps?apps=revoked');
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://api.test/account/connected-apps/abc123');
    expect(init.method).toBe('DELETE');
  });

  it('lists each app with a Disconnect button, or says none is connected', () => {
    render(
      <ConnectedApps
        to="account"
        apps={[
          { id: 'g1', name: 'ChatGPT', connectedAt: '2026-11-30T05:00:00Z', lastUsedAt: null },
        ]}
      />,
    );
    expect(screen.getByText('ChatGPT')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Disconnect ChatGPT' })).toBeTruthy();
    expect(screen.getByText(/not used yet/)).toBeTruthy();
    cleanup();
    render(<ConnectedApps to="account" apps={[]} />);
    expect(screen.getByText(/No assistant is connected/)).toBeTruthy();
  });
});

describe('consent page links', () => {
  it('a sign-out from the consent page comes back to the same request', async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    const res = await logout(
      formPost('/api/auth/logout', { to: 'account', next: '/oauth/authorize?request=abc.def' }),
    );
    expect(res.headers.get('location')).toBe('http://web.test/oauth/authorize?request=abc.def');
    const elsewhere = await logout(
      formPost('/api/auth/logout', { to: 'account', next: 'https://evil.example/x' }),
    );
    expect(elsewhere.headers.get('location')).toBe('http://web.test/account/sign-in?signedout=1');
  });
});
