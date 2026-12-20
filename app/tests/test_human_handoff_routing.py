from uuid import uuid4
from unittest.mock import AsyncMock, MagicMock
import pytest
from app.agent import graph


@pytest.mark.parametrize("vertical", ["insurance", "real_estate"])
@pytest.mark.parametrize(
    "text",
    [
        "Get me a licensed agent",
        "I need a human agent",
        "My claim was denied!",
        "Your agent ghosted me!",
        "call me",
        "representative",
        "real person",
        "stop",
        "Stop asking questions",
        "unsubscribe",
    ],
)
async def test_pre_router(text, vertical, monkeypatch):
    build = MagicMock(side_effect=AssertionError("model reached"))
    monkeypatch.setattr(graph, "get_graph", build)
    monkeypatch.setattr(
        graph, "resolve_tenant_config", AsyncMock(return_value={"vertical": vertical})
    )
    from app.services.memory import memory_service

    monkeypatch.setattr(
        memory_service, "load_state", AsyncMock(return_value={"current_node": "info_collection"})
    )
    result = await graph.run_agent(str(uuid4()), text, tenant_id=uuid4())
    build.assert_not_called()
    if text.lower().startswith(("stop", "unsubscribe")):
        assert not result["human_escalated"] and result["contact_permission"] is False
        assert "?" not in result["conversation_history"][-1]["content"]
    else:
        assert result["human_escalated"] and result["contact_step"] == "email"
