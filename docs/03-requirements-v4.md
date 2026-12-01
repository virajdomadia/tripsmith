# Tripsmith v4 — Requirements & Scope ("Tripsmith anywhere" — MCP server)

> ▶ **Un-parked 2026-11-19 (Viraj) — the final version.** Parked 2026-11-12 when v3 was declared the last stage; v3 closed 2026-11-14 (#161).
> **Step-3 re-validation done 2026-11-19** against `main` and the current MCP SDK/spec. Its decisions are below and **override anything older in this file**: `createEnquiry` → **`startEnquiry` (a handoff link)**, MCP Python SDK **v2 (`MCPServer`)**, core scope ≈ 9 h with resources moved to optional.

**Lifecycle step:** 3 of 17 for v4 · **Locked:** 2026-09-12, re-validated 2026-11-19
**Builds on:** the v3 tool registry as built — `api/app/services/ai/tools.py` (`TOOLS`, `run_tool`, pydantic `ToolArgs` with `extra="forbid"`) driven by Tripsmith's own Gemini tool loop (`services/ai/loop.py`; no pydantic-ai). User-facing name of the v3 chat: **"trip planner"**. Design: [04-technical-design-v2-v3.md](04-technical-design-v2-v3.md) §v4, [06-data-and-api.md](06-data-and-api.md) §C8.

## What v4 is
Tripsmith exposes itself as a **remote MCP server**, so any MCP client (Claude Desktop, ChatGPT, Cursor, others) can search Tripsmith's real catalogue from inside the customer's own assistant and hand the customer over to Tripsmith's site to book or enquire. No new business logic: the MCP layer is an adapter over the v3 tools, which proves the domain layer was built as a reusable core.

**The boundary, stated once:** MCP exposes **no payment or reservation operation**. Every tool either reads the public catalogue or returns a link to Tripsmith's own site, where the customer completes the action themselves. *4.1b (2026-11-28, design: superpowers/specs/2026-11-26-mcp-v4-1-design.md §4.1b): the public MCP creates nothing except an enquiry the customer confirms in their assistant (`previewEnquiry` → `confirmEnquiry`, through the site's own `submit_enquiry()`).*

*4.2 (2026-11-30): a second endpoint, `/mcp/account`, behind Tripsmith's own OAuth 2.1 sign-in, adds a customer's own tools. Signed-in MCP changes a customer's booking only after a preview the customer approves (`confirmAction` with the exact summary); payments always happen on the site; ID, date-of-birth and medical details never pass through MCP. `/mcp` itself is unchanged. Owner tools are 4.3.*

*4.3 (2026-12-01): owners get the whole admin desk on `/mcp/account`: 15 read tools and 9 `manage*` tools (every admin action except file uploads and traveller names/ages, which return the admin page). Every write is a check-only preview first; money actions (mark paid, balance paid, move, refunds, remove an add-on, resolve a cancellation, counter booking) return an approval link and run only when the signed-in owner clicks Approve on the admin site; `confirmAction` refuses them. The claim, verbatim: The public MCP creates nothing except an enquiry the customer confirms in their assistant. Signed-in MCP changes data only after a preview the human approves; anything that moves money is approved on Tripsmith's own admin site, never inside the assistant; payments always happen on the site; ID, date-of-birth and medical details never pass through MCP; the public demo owner can preview but never approve.*

## Boundaries (Viraj, 2026-11-19)
| # | Boundary |
|---|---|
| 1 | **Ten tools (v4.1), all read-only towards Tripsmith's data** (each carries `readOnlyHint`): `listDestinations`, `searchPackages`, `getPackageDetails`, `getReviews`, `comparePackages`, `checkAvailability`, `quotePrice`, `startBooking`, `startEnquiry`, `notifyMe`. The last three are **handoff tools**. They return a link to the site and never pay, hold seats, reserve or create a record. *4.1b: twelve tools. `previewEnquiry` (read-only, sends nothing) and `confirmEnquiry` (not read-only: it sends the enquiry and emails) come after `startEnquiry`. The public MCP creates nothing except an enquiry the customer confirms in their assistant.* *4.3: on `/mcp/account` only, signed-in tools write after a preview the human approves; money is approved on the admin site.* |
| 2 | **The MCP layer is an adapter.** Each tool calls the same function the v3 chat calls (`run_tool` / the `*_tool` functions). `services/mcp` holds no pricing, availability, filtering or enquiry rules. The only additions are transport concerns: absolute URLs, the enquiry link, error mapping. A parity test pins this per tool. |
| 3 | Pydantic validation on every tool (the v3 `ToolArgs`, `extra="forbid"`), a per-IP rate limit, a sanitised `mcp_requests` row per call, MCP tool errors (never stack traces). |
| 4 | **Identity is not authentication.** The rate limit keys on the **server-derived client IP** (`infra/client_ip.py`, Vercel's forwarded header; client-supplied IP headers are never trusted). MCP client name/version (from per-request metadata, or the legacy `initialize`) and `User-Agent` are recorded as **diagnostic metadata only**. They are caller-supplied and can be spoofed. |
| 5 | **No contact details pass through MCP.** Name, phone and email are typed by the customer on Tripsmith's site, exactly as in the v3 chat. *4.1b: except for `previewEnquiry`, which takes them to send an enquiry the customer confirms. The full phone and email are kept only in Upstash for at most 5 minutes and then in the enquiry row; never in a tool result, `mcp_requests`, an Upstash key, a function log, a URL or an error.* *4.3: the signed-in real owner sees customers' names, phones and emails (their business data); the demo owner sees names shortened and contacts masked; ID, date of birth, emergency contacts, food, allergies and medical notes never pass, any role.* |
| 6 | **No tenancy:** one agency, one catalogue. |
| 7 | MCP OAuth + `myBookings` / `getVoucher` (R38) stay a **stretch goal**. *Built: 4.2 (OAuth, customer tools), 4.3 (owner tools).* |
| 8 | **≈ 9 h core** (re-estimated at step 3, up from the 6 h prototype target). This is a planning estimate, not a commitment; deployment debugging and client compatibility can add to it. |

## Actors
- **MCP client:** an assistant acting for a customer; anonymous.
- **Customer:** the person behind the client; finishes booking or enquiring on the site.
- **Owner:** sees MCP usage (optional dashboard tile).

---

### R34. MCP server & tools (core)
- Endpoint `/mcp` on the api, Streamable HTTP via the official MCP Python SDK **v2** (`MCPServer`), mounted in the existing FastAPI app, stateless. Server name `tripsmith`, version from `pyproject.toml`. Works with clients on the 2026-07-28 spec (per-request metadata, no handshake) and older clients that still send `initialize`.
- **Ten tools (v4.1; v4.0 shipped four):** `listDestinations`, `searchPackages`, `getPackageDetails`, `getReviews`, `comparePackages`, `checkAvailability`, `quotePrice`, `startBooking`, `startEnquiry`, `notifyMe`, in that order, each annotated read-only (`readOnlyHint` true, `destructiveHint` false, `openWorldHint` false). The seven read tools return what the chat's tool returns; `notifyMe` returns a link to the site's alert form and creates no subscription.
- `searchPackages`, `checkAvailability`: the v3 tools unchanged.
- `startBooking`: the v3 tool (it runs the existing booking quote for the departure and party) with the URL made **absolute** (`{WEB_URL}/packages/{slug}?…#book`). It opens the Book-now sheet pre-filled; the customer pays there. It does not hold seats or take payment.
- **`startEnquiry`** (replaces v3's `createEnquiry` for MCP): takes what the chat's `createEnquiry` takes (a summary, package slug?, month?, adults?, children?; never contact details) and returns an absolute link to the site's own enquiry form (`/packages/{slug}/enquire?travelMonth=…&adults=…&children=…`, or `/contact?…#enquire` without a live package) with the month and party pre-filled, plus the redacted summary for the assistant to suggest as the message. **It creates nothing.** The lead is created only when the customer submits the form, through the existing `POST /enquiries` → `submit_enquiry()` with its existing protections (5 / 10 min / IP, 60-s dedupe, emails). The v3 chat keeps its own `createEnquiry` panel behaviour unchanged.
- Tool descriptions written for models: what each tool is for, when to call it, units (₹, nights), and that the two `start*` tools return links for the customer to open.
- **Accept:** a client lists exactly these 10 tools (12 from 4.1b) and no payment, reservation or authenticated tool, and no lead-creation tool other than 4.1b's `confirmEnquiry`; each tool returns the same data as the chat tool for the same arguments (parity test), except for the absolute URL; `startEnquiry` writes no row to `enquiries`; Claude Desktop answers "3 days in Goa under ₹15k" with real packages only.

### R34a. Enquiry form pre-fill from a link (web, core)
*Built 2026-11-19 (4.0.3) on what the site already had; replaces the earlier `enquire=1` / `note` design.*
- The site's enquiry pages (`/packages/{slug}/enquire` and `/contact#enquire`) already pre-fill their **choice** fields from the query string for the no-JS round trip: `formStateFrom` reads only `PUBLIC_FIELDS` (`type`, `travelMonth`, `adults`, `children`, `budget`). `startEnquiry` links use `travelMonth`, `adults` and `children`.
- **Nothing a person writes goes in a URL**, the site's existing rule (history, server logs, analytics, `Referer`): name, phone, email, message, preferred dates and changes are never read from the query. So no `note` travels in the link; the assistant gets the redacted summary back and suggests it as the message.
- Invalid values are harmless: a month or count that matches no option leaves the select on its default, and the form's zod schema validates everything on submit.
- **Accept:** a `startEnquiry` link opens the right page with the month and party filled (web unit test); `message`/`note`/`email` in the URL have no effect; the submitted enquiry is identical to one typed by hand.

### R35. Prompt (core if it stays ≈ 0.5 h) and resources (optional)
- Prompt `plan-a-trip(destination?, month?, budget?, party?)` returns one guided planning message. Core only if it fits ≈ 0.5 h; otherwise it moves to optional. *Built (4.0.5), core: `services/mcp/prompts.py`. One user message: what the customer knows so far, then how to use the four tools (only quote what they return; never ask for name, phone or email). Arguments are trimmed, redacted (`pii.redact()`) and cut to 120 chars; an unknown argument or prompt name is an `INVALID_PARAMS` error. `prompts/get` counts against the same `mcp:{ip}` limit, fails closed the same way, and is logged as `prompts/get`.*
- *Optional add-on:* resources `tripsmith://packages`, `tripsmith://packages/{slug}`, `tripsmith://destinations/{slug}` as markdown. This needs a **new** catalogue markdown renderer (`services/catalog/markdown.py` does not exist yet), tested on published data only, so drafts are never exposed.

### R36. Limits, logging, errors (core)
- Rate limit: `mcp:{ip}` ≤ 300 tool calls / hour (v4.1; was 60, raised because a trip-planning conversation now makes many read calls) (its own key in `infra/ratelimit.py`). No enquiry cap is needed in MCP, because MCP creates no enquiries; the site's form keeps its own limit. *4.1b: `confirmEnquiry` does create one, so it has its own fail-closed limits: per phone and per email 3 a day, per package 20 an hour, all assistant enquiries 30 an hour, previews 10 an hour per phone and per email (docs/12).*
- **Limiter outage policy:** if Upstash is unreachable, the MCP limiter fails **closed** (it returns a clear "try again shortly" MCP error), unlike the site, which fails open. MCP is anonymous and read-heavy, so refusing briefly is safer than serving unlimited calls. The same goes for a deployment with no Upstash configured at all (local dev and CI still work without it). *As built (4.0.4): the limiter result carries `degraded`; the site ignores it, MCP refuses on it.*
- `mcp_requests` row per call: method, tool/prompt name, args with free text redacted (`pii.redact()` on the `summary` field), latency, outcome, `ip_hash`, and diagnostic client name/version/User-Agent as reported. *As built (4.0.4): every string in the args is redacted and bounded (a caller can send any keys), and a refused call (over the limit, limiter down) writes no row, only a function-log warning, so a flood cannot fill the table.*
- Errors: MCP tool errors with a short message; pydantic issues summarised, never raw; no stack traces.
- **Accept:** call 301 in an hour returns a clear MCP error; with Redis down, calls are refused, not unlimited; every served call is logged; no phone number or email appears in stored args.

### R37. Developer page & proof (core)
- `/developers`: what the server does, one-line client config (Claude Desktop / Cursor / ChatGPT), the tool list, limits, and a privacy note ("no contact details or payments go through MCP"). *Built (4.0.6): static page from `web/src/lib/mcp.ts`; `tests/developers.test.tsx` reads the api's source so the tools, prompt and limit can't drift. Linked from the footer and the sitemap.*
- README section with a 30-second GIF: Claude Desktop → "plan 3 days in Goa" → real packages → a booking link that opens Tripsmith.
- *Optional:* owner dashboard tile "trips planned via MCP" (7 / 30 days, top tools).

### R38 (stretch). Authenticated tools
- MCP OAuth (an own OAuth 2.1 authorization server over the api's `users` / `sessions`) for `myBookings` and `getVoucher`. Unchanged; still stretch.

## Deployment gates (unverified until production; must pass before v4 is called shipped)
- The api's Vercel project: plan, Fluid Compute on, root directory and the resolved Python entrypoint. The function timeout is the api project's **default function timeout of 60 s** (set in the Vercel project, `resourceConfig.functionDefaultTimeout`, since #165; not in `api/vercel.json`), which is ample for request/response MCP calls. Deploys are GitHub Actions prebuilt deploys only; Vercel's own Git deployments are off (`git.deploymentEnabled: false`, #167). Confirm both on the new account.
- The MCP SDK's session manager runs inside FastAPI's `lifespan`. A mounted app's own lifespan does not run, so `/mcp` would exist but fail on its first request.
- The SDK's **Host/Origin allowlist** is configured for the production host. Its defaults are localhost-oriented and are expected to reject other hosts (e.g. `421 Misdirected Request`); confirm the behaviour on preview. Origin is validated as the Streamable HTTP spec requires.
- **Production URL: confirmed 2026-11-19** `https://tripsmith-api.virajdomadia.com/mcp`. On the production deploy of #169 (`56fc7cf`), the `mcp` job in `vercel.yml` ran the SDK's own client against it in both legacy and 2026-07-28 modes: the four tools and the prompt were listed, and `searchPackages` and `checkAvailability` answered from the live catalogue. The production Host was accepted without `MCP_HOSTS`, and a foreign `Origin` got 403. The job repeats on every deploy.
- Client compatibility: one current-spec client and one legacy (`initialize`) client both list and call the tools. *Passed 2026-11-19 on production (the same smoke job).*

## Explicitly out of scope for v4
Lead creation, payments, seat holds or any write via MCP · writing to the catalogue · contact details in links · an MCP *client* inside Tripsmith · multi-tenancy · stdio distribution (remote only) · running the v3 Gemini evals "through MCP". The client's model isn't ours to evaluate; parity tests prove the tools are the same.

## Budget
**≈ 9 h core** (milestone 4.0, planning estimate) + optional ≈ 3 h (resources + renderer 2, dashboard tile 0.5, prompt 0.5 if it leaves core) + 3 h stretch (R38). Cost: ₹0. Streamable HTTP inside the existing FastAPI function on Vercel; builds on GitHub Actions.
