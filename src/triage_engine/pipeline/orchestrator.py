"""Idempotent pipeline orchestrator connecting ingestion, guardrails, AI router, and monday.com."""

from __future__ import annotations

import logging
from typing import Literal

from pydantic import BaseModel

from triage_engine.ai.router import LLMRouter
from triage_engine.config import Settings
from triage_engine.domain.events import NormalizedInboundEvent
from triage_engine.domain.monday_models import MondayUpsertResult
from triage_engine.domain.triage import GuardrailFlag, TriageDecision, UrgencyTier
from triage_engine.guardrails.pre_filter import run_pre_filter
from triage_engine.monday.client import MondayClient, MondaySchemaError
from triage_engine.monday.html_formatter import format_triage_audit_html
from triage_engine.monday.serializer import resolve_target_group_id
from triage_engine.store.sqlite_repo import SQLiteRepository

logger = logging.getLogger(__name__)


class PipelineResult(BaseModel):
    """Structured outcome returned by TriageOrchestrator.process()."""

    status: Literal[
        "processed_new",
        "processed_merged",
        "duplicate_ignored",
        "suppressed_dnc",
        "dead_lettered",
    ]
    event_id: str
    lead_key: str
    decision: TriageDecision | None = None
    monday: MondayUpsertResult | None = None
    error_detail: str | None = None


class TriageOrchestrator:
    """Coordinates two-tier deduplication, guardrailed AI triage, and monday.com CRM upsert."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: SQLiteRepository,
        llm_router: LLMRouter,
        monday_client: MondayClient,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._llm = llm_router
        self._monday = monday_client

    async def process(self, event: NormalizedInboundEvent) -> PipelineResult:
        """Process a normalized inbound event idempotently end-to-end."""
        lead_key = event.contact.lead_key

        # Tier-1 Event-Level Idempotency Shield (prevents duplicate webhook retries in <2ms)
        claimed = await self._repo.try_claim_event(
            event.event_id,
            lead_key,
            event.channel.value,
        )
        if not claimed:
            logger.info("Duplicate event_id=%s short-circuited at Tier-1 shield", event.event_id)
            return PipelineResult(
                status="duplicate_ignored",
                event_id=event.event_id,
                lead_key=lead_key,
            )

        # Acquire per-prospect lock so multi-channel bursts for the same phone/email serialize cleanly
        try:
            async with self._repo.lead_locks.get(lead_key):
                # Check DNC / Disqualified suppression table before spending LLM tokens
                if await self._repo.is_suppressed(lead_key):
                    await self._repo.mark_event_completed(event.event_id, "SUPPRESSED_DNC")
                    logger.info(
                        "Suppressed lead_key=%s skipped (previously Disqualified)", lead_key
                    )
                    return PipelineResult(
                        status="suppressed_dnc",
                        event_id=event.event_id,
                        lead_key=lead_key,
                    )

                # Run Pre-LLM Gate (zero-LLM fast path + prompt-injection / pricing-bait inspection)
                pre = run_pre_filter(event)
                if pre.fast_path_decision is not None:
                    decision = pre.fast_path_decision
                else:
                    decision = await self._llm.triage(event, pre.detected_flags)

                await self._repo.record_telemetry(event.event_id, decision.telemetry)

                try:
                    monday_res = await self._sync_to_monday(event, decision)
                except MondaySchemaError as exc:
                    logger.error(
                        "Non-retryable MondaySchemaError on event %s: %s", event.event_id, exc
                    )
                    await self._repo.record_dead_letter(
                        event.event_id,
                        type(exc).__name__,
                        str(exc),
                        event.raw_payload_json,
                    )
                    await self._repo.mark_event_completed(event.event_id, "DEAD_LETTER")
                    return PipelineResult(
                        status="dead_lettered",
                        event_id=event.event_id,
                        lead_key=lead_key,
                        decision=decision,
                        error_detail=str(exc),
                    )

                await self._repo.mark_event_completed(
                    event.event_id,
                    "COMPLETED",
                    monday_item_id=monday_res.item_id,
                )

                return PipelineResult(
                    status="processed_merged" if monday_res.merged_existing else "processed_new",
                    event_id=event.event_id,
                    lead_key=lead_key,
                    decision=decision,
                    monday=monday_res,
                )
        except Exception:
            # Release IN_PROGRESS claim on retryable/unexpected failures so webhook retries succeed
            await self._repo.release_event_claim(event.event_id)
            raise

    async def _sync_to_monday(
        self,
        event: NormalizedInboundEvent,
        decision: TriageDecision,
    ) -> MondayUpsertResult:
        lead_key = event.contact.lead_key
        target_group_id = resolve_target_group_id(self._settings, decision)

        # Tier-2 Entity Lookup: check SQLite cache first (defeats monday 1-3s search index lag),
        # then fall back to monday.com GraphQL items_page_by_column_values
        cached = await self._repo.get_lead_by_key(lead_key)
        existing_item_id: str | None = cached.monday_item_id if cached else None
        existing_group_id: str | None = None

        if existing_item_id is None:
            remote_item = await self._monday.find_item_by_lead_key(lead_key)
            if remote_item is not None:
                existing_item_id = remote_item.id
                existing_group_id = remote_item.group_id

        if existing_item_id is not None:
            if GuardrailFlag.DEDUP_MERGED not in decision.guardrail_flags:
                merged_flags: list[GuardrailFlag] = [
                    f for f in decision.guardrail_flags if f != GuardrailFlag.NONE
                ]
                merged_flags.append(GuardrailFlag.DEDUP_MERGED)
                decision.guardrail_flags = merged_flags

            if cached is not None and cached.last_fit_score > decision.fit_score:
                decision.fit_score = cached.last_fit_score

            item_id = await self._monday.update_lead_item(existing_item_id, event, decision)
            await self._repo.upsert_lead_mapping(
                lead_key=lead_key,
                monday_item_id=item_id,
                display_name=event.contact.display_name,
                urgency=decision.urgency.value,
                fit_score=decision.fit_score,
                draft_followup=decision.draft_followup,
                phone_e164=event.contact.phone_e164,
                email=event.contact.email,
            )
            if (
                decision.urgency == UrgencyTier.P1_IMMEDIATE
                and existing_group_id != self._settings.monday_group_sla_urgent
            ):
                await self._monday.move_item_to_group(
                    item_id, self._settings.monday_group_sla_urgent
                )
                target_group_id = self._settings.monday_group_sla_urgent

            audit_html = format_triage_audit_html(event, decision, is_merged_followup=True)
            update_id = await self._monday.append_audit_update(item_id, audit_html)
            return MondayUpsertResult(
                item_id=item_id,
                created_new=False,
                merged_existing=True,
                target_group_id=target_group_id,
                update_id=update_id,
                complexity=self._monday.last_complexity,
                dry_run=not self._monday.is_live,
            )

        item_id = await self._monday.create_lead_item(target_group_id, event, decision)
        # Cache lead_key -> item_id immediately after create_item so a transient failure during
        # append_audit_update causes the retry to merge cleanly instead of creating a duplicate item.
        await self._repo.upsert_lead_mapping(
            lead_key=lead_key,
            monday_item_id=item_id,
            display_name=event.contact.display_name,
            urgency=decision.urgency.value,
            fit_score=decision.fit_score,
            draft_followup=decision.draft_followup,
            phone_e164=event.contact.phone_e164,
            email=event.contact.email,
        )
        audit_html = format_triage_audit_html(event, decision, is_merged_followup=False)
        update_id = await self._monday.append_audit_update(item_id, audit_html)
        return MondayUpsertResult(
            item_id=item_id,
            created_new=True,
            merged_existing=False,
            target_group_id=target_group_id,
            update_id=update_id,
            complexity=self._monday.last_complexity,
            dry_run=not self._monday.is_live,
        )
