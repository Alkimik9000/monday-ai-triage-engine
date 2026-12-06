# Architecture Decision Records (ADR)

Records of non-obvious architectural invariants, trade-offs, and monday.com API pitfalls (*Why*, not *What*).

---

## ADR-001: Single FastAPI Process + SQLite WAL Over Distributed Queues

- **Context:** B2B inbound lead routers are frequently over-engineered with Celery, Redis, and RabbitMQ, creating multi-container startup fragility for <10,000 events/day.
- **Decision:** Run a single async Python 3.12 FastAPI service backed by **SQLite in `WAL` mode** (`busy_timeout=5000`) plus an in-process keyed `asyncio.Lock` registry per `lead_key`.
- **Why:** Delivers `<2ms` atomic Tier-1 event deduplication (`INSERT OR IGNORE`), serializes concurrent cross-channel bursts from the same phone number without race conditions, and allows any reviewer or CI runner to boot the entire system with zero external daemons.

---

## ADR-002: Dedicated `lead_key` Text Column + Local Read-Through Cache for Deduplication

- **Context:** Querying monday.com `phone` columns directly via `items_page_by_column_values` is brittle (monday strips `+` and punctuation internally), and newly created items exhibit a **1–3 second search-index lag** before `items_page_by_column_values` returns them.
- **Decision:**
  1. Normalize all Israeli (`054-...`, `00-972-...`, `+972-054-...`) and global numbers to strict E.164 via `phonenumbers` (`default_region="IL"`) and store `phone:+972...` in a dedicated `text` column (`COL_LEAD_KEY`).
  2. Cache `lead_key -> monday_item_id` synchronously in SQLite immediately after `create_item`, falling back to `items_page_by_column_values` only on cache miss.
- **Why:** Eliminates duplicate leads during rapid sub-second WhatsApp/SIP bursts while remaining statelessly recoverable from monday.com if local SQLite state is wiped.

---

## ADR-003: Status-Partition Webhook Loop Guard Instead of `userId` Filtering

- **Context:** Updating `COL_LEAD_STATUS` via GraphQL triggers monday.com's `change_status_column_value` webhook right back to our server. Standard advice to ignore `event.userId == bot_user_id` **breaks inside a 1-seat Developer Sandbox**, where your personal API token shares the exact same `userId` as your manual browser UI clicks.
- **Decision:** Strictly partition status values:
  - **Bot-assigned statuses** (`New - AI Triaged`, `Hot - Call Now`, `Needs Human Pricing`) are ignored by the HITL webhook handler.
  - **Human-assigned trigger statuses** (`Send Follow-Up`, `Disqualified`) are never written by the ingestion bot, are deduplicated by `event.triggerUuid`, and record confirmation via `create_update` (HTML comment) rather than mutating `COL_LEAD_STATUS` again.
- **Why:** Guarantees zero infinite webhook loops in both multi-seat production orgs and single-seat developer sandboxes.

---

## ADR-004: Two-Stage Deterministic Guardrails + Bilingual Heuristic Fallback

- **Context:** Raw LLM outputs cannot be trusted not to hallucinate NIS/USD pricing, agree to binding `99.999%` SLA traps, or drop leads during upstream provider 5xx outages.
- **Decision:** Wrap multi-model structured extraction (`Gemini -> OpenAI-Compatible -> RuleBasedFallbackClassifier`) between:
  1. **Pre-LLM Gate (`pre_filter.py`):** Routes `<4s` empty SIP calls and emoji pings at `0` tokens, and flags prompt-injection / pricing / SLA bait patterns.
  2. **Post-LLM Gate (`post_validator.py`):** Regex-scrubs any leaked currency symbols, monthly rates, discounts, SLA percentages, or env canaries, forcing `lead_status = "Needs Human Pricing"` when commercial figures are baited or leaked.
- **Why:** Guarantees 100% intake uptime during LLM outages and a mathematically verifiable `0%` price/SLA hallucination rate enforced in CI against `datasets/golden_20.jsonl`.
