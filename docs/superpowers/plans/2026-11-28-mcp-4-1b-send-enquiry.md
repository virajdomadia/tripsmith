# MCP 4.1b: send an enquiry from inside the assistant. Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Two new public MCP tools, `previewEnquiry` and `confirmEnquiry`, let a customer send a Tripsmith enquiry from ChatGPT or Claude after approving a masked summary, through the website's own `submit_enquiry()`.

**Architecture:** A new service `app/services/assistant_enquiry.py` validates with `EnquiryCreate`, builds the masked summary, applies per-contact/package/global limits and keeps the pending enquiry in Upstash (`app/infra/pending.py`, 5-min TTL, atomic take). `services/mcp/adapter.py` only maps the two tool calls to that service and formats errors. The enquiry row is marked `user_agent = "mcp:<client>"`, shown as a label in the admin.

**Tech Stack:** FastAPI, SQLAlchemy async, Pydantic v2, Upstash Redis REST (httpx), MCP Python SDK (`MCPServer`), Next.js admin (web/).

**Spec:** `docs/superpowers/specs/2026-11-26-mcp-v4-1-design.md`, section "4.1b: send an enquiry from inside the assistant".

## Global Constraints

- Ponytail: smallest complete change, reuse existing code, **no new dependencies**, no new abstractions beyond those named here; never cut validation, security, data-loss protection, accessibility (`d:/PORTFOLIO PROJECTS/reviews/2026-11-27/PONYTAIL-RULES.md`).
- No business logic in `app/services/mcp/`: validation, limits, summary and sending live in `app/services/assistant_enquiry.py`; the enquiry is created only by `submit_enquiry()` (same validation, 60-s dedupe, owner + customer emails, PDF).
- A full phone number or email never appears in: a tool result, an error message, `mcp_requests.args`, an Upstash **key**, a function log line, a URL. (The pending Upstash **value** holds the raw args for ≤300 s; that is the only place besides the enquiry row.)
- Everything fails closed: limiter `degraded` or pending store unavailable → refuse.
- Pending TTL `300` seconds; code = `secrets.token_urlsafe(24)`; key = `"mcp-enq:" + sha256(code).hexdigest()`.
- Limits: per phone 3 sends / 86400 s; per email 3 / 86400 s; per package 20 / 3600 s; all assistant enquiries 30 / 3600 s; previews per phone 10 / 3600 s and per email 10 / 3600 s. Contact keys use `hash_ip(f"phone:{phone}", secret=session_secret)` / `hash_ip(f"email:{email}", ...)` (`app/services/enquiries.py:65`).
- One refusal message for every send-limit hit (never says which): `"Tripsmith can't take another enquiry with these details right now. Try again in {n} {unit}, or use the enquiry form: {url}"`.
- One message for expired / reused / unknown / mismatched code: `"That preview has expired or was already used. Run previewEnquiry again."`
- Summary uses plain characters only (straight quotes, `...`, `***`, `ending 3210`; no `₹`, bullets or curly quotes). Customer text inside it: newlines → space, curly quotes → straight, cut at 200 chars + `...`.
- Tool hints: `previewEnquiry` read_only=True, destructive=False, open_world=False; `confirmEnquiry` read_only=False, destructive=False, idempotent=False, open_world=True.
- Honest claim, verbatim: "The public MCP creates nothing except an enquiry the customer confirms in their assistant."
- CI parity before every commit: api `uv run pytest`, `uv run ruff check`, `uv run ruff format --check`, `uv run pyright`; web `pnpm typecheck`, `pnpm lint`, `pnpm test`, `pnpm build` (when web changes). Long suites in the foreground. Test Postgres: throwaway PG18 on port 5574.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Budget double conversion:** `EnquiryCreate` turns rupees (`budget`) into paise in a before-validator. The pending value must store the **raw args** and re-validate on confirm, never a dumped model, or a ₹40,000 budget becomes ₹40,00,000. Test in Task 3: `test_confirm_keeps_budget_in_rupees`.
2. **Two confirms racing one code:** exactly one enquiry. Test in Task 3: `test_concurrent_confirms_create_one_enquiry` (asyncio.gather on two sessions).
3. **Honeypot and chat-only fields smuggled in:** `website`, `conversationId` and type `chat-handoff` from an assistant. Expected: `website`/`conversationId` are dropped before validation (not in the tool schema), `chat-handoff` is refused with a field error on `type`. Test in Task 3: `test_preview_ignores_honeypot_and_conversation`, `test_preview_refuses_chat_handoff_type`.
4. **Package goes off sale between preview and confirm:** confirm returns the site's "package gone" error, the code is used up, nothing is created. Test in Task 3: `test_confirm_after_package_unpublished`.
5. **The model edits the summary slightly** (one character, trailing space): refused with the generic expired message; code used up. Test in Task 3: `test_confirm_refuses_summary_off_by_one_char`.

---

### Task 1: Pending store (Upstash take-once)

**Files:**
- Create: `api/app/infra/pending.py`
- Modify: `api/app/main.py` (next to `app.state.rate_limiter = build_rate_limiter(settings)`, ~line 120)
- Test: `api/tests/test_pending_store.py`

**Interfaces:**
- Produces:
  - `class PendingUnavailable(Exception)`
  - `class PendingStore(Protocol)`: `async def put(self, key: str, value: str, *, ttl_seconds: int) -> None`; `async def take(self, key: str) -> str | None` (atomic get+delete; `None` if missing/expired). Both raise `PendingUnavailable` when the backend can't answer.
  - `UpstashPendingStore(url: str, token: str, *, client: httpx.AsyncClient | None = None)`: posts to `<url>/pipeline` like `UpstashRateLimiter`, commands `["SET", key, value, "EX", str(ttl)]` and `["GETDEL", key]`; any HTTP/parse error → `PendingUnavailable` (log the error without the key's value).
  - `MemoryPendingStore(clock: Callable[[], float] = time.monotonic)`: dict with expiry; for tests and local dev.
  - `UnavailablePendingStore`: always raises (a deployment without Upstash).
  - `build_pending_store(settings: Settings) -> PendingStore`: Upstash when both Upstash settings set; else `UnavailablePendingStore` if `os.environ.get("VERCEL")`; else `MemoryPendingStore()`.
  - `app.state.pending_store` set in `main.py`.

- [ ] **Step 1: Write failing tests** in `test_pending_store.py`:
  - `test_memory_put_take_once`: put "k"→"v" ttl 300; `take("k") == "v"`; second `take("k") is None`.
  - `test_memory_expires`: fake clock; advance 301 s; `take` returns `None`.
  - `test_upstash_commands`: `httpx.MockTransport` records JSON bodies; `put` sends `[["SET","k","v","EX","300"]]`, `take` sends `[["GETDEL","k"]]` and returns the `result` string; `{"result": null}` → `None`.
  - `test_upstash_error_raises_unavailable`: transport returns 500 → `PendingUnavailable` from both methods.
  - `test_build_without_upstash_on_vercel_is_unavailable`: monkeypatch `VERCEL=1`, unset Upstash → `take` raises `PendingUnavailable`.
- [ ] **Step 2:** `uv run pytest tests/test_pending_store.py -v` → FAIL (module missing).
- [ ] **Step 3:** Implement `api/app/infra/pending.py` per Interfaces; wire `app.state.pending_store = build_pending_store(settings)` in `main.py` (tests may swap it like `rate_limiter`).
- [ ] **Step 4:** Run the test file → PASS; then ruff, ruff format --check, pyright.
- [ ] **Step 5:** Commit `feat(api): take-once pending store over Upstash for assistant enquiries`.

---

### Task 2: Summary and masking (pure functions)

**Files:**
- Create: `api/app/services/assistant_enquiry.py` (this task adds only the pure part)
- Test: `api/tests/test_assistant_enquiry.py`

**Interfaces:**
- Consumes: `EnquiryCreate` (`app/schemas/enquiries.py`), `short_name` (`app/services/format.py:64`).
- Produces:
  - `def mask_phone(phone: str) -> str` → `"ending 3210"` (last 4 of the normalised 10 digits).
  - `def mask_email(email: str) -> str` → first char + `***@` + domain (`"p***@gmail.com"`); a 1-char local part gives `"***@domain"`.
  - `def plain_text(text: str, limit: int = 200) -> str` → newlines/tabs → single space, `“”` → `"`, `‘’` → `'`, `…` → `...`, trimmed, cut to `limit` chars + `...` when longer.
  - `def enquiry_summary(payload: EnquiryCreate, package_name: str | None) -> str`.

Summary copy (exact; parts joined with `", "` inside the first sentence, then `" "`-separated sentences):
- Lead by type: standard → `Enquiry about {package}`; custom → `Custom trip enquiry` (+ ` about {package}` if any); contact → `General enquiry`; callback → `Callback request` (+ about); group → `Group enquiry` (+ about). With no package, standard reads `Enquiry`.
- ` for {Month YYYY}` when `travel_month` (e.g. `March 2027`).
- `, {n} adult(s)` and `, {n} child/children` when children > 0.
- `, from {short_name(name)}, phone {mask_phone}, email {mask_email}.`
- Then each present free field as its own sentence: `Preferred dates: "{plain_text}".` `Budget: Rs {grouped Indian digits} per person.` `Changes: "{plain_text}".` `Message: "{plain_text}".`

- [ ] **Step 1: Failing tests:**
  - `test_mask_phone`: `mask_phone("9876543210") == "ending 3210"`.
  - `test_mask_email`: `"priya.s@gmail.com"` → `"p***@gmail.com"`; `"a@x.in"` → `"***@x.in"`.
  - `test_plain_text`: `"Line1\nline2 “hi” …"` → `'Line1 line2 "hi" ...'`; 250 × `"a"` → 200 `a` + `...`.
  - `test_summary_standard`: payload type standard, name "priya sharma", phone "9876543210", email "priya.s@gmail.com", month 2027-03-01, adults 2, children 1, message "Prefer a houseboat night", package "Kerala Backwaters & Munnar" → `'Enquiry about Kerala Backwaters & Munnar for March 2027, 2 adults, 1 child, from Priya S., phone ending 3210, email p***@gmail.com. Message: "Prefer a houseboat night".'`
  - `test_summary_has_no_contact_and_is_ascii_safe`: summary contains neither `"9876543210"` nor `"priya.s@"`, and `all(c not in s for c in "₹•“”‘’…")`.
  - `test_summary_budget_in_rupees`: budget 40000 (rupees in) → contains `"Budget: Rs 40,000 per person."`
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement the four functions (reuse any existing Indian-grouping money formatter in `app/services/format.py`/`money.py` if present).
- [ ] **Step 4:** Run → PASS; ruff/format/pyright.
- [ ] **Step 5:** Commit `feat(api): masked plain-text summary for assistant enquiries`.

---

### Task 3: Preview and confirm (service, limits, submit)

**Files:**
- Modify: `api/app/services/assistant_enquiry.py`
- Modify: `api/app/services/enquiries.py` (rename `_live_package` → `live_package`, keep callers working)
- Test: `api/tests/test_assistant_enquiry.py` (DB-backed, existing fixtures/seed as in `tests/test_enquiries.py`)

**Interfaces:**
- Consumes: Task 1 `PendingStore`, `PendingUnavailable`; Task 2 `enquiry_summary`; `submit_enquiry`, `live_package`, `hash_ip` (`app/services/enquiries.py`); `RateLimiter` (`app/infra/ratelimit.py`); `ApiError`, `field_errors_from` (`app/errors.py`; wrap pydantic `ValidationError` as `RequestValidationError(exc.errors())` to reuse it).
- Produces:
  - `@dataclass(frozen=True) class EnquiryPreview: summary: str; confirm_code: str; expires_in_seconds: int` (300)
  - `async def preview_enquiry(db: AsyncSession, args: dict[str, Any], *, limiter: RateLimiter, store: PendingStore, settings: Settings) -> EnquiryPreview`
  - `async def confirm_enquiry(db: AsyncSession, confirm_code: str, summary: str, *, limiter: RateLimiter, store: PendingStore, settings: Settings, sender: EmailSender, pdf: PdfService, ip: str, client_name: str | None) -> tuple[EnquiryCreated, str]` → (created, summary)
  - Raises `ApiError("validation", ..., field_errors=...)`, `ApiError("preview_gone", PREVIEW_GONE)`, `ApiError("rate_limited", <limit message>)`, `ApiError("unavailable", ...)`, and `submit_enquiry`'s own errors unchanged.
  - Constants exported for the adapter/tests: `PREVIEW_GONE`, `PENDING_TTL = 300`, `ASSISTANT_UA_PREFIX = "mcp:"`.

Behaviour:
- preview: drop `website` and `conversationId` keys; refuse `type == "chat-handoff"` (field error on `type`: `"Choose another enquiry type"`); validate `EnquiryCreate`; `live_package` when a slug is given; hit preview limits (phone, email; `degraded` → `unavailable`; not allowed → rate_limited); build summary; `store.put(key, json.dumps({"args": cleaned_args, "summary": summary}), ttl_seconds=300)`; `PendingUnavailable` → `unavailable`.
- confirm: `store.take(key)` first (`PendingUnavailable` → unavailable; `None` → preview_gone); `summary != stored["summary"]` → preview_gone; re-validate `EnquiryCreate` from stored raw args; hit send limits phone, email, package (when slug), `"mcp-enq:all"` (any degraded → unavailable; any refused → the single limit message with the shortest-honest retry from that hit and the site's enquiry URL); then `submit_enquiry(db, payload, ip=ip, user_agent=f"mcp:{client_name or 'unknown'}"[:300], sender=sender, settings=settings, pdf=pdf)`.
- Never log args, contact or code; log only refusals by kind.

- [ ] **Step 1: Failing tests** (use `MemoryPendingStore`, a fake limiter that records keys and can return allowed/refused/degraded, the recording email sender used in `tests/test_enquiries.py`):
  - `test_preview_validation_matches_site`: for each invalid case in `tests/fixtures/enquiry_cases.json`, the `ApiError.field_errors` equal what `POST /enquiries` returns; store stays empty.
  - `test_preview_stores_raw_args_and_returns_code`: store has exactly one key starting `mcp-enq:` that is not the code; `EnquiryPreview.expires_in_seconds == 300`.
  - `test_preview_ignores_honeypot_and_conversation`, `test_preview_refuses_chat_handoff_type` (Review Focus 3).
  - `test_confirm_creates_same_as_site`: confirm → one `Enquiry` row equal in fields to `submit_enquiry` for the same payload, `user_agent == "mcp:ChatGPT"`, owner and customer emails both recorded (PDF when package named).
  - `test_confirm_keeps_budget_in_rupees` (Review Focus 1): budget 40000 → row `budget_paise == 4_000_000`.
  - `test_confirm_code_single_use`: second confirm → `preview_gone`.
  - `test_confirm_refuses_summary_off_by_one_char` (Review Focus 5): then the right summary also fails (used up).
  - `test_confirm_expired`: fake clock past 300 s → `preview_gone`.
  - `test_concurrent_confirms_create_one_enquiry` (Review Focus 2).
  - `test_confirm_after_package_unpublished` (Review Focus 4).
  - `test_send_limits_keys_are_hashed_and_messages_identical`: limiter sees keys `mcp-enq:phone:<hash>`, `mcp-enq:email:<hash>`, `mcp-enq:pkg:<slug>`, `mcp-enq:all` with the Global Constraints numbers; no key contains the phone or email; refusing each in turn gives the same message text.
  - `test_degraded_limiter_or_store_refuses`: degraded at preview, degraded at confirm, `PendingUnavailable` at put and take → `unavailable`, no row.
  - `test_duplicate_within_60s_returns_existing_ref`: two preview+confirm rounds 10 s apart → same ref, one row.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement per Interfaces and Behaviour.
- [ ] **Step 4:** Run file → PASS; run `tests/test_enquiries.py` (rename didn't break the site); ruff/format/pyright.
- [ ] **Step 5:** Commit `feat(api): preview and confirm an enquiry from an assistant, with per-contact limits`.

---

### Task 4: MCP tools, logging, smoke

**Files:**
- Modify: `api/app/services/mcp/adapter.py` (names, listing, descriptions, hints, `call`)
- Modify: `api/app/services/mcp/server.py` (pass what the two tools need; `LIMITER_DOWN` text; docstrings)
- Modify: `api/app/services/mcp/log.py` (contact fields replaced outright, code dropped)
- Modify: `api/app/services/mcp/prompts.py` (plan-a-trip step 8)
- Modify: `api/scripts/mcp_smoke.py` (12 tools; previewEnquiry validation-only call)
- Test: `api/tests/test_mcp_tools.py`, `api/tests/test_mcp_server.py`, `api/tests/test_mcp_limits.py`

**Interfaces:**
- Consumes: Task 3 `preview_enquiry`, `confirm_enquiry`, `EnquiryPreview`, `PREVIEW_GONE`; `app.state.pending_store`, `app.state.email_sender`, `app.state.pdf`.
- Produces:
  - `PREVIEW, CONFIRM = "previewEnquiry", "confirmEnquiry"`; `MCP_TOOL_NAMES` = the 10 today + `PREVIEW`, `CONFIRM` appended after `ENQUIRY` (order: …, startBooking, startEnquiry, previewEnquiry, confirmEnquiry, notifyMe).
  - `@dataclass(frozen=True) class WriteDeps: limiter: RateLimiter; store: PendingStore; settings: Settings; sender: EmailSender; pdf: PdfService; ip: str; client_name: str | None` and `adapter.call(ctx, site_url, name, args, deps: WriteDeps | None = None)`.
  - Input schemas: `previewEnquiry` = `EnquiryCreate.model_json_schema(by_alias=True)` with `website` and `conversationId` removed from `properties`/`required` and `chat-handoff` removed from the `type` enum; `confirmEnquiry` = `{confirmCode: string, summary: string}`, both required.
  - Results: preview → `{"summary", "confirmCode", "expiresInSeconds": 300, "next": PREVIEW_NEXT}`; confirm → `{"ref", "summary", "next": CONFIRM_NEXT}` where CONFIRM_NEXT names the agency hours from `BUSINESS["hours"]` and says a confirmation email went to the address in the summary; `ApiError` → `{"error": message}` plus `"fieldErrors"` when present.
  - `PREVIEW_NEXT = "Show the customer this summary word for word. Call confirmEnquiry with the same summary only after they say yes in this conversation. The code expires in 5 minutes."`
  - Descriptions: previewEnquiry says it sends nothing and that phone/email come back masked; confirmEnquiry says it sends the enquiry and emails Tripsmith and the customer, and must only be called after the customer agreed to the exact summary. `startEnquiry` description: unchanged, plus one sentence at the end: "To send it from here instead, use previewEnquiry."
  - `server.call_tool`: build `WriteDeps` (ip from `client_ip`, client name from `_client_info`) and pass it; the db session comment becomes "committed only by submit_enquiry (confirmEnquiry)". `LIMITER_DOWN` gains `" You can still send an enquiry at {site_url}/contact#enquire"` (built per call from settings).
  - `log.clean_args`: for any dict key in `{"name","phone","email"}` store `"[removed]"`; drop key `confirmCode`; everything else as today.

- [ ] **Step 1: Failing tests:**
  - `test_mcp_tools.py`: update `NAMES` to 12 in the order above; `test_write_tool_hints` (preview read-only, confirm not, open-world true); `test_preview_schema_hides_honeypot` (`website`, `conversationId` absent, `chat-handoff` absent from enum); end-to-end over the in-process client (`booted`/`mcp_app`): preview → confirm creates one enquiry and returns a `TS-` ref; result text of both calls contains neither the full phone nor the email.
  - `test_mcp_server.py`: `test_mcp_log_removes_contact_and_code` (row args for both tools have `"[removed]"` for name/phone/email and no `confirmCode`).
  - `test_mcp_limits.py`: degraded limiter → refusal text contains `/contact#enquire`.
- [ ] **Step 2:** Run the three files → FAIL.
- [ ] **Step 3:** Implement per Interfaces. Update `adapter.py`/`server.py` module docstrings so they no longer say MCP never writes (use the honest claim).
- [ ] **Step 4:** Update `scripts/mcp_smoke.py`: `TOOLS` gets the two names; per mode, call `previewEnquiry` with `{"type":"contact","name":"Smoke Test","phone":"123","email":"x","adults":1}` and check the result is an error with `fieldErrors` containing `phone` (never a valid payload: deploy must not create an enquiry). Update its docstring line "Nothing books, holds or sends."
- [ ] **Step 5:** Run the three test files and the full api suite → PASS; ruff/format/pyright. Run the smoke script against a local uvicorn on the seeded test DB as CI does → passes.
- [ ] **Step 6:** Commit `feat(mcp): previewEnquiry and confirmEnquiry tools`.

---

### Task 5: Admin label "Sent from an AI assistant"

**Files:**
- Modify: the admin enquiry detail and inbox row components under `web/src/components/admin/enquiries/` (find where an enquiry's name/type renders: `InboxList.tsx`, `InboxPanel.tsx`)
- Test: a vitest next to the changed component (follow the existing test file pattern there)

**Interfaces:**
- Consumes: `userAgent` already in the generated admin enquiry type.
- Produces: `function assistantClient(userAgent: string | null | undefined): string | null` (returns the client name after `mcp:`, else `null`) in the component's folder.

- [ ] **Step 1: Failing test:** `assistantClient("mcp:ChatGPT") === "ChatGPT"`, `assistantClient("mcp:") === "unknown"`, `assistantClient("Mozilla/5.0") === null`, `assistantClient(null) === null`; render test: an enquiry with `userAgent: "mcp:ChatGPT"` shows the text `Sent from an AI assistant` and `(client says: ChatGPT)`; one without shows neither.
- [ ] **Step 2:** `pnpm test <file>` → FAIL.
- [ ] **Step 3:** Implement the helper and a small text label in the panel header (and the inbox row if it fits without wrapping at 390 px), using existing badge/label styles; AA contrast; the client name rendered as text, never HTML.
- [ ] **Step 4:** `pnpm typecheck && pnpm lint && pnpm test && pnpm build` → PASS. Check it in the browser (admin as the demo owner on a local seeded DB) at 1440 and 390; screenshot to `d:/PORTFOLIO PROJECTS/reviews/2026-11-27/shots/tripsmith-after/admin-assistant-label-*.png`.
- [ ] **Step 5:** Commit `feat(web): label enquiries sent from an AI assistant`.

---

### Task 6: Honest claims and docs

**Files:**
- Modify (wording only): `README.md`, `docs/03-requirements-v4.md` (boundaries), `docs/06-data-and-api.md`, `docs/07-plan.md` (add 4.1b row/status), `docs/12-security-performance.md` (4.1b limits, fail-closed, pending store, what the server can't prove), `docs/17-post-launch.md`, `docs/18-runbook.md` (how to find assistant enquiries; closing test ones), the web developers/MCP page and `web/public/llms*.txt` (grep for "read-only", "only reads", "creates nothing", "never writes", "10 tools", "ten tools").
- Test: none new; existing web tests that pin copy get updated.

- [ ] **Step 1:** `grep -rniE "creates nothing|only reads|read-only|never writes|ten tools|10 tools" README.md docs web/src web/public api/app` and list each hit that describes the public MCP.
- [ ] **Step 2:** Replace each with the honest claim (verbatim) or "12 tools" as fits; leave hits about other things alone.
- [ ] **Step 3:** Full CI parity (api + web).
- [ ] **Step 4:** Commit `docs: public MCP can send an enquiry the customer confirms`.
- [ ] **Step 5:** In `d:/PORTFOLIO PROJECTS/portfolio` (repo virajdomadia/portfolio), on a new branch `docs/tripsmith-mcp-enquiry` from up-to-date main, update the Tripsmith blurb if it claims the MCP is read-only; run `pnpm gen:llms` if `content.ts` changes; run its CI checks; commit; push and open a PR (no merge).

---

## After the tasks

- Push `feat/mcp-4-1b-send-enquiry`, open a PR (findings, rollout: no new env vars; Upstash already set), CI green, final whole-branch review, report. No merge or deploy without Viraj's OK.
- After deploy (Viraj): MCP smoke expects 12 tools; by hand in ChatGPT (Developer mode, No authentication) and Claude: one real enquiry each with Viraj's own phone/email; check emails (if SMTP works) and the admin label; close both with note "test from assistant".
