"""Deterministic downstream dispatcher for monday.com Status changes ('Send Follow-Up', 'Disqualified')."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Literal

import httpx
from pydantic import BaseModel

from triage_engine.config import Settings
from triage_engine.domain.monday_models import MondayWebhookEvent
from triage_engine.domain.triage import LeadStatusLabel
from triage_engine.monday.client import MondayClient
from triage_engine.monday.html_formatter import format_hitl_confirmation_html
from triage_engine.store.sqlite_repo import SQLiteRepository

logger = logging.getLogger(__name__)

# Strict status partition: ONLY human-triggered terminal/action statuses fire downstream work.
# Bot-written triage statuses ('New - AI Triaged', 'Hot - Call Now', 'Needs Human Pricing')
# are explicitly ignored to guarantee zero infinite webhook ping-pong loops.
HUMAN_TRIGGER_STATUSES = frozenset(
    {
        LeadStatusLabel.SEND_FOLLOW_UP.value,
        LeadStatusLabel.DISQUALIFIED.value,
    }
)


class HITLDispatchResult(BaseModel):
    """Result of processing an incoming monday.com status-change webhook."""

    status: Literal[
        "followup_dispatched",
        "lead_disqualified",
        "ignored_non_trigger_status",
        "ignored_no_op_transition",
        "duplicate_trigger_ignored",
    ]
    item_id: str
    new_status: str
    trigger_uuid: str
    outbox_id: int | None = None
    delivery_status: str | None = None
    audit_update_id: str | None = None


class HITLDispatcher:
    """Executes loop-safe downstream actions when a rep changes Lead Status in monday.com."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: SQLiteRepository,
        monday_client: MondayClient,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._monday = monday_client
        self._external_client = http_client

    async def handle_event(self, event: MondayWebhookEvent) -> HITLDispatchResult:
        """Validate loop guards, deduplicate triggerUuid, and execute HITL side-effects."""
        item_id = str(event.pulse_id)
        new_label = (
            (event.value.label.text or "").strip() if event.value and event.value.label else ""
        )
        prev_label = (
            (event.previous_value.label.text or "").strip()
            if event.previous_value and event.previous_value.label
            else ""
        )
        trigger_uuid = event.trigger_uuid or f"synthetic_{item_id}_{new_label}"

        # Guard 1: Ignore no-op same-status transitions
        if new_label and new_label == prev_label:
            return HITLDispatchResult(
                status="ignored_no_op_transition",
                item_id=item_id,
                new_status=new_label,
                trigger_uuid=trigger_uuid,
            )

        # Guard 2: Strict Status-Partition Loop Guard (never fire on bot-assigned statuses)
        if new_label not in HUMAN_TRIGGER_STATUSES:
            return HITLDispatchResult(
                status="ignored_non_trigger_status",
                item_id=item_id,
                new_status=new_label,
                trigger_uuid=trigger_uuid,
            )

        # Guard 3: Trigger UUID Idempotency (monday retries webhooks on transient network hiccups)
        claimed = await self._repo.try_claim_webhook_trigger(trigger_uuid, item_id, new_label)
        if not claimed:
            logger.info("Duplicate monday triggerUuid=%s ignored", trigger_uuid)
            return HITLDispatchResult(
                status="duplicate_trigger_ignored",
                item_id=item_id,
                new_status=new_label,
                trigger_uuid=trigger_uuid,
            )

        cached = await self._repo.get_lead_by_item_id(item_id)

        if new_label == LeadStatusLabel.SEND_FOLLOW_UP.value:
            return await self._dispatch_followup(event, item_id, trigger_uuid, cached)

        return await self._dispatch_disqualification(event, item_id, trigger_uuid, cached)

    async def _dispatch_followup(
        self,
        event: MondayWebhookEvent,
        item_id: str,
        trigger_uuid: str,
        cached: object | None,
    ) -> HITLDispatchResult:
        from triage_engine.store.sqlite_repo import CachedLeadRecord

        lead_rec = cached if isinstance(cached, CachedLeadRecord) else None
        if lead_rec and lead_rec.phone_e164:
            channel = "WhatsApp"
            recipient = lead_rec.phone_e164
        elif lead_rec and lead_rec.email:
            channel = "Email"
            recipient = lead_rec.email
        else:
            channel = "WhatsApp"
            recipient = event.pulse_name or f"item:{item_id}"

        message_body = (
            lead_rec.draft_followup
            if lead_rec and lead_rec.draft_followup
            else f"שלום {event.pulse_name or ''}, בהמשך לפנייתך נשמח לתאם שיחה קצרה היום."
        )
        lead_key = lead_rec.lead_key if lead_rec else None

        outbox_entry = await self._repo.enqueue_hitl_outbox(
            item_id=item_id,
            lead_key=lead_key,
            channel=channel,
            recipient=recipient,
            message_body=message_body,
        )
        delivery_status = await self._deliver_outbox_webhook(
            outbox_id=outbox_entry.id,
            item_id=item_id,
            lead_key=lead_key,
            channel=channel,
            recipient=recipient,
            message_body=message_body,
            trigger_uuid=trigger_uuid,
        )
        if delivery_status != outbox_entry.delivery_status:
            await self._repo.update_outbox_delivery_status(outbox_entry.id, delivery_status)

        confirmation_html = format_hitl_confirmation_html(
            action_badge=f"✅ Automated {channel} Follow-Up Dispatched",
            detail_en=(
                f"Rep triggered 'Send Follow-Up'. Dispatched approved message to {recipient} "
                f"(Outbox #{outbox_entry.id}, status={delivery_status})."
            ),
            detail_he=(
                f"נציג אישר שליחת המשך טיפול ('Send Follow-Up'). ההודעה נשלחה אל {recipient} "
                f"(מזהה שליחה #{outbox_entry.id}, סטטוס={delivery_status})."
            ),
            trigger_uuid=trigger_uuid,
        )
        upd_id = await self._monday.append_audit_update(item_id, confirmation_html)

        return HITLDispatchResult(
            status="followup_dispatched",
            item_id=item_id,
            new_status=LeadStatusLabel.SEND_FOLLOW_UP.value,
            trigger_uuid=trigger_uuid,
            outbox_id=outbox_entry.id,
            delivery_status=delivery_status,
            audit_update_id=upd_id,
        )

    async def _deliver_outbox_webhook(
        self,
        *,
        outbox_id: int,
        item_id: str,
        lead_key: str | None,
        channel: str,
        recipient: str,
        message_body: str,
        trigger_uuid: str,
    ) -> str:
        """Optionally POST approved follow-up to an external delivery bridge (WhatsApp/SMTP)."""
        target_url = self._settings.outbox_webhook_url.strip()
        if not target_url:
            return "queued_local"

        payload_bytes = json.dumps(
            {
                "outbox_id": outbox_id,
                "item_id": item_id,
                "lead_key": lead_key,
                "channel": channel,
                "recipient": recipient,
                "message_body": message_body,
                "trigger_uuid": trigger_uuid,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        headers: dict[str, str] = {"Content-Type": "application/json"}
        secret = self._settings.outbox_webhook_secret.strip()
        if secret:
            headers["X-Webhook-Secret"] = secret
            headers["X-Hub-Signature-256"] = (
                "sha256="
                + hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
            )

        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(
            timeout=self._settings.outbox_timeout_seconds
        )
        try:
            resp = await client.post(target_url, content=payload_bytes, headers=headers)
            resp.raise_for_status()
            return "delivered"
        except httpx.HTTPError as exc:
            logger.error("Outbox webhook delivery failed for outbox_id=%d: %s", outbox_id, exc)
            return "delivery_failed"
        finally:
            if owns_client:
                await client.aclose()

    async def _dispatch_disqualification(
        self,
        event: MondayWebhookEvent,
        item_id: str,
        trigger_uuid: str,
        cached: object | None,
    ) -> HITLDispatchResult:
        from triage_engine.store.sqlite_repo import CachedLeadRecord

        lead_rec = cached if isinstance(cached, CachedLeadRecord) else None
        lead_key = lead_rec.lead_key if lead_rec else f"item:{item_id}"

        await self._repo.suppress_lead(
            lead_key=lead_key,
            monday_item_id=item_id,
            reason="Human rep set Lead Status to Disqualified in monday.com UI",
        )
        await self._monday.move_item_to_group(item_id, self._settings.monday_group_disqualified)

        confirmation_html = format_hitl_confirmation_html(
            action_badge="🛑 Lead Disqualified & Added to Suppression List",
            detail_en=(
                f"Lead ({lead_key}) marked Disqualified by rep, moved to Hold group, "
                "and suppressed from future LLM triage."
            ),
            detail_he=(
                f"הליד ({lead_key}) סומן כלא רלוונטי (Disqualified), הועבר לקבוצת ארכיון "
                "והוסף לרשימת חסימה למניעת הקפצה חוזרת."
            ),
            trigger_uuid=trigger_uuid,
        )
        upd_id = await self._monday.append_audit_update(item_id, confirmation_html)

        return HITLDispatchResult(
            status="lead_disqualified",
            item_id=item_id,
            new_status=LeadStatusLabel.DISQUALIFIED.value,
            trigger_uuid=trigger_uuid,
            audit_update_id=upd_id,
        )
