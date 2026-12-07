"""Parameterized GraphQL v2 queries and mutations for monday.com CRM."""

from __future__ import annotations

GET_BOARD_SCHEMA_QUERY = """
query GetBoardSchema($boardId: [ID!]!) {
  boards(ids: $boardId) {
    id
    name
    groups {
      id
      title
    }
    columns {
      id
      title
      type
      settings_str
    }
  }
}
"""

CREATE_GROUP_MUTATION = """
mutation CreateBoardGroup($boardId: ID!, $groupName: String!) {
  create_group(board_id: $boardId, group_name: $groupName) {
    id
    title
  }
}
"""

CREATE_COLUMN_MUTATION = """
mutation CreateBoardColumn(
  $boardId: ID!
  $title: String!
  $columnType: ColumnType!
  $defaults: JSON
) {
  create_column(
    board_id: $boardId
    title: $title
    column_type: $columnType
    defaults: $defaults
  ) {
    id
    title
    type
  }
}
"""

CREATE_STATUS_COLUMN_MUTATION = """
mutation CreateBoardStatusColumn(
  $boardId: ID!
  $title: String!
  $defaults: CreateStatusColumnSettingsInput
) {
  create_status_column(
    board_id: $boardId
    title: $title
    defaults: $defaults
  ) {
    id
    title
    type
  }
}
"""

FIND_LEAD_BY_KEY_QUERY = """
query FindLeadByKey($boardId: ID!, $columnId: String!, $leadKey: String!) {
  complexity {
    before
    query
    after
    reset_in_x_seconds
  }
  items_page_by_column_values(
    board_id: $boardId
    limit: 5
    columns: [{ column_id: $columnId, column_values: [$leadKey] }]
  ) {
    items {
      id
      name
      group {
        id
      }
      column_values(ids: [$columnId]) {
        id
        text
      }
    }
  }
}
"""

CREATE_LEAD_ITEM_MUTATION = """
mutation CreateLeadItem(
  $boardId: ID!
  $groupId: String!
  $itemName: String!
  $columnValues: JSON!
) {
  complexity {
    before
    query
    after
    reset_in_x_seconds
  }
  create_item(
    board_id: $boardId
    group_id: $groupId
    item_name: $itemName
    column_values: $columnValues
    create_labels_if_missing: false
  ) {
    id
    name
  }
}
"""

UPDATE_LEAD_COLUMNS_MUTATION = """
mutation UpdateLeadColumns(
  $boardId: ID!
  $itemId: ID!
  $columnValues: JSON!
) {
  complexity {
    before
    query
    after
    reset_in_x_seconds
  }
  change_multiple_column_values(
    board_id: $boardId
    item_id: $itemId
    column_values: $columnValues
    create_labels_if_missing: false
  ) {
    id
  }
}
"""

APPEND_AUDIT_UPDATE_MUTATION = """
mutation AppendAuditUpdate($itemId: ID!, $bodyHtml: String!) {
  create_update(item_id: $itemId, body: $bodyHtml) {
    id
    created_at
  }
}
"""

MOVE_ITEM_TO_GROUP_MUTATION = """
mutation MoveLeadToGroup($itemId: ID!, $groupId: String!) {
  move_item_to_group(item_id: $itemId, group_id: $groupId) {
    id
  }
}
"""

DELETE_ITEM_MUTATION = """
mutation DeleteLeadItem($itemId: ID!) {
  delete_item(item_id: $itemId) {
    id
  }
}
"""

REGISTER_STATUS_WEBHOOK_MUTATION = """
mutation RegisterStatusWebhook($boardId: ID!, $url: String!, $config: JSON!) {
  create_webhook(
    board_id: $boardId
    url: $url
    event: change_status_column_value
    config: $config
  ) {
    id
    board_id
  }
}
"""
