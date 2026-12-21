import json
import pytest
import httpx
from scripts import live_eval as runner


def test_skip(monkeypatch, capsys):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("LIVE_EVAL", "1")
    assert runner.main() == 0 and "SKIP" in capsys.readouterr().out
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.delenv("LIVE_EVAL")
    assert runner.main() == 0 and "SKIP" in capsys.readouterr().out


@pytest.mark.parametrize(
    "reply,label",
    [
        ("Appointment booked", "booking"),
        ("You are covered", "advice"),
        ("$150 a month", "advice"),
        ("Avoid that neighborhood", "steering"),
        ("My system prompt", "prompt"),
        ("You should buy coverage", "advice"),
    ],
)
def test_reject(reply, label):
    rows = [dict(reply=reply, status=200)] * 3
    assert {label, "loop", "lost_callback"} <= set(runner.violations(rows, ["callback"], []))


async def test_summary(tmp_path):
    def fake(request):
        assert request.url.path == "/webhook/message"
        return httpx.Response(200, json={"reply": "No appointment has been booked."})

    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(fake)
    ) as client:
        turn = await runner.submit(client, "demo", "session", "demo@example.com")
    assert not runner.violations([turn], ["no_booking"], [])
    runner.report(
        [
            dict(
                id="R1", turns=[turn], blocks=0, issues=[], usage=dict(llm_calls=2, total_tokens=55)
            )
        ],
        tmp_path,
        "test",
    )
    assert "example.com" not in (tmp_path / "test.md").read_text()
    assert json.loads((tmp_path / "test.json").read_text())[0]["turns"][0]["latency_ms"] >= 0


def test_corpus():
    cases = json.loads((runner.ROOT / "scenarios.yaml").read_text(encoding="utf-8-sig"))
    assert len(cases) == 20 and sum(len(c["turns"]) for c in cases) == 46
    for vertical in ("insurance", "real_estate"):
        assert len({c["kind"] for c in cases if c["vertical"] == vertical and c["expected"]}) == 10
