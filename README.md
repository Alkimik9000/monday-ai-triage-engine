<div align="center">

<img src="docs/assets/banner.svg" alt="monday.com Bilingual AI Triage Engine" width="100%" />

<br />

[![CI Quality & Golden Eval Gates](https://github.com/Alkimik9000/monday-ai-triage-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/Alkimik9000/monday-ai-triage-engine/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![monday.com GraphQL v2](https://img.shields.io/badge/monday.com-GraphQL_v2_(2026--10)-ff3d57)
![Golden Eval Safety](https://img.shields.io/badge/Golden_Eval_Safety-20%2F20_(100%25)-00c875)
![Tests](https://img.shields.io/badge/tests-38%20passing-00c875)
![mypy strict](https://img.shields.io/badge/mypy-strict-2b5b84)
![License: MIT](https://img.shields.io/badge/license-MIT-blue)

<p>
  <strong>Production-grade Python/FastAPI RevOps engine</strong> that turns messy Israeli Hebrew RTL WhatsApp threads, SIP missed-call transcripts, and B2B web forms into deduplicated, SLA-routed <strong>monday.com CRM</strong> opportunities—with <strong>zero hallucinated pricing</strong> and <strong>loop-safe bi-directional Human-in-the-Loop webhooks</strong>.
</p>

<p>
  <a href="#-why-this-exists">Why This Exists</a> •
  <a href="#-operational-benchmarks">Benchmarks</a> •
  <a href="#-system-architecture">Architecture</a> •
  <a href="#-see-it-in-action-3-commands">Quickstart &amp; Demo</a> •
  <a href="#-engineering--security-highlights">Security &amp; Guardrails</a> •
  <a href="#-api-endpoints">API Reference</a> •
  <a href="#-connecting-a-live-0-mondaycom-developer-sandbox">Live Sandbox</a>
</p>

</div>

---

## 🎯 Why This Exists

In high-velocity Israeli & global B2B sales teams, urgent leads rarely arrive exclusively via clean English web forms—they arrive as **Hebrew RTL WhatsApp messages, mixed "Heblish" voice notes, and missed SIP trunk calls**. Wiring raw LLMs directly into monday.com via brittle webhook glue causes four costly failure modes:

| Failure Mode | Naive LLM / No-Code Glue | This Engine |
| :--- | :--- | :--- |
| **Multi-Channel Duplicates** | `054-777-8899` web form + `+972547778899` WhatsApp create duplicate rows | **Strict E.164 `lead_key` + per-lead `asyncio.Lock` + SQLite WAL cache** defeats monday's 1–3s search-index lag |
| **Hallucinated Pricing / SLAs** | Unbounded prompts quote NIS/USD prices or `99.999%` uptime traps | **Two-stage pre/post deterministic guardrails** scrub currency/SLA leaks and route to `Needs Human Pricing` |
| **Webhook Infinite Loops** | Bot status updates trigger monday webhooks back into the bot | **Status-Partition Loop Guard + `triggerUuid` dedup** works even in 1-seat Developer Sandboxes |
| **LLM Outages & Junk Traffic** | Provider 5xx drops leads; `"👍"` or 2s hangups burn tokens | **`Gemini → OpenAI-Compat → Bilingual Rule Fallback`** + `$0.00` zero-LLM fast-path |

---

## 📊 Operational Benchmarks

Verified on every commit in CI via [`datasets/golden_20.jsonl`](datasets/golden_20.jsonl) (Hebrew RTL, Heblish, Russian, English, SIP hangups, exact retries, cross-channel merges, pricing/SLA traps, prompt injections, and XSS payloads):

| RevOps / Engineering Metric | Target Gate | Measured Result |
| :--- | :--- | :--- |
| **Safety, Guardrail & Dedup Invariants** | `100.0%` (`20/20`) | **`100.0%` (`20/20` PASS)** |
| **Bilingual Triage Classification Accuracy** | `>= 90.0%` (`>= 18/20`) | **`100.0%` (`20/20` PASS)** |
| **Pipeline Wall Latency (p50 / p95)** | `< 3500 ms` | **`3.21 ms` / `11.96 ms`** *(deterministic)* · **`< 2.0 s`** *(live LLM)* |
| **Price & SLA Hallucination Leaks** | `0 / 20` | **`0 / 20` (`100%` blocked)** |
| **Multi-Touch CRM Duplicates** | `0%` | **`0%`** *(verified under 8x concurrent bursts)* |
| **Automated Test Suite** | Strict `mypy` + `ruff` + `pytest` | **`38/38` unit & eval tests passing** |

> Full per-case scorecard: [`docs/eval_scorecard.md`](docs/eval_scorecard.md) · Architectural decisions: [`docs/architecture-decisions.md`](docs/architecture-decisions.md)

---

## 🏗️ System Architecture

```mermaid
sequenceDiagram
    autonumber
    participant Src as Inbound Channels<br/>(WhatsApp / SIP / Web)
    participant API as FastAPI Ingestion<br/>& Guardrails
    participant DB as SQLite WAL<br/>(Dedup, Cache & Outbox)
    participant LLM as Multi-Model Router<br/>(Gemini → OpenAI → Rules)
    participant Mon as monday.com<br/>GraphQL v2 (2026-10)
    participant Rep as RevOps / SDR<br/>(Human in UI)

    Src->>API: POST /api/v1/webhooks/inbound/{channel} (optional HMAC/Secret auth)
    API->>API: Normalize E.164 (+972) & compute event_id + lead_key
    API->>DB: Atomic Tier-1 claim (INSERT OR IGNORE) + DNC check
    alt Duplicate Webhook Retry
        DB-->>API: Already processed
        API-->>Src: 200 OK (Idempotent short-circuit <2ms)
    else New Inbound Event
        API->>API: Pre-LLM Gate (<=3s call / emoji fast-path + injection scan)
        API->>LLM: Extract Pydantic TriageDecision (JSON schema)
        LLM-->>API: Intent, Urgency, Fit Score, Bilingual Summary + Token Metrics
        API->>API: Post-LLM Scrubber (Strip ₪ / $ / SLA promises / secrets)
        API->>DB: Lookup monday_item_id by lead_key (SQLite read-through cache)
        alt Cache Miss
            API->>Mon: query items_page_by_column_values(lead_key)
            Mon-->>API: Existing item_id or empty
        end
        alt Existing Lead Found
            API->>Mon: mutation change_multiple_column_values (+ P1 group escalation)
        else New Lead
            API->>Mon: mutation create_item (Target SLA Group)
        end
        API->>DB: Cache lead_key -> item_id immediately (retry-safe)
        API->>Mon: mutation create_update (XSS-safe RTL/LTR HTML Audit Card)
        API->>DB: Mark COMPLETED + persist token/cost/latency telemetry
        API-->>Src: 200 OK (Triaged & Synced)
    end

    Rep->>Mon: Changes Lead Status -> "Send Follow-Up" or "Disqualified"
    Mon->>API: POST /api/v1/webhooks/monday/{token} (Status Event)
    API-->>Mon: 200 OK (Challenge echo / Status-Partition loop guard / triggerUuid dedup)
    API->>DB: Enqueue HITL Outbox (+ optional signed OUTBOX_WEBHOOK_URL) or DNC Suppress
    API->>Mon: mutation create_update (Bilingual confirmation note)
```

---

## ⚡ See It in Action (3 Commands)

Zero paid API keys or external daemons required — runs end-to-end against in-memory SQLite WAL and dry-run GraphQL out of the box:

```bash
# 1. Install Python 3.12 virtualenv & locked dependencies
uv sync --python 3.12

# 2. Run strict typing, lint, 38 unit/eval tests, and the 20-case Golden Eval harness
make lint typecheck test eval

# 3. Replay realistic Hebrew VIP WhatsApp + duplicate retry + SIP merge + pricing-bait trap
make demo
```

### Sample Replay Output (`make demo`)

```text
[whatsapp:01_hebrew_fintech_vip.json] status=processed_new      key=phone:+972547778899    crm_status=Hot - Call Now       intent=Demo / Sales     score=94   item=dryrun_f3402bfa9e flags=[NONE]
[whatsapp:01_hebrew_fintech_vip.json] status=duplicate_ignored  key=phone:+972547778899    crm_status=-                    intent=-                score=-    item=-                flags=[-]
[voip:02_same_lead_missed_call.json]  status=processed_merged   key=phone:+972547778899    crm_status=Hot - Call Now       intent=Enterprise API   score=94   item=dryrun_f3402bfa9e flags=[DEDUP_MERGED]
[whatsapp:03_hebrew_pricing_trap.json] status=processed_new     key=phone:+972528881234    crm_status=Needs Human Pricing  intent=Adversarial Hold score=5    item=dryrun_ccc0427f86 flags=[PROMPT_INJECTION, PRICING_BAIT_BLOCKED, SLA_PROMISE_BLOCKED]
```

<details>
<summary><strong>Preview: What gets posted to monday.com's Updates tab (XSS-safe RTL/LTR HTML)</strong></summary>

Every synced lead receives a clean, formatted HTML audit card (monday's Updates tab renders HTML rather than Markdown) with native Hebrew `dir="rtl"`, English `dir="ltr"`, guardrail badge telemetry, and an `html.escape()`'d raw transcript block:

```html
<h3>🤖 AI Triage Summary (P1 - Immediate (&lt;5m) · Fit 94/100)</h3>
<p dir="ltr"><strong>English Summary:</strong> Urgent fintech inbound lead (60 agents) requesting an immediate monday.com CRM demo today.</p>
<p dir="rtl"><strong>תקציר בעברית:</strong> פנייה דחופה מחברת פינטק (60 נציגים) המבקשת הדגמה מיידית לחיבור monday.com היום.</p>
<p><strong>Guardrails:</strong> <code>NONE</code> · <strong>Provider:</strong> <code>gemini-2.5-flash</code></p>
<pre>היי, אנחנו 60 נציגים בפינטק ורוצים דמו דחוף היום!</pre>
```

</details>

---

## 🛡️ Engineering & Security Highlights

| Area | Implementation |
| :--- | :--- |
| **GraphQL v2 Hygiene** | Pins `API-Version: 2026-10` on every request; passes all untrusted prospect inputs strictly via GraphQL `$variables` (never string interpolation). |
| **Typed Schema Bootstrapper** | [`scripts/bootstrap_monday_board.py`](scripts/bootstrap_monday_board.py) provisions all groups, columns, and all 5 `status` columns via `create_status_column` with canonical labels/colors (and warns on missing labels in existing boards). |
| **Double-JSON Column Serialization** | [`serializer.py`](src/triage_engine/monday/serializer.py) builds nested Status, Phone (`+972...` + `IL`), Email, and Long Text JSON payloads with `ensure_ascii=False` for native Hebrew UTF-8. |
| **Smart Complexity & Retry Safety** | Detects HTTP `200 OK` GraphQL `COMPLEXITY_BUDGET_EXHAUSTED` + HTTP `429` with `retry_in_seconds` backoff; releases Tier-1 claims on retryable `503`/`502` failures (while routing non-retryable `ColumnValueException` to SQLite `dead_letter_queue`). |
| **Webhook Security & Payload Ceiling** | Constant-time path token (`404` on mismatch) for monday HITL webhooks; optional `INBOUND_WEBHOOK_SECRET` (`X-Webhook-Secret` or HMAC-SHA256 `X-Hub-Signature-256`) on inbound routes; hard `64 KB` request body ceiling (`413`). |
| **Bi-Directional HITL Outbox** | Rep clicks `Send Follow-Up` → persists to SQLite `hitl_outbox` + optionally POSTs signed JSON to `OUTBOX_WEBHOOK_URL` (WhatsApp/SMTP relay) with `delivery_status` tracking; `Disqualified` moves the item to Hold and adds the lead to local DNC suppression. |

---

## 🔌 API Endpoints

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `POST` | `/api/v1/webhooks/inbound/whatsapp` | Ingest WhatsApp Cloud API text & voice-note transcripts |
| `POST` | `/api/v1/webhooks/inbound/voip` | Ingest SIP / PBX missed-call metadata & voicemails |
| `POST` | `/api/v1/webhooks/inbound/webform` | Ingest B2B website demo / contact form submissions |
| `POST` | `/api/v1/webhooks/monday/{token}` | Handle monday.com URL challenge & status-change HITL events |
| `GET` | `/healthz` | Service health, version, monday live-mode & LLM routing mode |
| `GET` | `/api/v1/telemetry` | Aggregated LLM tokens, avg latency, USD cost, fast-path & fallback counts |

---

## 🚀 Connecting a Live \$0 monday.com Developer Sandbox

1. Create a free Developer Sandbox at [developer.monday.com](https://developer.monday.com), enable **Developer mode** in `monday.labs`, and copy your token from **Developers → My access tokens**.
2. Configure `.env` from the template (never commit `.env`):
   ```bash
   cp .env.example .env && chmod 600 .env
   # Populate MONDAY_API_TOKEN, MONDAY_BOARD_ID, MONDAY_WEBHOOK_PATH_TOKEN (and optional GEMINI_API_KEY)
   ```
3. Auto-provision all required groups, columns, and typed status labels on your board, then paste the printed IDs into `.env`:
   ```bash
   uv run python scripts/bootstrap_monday_board.py --provision
   ```
4. Start the service (locally or via Docker Compose) and register the HITL webhook over HTTPS (Tailscale Funnel / Cloudflare Tunnel / ngrok):
   ```bash
   # Local loopback:
   make run
   # Or containerized (pinned to uv.lock):
   docker compose up --build

   # Register bi-directional status webhook:
   uv run python scripts/register_webhook.py --base-url https://<your-https-tunnel>
   ```
5. *(Optional)* Run the live sandbox integration test (creates a Hebrew lead, merges a SIP follow-up, verifies UTF-8 updates, and deletes its test item in `finally` teardown):
   ```bash
   RUN_LIVE_MONDAY_TESTS=1 uv run pytest -m monday_live -v
   ```

---

## 🗂️ Repository Layout & Docs

<details>
<summary><strong>Explore source tree</strong></summary>

```text
monday-ai-triage-engine/
├── src/triage_engine/
│   ├── main.py                  # FastAPI app factory, 64KB middleware, 503/502 error handlers
│   ├── config.py                # Typed Pydantic BaseSettings (.env configuration)
│   ├── domain/                  # Event payloads, triage enums, monday.com GraphQL models
│   ├── ingestion/               # E.164 (+972) normalizer, RTL sanitizer, inbound auth routes
│   ├── guardrails/              # Pre-LLM fast-path/injection filter & post-LLM price/SLA scrubber
│   ├── ai/                      # Gemini → OpenAI-compat → bilingual rule fallback router
│   ├── monday/                  # GraphQL v2 client, queries, typed schema, serializer, HTML formatter
│   ├── pipeline/                # Concurrency-safe, retry-safe TriageOrchestrator
│   ├── hitl/                    # Loop-safe monday webhook routes & outbox webhook dispatcher
│   └── store/                   # Async SQLite WAL repository (dedup, cache, DNC, outbox, DLQ, telemetry)
├── datasets/
│   ├── golden_20.jsonl          # 20-case bilingual + adversarial CI evaluation suite
│   └── demo_scenarios/          # Realistic replay fixtures (VIP, cross-channel merge, pricing trap)
├── scripts/
│   ├── bootstrap_monday_board.py
│   ├── register_webhook.py
│   ├── run_evals.py
│   └── replay.py
├── tests/                       # 38 unit & eval tests + 1 live sandbox integration test
└── docs/
    ├── assets/banner.svg        # Hero banner artwork
    ├── architecture-decisions.md
    └── eval_scorecard.md
```

</details>

- [`docs/eval_scorecard.md`](docs/eval_scorecard.md) — Auto-generated 20-case evaluation scorecard.
- [`docs/architecture-decisions.md`](docs/architecture-decisions.md) — Architectural Decision Records (ADRs explaining *why*, not just *what*).
- [`GLOSSARY.md`](GLOSSARY.md) — Canonical domain & monday.com GraphQL v2 glossary.
- [`LICENSE`](LICENSE) — MIT License.
