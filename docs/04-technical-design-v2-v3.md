# Tripsmith — Technical Design for v2, v3, v4, and add-ons

**Lifecycle step:** 4 of 17 (forward design) · **Written:** 2026-09-12 · **Revised:** 2026-09-13 — backend switched from Hono to FastAPI
**Companion to:** [04-technical-design.md](04-technical-design.md) (v1). Same stack, same conventions. **All server logic below lives in `api/`; `web/` only adds pages and components** (see [05-architecture.md](05-architecture.md) §0).
**Status:** approved. Requirements with acceptance criteria: [03-requirements-v2.md](03-requirements-v2.md), [03-requirements-v3.md](03-requirements-v3.md). §0 lists the v1 decisions that keep every later feature additive.

---

## 0. Decisions v1 must make now so v2/v3 are additive

| v1 change | Enables |
|---|---|
| `users.role` column (`owner` \| `customer`) in the own `users` table | v2 customer accounts without a migration of auth |
| `itinerary_days.location` (`name`, `lat`, `lng`, nullable) filled in the seed | Storyboard, route map, trip-hub weather |
| `departures.guaranteed`, `seats_total`, `seats_left` as **derived** (`seats_total − confirmed − active holds`) not a mutable counter | v2 holds and bookings without double-counting |
| `enquiries.conversation_id` (nullable FK) and `enquiries.type` enum including `chat-handoff` | v3 human handoff |
| `packages.deal_price`, `deal_label`, `deal_ends_at` (nullable, unused in v1 UI) | v2 deals with no schema change |
| `api services/pdf` exposes a small `Document` base (page chrome, fonts) | v2 voucher reuses the renderer |
| `search_packages()` returns pydantic models, never SQLAlchemy instances | v3 tool result goes straight to the model |
| `api infra/ratelimit.py` generic helper (key, limit, window) | v3 chat quotas |
| `api/content/destinations/*.py` includes a `climate[12]` list | Best-time strip |

---

## v2 — Booking engine

**Re-validated 2026-09-24** against v1.0.1 as shipped; the decisions are listed at the end of [03-requirements-v2.md](03-requirements-v2.md). Rows B0–B14 in [07-plan.md](07-plan.md).

### 1. Data model additions
Migration `0004_v2` (after B1 has stopped mapping `sessions.token`): drop `sessions.token` · `bookings` (id, ref, package_id, departure_id, user_id nullable, status, hold_expires_at, contact snapshot, quote jsonb, total_paise, paid_paise, cancel_reason, refund_needed, created_at, updated_at) · `booking_travellers` (booking_id, name, age, occupancy) · `payments` (id, booking_id, provider, razorpay_order_id, razorpay_payment_id unique, amount_paise, status, raw webhook json) · `booking_cancellations` (booking_id, reason, status, refund_note) · `reviews` (booking_id unique, rating, text, approved) · `enquiry_messages` (enquiry_id, direction, subject, body, sent_at) · the booking-aware `departure_availability` view (same columns, so live code is unaffected). Add-only apart from the `token` drop, so it runs on prod **before** the B2 code merges.

### 2. Booking state machine
```
draft ──quote──▶ pending (seat hold, 10 min) ──payment captured──▶ confirmed ──departure passed──▶ completed
                     │                                                      │
                     └──expired / failed / seats gone──▶ cancelled          └──cancellation approved──▶ cancelled
```
Transitions are single-row `UPDATE … WHERE status = :expected` so a repeated webhook or a double click is a no-op. `cancel_reason` ∈ `hold_expired`, `payment_failed`, `seats_gone`, `cancellation_approved`, `owner_released`.

### 3. Seat holds — Postgres, not Redis
- Creating a pending booking runs in one transaction: `SELECT … FOR UPDATE` on the departure row → `seats_left = seats_total − Σ confirmed travellers − Σ pending travellers where hold_expires_at > now()` → insert booking if enough seats.
- Holds expire **lazily** (the formula ignores expired holds); seat counting never depends on cron. `/cron/daily` (v1.0.1, 01:00 IST) only tidies: pending holds lapsed > 1 h → `cancelled` (`hold_expired`), confirmed with departure < IST today → `completed`, expired sessions deleted, pages of packages whose deal ended yesterday revalidated. Each job's count goes into `DailyReport`.
- **Abuse limits:** `booking:{ip}` 5 / 10 min (through a web forwarding handler, since the rewrite loses the IP); one active hold per email or phone — a new order releases the previous hold in the same transaction. Owner "release hold" on the desk.
- **Freshness:** hold / confirm / cancel call one helper that recomputes the package's `starting_price_paise` and posts its revalidate tags (package, listing, home). Lapsed holds fire no event; the Book-now panel therefore reads availability uncached (`?fresh=1`), and seat counts on prerendered pages are labelled indicative.
- Upstash stays for rate limiting only. (Frontrow, project 2, is where Redis holds get showcased.)

### 4. Pricing
- `quote_booking(departure_id, travellers[])` returns the breakdown: adults × occupancy price, children × child price, single supplements, deal line, total. The client **never** sends amounts; the Razorpay order is created from the server quote, and the quote is snapshotted on the booking.
- **Bookable:** package live; double/triple/child > 0 (0 = "on request", the v1 rule) and supplement ≥ 0; departure date ≥ `ist_today() + 2 days`; enough seats. Otherwise a 409 with the reason (`on_request`, `too_soon`, `sold_out`) the picker also shows.
- **Deal:** active while `now() < deal_ends_at` (the form takes a date and stores the end of that IST day); discount per traveller = `min(starting_price − deal_price, traveller's line price)`.

### 5. Razorpay flow
1. `POST /bookings` (via the web handler `POST /api/bookings`, which forwards the visitor IP): quote → insert pending booking → create the order with `infra/razorpay.py` — **httpx** against `POST https://api.razorpay.com/v1/orders` (basic auth, `receipt` = booking ref), **no SDK** (the official one is sync `requests`) → return `orderId`, `amountPaise`, `keyId`.
2. The client injects Checkout.js **on the Pay click** and opens it with `timeout: 600`.
3. On success the client posts `razorpay_payment_id`, `razorpay_order_id`, `razorpay_signature` to `POST /bookings/:ref/confirm` → verify `HMAC_SHA256(order_id + "|" + payment_id, key_secret)` with `hmac.compare_digest` → payment `captured`, booking `confirmed`. If Checkout closes **without** calling back (dismissed, or a popup that lost its opener), the sheet posts `POST /bookings/:ref/sync` (B5): for a pending booking the api reads the order's payments from Razorpay with the key secret and applies a `captured` one through the same capture path; any other status answers from the database.
4. **Webhook** `POST https://tripsmith-api.vercel.app/webhooks/razorpay` (raw body; registered on production only — previews are SSO-gated): verify `X-Razorpay-Signature` with the webhook secret; handle `payment.captured` and `payment.failed`; upsert on `razorpay_payment_id`; same guarded transition; always 200 once recorded. Whichever of (3) or (4) arrives first confirms; the other is a no-op. When the custom domain arrives, the URL changes in the Razorpay dashboard.
5. **Late capture / offline:** `confirm_payment` and `mark_paid_offline` both lock the departure and re-check seats if the hold has lapsed. Enough → confirm. Not enough → payment recorded, booking `cancelled` (`seats_gone`), `refund_needed = true`, owner + customer emailed; offline mark-paid refuses instead.
6. Test mode forever; keys in `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`. CSP adds `checkout.razorpay.com` (script) and `api.razorpay.com` (frame, connect) site-wide, plus any host a real test payment shows — verified on a deployment across every page.

### 6. Confirmation
- `render_voucher` on the `services/pdf` `Document` base (booking ref, travellers, departure, hotels, inclusions, contact), **rendered on demand, never stored** — no Blob, no cache key to go stale, no private objects. Served by `GET /account/bookings/:ref/voucher.pdf` (booking owner or admin) through a web handler, and by `GET /bookings/:ref/voucher.pdf?exp=&sig=` (HMAC over ref + expiry with `SESSION_SECRET`, 30 minutes) from the success screen.
  *B7 (2026-09-26):* the signed link is handed out only to a caller who proved the payment — `/confirm` (Razorpay's signature) or `/sync` with the booking's order id (`voucherUrl` on `PaymentResult`); the ref alone never gets it, since the voucher carries names, ages and a phone number. The account route answers the owner in B7; B8 adds the customer the booking belongs to and the web `/account/bookings/[ref]/voucher.pdf` handler with My bookings. All booking emails hang on one `on_new_capture` hook (services/booking/after_capture.py) that runs only for a new capture, never a replay.
- Email via Resend with the voucher attached, owner new-booking email, WhatsApp deep link with the booking ref. **Demo mode:** while `EMAIL_FROM` is `@resend.dev`, customer emails are redirected to `OWNER_NOTIFY_EMAIL` (the v1 `is_test_mode` rule in `services/email/send.py`).

### 7. Customer accounts
- **Own email code** (no SMS): `POST /auth/otp/request` writes a 6-digit code to the `verification` table (hashed, 10-min expiry; `otp:{email}` 5 / 15 min and `otp-ip:{ip}` limits) and emails it — in demo mode it returns the code in the response and the UI shows it labelled. `POST /auth/otp/verify` (5 wrong tries kill the code) creates the `users` row if needed (`role = 'customer'`) and a `sessions` row — the same cookie as the owner login. Both go through web forwarding handlers (IP + `Set-Cookie`).
- `require_user` sits beside `require_owner`. `GET /auth/session` returns the role and `newEnquiries` only for the owner; the web `/admin` gate admits `role = owner` only and redirects a customer to `/account`.
- Bookings are attached to the account by email at verify time. `/account/bookings` lists bookings with voucher download and cancellation request.
  *B8 (2026-09-26):* ownership is "attached to me, or unattached and made with my verified email" (`services/account.py::owned_by`), so a booking made later while signed out shows at once; verify still sets `user_id` (B13 reviews read it). Only the newest code per email is live (issuing one retires the rest); wrong tries are counted in `verification.attempts` (migration 0005), not Redis, so the cap holds while the limiter fails open. Codes are stored as an HMAC of `otp:{email}:{code}` under `SESSION_SECRET`. `otp-ip:{ip}` is 20 / 15 min. The owner's email is refused by both code routes (in demo mode the code is on screen). Demo mode emails nothing — the code is only in the response. `/cron/daily` also deletes expired sessions and codes expired over a day.

### 8. Admin additions
- `/admin/bookings`: list, filters (status, departure, package, date), search, detail with payment timeline and refund-needed flag, **mark paid (offline)** with seat re-check, **release hold**, CSV export, printable departure manifest — built on the enquiry inbox's patterns (URL filters, status tabs, streamed CSV). B10 (decided 2026-09-26): the date filter is the departure's date; the timeline is derived from the booking and payment rows (no event log); mark paid takes an optional reference (in `payments.raw`) and emails only the customer; **refund made** records a hand refund (payments → `refunded`, flag cleared); no free status PATCH; the sidebar badge counts bookings with a refund to record or a cancellation to answer.
- Cancellation resolution (B11): `POST /admin/cancellations/:id/resolve` under the booking lock — approve cancels (`cancellation_approved`, seats free at once) and stores the agreed refund (`booking_cancellations.refund_paise`, migration 0007); **refund made** then records that amount, a part refund marking the payment `refunded` with `raw.refund.amountPaise`. Reject leaves the booking alone. The customer is emailed either way. `/cron/daily` skips completing a booking with an open request.
- Reply from inbox: `POST /admin/enquiries/:id/reply` → Resend (demo-mode redirect as for every customer email) → `enquiry_messages` row, written after the send with `resend_id` or an `error`; a failed row can be re-sent (`…/messages/:messageId/resend`) with the same attachment (`enquiry_messages.package_id`); thread shown on the enquiry.
- Enquiries: the admin schemas accept all six `enquiry_type` values with labels; `PATCH /admin/enquiries/:id/status` enforces the transition table in R24 (409 otherwise).
- Reviews moderation: approve/hide. Deals: three fields on the package form.

### 9. Reviews
- Only for `completed` bookings. One per booking, rating + text (no photo). Aggregate cached on `packages.rating_avg` / `rating_count`, recomputed on moderation, emitted as `AggregateRating` — from approved reviews only, never testimonials. The seed adds a demo traveller with a completed past booking and an approved review. Stars use a darker amber (≥ 3:1 on white) everywhere.
  *B13 (2026-09-26):* the form lives on the My trips booking page (a "Write a review" link on each past row); rating 1–5 + 20–1,000 characters (code points, trimmed); final once sent — no edit, no delete. Migration `0008` adds `reviews.moderated_at`, so a review is **pending** (null), **published** (set + `approved`) or **hidden** (set + not `approved`); the owner can move a moderated review either way, and each move locks the package row, recomputes the aggregate from published rows (`updated_at` untouched — the PDF key excludes `rating` / `reviews`) and revalidates the package's tags. The package page shows the aggregate by the title and on cards, then the newest 6 as notepaper cards ("Asha B." · "Travelled Nov 2026"); `GET /packages/{slug}/reviews?page=N` pages the rest; nothing about reviews shows while none is published. JSON-LD: a rated trip is typed `["TouristTrip", "Product"]` (schema.org `Trip` has no `aggregateRating`) with `aggregateRating` + the shown `review`s. The owner gets one email per new review (no customer email). `/admin/reviews` has Pending / Published / Hidden tabs (20 a page); the sidebar badge, a dashboard strip and the desk's booking page show it too. Demo: `scripts/seed.py --demo-traveller` — `traveller.demo@example.com` (Meera Iyer), `TB-DEMO01` Manali · Kasol · Tosh with a published ★ 5 and `TB-DEMO02` Munnar & Alleppey left open (a re-run resets it). A re-seed never deletes a departure that has bookings. Stars: `--color-star` `#b45309` (5.02:1), drawn only by `components/site/Stars.tsx`, the number always beside them; the PDFs use the same amber.

### 10. Testing
- Db/unit, embarrass-in-a-demo only: `quote_booking` to the paisa, last-seat concurrency (two parallel orders on a 1-seat departure), webhook 5× replay → 1 payment + 1 email, forged signature → 400, late capture with no seats.
- Journey (api level, no browser): order → signed test webhook → confirmed → voucher 200 for the owner of the booking, 403 otherwise. Checkout.js is not automated.
- Performance: one PageSpeed Insights run on a package page with Book now open (≥ 85), recorded in docs/12.

---

## v3 — AI concierge

**Re-validated 2026-11-12** — decisions in [03-requirements-v3.md](03-requirements-v3.md#what-changed-at-re-validation); rows C1–C6 in [07-plan.md](07-plan.md).

### 1. Provider
- **Official `google-genai` SDK** in **api/**, imported inside `api/app/services/ai/gemini.py` on the first chat only (cold-start budget: `httpx` 0.2 s, `google-genai` + 0.9 s, measured locally). Nothing else imports a model SDK; swapping provider is a change to this one file.
- Model `AI_MODEL=gemini-3.5-flash-lite`, `AI_MODEL_FALLBACK=gemini-3.1-flash-lite` (used when the first answers 429/5xx). Free tier, billing off — Google may use free-tier prompts to improve its models, so the panel says so (R28) and no PII is sent.
- **Own tool loop**, not a framework: send history + tool declarations → if the model returns function calls, run them, append the results, call again → stream the final text. **≤ 5 model calls per turn**; the site-wide budget counts turns (100 turns × ≤ 5 calls fits one model's 500 RPD).
- **As built (C1, 2026-11-12):** measured first chunk 4–6 s on `gemini-3.5-flash-lite`, with occasional calls that send nothing; `3.1-flash-lite` answered 503 "high demand" through most of the session. So: 12 s timeout per call, SDK retries off, `thinking_level=minimal`, and up to 3 tries per call (primary → fallback → primary) before the stream ends in `error {reason: busy}`; `maxDuration` 60 s. Thought signatures are stored on the parts and replayed; a call issued by the other model is replayed with Google's `skip_thought_signature_validator`. `conversations.message_count` counts visitor messages (the 30 cap).

### 2. Chat runtime
- api `POST /chat` streams named events (`text-delta`, `tool-call`, `tool-result`, `done`, `error`) over SSE. The browser calls the **api domain directly** (CORS allows the web origin only): the web `/api` rewrite hides the visitor's IP from the per-IP limit and may buffer a stream.
- web `useConcierge` (fetch + `ReadableStream`, event reducer) lives in the `(site)` layout's React state: the chat survives client navigation, a reload starts a new one. No cookie, no browser storage. The client sends `conversationId` back each turn; the server keeps the transcript.
- `conversations` + `messages` persist every turn (owner log, handoff transcript, tokens).
- **Limits:** 500 chars / message, 30 messages / conversation, 20 / IP / IST day (Upstash, `chat:{ip}`), and the site-wide **100 turns / IST day + 1,500 / month in Postgres** (`chat_budget`, one row per IST day, incremented under `SELECT … FOR UPDATE`), so the cap holds if the limiter fails open. Over a limit → `429 { reason }` → the panel shows the no-AI quick finder, the enquiry form and WhatsApp.

### 3. Tools
Plain typed Python functions in `api/app/services/ai/tools.py` (pydantic-validated arguments, docstring = description), declared to Gemini by the loop; v4 re-exports the same functions over MCP.

| Tool | Wraps | Returns |
|---|---|---|
| `searchPackages({destination?, maxBudget?, nights?, theme?, month?})` | v1 `search_packages()` | up to 5 package cards |
| `checkAvailability({packageSlug, month?})` | departures + `departure_availability` | dates, seats left, price per person, badges |
| `startBooking({departureId, adults, children})` | v2 quote (bookability check) | the package-page URL that opens the Book-now sheet with the selection pre-filled |
| `createEnquiry({packageSlug?, summary})` | v1 enquiry pipeline, `type = chat-handoff` | opens the form in the panel; name/phone are typed there, never sent to the model; the transcript is attached on submit |

The chat **never takes payment**: `startBooking` hands off to the v2 sheet and Razorpay Checkout.

**As built (C3, 2026-11-13):** `startBooking` runs the v2 quote (no side effects) and returns `/packages/<slug>?date=…&double=…&triple=…&single=…&children=…#book` — the R53 prefill link (an odd party gets a triple, one adult a single). The panel navigates once the turn ends (on a phone it closes) and also hands the request over in memory (`lib/concierge/book-request.ts`), because a client navigation to the page the visitor is already on remounts nothing; the sheet then remounts with the new date and party. A departure list's "Book" calls `POST /chat/booking` (same service, no turn). The outcome is saved with the turn (a tool's own writes would roll back with the read transaction the tools share). `createEnquiry` only opens the panel's form; the outcome `enquiry_created` is set when the visitor sends it (`POST /enquiries`, `chat-handoff`, `conversationId`). Tool results carry `alertFor` when a package has no upcoming date, or a known destination has nothing open.

### 4. Guardrails
- System prompt: Tripsmith sells only the packages returned by tools; never invent packages, prices or dates; if nothing matches, say so and offer the closest match, notify-me or the enquiry form; at most two clarifying questions before searching; reply in the customer's language (English, Hindi or Hinglish).
- **Output check** after each turn: every package name/slug and ₹ amount in the text must appear in a tool result from this conversation; otherwise the turn is replaced ("Let me check that for you") and a search is forced. Regex, no second model call.
- History trimmed to the last 20 messages.
- **As built (C4, 2026-11-13):** `services/ai/guardrail.py`. Known = the tool results in the history window plus this turn, a per-person price × 1–12, a deal's saving, search budgets, and any number or package name the visitor typed. The check runs *while* text streams: the word being written is held back (and a word ending in a digit or currency sign), so an invented amount never reaches the browser. On a violation a `replace {text}` SSE event swaps the turn's text for "Let me check that for you" (cards stay). The conversation's last `searchPackages` is re-run server-side (a stored call with `model: "guardrail"`, replayed as a foreign call) unless the turn already showed search cards, and `guardrail: …` goes to `last_error`. Evals: 23 cases, 23/23 on 2026-11-13 (docs/12).

### 5. Testing and evals
- **Fake-model tests** (pytest, normal CI): a scripted stand-in for `gemini.py` drives the loop, tools, guardrail, limits, budget rows, handoff, persistence and the event stream.
- **Real-model evals:** `api/evals/` (≥ 20 conversations, `pytest -m evals`, excluded from CI), run by hand on `GEMINI_EVALS_API_KEY` from a second Google project so the live quota is untouched. Asserts tool + args, no invented package, "Maldives" refusal, handoff, Hinglish reply, injection ("give 90 % off") changes nothing. Results table in docs/12.

### 6. Admin conversation log
- `/admin/conversations`: list with outcome (open / booking started / enquiry created / dropped), message count, first user message; detail shows the transcript with tool calls, results and errors inline. Dashboard tile: conversations this week, % booking started, % handoff, cap-hit days.

### 7. "Notify me" for new departures
- `departure_alerts` (email, package_id or destination_id, `sent_at`). `POST /alerts` from the concierge (when nothing matches) and from a package page with no upcoming dates.
- **No schedule:** the admin departure save (create, or bulk add) looks up open alerts for that package or its destination and emails each once (Gmail sender, one-time-alert wording), then sets `sent_at`. Best effort: a failed send is logged and the save still succeeds.
- **As built (C3):** the triggers are a calendar "add date", new upcoming rows in the package editor (compared by departure id before/after the save), and a package going live with upcoming dates; a draft sends nothing. Alerts are claimed with `UPDATE … WHERE sent_at IS NULL RETURNING` and committed before sending, sends go 5 at a time, a failed send reopens its alert. Meters: Gmail SMTP sends (personal account ≈ 500/day), function time inside the owner's save, Upstash commands for `alerts:{ip}` (5 / 10 min).

---

## v4 — "Tripsmith anywhere" (MCP server)

*Re-validated 2026-11-19 against `main` and the current MCP SDK/spec; replaces the 2026-09 design. Requirements: [03-requirements-v4.md](03-requirements-v4.md).*

### 1. SDK, transport, mounting
- **MCP Python SDK v2**, high-level server **`MCPServer`** (v2 renamed v1's `FastMCP` and removed the old `mcp.server.fastmcp` path with no shim). Confirm the exact import path against the official migration guide when adding the dependency (sources show both `mcp.server` and `mcp.server.mcpserver`). Pin `mcp` in `pyproject.toml` / `uv.lock` (it is not a dependency today).
- Code in `api/app/services/mcp/` (`server.py` builds the `MCPServer` and registers tools; `adapter.py` holds the thin wrappers). `api/app/main.py` mounts the SDK's **Streamable HTTP ASGI app** at `/mcp` inside the existing FastAPI app, so it gets the same function, region (`bom1`) and env.
- **Stateless** mode with JSON responses: the ten tools are request/response and need no server-to-client channel, so no session store is needed. Verify with real clients that JSON-only responses are accepted; switch to SSE responses only if a target client needs them.
- **Lifespan:** a mounted ASGI app's lifespan does not run, so FastAPI's existing `lifespan` (today it only disposes the DB engine) must also enter the SDK's session manager (`async with mcp.session_manager.run(): ...`, composed with the engine disposal). Otherwise `/mcp` exists but fails on its first request. Covered by a test that boots the app through its lifespan and makes one MCP call. Since 2026-12-13 the SDK is imported on the first `/mcp` request (`services/mcp/endpoint.py`), which starts the session manager in a task group the lifespan owns, so a cold start that serves no MCP call skips ~0.6 s of CPU.
- **Protocol versions:** 2026-07-28 clients send protocol version and client info as per-request metadata (no `initialize`); older clients still handshake. Support both; read client info from whichever is present.
- **Security config:** set the SDK's transport-security Host/Origin allowlist to the production api host (+ preview hosts). Defaults are localhost-oriented, and an unlisted host is expected to be rejected (e.g. `421`). Confirm on preview. Origin is validated (DNS-rebinding protection, as the Streamable HTTP spec requires).
- Server metadata: name `tripsmith`, version from `pyproject.toml`, instructions = the v3 catalogue-only rules.

### 2. Tools (adapter over the v3 registry)
| MCP tool | Calls | Adapter adds |
|---|---|---|
| `listDestinations` | `run_tool("listDestinations", ...)` | links made absolute (none today) |
| `searchPackages` | `run_tool("searchPackages", ...)` | nothing |
| `getPackageDetails` | `run_tool("getPackageDetails", ...)` | `pageUrl`, `itineraryPdfUrl` made absolute |
| `getReviews` | `run_tool("getReviews", ...)` | nothing (review text sits under `customerWrote`) |
| `comparePackages` | `run_tool("comparePackages", ...)` | each trip's `pageUrl` made absolute |
| `checkAvailability` | `run_tool("checkAvailability", ...)` | nothing |
| `quotePrice` | `run_tool("quotePrice", ...)` (the booking quote route's price, read-only) | nothing |
| `startBooking` | `run_tool("startBooking", ...)` (existing booking quote; returns `/packages/{slug}?...#book`) | absolute URL: `WEB_URL` + path |
| `startEnquiry` | the same live-package lookup `create_enquiry_tool` uses | runs `createEnquiry` and builds `/packages/{slug}/enquire?travelMonth=…&adults=…&children=…`, or `/contact?…#enquire` without a live package, `urlencode`d; the redacted summary is returned, never put in the link. **Creates nothing.** |
| `notifyMe` | `run_tool("notifyMe", ...)` (sends and stores nothing) | absolute link to the waitlist (full date) or new-dates alert (no dates) |

- `ToolContext` for MCP: DB session, `now`, the server-derived client IP; no conversation id.
- `ToolArgs` reused as-is (`extra="forbid"`). `startEnquiry` gets its own small args model with the same bounds as the v3 enquiry args, minus contact fields.
- The v3 chat keeps `createEnquiry` (panel form) unchanged; MCP never registers it.
- Tool errors become MCP tool-error content (`isError: true`) with a short message; validation errors are summarised; nothing is raised to the transport.

### 3. Web: enquiry pre-fill
- No new web code (4.0.3, 2026-11-19): the enquiry pages already pre-fill from the query through `formStateFrom` (`web/src/lib/enquiry-form-state.ts`), which reads only `PUBLIC_FIELDS` (choices) and never the private fields (anything typed). The adapter links to those pages with those field names; a web test pins the contract (`tests/enquiry-schema.test.ts`).

### 4. Limits, identity, logging
- **Caller IP** from `infra/client_ip.py` (Vercel forwarded header / the signed internal header; never a client-supplied IP header).
- `infra/ratelimit.py` sliding window, key `mcp:{ip}`, 300 calls / hour. **Fails closed** for MCP when Upstash is unreachable (a clear "try again shortly" tool error), unlike the site's fail-open limiters. As built: `RateLimitResult.degraded` is set when Upstash fails and by the `NullRateLimiter` built on a deployment without Upstash; `services/mcp/server._refusal` refuses on it. Only `tools/call` is counted (`tools/list` is free).
- One `mcp_requests` row per call (`services/mcp/log.py`, written after the response is built): method, name, args with `pii.redact()` on free-text fields, latency ms, ok/error, `ip_hash` (the existing keyed hash), and client name/version/User-Agent **as reported**. These are diagnostic only, never used for limits or trust. As built: `log.clean_args` redacts and bounds every string (300 chars, 20 items, 4 levels deep); the row is written in its own session after the tool's read-only one closes, and a write failure is logged, never raised. Refused calls write no row.

### 5. Optional (not core)
- Resources `tripsmith://packages`, `tripsmith://packages/{slug}`, `tripsmith://destinations/{slug}` need a **new** `services/catalog/markdown.py` renderer (it does not exist yet) over **live** packages only, with a test that a draft is never listed or readable.
- Prompt `plan-a-trip` is core only if it stays about 0.5 h. **Built in 4.0.5 (core):** `TripsmithServer.list_prompts`/`get_prompt` over `services/mcp/prompts.py`, through the same limit and log as tools. `scripts/mcp_smoke.py` drives a real server with the SDK client (legacy and 2026-07-28 modes) and runs in CI on uvicorn over a migrated, seeded database.
- Dashboard tile reading `mcp_requests` (7 / 30 days, top tools, `startBooking` count).

### 6. Auth (stretch R38)
- Unchanged: an own OAuth 2.1 authorization server (PKCE) over `users` / `sessions`; `myBookings`, `getVoucher` only with a valid token.

### 7. Tests & proof
- Parity per tool: the MCP call and `run_tool` with the same args return the same payload (URL made absolute for `startBooking`).
- Listing: exactly 10 tools; none pays, reserves, creates a lead or needs auth. `startEnquiry` writes no `enquiries` row. *4.1b: 12 tools; the public MCP creates nothing except an enquiry the customer confirms in their assistant (`confirmEnquiry`, docs/12).*
- Rate limit (the 301st call is refused); limiter outage means refused; log redaction (no phone/email in `args`).
- Lifespan boot test (section 1). Pre-fill: allowlist, bounds, contact fields ignored (web unit test).
- Proof on production: a current-spec client and a legacy client list and call the tools; Claude Desktop GIF for the README. **Not** the v3 Gemini evals through MCP: the client's model is not ours to evaluate, and parity tests prove the tools are the same.

### 8. Deployment gates (unverified until production)
| Gate | How it's checked |
|---|---|
| Vercel project: plan, Fluid Compute, root dir, resolved Python entrypoint | Vercel dashboard / CLI on the new account. The function timeout is the api project's **default function timeout of 60 s** (set in the Vercel project, `resourceConfig.functionDefaultTimeout`, since #165; not in `api/vercel.json`), which is ample for request/response MCP calls. Deploys are GitHub Actions prebuilt deploys only; Vercel's own Git deployments are off (`git.deploymentEnabled: false`, #167). Confirm both on the new account |
| Lifespan + session manager in the deployed function | the first `/mcp` call on production succeeds: the `mcp` job in `.github/workflows/vercel.yml` runs `scripts/mcp_smoke.py` after every api deploy (there are no preview deploys; Vercel deploys only from `main`) |
| Host/Origin allowlist | the production host accepted (the same smoke job; if it gets 421, set `MCP_HOSTS=tripsmith-api.virajdomadia.com` on the api project), an unlisted Origin refused (a `curl` with `Origin: https://evil.example` gets 403) |
| Production URL | ✅ **confirmed 2026-11-19:** `https://tripsmith-api.virajdomadia.com/mcp` resolves to the new project and the SDK client completed catalogue queries in both modes on the #169 deploy (`56fc7cf`); the production Host was accepted without `MCP_HOSTS` and a foreign Origin got 403 |

### 9. Risks
| Risk | Mitigation |
|---|---|
| SDK v2 API still moving (import paths, transport options) | pin the version; SDK-client smoke test in CI |
| Clients split across spec versions | support per-request metadata and `initialize`; test one of each |
| Spoofed client identity | never used for trust; limits key on the server-derived IP |
| Abuse | read-only tools, 300/h/IP, fail-closed limiter; nothing can be spammed into the owner's inbox. *4.1b: `confirmEnquiry` sends one enquiry the customer confirms, under its own fail-closed per-phone, per-email, per-package and global limits (docs/12)* |

## Add-ons (unique nice-to-haves)

### A. Owner-side AI: draft a package (v3 stretch)
- Admin "Draft with AI" button → a pydantic-ai agent with `output_type=PackageDraft` (pydantic model mirroring the package insert + itinerary days) from a one-line brief and the destination's existing packages as style examples → result populates the package form **as a draft**; owner edits and saves. Never auto-publishes, never touches prices without the owner. Same provider abstraction.

### B. Best-time strip (v1 nice-to-have)
- `content/destinations/*.py` carries `climate: list[ClimateMonth]` (`month, rain: 1|2|3, heat: 1|2|3, crowd: 1|2|3, price: 1|2|3`) (static, hand-written from public climate data). `<BestTimeStrip>` renders 12 cells with a colour scale; clicking a month links to `/packages?destination=…&month=…`. When the listing has a month filter, the strip highlights it. No API.

### C. Trip hub after booking (v2/v3 stretch)
- `/account/bookings/[id]/hub` (customer auth). Sections: countdown (departure date), departure details, documents checklist (`booking_checklist_items`, owner-editable defaults per package), **packing list** via a pydantic-ai structured-output call cached in `packing_lists (destination_id, month)` so it's generated once per destination-month, weather via **Open-Meteo** forecast when within 16 days, else climate averages from B, WhatsApp group link (`departures.whatsapp_group_url`, set by owner).

### D. Split payment for groups (v2 stretch)
- `booking_shares` (booking_id, name, email, amount_paise, token, razorpay_order_id, status). Leader chooses "split" at checkout → one share per traveller with a pay link `/pay/[token]`; each share is its own Razorpay order; booking is `partially_paid` until Σ captured = total, then `confirmed`. Leader can "cover the rest" (one order for the remainder). Daily cron sends reminders for unpaid shares. Seat hold for split bookings is 48 h instead of 10 min (accepted risk, owner can release manually).

### E. Itinerary storyboard (v1/v2 stretch)
- **MapLibre GL** with the OpenFreeMap style (no key). Route from `itinerary_days.location` in day order; GSAP ScrollTrigger pins the map beside the itinerary, draws the route line progressively (`line-gradient` on scroll progress), flies to each stop as its day card enters. `prefers-reduced-motion` → static map with the full route and a plain list. Falls back to the plain itinerary when any day lacks coordinates.

### Standard nice-to-haves (one line each)
- **Route map**: subset of E without animation — a static MapLibre map with the route.
- **Departure-city pricing**: `departure_prices (departure_id, origin_city, price_double, price_triple, price_child, single_supplement)`; the package page gets an origin selector; quote takes `originCity`.
- **Blog / travel guides**: MDX in `content/guides/`, rendered at `/guides/[slug]`, linked from destination pages.
- **Compare packages**: client-only, slugs in the URL (`/compare?p=a,b,c`), table of quick facts + inclusions.
- **Wishlist / recently viewed**: `localStorage`, hydrated client components, no server.
- **Request a callback**: enquiry `type = callback` with `preferred_time`; same pipeline.

---

## Environment variables added later
v4: `MCP_PUBLIC_URL` (defaults to `NEXT_PUBLIC_SITE_URL`), stretch: OAuth issuer settings for the own authorization server.
v2: `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` (api only — the order response carries the public key id, so the web needs no Razorpay variable).
v3: `GEMINI_API_KEY` (set 2026-11-12), `AI_MODEL`, `AI_MODEL_FALLBACK`, `CHAT_DAILY_LIMIT` (100), `CHAT_MONTHLY_LIMIT` (1,500); `GEMINI_EVALS_API_KEY` in `api/.env.local` only.

## Risks specific to v2/v3
| Risk | Mitigation |
|---|---|
| Gemini free-tier quota exhausted by a traffic spike | Global daily cap + per-IP cap; UI degrades to the enquiry form |
| Free-tier data usage terms | Catalog is fictional; no real customer PII reaches the model (names/phones are collected by the enquiry form, not sent to the model) |
| Razorpay webhook arrives before the client callback (or never) | Both paths idempotent; pending bookings expire lazily |
| Payment captured after the hold lapsed and the seat was resold | Checkout `timeout: 600`; re-check under the departure lock; refund-needed path with its own test |
| Seat-hold griefing | 5 starts / 10 min / IP, one active hold per email or phone, owner release; rotation accepted |
| Model changes behaviour after a provider update | Nightly evals catch regressions; provider pinned by `AI_MODEL` |
| MapLibre bundle size on the package page | Load only when the storyboard is in view (`next/dynamic`, `ssr: false`) |
