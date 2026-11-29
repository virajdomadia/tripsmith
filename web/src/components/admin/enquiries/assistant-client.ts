/**
 * MCP 4.1b: an enquiry sent from an AI assistant is stored with `user_agent = "mcp:<client>"`.
 * The client's name is whatever the client reported, so the panel shows it as a claim.
 * Returns that name ("unknown" when empty), or null for an enquiry from the site.
 */
export function assistantClient(userAgent: string | null | undefined): string | null {
  if (!userAgent?.startsWith('mcp:')) return null;
  return userAgent.slice(4).trim() || 'unknown';
}
