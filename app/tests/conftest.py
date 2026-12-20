import contextlib
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

os.environ["GEMINI_API_KEY"] = "test-fake-key"
os.environ["LANGSMITH_API_KEY"] = "ls-test-fake"
os.environ["JWT_SECRET_KEY"] = "test-jwt-secret-key-for-testing"
os.environ["API_KEY"] = "test-master-api-key"
os.environ["DEMO_TOKEN_SECRET"] = "test-demo-token-secret-32-chars!!"

# Import AFTER the env overrides above: importing app.agent.graph pulls in
# app.config.settings, whose .env values must not win over the test env.
import app.agent.graph as graph_module


@pytest.fixture(autouse=True)
def mock_openai():
    mock_instance = MagicMock()
    mock_response = MagicMock()
    mock_response.content = "This is a mock response from the AI assistant."
    mock_instance.ainvoke = AsyncMock(return_value=mock_response)

    with patch("langchain_google_genai.ChatGoogleGenerativeAI", return_value=mock_instance):
        yield


@pytest.fixture(autouse=True)
def mock_db_session(request):
    if request.node.get_closest_marker("real_infra"):
        yield
        return
    with patch("app.database.session.async_session_factory") as factory:
        session = MagicMock(spec=AsyncSession)
        session.execute.return_value = MagicMock()
        session.execute.return_value.first.return_value = None
        factory.return_value.__aenter__.return_value = session
        yield


@pytest.fixture(autouse=True)
def mock_settings_auth_disabled(request):
    """By default, run tests with auth_enabled=False for backward compat."""
    with patch(
        "app.config.settings.settings.auth_enabled",
        bool(request.node.get_closest_marker("real_infra")),
    ):
        yield


@pytest.fixture(autouse=True)
def mock_new_route_rate_limits_disabled(request):
    """Zero the newer route rate limits by default so pre-existing tests
    that POST /auth/register or /demo/token many times from one IP are never
    throttled. Tests exercising a limiter opt in by patching the specific
    setting inside their own context."""
    if request.node.get_closest_marker("real_infra"):
        yield
        return
    limits = (
        "register_rpm_limit",
        "reset_password_rpm_limit",
        "refresh_rpm_limit",
        "demo_token_mint_rpm_limit",
    )
    with contextlib.ExitStack() as stack:
        for name in limits:
            stack.enter_context(patch(f"app.config.settings.settings.{name}", 0))
        yield


@pytest.fixture(autouse=True)
def reset_graph_module_caches():
    """Reset graph module-level caches around every test.

    ``get_graph`` caches the platform singleton in ``_agent_graph`` and
    per-tenant graphs in ``_tenant_graphs``/``_tenant_graph_keys``.  Without a
    reset, a graph built under one test's mocks leaks into later tests, and a
    tenant request can be served a stale platform graph built before tenant
    keys/configs existed.
    """

    def _reset():
        graph_module._agent_graph = None
        graph_module._tenant_graphs = {}
        graph_module._tenant_graph_keys = {}

    _reset()
    yield
    _reset()


@pytest.fixture
async def webhook_db(monkeypatch):
    """Supply the memory service with an engine owned by this test event loop."""
    import os
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

    engine = create_async_engine(os.environ["TEST_DATABASE_URL"], hide_parameters=True)
    monkeypatch.setattr(
        "app.services.memory.async_session_factory",
        async_sessionmaker(engine, expire_on_commit=False),
    )
    try:
        yield
    finally:
        await engine.dispose()
