// @vitest-environment jsdom
// MCP 4.3: the admin's list of what assistants asked to change.
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { McpActions, type McpAction } from '../src/components/admin/mcp/McpActions';

afterEach(cleanup);

describe('McpActions', () => {
  const row: McpAction = {
    id: 'a1',
    at: '2026-12-01T06:30:00Z',
    by: 'Viraj Domadia',
    role: 'owner',
    app: 'Claude',
    tool: 'manageBooking.refund',
    summary: 'Refund Rs 12,400 through Razorpay to the customer of booking TB-AB12CD.',
    state: 'awaiting approval on the site',
    doneAt: null,
    error: null,
  };

  it('lists each action with what became of it', () => {
    render(
      <McpActions actions={[row, { ...row, id: 'a2', state: 'refused', error: 'No refund' }]} />,
    );
    expect(screen.getByText('Waiting: open the approval link from your assistant')).toBeTruthy();
    expect(screen.getByText('Refused')).toBeTruthy();
    expect(screen.getByText('No refund')).toBeTruthy();
    expect(screen.getAllByText(/via Claude/)).toHaveLength(2);
  });

  it('hides expired previews by default and pages ten at a time (review v4 F6)', () => {
    const many = Array.from({ length: 12 }, (_, i) => ({ ...row, id: `d${i}`, state: 'done' }));
    render(<McpActions actions={[...many, { ...row, id: 'x', state: 'expired' }]} />);
    expect(screen.queryByText('Expired')).toBeNull();
    expect(screen.getAllByText('Done')).toHaveLength(10);
    fireEvent.click(screen.getByRole('button', { name: 'Show 2 more' }));
    expect(screen.getAllByText('Done')).toHaveLength(12);
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'all' } });
    fireEvent.click(screen.getByRole('button', { name: 'Show 3 more' }));
    expect(screen.getByText('Expired')).toBeTruthy();
  });

  it('has an empty state', () => {
    render(<McpActions actions={[]} />);
    expect(screen.getByText(/No assistant has asked to change anything yet/)).toBeTruthy();
  });
});
