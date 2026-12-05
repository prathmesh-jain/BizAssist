"""Planner/executor handoff, OpenAI replay of planner messages, and how interrupt answers are kept."""
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


def _call(agent: str | None, call_id: str, name: str = "rag_retrieve") -> AIMessage:
    message = AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id}])
    if agent:
        message.response_metadata = {"agent": agent}
    return message


def _result(call_id: str) -> ToolMessage:
    return ToolMessage(content="ok", tool_call_id=call_id)


@pytest.mark.no_db
def test_each_agent_sees_only_its_own_tool_rounds():
    from app.agents.tooling import agent_scratchpad

    messages = [
        HumanMessage("total expenses?"),
        _call("planner", "p1"), _result("p1"),
        _call("planner", "p2"), _result("p2"),
    ]
    # The planner gets all of its rounds back, in order, so it doesn't repeat them.
    assert [m.tool_call_id if m.type == "tool" else m.tool_calls[0]["id"] for m in agent_scratchpad(messages, "planner")] == [
        "p1", "p1", "p2", "p2",
    ]
    # The executor starts clean: no planner calls and no orphaned results.
    assert agent_scratchpad(messages, "executor") == []

    messages += [_call("executor", "e1", "sheets_read_range"), _result("e1")]
    assert [m.type for m in agent_scratchpad(messages, "executor")] == ["ai", "tool"]
    # Untagged calls (from chats saved before tagging) are never replayed.
    assert agent_scratchpad([_call(None, "x"), _result("x")], "executor") == []


@pytest.mark.no_db
def test_planner_tool_calls_replay_without_client_only_fields():
    from app.services.llm_providers import _OpenAICompatibleChat

    block = {
        "type": "function_call", "name": "rag_retrieve", "arguments": '{"q":"x"}', "call_id": "c1",
        "id": "fc_1", "status": "completed", "parsed_arguments": {"q": "x"},
    }
    planner_message = AIMessage(content=[block], tool_calls=[{"name": "rag_retrieve", "args": {"q": "x"}, "id": "c1"}])
    model = _OpenAICompatibleChat(model="gpt-5-mini", api_key="x", use_responses_api=True)
    payload = model._get_request_payload([SystemMessage("s"), HumanMessage("h"), planner_message, _result("c1")])
    calls = [item for item in payload["input"] if item.get("type") == "function_call"]
    assert calls and all("parsed_arguments" not in item for item in calls)


async def test_interrupt_answer_is_kept_on_the_question_not_as_a_user_message(make_user, client_for, monkeypatch):
    from app.db.base import session_scope
    from app.repositories import MessageRepository
    from app.routers import chat as chat_router

    resumed = []

    async def fake_stream(user_message, chat_id, user_id, organization_id, **kwargs):
        resumed.append(kwargs.get("resume_value"))
        yield 'data: {"type": "done"}\n\n'

    monkeypatch.setattr(chat_router, "stream_agent_response", fake_stream)
    ctx = await make_user("uid-a", "alice@acme.com")
    client = client_for(ctx)
    assert (await client.patch("/api/settings/ai", json={"openai_api_key": "sk-test-not-a-real-key"})).status_code == 200
    chat_id = (await client.post("/api/chat", json={"title": "Meetings"})).json()["id"]

    async def ask(question):
        async with session_scope() as session:
            await MessageRepository.create(
                session, chat_id=chat_id, user_id=ctx.user.id, role="assistant", content="",
                interrupt={"id": "i", "question": question, "interrupt_type": "text_input", "is_pending": True},
            )

    await ask("What is Raj's email?")
    resp = await client.post(f"/api/chat/{chat_id}/interrupt-resolve", json={"action": "accept", "data": "raj@example.com"})
    assert resp.status_code == 200, resp.text
    await ask("Create the meeting?")
    await client.post(f"/api/chat/{chat_id}/interrupt-resolve", json={"action": "reject", "data": {"title": "x"}})

    assert resumed == ["raj@example.com", False]
    messages = (await client.get(f"/api/chat/{chat_id}/messages")).json()["messages"]
    assert [m["role"] for m in messages] == ["assistant", "assistant"]  # no user bubbles for answers
    first, second = (m["interrupt"] for m in messages)
    assert (first["is_pending"], first["resolution"], first["answer"]) == (False, "accept", "raj@example.com")
    assert (second["resolution"], "answer" in second) == ("reject", False)
