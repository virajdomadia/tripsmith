# Tripsmith — Database + API Design (whole app: v1, v2, v3, v4, add-ons)

**Lifecycle step:** 6 of 17 · **Written:** 2026-09-12 · **Revised:** 2026-09-13 — backend switched from Hono to FastAPI · 2026-09-24 — v1.0.1 hardening (as-built corrections) · 2026-09-24 — v2 re-validated (see the end of [03-requirements-v2.md](03-requirements-v2.md))
**Inputs:** [03-requirements.md](03-requirements.md), [04-technical-design.md](04-technical-design.md), [04-technical-design-v2-v3.md](04-technical-design-v2-v3.md), [05-architecture.md](05-architecture.md)
**Scope:** every table and every endpoint the product will ever have, tagged with the version that introduces it. **Revised 2026-09-12:** all of Part C is served by `api/` as REST endpoints; `web/` calls them via the `/api/*` rewrite. **Revised 2026-09-13:** `api/` is FastAPI (Python) — SQLAlchemy models, Alembic migrations, pydantic schemas; the auth tables are our own (§A2); image upload is a server-side proxy; `GET /meta` added. The "action" names in the tables are the api service-function names (written here in the camelCase the API contract uses; the Python functions are the snake_case equivalents); their HTTP routes are in §C-REST. v1 builds only the v1-tagged tables **plus the forward-compat columns marked ⏩** (nullable, unused by v1 UI) so v2/v3 need no destructive migrations.

## Conventions

- IDs: `text` primary keys, cuid2 (`cuid2` PyPI package, `cuid_wrapper()`); human refs (`TS-7F3K2Q`) for enquiries and bookings.
- Money: **integer paise** (`_paise` suffix), INR only. Never floats.
- Time: `timestamptz`; departure dates are `date`.
- Slugs: `text unique`, lowercase-kebab, immutable after publish — enforced from v1.0.1: a package slug locks once `first_published_at` is set (or it is live), a destination slug once it has had a live package; a change is a 400 `fieldErrors.slug`.
- Enums: Postgres enums via SQLAlchemy `Enum(..., native_enum=True)` backed by Python `StrEnum`s in `app/models/enums.py`; the same enums appear in the pydantic schemas and therefore in the generated TS types.
- ORM: SQLAlchemy 2.0 async (asyncpg) declarative models in `app/models/`; Alembic revisions in `api/alembic/` (`ALEMBIC_URL=… uv run alembic upgrade head` — `ALEMBIC_URL` is required, there is no fallback to `DATABASE_URL`); views are created with raw SQL inside the revision.
- Deletes: hard deletes only where nothing references the row; otherwise blocked in the domain layer.
- Every table: `created_at timestamptz default now()`, mutable tables also `updated_at`.

---

## Part A — Schema

### A1. Enums

| Enum                   | Values                                                               | Version                        |
| ---------------------- | -------------------------------------------------------------------- | ------------------------------ |
| `user_role`            | `owner`, `customer`                                                  | v1 (⏩ customer used in v2)    |
| `package_status`       | `draft`, `live`                                                      | v1                             |
| `theme`                | `beach`, `hills`, `honeymoon`, `family`, `adventure`, `heritage`     | v1                             |
| `occupancy`            | `double`, `triple`, `single`, `child`                                | v1 (pricing) / v2 (travellers) |
| `enquiry_type`         | `standard`, `custom`, `contact`, `callback`, `group`, `chat-handoff` | v1 (⏩ last three)             |
| `enquiry_status`       | `new`, `contacted`, `converted`, `closed`                            | v1                             |
| `email_status`         | `sent`, `failed`, `skipped`                                          | v1                             |
| `message_direction`    | `outbound`, `inbound`                                                | v2                             |
| `booking_status`       | `pending`, `confirmed`, `partially_paid`, `cancelled`, `completed`   | v2                             |
| `payment_provider`     | `razorpay`, `offline`                                                | v2                             |
| `payment_status`       | `created`, `captured`, `failed`, `refunded`                          | v2                             |
| `cancellation_status`  | `requested`, `approved`, `rejected`                                  | v2                             |
| `cancel_reason`        | `hold_expired`, `payment_failed`, `seats_gone`, `cancellation_approved`, `owner_released` | v2               |
| `share_status`         | `unpaid`, `paid`, `cancelled`                                        | v2 add-on D                    |
| `conversation_outcome` | `open`, `booking_started`, `enquiry_created`, `dropped`              | v3                             |
| `message_role`         | `user`, `assistant`, `tool`, `system`                                | v3                             |

### A2. Auth (own implementation) — v1

**`users`** — id, name, email unique, password_hash text null (argon2; null for OTP-only customers), **role user_role default 'customer'** ⏩, created_at, updated_at.
**`sessions`** — id, user_id FK → users (cascade), token_hash text unique (hex sha256 of the opaque random token; the raw token lives only in the cookie), expires_at timestamptz, ip, user_agent, created_at. Index `(user_id)`; expired rows are deleted lazily on lookup. The legacy `token` column is nullable and unused since `0003`; B1 stops mapping it and `0004_v2` drops it.
**`verification`** — id, identifier text (email), code_hash text, expires_at timestamptz, consumed_at null, created_at. Index `(identifier, created_at desc)`. ⏩ Created in `0001_v1`, used only by the v2 email OTP (`POST /auth/otp/request` / `verify`).
The seed creates the single `role = 'owner'` row from `OWNER_EMAIL` / `OWNER_PASSWORD`. v2 adds no auth tables. A code dies after 5 wrong tries (attempt count kept in the limiter, key `otp-try:{verification id}`).

### A3. Catalog — v1

**`destinations`**

| Column                 | Type             | Notes                                                             |
| ---------------------- | ---------------- | ----------------------------------------------------------------- |
| id                     | text PK          |                                                                   |
| slug                   | text unique      |                                                                   |
| name                   | text             | "Goa"                                                             |
| tagline                | text             | one line                                                          |
| intro                  | text             | 2–3 paragraphs, markdown                                          |
| cover_url              | text             | Blob URL                                                          |
| region                 | text             | "West India"                                                      |
| best_months            | smallint[]       | 1–12                                                              |
| climate                | jsonb            | ⏩ add-on B: `[{month, rain, heat, crowd, price}]` × 12, each 1–3 |
| position               | smallint         | display order                                                     |
| first_published_at     | timestamptz null | set when one of its packages first goes live; locks the slug      |
| created_at, updated_at | timestamptz      |                                                                   |

**`packages`**

| Column                 | Type                                | Notes                                                                                                                                                           |
| ---------------------- | ----------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| id                     | text PK                             |                                                                                                                                                                 |
| slug                   | text unique                         |                                                                                                                                                                 |
| destination_id         | text FK → destinations (restrict)   |                                                                                                                                                                 |
| name                   | text                                | "North Goa Beaches"                                                                                                                                             |
| summary                | text                                | card blurb                                                                                                                                                      |
| themes                 | theme[]                             | GIN index                                                                                                                                                       |
| nights, days           | smallint                            | days = nights + 1 enforced by check                                                                                                                             |
| departure_city         | text                                | "Ex-Mumbai" default text; real per-origin pricing is add-on                                                                                                     |
| highlights             | text[]                              | 3–5                                                                                                                                                             |
| inclusions, exclusions | text[]                              |                                                                                                                                                                 |
| hotels                 | jsonb                               | `[{name, city, stars, nights}]`                                                                                                                                 |
| faq                    | jsonb                               | `[{q, a}]`                                                                                                                                                      |
| cover_image_id         | text FK → package_images (set null) |                                                                                                                                                                 |
| status                 | package_status default 'draft'      |                                                                                                                                                                 |
| featured               | boolean default false               | home page                                                                                                                                                       |
| starting_price_paise   | integer                             | **cached**: min `price_double_paise` over upcoming, priced departures with seats left (0 = on request); recomputed on package writes and daily by `/cron/daily` |
| deal_price_paise       | integer null                        | ⏩ v2                                                                                                                                                           |
| deal_label             | text null                           | ⏩ v2                                                                                                                                                           |
| deal_ends_at           | timestamptz null                    | ⏩ v2                                                                                                                                                           |
| rating_avg             | numeric(2,1) null                   | ⏩ v2 reviews                                                                                                                                                   |
| rating_count           | integer default 0                   | ⏩ v2 reviews                                                                                                                                                   |
| first_published_at     | timestamptz null                    | set on the first publish, never cleared; locks the slug                                                                                                         |
| edited_at              | timestamptz null                    | moved only by form saves; the optimistic-concurrency version (`editedAt` / `expectedEditedAt`, C4)                                                              |
| created_at, updated_at | timestamptz                         |                                                                                                                                                                 |

Indexes: `(destination_id, status)`, `(status, featured)`, GIN on `themes`.

**`itinerary_days`** — id, package_id FK (cascade), day_no smallint, title, description (markdown), meals `{b,l,d}` as three booleans `meal_b/meal_l/meal_d`, stay text (hotel/city), **location_name, lat, lng** (⏩ all nullable, for storyboard / route map / weather), unique `(package_id, day_no)`.

**`departures`** — id, package_id FK (cascade), date `date`, seats_total smallint, guaranteed boolean default false, price_double_paise, price_triple_paise, price_child_paise, single_supplement_paise (all integer), whatsapp_group_url text null (⏩ add-on C), created_at, updated_at. Unique `(package_id, date)`; index `(date)`.

`seats_left` is **never stored**. It is computed by the view below.

**`departure_availability`** (SQL view, v1 definition uses only v1 tables; v2 migration replaces it):

```sql
-- v1
select d.id as departure_id, d.seats_total as seats_left from departures d;
-- v2 (0004_v2, create or replace — same columns and types; clamped at 0)
select d.id as departure_id,
       greatest(d.seats_total - (
         select count(*) from bookings b join booking_travellers t on t.booking_id = b.id
         where b.departure_id = d.id
           and (b.status in ('confirmed','partially_paid','completed')
                or (b.status = 'pending' and b.hold_expires_at > now()))
       ), 0)::smallint as seats_left
from departures d;
```

In v1 the admin can additionally set `seats_total` down to simulate "filling fast" for the demo.

**`package_images`** — id, package_id FK (cascade), url, alt, width, height, position smallint. Index `(package_id, position)`.

**`testimonials`** — id, name, city, text, rating smallint (1–5), package_id FK null (set null), position, created_at.

### A4. Enquiries — v1

**`enquiries`**

| Column                 | Type                         | Notes                           |
| ---------------------- | ---------------------------- | ------------------------------- |
| id                     | text PK                      |                                 |
| ref                    | text unique                  | `TS-XXXXXX`                     |
| type                   | enquiry_type                 |                                 |
| package_id             | text FK null (set null)      |                                 |
| name, phone, email     | text                         | phone validated `^[6-9]\d{9}$`  |
| travel_month           | date null                    | first of month                  |
| adults, children       | smallint                     |                                 |
| message                | text null                    |                                 |
| preferred_dates        | text null                    | custom                          |
| budget_paise           | integer null                 | custom                          |
| changes                | text null                    | custom: "what would you change" |
| preferred_time         | text null                    | ⏩ callback                     |
| status                 | enquiry_status default 'new' |                                 |
| email_status           | email_status                 |                                 |
| conversation_id        | text FK null → conversations | ⏩ v3 handoff                   |
| ip_hash, user_agent    | text                         | abuse tracing, hashed           |
| created_at, updated_at | timestamptz                  |                                 |

Indexes: `(status, created_at desc)`, `(package_id)`, `(phone, package_id, created_at)` for dedupe.

**`enquiry_notes`** — id, enquiry_id FK (cascade), body, created_at. Append-only.
**`enquiry_messages`** (v2) — id, enquiry_id FK (cascade), direction, subject, body, resend_id, sent_at.

### A5. Analytics — v1

**`package_views`** — package_id FK (cascade), day `date`, count integer. PK `(package_id, day)`; index `(day)`.

### A6. Bookings — v2

**`bookings`**

| Column                                     | Type                             | Notes                                  |
| ------------------------------------------ | -------------------------------- | -------------------------------------- |
| id, ref                                    | text                             | ref `TB-XXXXXX`                        |
| package_id, departure_id                   | FK (restrict)                    |                                        |
| user_id                                    | FK null → users                  | attached at checkout by email          |
| status                                     | booking_status default 'pending' |                                        |
| hold_expires_at                            | timestamptz                      | 10 min; 48 h when `split`              |
| contact_name, contact_phone, contact_email | text                             | snapshot                               |
| origin_city                                | text null                        | ⏩ departure-city add-on               |
| quote                                      | jsonb                            | breakdown snapshot: lines, deal, total |
| total_paise, paid_paise                    | integer                          |                                        |
| cancel_reason                              | cancel_reason null               | set with `cancelled`                   |
| refund_needed                              | boolean default false            | late capture with no seats             |
| split                                      | boolean default false            | add-on D                               |
| created_at, updated_at                     | timestamptz                      |                                        |

Indexes: `(departure_id, status)`, `(user_id, created_at desc)`, `(status, hold_expires_at)`; V7 (`0027`) adds `(package_id)` and `(created_at)`, and on other tables `enquiry_notes (enquiry_id)`, `coupon_packages (package_id)`, `email_sends (package_id)` and `date_changes (from_departure_id)`, `(to_departure_id)` — the plans are in docs/12 § Fixed in V7.

**`booking_travellers`** — id, booking_id FK (cascade), name, age smallint, occupancy, position smallint (0006: entry order, 0 = first; every reader orders by it).
**`payments`** — id, booking_id FK, share_id FK null (add-on D), provider, razorpay_order_id text, razorpay_payment_id text **unique null**, amount_paise, status, raw jsonb (last webhook payload), created_at, updated_at. Index `(razorpay_order_id)`.
**`booking_cancellations`** — id, booking_id FK unique, reason, status, refund_note, created_at, resolved_at.
**`reviews`** — id, booking_id FK **unique**, package_id FK, user_id FK, rating smallint (1–5), text, approved boolean default false, moderated_at timestamptz null (B13, `0008`: null = pending; set = published or hidden by `approved`), created_at. Index `(package_id, approved)`.

### A7. Concierge — v3

**`conversations`** — id, ip_hash text, user_id FK null, outcome default 'open', model, message_count integer, tokens_in, tokens_out integer default 0, first_user_message text (denormalised for the admin list), last_error text null, created_at, updated_at. Index `(created_at desc)`, `(outcome, created_at desc)`. *(Re-validated 2026-11-12: no session cookie — the client holds the id in React memory; `provider` dropped, Gemini only.)*
**`messages`** — id, conversation_id FK (cascade), role, parts jsonb (message parts: text, tool-call, tool-result — the same event shapes the stream emits), tokens_in, tokens_out integer null, created_at. Index `(conversation_id, created_at)`.
**`chat_budget`** — day date PK (IST), turns integer default 0, cap_hit_at timestamptz null. The site-wide cap: a turn is refused when the day's row ≥ `CHAT_DAILY_LIMIT` or the month's sum ≥ `CHAT_MONTHLY_LIMIT`; incremented under a row lock.
**`departure_alerts`** — id, email (lower-cased), package_id FK null, destination_id FK null, created_at, sent_at null. Check: exactly one of package_id/destination_id. Partial unique `(email, package_id, destination_id)` where `sent_at is null`. One email per alert, then closed — no token, no unsubscribe.
**`ai_generations`** (add-on A audit) — id, kind (`package_draft` | `packing_list`), brief text, output jsonb, provider, model, created_at.

### A7b. MCP — v4

**`mcp_requests`** — id, client_name text null, client_version text null, user_agent text null (these three as reported by the caller: diagnostic only, never trusted), method text (`tools/call` | `resources/read` | `prompts/get`), name text (tool/resource/prompt), args jsonb (PII-stripped; 4.1b: a `name`, `phone` or `email` key is stored as `"[removed]"` and `confirmCode` is dropped), latency_ms integer, ok boolean, error text null, ip_hash text, created_at. Index `(created_at desc)`, `(name, created_at)`.

### A8. Add-on tables

| Table                     | Columns                                                                                                                   | Add-on                 |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------- | ---------------------- |
| `booking_shares`          | id, booking_id FK, name, email, amount_paise, token unique, status share_status, razorpay_order_id, paid_at, reminded_at  | D split payment        |
| `booking_checklist_items` | id, booking_id FK, label, done boolean, position                                                                          | C trip hub             |
| `packing_lists`           | destination_id FK, month smallint, items jsonb, generated_at — PK `(destination_id, month)`                               | C trip hub             |
| `departure_prices`        | departure_id FK, origin_city, price_double/triple/child_paise, single_supplement_paise — PK `(departure_id, origin_city)` | departure-city pricing |

### A9. Entity relationship (whole app)

```mermaid
erDiagram
  destinations ||--o{ packages : has
  packages ||--o{ itinerary_days : has
  packages ||--o{ departures : has
  packages ||--o{ package_images : has
  packages ||--o{ package_views : counts
  packages ||--o{ enquiries : about
  packages ||--o{ testimonials : about
  enquiries ||--o{ enquiry_notes : has
  enquiries ||--o{ enquiry_messages : has
  conversations ||--o{ messages : has
  conversations ||--o| enquiries : handoff
  users ||--o{ sessions : has
  users ||--o{ bookings : owns
  departures ||--o{ bookings : for
  departures ||--o{ departure_prices : per_origin
  bookings ||--o{ booking_travellers : has
  bookings ||--o{ payments : has
  bookings ||--o| booking_cancellations : has
  bookings ||--o| reviews : has
  bookings ||--o{ booking_shares : split
  bookings ||--o{ booking_checklist_items : has
  destinations ||--o{ packing_lists : per_month
  destinations ||--o{ departure_alerts : watch
  packages ||--o{ departure_alerts : watch
```

### A10. Migration plan

| Migration      | Contents                                                                                                                                                        |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `0001_v1`      | enums (all v1 + ⏩ values), `users` / `sessions` / `verification`, catalog, enquiries, notes, views, `departure_availability` v1 view (raw SQL in the revision) |
| `0004_v2`      | drop `sessions.token` (after B1 stops mapping it); booking enums, bookings, travellers, payments, cancellations, reviews, enquiry_messages; **replace** `departure_availability` view (same columns). Run on prod before the B2 code merges |
| `0028_v3`      | conversations, messages, chat_budget, departure_alerts; FK `enquiries.conversation_id` becomes enforced (`ai_generations` waits for add-on A). Planned as `0005_v3`; renumbered 2026-11-12 (prod is at `0027`) |
| `0029_mcp_requests` | `mcp_requests` (v4 4.0.4). Expand-only: one new table                                                                                                       |
| `0007+_addons` | one migration per add-on table group, only when built                                                                                                           |

As built, v1.0.1 added two expand-only revisions, so the v2+ revisions above are numbered from `0004` (the next free number when each is built): `0002_first_published_at` (`packages.first_published_at`, `packages.edited_at`, `destinations.first_published_at`, backfilled from live/enquired packages) and `0003_hash_session_tokens` (`sessions.token_hash`, backfilled; `token` made nullable). Both run before the api deploy; prod is at `0003`. v2 then added `0005_otp_attempts`, `0006_traveller_position`, `0007_resolve_and_reply` and `0008_review_moderation` (`reviews.moderated_at`, B13), each add-only and run on prod before its code merged.

---

## Part B — Seed content shape (v1)

```python
# api/content/packages/goa_north_beaches.py
from content._schema import define_package

package = define_package(
    slug="goa-north-beaches", destination="goa", name="North Goa Beaches",
    themes=["beach", "family"], nights=3, departure_city="Ex-Mumbai",
    summary="…", highlights=["…"], inclusions=["…"], exclusions=["…"],
    hotels=[{"name": "Lemon Tree Amarante", "city": "Candolim", "stars": 4, "nights": 3}],
    itinerary=[
        {"day": 1, "title": "Arrive Goa · Candolim", "description": "…", "meals": "D",
         "stay": "Candolim", "location": {"name": "Candolim", "lat": 15.518, "lng": 73.762}},
        …,
    ],
    faq=[{"q": "…", "a": "…"}],
    departures=[
        {"date": "2026-11-14", "seats_total": 20, "guaranteed": True,
         "price_double": 14999, "price_triple": 13999, "price_child": 8999, "single_supplement": 4500},
        …,
    ],
    images=["goa/north-1.jpg", …],   # under api/content/photos
)
```

`define_package(...)` returns a validated pydantic `PackageContent` (likewise `define_destination` → `DestinationContent`, with `climate[12]`), so a bad seed fails at import — and `scripts/seed.py` imports every module before writing a row. `meals` is a string over `"BLD"` (`"BD"` = breakfast + dinner) mapped to `meal_b/meal_l/meal_d`. Prices in the seed are rupees for readability; the seed script converts to paise.

---

## Part C — API surface

### C0. Conventions

- Everything is HTTP on `api/`. **Reads** are `GET` with query params; **writes** are `POST/PUT/PATCH/DELETE` with JSON bodies (multipart only for image upload) validated by pydantic models in `app/schemas/`. FastAPI emits `/openapi.json` and Swagger UI at `/docs` (ReDoc off) from the same models; `api/openapi.json` is committed and `web/src/lib/api-types.ts` is generated from it (`pnpm gen:api`).
- Success: `2xx` with the JSON payload. Errors:
  ```ts
  type ApiError = {
    error: {
      code:
        | 'validation'
        | 'unauthorized'
        | 'forbidden'
        | 'not_found'
        | 'rate_limited'
        | 'conflict'
        | 'internal';
      message: string;
      fieldErrors?: Record<string, string>;
      reason?: string; // a machine-readable cause, mostly on 409s (`sold_out`, `coupon_expired`, …)
    };
  };
  ```
  with matching status (400/401/403/404/429/409/500). Pydantic `RequestValidationError` → `validation` with `fieldErrors` keyed by field path (`"itinerary.2.title"`); blank query params are treated as absent. Unexpected errors are captured by Sentry and returned as `internal`.
- Auth: own session cookie (opaque token from `sessions`, first-party through the rewrite). `/admin/*` routes depend on `require_owner`; `/account/*` (v2) on `require_user`. `GET /auth/session` returns the role and includes `newEnquiries` only for the owner; the web `/admin` gate admits owners only and redirects a customer to `/account` (v2). Webhooks use provider signatures; crons use `Authorization: Bearer CRON_SECRET`.
- `reason` (mostly on 409s) is a plain snake_case string the web may branch on (booking, coupons, waitlist, My trips, sign-in, the owner's desk). The booking and coupon ones are `UnbookableReason` / `CouponReason` in `api/app/schemas/bookings.py`; the rest are literals at the raise site.
- `GET /meta` (v1, public, cached like other public GETs) returns the constants both sides need: `themes` (with labels), `badges` (with labels), `enquiryTypes`, `limits` (`maxTravellers`, `maxThemesPerPackage`, `enquiryMessageMax`, `imageMaxBytes`); since V8 also `rules` (`depositPercent`, `balanceDays`, `graceDays`, `minPartPaise`, `reminderDays`, `holdMinutes`, `leadDays`, `freeChangeDays`, `changeHoldMinutes`, `onlineChangeDays`, `changeFeePaise`, `gstPercent`, `cancellationTiers[{fromDays, keptPercent, refund}]`, `ages{childMin, childMax, adultMin}`) and `retention` (`enquiryDays`, `detailsDays`, `sessionDays`) — the web reads these and copies none. The same values are OpenAPI enums in the generated types; the endpoint exists for runtime labels and for anything outside the TS build (MCP clients, the developer page).
- Public `GET`s send `Cache-Control: public, s-maxage=60, stale-while-revalidate=300`; web additionally tags its fetches for on-demand revalidation. A tagged fetch adds `?fresh=1`, which `FreshQueryMiddleware` (`api/app/middleware.py`) answers with `no-store` instead, so the revalidated re-fetch isn't delayed by Vercel's edge cache sitting in front of the api.
- `web/` keeps only: `POST /revalidate` (secret), OG image routes, sitemap/robots, the no-JS enquiry proxy, and thin forwarding handlers that pass the visitor's address to the api's limiter (`X-Client-Ip` + shared secret — the plain rewrite would give every visitor Vercel's hop address): `POST /api/enquiries`, `POST /api/views`, `POST /api/auth/login`, `POST /api/auth/logout`, `GET /packages/[slug]/itinerary.pdf`; v2 adds `POST /api/bookings`, `POST /api/auth/otp/request`, `POST /api/auth/otp/verify` (copies `Set-Cookie`) and `GET /account/bookings/[ref]/voucher.pdf`. `/api/docs` is a 307 to the api's own `/docs`.
- Rate-limit keys (sliding window, one atomic Upstash `EVAL`; rejected hits are not recorded): `enquiry:{ip}` 5 / 10 min, `enquiry-email:{inbox hash}` 5 / day (review 2026-11-29), `login:{ip}` 10 / 10 min, `views:{ip}` 60 / 10 min (silent 204), `pdf:{ip}` 60 / 10 min (GET only; v1.0.1); v2 `booking:{ip}` 5 / 10 min, `otp:{email}` 5 / 15 min, `otp-ip:{ip}` 10 / 15 min, `otp-try:{id}` 5 per code; v3 `chat:{ip}` 20 / IST day (the site-wide cap lives in Postgres `chat_budget`, not Upstash).
- `HEAD` is answered on every `GET` route (GET's status and headers, no body); the PDF route never renders on a `HEAD`.

### C-REST. Endpoint map (whole app)

| Version     | Method + path                                                                                                                                                                                                                                                                                                                | Handler (see tables below)                 | Auth                                  |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------ | ------------------------------------- |
| v1          | `GET /health` · `GET /meta`                                                                                                                                                                                                                                                                                                  | — · `getMeta`                              | public                                |
| v1          | `GET /packages`                                                                                                                                                                                                                                                                                                              | `searchPackages`                           | public                                |
| v1          | `GET /packages/:slug`                                                                                                                                                                                                                                                                                                        | `getPackage`                               | public                                |
| v1          | `GET /packages/:slug/departures?month=`                                                                                                                                                                                                                                                                                      | `getDeparturesForMonth`                    | public                                |
| v1          | `GET /packages/:slug/itinerary.pdf`                                                                                                                                                                                                                                                                                          | pdf                                        | public                                |
| v1          | `GET /destinations` · `GET /destinations/:slug`                                                                                                                                                                                                                                                                              | `listDestinations` · `getDestination`      | public                                |
| v1          | `GET /home`                                                                                                                                                                                                                                                                                                                  | `getHomeData`                              | public                                |
| v1          | `POST /enquiries`                                                                                                                                                                                                                                                                                                            | `submitEnquiry`                            | public, rate-limited                  |
| v1          | `POST /views`                                                                                                                                                                                                                                                                                                                | `recordView`                               | public                                |
| v1          | `POST /auth/login` · `POST /auth/logout` · `GET /auth/session`                                                                                                                                                                                                                                                               | own auth (`login`, `logout`, `getSession`) | public (login rate-limited) / cookie  |
| v1          | `GET /admin/dashboard`                                                                                                                                                                                                                                                                                                       | `getDashboard`                             | owner                                 |
| v1          | `GET /admin/destinations` (all, unfiltered) · `GET /admin/destinations/:id` · `POST/PUT/DELETE /admin/destinations[/:id]` · `POST /admin/destinations/cover` (multipart ≤ 4 MB, resized ≤ 2000 px → Blob `destinations/uploads/`)                                                                                            | destination CRUD                           | owner                                 |
| v1          | `GET/POST/PUT/DELETE /admin/packages[/:id]` · `POST /admin/packages/:id/status` · `POST /admin/packages/:id/duplicate`                                                                                                                                                                                                       | package CRUD                               | owner                                 |
| v1          | `POST /admin/packages/:id/images` (multipart proxy upload) · `PATCH /admin/packages/:id/images` (whole gallery order + cover) · `PATCH /admin/packages/:id/images/:imageId` (alt text) · `DELETE /admin/packages/:id/images/:imageId`                                                                                        | image ops                                  | owner                                 |
| v1          | `GET /admin/enquiries?status=&type=&packageId=&from=&to=&q=&page=` (server-side filter, name/phone search, 50 per page) · `GET /admin/enquiries/:id` · `PATCH /admin/enquiries/:id/status` (auto-appends a note; from v2 only legal moves — `new → contacted|converted|closed`, `contacted → converted|closed`, `converted → closed`, `closed → contacted` — else 409) · `POST /admin/enquiries/:id/notes` · `GET /admin/enquiries.csv` (streamed, UTF-8 BOM, honours the filters) | enquiries                                  | owner                                 |
| v1          | `GET /cron/daily` (scheduled `30 19 * * *` = 01:00 IST) · `GET /cron/pdf-gc` (by hand)                                                                                                                                                                                                                                       | cron                                       | CRON_SECRET                           |
| v1          | `GET /docs` · `GET /openapi.json`                                                                                                                                                                                                                                                                                            | OpenAPI                                    | public                                |
| v2          | `POST /auth/otp/request` · `POST /auth/otp/verify`                                                                                                                                                                                                                                                                           | own email OTP                              | public, rate-limited                  |
| v2          | `POST /bookings/quote` · `POST /bookings` · `POST /bookings/:ref/confirm`                                                                                                                                                                                                                                                    | booking                                    | public (session optional)             |
| v2          | `GET /account/bookings` · `GET /account/bookings/:ref` · `GET /account/bookings/:ref/voucher.pdf` · `GET /bookings/:ref/voucher.pdf?exp=&sig=` (30-min signed link) · `POST /account/bookings/:ref/cancel` · `POST /account/bookings/:ref/review` · `GET /packages/:slug/reviews?page=` (public)                                                                                                                                              | account                                    | user                                  |
| v2          | `POST /webhooks/razorpay`                                                                                                                                                                                                                                                                                                    | webhook                                    | signature                             |
| v2          | `GET /admin/bookings[.csv]` · `GET /admin/bookings/:ref` · `POST /admin/bookings/:ref/mark-paid` · `POST /admin/bookings/:ref/release` · `POST /admin/bookings/:ref/refund-made` · `POST /admin/cancellations/:id/resolve` · `POST /admin/enquiries/:id/reply` · `POST /admin/enquiries/:id/messages/:messageId/resend` · `GET /admin/reviews?state=&page=` · `POST /admin/reviews/:id/publish` · `POST /admin/reviews/:id/hide` · `GET /admin/departures/:id/manifest` · `GET|POST /admin/coupons` · `GET|PUT|DELETE /admin/coupons/:id` · `POST /admin/coupons/:id/active` (B15)                                     | admin v2                                   | owner                                 |
| v2.5 (P15)  | `GET /cron/emails` (scheduled `30 3 * * *` = 09:00 IST, and the 15-min GitHub tick 09–21 IST; R53 automatic emails, each once via `email_sends`) · `GET /unsubscribe/:token` · `POST /unsubscribe/:token` (also the `List-Unsubscribe` one-click target) | automatic emails | CRON_SECRET / public (signed token) |
| v2.6 (V4)   | `GET /health/ready` (`SELECT 1`, `no-store`, 503 when the database does not answer; UptimeRobot hourly) | — (not in the contract) | public |
| v2 add-on D | `GET /pay/:token` · `POST /pay/:token/confirm` · `POST /bookings/:ref/cover-remaining` · `GET /cron/share-reminders`                                                                                                                                                                                                         | split pay                                  | public / user / cron                  |
| v3          | `POST /chat` (SSE)                                                                                                                                                                                                                                                                                                           | chat                                       | public, quotas                        |
| v3          | `POST /alerts` (alerts are sent by the admin departure save — no cron, no unsubscribe)                                                                                                                                                                                                                                                   | notify-me                                  | public / cron                         |
| v3          | `GET /admin/conversations` · `GET /admin/conversations/:id` · `POST /admin/ai/package-draft`                                                                                                                                                                                                                                 | admin v3                                   | owner                                 |
| v4          | `POST /mcp`                                                                                                                                                                                                                                                                                                                  | MCP server                                 | public, rate-limited (stretch: OAuth) |
| add-on C    | `GET /account/bookings/:ref/hub` · `PATCH /account/bookings/:ref/checklist/:itemId` · `PUT /admin/packages/:id/checklist` · `PATCH /admin/departures/:id` (whatsapp group)                                                                                                                                                   | trip hub                                   | user / owner                          |

### C1. Public reads — v1 (`api services/catalog`, `services/analytics`)

| Function                | Params                                                                                                                                                                      | Returns                                                                                                                                                                                                                                                                                                                                    |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `searchPackages`        | `{ destination?: string[]; maxBudget?: number; nightsMin?: number; nightsMax?: number; themes?: Theme[]; month?: 'YYYY-MM'; sort?: 'price-asc'\|'price-desc'\|'duration' }` | `{ items: PackageCard[]; total: number; facets: SearchFacets }` — `PackageCard = { slug, name, destination, nights, days, startingPricePaise, themes, coverUrl, highlights, badge }` — `SearchFacets = { destinations, themes, months: { value, label, count }[]; nights, budget: { min, max } }` (whole-catalog counts; budget in rupees) |
| `getPackage`            | `slug`                                                                                                                                                                      | full package with days, departures (+ `seatsLeft`, `badge`), images, faq, related[3]; `null` if draft/missing                                                                                                                                                                                                                              |
| `listDestinations`      | —                                                                                                                                                                           | `{ slug, name, coverUrl, packageCount, startingPricePaise }[]` (only with ≥1 live package)                                                                                                                                                                                                                                                 |
| `getDestination`        | `slug`                                                                                                                                                                      | destination + its live `PackageCard[]`                                                                                                                                                                                                                                                                                                     |
| `getHomeData`           | —                                                                                                                                                                           | featured destinations, featured packages, testimonials                                                                                                                                                                                                                                                                                     |
| `getDeparturesForMonth` | `packageSlug, 'YYYY-MM'`                                                                                                                                                    | departures with `seatsLeft` (used by the v3 tool too)                                                                                                                                                                                                                                                                                      |

### C2. Public writes — v1 (`POST /enquiries`)

| Action          | Input (pydantic `EnquiryCreate`)                                                                                                                                                    | Effects                                                             | Result                                                                                            |
| --------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `submitEnquiry` | `{ type: 'standard'\|'custom'\|'contact'; packageSlug?; name; phone; email; travelMonth?; adults; children; message?; preferredDates?; budget?; changes?; website: '' (honeypot) }` | rate-limit; dedupe; insert; PDF; two emails; Sentry on mail failure | `201 { ref, firstName, package, emailed }` → web navigates to `/enquiry/thanks?ref=…[&emailed=1]` |

### C3. Non-JSON routes — v1

| Where | Method + path                                                                                                                       | Behaviour                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ----- | ----------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| api   | `GET /packages/:slug/itinerary.pdf` (`maxDuration 30`)                                                                              | any query string → 308 to the bare URL (edge-cached a day); 404 if draft; `pdf:{ip}` limit; 302 (`no-store`) to the Blob PDF at `pdf/{slug}/{version}/…`, rendering and storing it on a miss. `version` is a 16-hex sha256 of everything the PDF draws (package detail, settings, renderer source), so any content edit or a departed date gives a new key. Site links, the email and the admin use the web path `/packages/{slug}/itinerary.pdf`, which forwards to this route |
| api   | `POST /views`                                                                                                                       | body `{ slug }`; UA bot filter; upsert `package_views`; 204                                                                                                                                                                                                                                                                                                                                                                                                                     |
| api   | `POST /admin/packages/:id/images`                                                                                                   | owner only; `multipart/form-data` (`file`, `position?`, `alt?`); `image/jpeg\|png\|webp` ≤ 4 MB; Pillow reads dimensions and resizes to ≤ 2000 px; PUT to Blob via REST; 201 with the `package_images` row                                                                                                                                                                                                                                                                      |
| api   | `POST /admin/destinations/cover`                                                                                                    | owner only; `multipart/form-data` (`file`); `image/jpeg\|png\|webp` ≤ 4 MB; Pillow reads dimensions and resizes to ≤ 2000 px; PUT to Blob via REST to `destinations/uploads/`; 201 with the Blob URL. Destination covers use the same validate-and-resize helper (`services/images.py`) through `POST /admin/destinations/cover`, which returns the Blob URL the form then stores in `coverUrl`.                                                                                |
| api   | `GET /cron/daily`                                                                                                                   | `Authorization: Bearer CRON_SECRET`; locks the packages, recomputes every `starting_price_paise` (pinning `updated_at`), revalidates the ones that moved, then runs the PDF GC                                                                                                                                                                                                                                                                                                  |
| api   | `GET /cron/pdf-gc`                                                                                                                  | same auth; deletes every `pdf/` object that is not a package's current version key                                                                                                                                                                                                                                                                                                                                                                                              |
| web   | `POST /revalidate`                                                                                                                  | `{ secret, tags[] }` from api → `revalidateTag`                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| web   | `GET /sitemap.xml`, `/robots.txt`                                                                                                   | built from `GET /api/packages` + `/api/destinations`                                                                                                                                                                                                                                                                                                                                                                                                                            |
| web   | `/packages/[slug]/opengraph-image`, `/destinations/[slug]/opengraph-image`                                                          | `next/og` from API data                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| web   | `POST /enquire`                                                                                                                     | no-JS proxy → `POST /api/enquiries` → redirect (private fields ride a short-lived httpOnly draft cookie on a failed submit, never the URL)                                                                                                                                                                                                                                                                                                                                      |
| web   | `POST /api/enquiries` · `POST /api/views` · `POST /api/auth/login` · `POST /api/auth/logout` · `GET /packages/[slug]/itinerary.pdf` | forwarding handlers (C0)                                                                                                                                                                                                                                                                                                                                                                                                                                                        |

### C4. Admin endpoints — v1 (`/admin/*`, owner)

| Action                                                          | Input                                                                                               | Notes                                                                                                                                                                                                                                            |
| --------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `createDestination` / `updateDestination` / `deleteDestination` | destination fields                                                                                  | delete blocked if packages exist                                                                                                                                                                                                                 |
| `createPackage` / `updatePackage`                               | all package fields incl. `days[]`, `departures[]`, `faq[]`, `hotels[]`; optional `expectedEditedAt` | one transaction, package row `FOR UPDATE`; `expectedEditedAt` ≠ stored `editedAt` → 409 `fieldErrors.expectedEditedAt` (stale tab); recompute `starting_price_paise`; revalidate                                                                 |
| `setPackageStatus`                                              | `{ id, status }`                                                                                    | live requires the four publish rules: ≥ 1 photo, full itinerary, ≥ 1 upcoming departure, every departure priced. They hold on live packages too: a save or photo delete that would break a rule that held before is a 400 ("unpublish it first") |
| `duplicatePackage`                                              | `{ id }`                                                                                            | copies everything as draft, slug `-copy`, name "(copy)"                                                                                                                                                                                          |
| `deletePackage`                                                 | `{ id }`                                                                                            | blocked if enquiries or bookings reference it                                                                                                                                                                                                    |
| `uploadImage` / `reorderImages` / `removeImage` / `setCover`    | image ops                                                                                           | upload is the multipart proxy (C3); `removeImage` keeps the publish rules                                                                                                                                                                        |
| `updateEnquiryStatus`                                           | `{ id, status }`                                                                                    |                                                                                                                                                                                                                                                  |
| `addEnquiryNote`                                                | `{ id, body }`                                                                                      |                                                                                                                                                                                                                                                  |
| `exportEnquiriesCsv`                                            | current filter params                                                                               | returns a Blob URL (short-lived) or streams CSV                                                                                                                                                                                                  |
| `getDashboard` (read)                                           | —                                                                                                   | enquiries this week vs last, by status, top packages by enquiries/views (30 d), live packages' departures next 30 d with `seatsLeft`                                                                                                             |

### C5. v2 — Booking

**Customer actions**

| Action                  | Input                                                                   | Effects                                                                                                                                                             |
| ----------------------- | ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `quoteBooking` (read)   | `{ departureId, travellers: { occupancy, age? }[], originCity? }`       | breakdown from server prices + deal; no side effects                                                                                                                |
| `createBookingOrder`    | quote input + contact `{ name, phone, email }` + `split?: boolean`      | rate-limited per IP; tx: lock departure → bookable check → release the same email/phone's active hold → check `seats_left` → insert pending booking + travellers (hold 10 min / 48 h) → Razorpay order (httpx) → `{ bookingRef, orderId, amountPaise, keyId }` |
| `confirmPayment`        | `{ bookingRef, razorpayOrderId, razorpayPaymentId, razorpaySignature }` | verify HMAC → payment captured → booking confirmed (guarded; hold lapsed → re-check seats under lock, else `seats_gone` + refund needed) → voucher email              |
| `requestCancellation`   | `{ bookingRef, reason }`                                                | insert cancellation `requested`                                                                                                                                     |
| `submitReview`          | `{ bookingRef, rating, text }`                                          | only if booking `completed`, once; pending until the owner publishes it (B13)                                                                                       |
| `listMyBookings` (read) | —                                                                       | bookings for `require_user`                                                                                                                                         |

**Route handlers**

| Method + path                              | Behaviour                                                                                                                                                                                   |
| ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| api `POST /webhooks/razorpay`              | raw body; verify `X-Razorpay-Signature`; `payment.captured` → same guarded confirm; `payment.failed` → payment failed (booking stays pending until hold expiry); always 200 after recording |
| `GET /account/bookings/[ref]/voucher.pdf`  | owner-of-booking or admin; `render_voucher` via `services/pdf` (fpdf2), rendered on demand, never stored                                                                                     |
| `GET /pay/[token]` (add-on D)              | share pay page; creates the share's Razorpay order on demand                                                                                                                                |
| `GET /api/cron/share-reminders` (add-on D) | daily; email unpaid shares older than 24 h                                                                                                                                                  |

**Admin actions**: `listBookings` (read, filters), `markPaidOffline { bookingRef, amountPaise, note }` (re-checks seats under the departure lock; inserts `offline` payment and confirms, or refuses with the shortfall), `releaseHold { bookingRef }` (`owner_released`), `resolveCancellation { id, status, refundNote }`, `updateBookingStatus`, `replyToEnquiry { id, subject, body, attachPdf }` (Resend + `enquiry_messages`), `publishReview { id }` / `hideReview { id }` (B13), `exportBookingsCsv`, deals fields inside `updatePackage`.

**Booking state guards** (single `UPDATE … WHERE status = $expected`):
`pending → confirmed` (payment captured, Σ paid ≥ total) · `pending → partially_paid` (split, some paid) · `partially_paid → confirmed` · `pending|partially_paid → cancelled` (`hold_expired` via the daily cron > 1 h after lapse, `payment_failed`, `seats_gone`, `owner_released`) · `confirmed → cancelled` (`cancellation_approved`) · `confirmed → completed` (departure date < IST today, `/cron/daily`).

### C6. v3 — Concierge

**api `POST /chat`** (SSE, called by the browser on the api domain) — body: `ChatRequest { message, conversationId? }`. Steps: limits (`chat:{ip}` ≤ 20 / IST day, `chat_budget` ≤ `CHAT_DAILY_LIMIT` / day and `CHAT_MONTHLY_LIMIT` / month, ≤ 30 messages per conversation, ≤ 500 chars per user message) → load/create conversation → the own tool loop in `services/ai/gemini.py` (`google-genai`, ≤ 5 model calls) with the tools below → persist user + assistant parts → post-turn guardrail (slugs/prices ⊆ tool results, else replace + force search) → stream named events `text-delta` · `tool-call` · `tool-result` · `done` · `error`. Over quota → `429 { reason }`; the UI shows the enquiry form.

**Tools (typed Python functions in `services/ai/tools.py`, pydantic-validated arguments)**

| Tool                | Input                                                                                             | Calls                                                                            | Output                                                                                      |
| ------------------- | ------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `searchPackages`    | `{ destination?: string; maxBudget?: number; nights?: number; theme?: Theme; month?: 'YYYY-MM' }` | `catalog.searchPackages`                                                         | ≤ 5 `PackageCard`                                                                           |
| `checkAvailability` | `{ packageSlug: string; month?: 'YYYY-MM' }`                                                      | `catalog.getDeparturesForMonth`                                                  | `{ date, seatsLeft, priceDoublePaise, badge }[]`                                            |
| `startBooking`      | `{ departureId: string; adults: number; children: number }`                                       | `booking.quoteBooking`                                                           | `{ url, totalPaise }` — the package page with the Book-now sheet open and pre-filled          |
| `createEnquiry`     | `{ packageSlug?; summary }` (name/phone typed in the panel form)                                  | `enquiry.submit` with `type: 'chat-handoff'`, transcript attached as the message | `{ ref }`                                                                                   |

**Other**

| Endpoint / action                                                          | Behaviour                                                                                                                                                                                    |
| -------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `subscribeDepartureAlert { email, packageSlug? \| destinationSlug? }` (`POST /alerts`) | insert (an open alert for the same target is reused); no email until dates are added |
| admin departure save (calendar add, new rows in the editor, a package with upcoming dates going live) | open alerts for the package or its destination → one email each → `sent_at` set; best effort — a failed send reopens its alert. While `PUBLIC_DEMO_OWNER` is on the email goes to the owner as `[Test → …]` (owner-triggered, V2 SA-1) |
| `chatBooking { conversationId, departureId, adults = 2, children = 0 }` (`POST /chat/booking`, as built C3) | a departure list's "Book": the same quote check and URL as `startBooking`, outcome `booking_started`, no model call; same-origin through the `/api` rewrite |
| `submitEnquiry` with `type: 'chat-handoff'` (as built C3) | `conversationId` optional ("Talk to a person" before any message); links `enquiries.conversation_id`, outcome `enquiry_created`; the owner's enquiry detail gains `transcript` (visitor / concierge / one line per lookup) |
| `listConversations` / `getConversation` (admin reads)                      | outcome, counts, transcript with tool calls                                                                                                                                                  |
| `generatePackageDraft { brief, destinationSlug }` (admin action, add-on A) | pydantic-ai agent with `output_type=PackageDraft` and the destination's live packages as style examples → returns draft JSON for the form; logs to `ai_generations`; never writes `packages` |

### C8. v4 — MCP server

*Re-validated 2026-11-19; see 04-technical-design-v2-v3 section v4.*

**api `/mcp`**: Streamable HTTP via the official MCP Python SDK **v2** (`MCPServer`), mounted in the FastAPI app, stateless, JSON responses. Production URL `https://tripsmith-api.virajdomadia.com/mcp` (**confirmed 2026-11-19**, 04 section v4.8) passes. `GET /mcp` from a browser returns a short hint to `/developers`.

| MCP surface | Name | Maps to |
|---|---|---|
| tool | `searchPackages` | `run_tool("searchPackages")` (C6), unchanged |
| tool | `checkAvailability` | `run_tool("checkAvailability")`, unchanged |
| tool | `startBooking` | `run_tool("startBooking")` with `url` made absolute (`WEB_URL` + path). A handoff link: no hold, no payment |
| tool | `startEnquiry` | runs `createEnquiry`, returns a link to the site's enquiry form (`/packages/{slug}/enquire` or `/contact#enquire`, with `travelMonth`, `adults`, `children`) and the redacted `summary`. A handoff link: **creates no enquiry** |
| tool (4.1b) | `previewEnquiry` | `services/assistant_enquiry.preview_enquiry`: the `POST /enquiries` body without `website`, `conversationId` and the `chat-handoff` type; validated as the site does (same field errors). Returns a plain summary (phone and email masked), `confirmCode` and `expiresInSeconds: 300`. Stores the args in Upstash under `mcp-enq:<sha256(code)>` for 300 s; **sends nothing** |
| tool (4.1b) | `confirmEnquiry` | `{confirmCode, summary}` → `services/assistant_enquiry.confirm_enquiry`: takes the stored args once (GET+DEL), refuses unless `summary` is the stored one exactly, counts the send limits, then `submit_enquiry()` with `user_agent = "mcp:<client>"`. Returns `ref`, the summary and what happens next. **The public MCP's one write** |
| tool (stretch, auth) | `myBookings`, `getVoucher` | v2 `listMyBookings`, voucher URL (signed, 10 min) |
| prompt | `plan-a-trip` | args destination?, month?, budget?, party? (strings, each ≤ 120 chars after redaction; unknown args refused). One user message. Counts against the limit; logged as `prompts/get` |
| resource (optional) | `tripsmith://packages`, `.../packages/{slug}`, `.../destinations/{slug}` | needs the new `catalog/markdown.py` renderer; live packages only |

Never exposed: payment, seat holds, catalogue writes, and lead creation other than an enquiry the customer confirms (4.1b). The public MCP creates nothing except an enquiry the customer confirms in their assistant.

Every served call is logged to `mcp_requests` (a refused one is not). Rate limit: `mcp:{ip}` at most 60 / hour on the server-derived IP, failing closed if Redis is down. Errors: MCP tool error content with a short message; pydantic issues summarised, never raw.

**web pre-fill params** (the existing `PUBLIC_FIELDS` of `/packages/{slug}/enquire` and `/contact`): `travelMonth` (YYYY-MM), `adults`, `children` (plus `type`, `budget`). Anything a person types (`name`, `phone`, `email`, `message`, …) is never read from a URL.

### C7. Add-on endpoints

| Add-on                               | Endpoints                                                                                                                                                                                                                                                                                                                       |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| B best-time strip                    | none — reads `destinations.climate`                                                                                                                                                                                                                                                                                             |
| C trip hub                           | `getTripHub { bookingRef }` (read: booking, checklist, packing list — generated by a pydantic-ai structured-output call on first request per destination-month, weather from Open-Meteo when ≤ 16 days out), `toggleChecklistItem`, admin `setDefaultChecklist { packageId, items[] }`, `setWhatsAppGroup { departureId, url }` |
| D split payment                      | `createBookingOrder(split: true)` creates shares; `GET /pay/[token]`; `payShare` (client callback verify); `coverRemaining { bookingRef }`; cron above                                                                                                                                                                          |
| E storyboard                         | none — reads `itinerary_days.location`                                                                                                                                                                                                                                                                                          |
| Departure-city pricing               | `departure_prices` CRUD inside `updatePackage`; `quoteBooking(originCity)`                                                                                                                                                                                                                                                      |
| Blog                                 | file-based MDX, no API                                                                                                                                                                                                                                                                                                          |
| Compare / wishlist / recently viewed | client-only                                                                                                                                                                                                                                                                                                                     |

---

## Part D — Validation schemas (pydantic v2 models in `api/app/schemas/`; `web/` uses them through the generated `api-types.ts`)

- `EnquiryCreate`, `PackageInput` (with `ItineraryDayInput[]`, `DepartureInput[]`, `FaqItem[]`, `HotelInput[]`), `DestinationInput`, `ImageInput` (multipart fields), `LoginRequest`, plus the response models `PackageCard`, `PackageDetail`, `DestinationSummary`, `Meta`, `SessionInfo` — v1.
- `QuoteRequest`, `BookingContact`, `PaymentCallback`, `CancellationRequest`, `ReviewInput`, `OtpRequest`, `OtpVerify` — v2.
- `ChatRequest`, tool argument models, `PackageDraft`, `AlertSubscribe` — v3.
- Field names in the JSON contract are camelCase (`alias_generator=to_camel`, `populate_by_name=True`) so the generated TS reads naturally; the Python attributes are snake_case.
- **The only client-side copy** is `web/src/lib/enquiry-schema.ts`, a zod mirror of `EnquiryCreate` for inline validation of the enquiry form (accepted duplication, see 04 §3); every other form relies on the api's `fieldErrors`.
  Rules that matter: Indian mobile `^[6-9]\d{9}$`; slugs `^[a-z0-9-]+$`; `days === nights + 1`; departure `date >= today` on create; prices `int >= 0`; `adults >= 1`, `children >= 0`, `adults + children <= 12` per booking; bookable departure = package live, double/triple/child > 0, date ≥ IST today + 2, enough seats; deal price `0 < deal < starting price`; themes ≤ 3 per package.

## Part E — Data lifecycle & privacy

- Enquiries and bookings are retained indefinitely (demo). `ip_hash` is blake2b keyed with `sha256(SESSION_SECRET)`; user agents are truncated to 200 chars.
- The AI provider receives: the conversation text and tool results (package data). It never receives enquiry names/phones — `createEnquiry`'s inputs are collected by a form the tool triggers in the UI, not typed into the chat.
- Blob objects are public-read (images, PDFs are marketing material); vouchers (v2) are never stored — rendered on demand behind the authenticated route or a 30-minute signed link.
