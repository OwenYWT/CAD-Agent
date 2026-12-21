"""Stable workflow payload decoding."""
from __future__ import annotations
from typing import Any
from uuid import UUID
from app.models.workflow_requests import (McadAgentWorkflowV2Request)

def payload_uuid(payload: dict[str, Any], key: str) -> UUID:
    return UUID(str(payload[key]))


def agent_v2_request(payload: dict[str, Any]) -> McadAgentWorkflowV2Request:
    fields = McadAgentWorkflowV2Request.model_fields
    return McadAgentWorkflowV2Request.model_validate(
        {key: payload[key] for key in fields if key in payload}
    )


# Older handlers still import these names.
_uuid = payload_uuid
_agent_v2_request = agent_v2_request
