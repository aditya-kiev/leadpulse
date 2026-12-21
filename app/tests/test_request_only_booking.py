from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage
from sqlalchemy import delete
from app.agent.nodes.meeting_booking import create_meeting_booking_node, REQUEST_ONLY
from app.agent.tools.calendar import (
    record_external_event,
    get_available_slots,
    create_single_use_scheduling_link,
)
from app.database.models import LeadConversation
from app.database.crud import get_conversation
from app.services.memory import memory_service
from app.services.notifications import notify_tenant
from app.config.settings import settings
from app.tests.test_persistence import pg_session_factory as pg_session_factory


@pytest.mark.parametrize("vertical", ["insurance", "real_estate"])
@pytest.mark.parametrize("message", ["yes", "do not book", "2027-01-10", "sure"])
@pytest.mark.parametrize("node", ["qualification", "meeting_booking"])
async def test_request_only(vertical, message, node):
    state = {
        "messages": [HumanMessage(content=message)],
        "vertical": vertical,
        "current_node": node,
        "booking_confirmed": True,
    }
    model = AsyncMock()
    with patch(
        "app.agent.nodes.meeting_booking.get_available_slots", side_effect=TimeoutError
    ) as slots:
        response = await create_meeting_booking_node(model)(state)
        slots.assert_not_called()
        model.ainvoke.assert_not_called()
    assert response["meeting_time"] is None and not response["booking_confirmed"]
    assert response["meeting_status"] == "requested"
    assert response["conversation_history"][-1]["content"] == REQUEST_ONLY
    with patch("app.services.notifications.send_email") as send:
        await notify_tenant(uuid4(), {**response, "booking_confirmed": True})
        send.assert_not_called()


async def test_demo_is_explicit(monkeypatch):
    monkeypatch.setattr(settings, "calendly_api_key", "")
    assert await get_available_slots() == []
    assert (await create_single_use_scheduling_link())["status"] == "unavailable"
    monkeypatch.setattr(settings, "demo_mode", True)
    result = await create_meeting_booking_node(None)({})
    assert result["meeting_status"] == "demo_only"
    assert "Demo only" in result["messages"][0].content
    assert not result["booking_confirmed"]


async def test_provider_failure(monkeypatch):
    provider = AsyncMock()
    assert not await record_external_event("s", uuid4(), provider)
    provider.confirmed_event.assert_not_called()
    monkeypatch.setattr(settings, "calendly_enabled", True)
    provider.confirmed_event.side_effect = [TimeoutError(), {}, {"id": "  "}]
    for _ in range(3):
        assert not await record_external_event("s", uuid4(), provider)


async def test_legacy_confirmation_preserved_but_not_trusted(pg_session_factory):
    sid = str(uuid4())
    async with pg_session_factory.begin() as db:
        db.add(LeadConversation(session_id=sid, booking_confirmed=True))
    try:
        with patch("app.services.memory.async_session_factory", pg_session_factory):
            loaded = await memory_service.load_state(sid)
            assert not loaded["booking_confirmed"]
            await memory_service.save_state(sid, {**loaded, "meeting_status": "requested"})
        async with pg_session_factory() as db:
            row = await get_conversation(db, sid)
            assert row.booking_confirmed and row.meeting_status == "none"
            assert row.provider_event_id is None
    finally:
        async with pg_session_factory.begin() as db:
            await db.execute(delete(LeadConversation).where(LeadConversation.session_id == sid))
