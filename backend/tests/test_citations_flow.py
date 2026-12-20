"""The whole stream with a scripted model: document answers are checked, the result is sent and saved
with the message, and other answers are saved without one."""
import json

import pytest
from langchain_core.messages import AIMessage

PASSAGE = {"id": "a3f91c", "filename": "annual_report.pdf", "pages": "p. 3", "section": "Quarterly P&L",
           "text": "Net profit | 19.8 | 35.0 | 59.9 | 49.2 | 163.9"}


def _sse(body: str) -> list[dict]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


@pytest.fixture
async def run_chat(make_user, client_for, monkeypatch):
    from app.agents import chat_agent
    from app.agents.graph import close_checkpointer, get_compiled_graph, init_checkpointer
    from app.services import memory_service, rag_service

    replies: list[AIMessage] = []

    class ScriptedModel:
        def bind_tools(self, tools, **kwargs):
            return self

        async def ainvoke(self, messages, *args, **kwargs):
            return replies.pop(0)

    async def scripted_llm(**kwargs):
        return ScriptedModel()

    async def passages(**kwargs):
        return [PASSAGE]

    async def no_memory(**kwargs):
        return []

    monkeypatch.setattr(chat_agent, "get_llm", scripted_llm)
    monkeypatch.setattr(rag_service, "retrieve_passages", passages)
    monkeypatch.setattr(memory_service, "extract_memories", no_memory)
    await init_checkpointer()
    get_compiled_graph.cache_clear()
    ctx = await make_user("uid-c", "cite@acme.com")
    client = client_for(ctx)
    assert (await client.patch("/api/settings/ai", json={"openai_api_key": "sk-test-not-a-real-key"})).status_code == 200

    async def run(question: str, *scripted: AIMessage):
        replies[:] = list(scripted)
        chat_id = (await client.post("/api/chat", json={})).json()["id"]
        resp = await client.post(f"/api/chat/{chat_id}/message", json={"content": question})
        assert resp.status_code == 200
        saved = (await client.get(f"/api/chat/{chat_id}/messages")).json()["messages"]
        return _sse(resp.text), saved[-1]

    yield run
    get_compiled_graph.cache_clear()
    await close_checkpointer()


def _search():
    return AIMessage(content="", tool_calls=[{"name": "rag_retrieve", "args": {"query": "Q3 net profit"}, "id": "c1"}])


async def test_a_cited_document_answer_is_verified_and_saved(run_chat):
    events, saved = await run_chat("What was Q3 net profit?", _search(),
                                   AIMessage(content="Q3 net profit was Rs 59.9 lakh [#a3f91c]."))
    check = next(e for e in events if e["type"] == "verification")
    assert check["status"] == "verified"
    assert check["sources"][0] | {"text": ""} == {"n": 1, "id": "a3f91c", "filename": "annual_report.pdf",
                                                 "pages": "p. 3", "section": "Quarterly P&L", "text": ""}
    assert saved["content"] == "Q3 net profit was Rs 59.9 lakh [#a3f91c]."
    assert saved["sources"]["status"] == "verified" and saved["sources"]["sources"][0]["pages"] == "p. 3"
    assert events[-1] == {"type": "done"}


async def test_a_wrong_figure_is_flagged(run_chat):
    events, saved = await run_chat("What was Q3 net profit?", _search(),
                                   AIMessage(content="Q3 net profit was Rs 60.1 lakh [#a3f91c]."))
    assert saved["sources"]["status"] == "unverified"
    assert "Not found in the cited passages: 60.1." in saved["sources"]["problems"]
    assert next(e for e in events if e["type"] == "verification")["status"] == "unverified"


async def test_ordinary_answers_are_saved_without_a_check(run_chat):
    events, saved = await run_chat("Hi there", AIMessage(content="Hello! How can I help?"))
    assert saved["content"] == "Hello! How can I help?" and saved["sources"] is None
    assert not [e for e in events if e["type"] in ("verification", "error")]
