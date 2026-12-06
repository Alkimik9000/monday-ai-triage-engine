"""monday.com GraphQL v2 and incoming webhook payload models."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class MondayChallengePayload(BaseModel):
    """Initial URL verification handshake sent by monday.com when registering a webhook."""

    challenge: str


class MondayStatusLabelInfo(BaseModel):
    """Nested label metadata inside a monday.com Status ('color') webhook event."""

    model_config = ConfigDict(extra="ignore")

    index: int | None = None
    text: str | None = None
    is_done: bool | None = None


class MondayStatusColumnValue(BaseModel):
    """Column value wrapper in monday.com status-change webhooks."""

    model_config = ConfigDict(extra="ignore")

    label: MondayStatusLabelInfo | None = None
    changed_at: str | None = None


class MondayWebhookEvent(BaseModel):
    """Event object delivered by monday.com on change_status_column_value."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    user_id: int | None = Field(default=None, alias="userId")
    board_id: int = Field(alias="boardId")
    group_id: str | None = Field(default=None, alias="groupId")
    pulse_id: int = Field(alias="pulseId")
    pulse_name: str = Field(default="", alias="pulseName")
    column_id: str = Field(default="", alias="columnId")
    column_type: str = Field(default="", alias="columnType")
    value: MondayStatusColumnValue | None = None
    previous_value: MondayStatusColumnValue | None = Field(default=None, alias="previousValue")
    trigger_uuid: str = Field(default="", alias="triggerUuid")
    trigger_time: str | None = Field(default=None, alias="triggerTime")
    type: str = ""


class MondayWebhookEnvelope(BaseModel):
    """Top-level monday.com event webhook envelope."""

    model_config = ConfigDict(extra="ignore")

    event: MondayWebhookEvent


class MondayComplexityInfo(BaseModel):
    """monday.com GraphQL API complexity budget telemetry."""

    before: int | None = None
    query: int | None = None
    after: int | None = None
    reset_in_x_seconds: int | None = None


class MondayBoardItemRef(BaseModel):
    """Minimal item reference returned by items_page_by_column_values."""

    id: str
    name: str
    group_id: str | None = None


class MondayUpsertResult(BaseModel):
    """Outcome of an idempotent CRM upsert operation."""

    item_id: str
    created_new: bool
    merged_existing: bool
    target_group_id: str
    update_id: str | None = None
    complexity: MondayComplexityInfo = Field(default_factory=MondayComplexityInfo)
    dry_run: bool = False
