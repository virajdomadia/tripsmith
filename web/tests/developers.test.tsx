// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import DevelopersPage from '../src/app/(site)/developers/page';
import { MCP_CLIENTS, MCP_LIMIT, MCP_PROMPT, MCP_TOOLS, MCP_URL } from '../src/lib/mcp';

const API = resolve(__dirname, '../../api/app/services/mcp');
const source = (file: string) => readFileSync(resolve(API, file), 'utf8');

afterEach(cleanup);

describe('/developers matches the MCP server (v4 R37)', () => {
  it('lists exactly the tools, the prompt and the limit the api serves', () => {
    // adapter.py lists the twelve in MCP_TOOL_NAMES order: the read-only results, the handoffs,
    // and the two enquiry tools (4.1b) before notifyMe.
    const adapter = source('adapter.py');
    const names = MCP_TOOLS.map((t) => t.name);
    expect(names).toHaveLength(12);
    for (const name of names) expect(adapter).toContain(`"${name}"`);
    const alias: Record<string, string> = {
      SEARCH: 'searchPackages',
      AVAILABILITY: 'checkAvailability',
    };
    const body = /_READ_ONLY_RESULTS = \(([^)]*)\)/.exec(adapter)?.[1] ?? '';
    const readOnly = [...body.matchAll(/"(\w+)"|\b([A-Z]{4,})\b/g)].map(
      (m) => m[1] ?? alias[m[2] ?? ''] ?? '',
    );
    expect(names).toEqual([
      ...readOnly,
      'startBooking',
      'startEnquiry',
      'previewEnquiry',
      'confirmEnquiry',
      'notifyMe',
    ]);
    expect(adapter).toContain('PREVIEW, CONFIRM = "previewEnquiry", "confirmEnquiry"');
    expect(source('prompts.py')).toContain(`PLAN_A_TRIP = "${MCP_PROMPT.name}"`);
    expect(source('server.py')).toMatch(new RegExp(`^MCP_LIMIT = ${MCP_LIMIT}\\b`, 'm'));
    expect(source('server.py')).toContain('PATH = "/mcp"');
    expect(MCP_URL).toMatch(/^https:\/\/[^/]+\/mcp$/);
  });

  it('shows the URL, every tool and client, and the privacy note', () => {
    render(<DevelopersPage />);
    expect(screen.getAllByText(MCP_URL).length).toBeGreaterThan(0);
    for (const tool of MCP_TOOLS) expect(screen.getByText(tool.name)).toBeTruthy();
    expect(screen.getByText(MCP_PROMPT.name)).toBeTruthy();
    for (const client of MCP_CLIENTS) expect(screen.getByText(client.name)).toBeTruthy();
    expect(screen.getByText(/No payments go through MCP/)).toBeTruthy();
    expect(screen.getByText(/creates nothing except an enquiry you/)).toBeTruthy();
    expect(screen.getByText(new RegExp(`${MCP_LIMIT} requests an hour`))).toBeTruthy();
  });

  it('llms.txt names the same server and tools (review 2026-11-29)', () => {
    const llms = readFileSync(resolve(__dirname, '../public/llms.txt'), 'utf8');
    expect(llms).toContain(MCP_URL);
    for (const tool of MCP_TOOLS) expect(llms).toContain(`- ${tool.name}:`);
    expect(llms).toContain('creates nothing except an enquiry the customer confirms');
  });

  it('gives Cursor a config that parses and points at the server', () => {
    const cursor = MCP_CLIENTS.find((c) => c.name === 'Cursor');
    const config = JSON.parse(cursor && 'config' in cursor ? cursor.config : '{}');
    expect(config).toEqual({ mcpServers: { tripsmith: { url: MCP_URL } } });
  });
});
