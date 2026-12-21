import asyncio
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import delete
from app.agent import gemini, graph
from app.config.settings import settings
from app.tests.test_real_infra import live_stack as live_stack
from app.database.models import UsageLog
from app.database import crud


def test_tariff(monkeypatch):
    assert gemini.estimate_gemini_cost(1000, 500) == pytest.approx(0.00155)
    monkeypatch.setattr(settings, "gemini_input_per_million", 1)
    assert gemini.estimate_gemini_cost(1000000, 0) == 1


@pytest.mark.real_infra
async def test_aggregate_and_cap(live_stack, monkeypatch):
    _, (a, b), factory, redis = live_stack
    async with factory.begin() as db:
        a.daily_llm_call_cap = 2
        a.daily_message_cap = 1
        db.add(a)
    monkeypatch.setattr(crud, "async_session_factory", factory)
    monkeypatch.setattr(gemini, "_acquire_rate_limit", AsyncMock())
    monkeypatch.setattr(
        "app.services.notifications.get_org_admin_email", AsyncMock(return_value="fake@example.com")
    )
    send = AsyncMock()
    monkeypatch.setattr("app.agent.tools.email.send_email", send)
    turn = await gemini.begin_turn(a.id)
    vendor = AsyncMock()
    vendor.ainvoke.side_effect = [
        SimpleNamespace(
            response_metadata={
                "usage_metadata": {
                    "prompt_token_count": 100,
                    "candidates_token_count": 20,
                    "thoughts_token_count": 10,
                }
            }
        ),
        SimpleNamespace(
            usage_metadata={
                "input_tokens": 200,
                "output_tokens": 40,
                "output_token_details": {"reasoning": 20},
            }
        ),
    ]
    provider = gemini.GeminiProvider(vendor, tenant_id=a.id)
    await asyncio.gather(provider.generate([]), provider.generate([]))
    assert turn.totals == dict(
        calls=2, prompt_token_count=300, candidates_token_count=70, total_token_count=370
    )
    with pytest.raises(gemini.DailyLimit):
        await provider.generate([])
    with pytest.raises(gemini.DailyLimit):
        await gemini.begin_turn(a.id)
    send.assert_awaited_once()
    sid = str(uuid4())
    try:
        for _ in range(2):
            await graph._record_turn(turn.totals, a.id, sid)
        async with factory() as db:
            saved = await crud.conversation_usage(db, a.id, sid)
            assert saved["total_tokens"] == 740 and saved["llm_calls"] == 4
            assert (await crud.conversation_usage(db, b.id, sid))["llm_calls"] == 0
    finally:
        async with factory.begin() as db:
            await db.execute(delete(UsageLog).where(UsageLog.session_id == sid))


@pytest.mark.real_infra
async def test_shared_cap(live_stack, monkeypatch):
    _, (a, b), _, redis = live_stack
    monkeypatch.setattr(settings, "platform_daily_llm_call_cap", 1)
    monkeypatch.setattr(
        "app.services.notifications.get_org_admin_email", AsyncMock(return_value=None)
    )
    original = gemini._RESERVE
    namespace = uuid4().hex
    monkeypatch.setattr(
        gemini, "_RESERVE", f'for i,k in ipairs(KEYS) do KEYS[i]="{namespace}:"..k end\n' + original
    )
    await gemini.reserve(await gemini.begin_turn(a.id), "calls", True)
    with pytest.raises(gemini.DailyLimit):
        await gemini.reserve(await gemini.begin_turn(b.id), "calls", True)
