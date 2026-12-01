// @vitest-environment jsdom
// MCP 4.3: the approval button for an assistant's money action.
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApproveAction } from '../src/components/admin/mcp/ApproveAction';

const fetchMock = vi.fn();
beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
  cleanup();
});

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

describe('ApproveAction', () => {
  it('posts once to the approval route and shows the booking it changed', async () => {
    fetchMock.mockResolvedValue(
      json(200, {
        result: {
          ref: 'TB-AB12CD',
          status: 'confirmed',
          message:
            'Booking TB-AB12CD is now confirmed. Total Rs 20,000; paid Rs 20,000 after refunds.',
        },
      }),
    );
    render(<ApproveAction code="abc_123" demo={false} />);
    fireEvent.click(screen.getByRole('button', { name: /approve/i }));
    expect(await screen.findByText('Approved and done.')).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/admin/mcp-actions/approval/abc_123');
    expect(init.method).toBe('POST');
    expect(screen.getByText(/now confirmed. Total Rs 20,000/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open booking TB-AB12CD' }).getAttribute('href')).toBe(
      '/admin/bookings/TB-AB12CD',
    );
  });

  it('never calls a refund Razorpay refused done (review v4 F2)', async () => {
    const warning = 'Refund of Rs 24,798 not sent: Razorpay was down. Retry it from the booking.';
    fetchMock.mockResolvedValue(json(200, { result: { ref: 'TB-AB12CD', message: 'x', warning } }));
    render(<ApproveAction code="abc" demo={false} />);
    fireEvent.click(screen.getByRole('button', { name: /approve/i }));
    expect(await screen.findByText('Approved, but something did not go through.')).toBeTruthy();
    expect(screen.queryByText('Approved and done.')).toBeNull();
    expect(screen.getByText(warning)).toBeTruthy();
  });

  it('shows the api refusal in words, inline', async () => {
    fetchMock.mockResolvedValue(
      json(409, {
        error: {
          code: 'conflict',
          message: 'This booking changed since the preview. Run the tool again for a new preview.',
          reason: 'state_changed',
        },
      }),
    );
    render(<ApproveAction code="abc" demo={false} />);
    fireEvent.click(screen.getByRole('button', { name: /approve/i }));
    expect((await screen.findByRole('alert')).textContent).toMatch(/changed since the preview/);
    expect(screen.queryByRole('button', { name: /approve/i })).toBeNull(); // v4 F4: no dead button
    expect(screen.getByText(/Ask the assistant for a new preview/)).toBeTruthy();
  });

  it('is disabled for the demo login and says nothing will happen', () => {
    render(<ApproveAction code="abc" demo />);
    expect((screen.getByRole('button', { name: /approve/i }) as HTMLButtonElement).disabled).toBe(
      true,
    );
    expect(screen.getByText(/demo login, so approving is turned off/)).toBeTruthy();
  });
});
