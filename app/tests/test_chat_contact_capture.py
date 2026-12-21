import logging
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.agent import graph
from app.database.models import CallbackRequest
from app.services.memory import memory_service
from app.tests.test_real_infra import live_stack as live_stack

pytestmark = pytest.mark.real_infra


@pytest.fixture(params=["insurance", "real_estate"])
async def chat(request, live_stack, monkeypatch):
    _, (org, _), factory, _ = live_stack
    sid = str(uuid4())
    model = MagicMock()
    model.checkpointer = None

    async def invoke(state, config):
        assert "@" not in str(state)
        return dict(state, current_node="info_collection", budget=180, timeline="ASAP")

    model.ainvoke = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(graph, "get_graph", lambda *a, **kw: model)
    monkeypatch.setattr(
        graph,
        "resolve_tenant_config",
        AsyncMock(return_value={"vertical": request.param, "business_name": "Example"}),
    )
    crm = AsyncMock()
    monkeypatch.setattr("app.agent.nodes.end_conversation.update_crm", crm)

    async def turn(text):
        result = await graph.run_agent(sid, text, tenant_id=org.id)
        await memory_service.save_state(sid, result, tenant_id=org.id)
        return result

    yield turn, factory, sid, model, crm


async def test_out_of_order_and_restart(chat, caplog):
    turn, factory, sid, model, crm = chat
    email = "casey@example.com"
    with caplog.at_level(logging.INFO):
        await turn("$180 monthly, ASAP, auto")
        result = await turn(email + " +12025550147")
        assert result["budget"] == 180
        assert "May Example's team email you about this? yes/no" in str(
            result["conversation_history"]
        )
        assert email not in str(result["conversation_history"])
        async with factory() as db:
            assert not await db.scalar(
                select(CallbackRequest).where(CallbackRequest.session_id == sid)
            )
        await factory.kw["bind"].dispose()
        assert (await turn("yes"))["contact_permission"] is True
        await turn("yes")
    assert email not in caplog.text and "2025550147" not in caplog.text
    model.ainvoke.assert_awaited_once()
    crm.assert_awaited_once()
    assert crm.await_args.args[1]["contact_email"] == email
    async with factory() as db:
        row = (
            await db.scalars(select(CallbackRequest).where(CallbackRequest.session_id == sid))
        ).one()
        assert str(row.request_id) == sid and row.email == email and row.phone == "+12025550147"


async def test_decline(chat):
    turn, factory, sid, model, crm = chat
    await turn("casey@example.com")
    result = await turn("no")
    assert result["contact_permission"] is False and result["contact_email"] is None
    assert "website" in result["conversation_history"][-1]["content"]
    model.ainvoke.assert_not_awaited()
    crm.assert_not_awaited()
    async with factory() as db:
        assert not await db.scalar(select(CallbackRequest).where(CallbackRequest.session_id == sid))


async def test_two_retries_then_stop(chat):
    turn, _, _, model, crm = chat
    for _ in range(2):
        assert (await turn("invalid@"))["contact_step"] == "email"
    assert (await turn("invalid@"))["contact_step"] == "done"
    model.ainvoke.assert_not_awaited()
    crm.assert_not_awaited()
