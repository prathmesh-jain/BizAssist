"""Fewer model round trips: one tool search per agent, planner hands its tools to the executor,
no reasoning on routing-style calls for models that allow it, no memory search for small talk."""
import json

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

pytestmark = pytest.mark.no_db


def _search_round(agent: str, call_id: str) -> list:
    call = AIMessage(content="", tool_calls=[{"name": "search_available_tools", "args": {"query": "q"}, "id": call_id}])
    call.response_metadata = {"agent": agent}
    return [call, ToolMessage(content="{}", name="search_available_tools", tool_call_id=call_id)]


def test_each_agent_gets_one_tool_search_per_turn():
    from app.agents.tooling import get_planner_tools, searched_tools_already

    base = {"user_id": "u", "organization_id": "o", "chat_id": "c", "messages": [HumanMessage("total expenses?")]}
    assert "search_available_tools" in {t.name for t in get_planner_tools(base)}

    # While the first search runs (call made, no result yet) the tool must still be there to execute it.
    pending = {**base, "messages": [*base["messages"], _search_round("planner", "s1")[0]]}
    assert not searched_tools_already(pending, "planner")

    searched = {**base, "messages": [*base["messages"], *_search_round("planner", "s1")]}
    assert searched_tools_already(searched, "planner")
    assert "search_available_tools" not in {t.name for t in get_planner_tools(searched)}
    # The planner's search doesn't use up the executor's.
    assert not searched_tools_already(searched, "executor")


async def test_planner_hands_found_tools_to_the_executor(monkeypatch):
    from app.agents import planner_agent

    class FakeLLM:
        def bind_tools(self, tools, tool_choice=None):
            return self

        async def ainvoke(self, messages):
            return AIMessage(content="", tool_calls=[{"name": "PlannerOutput", "id": "c1", "args": {
                "execution_query": "read expense rows", "execution_plan": "p", "execution_steps": ["read", "sum"]}}])

    async def fake_get_llm(**kwargs):
        return FakeLLM()

    async def fake_select(state):
        assert state["execution_query"] == "read expense rows"
        return ["sheets_get_headers", "sheets_read_range"]

    monkeypatch.setattr(planner_agent, "get_llm", fake_get_llm)
    monkeypatch.setattr(planner_agent, "select_initial_tool_ids", fake_select)
    result = await planner_agent.planner_node({
        "user_id": "u", "organization_id": "o", "chat_id": "c", "messages": [], "execution_brief": "b",
        "active_tool_ids": ["sheets_read_range"],  # found by the planner's own search
    })
    assert result["active_tool_ids"] == ["sheets_read_range", "sheets_get_headers"]


@pytest.mark.parametrize("model,purpose,effort", [
    ("gpt-6-luna", "primary", "none"),
    ("gpt-5.6-luna", "fast", "none"),
    ("gpt-5.4-mini-2026-03-17", "primary", "none"),
    ("gpt-5-mini", "fast", "minimal"),
    ("gpt-5-mini", "primary", None),
    ("gpt-5.5-pro", "primary", None),
    ("gpt-4.1-mini", "primary", None),
])
async def test_reasoning_is_off_for_models_that_allow_it(model, purpose, effort):
    from app.services.llm_service import get_llm

    llm = await get_llm(model_name=model, purpose=purpose)
    assert llm.reasoning_effort == effort


@pytest.mark.parametrize("streaming", [False, True])
async def test_models_that_refuse_no_reasoning_fall_back_to_low(monkeypatch, streaming):
    from app.services import llm_providers
    from app.services.llm_providers import LLMCredentials, build_chat_model

    monkeypatch.setattr(llm_providers, "_REJECTS_NO_REASONING", set())
    efforts = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        efforts.append(body.get("reasoning_effort"))
        if body.get("reasoning_effort") == "none":
            return httpx.Response(400, json={"error": {"message": "Unsupported value: 'reasoning_effort' does not "
                                  "support 'none' with this model. Supported values are: 'low', 'medium', 'high'."}})
        if body.get("stream"):
            chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 1, "model": "m", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    llm = build_chat_model(LLMCredentials("openai", "sk-test"), "gpt-6.3-astra", streaming=streaming, max_retries=0,
                           reasoning_effort="none", http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert (await llm.ainvoke("hi")).content == "ok"
    assert (await llm.ainvoke("again")).content == "ok"
    assert efforts == ["none", "low", "low"]  # refused once, then remembered


@pytest.mark.parametrize("text,small", [
    ("Hi", True), ("hello there!", True), ("Thanks a lot", True), ("ok great", True),
    ("Hi, what is our GST number?", False), ("thanks, now book a meeting with Raj", False), ("", False),
])
def test_small_talk_skips_memory_search(text, small):
    from app.services.memory_service import is_small_talk

    assert is_small_talk(text) is small


def test_embedding_clients_are_reused_per_key():
    from app.services.embeddings import get_embeddings

    a = get_embeddings("sk-test-a")
    assert get_embeddings("sk-test-a") is a
    assert get_embeddings("sk-test-b") is not a
    assert a.request_timeout == 10 and a.max_retries == 1


def test_qdrant_collection_is_checked_once(monkeypatch):
    from app.services import qdrant_service

    checks: list[str] = []
    monkeypatch.setattr(qdrant_service, "_ensure_qdrant_collection", lambda name, *a, **k: checks.append(name))
    qdrant_service.reset_ready_collections()
    qdrant_service.ensure_qdrant_collection("tools")
    qdrant_service.ensure_qdrant_collection("tools")
    assert checks == ["tools"]
    qdrant_service.reset_ready_collections()


async def test_slow_memory_search_is_skipped(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from app.services import chat_service, memory_service

    @asynccontextmanager
    async def fake_scope():
        yield None

    async def slow(session, **kwargs):
        await asyncio.sleep(5)
        return "never"

    monkeypatch.setattr(chat_service, "session_scope", fake_scope)
    monkeypatch.setattr(memory_service, "build_memory_context", slow)
    assert await chat_service._memory_context_within(0.05, user_id="u") == ""
