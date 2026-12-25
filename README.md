# Dellivery — NDR Rescue Agent (FDE pilot build)

An AI-agent system that contacts COD customers whose first delivery attempt failed (NDR), fixes the problem over a **WhatsApp-style chat in the customer's language** (English, Hinglish/Roman Hindi, Hindi/Devanagari, Tamil/Tamil script), and **writes the outcome back to the TMS idempotently** — with an ops console the NDR desk can watch and take over.

**Zero dependencies:** Python 3.11+ standard library only. No `pip install`, no API keys to configure for the demo.

## Run it (30 seconds)

```bash
python run.py            # http://localhost:8000   (PORT env to change)
```

| Page | URL |
|---|---|
| Ops console (M5) | http://localhost:8000/ops |
| Customer chat (WhatsApp-style) | http://localhost:8000/chat |
| Health | http://localhost:8000/health |

Docker: `docker build -f Dockerfile.local -t dellivery-ndr . && docker run -p 8000:8000 dellivery-ndr`

Vercel (serverless): root `index.py` exposes a WSGI `app` adapter for Vercel's Python runtime (`vercel --prod`). Conversation state is per warm instance there; `python run.py`/Docker is the fully-persistent long-running deployment.

Create your own TMS sandbox tenant (for `/api/sync` and manual chat against real NDRs), then set `TMS_API_KEY` — see `.env.example`.

## Eval test-hooks (exact contract)

Enabled by default (`ENABLE_EVAL_HOOKS=1`; set `0` to disable on a public deployment):

```http
POST /api/eval/conversations            {"awb": "...", "tms_api_key": "..."}
→     {"conversation_id": "...", "messages": [{"text": "..."}]}

POST /api/eval/conversations/{id}/messages   {"text": "customer message"}
→     {"messages": [{"text": "..."}]}        # returned only after any TMS write-back completes
```

Both read/write the TMS sandbox with the *provided* key (optional `tms_base_url` also honoured if a test TMS lives elsewhere). `POST /api/eval/conversations/{id}/reminder` triggers the single no-reply reminder.

## How it works

```
TMS NDR (poll /v1/ndr paginated, or webhook-ready)
  → create_conversation(awb)   reads NDR via TMS with caller's key, picks opening by reason_code + preferred language
  → Agent.handle()             multilingual state machine (dellivery_app/agent.py)
        collects structured outcome → confirms it back → customer says yes
  → TMS write-back             ONE idempotent call (deterministic Idempotency-Key)
  → timeline + ops console     per-shipment event log, human takeover, metrics
```

Failure-reason openings: `CUSTOMER_NOT_REACHABLE` (ask day/slot), `ADDRESS_ISSUE` (ask full address + landmark + pincode), `CUSTOMER_REFUSED` (still want it? → confirm RTO), `COD_NOT_READY` (prepaid switch or new time), `FUTURE_DELIVERY_REQUESTED` (new day/slot).

Hard rules, in priority order every turn: **STOP/opt-out → silence forever** · abusive → close politely, no write · discount/refund demand → decline any price promise, offer re-attempt/prepaid/return · off-topic → steer back to the delivery · bad/unserviceable pincode → re-ask, **never write** · Sunday/out-of-window date → shift to next valid day *in the confirmation message* · nothing is written to the TMS until the customer confirms the summarised outcome.

### TMS integration (M2) — `dellivery_app/tms_client.py`
- Retries (5xx, network/lost-response, 429) with exponential backoff + jitter; `Retry-After` honoured; other 4xx raise.
- Token-bucket rate limiter at the TMS limit (30/min/key, shared per key), pincode results cached.
- Pagination: `iter_all_ndr()` walks `next_page` until null (used by `POST /api/sync`).
- **Idempotency:** every logical write gets `Idempotency-Key = hash(AWB | action | canonical payload)`, generated once and reused on *every* retry — if the TMS applied the write but the response was lost, the retry is deduped server-side. Duplicate customer confirmations also short-circuit locally. No double reschedules.

### Safety (M6)
No LLM is called at all (deterministic parser) → no PII in prompts, ₹0 marginal cost per conversation, and a discount/refund promise is structurally impossible (the no-promise reply doesn't even contain those words). Phone numbers are masked in all logs/timeline details; TMS keys live only in server memory, never in the persisted store. `STOP` (and Hinglish/Tamil/Hindi equivalents) calls `POST /v1/shipments/{awb}/opt-out` and silences the conversation permanently.

### Ops console (M5) + brand config (G2)
Live list with status/reason/search filters → conversation view → **Take over** (agent pauses, ops replies from the console) / Resume agent · Send reminder (once) · Simulated voice call (bonus sandbox hook) · per-shipment timeline (local + TMS) · metric cards: contacted, resolved, **rescued %**, median time-to-resolve, RTOs, opt-outs. Brand config via `GET/PUT /api/brand-config[/{brand}]` — `{tone, allowed_actions, languages}`; a disallowed action is handed to ops instead of executed.

## Verify

```bash
python -m unittest discover -s tests     # 17 tests: agent flows + TMS retry/idempotency vs a response-dropping fake TMS
python eval/harness.py                   # G1: replays the 300 gold conversations → outcome accuracy + cost/rescue
```

Latest results: **300/300 (100%) outcome accuracy** on the sample pack (re-attempt 97/97, address 55/55 incl. must-reject pincodes, prepaid 31/31, RTO 26/26, opt-out 15/15, polite-close 20/20, no-promise 17/17, redirect 18/18, no-reply 21/21); **₹0.00 cost per rescued shipment** (vs ~₹0.57 even at a hypothetical ₹0.35/conversation hosted-LLM price — comfortably inside Ritu's ₹10 story). Also verified end-to-end (10/10 scenarios) against the live TMS sandbox through the eval hooks in all four languages — see `docs/discovery.md` for scoping/metrics, and the walkthrough notes below.

## Walkthrough prep (the three questions)

**“Explain a wrong reschedule to the ops head.”** — *“Mrs. [Ritu], the customer asked for Monday morning. Our first write actually succeeded at the TMS, but the response was lost on a TMS timeout, so we retried. Because the retry carried the* same *Idempotency-Key, the TMS recognised it as the same booking — the courier saw one Monday-morning job, not two. Without the key we'd have double-booked him and you'd have paid the penalty.”* Then show the timeline: `WRITEBACK_ATTEMPT → (lost) → retry same key → WRITEBACK_OK`, one TMS `REATTEMPT_SCHEDULED` event.

**Scoping trade-offs.** Rules before LLM (auditable, ₹0, can't promise discounts; brittle paraphrases accepted and covered by clarification questions); confirm-before-write even though it costs one extra turn (a wrong slot costs a courier penalty, a question costs nothing); address write *without* an extra re-attempt booking in the same flow (gold outcome is the correction — TMS/courier run picks it up, and we don't invent slots the customer never agreed); polling as source of truth over the flaky webhook; voice/WhatsApp rails behind the same state machine after week-1 metrics.

**Week-1 metrics in a real rollout.** Intent-to-treat RTO rate per pilot brand (target <24% by week 4), re-attempt success (>70%), contact rate vs the 35% manual baseline, median time-to-resolve (<2 h), rescued % by reason × language cell (fix the worst cell's templates first), guardrails: STOP violations = 0, discount-promise audit = 0, double-bookings = 0, cost/rescued < ₹10 — plus a weekly transcript audit sample with Fatima's desk to catch new phrasing/abuse patterns before they become failures.

## Layout
- `dellivery_app/agent.py` — multilingual conversation state machine (intents, day/slot/address parsers, confirm-before-write)
- `dellivery_app/tms_client.py` — retries/backoff, rate limiting, pagination, idempotent writes, pincode serviceability (bonus)
- `dellivery_app/server.py` — eval hooks, ops/chat APIs, ops console + WhatsApp-style chat UI (stdlib HTTP server)
- `dellivery_app/store.py` — persistence, timelines, PII masking, brand config
- `eval/harness.py` — G1 harness on the 300 sample conversations (+ `eval/fixtures/`)
- `tests/` — agent flows, Sunday shift, pincode rejection, lost-response idempotency
- `docs/discovery.md` — M1 discovery note (users, as-is process, metrics, scope, risks)
