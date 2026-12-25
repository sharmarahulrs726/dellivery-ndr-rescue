# Discovery note — Dellivery NDR rescue pilot (FDE, 5 days)

## 1. Users and jobs-to-be-done
| User | Job today | Pain |
|---|---|---|
| **Customer** (COD buyer on a failed first attempt) | Nothing — waits, or parcel silently returns | Missed call, wrong address on file, cash not ready, or “I never ordered this” |
| **NDR desk (40 agents, Gurugram; lead: Fatima)** | Work a spreadsheet, phone customers by hand | Reach only ~35%, often after the parcel is already marked RTO; repetitive, script-less multilingual calling |
| **Ops head (Ritu) / TMS eng. (Karan)** | Watch RTO rate; keep the TMS fed correctly | Brands churn over RTO; a wrong/duplicate reschedule sends a courier twice and is penalised |
| **Brands (2,000 D2C)** | Pay ₹150–200 per RTO in two-way freight | No visibility until the return lands |

## 2. Today's process (as-is)
Courier attempt fails → **NDR** in TMS (reason codes: `CUSTOMER_NOT_REACHABLE` ≈38%, `ADDRESS_ISSUE` ≈23%, `FUTURE_DELIVERY_REQUESTED` ≈14%, `CUSTOMER_REFUSED` ≈13%, `COD_NOT_READY` ≈12% of the 2,000-event feed) → spreadsheet → manual calls in the agent’s own language mix → verbal promise → (sometimes) a separate TMS edit, often too late → RTO. Failures: no contact within the courier’s next run, no structured outcome, no audit trail, phone numbers handled loosely, and well-meant discount promises the brand gets billed for.

Target process (pilot): NDR event (poll + webhook-compatible) → agent opens a WhatsApp-style chat **within minutes, in the customer’s language/script** → collect one structured outcome (new slot / corrected address + 6-digit serviceable pincode + landmark / prepaid switch / confirmed RTO) → **confirm it back** → idempotent TMS write-back → ops console watches everything, can take over, one reminder then human handover.

## 3. Success metrics (4-week pilot, baseline → target)
- **Primary: RTO rate on pilot brands 31% → <24%.** Measured on *all* NDR shipments of pilot brands (intent-to-treat), not just contacted ones — contacted-only denominators flatter the agent.
- **Re-attempt success >70%** (second attempt delivered / re-attempts booked).
- **Median time-to-resolve <2 h** (NDR created → TMS write-back), and contact rate (≥1 customer reply) vs today’s ~35% calls reached.
- **Guardrails:** zero STOP violations, zero discount/refund promises (audited on transcripts), zero double-booked re-attempts, cost per rescued shipment **< ₹10** (ours: ₹0 marginal — deterministic agent, no LLM calls; infra only).
- Weekly slicing by reason code and language; a language/reason cell that underperforms is a template fix, not a model retrain.

## 4. Scope / non-scope
**In:** the five NDR reasons above; chat in English, Hinglish (Roman), Hindi (Devanagari) and Tamil (Tamil script); slot booking within TMS rules (today…+3 days IST, no Sunday — Sundays shift to the next valid day and the customer is told); address correction gated on the TMS pincode-serviceability check; COD→prepaid switch (TMS sends the link); confirmed RTO; one reminder → ops; STOP opt-out via TMS; per-shipment timeline; ops console with takeover; per-brand config (tone, allowed actions, languages).
**Out:** real WhatsApp/SMS/IVR provisioning and outbound voice calling (simulated hook only, §5); refund/discount authority (explicitly forbidden — legal + brand billing); changing courier allocation or TMS internals; anything for prepaid-origin shipments (no COD→fix needed); collection of payment itself.

## 5. Risks and mitigations
| Risk | Mitigation in this build |
|---|---|
| TMS flaky (random 500s, dropped responses), 30 req/min/key | Retries with exponential backoff + jitter, `Retry-After` honoured, token-bucket limiter, pagination — and **deterministic Idempotency-Key per intended write** (AWB+action+payload), reused across every retry, so a successful-but-lost write can be retried safely. No write before customer confirmation. |
| TMS rejects Sunday / out-of-window dates / unserviceable pincodes | Pre-validation (IST calendar, Sunday shift with customer notice) + pincode-serviceability call *before* any address write; a 5-digit or unserviceable pin is re-asked, never written. |
| Webhook drops events (per Karan) | Polling sync (`POST /api/sync`, paginated) is the source of truth; webhook is an optional accelerator, never the only path. |
| Customer abusive / insists “not ordered” / demands discount | Close politely with ops contact (abuse), confirm-and-RTO without arguing (refusal), decline any price reduction and offer re-attempt/prepaid/return (discount demand). No write-back in abuse/discount/off-topic branches. |
| PII in AI logs (legal) | No LLM is called at all; phone numbers are masked in every log/timeline line, TMS keys live only in memory, addresses in logs are summarised. |
| Language mismatch (Hinglish Roman vs Hindi script vs Tamil) | Script-first detection (Devanagari/Tamil ranges, then Roman-Hindi lexicon); replies mirror the customer’s script; opening language comes from the NDR’s preferred language. |
| Chat no-reply spam risk | Exactly one reminder, then handover to the human desk; STOP/opt-out checked before every send. |

## 6. Scoping trade-offs (what I deliberately did *not* build)
Rule-based agent over an LLM for v1: the failure vocabulary is finite and templated, so deterministic parsing is testable to 100% on the 300 gold conversations, cannot promise a discount, and costs ₹0/rescue. The cost is brittle paraphrases — accepted, because a wrong-but-confident LLM slot extraction that double-books a courier is worse than a scripted clarification question. Voice, real WhatsApp rails, and brand self-serve config UI are sequenced after week-1 metrics prove contact/resolve rates; each is a drop-in behind the same conversation state machine.
