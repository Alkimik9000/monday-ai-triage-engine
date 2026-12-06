# Bilingual (Hebrew/English) Inbound Lead, Missed-Call & WhatsApp AI Triage Engine for monday.com CRM

> **Deterministic Python/FastAPI RevOps pipeline turning messy Israeli WhatsApp threads, SIP missed-call transcripts, and B2B web forms into deduplicated, SLA-routed monday.com opportunities—with zero hallucinated pricing and bi-directional Human-in-the-Loop webhooks.**

![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![monday.com GraphQL v2](https://img.shields.io/badge/monday.com-GraphQL_v2_(2026--10)-ff3d57)
![Guardrail Eval](https://img.shields.io/badge/Golden_Eval_Safety-20%2F20_(100%25)-00c875)
![Typed](https://img.shields.io/badge/mypy-strict-success)

---

## Business Impact & Operational Benchmarks

In high-velocity Israeli & global B2B teams, high-intent leads rarely arrive exclusively via clean English web forms—they arrive as **Hebrew RTL WhatsApp inquiries, mixed "Heblish" voice notes, and missed SIP trunk calls**. Connecting raw LLMs directly to monday.com causes duplicate rows, broken column payloads, and unauthorized price/SLA promises.

| RevOps / GTM Metric | Manual Triage / Naive Webhook Glue | This Engine (Verified on 20-Case Golden Suite) |
| :--- | :--- | :--- |
| **Speed-to-Lead (`P1` Routing)** | 15 min – 4 hours manual sorting | **`< 2.0s` live LLM / `< 5ms` deterministic fast-path** into `Action Required (SLA < 5m)` |
| **Multi-Touch CRM Duplicates** | Common (`054-...` Form + `+97254...` WhatsApp) | **`0%` duplicates** (E.164 `lead_key` lock + SQLite index-lag cache + GraphQL upsert) |
| **Price & SLA Hallucination Risk** | Unbounded raw LLM chat output | **`0 / 20` leaks (`100%` blocked)** via post-LLM currency/SLA regex scrubber |
| **Upstream LLM Outage Resilience** | Dropped webhook / failed scenario | **`100%` intake uptime** (`Gemini -> OpenAI-Compat -> Bilingual Rule Fallback`) |
| **Short Missed-Call / Ping Burn** | Full LLM prompt cost on `"👍"` or 2s hangup | **`$0.00` (`0` tokens)** via pre-LLM deterministic fast-path |

---

## System Architecture & Bi-Directional Data Flow

```mermaid
sequenceDiagram
    autonumber
    participant Src as "Inbound Channels (WhatsApp / SIP / Web)"
    participant API as "FastAPI Ingestion & Guardrails"
    participant DB as "SQLite WAL (Dedup & Telemetry)"
    participant LLM as "Structured LLM Router (+ Fallback)"
    participant Mon as "monday.com GraphQL v2"
    participant Rep as "RevOps / SDR (Human in UI)"

    Src->>API: POST /api/v1/webhooks/inbound/{channel} (HE/EN payload)
    API->>API: Normalize E.164 (+972) & compute event_id + lead_key
    API->>DB: Atomic claim event_id & check DNC suppression
    alt Duplicate Webhook Retry
        DB-->>API: Already processed
        API-->>Src: 200 OK (Idempotent short-circuit <2ms)
    else New Inbound Event
        API->>API: Pre-LLM Gate (Fast-path <=3s call / Injection scan)
        API->>LLM: Extract Pydantic TriageDecision
        LLM-->>API: Intent, Score, Bilingual Summary + Token Metrics
        API->>API: Post-LLM Guardrail (Scrub $ / NIS / SLA promises)
        API->>DB: Lookup monday_item_id by lead_key
        alt Not in Local Cache
            API->>Mon: query items_page_by_column_values(lead_key)
            Mon-->>API: Existing item_id or empty
        end
        alt Existing Lead Found
            API->>Mon: mutation change_multiple_column_values
        else New Lead
            API->>Mon: mutation create_item (Target SLA Group)
        end
        API->>Mon: mutation create_update (HTML Summary + Raw Transcript)
        API->>DB: Persist item_id + token/cost/latency telemetry
        API-->>Src: 200 OK (Triaged & Synced)
    end

    Rep->>Mon: Changes Lead Status -> "Send Follow-Up" or "Disqualified"
    Mon->>API: POST /api/v1/webhooks/monday/{token} (Status Event)
    API-->>Mon: 200 OK (Challenge echo / triggerUuid dedup / Loop guard)
    API->>DB: Record HITL action (Outbox Follow-Up or DNC Suppress)
    API->>Mon: mutation create_update ("Automated action confirmed")
```

---

## Why Python + GraphQL v2 Instead of Only Make.com / Zapier?

No-code tools excel at linear departmental glue, while this engine solves the failure modes that break visual workflows under real B2B load:

1. **Race-Free Concurrency & Search-Index Lag Shield:** monday.com's `items_page_by_column_values` exhibits a **1–3s indexing lag** after `create_item`. Our per-`lead_key` `asyncio.Lock` + synchronous SQLite WAL read-through cache prevents rapid WhatsApp + SIP bursts from creating duplicate items.
2. **Mathematically Verifiable Guardrails in CI:** Every commit runs a 20-case Hebrew/English/Russian/Adversarial evaluation suite (`datasets/golden_20.jsonl`) enforcing `0` leaked currency figures, `0` binding SLA promises, and `0` unescaped HTML tags before code ships.
3. **Smart Complexity-Budget Backoff:** Inspects monday.com's HTTP `200 OK` GraphQL error extensions (`COMPLEXITY_BUDGET_EXHAUSTED` + `retry_in_seconds` + proactive `complexity.after` watermark) while failing fast to a local Dead-Letter Queue on `ColumnValueException`.

---

## monday.com GraphQL v2 Engineering Highlights

- **Explicit Quarterly API Pinning:** Sends `API-Version: 2026-10` on every GraphQL operation and passes all untrusted prospect inputs strictly via `$variables` (eliminating GraphQL string-interpolation injection).
- **Double-JSON Column Serialization (`src/triage_engine/monday/serializer.py`):** Formats nested Status (`{"label": ...}`), Phone (`{"phone": "+972547778899", "countryShortName": "IL"}`), Email (`{"email": ..., "text": ...}`), and Long Text (`{"text": ...}`) objects with `ensure_ascii=False` for native Hebrew RTL readability.
- **XSS-Safe HTML Audit Threads (`src/triage_engine/monday/html_formatter.py`):** Formats `create_update` notes using sanitized `<p dir="rtl">`, `<p dir="ltr">`, and `html.escape()`'d `<pre>` transcript blocks (since monday's Updates tab renders HTML rather than Markdown).
- **Sandbox-Safe Infinite-Loop Prevention (`src/triage_engine/hitl/dispatcher.py`):** Partitions bot-written statuses (`New - AI Triaged`, `Hot - Call Now`, `Needs Human Pricing`) from human-trigger statuses (`Send Follow-Up`, `Disqualified`) + `triggerUuid` deduplication—avoiding the classic 1-seat Developer Sandbox bug where `event.userId` matches your own personal API token.

---

## Quickstart (3 Commands, Zero Paid Keys Required)

```bash
# 1. Install Python 3.12 virtualenv & dependencies
uv sync --python 3.12

# 2. Run lint, strict mypy typing, mocked GraphQL unit tests, and 20-case Golden Eval suite
uv run pytest -m "not monday_live" -v
uv run python scripts/run_evals.py --llm-mode deterministic

# 3. Replay realistic Hebrew VIP WhatsApp + duplicate retry + SIP merge + pricing-bait trap
uv run python scripts/replay.py --scenario all
```

### Connecting a Live \$0 monday.com Developer Sandbox

1. Create a free Developer Sandbox at `https://developer.monday.com` -> activate **Developer mode** inside `monday.labs` -> copy your personal token from **Developers -> My access tokens**.
2. Copy `.env.example` to `.env` (`chmod 600 .env`), set `MONDAY_API_TOKEN` and `MONDAY_BOARD_ID`, and auto-provision all required groups & columns:
   ```bash
   uv run python scripts/bootstrap_monday_board.py --provision
   ```
3. Start FastAPI on loopback and expose HTTPS for bi-directional HITL webhooks (e.g., Tailscale Funnel or Cloudflare Quick Tunnel):
   ```bash
   uv run uvicorn triage_engine.main:app --host 127.0.0.1 --port 8000
   uv run python scripts/register_webhook.py --base-url https://<your-tunnel-domain>
   ```
4. *(Optional)* Run the live sandbox integration test (creates, merges, verifies UTF-8 Hebrew updates, and deletes its test item in `finally` teardown):
   ```bash
   RUN_LIVE_MONDAY_TESTS=1 uv run pytest -m monday_live -v
   ```

---

## Documentation & Evaluation Artifacts

- [`docs/eval_scorecard.md`](docs/eval_scorecard.md) — Auto-generated 20-case evaluation report across Hebrew RTL, Heblish, Russian, English, SIP missed calls, duplicates, and prompt/pricing traps.
- [`docs/architecture-decisions.md`](docs/architecture-decisions.md) — Architectural Decision Records (SQLite WAL, `lead_key` caching, Status-Partition loop guard, two-stage guardrails).
- [`GLOSSARY.md`](GLOSSARY.md) — Domain & monday.com GraphQL v2 glossary.
