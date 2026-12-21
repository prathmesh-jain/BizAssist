# BizAssist

BizAssist is an AI assistant for small businesses. It first learns how a business works: it asks a few
questions, researches what's public, and lets the owner confirm the result. After that it helps with
everyday work: answering from the business's own documents, reading and updating Google Sheets,
handling Google Calendar and Meet, and keeping a whole team on the same page.

It's a FastAPI + LangGraph backend on PostgreSQL and Qdrant, with a React 19 + Vite frontend.

## Contents

- [What it does](#what-it-does)
- [Architecture](#architecture)
- [Agent graph](#agent-graph)
- [Tools](#tools)
- [Business onboarding and research](#business-onboarding-and-research)
- [Documents](#documents)
- [Long-term memory](#long-term-memory)
- [WhatsApp and Telegram bots](#whatsapp-and-telegram-bots)
- [Organizations, roles, and invitations](#organizations-roles-and-invitations)
- [Storage](#storage)
- [Guardrails](#guardrails)
- [Frontend](#frontend)
- [Local setup](#local-setup)
- [Tests](#tests)

## What it does

- **Business profile.** An onboarding flow collects the basics. A research workflow then searches the web,
  reads the business's website, and drafts a profile with competitors, industry trends, and improvement
  opportunities. Every researched field is labelled *verified*, *estimated*, or *not found*, with its sources.
  Nothing is used until an admin reviews and confirms it.
- **Chat grounded in your data.** Answers come from the conversation, files attached in chat (PDF, TXT, images
  via OCR), and the organization's indexed documents, with sources shown under the reply.
- **Google Sheets.** The assistant reads, appends, updates, and reorganizes spreadsheets through tool calls.
- **Google Calendar and Meet.** Each user connects their own calendar. The assistant can check the schedule,
  find free time, and create, move, or cancel events with Meet links. Every change requires an explicit
  Accept/Decline approval in the chat.
- **Long-term memory.** BizAssist remembers business facts, contacts, decisions, personal preferences, and recent
  activity across conversations, and shows what it learned with an Undo. Everything is visible and editable on
  the Memory page.
- **WhatsApp and Telegram bots.** Connect a WhatsApp number or a Telegram bot either for customers (answers
  about the business, books meetings in free slots, saves enquiries to a sheet, hands over to a person) or for
  the team (the full assistant from their phone, limited to the tools an admin allows). Every message is kept
  with a step-by-step trace of what the bot did.
- **Teams.** Organizations have owners, admins, members, and viewers; invitation links; suspension and removal;
  and switching between several organizations.
- **Streaming UX.** Tokens, tool activity, planner status, and approval prompts stream to the browser over SSE.

## Architecture

```text
frontend/  React 19 · Vite · TypeScript · Tailwind CSS v4 · Zustand · Firebase Web SDK
   │  REST + SSE (Firebase ID token, X-Organization-Id header)
backend/   FastAPI · LangGraph · LangChain · OpenAI
   ├─ PostgreSQL   app data (SQLAlchemy async + Alembic) and LangGraph checkpoints
   ├─ Qdrant       document vectors and the tool catalog
   ├─ Firebase     identity (ID token verification via firebase-admin)
   ├─ Google APIs  Sheets, Calendar/Meet (per-user OAuth, encrypted tokens)
   └─ Playwright   headless Chromium for research search and website crawling
```

Users bring their own OpenAI API key (saved encrypted per user in Settings). Chat stays disabled until a key is added.

## Agent graph

```mermaid
flowchart TD
    S[Summarize] --> G[Guardrail]
    G -->|unsafe| U[Unsafe]
    G -->|safe| C[Chat Agent]

    C -->|direct answer| E([End])
    C -->|tool call| T[Tools]
    C -->|delegate_to_planner| P[Planner]

    P -->|tool call| T
    P -->|plan ready| X[Executor]

    X -->|tool call| T
    X -->|execution complete| C

    T -->|active_agent=chat| C
    T -->|active_agent=planner| P
    T -->|active_agent=executor| X
```

- **summarize**: folds older checkpoint messages into a rolling summary so state stays small.
- **guardrail**: stops out-of-scope requests before the main agent runs (see [Guardrails](#guardrails)).
- **chat**: the entry point. It handles conversation, chat attachments, and single-step retrieval, and
  delegates broader or external work to the planner. The confirmed business profile is injected as context.
- **planner**: writes a compact, structured plan for multi-step tasks. Loops are capped
  (`PLANNER_MAX_ITERATIONS`) and adjacent duplicate steps are dropped.
- **executor**: runs the plan using only the brief, the steps, and its own tool scratchpad. It doesn't reread the chat.
- **tools**: one shared tool node for all three agents.

Approvals and clarifications use LangGraph `interrupt()`. The run pauses, the frontend renders an approval
card, and `/chat/{id}/interrupt-resolve` resumes it from the Postgres checkpoint.

## Tools

Not every tool is bound to every model call. The tool catalog is indexed in Qdrant
(`QDRANT_TOOL_CATALOG_COLLECTION`, default `tool_catalog`), and the planner and executor load only the tools
that match the task, so prompts stay small as the catalog grows. The executor can look up more tools at
runtime with `search_available_tools`. Lexical search is the fallback if Qdrant is unavailable.

The chat agent always has a small direct set: `request_clarification`, `list_documents`,
`chat_read_attachment_text`, `rag_retrieve`, and `delegate_to_planner`.

Other registered tools:

- `app/tools/google_sheets_tools.py`: list tabs, read ranges, headers and metadata, append, update, clear,
  batch update, create, rename, or delete tabs, resize, and insert rows or columns.
- `app/tools/google_calendar_tools.py`: list events, find free time, and create, update, or cancel events
  with Meet links. All writes go through `request_approval`.
- `app/tools/chat_attachments_tools.py`: read text extracted from files attached in chat.

After changing tool registrations, re-sync the catalog:

```bash
cd backend
python scripts/reindex_tool_catalog.py
```

The script inserts new tools, updates changed ones (by metadata hash), and removes stale ones.

## Business onboarding and research

`app/research/` runs the research workflow behind `POST /api/business-profile/research`:

1. Search the web with the configured provider (`RESEARCH_SEARCH_PROVIDER`):
   - `browser` (default): headless Chromium across the engines in `RESEARCH_SEARCH_ENGINES`
   - `openai`: web search on the user's own OpenAI key
   - `google_api`: Programmable Search; needs `GOOGLE_SEARCH_API_KEY` and `GOOGLE_SEARCH_ENGINE_ID`
2. Crawl up to `RESEARCH_MAX_WEBSITE_PAGES` pages of the business's website (`RESEARCH_CRAWLER=browser|http`).
3. Draft the profile, public facts, competitors, industry trends, and opportunities. Each item carries a basis
   and its sources.

Runs are stored in Postgres and polled by the frontend. They execute inside the API process; if the API restarts
mid-run, the run is marked as failed and can be started again.

## Documents

There are two document paths.

**Chat attachments** (PDF, TXT, JPEG/PNG/GIF/WEBP, up to 10 MB) are text-extracted. Images go through a
multimodal OCR call. The text is stored per chat under `backend/tmp/chats/{chat_id}` and swept after
`CHAT_TMP_TTL_SECONDS` (default 24h).

**Organization documents** (PDF, DOCX, TXT) uploaded on the Documents page are extracted, chunked
(`CHUNK_SIZE=1200`), embedded with `EMBEDDING_MODEL` (default `text-embedding-3-small`), and stored in
Qdrant (collection `<QDRANT_DOCUMENTS_COLLECTION>_hybrid`, default `business_docs_hybrid`). Retrieval is
filtered by organization, so every member shares the same knowledge base. Document records live in Postgres.

- Extraction keeps tables usable (`app/services/document_chunking.py`): PDF pages are read in layout mode
  with columns as `a | b | c`, and Word paragraphs and tables are read in document order.
- Every chunk starts with `[file — section]`, and a table that continues into the next chunk repeats its
  header row, so numbers keep their year and column.
- Search is hybrid (`app/services/document_index.py`): embeddings for meaning plus BM25 for exact tokens
  such as invoice or GST numbers, combined with Qdrant's score fusion (DBSF).
- Answers from documents are cited (`app/services/citations.py`). Every passage `rag_retrieve` returns has a
  tag such as `[#a3f91c]`, which the model puts after each fact it takes from it. Each passage also stores its
  file, PDF page(s) and section. After the answer has streamed, a check runs without another model call:
  every tag must be a passage retrieved in this turn, the answer must cite at least one, and every figure must
  appear in a cited passage, directly, in other units (lakh/crore, thousands, millions), or as a calculation
  the answer shows with cited inputs ("22.1 (512.3 − 490.2)"). The result is saved with the message
  (`messages.sources`). The UI numbers the citations, lists the sources with page numbers (click to read the
  quoted passage), and flags an answer that fails the check. A document question answered without searching
  is flagged too; when the documents don't have the answer, the reply says so instead of guessing.
- Documents indexed before hybrid search (the old dense-only `QDRANT_DOCUMENTS_COLLECTION`) are copied into
  the hybrid collection at startup, keeping their vectors, and the old collection is then removed. They keep
  their old chunking and have no page numbers; re-upload them to get the table handling and page citations.

## Long-term memory

Chat history only lasts within one conversation. Long-term memory carries knowledge across conversations.
Postgres (table `memories`) is the source of truth for content, versions, and permissions; Qdrant (collection
`QDRANT_MEMORY_COLLECTION`, default `memories`) indexes it for hybrid search. The logic lives in
`app/services/memory_service.py`, `memory_index.py`, and `bm25.py`.

| Kind | Example | Scope |
|---|---|---|
| fact | "We pay suppliers net-30; late fee 2% after 7 days" | shared with the organization |
| contact | "Sharma Packaging is the main box supplier; ask for Meera" | shared |
| decision | "Switching freight to Northline from December" | shared |
| preference | "Show amounts in lakhs and keep answers short" | personal (only that user) |
| activity | "Scheduled “Sharma catch-up” for Thu 26 Nov, 15:00 with a Meet link" | personal for calendar, shared otherwise |

**How memories are saved**
- *On request:* the chat agent's `remember` and `forget_memory` tools ("remember that…", "forget…").
- *Automatically:* after each reply, a background task asks the user's fast model which lasting facts the
  **user** stated, compares them with similar saved memories, and adds, updates, or deletes. It skips trivial
  messages and turns where the agent already saved something, never learns from the assistant's own words, and
  never blocks or breaks the reply. Results that finish within a few seconds appear under the reply as
  "Memory updated" with Undo.
- *Activity:* successful write actions (calendar create/update/cancel, Sheets writes, document uploads, profile
  confirmation) are logged as they happen, without a model.

A new memory on the same topic, or an edit on the Memory page, creates a new version and marks the old one
`superseded` (removed from the search index, kept in Postgres), so Undo restores it. Exact duplicates aren't saved
twice, and anything that looks like a password, API key, or card number is refused.

**How memories are found: hybrid search in Qdrant.** Every memory point carries two vectors:
- `bm25`: a sparse keyword vector computed in-process (`bm25.py`: identifiers like `INV-2024-118` or a GSTIN are
  kept whole and also split into parts; English words are stemmed; Qdrant applies IDF). Always present, no key
  needed.
- `dense`: an embedding from `EMBEDDING_MODEL` (default `text-embedding-3-small`) made with the user's own OpenAI
  key. Everyone uses the same model, so vectors from different people's keys are comparable. Memories saved
  without a key have no dense vector until someone in the organization with a key saves a memory, which
  backfills them.

A search with an OpenAI key runs both in one Qdrant query (a dense prefetch with a minimum cosine score of 0.3,
plus a BM25 prefetch) merged with Reciprocal Rank Fusion, so a memory found only by an exact word still comes
back. Without a key it's BM25 only, and the Memory page says so. Every search is filtered to the organization's
shared memories plus the user's own personal ones.

In chat, the search also uses the last three exchanges, so follow-ups like "what's her number?" find the right
contact. Each search runs the current message alone and the message plus recent turns (BM25, and dense with a
key) and fuses all lists, so a self-contained question isn't pulled off course by earlier topics. Automatic
saving gets the same recent turns to resolve references, but only records what the latest exchange states.

If Qdrant is unreachable, search returns nothing and chat
carries on; `python scripts/reindex_memories.py` rebuilds the index from Postgres.

**How memories are used.** Every turn, `build_memory_context` adds a `[Memory]` block to the chat, planner, and
executor prompts: the memories most relevant to the message (hybrid search) first, then pinned and recently
updated ones, then the last two weeks of activity, within a fixed size budget. The `recall_memory` tool searches
further back, including activity.

**Privacy and permissions.** Every query is filtered to the current organization. Personal memories are only
visible to and used for their owner. Members and above can save shared memories; viewers' facts are saved as
personal. Admins can edit or delete any shared memory (`memory.write_shared` and `memory.manage_shared` in
`app/authz.py`). Leaving or being removed from an organization deletes your personal memories there. Each user
can turn memory off on the Memory page, which stops both using and saving memories.

API: `GET/POST /api/memory`, `PATCH/DELETE /api/memory/{id}`, `POST /api/memory/{id}/undo`,
`GET/PATCH /api/memory/settings`.

## WhatsApp and Telegram bots

The **Bots** page connects messaging bots with a guided setup. Each bot serves one audience, so what it can do
stays clear and gated:

| | Customer bot | Team bot |
|---|---|---|
| Who can use it | Anyone who messages it | Members who linked their account with a one-time code (`link 482913`, or a deep link) |
| What it can do | Fixed capabilities the admin switches on: answer from the public business profile, an "information for customers" text and up to three chosen documents; offer and book free times on the connecting admin's calendar inside booking hours; save enquiries as rows in a sheet; hand the chat to a person | The regular assistant as that member, with their role, limited to the tool groups the admin enables (documents, memory, calendar read/write, sheets read/write). Calendar changes ask for approval with buttons |
| Off-topic messages | A business-only check runs first; anything else gets a fixed reply and the main model never runs | The guardrail always runs, whatever `USE_GUARDRAIL` says |
| AI key | The connecting admin's | The member's own |

Customer bots never see internal profile fields (goals, challenges, tools in use), memories, or other documents.
Their tools are separate from the assistant's (`app/agents/customer_agent.py`); bookings are only accepted for a
time the free-slot search offered, and each customer can hold a limited number of upcoming bookings. Team bots
pass a tool allowlist into the agent state (`app/agents/tool_policy.py`) that every tool builder filters through,
so tools that aren't enabled are never offered to the model and can't run.

**Setup.**
- *Telegram:* create a bot with @BotFather and paste the token. BizAssist checks it and registers its webhook
  with a secret header.
- *WhatsApp (Cloud API):* the business uses its own Meta app and pastes a permanent system-user token, the phone
  number ID, the WhatsApp Business Account ID, and the app secret. BizAssist checks them with the Graph API and
  subscribes the app to the account; the setup screen then shows the callback URL and verify token to paste into
  the app's webhook settings. Every webhook is checked against the app's `X-Hub-Signature-256`.

Both need `PUBLIC_API_URL`, the public https address of the API.

**Message flow.** Webhooks (`app/routers/webhooks.py`) verify the request, store each message once (platform
retries are ignored), queue a job and answer at once. A small Postgres-backed job queue (`app/services/jobs.py`,
`FOR UPDATE SKIP LOCKED`, retries with backoff) runs the bot in the API process; jobs for the same conversation
run one at a time and in order. `app/services/bot_service.py` applies the checks (paused bot, chat handed to a
person, per-person rate limit, daily reply cap), runs the customer or team flow, sends the reply, and records
WhatsApp's sent/delivered/read/failed statuses as they arrive.

**Inbox and troubleshooting.** Each bot has a conversation list with the customer's message next to the bot's
reply and a "What happened" trace (business-only check, tools used, timings). Failures show a plain explanation
and fix (for example WhatsApp's 24-hour reply window, or a test number's recipient list). A health tab checks
the token, webhook registration, app subscription, and recent errors, and a test box runs a message through the
bot without sending anything. Staff can take over a customer chat and reply from the inbox; WhatsApp allows this
within 24 hours of the customer's last message. Messages are kept for `BOT_MESSAGE_RETENTION_DAYS` (default 90).

Permissions: `bots.view` (member) for conversations, `bots.manage` (admin) to connect and configure bots. Any
member can link their own account to a team bot.

## Organizations, roles, and invitations

Every user belongs to one or more organizations. The frontend sends the active one as `X-Organization-Id`.
Permissions are defined in `app/authz.py`:

| Role | Can |
|---|---|
| viewer | chat, read documents, read the business profile, see members |
| member | everything a viewer can, plus upload documents and update spreadsheets |
| admin | everything a member can, plus manage members, invitations, integrations, the organization, and the business profile |
| owner | full control, including other owners |

Invitations are one-time links bound to an email address and valid for `INVITATION_TTL_DAYS` (default 7).
The token travels in the URL fragment so it isn't logged by servers, and accepting requires a verified email.
After creating an invitation, the admin copies the link and shares it with the invitee.

Chats and Google connections (Sheets and Calendar) belong to each person. Documents and the business profile
are shared across the organization.

## Storage

**PostgreSQL** (SQLAlchemy async, migrations in `backend/alembic/versions/`) stores users and identities,
organizations, memberships, and invitations; chats and visible message history; long-term memories and their
versions; document records; per-user
AI settings with the encrypted OpenAI key; OAuth connections and states with encrypted Google tokens; and
business profiles and research runs. LangGraph checkpoints are in the same database via `AsyncPostgresSaver`.

Bots, linked accounts, bot conversations and messages (with traces), and the job queue are in PostgreSQL too;
bot credentials are encrypted.

**Qdrant** stores document vectors, the tool catalog, and the long-term memory index (dense and BM25 vectors).

## Guardrails

The `guardrail` node classifies each request with the small model and stops out-of-scope ones (writing code,
database queries, unrelated topics).

The check is enabled server-wide with `USE_GUARDRAIL` (default `false`). Team bots always run it; customer bots
have their own business-only check (see [WhatsApp and Telegram bots](#whatsapp-and-telegram-bots)).

## Frontend

React 19 + Vite + TypeScript, Tailwind CSS v4, Zustand, and React Router. Routes:

| Path | Screen |
|---|---|
| `/` | Landing page |
| `/login`, `/signup` | Firebase email/password and Google sign-in |
| `/invite#token=…` | Accept an organization invitation |
| `/app/chat/:chatId?` | Assistant |
| `/app/onboarding`, `/app/business` | Business onboarding, research review, and the confirmed profile |
| `/app/documents` | Organization documents |
| `/app/memory` | Long-term memory: business, personal, and activity |
| `/app/team` | Members and invitations |
| `/app/settings` | Google Calendar and Sheets, OpenAI key and models, guardrail |
| `/oauth-callback` | Google OAuth popup landing |

### Design system

Light and airy with a fresh green: cool off-white backgrounds with a faint mint and blue wash, white cards with
soft, wide shadows, a green primary (`#25A060`), and small pastel icon chips for variety. Motion is limited to
micro-interactions.

- **Tokens** live in `src/index.css` as HSL CSS variables (`--primary`, `--highlight` for the mint wash,
  `--success`, `--warning`, `--wash-1/2`, and the `--tint-*` pastel pairs) with light and `.dark` sets, exposed to
  Tailwind via `@theme`. Use tokens, not raw palette colors.
- **Type**: Plus Jakarta Sans for the UI and Geist Mono for small `.eyebrow` labels.
- **Surfaces**: `.app-wash` (page background), `.shadow-soft` and `.shadow-lifted` for cards and popovers, and
  `.chip-green|blue|violet|amber|teal|rose` for icon chips and avatars. Keep green for primary actions and
  selection; use the pastel chips only for small icons.
- **Micro-interactions**: buttons scale slightly on press (global), the primary button (`.btn-glow`, a solid green
  despite the name) lifts 1px on hover, cards darken their border with a faint cursor light (`.spotlight` /
  `SpotlightCard`), inputs get a green focus ring (`.beam-border.beam-on-focus`), and icons nudge on hover.
- **Entrance motion**: `.rise-in`, `Reveal`, `RotatingWords`, `Marquee`, `ScrollTilt`, and `useTypewriter`
  in `src/components/fx/`. Everything respects `prefers-reduced-motion`.
- **Dark mode** is class-based (`@custom-variant dark`). The first visit follows the OS and the toggle is
  remembered; an inline script in `index.html` sets it before first paint.
- **Shared pieces** in `src/components/ui/`: `Logo`/`LogoMark`, `PageHeader`, `StatusChip`, `GoogleIcon`.
- **Markdown** in assistant replies is styled by the `.md` class.

### SEO and social sharing

The production site is **https://bizassist.prathmeshjain.in**. That URL is hard-coded in `frontend/index.html`,
`frontend/src/lib/seo.ts`, `frontend/scripts/prerender.mjs`, and `public/robots.txt`, `sitemap.xml`, and the
legal pages, so update all of them if the domain changes.

- **Prerendered landing page**: `npm run build` also runs an SSR build (`vite.prerender.config.ts`, with a
  signed-out auth stub so no Firebase runs at build time) and `scripts/prerender.mjs`, which writes the landing
  page's real HTML into `dist/index.html`. Crawlers and link previews see the full content without JavaScript;
  in the browser React mounts over it as usual.
- **Per-route shells**: the same script writes `dist/login.html` and `dist/signup.html` with their own titles,
  descriptions, and canonical URLs, plus `dist/app.html` (`noindex`) for the app. `frontend/vercel.json` rewrites
  `/login`, `/signup`, and all other paths to these files, and adds `X-Robots-Tag: noindex` on `/app`, `/invite`,
  and `/oauth-callback`. At runtime, `usePageMeta()` (`src/lib/seo.ts`) keeps the title, description, canonical
  URL, and robots tag in sync on client-side navigation.
- **Structured data**: Organization, WebSite, and SoftwareApplication JSON-LD in `index.html`, plus FAQPage
  generated from `src/content/faq.ts`, which also drives the landing page's FAQ section. Keep those answers factual.
- **Social cards**: Open Graph and Twitter `summary_large_image` tags pointing at `public/og-image.png` (1200×630).
- **Icons**: `favicon.ico` (16/32/48), `favicon.svg`, `apple-touch-icon.png`, `icon-192/512.png`, a maskable icon,
  and `site.webmanifest`.
- **Crawling**: `public/robots.txt` (blocks `/app`, `/invite`, and `/oauth-callback`) and `public/sitemap.xml`.
  Bump `lastmod` when public pages change.
- **Accessibility**: the light-theme green (`#1E804F`) and muted text meet WCAG AA contrast. Lighthouse on the
  built site scores 100 for SEO and accessibility.

After deploying, submit the sitemap in Google Search Console (the site-verification meta tag is already in
`index.html`) and Bing Webmaster Tools, and check the card with the LinkedIn Post Inspector or opengraph.xyz.

## Local setup

### Prerequisites

- Python 3.10+
- Node.js 18+
- PostgreSQL 14+ (local or Docker)
- A Qdrant instance (Qdrant Cloud or `docker run -p 6333:6333 qdrant/qdrant`)
- A Firebase project (or the Firebase Auth emulator for local testing)
- A Google Cloud OAuth client with the Sheets and Calendar APIs enabled
- An OpenAI API key (each user adds their own in the app)

### Backend

```bash
cd backend
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium     # needed for the default research search provider
cp .env.example .env            # Windows: copy .env.example .env
```

Fill in `backend/.env`. `backend/app/config.py` is the source of truth for settings and defaults. The ones
you must set:

| Setting | Notes |
|---|---|
| `DATABASE_URL` | e.g. `postgresql+asyncpg://bizassist:bizassist@localhost:5432/bizassist`. **Required:** without it the app falls back to a placeholder URL and won't start. |
| `USER_SECRETS_ENCRYPTION_KEY` | Fernet key for stored OpenAI keys |
| `GOOGLE_OAUTH_TOKEN_ENCRYPTION_KEY` | Fernet key for stored Google tokens |
| `FIREBASE_*` | Service-account fields from the Firebase console |
| `GOOGLE_OAUTH_CLIENT_ID` / `_SECRET` / `_REDIRECT_URI` | Redirect URI is `{FRONTEND_URL}/oauth-callback` |
| `QDRANT_URL`, `QDRANT_API_KEY` | `QDRANT_API_KEY` is optional: leave it empty for a Qdrant with no auth (e.g. internal container network) |
| `CORS_ORIGINS`, `FRONTEND_URL` | Defaults suit `http://localhost:5173` |

Generate a Fernet key with:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Create the schema, then start the API:

```bash
alembic upgrade head
uvicorn app.main:app --reload
```

Run `alembic upgrade head` again after pulling changes that add migrations. After changing tool
registrations, run `python scripts/reindex_tool_catalog.py`.

### Frontend

```bash
cd frontend
npm install
cp .env.example .env
```

Set `VITE_API_URL` (default `http://localhost:8000`) and the `VITE_FIREBASE_*` web config, then:

```bash
npm run dev       # http://localhost:5173
npm run build     # type-check and production build
npm run lint
```

To develop against the Firebase Auth emulator instead of a real project, start
`firebase emulators:start --only auth --project demo-bizassist` and run `node frontend/scripts/dev-emulator.mjs`.

## Tests

Backend tests run against a disposable PostgreSQL database. Every table is truncated between tests, so never
point them at real data:

```bash
docker run -d --name bizassist-pg-test -e POSTGRES_USER=bizassist -e POSTGRES_PASSWORD=bizassist \
  -e POSTGRES_DB=bizassist -p 55432:5432 postgres:16-alpine
cd backend
pip install -r requirements-dev.txt
export TEST_DATABASE_URL=postgresql+asyncpg://bizassist:bizassist@localhost:55432/bizassist
DATABASE_URL=$TEST_DATABASE_URL alembic upgrade head
pytest
```

Tests marked `no_db` run without a database. The suite covers smoke flows, authorization, team management,
the business profile, the research workflow, search-engine parsing, and the Calendar tools, with Google and
OpenAI faked.
