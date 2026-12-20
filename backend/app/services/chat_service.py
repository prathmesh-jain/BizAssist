import json
import logging
import asyncio
import base64
import re
import time
from datetime import datetime, timezone
from typing import AsyncGenerator
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.repositories import ChatRepository, MessageRepository
from app.db.base import session_scope
from app.services.citations import check_answer, passages_from_tool, stored_sources
from app.services.llm_providers import text_of

logger = logging.getLogger(__name__)
settings = get_settings()

# Strong references so background tasks aren't garbage-collected mid-run.
_background_tasks: set[asyncio.Task] = set()


async def _extract_image_sample(file_bytes: bytes, content_type: str, user_id: str, session: AsyncSession) -> str:
    from langchain_core.messages import SystemMessage, HumanMessage
    from app.services.llm_service import get_llm

    b64 = base64.b64encode(file_bytes).decode("utf-8")
    llm = await get_llm(user_id=user_id, purpose="primary", temperature=0, session=session)
    prompt = (
        "You are given an image uploaded by a user. "
        "Extract all visible text from the image in structured format "
        "Return plain text only."
    )

    resp = await llm.ainvoke(
        [
            SystemMessage(content=prompt),
            HumanMessage(
                content=[
                    {"type": "text", "text": "Analyze this image:"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{content_type};base64,{b64}",
                            "detail": "high",
                        },
                    },
                ]
            ),
        ]
    )
    return text_of(resp.content).strip()


async def extract_text_from_image_bytes(
    file_bytes: bytes,
    content_type: str,
    user_id: str,
    session: AsyncSession,
) -> str:
    """Extract plain text from an uploaded image using an LLM.

    This is used in the chat attachment upload flow so we can store an extracted
    text artifact (as .txt) and keep the downstream pipeline identical to PDFs.
    """
    if not file_bytes:
        return ""
    ctype = (content_type or "image/*").lower()
    if not ctype.startswith("image/"):
        return ""
    try:
        return await _extract_image_sample(file_bytes, ctype, user_id, session)
    except Exception:
        logger.exception("Failed to extract text from image bytes")
        return ""


def build_attachment_event_text(attachments: list[dict]) -> str:
    names = [
        (a.get("filename") or "file").strip()
        for a in attachments
        if isinstance(a, dict) and (a.get("filename") or "").strip()
    ]
    if not names:
        return "User uploaded files."
    return "User uploaded file(s): " + ", ".join(names[:5])


async def generate_chat_title(first_message: str, user_id: str, session: AsyncSession) -> str:
    """Generate a short title from the first user message."""
    from app.services.llm_service import get_llm

    llm = await get_llm(user_id=user_id, purpose="fast", temperature=0, session=session)
    response = await llm.ainvoke([
        {"role": "system", "content": (
            "Generate a short, descriptive title (3–5 words) for a business conversation "
            "based on the user's first message. Return only the title — no punctuation, no quotes."
        )},
        {"role": "user", "content": first_message},
    ])
    return text_of(response.content).strip()[:60] or "New Chat"


def calendar_change_event(tool_name: str, content) -> dict | None:
    """What the UI needs to offer "view in calendar" after the agent changed an event."""
    action = {"calendar_create_event": "created", "calendar_update_event": "updated", "calendar_delete_event": "deleted"}.get(tool_name)
    if not action:
        return None
    try:
        payload = json.loads(content) if isinstance(content, str) else content
    except ValueError:
        return None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    event = payload.get("event") or {}
    return {
        "action": action,
        "title": event.get("title"),
        "start": event.get("start"),
        "meet_link": event.get("meet_link"),
    }


def new_messages_since(before: list, after: list) -> list:
    """Messages added during a run, by id. Position can't be used: chat removes its tool
    exchange and the summarizer replaces old messages, so the list can shrink during a run."""
    seen = {getattr(m, "id", None) for m in before}
    return [m for m in after if getattr(m, "id", None) not in seen]


async def _title_new_chat(first_message: str, chat_id: str, user_id: str, organization_id: str) -> str | None:
    """Generate and save a chat title in its own session. A failure just keeps the default title."""
    try:
        async with session_scope() as session:
            title = await generate_chat_title(first_message, user_id, session)
            await ChatRepository.update_title(session, chat_id, organization_id, user_id, title)
            return title
    except Exception:
        logger.warning("Chat title generation failed for chat %s", chat_id, exc_info=True)
        return None


async def _title_event(title_task: asyncio.Task | None, chat_id: str, *, timeout: float = 3.0) -> str | None:
    """SSE event for the new title. Waits briefly; a slower title still saves and shows on reload."""
    if title_task is None:
        return None
    done, _ = await asyncio.wait({title_task}, timeout=timeout)
    title = title_task.result() if done else None
    if not title:
        return None
    return f"data: {json.dumps({'type': 'title_update', 'chat_id': chat_id, 'title': title})}\n\n"


def memory_change_from_tool(tool_name: str, content) -> dict | None:
    """A "Memory updated" change for a successful remember/forget_memory tool result."""
    if tool_name not in ("remember", "forget_memory"):
        return None
    try:
        payload = content if isinstance(content, dict) else json.loads(content)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("action") == "unchanged":
        return None
    memory = payload.get("memory") or {}
    return {"action": payload.get("action"), "id": memory.get("id"), "content": memory.get("content"), "scope": memory.get("scope")}


# Memory makes answers better but isn't worth a long wait: past this, the reply goes ahead without it.
MEMORY_CONTEXT_TIMEOUT_SECONDS = 2.0


async def _memory_context_within(timeout: float, **kwargs) -> str:
    """build_memory_context, given up on after `timeout`. It has its own session so that giving up
    mid-query can't leave the request's session unusable."""
    from app.services.memory_service import build_memory_context

    async def build() -> str:
        async with session_scope() as own_session:
            return await build_memory_context(own_session, **kwargs)

    started = time.monotonic()
    try:
        return await asyncio.wait_for(build(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("memory.context.skipped_slow user=%s after=%sms", kwargs.get("user_id"),
                       int((time.monotonic() - started) * 1000))
        return ""


async def _memory_event(*, timeout: float = 4.0, **kwargs) -> str | None:
    from app.services.memory_service import extract_memories

    task = asyncio.create_task(extract_memories(**kwargs))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done or task.exception() is not None:
        return None
    changes = task.result()
    return f"data: {json.dumps({'type': 'memory_updated', 'changes': changes})}\n\n" if changes else None


async def stream_agent_response(
    user_message: str | None,
    chat_id: str,
    user_id: str,
    organization_id: str,
    role: str = "viewer",
    **kwargs,
) -> AsyncGenerator[str, None]:
    """SSE generator for an agent run. It owns its DB session: the request's session is
    committed before the response starts, so work done while streaming needs its own."""
    async with session_scope() as session:
        async for event in _stream_agent_response(
            user_message, chat_id, user_id, organization_id, session, role=role, **kwargs
        ):
            yield event


async def _stream_agent_response(
    user_message: str | None,
    chat_id: str,
    user_id: str,
    organization_id: str,
    session: AsyncSession,
    role: str = "viewer",
    user_message_context: str | None = None,
    is_resume: bool = False,
    resume_value: str | bool | dict | None = None,
    channel: dict | None = None,
) -> AsyncGenerator[str, None]:
    """
    Pre-processes memory, builds LangGraph state, and streams SSE events.

    `channel` comes from messaging bots: {"tool_policy": [...], "channel_note": "...",
    "strict_guardrail": True}. It is applied on every run, resumes included.
    """
    channel = dict(channel or {})
    memory_allowed = channel.get("tool_policy") is None or "recall_memory" in channel["tool_policy"]
    from app.agents.graph import get_compiled_graph
    from langchain_core.messages import HumanMessage

    graph = get_compiled_graph()

    from app.services.business_profile_service import business_context_text
    from app.services.google_calendar_service import connection_status

    from app.services.memory_service import recent_turns_text

    # Everything before the agent starts is timed too: it's part of what the user waits for.
    started_at = prep_step_at = time.monotonic()
    prep_timings: list[str] = []

    def prep_step(name: str) -> None:
        nonlocal prep_step_at
        now = time.monotonic()
        prep_timings.append(f"{name}={int((now - prep_step_at) * 1000)}ms")
        prep_step_at = now

    business_context = await business_context_text(session, organization_id)
    prep_step("business")
    calendar_status = await connection_status(session, user_id=user_id, organization_id=organization_id)
    user_timezone = calendar_status.get("timezone") or ""
    prep_step("calendar")
    # The last few turns help memory search with follow-ups ("what's her number?").
    recent = await MessageRepository.list_by_chat(session, chat_id, limit=8)
    recent_context = recent_turns_text(
        [(m.role, m.content) for m in reversed(recent)], current=user_message
    ) if user_message else ""
    prep_step("history")
    memory_context = await _memory_context_within(
        MEMORY_CONTEXT_TIMEOUT_SECONDS,
        organization_id=organization_id, user_id=user_id, query=user_message, context=recent_context,
    ) if memory_allowed else ""
    prep_step("memory")

    combined_user = (user_message or "").strip()
    if user_message_context:
        combined_user = (combined_user + "\n\n" + user_message_context.strip()).strip()
    graph_messages = [HumanMessage(content=combined_user)] if combined_user else []

    initial_state = {
        "messages": graph_messages,
        "user_id": user_id,
        "chat_id": chat_id,
        "organization_id": organization_id,
        "role": role,
        "business_context": business_context,
        "memory_context": memory_context,
        "user_timezone": user_timezone,
        "tool_policy": channel.get("tool_policy"),
        "channel_note": channel.get("channel_note", ""),
        "strict_guardrail": bool(channel.get("strict_guardrail")),
    }

    full_response = ""
    yielded_any = False
    memory_tool_used = False
    # Document passages retrieved this turn, by citation id; and whether other systems were used.
    turn_passages: dict[str, dict] = {}
    searched_documents = False
    used_other_systems = False
    last_step_at = time.monotonic()
    step_timings: list[str] = []
    first_token_ms: int | None = None

    # Organization-aware thread ID
    thread_id = f"{organization_id}_{chat_id}"
    config = {"configurable": {"thread_id": thread_id}}

    # Get current state before run to calculate new messages later
    pre_run_state = await graph.aget_state(config)
    pre_run_messages = pre_run_state.values.get("messages") or []
    pre_run_msgs_count = len(pre_run_messages)

    # Name a new chat alongside the run so the answer never waits for it.
    title_task: asyncio.Task | None = None
    if user_message and not is_resume and pre_run_msgs_count == 0:
        title_task = asyncio.create_task(_title_new_chat(user_message, chat_id, user_id, organization_id))
        _background_tasks.add(title_task)
        title_task.add_done_callback(_background_tasks.discard)

    # Use Command(resume=...) if resuming, otherwise use initial_state
    # On resume, refresh the role too so a demotion during a pending interrupt takes effect.
    input_data = initial_state if not is_resume else Command(resume=resume_value, update={
        "role": role, "business_context": business_context, "memory_context": memory_context, "user_timezone": user_timezone,
        "tool_policy": channel.get("tool_policy"), "channel_note": channel.get("channel_note", ""),
        "strict_guardrail": bool(channel.get("strict_guardrail")),
    })

    max_attempts = 1 if is_resume else max(int(getattr(settings, "agent_run_retries", 2) or 2), 1)

    for attempt in range(1, max_attempts + 1):
        # A retry resumes from the last checkpoint; re-sending the input would duplicate the user message.
        attempt_input = input_data if attempt == 1 else None
        try:
            async for part in graph.astream(
                attempt_input,
                config=config,
                stream_mode=["messages", "updates"],
                version="v2"
            ):
                chunk_type = part["type"]
                data = part["data"]

                if chunk_type == "updates":
                    for node_name, node_output in data.items():
                        now = time.monotonic()
                        step_timings.append(f"{node_name}={int((now - last_step_at) * 1000)}ms")
                        last_step_at = now
                        # Detect Interrupts
                        if node_name == "__interrupt__":
                            if node_output:
                                interrupt_obj = node_output[0]
                                val = interrupt_obj.value
                                is_dict = isinstance(val, dict)
                                interrupt_payload = {
                                    "id": interrupt_obj.id,
                                    "question": val if isinstance(val, str) else (val.get("question") if is_dict else "Approval required"),
                                    "interrupt_type": val.get("interrupt_type", "accept_decline") if is_dict else "accept_decline",
                                    "action_required": val.get("action_required") if is_dict else None,
                                    "data": val.get("data") if is_dict else None,
                                    "is_pending": True
                                }

                                # Persist to DB
                                try:
                                    await MessageRepository.mark_interrupts_resolved(session, chat_id, "stale")
                                    await MessageRepository.create(
                                        session,
                                        chat_id=chat_id,
                                        user_id=user_id,
                                        role="assistant",
                                        content="",
                                        interrupt=interrupt_payload,
                                    )
                                except Exception:
                                    logger.exception("Failed to persist interrupt")

                                yield f"data: {json.dumps({'type': 'interrupt', 'interrupt_id': interrupt_obj.id, 'content': interrupt_payload})}\n\n"
                                title_event = await _title_event(title_task, chat_id)
                                if title_event:
                                    yield title_event
                                return

                        # Capture Tool Calls & Citations
                        if node_name in ("chat", "planner", "executor") and isinstance(node_output, dict):
                            progress_event = node_output.get("progress_event")
                            if isinstance(progress_event, dict):
                                yield f"data: {json.dumps({'type': 'status', 'content': progress_event})}\n\n"
                            if "messages" in node_output:
                                for m in node_output["messages"]:
                                    if hasattr(m, "tool_calls") and m.tool_calls:
                                        for tc in m.tool_calls:
                                            yield f"data: {json.dumps({'type': 'tool_start', 'name': tc['name']})}\n\n"


                        if node_name == "tools" and isinstance(node_output, dict):
                            for m in node_output.get("messages") or []:
                                if getattr(m, "type", "") == "tool" and getattr(m, "name", None):
                                    yield f"data: {json.dumps({'type': 'tool_end', 'name': m.name})}\n\n"
                                    if m.name == "rag_retrieve":
                                        searched_documents = True
                                        for passage in passages_from_tool(m.content):
                                            turn_passages[passage["id"]] = passage
                                    elif m.name.startswith(("sheets_", "calendar_")):
                                        used_other_systems = True
                                    change = calendar_change_event(m.name, m.content)
                                    if change:
                                        yield f"data: {json.dumps({'type': 'calendar_change', **change})}\n\n"
                                    memory_change = memory_change_from_tool(m.name, m.content)
                                    if memory_change:
                                        memory_tool_used = True
                                        yield f"data: {json.dumps({'type': 'memory_updated', 'changes': [memory_change]})}\n\n"

                elif chunk_type == "messages":
                    msg, metadata = data
                    if metadata.get("langgraph_node") in ("chat", "unsafe"):
                        token = text_of(msg.content)
                        if token:
                            if first_token_ms is None:
                                first_token_ms = int((time.monotonic() - started_at) * 1000)
                            yielded_any = True
                            full_response += token
                            yield f"data: {json.dumps({'type': 'token', 'content': token})}\n\n"

            break

        except Exception as e:
            logger.exception(f"Error in agent stream (attempt {attempt}/{max_attempts})")
            if not yielded_any and attempt < max_attempts:
                await asyncio.sleep(0.2)
                continue

            if not yielded_any:
                # Provide specific error messages for common issues
                error_msg = str(e)
                error_msg_lower = error_msg.lower()

                if "model_not_found" in error_msg_lower or "has been deprecated" in error_msg_lower:
                    model = re.search(r"model `([^`]+)`", error_msg)
                    err_msg = (
                        f"The model {model.group(1) + ' ' if model else ''}is not available on your OpenAI account "
                        "anymore. Choose another model in Settings."
                    )
                elif "invalid_api_key" in error_msg_lower or "incorrect api key" in error_msg_lower or "api key" in error_msg_lower:
                    err_msg = "Invalid API key. Please check your API key in Settings."
                elif "authentication" in error_msg_lower or "unauthorized" in error_msg_lower:
                    err_msg = "Authentication failed. Please check your API key in Settings."
                elif "rate limit" in error_msg_lower or "quota" in error_msg_lower:
                    err_msg = "API rate limit exceeded. Please try again later."
                elif "network" in error_msg_lower or "connection" in error_msg_lower:
                    err_msg = "Network error. Please check your internet connection."
                else:
                    err_msg = "Something went wrong. Please try again."
                yield f"data: {json.dumps({'type': 'error', 'content': err_msg})}\n\n"
            break

    logger.info(
        "agent.run.timing chat_id=%s total=%sms first_token=%sms prep=%s steps=%s",
        chat_id, int((time.monotonic() - started_at) * 1000), first_token_ms, " ".join(prep_timings),
        " ".join(step_timings),
    )

    # ── 5. Persist assistant message(s) ─────────────────────────────────────
    final_state = await graph.aget_state(config)
    all_msgs = final_state.values.get("messages") or []
    new_msgs = new_messages_since(pre_run_messages, all_msgs)

    assistant_reply = next(
        (text_of(m.content) for m in reversed(new_msgs or []) if m.type == "ai" and not getattr(m, "tool_calls", None)),
        full_response,
    )
    verification = None
    if assistant_reply:
        verification = check_answer(
            assistant_reply, turn_passages, question=user_message or "", searched=searched_documents,
            other_tools_used=used_other_systems,
        )
        if verification:
            logger.info("documents.citation_check chat_id=%s status=%s problems=%s", chat_id,
                        verification["status"], "; ".join(verification["problems"]) or "-")
    final_ai = next((m for m in reversed(new_msgs or []) if m.type == "ai" and not getattr(m, "tool_calls", None)), None)

    if new_msgs:
        for m in new_msgs:
            # Skip the run's own human message: the router already persisted it.
            # Compare by content, since the checkpointed copy has a LangGraph-assigned id.
            if not is_resume and m.type == "human" and m.content == combined_user:
                continue
            if m.type in ("tool", "system"):  # tool output and summary blocks aren't chat history
                continue
            if m.type == "ai" and bool(getattr(m, "tool_calls", None)):
                continue
            if m.type == "ai":
                role = "assistant"
            elif m.type == "human":
                role = "user"
            else:
                role = "system"

            m_tool_calls = [{"name": tc["name"]} for tc in m.tool_calls] if hasattr(m, "tool_calls") and m.tool_calls else None

            await MessageRepository.create(
                session,
                chat_id=chat_id,
                user_id=user_id,
                role=role,
                content=text_of(m.content),
                tool_calls=m_tool_calls,
                sources=stored_sources(verification) if m is final_ai else None,
            )

    if verification:
        yield f"data: {json.dumps({'type': 'verification', **stored_sources(verification)})}\n\n"

    title_event = await _title_event(title_task, chat_id)
    if title_event:
        yield title_event

    # Learn from this exchange in the background. Wait briefly so a quick result can show as
    # "Memory updated" under the reply; a slow one simply finishes after the response ends.
    if user_message and not is_resume and not memory_tool_used and assistant_reply and memory_allowed:
        memory_event = await _memory_event(
            organization_id=organization_id, user_id=user_id, role=role, chat_id=chat_id,
            user_text=user_message, assistant_text=assistant_reply, context_text=recent_context,
        )
        if memory_event:
            yield memory_event

    yield f"data: {json.dumps({'type': 'done'})}\n\n"
