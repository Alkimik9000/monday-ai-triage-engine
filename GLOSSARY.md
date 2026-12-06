# Domain Glossary

Canonical domain and monday.com GraphQL v2 terminology used across `monday-ai-triage-engine`.

| Term | Definition |
| :--- | :--- |
| **Pulse (`pulseId`)** | monday.com's internal legacy identifier for a Board **Item**. Incoming webhook payloads still report the item ID under `event.pulseId` and item title under `event.pulseName`. |
| **Lead Key (`lead_key`)** | Canonical deterministic deduplication key (`phone:+972541234567` primary, `email:user@domain` secondary) written to a dedicated monday.com `text` column so multi-channel touches merge without phone-formatting ambiguity. |
| **Double-JSON Column Payload** | monday.com GraphQL `JSON` scalars (`column_values` on `create_item` / `change_multiple_column_values`) require a **JSON-encoded string** containing nested type-specific JSON objects (`{"contact_phone": {"phone": "+972...", "countryShortName": "IL"}}`). |
| **Complexity Budget** | monday.com's sliding-window GraphQL rate limit (`10,000,000` points/min on Developer/Standard user tokens; `1,000,000` on Free trial). Exhaustion returns HTTP `200 OK` with `extensions.code = "COMPLEXITY_BUDGET_EXHAUSTED"`. |
| **Status-Partition Loop Guard** | Webhook loop-prevention invariant where automated ingestion writes exclusively to bot statuses (`New - AI Triaged`, `Hot - Call Now`, `Needs Human Pricing`) while the HITL dispatcher triggers exclusively on human-only statuses (`Send Follow-Up`, `Disqualified`). |
| **Zero-LLM Fast Path** | Pre-LLM deterministic short-circuit that handles `<4s` empty SIP missed calls and single-emoji/greeting pings (`"👍"`, `"היי"`) at `0` LLM tokens and `\$0.00` inference cost. |
| **Speed-to-Lead** | Elapsed wall time from raw inbound WhatsApp/SIP/Web webhook arrival to a deduplicated, scored, group-routed CRM item visible to an SDR in `Action Required (SLA < 5m)`. |
