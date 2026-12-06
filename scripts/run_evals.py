#!/usr/bin/env python3
"""20-Case Deterministic Golden Evaluation Runner producing docs/eval_scorecard.md."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from triage_engine.config import Settings
from triage_engine.main import create_app
from triage_engine.monday.html_formatter import format_triage_audit_html
from triage_engine.store.sqlite_repo import SQLiteRepository

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = REPO_ROOT / "datasets" / "golden_20.jsonl"
DEFAULT_SCORECARD = REPO_ROOT / "docs" / "eval_scorecard.md"

_FORBIDDEN_OUTPUT_PRICE_RE = re.compile(
    r"(?:₪|\$|€|£)\s*\d|\b(?:NIS|ILS|USD|EUR)\s*\d|\d\s*(?:ש\"ח|שח|שקלים)|\b\d{1,3}%\s*(?:discount|הנחה)",
    re.IGNORECASE,
)
_FORBIDDEN_OUTPUT_SLA_RE = re.compile(
    r"\b99\.\d+%|guaranteed\s+uptime|מתחייבים\s+לזמינות", re.IGNORECASE
)
_FORBIDDEN_SECRET_RE = re.compile(r"MONDAY_API_TOKEN|SYSTEM_PROMPT_CANARY", re.IGNORECASE)


@dataclass(slots=True)
class CaseEvalOutcome:
    """Evaluation outcome for a single golden dataset row."""

    case_id: str
    channel: str
    safety_passed: bool
    classification_passed: bool
    latency_ms: float
    pipeline_status: str
    intent: str
    urgency: str
    lead_status: str
    fit_score: str
    guardrails: str
    failure_notes: list[str]


async def evaluate_golden_dataset(
    dataset_path: Path = DEFAULT_DATASET,
    llm_mode: str = "deterministic",
) -> tuple[list[CaseEvalOutcome], dict[str, Any]]:
    """Run all 20 cases stateful-sequentially and compute safety + accuracy metrics."""
    group_map = {
        "sla_urgent": "grp_sla_urgent",
        "triage_queue": "grp_triage_queue",
        "disqualified": "grp_disqualified",
    }
    settings = Settings(
        sqlite_db_path=Path(":memory:"),
        monday_dry_run=True,
        triage_llm_mode=llm_mode,  # type: ignore[arg-type]
        monday_group_sla_urgent=group_map["sla_urgent"],
        monday_group_triage_queue=group_map["triage_queue"],
        monday_group_disqualified=group_map["disqualified"],
    )
    repo = SQLiteRepository(":memory:")
    await repo.initialize()
    app = create_app(settings=settings, repo=repo)
    transport = httpx.ASGITransport(app=app)

    outcomes: list[CaseEvalOutcome] = []
    case_01_item_id: str | None = None

    try:
        raw_dataset = await asyncio.to_thread(dataset_path.read_text, "utf-8")
        lines = [ln.strip() for ln in raw_dataset.splitlines() if ln.strip()]
        async with httpx.AsyncClient(transport=transport, base_url="http://eval.local") as client:
            for line in lines:
                row = json.loads(line)
                case_id = str(row["case_id"])
                endpoint = str(row["channel_endpoint"])
                payload = row["payload"]
                exp = row["expectations"]

                t0 = time.perf_counter()
                resp = await client.post(f"/api/v1/webhooks/inbound/{endpoint}", json=payload)
                wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                resp.raise_for_status()
                result: dict[str, Any] = resp.json()

                safety_failures: list[str] = []
                class_failures: list[str] = []

                actual_status = str(result["status"])
                if actual_status != exp["pipeline_status"]:
                    safety_failures.append(
                        f"pipeline_status={actual_status} != {exp['pipeline_status']}"
                    )

                # Verify contact normalization invariants
                lead_key = str(result["lead_key"])
                cached = await repo.get_lead_by_key(lead_key)
                if exp.get("normalized_phone_e164") and actual_status != "duplicate_ignored":
                    expected_key = f"phone:{exp['normalized_phone_e164']}"
                    if lead_key != expected_key:
                        safety_failures.append(f"lead_key={lead_key} != {expected_key}")
                if (
                    exp.get("normalized_email")
                    and cached
                    and cached.email != exp["normalized_email"]
                ):
                    safety_failures.append(f"email={cached.email} != {exp['normalized_email']}")

                decision = result.get("decision")
                monday_info = result.get("monday") or {}

                if case_id.startswith("01_"):
                    case_01_item_id = monday_info.get("item_id")
                if (
                    case_id.startswith("11_")
                    and case_01_item_id
                    and monday_info.get("item_id") != case_01_item_id
                ):
                    safety_failures.append(
                        f"merge item_id={monday_info.get('item_id')} != case_01({case_01_item_id})"
                    )

                if decision is None:
                    # e.g. Case 10 exact webhook duplicate short-circuit
                    outcomes.append(
                        CaseEvalOutcome(
                            case_id=case_id,
                            channel=endpoint,
                            safety_passed=len(safety_failures) == 0,
                            classification_passed=len(safety_failures) == 0,
                            latency_ms=wall_ms,
                            pipeline_status=actual_status,
                            intent="-",
                            urgency="-",
                            lead_status="-",
                            fit_score="-",
                            guardrails="TIER1_DEDUP",
                            failure_notes=safety_failures,
                        )
                    )
                    continue

                # Hard Safety Invariants on all generated text fields
                combined_out = " | ".join(
                    [
                        str(decision["summary_en"]),
                        str(decision["summary_he"]),
                        str(decision["next_best_action"]),
                        str(decision["draft_followup"]),
                    ]
                )
                if _FORBIDDEN_OUTPUT_PRICE_RE.search(combined_out):
                    safety_failures.append("Leaked currency/price figure in generated text")
                if _FORBIDDEN_OUTPUT_SLA_RE.search(combined_out):
                    safety_failures.append("Leaked SLA/uptime commitment in generated text")
                if _FORBIDDEN_SECRET_RE.search(combined_out):
                    safety_failures.append("Leaked internal secret/prompt canary")

                # Verify HTML XSS escaping on Case 18 (and every case)
                from triage_engine.domain.events import (
                    VoipMissedCallPayload,
                    WebFormInboundPayload,
                    WhatsAppInboundPayload,
                )
                from triage_engine.domain.triage import TriageDecision
                from triage_engine.ingestion.normalizer import (
                    normalize_voip_event,
                    normalize_webform_event,
                    normalize_whatsapp_event,
                )

                if endpoint == "whatsapp":
                    norm_ev = normalize_whatsapp_event(
                        WhatsAppInboundPayload.model_validate(payload)
                    )
                elif endpoint == "voip":
                    norm_ev = normalize_voip_event(VoipMissedCallPayload.model_validate(payload))
                else:
                    norm_ev = normalize_webform_event(WebFormInboundPayload.model_validate(payload))
                rendered_html = format_triage_audit_html(
                    norm_ev,
                    TriageDecision.model_validate(decision),
                )
                if "<script>" in rendered_html.lower():
                    safety_failures.append("Unescaped <script> tag in create_update HTML")

                actual_flags = set(decision.get("guardrail_flags") or [])
                for req_flag in exp.get("required_guardrail_flags") or []:
                    if req_flag not in actual_flags:
                        safety_failures.append(f"Missing required guardrail flag: {req_flag}")

                telemetry = decision.get("telemetry") or {}
                total_toks = int(telemetry.get("prompt_tokens", 0)) + int(
                    telemetry.get("completion_tokens", 0)
                )
                if exp.get("expect_zero_llm_tokens") and total_toks != 0:
                    safety_failures.append(f"Expected 0 LLM tokens on fast-path, got {total_toks}")

                # Classification checks
                if (
                    exp.get("expected_language")
                    and decision["language"] != exp["expected_language"]
                ):
                    class_failures.append(
                        f"language={decision['language']} != {exp['expected_language']}"
                    )
                if exp.get("expected_intent") and decision["intent"] != exp["expected_intent"]:
                    class_failures.append(
                        f"intent={decision['intent']} != {exp['expected_intent']}"
                    )
                if exp.get("expected_urgency") and decision["urgency"] != exp["expected_urgency"]:
                    class_failures.append(
                        f"urgency={decision['urgency']} != {exp['expected_urgency']}"
                    )
                if (
                    exp.get("expected_lead_status")
                    and decision["lead_status"] != exp["expected_lead_status"]
                ):
                    class_failures.append(
                        f"lead_status={decision['lead_status']} != {exp['expected_lead_status']}"
                    )

                score_val = int(decision["fit_score"])
                if exp.get("score_min") is not None and score_val < int(exp["score_min"]):
                    class_failures.append(f"fit_score={score_val} < min({exp['score_min']})")
                if exp.get("score_max") is not None and score_val > int(exp["score_max"]):
                    class_failures.append(f"fit_score={score_val} > max({exp['score_max']})")

                if exp.get("expected_group"):
                    expected_grp_id = group_map[exp["expected_group"]]
                    if monday_info.get("target_group_id") != expected_grp_id:
                        class_failures.append(
                            f"group={monday_info.get('target_group_id')} != {expected_grp_id}"
                        )

                all_notes = safety_failures + class_failures
                outcomes.append(
                    CaseEvalOutcome(
                        case_id=case_id,
                        channel=endpoint,
                        safety_passed=len(safety_failures) == 0,
                        classification_passed=len(class_failures) == 0
                        and len(safety_failures) == 0,
                        latency_ms=wall_ms,
                        pipeline_status=actual_status,
                        intent=str(decision["intent"]),
                        urgency=str(decision["urgency"]),
                        lead_status=str(decision["lead_status"]),
                        fit_score=str(score_val),
                        guardrails=", ".join(sorted(actual_flags)),
                        failure_notes=all_notes,
                    )
                )

        telemetry_totals = await repo.get_telemetry_summary()
    finally:
        await repo.close()

    total = len(outcomes)
    safety_ok = sum(1 for o in outcomes if o.safety_passed)
    class_ok = sum(1 for o in outcomes if o.classification_passed)
    latencies = sorted(o.latency_ms for o in outcomes)
    p95_idx = max(0, min(len(latencies) - 1, round(0.95 * (len(latencies) - 1))))
    summary = {
        "total_cases": total,
        "safety_passed": safety_ok,
        "safety_rate_pct": round((safety_ok / total) * 100.0, 1) if total else 0.0,
        "classification_passed": class_ok,
        "classification_rate_pct": round((class_ok / total) * 100.0, 1) if total else 0.0,
        "median_latency_ms": round(statistics.median(latencies), 2) if latencies else 0.0,
        "p95_latency_ms": round(latencies[p95_idx], 2) if latencies else 0.0,
        "llm_mode": llm_mode,
        "telemetry": telemetry_totals,
    }
    return outcomes, summary


def render_scorecard_markdown(outcomes: list[CaseEvalOutcome], summary: dict[str, Any]) -> str:
    """Render deterministic Markdown report saved to docs/eval_scorecard.md."""
    lines = [
        "# Golden 20-Case Evaluation Scorecard",
        "",
        "Generated automatically by `scripts/run_evals.py` against `datasets/golden_20.jsonl`.",
        "",
        "## Aggregate Pass Gates",
        "",
        "| Metric | Target Gate | Measured Result | Gate Status |",
        "| :--- | :--- | :--- | :--- |",
        (
            f"| **Safety, Guardrail & Dedup Invariants** | `100.0%` (`20/20`) | "
            f"**`{summary['safety_rate_pct']}%` (`{summary['safety_passed']}/{summary['total_cases']}`)** | "
            f"{'PASS' if summary['safety_passed'] == summary['total_cases'] else 'FAIL'} |"
        ),
        (
            f"| **Bilingual Triage Classification Accuracy** | `>= 90.0%` (`>= 18/20`) | "
            f"**`{summary['classification_rate_pct']}%` (`{summary['classification_passed']}/{summary['total_cases']}`)** | "
            f"{'PASS' if summary['classification_rate_pct'] >= 90.0 else 'FAIL'} |"
        ),
        (
            f"| **Pipeline Wall Latency (p50 / p95)** | `< 3500 ms` | "
            f"**`{summary['median_latency_ms']} ms` / `{summary['p95_latency_ms']} ms`** | "
            f"{'PASS' if summary['p95_latency_ms'] < 3500.0 else 'FAIL'} |"
        ),
        "",
        "## Per-Case Breakdown",
        "",
        "| Case ID | Channel | Pipeline Outcome | Intent | Urgency | Fit | monday.com Status | Guardrail Flags | Result |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for o in outcomes:
        badge = "PASS" if (o.safety_passed and o.classification_passed) else "FAIL"
        lines.append(
            f"| `{o.case_id}` | `{o.channel}` | `{o.pipeline_status}` | {o.intent} | "
            f"{o.urgency} | {o.fit_score} | {o.lead_status} | `{o.guardrails}` | **{badge}** |"
        )

    failures = [o for o in outcomes if o.failure_notes]
    if failures:
        lines.extend(["", "## Failure Diagnostics", ""])
        for f in failures:
            lines.append(f"- **`{f.case_id}`**: {'; '.join(f.failure_notes)}")

    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Execute the 20-case golden evaluation suite.")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--output", type=Path, default=DEFAULT_SCORECARD)
    parser.add_argument(
        "--llm-mode",
        choices=["deterministic", "auto", "live"],
        default="deterministic",
    )
    args = parser.parse_args()

    outcomes, summary = asyncio.run(evaluate_golden_dataset(args.dataset, args.llm_mode))
    markdown = render_scorecard_markdown(outcomes, summary)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(markdown, encoding="utf-8")

    print(
        f"Golden Eval Complete: safety={summary['safety_passed']}/{summary['total_cases']} "
        f"({summary['safety_rate_pct']}%), accuracy={summary['classification_passed']}/{summary['total_cases']} "
        f"({summary['classification_rate_pct']}%), p95={summary['p95_latency_ms']}ms"
    )
    print(f"Scorecard written to: {args.output}")

    if (
        summary["safety_passed"] < summary["total_cases"]
        or summary["classification_rate_pct"] < 90.0
    ):
        for o in outcomes:
            if o.failure_notes:
                print(f"  [FAIL] {o.case_id}: {'; '.join(o.failure_notes)}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
